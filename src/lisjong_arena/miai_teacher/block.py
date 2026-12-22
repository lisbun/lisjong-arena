"""教師bot 2席 対 lisjong Policy 2席の1ブロック（同じseedの6配置）と、その保存・検査。

```text
BlockSpec（実行前に固定） --digest--> 局単位record（#439）のlock_digest
実行 -> 局単位record + 教師の記録（渡した行と返答、CPU、メモリ）
     -> 一時directoryで読み直して検査 -> 公開（途中で止まれば何も公開しない）
```

- roleは **A＝教師、B＝lisjong Policy**。配置表・D・局単位recordの検査は、engine版AABB
  （``heuristic_candidate_engine_aabb``）のものをそのまま使う。
- 席ごと・半荘ごとに、新しいbot processと新しいPolicyを作る。
- 1つの半荘でも止まれば、ブロック全体を止める。飛ばしたり、やり直したりしない。
- ここで使えるseedは、既知の開発用seedだけ。強さの対局に使うseedの予約・並列実行・時間の
  予算・t区間による判定は、まだ実装していない（#654）。
"""

import contextlib
import hashlib
import platform
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from lisjong_engine.driver import run_hanchan
from lisjong_engine.match_state import MatchState

from lisjong_arena._artifact_io import (
    canonical_json_text,
    parse_json_text,
    staged_artifact_directory,
    write_new_artifact_file,
)
from lisjong_arena.heuristic_candidate_engine_aabb.development import DEVELOPMENT_SEEDS
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    AABB_LAYOUT,
    PLACEMENT_CANDIDATE_SEATS,
    ROLE_CANDIDATE,
    ROLE_INCUMBENT,
    ExpectedHanchan,
    SeatAssignment,
    canonical_line,
    placement_roles,
    verify_schedule,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    RULES_DIGEST,
    Participant,
    locked_rules,
    parse_participant,
    require_hex,
    resolve_factory,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    HanchanCapture,
    RecordBindings,
    VerifiedKyokuRecords,
    read_kyoku_records,
    require_bindings,
    write_kyoku_records,
)
from lisjong_arena.heuristic_candidate_engine_aabb.riichi_response_hanchan import (
    local_environment_document,
)
from lisjong_arena.heuristic_candidate_engine_aabb.secondary_metrics import (
    summarize_seat_groups,
)
from lisjong_arena.heuristic_candidate_engine_aabb.statistics import block_totals
from lisjong_arena.lisjong_engine.policy_selector import PolicySeatSelector
from lisjong_arena.overall_champion_aabb.lock import document_identity

from .errors import TeacherStop
from .mjai_replies import NONE_REPLY, parse_reply
from .mjai_stream import OPENING_EVENT, SEATS, WINDS, require_visible
from .sandbox import ExternalBot, SandboxedBot
from .seat import TeacherSeat, require_same_replies

PROTOCOL_ID = "arena-miai-teacher-hanchan-v1"
SPEC_SCHEMA = "arena-miai-teacher-block-spec-v1"
MANIFEST_SCHEMA = "arena-miai-teacher-block-manifest-v1"
TEACHER_SEAT_SCHEMA = "arena-miai-teacher-seat-v1"
STOP_SCHEMA = "arena-miai-teacher-stop-v1"
METRICS_SCHEMA = "arena-miai-teacher-secondary-metrics-v1"

ROLE_TEACHER = ROLE_CANDIDATE
ROLE_POLICY = ROLE_INCUMBENT
PLACEMENTS = range(len(PLACEMENT_CANDIDATE_SEATS))
LAYOUT = replace(
    AABB_LAYOUT,
    protocol_id=PROTOCOL_ID,
    kyoku_record_schema="arena-miai-teacher-kyoku-record-v1",
    event_fact_schema="arena-miai-teacher-event-fact-v1",
    manifest_schema="arena-miai-teacher-record-manifest-v1",
)

MANIFEST_FILENAME = "manifest.json"
SPEC_FILENAME = "spec.json"
TEACHER_SEATS_FILENAME = "teacher-seats.jsonl"
RECORDS_DIRNAME = "records"
STOP_LINES = 40
"""止まった席について残す、直前のやり取りの行数。"""

_USAGE_FIELDS = frozenset(
    {
        "cpu_microseconds",
        "memory_peak_bytes",
        "slowest_reply_milliseconds",
        "startup_cpu_microseconds",
    }
)
_TEACHER_SEAT_FIELDS = frozenset(
    {
        "decision_lines",
        "placement",
        "replayed",
        "schema",
        "seat",
        "seed",
        "transcript",
        "usage",
    }
)
_MANIFEST_FIELDS = frozenset(
    {"protocol", "records_manifest_sha256", "schema", "spec_digest", "teacher_seats"}
)


