"""captureと半荘結果を同じ実行から作るoffline paired producer（#598 P1-1）。

```text
produce_paired_split(destination, plan, role, participants)
  for seed in plan.seeds(role), placement 0..5:
      capture_live_draw_hanchan(...)   1回の実行から CompletedMatch と CapturedHanchan
  build_records(...)                   同じ CompletedMatch から第1層の半荘row
<destination>/                          write-once（stagingで読み戻し検査に通った場合だけ公開）
  paired-manifest.json   arena-draw-correction-paired-run-v1
  capture/               #596のprivileged artifact（そのままの検査で読む）
  results.jsonl          第1層の半荘row（canonical JSON、1半荘1行）
```

paired manifestは生成時点に、planのidentity・split role・seed列・participant・rules・revision・
V1の定義と、半荘ごとのcapture行のdigest・結果rowのdigestを記録する。読込（`read_paired_split`）は
planと全項目を照合し、両方の中身からdigestを再計算して一致を要求する。後から別の実行の結果や
captureへ差し替えたものは、digestが合わずに拒否される（署名基盤ではないので、manifestごと
書き換える改ざんまでは防がない）。

通常ツモは各局の最初に親が必ず行うので、captureの行がない局はない。bindingは半荘単位の
digestで、行による局ごとの照合（親・場風）とは独立に働く。

実行前のgate（`participants.py`）: 渡された`ParticipantSource`（実際のfactory object・artifact file）
からbindingを作り直してplanと完全一致すること、測った実行環境（cleanなArena HEAD、installedな
engine / lisjong、native SOURCE_REVISION）がplanのrevisionと一致することを要求し、一致しなければ
1半荘も実行しない。seatへ記録するPolicy identityは、照合済みのbindingの値である。

半荘ごとの逐次書き出し（#605）: producerは1半荘ずつ実行し、capture行と結果rowを
stagingへ追記して、その半荘の`CompletedMatch`・capture・rowを手放す。保持するのは
manifestの小さなmetadata（半荘ごとのdigest・局ごとの件数）だけである。公開の前後で
`verify_paired_split`（`read_paired_split`と同じ検査を、行を保持せずに行う）にかけ、
全件を読み戻さずに受領記録（`PairedSplitReceipt`）を返す。中身が必要なcallerは
`read_paired_split`を明示的に呼ぶ。保存bytesは逐次化の前と同じである。

このmoduleは対局を実行する。実際のseedでの実行はpilot計画（別承認）で行う。
"""

import hashlib
import json
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from lisjong_engine.seat import Seat

from lisjong_arena._artifact_io import (
    canonical_json_text,
    parse_json_text,
    sha256_bytes,
    staged_artifact_directory,
    write_new_artifact_file,
)
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    AABB_LAYOUT,
    PLACEMENT_CANDIDATE_SEATS,
    ROLE_CANDIDATE,
    KyokuRecordError,
    SeatAssignment,
    placement_roles,
    validate_hanchan_row,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import locked_rules
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    HanchanCapture,
    build_records,
)
from lisjong_arena.learning_candidate_engine_aabb.protocol import (
    PROTOCOL_ID,
    RULES_DIGEST,
)
from lisjong_arena.lisjong_engine.live_draw_capture import (
    ROW_SCHEMA,
    LiveDrawCaptureError,
    capture_live_draw_hanchan,
)
from lisjong_arena.lisjong_engine.live_draw_store import (
    MANIFEST_FILENAME as CAPTURE_MANIFEST_FILENAME,
)
from lisjong_arena.lisjong_engine.live_draw_store import (
    LiveDrawArtifact,
    LiveDrawCaptureStream,
    read_live_draw_capture,
    verify_live_draw_capture,
)

from . import participants as participant_binding
from .endpoints import (
    RR_POINTS_PROTOCOL_ID,
    require_endpoint_participants,
    value_definition,
)
from .participants import ParticipantBindingError
from .plan import (
    ROLES,
    CorrectionPlan,
    DrawCorrectionPlanError,
    read_canonical_document,
)

