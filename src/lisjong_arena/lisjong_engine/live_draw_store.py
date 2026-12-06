"""通常ツモcapture（#596）のprivileged artifact: write-once保存とstrict readback。

```text
<destination>/
  manifest.json     arena-engine-live-draw-capture-manifest-v1
  live-draws.jsonl  arena-engine-live-draw-capture-row-v1（1通常ツモ1行、canonical JSON）
```

- 正式result・局記録・`GameTrace`とは別のschema・別の保存先にする。行は
  `identity`（seed等）と`realized`（実現牌）を含み、全体としては未来を
  再構成できる情報を持つため、manifestに`access`と`retention`を必ず記録する
- 書き込みには、実行前に決めた半荘の計画（`(seed, placement)`の順序つき列）を
  capture結果とは独立に渡す。captureした半荘がその計画と過不足・重複・順序違いなく
  一致しない場合は何も公開しない（完全なseed blockだけを公開する）。計画はmanifestへ
  記録し、読込時も半荘の列と一致することを検査する
- destinationは新規に限る。同じparentのstagingへ書き、読み戻し検査に通った
  場合だけ公開する（失敗時は何も公開しない）
- 読込時は作成時と同じ行検査（`live_draw_capture.validate_row`）を行い、
  manifestの件数・bytes・SHA-256・半荘ごとの局数と件数、行の順序・一意性と照合する
- readerは各行を`identity` / `pre_draw` / `realized`に分けて返す。価値関数・
  条件付き分布の入力へ渡してよいのは`pre_draw`から射影したfieldだけである
- 半荘ごとの逐次書き出し（#605）: `LiveDrawCaptureStream`は1半荘ずつ検査して
  追記し、行の本体を保持しない。`verify_live_draw_capture`は`read_live_draw_capture`
  と同じ検査を1行ずつ行い、行を保持せずにmanifestと件数・digestだけを返す。
  半荘・局の境界はmanifestの件数で決める（0行の局・半荘も受理範囲のまま）
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from lisjong_arena._artifact_io import (
    canonical_json_text,
    parse_json_text,
    read_json_document,
    staged_artifact_directory,
    write_new_artifact_file,
)

from .live_draw_capture import (
    ROW_SCHEMA,
    CapturedHanchan,
    CapturedRound,
    LiveDrawCaptureError,
    validate_row,
)

MANIFEST_SCHEMA = "arena-engine-live-draw-capture-manifest-v1"
MANIFEST_FILENAME = "manifest.json"
ROWS_FILENAME = "live-draws.jsonl"
INFORMATION_CLASS = "privileged-offline-only"

_REVISION = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

_MANIFEST_FIELDS = {
    "access",
    "hanchans",
    "information_class",
    "payload",
    "plan",
    "producer",
    "retention",
    "row_schema",
    "rules",
    "schema",
}
_PRODUCER_FIELDS = {"arena_revision", "engine_revision"}
_HANCHAN_FIELDS = {"placement", "rounds", "seed"}
_ROUND_FIELDS = {"live_draw_count", "rinshan_draw_count", "round_ordinal"}
_PAYLOAD_FIELDS = {"bytes", "file", "rows", "sha256"}


@dataclass(frozen=True)
class LiveDrawRecord:
    """読み戻した1行。3つの部分を分けて持つ。"""

    identity: dict[str, object]
    pre_draw: dict[str, object]
    realized: dict[str, object]


@dataclass(frozen=True)
class LiveDrawArtifact:
    manifest: dict[str, object]
    records: tuple[LiveDrawRecord, ...]


def _canonical_line(row: dict[str, object]) -> str:
    return (
        json.dumps(
            row,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )


def _require_text(value: object, context: str) -> str:
    if type(value) is not str or not value.strip():
        raise LiveDrawCaptureError(f"{context} must be a non-empty string")
    return value


def _require_revision(value: object, context: str) -> str:
    if type(value) is not str or not _REVISION.fullmatch(value):
        raise LiveDrawCaptureError(f"{context} must be a 40-character revision")
    return value


def _hanchan_entry(hanchan: CapturedHanchan) -> dict[str, object]:
    return {
        "placement": hanchan.placement,
        "rounds": [
            {
                "live_draw_count": item.live_draw_count,
                "rinshan_draw_count": item.rinshan_draw_count,
                "round_ordinal": item.round_ordinal,
            }
            for item in hanchan.rounds
        ],
        "seed": hanchan.seed,
    }


class _RowSequence:
    """行の順序・一意性・連番を、manifestの半荘・局ごとの件数と1行ずつ照合する。

    境界は行のkeyの変化ではなくmanifestの件数で決める。0行の局・半荘は行を
    消費せずに通過し、半荘を通過するたびに`on_hanchan(index)`を呼ぶ（0行の
    半荘も呼ぶ）。
    """

    def __init__(
        self,
        hanchans: Sequence[dict[str, object]],
        on_hanchan: Callable[[int], None] | None = None,
    ) -> None:
        self._hanchans = hanchans
        self._on_hanchan = on_hanchan
        self._seen_keys: set[tuple[int, int]] = set()
        self._hanchan = -1
        self._rounds: list[dict[str, object]] = []
        self._round = 0
        self._draw = 0
        self._previous_revision = 0
        self.cursor = 0
        self._next_hanchan()

    def _next_hanchan(self) -> None:
        if self._hanchan >= 0 and self._on_hanchan is not None:
            self._on_hanchan(self._hanchan)
        self._hanchan += 1
        self._round = 0
        if self._hanchan >= len(self._hanchans):
            self._rounds = []
            return
        hanchan = self._hanchans[self._hanchan]
        key = (hanchan["seed"], hanchan["placement"])
        if key in self._seen_keys:
            raise LiveDrawCaptureError("(seed, placement) must be unique")
        self._seen_keys.add(key)
        self._rounds = hanchan["rounds"]
        self._enter_round()

    def _enter_round(self) -> None:
        self._draw = 0
        self._previous_revision = 0
        if self._round < len(self._rounds):
            ordinal = self._rounds[self._round]["round_ordinal"]
            if ordinal != self._round + 1:
                raise LiveDrawCaptureError(
                    f"hanchans[{self._hanchan}] round ordinals must be 1..n"
                )

    def _advance(self) -> bool:
        """次の行が入る位置まで進める。宣言された行が残っていなければFalse。"""
        while self._hanchan < len(self._hanchans):
            if self._round < len(self._rounds):
                if self._draw < self._rounds[self._round]["live_draw_count"]:
                    return True
                self._round += 1
                self._enter_round()
                continue
            self._next_hanchan()
        return False

    def push(self, row: dict[str, object]) -> None:
        if not self._advance():
            raise LiveDrawCaptureError("payload has more rows than declared")
        hanchan = self._hanchans[self._hanchan]
        identity = row["identity"]
        expected = (hanchan["seed"], hanchan["placement"], self._round + 1, self._draw)
        actual = (
            identity["seed"],
            identity["placement"],
            identity["round_ordinal"],
            identity["draw_index"],
        )
        if actual != expected:
            raise LiveDrawCaptureError(
                f"row {self.cursor} identity is out of order or misplaced"
            )
        if identity["revision"] <= self._previous_revision:
            raise LiveDrawCaptureError(
                f"row {self.cursor} revision must increase within a round"
            )
        self._previous_revision = identity["revision"]
        self._draw += 1
        self.cursor += 1

    def finish(self) -> None:
        if self._advance():
            raise LiveDrawCaptureError("payload has fewer rows than declared")


def _check_rows_against_hanchans(
    rows: Sequence[dict[str, object]], hanchans: Sequence[dict[str, object]]
) -> None:
    """行の順序・一意性・連番を、manifestの半荘・局ごとの件数と照合する。"""
    sequence = _RowSequence(hanchans)
    for row in rows:
        sequence.push(row)
    sequence.finish()


def _validate_plan(value: object) -> list[tuple[int, int]]:
    """計画（`(seed, placement)`の順序つき列）の形と一意性を検査する。"""
    if type(value) not in (list, tuple) or not value:
        raise LiveDrawCaptureError("the hanchan plan must be a non-empty sequence")
    plan = []
    for index, item in enumerate(value):
        if type(item) not in (list, tuple) or len(item) != 2:
            raise LiveDrawCaptureError(f"plan[{index}] must be (seed, placement)")
        seed, placement = item
        if type(seed) is not int:
            raise LiveDrawCaptureError(f"plan[{index}] seed must be an integer")
        if type(placement) is not int or placement < 0:
            raise LiveDrawCaptureError(f"plan[{index}] placement is invalid")
        plan.append((seed, placement))
    if len(set(plan)) != len(plan):
        raise LiveDrawCaptureError("the hanchan plan must not repeat (seed, placement)")
    return plan


def _require_plan_match(
    plan: Sequence[tuple[int, int]], captured: Sequence[tuple[int, int]]
) -> None:
    missing = [key for key in plan if key not in captured]
    extra = [key for key in captured if key not in plan]
    if missing or extra:
        raise LiveDrawCaptureError(
            f"captured hanchans differ from the plan (missing={missing}, extra={extra})"
        )
    if list(captured) != list(plan):
        raise LiveDrawCaptureError("captured hanchans must follow the plan order")


def _validate_hanchans(value: object) -> list[dict[str, object]]:
    if type(value) is not list or not value:
        raise LiveDrawCaptureError("manifest.hanchans must be a non-empty array")
    result = []
    for index, raw in enumerate(value):
        if type(raw) is not dict or set(raw) != _HANCHAN_FIELDS:
            raise LiveDrawCaptureError(f"manifest.hanchans[{index}] fields are invalid")
        if type(raw["seed"]) is not int:
            raise LiveDrawCaptureError("manifest hanchan seed must be an integer")
        if type(raw["placement"]) is not int or raw["placement"] < 0:
            raise LiveDrawCaptureError("manifest hanchan placement is invalid")
        rounds = raw["rounds"]
        if type(rounds) is not list or not rounds:
            raise LiveDrawCaptureError("manifest hanchan rounds must be non-empty")
        for item in rounds:
            if type(item) is not dict or set(item) != _ROUND_FIELDS:
                raise LiveDrawCaptureError("manifest round fields are invalid")
            for field in _ROUND_FIELDS:
                if type(item[field]) is not int or item[field] < 0:
                    raise LiveDrawCaptureError(f"manifest round {field} is invalid")
        result.append(raw)
    return result


class _PayloadWriter:
    """write-onceの新規fileへcanonical行を1行ずつ追記し、bytes・行数・SHA-256を数える。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.rows = 0
        self.bytes = 0
        self._hash = hashlib.sha256()
        self._stream = path.open("xb")

    def write(self, line: str) -> bytes:
        data = line.encode("utf-8")
        self._stream.write(data)
        self._hash.update(data)
        self.bytes += len(data)
        self.rows += 1
        return data

    def close(self) -> None:
        if not self._stream.closed:
            self._stream.close()

    def info(self) -> dict[str, object]:
        return {
            "bytes": self.bytes,
            "file": self.path.name,
            "rows": self.rows,
            "sha256": self._hash.hexdigest(),
        }


