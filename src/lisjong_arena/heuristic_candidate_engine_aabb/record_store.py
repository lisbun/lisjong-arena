"""局単位recordのmanifestとwrite-once I/O（#513、仕様§10.3〜§10.6）。

```text
<destination>/
  manifest.json          schema、protocol、rules identity、producer revision、
                         bindings（lock / 環境provenanceのdigest）、各payloadの
                         行数・bytes・SHA-256、第2層の状態
  kyoku-records.jsonl    第1層。1半荘1行（canonical JSON）
  event-facts.jsonl      第2層。1半荘1行。第2層がVALIDのときだけ存在する
```

- destinationは新規に限る。同じparentのstagingへ書き、読み戻し検査に通った
  場合だけrenameで公開する（失敗時は何も公開しない）
- 読込時は作成時と同じrow検査を行い、manifestの件数・bytes・hashと照合する
- 第2層の失敗の扱い（§10.6）:
  ``event_facts_required=True``（実行前確認）では作成・読込とも例外にする。
  ``False``（正式実行）では第2層全体を``INVALID``にして理由を残し、第2層の
  副指標を一切出さない。第1層の検査失敗は常に例外で、第2層の失敗へ読み替えない
- このrecordは局単位の観測記録であり、正式評価のPASS / 判定ではない。lock・
  環境provenanceとの照合、主指標・classificationは後続（#514）が行う
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from lisjong_engine.match_state import CompletedMatch

from lisjong_arena._artifact_io import (
    ArtifactValidationError,
    canonical_json_text,
    parse_json_text,
    staged_artifact_directory,
    write_new_artifact_file,
)

from .errors import EventFactError, KyokuRecordError
from .event_facts import project_event_facts, validate_event_fact_row
from .kyoku_record import (
    AABB_LAYOUT,
    RecordLayout,
    SeatAssignment,
    canonical_line,
    project_row,
    require_unique_hanchans,
    validate_hanchan_row,
)

MANIFEST_SCHEMA = AABB_LAYOUT.manifest_schema
MANIFEST_FILENAME = "manifest.json"
KYOKU_RECORD_FILENAME = "kyoku-records.jsonl"
EVENT_FACT_FILENAME = "event-facts.jsonl"

EVENT_FACTS_VALID = "VALID"
EVENT_FACTS_INVALID = "INVALID"

_MANIFEST_FIELDS = frozenset(
    {
        "bindings",
        "event_facts",
        "hanchan_count",
        "kyoku_records",
        "producer",
        "protocol",
        "rules",
        "schema",
    }
)
_BINDING_FIELDS = frozenset({"environment_digest", "lock_digest"})
_PRODUCER_FIELDS = frozenset({"arena_revision"})
_PAYLOAD_FIELDS = frozenset({"bytes", "file", "rows", "schema", "sha256"})
_INVALID_FIELDS = frozenset({"reason", "status"})
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class HanchanCapture:
    """runnerが1半荘の実行から渡す値（同じ実行の戻り値とcallback出力）。

    ``round_evidence``は``on_round_evidence_complete``が渡した値の列であり、
    取得していない場合は``None``（未取得）とする。``None``を0件として扱わない。
    """

    match: CompletedMatch
    seed: int
    placement: int
    seats: tuple[SeatAssignment, SeatAssignment, SeatAssignment, SeatAssignment]
    selector_call_counts: tuple[int, int, int, int]
    policy_call_counts: tuple[int, int, int, int]
    round_evidence: tuple[object, ...] | None


@dataclass(frozen=True, slots=True)
class EventFactStatus:
    """第2層の状態。``INVALID``では理由を持ち、第2層の副指標を出さない。"""

    status: str
    reason: str | None = None

    @property
    def valid(self) -> bool:
        return self.status == EVENT_FACTS_VALID

    def to_value(self) -> dict[str, object]:
        if self.valid:
            return {"status": self.status}
        return {"reason": self.reason, "status": self.status}


@dataclass(frozen=True, slots=True)
class RecordBindings:
    """後続（#514）が結合するlockと環境provenanceのdigest（未定は``None``）。"""

    lock_digest: str | None = None
    environment_digest: str | None = None

    def to_value(self) -> dict[str, object]:
        return {
            "environment_digest": self.environment_digest,
            "lock_digest": self.lock_digest,
        }