PAIRED_SCHEMA = "arena-draw-correction-paired-run-v1"
PAIRED_MANIFEST_FILENAME = "paired-manifest.json"
CAPTURE_DIRNAME = "capture"
RESULTS_FILENAME = "results.jsonl"
INFORMATION_CLASS = "privileged-offline-only"
PLACEMENTS = len(PLACEMENT_CANDIDATE_SEATS)

_FIELDS = {
    "access",
    "capture",
    "hanchans",
    "information_class",
    "participants",
    "plan_sha256",
    "protocol_id",
    "results",
    "retention",
    "revisions",
    "role",
    "rules_digest",
    "schema",
    "seeds",
    "value_definition",
}
_CAPTURE_FIELDS = {"directory", "manifest_sha256", "payload_sha256"}
_RESULTS_FIELDS = {"bytes", "file", "rows", "sha256"}
_HANCHAN_FIELDS = {"capture_rows_sha256", "placement", "result_row_sha256", "seed"}


class PairedRunError(DrawCorrectionPlanError):
    """paired artifactが同じ実行・同じplanへ結び付かない場合。"""


@dataclass(frozen=True)
class PairedSplit:
    """読み戻したpaired artifact（planと照合済み）。"""

    plan_sha256: str
    role: str
    seeds: tuple[int, ...]
    manifest_sha256: str
    capture: LiveDrawArtifact
    rows: tuple[dict, ...]
    protocol_id: str = PROTOCOL_ID


@dataclass(frozen=True)
class PairedSplitReceipt:
    """行を保持しない検査（`verify_paired_split`）で確定したpaired artifactの受領記録。"""

    plan_sha256: str
    role: str
    seeds: tuple[int, ...]
    manifest_sha256: str
    capture_manifest_sha256: str
    capture_payload_sha256: str
    capture_rows: int
    results_sha256: str
    hanchans: int


class _ResultsWriter:
    """結果rowを新規fileへ1行ずつ追記し、bytes・行数・SHA-256を数える。"""

    def __init__(self, path: Path) -> None:
        self.rows = 0
        self.bytes = 0
        self._hash = hashlib.sha256()
        self._stream = path.open("xb")

    def write(self, line: str) -> None:
        data = line.encode("utf-8")
        self._stream.write(data)
        self._hash.update(data)
        self.bytes += len(data)
        self.rows += 1

    def close(self) -> None:
        if not self._stream.closed:
            self._stream.close()

    def info(self) -> dict:
        return {
            "bytes": self.bytes,
            "file": RESULTS_FILENAME,
            "rows": self.rows,
            "sha256": self._hash.hexdigest(),
        }


def _line(value: dict) -> str:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )


def _digest_lines(values) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(_line(value).encode("utf-8"))
    return digest.hexdigest()


def _record_row(record) -> dict:
    return {
        "identity": record.identity,
        "pre_draw": record.pre_draw,
        "realized": record.realized,
        "schema": ROW_SCHEMA,
    }


def _schedule(seeds) -> list[tuple[int, int]]:
    return [(seed, placement) for seed in seeds for placement in range(PLACEMENTS)]


def _plan_fields(plan: CorrectionPlan, role: str) -> dict:
    return {
        "participants": dict(plan.participants),
        "plan_sha256": plan.sha256,
        "protocol_id": plan.protocol_id,
        "revisions": dict(plan.revisions),
        "role": role,
        "rules_digest": RULES_DIGEST,
        "seeds": list(plan.seeds(role)),
        "value_definition": value_definition(plan.protocol_id),
    }


def _require_role(plan: CorrectionPlan, role: str) -> None:
    if not isinstance(plan, CorrectionPlan):
        raise PairedRunError("plan must be a CorrectionPlan read back from its file")
    if role not in ROLES:
        raise PairedRunError(f"role must be one of {ROLES}")