class BlockArtifactError(ValueError):
    """保存物が、実行前に固定したspecと一致しない。"""


# ---------------------------------------------------------------------------
# spec（実行前に固定する値）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BlockSpec:
    """1ブロックの条件。``digest`` を、すべての保存物に束ねる。"""

    seed: int
    teacher: ExternalBot
    policy: Participant
    arena_revision: str
    environment: Mapping
    """``measure_environment`` が返した、実行するprocessの環境。"""
    replay_placements: tuple[int, ...]
    """対局後に同じ行を渡し直して、返答が同じことを確かめる配置。"""

    def __post_init__(self) -> None:
        if self.seed not in DEVELOPMENT_SEEDS:
            raise ValueError("only the known development seeds are accepted")
        parse_participant(self.policy.to_document(), "policy")
        require_hex(self.arena_revision, 40, "arena_revision")
        if self.policy.policy_identity == self.teacher.identity:
            raise ValueError("the teacher and the policy need different identities")
        replays = self.replay_placements
        if list(replays) != sorted(set(replays)) or not set(replays) <= set(PLACEMENTS):
            raise ValueError("replay_placements must be ordered placements in 0..5")

    def to_document(self) -> dict[str, object]:
        return {
            "arena_revision": self.arena_revision,
            "environment": dict(self.environment),
            "participants": {
                ROLE_TEACHER: self.teacher.to_document(),
                ROLE_POLICY: self.policy.to_document(),
            },
            "protocol": PROTOCOL_ID,
            "replay_placements": list(self.replay_placements),
            "rules_digest": RULES_DIGEST,
            "schema": SPEC_SCHEMA,
            "seed": self.seed,
        }

    @property
    def digest(self) -> str:
        return document_identity(self.to_document())

    @property
    def bindings(self) -> RecordBindings:
        return RecordBindings(
            lock_digest=self.digest,
            environment_digest=document_identity(dict(self.environment)),
        )

    def expected_hanchans(self) -> list[ExpectedHanchan]:
        identities = {
            ROLE_TEACHER: self.teacher.identity,
            ROLE_POLICY: self.policy.policy_identity,
        }
        return [
            ExpectedHanchan(
                seed=self.seed,
                placement=placement,
                seats=tuple(
                    SeatAssignment(role, identities[role])
                    for role in placement_roles(placement)
                ),
            )
            for placement in PLACEMENTS
        ]


def measure_environment(wheel_path: str) -> dict[str, object]:
    """このprocessの実行環境。hostの名前やuserの情報は含めない。"""
    systemd = subprocess.run(
        ["systemctl", "--version"], capture_output=True, check=True, text=True
    ).stdout.split()
    return {
        "arena": local_environment_document(wheel_path),
        "host": {
            "kernel": platform.release(),
            "machine": platform.machine(),
            "systemd": systemd[1],
        },
    }


# ---------------------------------------------------------------------------
# 1半荘
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlayedHanchan:
    capture: HanchanCapture
    teacher_seats: tuple[dict, ...]


@contextlib.contextmanager
def _at(placement: int, seat: int | None, transcript: Sequence = ()):
    """停止した場所と、その席から見えた直前のやり取りを理由に添える。"""
    try:
        yield
    except TeacherStop as stop:
        stop.context.setdefault("placement", placement)
        stop.context.setdefault("seat", seat)
        stop.context.setdefault("lines", [list(x) for x in transcript[-STOP_LINES:]])
        raise


