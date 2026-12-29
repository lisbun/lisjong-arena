"""教師bot 2席 対 lisjong Policy 2席の1ブロック（同じseedの6配置）と、その保存・検査。

```text
BlockSpec（実行前に固定） --digest--> すべての記録
run_block / run_planned_block（公開の入口。中身は同じ）
  保存先を作り、実行IDを started.json に固定
  -> 半荘ごとに、終わった時点の記録のdigestを取る
  -> 一時directoryに、受領記録 receipt.json を含めてすべて書き、読み直して照合
  -> 名前を outcome/ に変えて公開
  途中で止まれば、理由だけを入れたdirectoryを、同じ名前 outcome/ に変える
```

- **結果と停止は、同じ名前 ``outcome/`` を1回だけ取り合う。** 中身のあるdirectoryへの名前の変更は
  OSが拒むので、先に決まった方だけが残る。両方が残ることも、停止の後に成功を返すこともない。

- roleは **A＝教師、B＝lisjong Policy**。配置表・D・局単位recordの検査は、engine版AABB
  （``heuristic_candidate_engine_aabb``）のものをそのまま使う。
- 席ごと・半荘ごとに、新しいbot processと新しいPolicyを作る。
- 1つの半荘でも止まれば、ブロック全体を止める。飛ばしたり、やり直したりしない。使った保存先は、
  止まった後も、processが強制終了した後も、二度と使えない。
- 単独の ``run_block`` で使えるseedは、既知の開発用seedだけ。ほかのseedは、段階Aの計画
  （``stage_a_plan``）に束ねた条件でしか使えず、``stage_a`` が計画と台帳を確かめてから実行する。
"""

import contextlib
import platform
import secrets
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from lisjong_engine.driver import ActionSelector, run_hanchan
from lisjong_engine.match_state import CompletedMatch, MatchState
from lisjong_engine.seat import Seat
from lisjong_engine.selector_decision import SelectorDecisionCommit

from lisjong_arena._artifact_io import (
    canonical_json_text,
    parse_json_text,
    sha256_bytes,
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
    Participant,
    parse_participant,
    require_hex,
    resolve_factory,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    HanchanCapture,
    RecordBindings,
    VerifiedKyokuRecords,
    build_records,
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
from .rules import ENGINE_REVISION, RULES, stage_a_rules
from .sandbox import (
    SYSTEM_FILES,
    ExternalBot,
    SandboxedBot,
    content_sha256,
    own_scope,
)
from .seat import TeacherSeat, require_same_replies

PROTOCOL_ID = "arena-miai-teacher-hanchan-v1"
SPEC_SCHEMA = "arena-miai-teacher-block-spec-v3"
MANIFEST_SCHEMA = "arena-miai-teacher-block-manifest-v1"
TEACHER_SEAT_SCHEMA = "arena-miai-teacher-seat-v1"
START_SCHEMA = "arena-miai-teacher-start-v1"
RECEIPT_SCHEMA = "arena-miai-teacher-receipt-v1"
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
    manifest_schema="arena-miai-teacher-record-manifest-v2",
    rules=RULES,
)

STARTED_FILENAME = "started.json"
RECEIPT_FILENAME = "receipt.json"
STOPPED_FILENAME = "stopped.json"
OUTCOME_DIRNAME = "outcome"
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
        "run_id",
        "schema",
        "seat",
        "seed",
        "transcript",
        "usage",
    }
)
_MANIFEST_FIELDS = frozenset(
    {
        "protocol",
        "records_manifest_sha256",
        "run_id",
        "schema",
        "spec_digest",
        "teacher_seats",
    }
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
    plan_digest: str | None = None
    """段階Aの計画から作った時の、計画のdigest。単独の動作確認では ``None``。"""

    def __post_init__(self) -> None:
        if self.plan_digest is not None:
            require_hex(self.plan_digest, 64, "plan_digest")
        elif self.seed not in DEVELOPMENT_SEEDS:
            raise ValueError("only the known development seeds are accepted")
        parse_participant(self.policy.to_document(), "policy")
        require_hex(self.arena_revision, 40, "arena_revision")
        provenance = self.environment["arena"]["provenance"]
        if provenance["lisjong_engine_revision"] != ENGINE_REVISION:
            raise ValueError("the environment has another lisjong-engine revision")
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
            "plan_digest": self.plan_digest,
            "protocol": PROTOCOL_ID,
            "replay_placements": list(self.replay_placements),
            "rules": RULES,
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
            "sandbox_files": {
                name: content_sha256(Path(name).resolve()) for name in SYSTEM_FILES
            },
            "systemd": systemd[1],
        },
    }