@dataclass(frozen=True)
class LiveDrawSummary:
    """行を保持しないstream検査の結果。

    `hanchan_rows_sha256`はmanifestの半荘の順に、その半荘の行（canonical行の
    bytes列）のSHA-256を持つ。0行の半荘は空列のSHA-256になる。
    """

    manifest: dict[str, object]
    hanchan_rows_sha256: tuple[str, ...]


def _require_write_arguments(
    *,
    plan: object,
    arena_revision: object,
    engine_revision: object,
    rules: object,
    access: object,
    retention: object,
) -> list[tuple[int, int]]:
    _require_revision(arena_revision, "arena_revision")
    _require_revision(engine_revision, "engine_revision")
    _require_text(rules, "rules")
    _require_text(access, "access")
    _require_text(retention, "retention")
    return _validate_plan(plan)


def _require_absent(destination: Path) -> None:
    """公開（rename）の直前にもdestinationが無いことを確かめる。

    renameは空のdirectoryを置き換え得るため、開始時の確認だけに頼らない。
    1つのdestinationへの書き手は1つだけという前提で、並行する書き手との
    完全に原子的な排他はしない。
    """
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"destination appeared before publishing: {destination}")


class LiveDrawCaptureStream:
    """captureした半荘を1半荘ずつ検査して追記する（#605）。

    `write_live_draw_capture`と同じ検査・同じ保存bytesになる。違いは全半荘を
    受け取らず、`append`のたびにその半荘の行を書いて手放せること。`directory`は
    既存の空directory（callerのstaging内）で、公開・失敗時の削除はcallerが持つ。
    `finish`はplanを全て消化したことを確かめてmanifestを書き、保存bytesを
    `verify_live_draw_capture`にかける。例外の後は`append` / `finish`を受け付けない。
    """

    def __init__(
        self,
        directory: Path,
        *,
        plan: Sequence[tuple[int, int]],
        arena_revision: str,
        engine_revision: str,
        rules: str,
        access: str,
        retention: str,
    ) -> None:
        self._plan = _require_write_arguments(
            plan=plan,
            arena_revision=arena_revision,
            engine_revision=engine_revision,
            rules=rules,
            access=access,
            retention=retention,
        )
        self._planned = set(self._plan)
        self._fields = {
            "access": access,
            "producer": {
                "arena_revision": arena_revision,
                "engine_revision": engine_revision,
            },
            "retention": retention,
            "rules": rules,
        }
        self._directory = Path(directory)
        if not self._directory.is_dir() or any(self._directory.iterdir()):
            raise LiveDrawCaptureError(
                "the capture stream needs an existing empty directory"
            )
        self._payload = _PayloadWriter(self._directory / ROWS_FILENAME)
        self._entries: list[dict[str, object]] = []
        self._state = "open"

    def _require_open(self) -> None:
        if self._state != "open":
            raise LiveDrawCaptureError(f"the capture stream is {self._state}")

    def _fail(self) -> None:
        self._state = "failed"
        self.close()

    def append(self, hanchan: CapturedHanchan) -> str:
        """planの次の半荘として検査・追記し、その半荘の行のSHA-256を返す。"""
        self._require_open()
        try:
            if not isinstance(hanchan, CapturedHanchan):
                raise LiveDrawCaptureError("hanchans must be CapturedHanchan values")
            if any(not isinstance(item, CapturedRound) for item in hanchan.rounds):
                raise LiveDrawCaptureError("rounds must be CapturedRound values")
            index = len(self._entries)
            key = (hanchan.seed, hanchan.placement)
            if index >= len(self._plan) or key not in self._planned:
                raise LiveDrawCaptureError(
                    "captured hanchans differ from the plan "
                    f"(missing=[], extra={[key]})"
                )
            if key != self._plan[index]:
                raise LiveDrawCaptureError(
                    "captured hanchans must follow the plan order"
                )
            rows = hanchan.rows
            for row in rows:
                validate_row(row)
            entry = _hanchan_entry(hanchan)
            _check_rows_against_hanchans(rows, [entry])
            digest = hashlib.sha256()
            for row in rows:
                digest.update(self._payload.write(_canonical_line(row)))
            self._entries.append(entry)
            return digest.hexdigest()
        except BaseException:
            self._fail()
            raise

    def finish(self) -> LiveDrawSummary:
        """manifestを書き、保存bytesをstream検査にかけた結果を返す。"""
        self._require_open()
        try:
            if len(self._entries) != len(self._plan):
                missing = self._plan[len(self._entries) :]
                raise LiveDrawCaptureError(
                    "captured hanchans differ from the plan "
                    f"(missing={missing}, extra=[])"
                )
            self._payload.close()
            manifest = {
                **self._fields,
                "hanchans": self._entries,
                "information_class": INFORMATION_CLASS,
                "payload": self._payload.info(),
                "plan": [[seed, placement] for seed, placement in self._plan],
                "row_schema": ROW_SCHEMA,
                "schema": MANIFEST_SCHEMA,
            }
            write_new_artifact_file(
                self._directory / MANIFEST_FILENAME, canonical_json_text(manifest)
            )
            self._state = "finished"
            return verify_live_draw_capture(self._directory)
        except BaseException:
            self._fail()
            raise

    def close(self) -> None:
        """開いているfileを閉じる（失敗時のcleanup前にも呼ぶ）。"""
        self._payload.close()