def produce_paired_split(
    destination: Path,
    plan: CorrectionPlan,
    role: str,
    *,
    participants: Mapping[str, participant_binding.ParticipantSource],
    access: str,
    retention: str,
) -> PairedSplitReceipt:
    """planのsplit roleの全seed × 6配置を1回ずつ実行し、paired artifactを書く。

    `participants`は`{"candidate": ParticipantSource, "incumbent": ParticipantSource}`。
    実行前に、そこから作り直したbindingと測った実行環境がplanと一致することを要求する
    （一致しなければ1半荘も実行しない）。Policyは各半荘・各席ごとに新しく作る。

    1半荘ずつstagingへ追記し、公開の前後で`verify_paired_split`にかけた受領記録を
    返す（全件を読み戻さない）。公開前の失敗ではdestinationを作らない。公開後の検査に
    失敗した場合は受領記録を返さず`PairedRunError`にし、destinationは削除しない。
    1つのdestinationへの書き手は1つだけとする。
    """
    destination = Path(destination)
    _require_role(plan, role)
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    for text, name in ((access, "access"), (retention, "retention")):
        if type(text) is not str or not text.strip():
            raise PairedRunError(f"{name} must be a non-empty string")
    bindings = dict(plan.participants)
    require_endpoint_participants(plan.protocol_id, bindings)
    makers = participant_binding.require_participants(bindings, participants)
    measured = participant_binding.measure_environment()
    if measured != dict(plan.revisions):
        differing = sorted(k for k in measured if measured[k] != plan.revision(k))
        raise ParticipantBindingError(
            f"the execution environment differs from the plan ({differing})"
        )

    capture_hanchan = capture_live_draw_hanchan
    if plan.protocol_id == RR_POINTS_PROTOCOL_ID:
        capture_hanchan = partial(capture_live_draw_hanchan, rules=locked_rules())

    schedule = _schedule(plan.seeds(role))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with staged_artifact_directory(destination) as staging:
        capture_dir = staging / CAPTURE_DIRNAME
        capture_dir.mkdir()
        # 開いたfileはstagingのcleanupより前に必ず閉じる。片方のopen / closeが
        # 失敗しても、開いている他方のcloseを試みる（ExitStackは例外を連鎖して残す）。
        with ExitStack() as handles:
            stream = LiveDrawCaptureStream(
                capture_dir,
                plan=schedule,
                arena_revision=plan.revision("arena"),
                engine_revision=plan.revision("engine"),
                rules=RULES_DIGEST,
                access=access,
                retention=retention,
            )
            handles.callback(stream.close)
            results = _ResultsWriter(staging / RESULTS_FILENAME)
            handles.callback(results.close)
            entries = [
                _run_hanchan(
                    seed, placement, plan, makers, stream, results, capture_hanchan
                )
                for seed, placement in schedule
            ]
            capture = stream.finish()
        manifest = {
            **_plan_fields(plan, role),
            "access": access,
            "capture": {
                "directory": CAPTURE_DIRNAME,
                "manifest_sha256": sha256_bytes(
                    (capture_dir / CAPTURE_MANIFEST_FILENAME).read_bytes()
                ),
                "payload_sha256": capture.manifest["payload"]["sha256"],
            },
            "hanchans": entries,
            "information_class": INFORMATION_CLASS,
            "results": results.info(),
            "retention": retention,
            "schema": PAIRED_SCHEMA,
        }
        write_new_artifact_file(
            staging / PAIRED_MANIFEST_FILENAME, canonical_json_text(manifest)
        )
        staged = verify_paired_split(staging, plan)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(
                f"destination appeared before publishing: {destination}"
            )
    try:
        published = verify_paired_split(destination, plan)
    except PairedRunError as error:
        raise PairedRunError(
            f"the published paired artifact failed verification: {error}"
        ) from error
    if published != staged:
        raise PairedRunError("the published paired artifact differs from the staging")
    return published