# ---------------------------------------------------------------------------
# 1半荘
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlayedHanchan:
    """終わった1半荘。``digest`` は、終わった時点の中身と、実行ID・specを束ねる。"""

    run_id: str
    spec_digest: str
    capture: HanchanCapture
    teacher_seats: tuple[dict, ...]
    digest: str


def hanchan_digest(
    run_id: str,
    spec_digest: str,
    hanchan: Mapping,
    events: Mapping,
    teacher_seats: Sequence[Mapping],
) -> str:
    """局単位record（第1・2層）と教師の記録を、保存する行のまま1つに束ねる。"""
    return document_identity(
        {
            "event_facts": events,
            "hanchan": hanchan,
            "run_id": run_id,
            "spec_digest": spec_digest,
            "teacher_seats": list(teacher_seats),
        }
    )


def seal_hanchan(
    run_id: str, spec_digest: str, capture: HanchanCapture, rows: Sequence[dict]
) -> PlayedHanchan:
    hanchans, events, _ = build_records(
        [capture], event_facts_required=True, layout=LAYOUT
    )
    digest = hanchan_digest(run_id, spec_digest, hanchans[0], events[0], rows)
    return PlayedHanchan(run_id, spec_digest, capture, tuple(rows), digest)


@contextlib.contextmanager
def at_seat(placement: int, seat: int | None, transcript: Sequence = ()):
    """停止した場所と、その席から見えた直前のやり取りを理由に添える。"""
    try:
        yield
    except TeacherStop as stop:
        stop.context.setdefault("placement", placement)
        stop.context.setdefault("seat", seat)
        stop.context.setdefault("lines", [list(x) for x in transcript[-STOP_LINES:]])
        raise


@dataclass(frozen=True, slots=True)
class PlayedSeats:
    """終わった対局と、教師の席ごとの ``decision_lines``・``transcript``・``usage``。"""

    match: CompletedMatch
    evidence: tuple[object, ...]
    calls: tuple[int, int, int, int]
    teachers: dict[int, dict]


def play_with_teachers(
    bot: ExternalBot,
    placement: int,
    match: MatchState,
    other_seat: Callable[[int, Seat], ActionSelector],
    *,
    owner: str | None,
    check: Callable[[], None],
    on_delivery: Callable[[tuple], None] = lambda items: None,
    on_commit: Callable[[SelectorDecisionCommit, int], None] | None = None,
) -> PlayedSeats:
    """教師の2席に隔離した新しいprocessを1つずつ使い、``match`` を終わりまで進める。

    残りの席は ``other_seat`` が作る。``on_commit`` には、engineが適用した手と、終わった局の数を渡す。
    """
    limits = bot.limits
    roles = placement_roles(placement)
    calls = [0, 0, 0, 0]
    selectors = {}
    teachers: dict[int, TeacherSeat] = {}
    processes: dict[int, SandboxedBot] = {}
    startup_cpu: dict[int, int] = {}
    evidence: list = []

    def counted(index: int, select, transcript: Sequence):
        def call(observation, options):
            check()
            calls[index] += 1
            with at_seat(placement, index, transcript):
                return select(observation, options)

        return call

    def deliver(items: tuple) -> None:
        for teacher in teachers.values():
            teacher.on_delivery(items)
        on_delivery(items)

    def committed(commit: SelectorDecisionCommit) -> None:
        on_commit(commit, len(evidence))

    with contextlib.ExitStack() as running:
        # 最後に抜けるので、processの回収に失敗した時にも半荘の番号が付く
        running.enter_context(at_seat(placement, None))
        for index, seat in enumerate(SEATS):
            if roles[index] == ROLE_POLICY:
                selectors[seat] = counted(index, other_seat(index, seat), ())
                continue
            with at_seat(placement, index):
                process = running.enter_context(SandboxedBot(bot, index, owner))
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
        completed = run_hanchan(
            match,
            selectors,
            on_delivery=deliver,
            on_round_evidence_complete=evidence.append,
            on_selector_decision_commit=None if on_commit is None else committed,
        )
        rows = {}
        for index, teacher in teachers.items():
            with at_seat(placement, index, teacher.transcript):
                teacher.close()
                usage = processes[index].usage()
                processes[index].finish()
            rows[index] = {
                "decision_lines": teacher.decision_lines,
                "transcript": [list(pair) for pair in teacher.transcript],
                "usage": {
                    **usage,
                    "slowest_reply_milliseconds": round(
                        teacher.slowest_reply_seconds * 1_000
                    ),
                    "startup_cpu_microseconds": startup_cpu[index],
                },
            }
    return PlayedSeats(completed, tuple(evidence), tuple(calls), rows)