def write_live_draw_capture(
    destination: Path,
    hanchans: Sequence[CapturedHanchan],
    *,
    plan: Sequence[tuple[int, int]],
    arena_revision: str,
    engine_revision: str,
    rules: str,
    access: str,
    retention: str,
) -> LiveDrawArtifact:
    """captureした半荘列をwrite-onceで保存し、strict readbackした結果を返す。

    `plan`は実行前に決めた`(seed, placement)`の順序つき列で、capture結果とは
    独立に渡す。過不足・重複・順序違いがあれば何も公開しない。
    `access`（誰が読めるか）と`retention`（いつまで保持するか）は必須の記述値。
    内部は`LiveDrawCaptureStream`で書く（保存bytesは同じ）。
    """
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    expected = _require_write_arguments(
        plan=plan,
        arena_revision=arena_revision,
        engine_revision=engine_revision,
        rules=rules,
        access=access,
        retention=retention,
    )
    hanchans = tuple(hanchans)
    if not hanchans:
        raise LiveDrawCaptureError("at least one captured hanchan is required")
    if any(not isinstance(hanchan, CapturedHanchan) for hanchan in hanchans):
        raise LiveDrawCaptureError("hanchans must be CapturedHanchan values")
    for hanchan in hanchans:
        if any(not isinstance(item, CapturedRound) for item in hanchan.rounds):
            raise LiveDrawCaptureError("rounds must be CapturedRound values")
    _require_plan_match(
        expected, [(hanchan.seed, hanchan.placement) for hanchan in hanchans]
    )

    destination.parent.mkdir(parents=True, exist_ok=True)
    with staged_artifact_directory(destination) as staging:
        stream = LiveDrawCaptureStream(
            staging,
            plan=expected,
            arena_revision=arena_revision,
            engine_revision=engine_revision,
            rules=rules,
            access=access,
            retention=retention,
        )
        try:
            for hanchan in hanchans:
                stream.append(hanchan)
            stream.finish()
        finally:
            stream.close()
        _require_absent(destination)
    return read_live_draw_capture(destination)