def _run_hanchan(
    seed: int,
    placement: int,
    plan: CorrectionPlan,
    makers: Mapping[str, object],
    stream: LiveDrawCaptureStream,
    results: _ResultsWriter,
    capture_hanchan,
) -> dict:
    """1半荘を実行して追記し、manifestの半荘entryだけを返す（重いobjectを手放す）。"""
    roles = placement_roles(placement)
    names = ["candidate" if r == ROLE_CANDIDATE else "incumbent" for r in roles]
    policies = {seat: makers[name]() for seat, name in zip(Seat, names, strict=True)}
    calls = dict.fromkeys(Seat, 0)

    def count(seat):
        calls[seat] += 1

    completed, captured = capture_hanchan(
        policies, seed=seed, placement=placement, on_selector_call=count
    )
    counts = tuple(calls[seat] for seat in Seat)
    capture = HanchanCapture(
        match=completed,
        seed=seed,
        placement=placement,
        seats=tuple(
            SeatAssignment(r, plan.policy_identity(name))
            for r, name in zip(roles, names, strict=True)
        ),
        selector_call_counts=counts,
        policy_call_counts=counts,
        round_evidence=None,
    )
    (row,), _, _ = build_records([capture], event_facts_required=False)
    capture_rows_sha256 = stream.append(captured)
    line = _line(row)
    results.write(line)
    return {
        "capture_rows_sha256": capture_rows_sha256,
        "placement": captured.placement,
        "result_row_sha256": sha256_bytes(line.encode("utf-8")),
        "seed": captured.seed,
    }


def _read_paired_manifest(source: Path, plan: CorrectionPlan):
    """file set・paired manifestの全項目とplanとの一致を検査する。"""
    source = Path(source)
    if not isinstance(plan, CorrectionPlan):
        raise PairedRunError("plan must be a CorrectionPlan read back from its file")
    try:
        names = {path.name for path in source.iterdir()}
    except OSError as error:
        raise PairedRunError(f"paired artifact cannot be listed: {error}") from error
    if names != {PAIRED_MANIFEST_FILENAME, CAPTURE_DIRNAME, RESULTS_FILENAME}:
        raise PairedRunError("paired artifact file set is invalid")
    manifest, manifest_sha256 = read_canonical_document(
        source / PAIRED_MANIFEST_FILENAME, PairedRunError
    )
    if set(manifest) != _FIELDS or manifest["schema"] != PAIRED_SCHEMA:
        raise PairedRunError("paired manifest fields / schema are invalid")
    if manifest["information_class"] != INFORMATION_CLASS:
        raise PairedRunError("paired manifest information class is invalid")
    role = manifest["role"]
    if role not in ROLES:
        raise PairedRunError("paired manifest role is unknown")
    expected = _plan_fields(plan, role)
    for field, value in expected.items():
        if manifest[field] != value:
            raise PairedRunError(f"paired manifest {field} differs from the plan")
    capture_info = manifest["capture"]
    if type(capture_info) is not dict or set(capture_info) != _CAPTURE_FIELDS:
        raise PairedRunError("paired manifest capture fields are invalid")
    if capture_info["directory"] != CAPTURE_DIRNAME:
        raise PairedRunError("paired manifest capture directory is invalid")
    return manifest, manifest_sha256, role, _schedule(plan.seeds(role))