def play_hanchan(
    spec: BlockSpec,
    placement: int,
    run_id: str,
    check: Callable[[], None] = lambda: None,
) -> PlayedHanchan:
    """1半荘を実行する。教師の席ごとに、隔離した新しいprocessを1つ使う。

    ``check`` は1判断ごとに呼び、時間切れなど、外の理由で止めるべき時に例外を上げる。
    """
    limits = spec.teacher.limits
    # 段階Aでは、Arena全体が強制終了しても、systemdがbotを止めるようにする
    owner = None if spec.plan_digest is None else own_scope()
    factory = resolve_factory(spec.policy)

    def policy_seat(_index: int, seat: Seat) -> ActionSelector:
        return PolicySeatSelector(seat, factory(**spec.policy.behavior_configuration))

    played = play_with_teachers(
        spec.teacher,
        placement,
        MatchState(seed=spec.seed, rules=stage_a_rules()),
        policy_seat,
        owner=owner,
        check=check,
    )
    rows = [
        {
            **teacher,
            "placement": placement,
            "replayed": placement in spec.replay_placements,
            "run_id": run_id,
            "schema": TEACHER_SEAT_SCHEMA,
            "seat": index,
            "seed": spec.seed,
        }
        for index, teacher in played.teachers.items()
    ]
    for row in rows:
        if row["replayed"]:
            with at_seat(placement, row["seat"], row["transcript"]):
                with SandboxedBot(spec.teacher, row["seat"], owner) as again:
                    require_same_replies(
                        again,
                        row["transcript"],
                        start_seconds=limits.start_seconds,
                        reply_seconds=limits.reply_seconds,
                        check=check,
                    )
                    again.finish()
    capture = HanchanCapture(
        match=played.match,
        seed=spec.seed,
        placement=placement,
        seats=spec.expected_hanchans()[placement].seats,
        selector_call_counts=played.calls,
        # 教師の席は「手として受理した返答の数」。selectorの呼び出し数との一致を要求する
        policy_call_counts=tuple(
            len(played.teachers[index]["decision_lines"])
            if index in played.teachers
            else played.calls[index]
            for index in range(len(SEATS))
        ),
        round_evidence=played.evidence,
    )
    return seal_hanchan(run_id, spec.digest, capture, rows)


# ---------------------------------------------------------------------------
# 1ブロック
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VerifiedBlock:
    """保存物を読み、実行前のspecと実行時の受領記録に照合した結果。強さの判定ではない。"""

    spec_digest: str
    run_id: str
    receipt_sha256: str
    """受領記録のSHA-256。保存物とは別の場所（Issueなど）に残し、読む時に渡す。"""
    records: VerifiedKyokuRecords
    teacher_seats: tuple[dict, ...]


def run_block(
    destination: str | Path, spec: BlockSpec, *, wheel_path: str
) -> VerifiedBlock:
    """既知の開発用seedの6半荘を単独で実行し、検査に通った時だけ公開する。

    ``destination`` はまだ無いdirectory。作ることで、この実行だけのものにする。
    """
    if spec.plan_digest is not None:
        raise ValueError("a planned block runs only as a part of its plan")
    return run_planned_block(destination, spec, wheel_path=wheel_path)