def _read_manifest(source: Path) -> tuple[dict[str, object], list[dict[str, object]]]:
    """file setとmanifestの全項目を検査する（payloadの中身は読まない）。"""
    names = {path.name for path in source.iterdir()}
    if names != {MANIFEST_FILENAME, ROWS_FILENAME}:
        raise LiveDrawCaptureError("artifact file set is invalid")
    try:
        manifest = read_json_document(source / MANIFEST_FILENAME)
    except ValueError as exc:
        raise LiveDrawCaptureError("manifest is not valid JSON") from exc
    if type(manifest) is not dict or set(manifest) != _MANIFEST_FIELDS:
        raise LiveDrawCaptureError("manifest fields are invalid")
    if manifest["schema"] != MANIFEST_SCHEMA:
        raise LiveDrawCaptureError("manifest schema is unknown")
    if manifest["row_schema"] != ROW_SCHEMA:
        raise LiveDrawCaptureError("row schema is unknown")
    if manifest["information_class"] != INFORMATION_CLASS:
        raise LiveDrawCaptureError("information_class must be privileged-offline-only")
    _require_text(manifest["access"], "manifest.access")
    _require_text(manifest["retention"], "manifest.retention")
    _require_text(manifest["rules"], "manifest.rules")
    producer = manifest["producer"]
    if type(producer) is not dict or set(producer) != _PRODUCER_FIELDS:
        raise LiveDrawCaptureError("manifest.producer fields are invalid")
    _require_revision(producer["arena_revision"], "producer.arena_revision")
    _require_revision(producer["engine_revision"], "producer.engine_revision")
    hanchans = _validate_hanchans(manifest["hanchans"])
    _require_plan_match(
        _validate_plan(manifest["plan"]),
        [(hanchan["seed"], hanchan["placement"]) for hanchan in hanchans],
    )
    payload = manifest["payload"]
    if type(payload) is not dict or set(payload) != _PAYLOAD_FIELDS:
        raise LiveDrawCaptureError("manifest.payload fields are invalid")
    if payload["file"] != ROWS_FILENAME:
        raise LiveDrawCaptureError("manifest.payload.file is invalid")
    if type(payload["sha256"]) is not str or not _SHA256.fullmatch(payload["sha256"]):
        raise LiveDrawCaptureError("manifest.payload.sha256 is invalid")
    return manifest, hanchans