def _check_capture_manifest(
    source: Path, manifest: dict, capture_manifest: dict, schedule, plan
) -> str:
    """captureのmanifestをpaired manifest・planと照合し、manifestのSHA-256を返す。"""
    capture_info = manifest["capture"]
    capture_sha256 = sha256_bytes(
        (source / CAPTURE_DIRNAME / CAPTURE_MANIFEST_FILENAME).read_bytes()
    )
    if capture_sha256 != capture_info["manifest_sha256"]:
        raise PairedRunError("capture manifest differs from the paired manifest")
    if capture_manifest["payload"]["sha256"] != capture_info["payload_sha256"]:
        raise PairedRunError("capture payload differs from the paired manifest")
    if [tuple(item) for item in capture_manifest["plan"]] != schedule:
        raise PairedRunError("capture plan differs from the plan split")
    producer = capture_manifest["producer"]
    if (producer["arena_revision"], producer["engine_revision"]) != (
        plan.revision("arena"),
        plan.revision("engine"),
    ):
        raise PairedRunError("capture producer revisions differ from the plan")
    if capture_manifest["rules"] != RULES_DIGEST:
        raise PairedRunError("capture rules differ from the plan")
    if (capture_manifest["access"], capture_manifest["retention"]) != (
        manifest["access"],
        manifest["retention"],
    ):
        raise PairedRunError(
            "capture access / retention differ from the paired manifest"
        )
    return capture_sha256


def _result_rows(source: Path, manifest: dict, schedule, plan):
    """結果rowを検査して1行ずつ返す（`(line, row)`）。全体を保持しない。

    1回目の読込でbytes・SHA-256・UTF-8・行数（`str.splitlines`の意味）を検査し、
    2回目の読込で各行のparse・canonical・行検査・planの順序・participantを検査する。
    """
    results_info = manifest["results"]
    if type(results_info) is not dict or set(results_info) != _RESULTS_FIELDS:
        raise PairedRunError("paired manifest results fields are invalid")
    if results_info["file"] != RESULTS_FILENAME:
        raise PairedRunError("paired manifest results file is invalid")
    path = source / RESULTS_FILENAME
    digest = hashlib.sha256()
    size = 0
    count = 0
    decode_error = None
    with path.open("rb") as stream:
        for raw in stream:
            digest.update(raw)
            size += len(raw)
            if decode_error is None:
                try:
                    count += len(raw.decode("utf-8").splitlines())
                except UnicodeError as error:
                    decode_error = error
    if size != results_info["bytes"] or digest.hexdigest() != results_info["sha256"]:
        raise PairedRunError("results bytes / sha256 differ from the paired manifest")
    if decode_error is not None:
        raise PairedRunError(f"results cannot be parsed: {decode_error}")
    if count != results_info["rows"] or count != len(schedule):
        raise PairedRunError("results row count differs")

    digest = hashlib.sha256()
    index = 0
    with path.open("rb") as stream:
        for raw in stream:
            digest.update(raw)
            for line in raw.decode("utf-8").splitlines(keepends=True):
                try:
                    row = parse_json_text(line)
                except ValueError as error:
                    raise PairedRunError(
                        f"results cannot be parsed: {error}"
                    ) from error
                if type(row) is not dict or _line(row) != line:
                    raise PairedRunError("results rows must be canonical JSON objects")
                try:
                    row = validate_hanchan_row(row, AABB_LAYOUT)
                except KyokuRecordError as error:
                    raise PairedRunError(f"result row is invalid: {error}") from error
                if (row["seed"], row["placement"]) != schedule[index]:
                    raise PairedRunError("result rows differ from the plan split")
                for assignment in row["seats"]:
                    name = (
                        "candidate"
                        if assignment["role"] == ROLE_CANDIDATE
                        else "incumbent"
                    )
                    if assignment["policy_identity"] != plan.policy_identity(name):
                        raise PairedRunError(
                            f"seed {row['seed']} placement {row['placement']}: "
                            "participant differs from the plan"
                        )
                index += 1
                yield line, row
    if digest.hexdigest() != results_info["sha256"]:
        raise PairedRunError("results changed while they were read")