def run_planned_block(
    destination: str | Path,
    spec: BlockSpec,
    *,
    wheel_path: str,
    check: Callable[[], None] = lambda: None,
) -> VerifiedBlock:
    """``run_block`` の中身。計画に束ねた条件では、``stage_a`` だけが使う。

    計画・台帳・全体の上限はここでは見ない。``stage_a`` が先に確かめる。
    """
    destination = Path(destination)
    destination.mkdir()
    run_id = secrets.token_hex(16)
    try:
        write_new_artifact_file(
            destination / STARTED_FILENAME, _started_text(spec, run_id)
        )
        measured = measure_environment(wheel_path)
        if measured != spec.environment:
            raise TeacherStop("environment_mismatch", "the spec has another one")
        provenance = measured["arena"]["provenance"]
        if provenance["lisjong_arena_revision"] != spec.arena_revision:
            raise TeacherStop("environment_mismatch", "another Arena revision")
        if provenance["lisjong_revision"] != spec.policy.lisjong_revision:
            raise TeacherStop("environment_mismatch", "another lisjong revision")
        played = [
            play_hanchan(spec, placement, run_id, check) for placement in PLACEMENTS
        ]
        return _publish(destination, spec, run_id, played)
    except BaseException as error:
        try:
            settle_stop(destination, _stop_document(spec, run_id, error))
        except OSError:
            # 先に決まった結果や停止は上書きしない。どちらでも、成功は返さない
            if not (destination / OUTCOME_DIRNAME).exists():
                raise
        raise


def settle_stop(destination: Path, document: Mapping) -> None:
    """停止を確定する。既に結果か停止が決まっていれば ``OSError``。"""
    with staged_artifact_directory(destination / OUTCOME_DIRNAME) as staging:
        write_new_artifact_file(
            staging / STOPPED_FILENAME, canonical_json_text(document)
        )


def _started_text(spec: BlockSpec, run_id: str) -> str:
    return canonical_json_text(
        {"run_id": run_id, "schema": START_SCHEMA, "spec_digest": spec.digest}
    )


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    """異常と、その元になった異常（新しい順）。"""
    while error is not None:
        yield error
        hidden = error.__suppress_context__
        error = error.__cause__ or (None if hidden else error.__context__)


def stop_reasons(error: BaseException) -> list[dict[str, object]]:
    """起きた順に、すべての異常を残す（元の異常と、その後の回収の失敗など）。"""
    stops = [
        {"context": dict(item.context), "detail": item.detail, "reason": item.reason}
        if isinstance(item, TeacherStop)
        else {
            "context": {},
            "detail": f"{type(item).__name__}: {item}",
            "reason": "internal_error",
        }
        for item in _chain(error)
    ]
    return stops[::-1]


def _stop_document(
    spec: BlockSpec, run_id: str, error: BaseException
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "schema": STOP_SCHEMA,
        "spec_digest": spec.digest,
        "stops": stop_reasons(error),
    }


def _require_started(destination: Path, spec: BlockSpec, run_id: str) -> None:
    """この実行が始めた保存先で、結果も停止もまだ決まっていないこと。"""
    if {item.name for item in destination.iterdir()} != {STARTED_FILENAME}:
        raise TeacherStop("already_settled", "the destination is not only started")
    started = (destination / STARTED_FILENAME).read_text(encoding="utf-8")
    if started != _started_text(spec, run_id):
        raise TeacherStop("already_settled", "another run started here")


def _publish(
    destination: Path, spec: BlockSpec, run_id: str, played: Sequence[PlayedHanchan]
) -> VerifiedBlock:
    """``run_block`` だけが使う。保存したbytesを読み直し、検査に通れば公開する。"""
    _require_started(destination, spec, run_id)
    for item in played:
        # 保存の条件ではなく、対局した時の条件・実行IDと照合する
        if (item.run_id, item.spec_digest) != (run_id, spec.digest):
            raise TeacherStop("foreign_hanchan", "played by another run or spec")
    outcome = destination / OUTCOME_DIRNAME
    try:
        with staged_artifact_directory(outcome) as staging:
            receipt_sha256 = _write_result(staging, spec, run_id, played)
            verified = _read_result(staging, spec, run_id, receipt_sha256)
    except OSError as error:
        if not outcome.exists():
            raise
        raise TeacherStop("already_settled", "the run stopped first") from error
    return verified