def _payload_lines(path: Path, payload: dict[str, object]) -> Iterator[str]:
    """payloadを検査し、行（改行込みのtext）を1つずつ返す。全体を保持しない。

    1回目の読込で、旧readerと同じ順にbytes・SHA-256・UTF-8・末尾改行・行数を
    検査する。行の分割は旧readerと同じ`str.splitlines`の意味で数える（`\n`で
    区切った各部分をさらに`splitlines`する。UTF-8は`\n`をまたがないので、部分
    ごとのstrictなdecodeは全体のdecodeと同じ判定になる）。2回目の読込で行を返し、
    最後に同じSHA-256であることを確かめる。
    """
    digest = hashlib.sha256()
    size = 0
    count = 0
    utf8_valid = True
    last = b""
    with path.open("rb") as stream:
        for raw in stream:
            digest.update(raw)
            size += len(raw)
            last = raw
            if utf8_valid:
                try:
                    count += len(raw.decode("utf-8").splitlines())
                except UnicodeError:
                    utf8_valid = False
    if type(payload["bytes"]) is not int or size != payload["bytes"]:
        raise LiveDrawCaptureError("payload byte count differs from the manifest")
    if digest.hexdigest() != payload["sha256"]:
        raise LiveDrawCaptureError("payload digest differs from the manifest")
    if not utf8_valid:
        raise LiveDrawCaptureError("payload is not valid UTF-8")
    if size and not last.endswith(b"\n"):
        raise LiveDrawCaptureError("payload must end with a newline")
    if type(payload["rows"]) is not int or count != payload["rows"]:
        raise LiveDrawCaptureError("payload row count differs from the manifest")

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for raw in stream:
            digest.update(raw)
            yield from raw.decode("utf-8").splitlines(keepends=True)
    if digest.hexdigest() != payload["sha256"]:
        raise LiveDrawCaptureError("payload changed while it was read")