def _check_hanchan_entries(manifest: dict, schedule, capture_digests, result_digests):
    """同じ実行のbinding（半荘ごとのcapture行・結果rowのdigest）を検査する。"""
    hanchans = manifest["hanchans"]
    if type(hanchans) is not list or len(hanchans) != len(schedule):
        raise PairedRunError("paired manifest hanchans are invalid")
    for entry, key, capture_digest, result_digest in zip(
        hanchans, schedule, capture_digests, result_digests, strict=True
    ):
        if type(entry) is not dict or set(entry) != _HANCHAN_FIELDS:
            raise PairedRunError("paired manifest hanchan fields are invalid")
        if (entry["seed"], entry["placement"]) != key:
            raise PairedRunError("paired manifest hanchans differ from the plan split")
        if entry["capture_rows_sha256"] != capture_digest:
            raise PairedRunError(f"{key}: capture rows are not the paired run")
        if entry["result_row_sha256"] != result_digest:
            raise PairedRunError(f"{key}: result row is not the paired run")


def read_paired_split(source: Path, plan: CorrectionPlan) -> PairedSplit:
    """paired artifactをstrictに読み戻し、planとの一致と同じ実行のbindingを検査する。"""
    source = Path(source)
    manifest, manifest_sha256, role, schedule = _read_paired_manifest(source, plan)
    try:
        capture = read_live_draw_capture(source / CAPTURE_DIRNAME)
    except LiveDrawCaptureError as error:
        raise PairedRunError(f"capture is invalid: {error}") from error
    _check_capture_manifest(source, manifest, capture.manifest, schedule, plan)

    rows = [row for _, row in _result_rows(source, manifest, schedule, plan)]
    by_key: dict[tuple[int, int], list[dict]] = {key: [] for key in schedule}
    for record in capture.records:
        by_key[(record.identity["seed"], record.identity["placement"])].append(
            _record_row(record)
        )
    _check_hanchan_entries(
        manifest,
        schedule,
        [_digest_lines(by_key[key]) for key in schedule],
        [_digest_lines([row]) for row in rows],
    )
    return PairedSplit(
        plan_sha256=plan.sha256,
        role=role,
        seeds=tuple(plan.seeds(role)),
        manifest_sha256=manifest_sha256,
        capture=capture,
        rows=tuple(rows),
        protocol_id=plan.protocol_id,
    )


def verify_paired_split(source: Path, plan: CorrectionPlan) -> PairedSplitReceipt:
    """`read_paired_split`と同じ検査を、行を保持せずに行い、受領記録を返す（#605）。

    captureは`verify_live_draw_capture`で1行ずつ検査し、半荘ごとのcapture行の
    digestはcaptureのmanifestの件数で境界を決めて確定する（0行の半荘も含む）。
    結果rowも1行ずつ検査する。保持するのは半荘ごとのdigestだけである。
    """
    source = Path(source)
    manifest, manifest_sha256, role, schedule = _read_paired_manifest(source, plan)
    try:
        capture = verify_live_draw_capture(source / CAPTURE_DIRNAME)
    except LiveDrawCaptureError as error:
        raise PairedRunError(f"capture is invalid: {error}") from error
    capture_sha256 = _check_capture_manifest(
        source, manifest, capture.manifest, schedule, plan
    )
    result_digests = [
        sha256_bytes(line.encode("utf-8"))
        for line, _ in _result_rows(source, manifest, schedule, plan)
    ]
    _check_hanchan_entries(
        manifest, schedule, capture.hanchan_rows_sha256, result_digests
    )
    return PairedSplitReceipt(
        plan_sha256=plan.sha256,
        role=role,
        seeds=tuple(plan.seeds(role)),
        manifest_sha256=manifest_sha256,
        capture_manifest_sha256=capture_sha256,
        capture_payload_sha256=capture.manifest["payload"]["sha256"],
        capture_rows=capture.manifest["payload"]["rows"],
        results_sha256=manifest["results"]["sha256"],
        hanchans=len(schedule),
    )


__all__ = [
    "CAPTURE_DIRNAME",
    "PAIRED_MANIFEST_FILENAME",
    "PAIRED_SCHEMA",
    "RESULTS_FILENAME",
    "PairedRunError",
    "PairedSplit",
    "PairedSplitReceipt",
    "produce_paired_split",
    "read_paired_split",
    "verify_paired_split",
]