def _write_result(
    root: Path, spec: BlockSpec, run_id: str, played: Sequence[PlayedHanchan]
) -> str:
    """結果をすべて書き、受領記録のSHA-256を返す。"""
    rows = [row for item in played for row in item.teacher_seats]
    text = "".join(canonical_line(row) for row in rows)
    records = write_kyoku_records(
        root / RECORDS_DIRNAME,
        [item.capture for item in played],
        producer_revision=spec.arena_revision,
        event_facts_required=True,
        bindings=spec.bindings,
        layout=LAYOUT,
    )
    write_new_artifact_file(root / TEACHER_SEATS_FILENAME, text)
    write_new_artifact_file(
        root / SPEC_FILENAME, canonical_json_text(spec.to_document())
    )
    manifest_text = canonical_json_text(
        {
            "protocol": PROTOCOL_ID,
            "records_manifest_sha256": records.manifest_sha256,
            "run_id": run_id,
            "schema": MANIFEST_SCHEMA,
            "spec_digest": spec.digest,
            "teacher_seats": _payload(text.encode("utf-8"), len(rows)),
        }
    )
    write_new_artifact_file(root / MANIFEST_FILENAME, manifest_text)
    receipt_text = canonical_json_text(
        {
            "hanchans": [item.digest for item in played],
            "manifest_sha256": sha256_bytes(manifest_text.encode("utf-8")),
            "run_id": run_id,
            "schema": RECEIPT_SCHEMA,
            "spec_digest": spec.digest,
        }
    )
    write_new_artifact_file(root / RECEIPT_FILENAME, receipt_text)
    return sha256_bytes(receipt_text.encode("utf-8"))


def _payload(data: bytes, rows: int) -> dict[str, object]:
    return {
        "bytes": len(data),
        "rows": rows,
        "schema": TEACHER_SEAT_SCHEMA,
        "sha256": sha256_bytes(data),
    }


# ---------------------------------------------------------------------------
# 読込と検査
# ---------------------------------------------------------------------------


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise BlockArtifactError(message)


def read_block(
    path: str | Path, spec: BlockSpec, *, receipt_sha256: str
) -> VerifiedBlock:
    """公開済みの保存物を、callerが別に持つ値と照合する。

    ``spec`` は実行前に固定した条件、``receipt_sha256`` は ``run_block`` が返した値。どちらも
    保存物の中からは取らない。止まった実行の保存先は、中身があっても読まない。
    """
    root = Path(path)
    names = {item.name for item in root.iterdir()}
    _require(names == {STARTED_FILENAME, OUTCOME_DIRNAME}, "unexpected artifact files")
    started = parse_json_text((root / STARTED_FILENAME).read_text(encoding="utf-8"))
    _require(
        type(started) is dict
        and started.get("schema") == START_SCHEMA
        and started.get("spec_digest") == spec.digest
        and type(started.get("run_id")) is str,
        "another run started here",
    )
    return _read_result(root / OUTCOME_DIRNAME, spec, started["run_id"], receipt_sha256)