@dataclass(frozen=True, slots=True)
class VerifiedKyokuRecords:
    """作成または読込の検査に通った局単位record。正式評価の判定ではない。"""

    hanchans: tuple[dict, ...]
    event_facts: tuple[dict, ...] | None
    event_fact_status: EventFactStatus
    bindings: RecordBindings
    producer_revision: str
    manifest_sha256: str


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _optional_digest(value: object, context: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or not _HEX64.fullmatch(value):
        raise KyokuRecordError(f"{context} must be a 64-hex digest or null")
    return value


def _require_revision(value: object) -> str:
    if type(value) is not str or not _HEX40.fullmatch(value):
        raise KyokuRecordError("producer arena_revision must be a 40-hex revision")
    return value


def _require_bindings(bindings: object) -> RecordBindings:
    if not isinstance(bindings, RecordBindings):
        raise KyokuRecordError("bindings must be RecordBindings")
    _optional_digest(bindings.lock_digest, "bindings.lock_digest")
    _optional_digest(bindings.environment_digest, "bindings.environment_digest")
    return bindings


def _payload_text(rows: Sequence[dict]) -> str:
    return "".join(canonical_line(row) for row in rows)


def _payload_info(schema: str, filename: str, text: str, rows: int) -> dict:
    data = text.encode("utf-8")
    return {
        "bytes": len(data),
        "file": filename,
        "rows": rows,
        "schema": schema,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _build_manifest(
    *,
    layout: RecordLayout,
    producer_revision: str,
    bindings: RecordBindings,
    hanchan_count: int,
    kyoku_payload: dict,
    event_facts: dict,
) -> dict:
    return {
        "bindings": bindings.to_value(),
        "event_facts": event_facts,
        "hanchan_count": hanchan_count,
        "kyoku_records": kyoku_payload,
        "producer": {"arena_revision": producer_revision},
        "protocol": layout.protocol_id,
        "rules": dict(layout.rules),
        "schema": layout.manifest_schema,
    }


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def build_records(
    captures: Sequence[HanchanCapture],
    *,
    event_facts_required: bool,
    layout: RecordLayout = AABB_LAYOUT,
    capture_type: type = HanchanCapture,
) -> tuple[list[dict], list[dict] | None, EventFactStatus]:
    """全半荘を射影・検査する（I/Oなし）。

    第1層の失敗は``KyokuRecordError``で止める。第2層は、最初に失敗した半荘の
    理由で全体を``INVALID``にし、以降の第2層rowを作らない（部分出力しない）。
    ``layout`` / ``capture_type`` はAABB以外のprotocol（#522）が自分の半荘key・
    seat検査とcapture型を渡すためのもので、captureは ``layout.key_fields`` と
    同名の属性を持つ。
    """
    name = capture_type.__name__
    if isinstance(captures, (str, bytes)) or not isinstance(captures, Sequence):
        raise KyokuRecordError(f"captures must be a sequence of {name}")
    if not captures:
        raise KyokuRecordError("a kyoku record needs at least one hanchan")
    hanchans: list[dict] = []
    events: list[dict] | None = []
    status = EventFactStatus(EVENT_FACTS_VALID)
    for capture in captures:
        if not isinstance(capture, capture_type):
            raise KyokuRecordError(f"captures must contain {name} values")
        row = project_row(
            capture.match,
            seed=capture.seed,
            keys={key: getattr(capture, key) for key in layout.key_fields},
            seats=capture.seats,
            selector_call_counts=capture.selector_call_counts,
            policy_call_counts=capture.policy_call_counts,
            layout=layout,
        )
        hanchans.append(row)
        if events is None:
            continue
        try:
            events.append(project_event_facts(capture.round_evidence, row, layout))
        except EventFactError as error:
            if event_facts_required:
                raise
            events = None
            status = EventFactStatus(EVENT_FACTS_INVALID, str(error))
    require_unique_hanchans(hanchans, layout)
    return hanchans, events, status


def write_kyoku_records(
    destination: str | Path,
    captures: Sequence[HanchanCapture],
    *,
    producer_revision: str,
    event_facts_required: bool,
    bindings: RecordBindings = RecordBindings(),
    layout: RecordLayout = AABB_LAYOUT,
    capture_type: type = HanchanCapture,
) -> VerifiedKyokuRecords:
    """局単位recordを新しいdirectoryへwrite-onceで保存し、読み戻して返す。"""
    _require_revision(producer_revision)
    _require_bindings(bindings)
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(f"refusing to overwrite: {destination}")
    if not destination.parent.is_dir():
        raise FileNotFoundError(f"parent directory does not exist: {destination}")
    hanchans, events, status = build_records(
        captures,
        event_facts_required=event_facts_required,
        layout=layout,
        capture_type=capture_type,
    )
    kyoku_text = _payload_text(hanchans)
    kyoku_payload = _payload_info(
        layout.kyoku_record_schema, KYOKU_RECORD_FILENAME, kyoku_text, len(hanchans)
    )
    event_text = None if events is None else _payload_text(events)
    event_payload = (
        None
        if events is None
        else _payload_info(
            layout.event_fact_schema, EVENT_FACT_FILENAME, event_text, len(events)
        )
    )

    with staged_artifact_directory(destination) as staging:
        event_path = staging / EVENT_FACT_FILENAME
        # 第1層・manifestの保存失敗は、どのmodeでも停止する（何も公開しない）
        write_new_artifact_file(staging / KYOKU_RECORD_FILENAME, kyoku_text)
        if status.valid:
            try:
                write_new_artifact_file(event_path, event_text)
            except Exception as error:
                if event_facts_required:
                    raise
                # 第2層だけの保存失敗: 第2層全体をINVALIDにし、第1層は残す
                event_path.unlink(missing_ok=True)
                status = _event_write_failed(error)
        verified = _seal_staging(
            staging,
            status,
            layout=layout,
            producer_revision=producer_revision,
            bindings=bindings,
            hanchan_count=len(hanchans),
            kyoku_payload=kyoku_payload,
            event_payload=event_payload,
            event_facts_required=event_facts_required,
        )
    return verified


def _event_write_failed(error: BaseException) -> EventFactStatus:
    return EventFactStatus(
        EVENT_FACTS_INVALID,
        f"event fact write failed: {type(error).__name__}: {error}",
    )


def _seal_staging(
    staging: Path,
    status: EventFactStatus,
    *,
    layout: RecordLayout,
    producer_revision: str,
    bindings: RecordBindings,
    hanchan_count: int,
    kyoku_payload: dict,
    event_payload: dict | None,
    event_facts_required: bool,
) -> VerifiedKyokuRecords:
    """payloadを書いたstagingへmanifestを書き、読込と同じ検査を保存bytesへ行う。

    ``event_payload`` は第2層fileの ``_payload_info``（第2層がINVALIDなら使わない）。
    """

    def manifest_text(current: EventFactStatus) -> str:
        if current.valid:
            event_facts = {**event_payload, "status": EVENT_FACTS_VALID}
        else:
            event_facts = current.to_value()
        return canonical_json_text(
            _build_manifest(
                layout=layout,
                producer_revision=producer_revision,
                bindings=bindings,
                hanchan_count=hanchan_count,
                kyoku_payload=kyoku_payload,
                event_facts=event_facts,
            )
        )

    event_path = staging / EVENT_FACT_FILENAME
    write_new_artifact_file(staging / MANIFEST_FILENAME, manifest_text(status))
    # 公開前に、読込と同じ検査を保存bytesに対して行う（renameはbytesを変えない）
    verified = read_kyoku_records(
        staging, event_facts_required=event_facts_required, layout=layout
    )
    if status.valid and not verified.event_fact_status.valid:
        # 第2層だけの公開前検査失敗（event_facts_required=Falseでだけ到達する）。
        # 第2層fileを外し、INVALIDと理由を記録したmanifestで第1層を公開する
        # 公開前検査が第2層fileの欠落をINVALIDにした場合もここへ来る
        event_path.unlink(missing_ok=True)
        (staging / MANIFEST_FILENAME).unlink()
        status = EventFactStatus(
            EVENT_FACTS_INVALID,
            f"pre-publication check failed: {verified.event_fact_status.reason}",
        )
        write_new_artifact_file(staging / MANIFEST_FILENAME, manifest_text(status))
        verified = read_kyoku_records(
            staging, event_facts_required=event_facts_required, layout=layout
        )
    if verified.event_fact_status != status:
        raise KyokuRecordError("event fact status changed on readback")
    return verified


# ---------------------------------------------------------------------------
# create（1半荘ずつ、#578）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProjectedHanchan:
    """1半荘を ``build_records`` と同じ射影にかけた結果（captureを持たない）。

    ``event_error`` は第2層の射影で出た例外。canonical順でまだ第2層が有効な
    ときだけ意味を持つ（``build_records`` は最初の失敗以降の第2層を射影しない）。
    """

    row: dict
    event_row: dict | None
    event_error: Exception | None


class _PayloadFile:
    """write-onceの新規fileへ1行ずつ追記し、bytes・行数・SHA-256を数える。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows = 0
        self.bytes = 0
        self._hash = hashlib.sha256()
        self._stream = path.open("x", encoding="utf-8", newline="\n")

    def write(self, line: str) -> None:
        data = line.encode("utf-8")
        self._stream.write(line)
        self._hash.update(data)
        self.bytes += len(data)
        self.rows += 1

    def close(self) -> None:
        if not self._stream.closed:
            self._stream.close()

    def info(self, schema: str) -> dict:
        return {
            "bytes": self.bytes,
            "file": self.path.name,
            "rows": self.rows,
            "schema": schema,
            "sha256": self._hash.hexdigest(),
        }


class KyokuRecordStream:
    """局単位recordを1半荘ずつstaging directoryへ書く（#578）。

    ``write_kyoku_records`` と同じ射影・検査・manifest・保存bytesになる。違いは
    全半荘のcaptureを受け取らず、``project`` で1半荘ずつrowへ変えてcaptureを
    手放せること。``project`` は完了順に呼んでよく、``append`` はcanonical順に呼ぶ。

    stagingの作成・公開（rename）・失敗時の削除はcallerが持つ。``finish`` は
    manifestを書いて保存bytesを読込と同じ検査にかけ、検査済みrecordを返す。
    """

    def __init__(
        self,
        staging: str | Path,
        *,
        producer_revision: str,
        event_facts_required: bool,
        bindings: RecordBindings = RecordBindings(),
        layout: RecordLayout = AABB_LAYOUT,
        capture_type: type = HanchanCapture,
    ) -> None:
        self._revision = _require_revision(producer_revision)
        self._bindings = _require_bindings(bindings)
        self._required = event_facts_required
        self._layout = layout
        self._capture_type = capture_type
        self._staging = Path(staging)
        self._staging.mkdir()
        self._kyoku = _PayloadFile(self._staging / KYOKU_RECORD_FILENAME)
        self._events: _PayloadFile | None = _PayloadFile(
            self._staging / EVENT_FACT_FILENAME
        )
        self._status = EventFactStatus(EVENT_FACTS_VALID)
        self._finished = False

    @property
    def rows(self) -> int:
        return self._kyoku.rows

    def project(self, capture: HanchanCapture) -> ProjectedHanchan:
        """1半荘を射影・検査する（I/Oなし、順序に依存しない）。第1層の失敗は例外。"""
        if not isinstance(capture, self._capture_type):
            raise KyokuRecordError(
                f"captures must contain {self._capture_type.__name__} values"
            )
        layout = self._layout
        row = project_row(
            capture.match,
            seed=capture.seed,
            keys={key: getattr(capture, key) for key in layout.key_fields},
            seats=capture.seats,
            selector_call_counts=capture.selector_call_counts,
            policy_call_counts=capture.policy_call_counts,
            layout=layout,
        )
        try:
            return ProjectedHanchan(
                row, project_event_facts(capture.round_evidence, row, layout), None
            )
        except Exception as error:
            # tracebackのframeはcaptureを参照し続けるので外す（理由の文字列は残る）
            cause = error
            while cause is not None:
                cause.__traceback__ = None
                cause = cause.__cause__ or cause.__context__
            return ProjectedHanchan(row, None, error)

    def append(self, projected: ProjectedHanchan) -> None:
        """canonical順の次の半荘として追記する。"""
        if self._finished:
            raise KyokuRecordError("the record stream is already finished")
        if self._events is not None:
            error = projected.event_error
            if error is not None:
                if self._required or not isinstance(error, EventFactError):
                    raise error
                self._drop_events(EventFactStatus(EVENT_FACTS_INVALID, str(error)))
        # 第1層の保存失敗は、どのmodeでも停止する（何も公開しない）
        self._kyoku.write(canonical_line(projected.row))
        if self._events is not None:
            try:
                self._events.write(canonical_line(projected.event_row))
            except Exception as error:
                if self._required:
                    raise
                # 第2層だけの保存失敗: 第2層全体をINVALIDにし、第1層は残す
                self._drop_events(_event_write_failed(error))

    def _drop_events(self, status: EventFactStatus) -> None:
        self._events.close()
        self._events.path.unlink(missing_ok=True)
        self._events = None
        self._status = status

    def finish(self) -> VerifiedKyokuRecords:
        """manifestを書き、保存bytesを読込と同じ検査にかけて返す。"""
        if self._finished:
            raise KyokuRecordError("the record stream is already finished")
        self._finished = True
        self.close()
        if self._kyoku.rows == 0:
            raise KyokuRecordError("a kyoku record needs at least one hanchan")
        layout = self._layout
        return _seal_staging(
            self._staging,
            self._status,
            layout=layout,
            producer_revision=self._revision,
            bindings=self._bindings,
            hanchan_count=self._kyoku.rows,
            kyoku_payload=self._kyoku.info(layout.kyoku_record_schema),
            event_payload=None
            if self._events is None
            else self._events.info(layout.event_fact_schema),
            event_facts_required=self._required,
        )

    def close(self) -> None:
        """開いているfileを閉じる（失敗時のcleanup前にも呼ぶ）。"""
        self._kyoku.close()
        if self._events is not None:
            self._events.close()


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------


def _fields(value: object, fields: frozenset[str], context: str) -> dict:
    if type(value) is not dict or set(value) != fields:
        raise KyokuRecordError(f"{context} fields do not match the schema")
    return value


def _read_lines(path: Path, payload: dict, error_type, context: str) -> list[dict]:
    """payload fileをbytes・hash・行数・canonical形式まで照合して読む。"""
    try:
        data = path.read_bytes()
    except OSError as error:
        raise error_type(f"{context}: cannot read {path.name}: {error}") from error
    if len(data) != payload["bytes"] or (
        hashlib.sha256(data).hexdigest() != payload["sha256"]
    ):
        raise error_type(f"{context}: {path.name} size / sha256 mismatch")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise error_type(f"{context}: {path.name} is not UTF-8") from error
    # str.splitlines()はU+2028等でも分割するため使わない（canonical JSONは
    # ensure_ascii=Falseで、identity文字列にそれらを含み得る）
    parts = text.split("\n")
    if parts[-1] != "":
        raise error_type(f"{context}: {path.name} does not end with a newline")
    lines = [part + "\n" for part in parts[:-1]]
    if len(lines) != payload["rows"]:
        raise error_type(f"{context}: {path.name} row count mismatch")
    rows = []
    for index, line in enumerate(lines):
        try:
            row = parse_json_text(line)
        except (ValueError, ArtifactValidationError) as error:
            raise error_type(f"{context}: {path.name}[{index}] is not JSON") from error
        if canonical_line(row) != line:
            raise error_type(f"{context}: {path.name}[{index}] is not canonical")
        rows.append(row)
    return rows


def _check_payload(value: object, schema: str, filename: str, error_type, context: str):
    if type(value) is not dict:
        raise error_type(f"{context} must be an object")
    body = dict(value)
    if error_type is EventFactError:
        if body.pop("status", None) != EVENT_FACTS_VALID:
            raise error_type(f"{context}.status is not VALID")
    if set(body) != _PAYLOAD_FIELDS:
        raise error_type(f"{context} fields do not match the schema")
    if body["schema"] != schema or body["file"] != filename:
        raise error_type(f"{context} has an unsupported schema or file")
    for name in ("bytes", "rows"):
        if type(body[name]) is not int or body[name] < 0:
            raise error_type(f"{context}.{name} must be a non-negative int")
    if type(body["sha256"]) is not str or not _HEX64.fullmatch(body["sha256"]):
        raise error_type(f"{context}.sha256 is invalid")
    return body


def read_kyoku_records(
    path: str | Path,
    *,
    event_facts_required: bool,
    layout: RecordLayout = AABB_LAYOUT,
) -> VerifiedKyokuRecords:
    """保存済みrecordを読み、作成時と同じ検査を行って返す。"""
    root = Path(path)
    try:
        manifest_bytes = (root / MANIFEST_FILENAME).read_bytes()
        manifest = parse_json_text(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, ArtifactValidationError) as error:
        raise KyokuRecordError(f"invalid kyoku record manifest: {error}") from error
    if type(manifest) is not dict or manifest.get("schema") != layout.manifest_schema:
        raise KyokuRecordError("unsupported kyoku record manifest schema")
    if canonical_json_text(manifest).encode("utf-8") != manifest_bytes:
        raise KyokuRecordError("kyoku record manifest is not canonical")
    _fields(manifest, _MANIFEST_FIELDS, "manifest")
    if manifest["protocol"] != layout.protocol_id:
        raise KyokuRecordError("manifest.protocol mismatch")
    # 辞書の比較では true と 1 が同じになるので、保存する形で比べる
    if canonical_line(manifest["rules"]) != canonical_line(dict(layout.rules)):
        raise KyokuRecordError("manifest.rules mismatch")
    producer = _fields(manifest["producer"], _PRODUCER_FIELDS, "manifest.producer")
    revision = _require_revision(producer["arena_revision"])
    binding_value = _fields(manifest["bindings"], _BINDING_FIELDS, "manifest.bindings")
    bindings = RecordBindings(
        lock_digest=_optional_digest(binding_value["lock_digest"], "lock_digest"),
        environment_digest=_optional_digest(
            binding_value["environment_digest"], "environment_digest"
        ),
    )
    count = manifest["hanchan_count"]
    if type(count) is not int or count < 1:
        raise KyokuRecordError("manifest.hanchan_count must be a positive int")

    kyoku_payload = _check_payload(
        manifest["kyoku_records"],
        layout.kyoku_record_schema,
        KYOKU_RECORD_FILENAME,
        KyokuRecordError,
        "manifest.kyoku_records",
    )
    if kyoku_payload["rows"] != count:
        raise KyokuRecordError("manifest.kyoku_records.rows != hanchan_count")

    event_value = manifest["event_facts"]
    claims_valid = type(event_value) is dict and (
        event_value.get("status") == EVENT_FACTS_VALID
    )
    if not claims_valid:
        _fields(event_value, _INVALID_FIELDS, "manifest.event_facts")
        if event_value["status"] != EVENT_FACTS_INVALID or (
            type(event_value["reason"]) is not str or not event_value["reason"]
        ):
            raise KyokuRecordError("manifest.event_facts status / reason is invalid")
    allowed = {MANIFEST_FILENAME, KYOKU_RECORD_FILENAME}
    if claims_valid:
        allowed.add(EVENT_FACT_FILENAME)
    present = {child.name for child in root.iterdir()}
    if present - allowed or KYOKU_RECORD_FILENAME not in present:
        raise KyokuRecordError(
            f"missing / unexpected record files: {sorted(present ^ allowed)}"
        )

    # 第1層: 失敗は常に例外
    hanchans = [
        validate_hanchan_row(row, layout)
        for row in _read_lines(
            root / KYOKU_RECORD_FILENAME,
            kyoku_payload,
            KyokuRecordError,
            "kyoku records",
        )
    ]
    require_unique_hanchans(hanchans, layout)

    # 第2層: 第1層が通った後で、独立に判定する
    events = None
    if claims_valid:
        try:
            event_payload = _check_payload(
                event_value,
                layout.event_fact_schema,
                EVENT_FACT_FILENAME,
                EventFactError,
                "manifest.event_facts",
            )
            if event_payload["rows"] != count:
                raise EventFactError("manifest.event_facts.rows != hanchan_count")
            if EVENT_FACT_FILENAME not in present:
                raise EventFactError("event fact file is missing")
            rows = _read_lines(
                root / EVENT_FACT_FILENAME, event_payload, EventFactError, "event facts"
            )
            events = tuple(
                validate_event_fact_row(row, hanchan, layout)
                for row, hanchan in zip(rows, hanchans, strict=True)
            )
            status = EventFactStatus(EVENT_FACTS_VALID)
        except EventFactError as error:
            if event_facts_required:
                raise
            events = None
            status = EventFactStatus(
                EVENT_FACTS_INVALID, f"read-time verification failed: {error}"
            )
    else:
        if event_facts_required:
            raise EventFactError(
                f"event facts are required but recorded INVALID: {event_value['reason']}"
            )
        status = EventFactStatus(EVENT_FACTS_INVALID, event_value["reason"])
    return VerifiedKyokuRecords(
        hanchans=tuple(hanchans),
        event_facts=events,
        event_fact_status=status,
        bindings=bindings,
        producer_revision=revision,
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
    )


def require_bindings(records: VerifiedKyokuRecords, expected: RecordBindings) -> None:
    """recordのbindingsが後続の期待するlock / 環境digestと一致するか（結合点）。"""
    _require_bindings(expected)
    if records.bindings != expected:
        raise KyokuRecordError("record bindings differ from the expected lock / env")


__all__ = [
    "EVENT_FACTS_INVALID",
    "EVENT_FACTS_VALID",
    "EVENT_FACT_FILENAME",
    "KYOKU_RECORD_FILENAME",
    "MANIFEST_FILENAME",
    "MANIFEST_SCHEMA",
    "EventFactStatus",
    "HanchanCapture",
    "KyokuRecordStream",
    "ProjectedHanchan",
    "RecordBindings",
    "VerifiedKyokuRecords",
    "build_records",
    "read_kyoku_records",
    "require_bindings",
    "write_kyoku_records",
]