def _parse_row(index: int, line: str) -> dict[str, object]:
    try:
        row = parse_json_text(line)
    except ValueError as exc:
        raise LiveDrawCaptureError(f"row {index} is not valid JSON") from exc
    if type(row) is not dict or _canonical_line(row) != line:
        raise LiveDrawCaptureError(f"row {index} is not canonical JSON")
    return validate_row(row)


def read_live_draw_capture(source: Path) -> LiveDrawArtifact:
    """artifactをstrictに読み戻す。どの不整合も`LiveDrawCaptureError`にする。"""
    source = Path(source)
    manifest, hanchans = _read_manifest(source)
    rows = [
        _parse_row(index, line)
        for index, line in enumerate(
            _payload_lines(source / ROWS_FILENAME, manifest["payload"])
        )
    ]
    _check_rows_against_hanchans(rows, hanchans)
    return LiveDrawArtifact(
        manifest=manifest,
        records=tuple(
            LiveDrawRecord(
                identity=row["identity"],
                pre_draw=row["pre_draw"],
                realized=row["realized"],
            )
            for row in rows
        ),
    )


def verify_live_draw_capture(source: Path) -> LiveDrawSummary:
    """`read_live_draw_capture`と同じ検査を、行を保持せずに1行ずつ行う（#605）。

    受理する範囲は`read_live_draw_capture`と同じ。行の検査と順序の照合を1行
    ごとに交互に行うため、複数の不整合がある場合に最初に報告する理由は
    異なり得る。
    """
    source = Path(source)
    manifest, hanchans = _read_manifest(source)
    digests: list[str] = []
    current = hashlib.sha256()

    def close_hanchan(index: int) -> None:
        nonlocal current
        digests.append(current.hexdigest())
        current = hashlib.sha256()

    sequence = _RowSequence(hanchans, close_hanchan)
    for index, line in enumerate(
        _payload_lines(source / ROWS_FILENAME, manifest["payload"])
    ):
        sequence.push(_parse_row(index, line))
        current.update(line.encode("utf-8"))
    sequence.finish()
    if len(digests) != len(hanchans):
        raise LiveDrawCaptureError("payload hanchans differ from the manifest")
    return LiveDrawSummary(manifest=manifest, hanchan_rows_sha256=tuple(digests))


__all__ = [
    "INFORMATION_CLASS",
    "LiveDrawArtifact",
    "LiveDrawCaptureStream",
    "LiveDrawRecord",
    "LiveDrawSummary",
    "MANIFEST_SCHEMA",
    "read_live_draw_capture",
    "verify_live_draw_capture",
    "write_live_draw_capture",
]