def _read_result(
    root: Path, spec: BlockSpec, run_id: str, receipt_sha256: str
) -> VerifiedBlock:
    names = {item.name for item in root.iterdir()}
    _require(STOPPED_FILENAME not in names, "the run has stopped")
    _require(
        names
        == {
            MANIFEST_FILENAME,
            RECEIPT_FILENAME,
            RECORDS_DIRNAME,
            SPEC_FILENAME,
            TEACHER_SEATS_FILENAME,
        },
        "unexpected artifact files",
    )
    receipt_bytes = (root / RECEIPT_FILENAME).read_bytes()
    _require(sha256_bytes(receipt_bytes) == receipt_sha256, "the receipt is different")
    receipt = parse_json_text(receipt_bytes.decode("utf-8"))
    _require(
        (receipt["schema"], receipt["spec_digest"], receipt["run_id"])
        == (RECEIPT_SCHEMA, spec.digest, run_id),
        "the receipt belongs to another schema, spec or run",
    )
    saved_spec = (root / SPEC_FILENAME).read_text(encoding="utf-8")
    _require(
        saved_spec == canonical_json_text(spec.to_document()), "the spec is different"
    )
    manifest_bytes = (root / MANIFEST_FILENAME).read_bytes()
    _require(
        sha256_bytes(manifest_bytes) == receipt["manifest_sha256"],
        "the manifest differs from the receipt",
    )
    manifest = parse_json_text(manifest_bytes.decode("utf-8"))
    _require(
        type(manifest) is dict and set(manifest) == _MANIFEST_FIELDS,
        "invalid manifest fields",
    )
    _require(
        (manifest["schema"], manifest["protocol"], manifest["spec_digest"])
        == (MANIFEST_SCHEMA, PROTOCOL_ID, spec.digest)
        and manifest["run_id"] == run_id,
        "the manifest belongs to another schema, protocol, spec or run",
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
        _require(row["run_id"] == run_id, "a teacher record belongs to another run")
        _verify_teacher_seat(row, records.hanchans[row["placement"]], spec)
    digests = [
        hanchan_digest(
            run_id,
            spec.digest,
            hanchan,
            events,
            [row for row in rows if row["placement"] == hanchan["placement"]],
        )
        for hanchan, events in zip(records.hanchans, records.event_facts, strict=True)
    ]
    _require(
        digests == receipt["hanchans"],
        "a hanchan differs from the one recorded when it was played",
    )
    return VerifiedBlock(spec.digest, run_id, receipt_sha256, records, tuple(rows))


def _verify_teacher_seat(row: Mapping, hanchan: Mapping, spec: BlockSpec) -> None:
    """やり取りが、同じ半荘の局単位recordと合い、見えない牌を含まないこと。"""
    where = f"placement {row['placement']} seat {row['seat']}"
    _require(row["schema"] == TEACHER_SEAT_SCHEMA, f"{where}: unsupported schema")
    _require(
        row["replayed"] is (row["placement"] in spec.replay_placements),
        f"{where}: the replay differs from the spec",
    )
    verify_usage(row["usage"], where)
    verify_transcript(row, hanchan, where)


def verify_usage(usage: object, where: str) -> None:
    _require(
        type(usage) is dict
        and set(usage) == _USAGE_FIELDS
        and all(type(value) is int and value >= 0 for value in usage.values())
        and usage["startup_cpu_microseconds"] <= usage["cpu_microseconds"],
        f"{where}: invalid usage",
    )


def verify_transcript(row: Mapping, hanchan: Mapping, where: str) -> None:
    """``row`` の ``seat``・``transcript``・``decision_lines`` を調べる。"""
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
    """1ブロックの席の合計点、和了率などの副指標、教師の計算量。採否は判定しない。"""
    return {
        "metrics": summarize_metrics([block.records]),
        "teacher": summarize_teacher(block.teacher_seats),
        "totals": block_totals(block.records.hanchans)[0],
    }


def summarize_metrics(blocks: Sequence[VerifiedKyokuRecords]) -> dict[str, object]:
    """和了率・放銃率・打点・順位など（#439）。``blocks`` は検査済みの、seedの違うブロック。"""
    joined = replace(
        blocks[0],
        hanchans=tuple(row for item in blocks for row in item.hanchans),
        event_facts=tuple(row for item in blocks for row in item.event_facts),
    )
    groups: dict[int, list] = {}
    for index, row in enumerate(joined.hanchans):
        groups.setdefault(row["seed"], []).extend(
            (index, seat, assignment["role"])
            for seat, assignment in enumerate(row["seats"])
        )
    return summarize_seat_groups(
        joined, list(groups.items()), layout=LAYOUT, schema=METRICS_SCHEMA
    )


def summarize_teacher(seats: Sequence[Mapping]) -> dict[str, object]:
    """教師の計算量。1判断あたりのCPU時間には、起動（重みの読込）を含めない。"""
    usages = [row["usage"] for row in seats]
    decisions = sum(len(row["decision_lines"]) for row in seats)
    cpu = sum(x["cpu_microseconds"] - x["startup_cpu_microseconds"] for x in usages)
    return {
        "cpu_microseconds": cpu,
        "decisions": decisions,
        "mean_cpu_seconds_per_decision": cpu / decisions / 1_000_000,
        **{
            name: max(usage[name] for usage in usages)
            for name in (
                "memory_peak_bytes",
                "slowest_reply_milliseconds",
                "startup_cpu_microseconds",
            )
        },
    }


__all__ = [
    "BlockArtifactError",
    "BlockSpec",
    "PROTOCOL_ID",
    "PlayedHanchan",
    "PlayedSeats",
    "ROLE_POLICY",
    "ROLE_TEACHER",
    "VerifiedBlock",
    "at_seat",
    "measure_environment",
    "play_hanchan",
    "play_with_teachers",
    "read_block",
    "run_block",
    "run_planned_block",
    "settle_stop",
    "stop_reasons",
    "summarize_block",
    "summarize_metrics",
    "summarize_teacher",
    "verify_transcript",
    "verify_usage",
]