def play_hanchan(spec: BlockSpec, placement: int) -> PlayedHanchan:
    """1半荘を実行する。教師の席ごとに、隔離した新しいprocessを1つ使う。"""
    limits = spec.teacher.limits
    roles = placement_roles(placement)
    calls = [0, 0, 0, 0]
    selectors = {}
    teachers: dict[int, TeacherSeat] = {}
    processes: dict[int, SandboxedBot] = {}
    startup_cpu: dict[int, int] = {}
    evidence: list = []
    factory = resolve_factory(spec.policy)

    def counted(index: int, select, transcript: Sequence):
        def call(observation, options):
            calls[index] += 1
            with _at(placement, index, transcript):
                return select(observation, options)

        return call

    def deliver(items: tuple) -> None:
        for teacher in teachers.values():
            teacher.on_delivery(items)

    with contextlib.ExitStack() as running:
        for index, seat in enumerate(SEATS):
            if roles[index] == ROLE_POLICY:
                policy = factory(**spec.policy.behavior_configuration)
                selectors[seat] = counted(index, PolicySeatSelector(seat, policy), ())
                continue
            with _at(placement, index):
                process = running.enter_context(SandboxedBot(spec.teacher, index))
                teacher = TeacherSeat(
                    seat,
                    process,
                    start_seconds=limits.start_seconds,
                    reply_seconds=limits.reply_seconds,
                )
                teacher.open()
                startup_cpu[index] = process.usage()["cpu_microseconds"]
            teachers[index], processes[index] = teacher, process
            selectors[seat] = counted(index, teacher, teacher.transcript)
        match = run_hanchan(
            MatchState(seed=spec.seed, rules=locked_rules()),
            selectors,
            on_delivery=deliver,
            on_round_evidence_complete=evidence.append,
        )
        rows = []
        for index, teacher in teachers.items():
            with _at(placement, index, teacher.transcript):
                teacher.close()
                usage = processes[index].usage()
                processes[index].finish()
            rows.append(
                {
                    "decision_lines": teacher.decision_lines,
                    "placement": placement,
                    "replayed": placement in spec.replay_placements,
                    "schema": TEACHER_SEAT_SCHEMA,
                    "seat": index,
                    "seed": spec.seed,
                    "transcript": [list(pair) for pair in teacher.transcript],
                    "usage": {
                        **usage,
                        "slowest_reply_milliseconds": round(
                            teacher.slowest_reply_seconds * 1_000
                        ),
                        "startup_cpu_microseconds": startup_cpu[index],
                    },
                }
            )
    for row in rows:
        if row["replayed"]:
            with _at(placement, row["seat"], row["transcript"]):
                with SandboxedBot(spec.teacher, row["seat"]) as again:
                    require_same_replies(
                        again,
                        row["transcript"],
                        start_seconds=limits.start_seconds,
                        reply_seconds=limits.reply_seconds,
                    )
                    again.finish()
    capture = HanchanCapture(
        match=match,
        seed=spec.seed,
        placement=placement,
        seats=spec.expected_hanchans()[placement].seats,
        selector_call_counts=tuple(calls),
        # 教師の席は「手として受理した返答の数」。selectorの呼び出し数との一致を要求する
        policy_call_counts=tuple(
            len(teachers[index].decision_lines) if index in teachers else calls[index]
            for index in range(len(SEATS))
        ),
        round_evidence=tuple(evidence),
    )
    return PlayedHanchan(capture, tuple(rows))


# ---------------------------------------------------------------------------
# 1ブロック
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VerifiedBlock:
    """保存物を読み、実行前のspecと照合した結果。強さの判定ではない。"""

    spec_digest: str
    records: VerifiedKyokuRecords
    teacher_seats: tuple[dict, ...]


def stop_path(destination: Path) -> Path:
    return destination.with_name(f"{destination.name}.stopped.json")


def run_block(
    destination: str | Path, spec: BlockSpec, *, wheel_path: str
) -> VerifiedBlock:
    """6半荘を実行し、検査に通った時だけ保存する。

    止まった時は ``<保存先>.stopped.json`` に理由だけを残し、結果は公開しない。
    """
    destination = Path(destination)
    stopped = stop_path(destination)
    if destination.exists() or stopped.exists():
        raise FileExistsError(f"refusing to overwrite: {destination}")
    if not destination.parent.is_dir():
        raise FileNotFoundError(f"parent directory does not exist: {destination}")
    try:
        measured = measure_environment(wheel_path)
        if measured != spec.environment:
            raise TeacherStop("environment_mismatch", "the spec has another one")
        provenance = measured["arena"]["provenance"]
        if provenance["lisjong_arena_revision"] != spec.arena_revision:
            raise TeacherStop("environment_mismatch", "another Arena revision")
        if provenance["lisjong_revision"] != spec.policy.lisjong_revision:
            raise TeacherStop("environment_mismatch", "another lisjong revision")
        played = [play_hanchan(spec, placement) for placement in PLACEMENTS]
        return write_block(destination, spec, played)
    except BaseException as error:
        write_new_artifact_file(
            stopped, canonical_json_text(_stop_document(spec, error))
        )
        raise


def _stop_document(spec: BlockSpec, error: BaseException) -> dict[str, object]:
    stop = error if isinstance(error, TeacherStop) else None
    return {
        "context": dict(stop.context) if stop else {},
        "detail": stop.detail if stop else f"{type(error).__name__}: {error}",
        "reason": stop.reason if stop else "internal_error",
        "schema": STOP_SCHEMA,
        "spec_digest": spec.digest,
    }


def write_block(
    destination: Path, spec: BlockSpec, played: Sequence[PlayedHanchan]
) -> VerifiedBlock:
    """write-onceで保存する。公開の前に、保存したbytesを読み直して検査する。"""
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(f"refusing to overwrite: {destination}")
    rows = [row for item in played for row in item.teacher_seats]
    text = "".join(canonical_line(row) for row in rows)
    with staged_artifact_directory(destination) as staging:
        records = write_kyoku_records(
            staging / RECORDS_DIRNAME,
            [item.capture for item in played],
            producer_revision=spec.arena_revision,
            event_facts_required=True,
            bindings=spec.bindings,
            layout=LAYOUT,
        )
        write_new_artifact_file(staging / TEACHER_SEATS_FILENAME, text)
        write_new_artifact_file(
            staging / SPEC_FILENAME, canonical_json_text(spec.to_document())
        )
        manifest = {
            "protocol": PROTOCOL_ID,
            "records_manifest_sha256": records.manifest_sha256,
            "schema": MANIFEST_SCHEMA,
            "spec_digest": spec.digest,
            "teacher_seats": _payload(text.encode("utf-8"), len(rows)),
        }
        write_new_artifact_file(
            staging / MANIFEST_FILENAME, canonical_json_text(manifest)
        )
        verified = read_block(staging, spec)
    return verified


def _payload(data: bytes, rows: int) -> dict[str, object]:
    return {
        "bytes": len(data),
        "rows": rows,
        "schema": TEACHER_SEAT_SCHEMA,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


# ---------------------------------------------------------------------------
# 読込と検査
# ---------------------------------------------------------------------------


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise BlockArtifactError(message)


def read_block(path: str | Path, spec: BlockSpec) -> VerifiedBlock:
    """保存物を、callerが持つ実行前のspecと照合する（保存物の中のspecは信用しない）。"""
    root = Path(path)
    names = {MANIFEST_FILENAME, SPEC_FILENAME, TEACHER_SEATS_FILENAME, RECORDS_DIRNAME}
    _require(
        {item.name for item in root.iterdir()} == names, "unexpected artifact files"
    )
    saved_spec = (root / SPEC_FILENAME).read_text(encoding="utf-8")
    _require(
        saved_spec == canonical_json_text(spec.to_document()), "the spec is different"
    )
    manifest = parse_json_text((root / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    _require(
        type(manifest) is dict and set(manifest) == _MANIFEST_FIELDS,
        "invalid manifest fields",
    )
    _require(
        (manifest["schema"], manifest["protocol"], manifest["spec_digest"])
        == (MANIFEST_SCHEMA, PROTOCOL_ID, spec.digest),
        "the manifest belongs to another schema, protocol or spec",
    )
    records = read_kyoku_records(
        root / RECORDS_DIRNAME, event_facts_required=True, layout=LAYOUT
    )
    _require(
        records.manifest_sha256 == manifest["records_manifest_sha256"],
        "the round records are different",
    )
    _require(records.producer_revision == spec.arena_revision, "another Arena revision")
    require_bindings(records, spec.bindings)
    verify_schedule(records.hanchans, spec.expected_hanchans())

    data = (root / TEACHER_SEATS_FILENAME).read_bytes()
    lines = data.decode("utf-8").splitlines()
    _require(
        manifest["teacher_seats"] == _payload(data, len(lines)),
        "the teacher records are different",
    )
    rows = [parse_json_text(line) for line in lines]
    expected = [
        (spec.seed, placement, seat)
        for placement in PLACEMENTS
        for seat, role in enumerate(placement_roles(placement))
        if role == ROLE_TEACHER
    ]
    for row in rows:
        _require(
            type(row) is dict and set(row) == _TEACHER_SEAT_FIELDS,
            "invalid teacher record fields",
        )
    _require(
        [(row["seed"], row["placement"], row["seat"]) for row in rows] == expected,
        "missing, extra, repeated or reordered teacher records",
    )
    for row in rows:
        _verify_teacher_seat(row, records.hanchans[row["placement"]], spec)
    return VerifiedBlock(spec.digest, records, tuple(rows))


def _verify_teacher_seat(row: Mapping, hanchan: Mapping, spec: BlockSpec) -> None:
    """やり取りが、同じ半荘の局単位recordと合い、見えない牌を含まないこと。"""
    where = f"placement {row['placement']} seat {row['seat']}"
    _require(row["schema"] == TEACHER_SEAT_SCHEMA, f"{where}: unsupported schema")
    _require(
        row["replayed"] is (row["placement"] in spec.replay_placements),
        f"{where}: the replay differs from the spec",
    )
    usage = row["usage"]
    _require(
        type(usage) is dict
        and set(usage) == _USAGE_FIELDS
        and all(type(value) is int and value >= 0 for value in usage.values())
        and usage["startup_cpu_microseconds"] <= usage["cpu_microseconds"],
        f"{where}: invalid usage",
    )
    transcript = row["transcript"]
    decisions = row["decision_lines"]
    _require(
        type(transcript) is list
        and all(
            type(pair) is list and len(pair) == 2 and all(type(x) is str for x in pair)
            for pair in transcript
        ),
        f"{where}: invalid transcript",
    )
    _require(
        type(decisions) is list
        and all(type(item) is int for item in decisions)
        and decisions == sorted(set(decisions))
        and all(0 <= item < len(transcript) for item in decisions)
        and len(decisions) == hanchan["policy_call_counts"][row["seat"]],
        f"{where}: the decisions differ from the round records",
    )
    events = [parse_json_text(line) for line, _ in transcript]
    _require(
        len(events) >= 2
        and events[0] == OPENING_EVENT
        and events[-1] == {"type": "end_game"},
        f"{where}: the transcript is not one whole game",
    )
    answered = set(decisions)
    for index, (event, (_, reply)) in enumerate(zip(events, transcript, strict=True)):
        require_visible(event, row["seat"])
        if parse_reply(reply, row["seat"]) != NONE_REPLY:
            _require(index in answered, f"{where}: an unused action at line {index}")
    _verify_rounds(events, hanchan, where)


def _verify_rounds(events: Sequence[Mapping], hanchan: Mapping, where: str) -> None:
    """botへ渡した局の始まりが、recordの局の始まりと順番どおりに一致すること。"""
    recorded = [
        (
            WINDS[kyoku["prevailing_wind"]],
            kyoku["hand_number"],
            kyoku["honba"],
            kyoku["riichi_sticks_before"],
            kyoku["dealer_seat"],
            kyoku["points_before"],
        )
        for kyoku in hanchan["kyokus"]
    ]
    sent = [
        tuple(
            event[name]
            for name in ("bakaze", "kyoku", "honba", "kyotaku", "oya", "scores")
        )
        for event in events
        if event["type"] == "start_kyoku"
    ]
    remaining = iter(recorded)
    # 自席が一度も判断しなかった局は渡していないので、部分列であることを確かめる
    _require(
        bool(sent) and all(item in remaining for item in sent),
        f"{where}: the rounds differ from the round records",
    )


# ---------------------------------------------------------------------------
# 集計
# ---------------------------------------------------------------------------


def summarize_block(block: VerifiedBlock) -> dict[str, object]:
    """席の合計点、和了率などの副指標、教師の計算量。採否は判定しない。"""
    records = block.records
    members = [
        (index, seat, assignment["role"])
        for index, row in enumerate(records.hanchans)
        for seat, assignment in enumerate(row["seats"])
    ]
    seed = records.hanchans[0]["seed"]
    seats = block.teacher_seats
    decisions = sum(len(row["decision_lines"]) for row in seats)
    cpu = sum(
        row["usage"]["cpu_microseconds"] - row["usage"]["startup_cpu_microseconds"]
        for row in seats
    )
    return {
        "metrics": summarize_seat_groups(
            records, [(seed, members)], layout=LAYOUT, schema=METRICS_SCHEMA
        ),
        "teacher": {
            "cpu_microseconds": cpu,
            "decisions": decisions,
            "mean_cpu_seconds_per_decision": cpu / decisions / 1_000_000,
            "memory_peak_bytes": max(
                row["usage"]["memory_peak_bytes"] for row in seats
            ),
            "slowest_reply_milliseconds": max(
                row["usage"]["slowest_reply_milliseconds"] for row in seats
            ),
            "startup_cpu_microseconds": max(
                row["usage"]["startup_cpu_microseconds"] for row in seats
            ),
        },
        "totals": block_totals(records.hanchans)[0],
    }


__all__ = [
    "BlockArtifactError",
    "BlockSpec",
    "PROTOCOL_ID",
    "PlayedHanchan",
    "ROLE_POLICY",
    "ROLE_TEACHER",
    "VerifiedBlock",
    "measure_environment",
    "play_hanchan",
    "read_block",
    "run_block",
    "stop_path",
    "summarize_block",
    "write_block",
]
