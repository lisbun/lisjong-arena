"""新規Learning discard-v1の半荘実行と開発比較（#630）。強さの結果・正式評価ではない。

```text
plan    対局せずにplanを作る（runは同じ入力から同じplan_digestのplanを作る）
run     seedごとにAABBの6配置を、1半荘ずつspawn workerで実行する
          A  Learning ``WorkerPolicy``（親 placement-aware-speed-call、親との比較あり）
          B  placement-aware-speed-call
        半荘・席ごとに新しいPolicyとRust workerを作り、半荘の終わりにworkerの正常終了を
        確かめて回収する。1半荘でも失敗・timeout・環境 / identity不一致・違法行動が
        あれば全体を止め、何も公開しない（stagingから1回のrenameで公開する）
verify  保存物だけからsummaryを再導出して完全一致を確かめる（engine・Policyを起動しない）
```

出力（新しいdirectory）:

```text
plan.json          Learning checkout・worker・モデルのidentity、Arena revision、環境、seed、上限
raw/               局単位record（engine AABBの第1層・第2層。bindingsはplanのdigest）
analysis.json      A席ごとのLearning decision summary（Learning側の値をそのまま保存）
summary.json       件数、seed blockごとの最終点、局指標、Learning指標の合計と率
observations.json  半荘のwall・RSS、席ごとの判断時間、Rust workerのCPU・peak RSS（再導出しない）
```

seedは既使用の開発seed（#472、registry外の472000〜472006）から1〜3個に限り、Seed
Registryのどのallocationとも重ならないことを確かめる。台帳は変更しない。
"""

import os
import re
import time
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from lisjong.policy_contract import execute_policy_with_trace
from lisjong_engine.seat import Seat as EngineSeat

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import (
    ArtifactValidationError,
    canonical_json_text,
    read_json_document,
    staged_artifact_directory,
    write_new_artifact_file,
)
from lisjong_arena._execution_safety import (
    ExecutionSafetyError,
    require_clean_arena_head,
)
from lisjong_arena._shanten_environment import ShantenBackendVerificationError
from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError
from lisjong_arena.heuristic_candidate_engine_aabb.executor import (
    PlayedHanchan,
    current_peak_rss_kib,
    run_tasks,
)
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    ROLE_CANDIDATE,
    ROLE_INCUMBENT,
    ExpectedHanchan,
    SeatAssignment,
    placement_roles,
    verify_schedule,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    INTERNAL_UNITS_PER_POINT,
    RULES_DIGEST,
    SEAT_RESULTS_PER_ROLE_PER_BLOCK,
    locked_rules,
    placement_schedule,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    HanchanCapture,
    RecordBindings,
    read_kyoku_records,
    require_bindings,
    write_kyoku_records,
)
from lisjong_arena.heuristic_candidate_engine_aabb.riichi_response_hanchan import (
    local_environment_document,
)
from lisjong_arena.heuristic_candidate_engine_aabb.secondary_metrics import (
    summarize_secondary_metrics,
)
from lisjong_arena.heuristic_candidate_engine_aabb.statistics import block_totals
from lisjong_arena.lisjong_engine.hanchan import run_policy_hanchan
from lisjong_arena.overall_champion_aabb.lock import document_identity
from lisjong_arena.policy_catalog import POLICY_CATALOG

from .binding import (
    PARENT_POLICY,
    SUMMARY_SCHEMA,
    BoundLearning,
    LearningBindingError,
    LearningSource,
    bind_learning,
    parse_source,
    policy_identity,
)

PLAN_SCHEMA = "arena-learning-discard-development-plan-v1"
ANALYSIS_SCHEMA = "arena-learning-discard-development-analysis-v1"
SUMMARY_DOCUMENT_SCHEMA = "arena-learning-discard-development-summary-v1"
OBSERVATIONS_SCHEMA = "arena-learning-discard-development-observations-v1"
EVALUATION_KIND = "DEVELOPMENT"
OWNER_ISSUE = "lisbun/lisjong-arena#630"
PURPOSE = (
    "development comparison of the lisjong-learning discard-v1 WorkerPolicy (A) "
    "against its parent placement-aware-speed-call (B); not a strength result and "
    "not a formal result"
)
KNOWN_DEVELOPMENT_SEEDS = frozenset(range(472_000, 472_007))
"""#472で使ったregistry外の開発用seed（``docs/engine-aabb-evaluation.md``）。"""
MAX_SEEDS = 3

PLAN_FILENAME = "plan.json"
RAW_DIRNAME = "raw"
ANALYSIS_FILENAME = "analysis.json"
SUMMARY_FILENAME = "summary.json"
OBSERVATIONS_FILENAME = "observations.json"

_PLAN_FIELDS = frozenset(
    {
        "arena_revision",
        "environment",
        "environment_digest",
        "evaluation_kind",
        "execution",
        "learning_source",
        "not_a_strength_result",
        "ordered_seeds",
        "owner_issue",
        "participants",
        "plan_digest",
        "purpose",
        "rules_digest",
        "schema",
    }
)
_SUMMARY_COUNTS = (
    "decisions",
    "model_decisions",
    "parent_compared",
    "parent_disagreements",
)
_EXECUTION_FIELDS = frozenset(
    {
        "score_timeout_seconds",
        "timeout_seconds",
        "wall_seconds",
        "wheel_path",
        "workers",
    }
)
_DIVISOR = SEAT_RESULTS_PER_ROLE_PER_BLOCK * INTERNAL_UNITS_PER_POINT
_HEX40 = re.compile(r"[0-9a-f]{40}")


class LearningDevelopmentError(ValueError):
    """開発比較の入力・保存物が契約に合わない。"""


# ---------------------------------------------------------------------------
# seeds / plan
# ---------------------------------------------------------------------------


def require_development_seeds(values: object, ledger: object) -> tuple[int, ...]:
    """既使用の開発seedから1〜3個、重複なし、Seed Registryのallocationと重ならない。"""
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise LearningDevelopmentError("seeds must be a sequence of ints")
    seeds = tuple(values)
    if (
        not 1 <= len(seeds) <= MAX_SEEDS
        or len(set(seeds)) != len(seeds)
        or any(type(seed) is not int for seed in seeds)
        or not set(seeds) <= KNOWN_DEVELOPMENT_SEEDS
    ):
        raise LearningDevelopmentError(
            f"seeds must be 1 to {MAX_SEEDS} distinct known development seeds "
            "(472000 to 472006)"
        )
    try:
        allocated = seed_registry.allocated_seeds(ledger)
    except seed_registry.SeedRegistryError as error:
        raise LearningDevelopmentError(
            f"seed registry cannot be used: {error}"
        ) from error
    overlap = sorted(set(seeds) & allocated)
    if overlap:
        raise LearningDevelopmentError(
            f"development seeds collide with registry allocations: {overlap}"
        )
    return seeds


def _positive(value: object, kind: type, name: str):
    if type(value) is not kind or not value > 0:
        raise LearningDevelopmentError(f"{name} must be a positive {kind.__name__}")
    return value


def _execution(value: object) -> dict[str, object]:
    if type(value) is not dict or set(value) != _EXECUTION_FIELDS:
        raise LearningDevelopmentError("execution fields do not match the schema")
    _positive(value["score_timeout_seconds"], float, "score_timeout_seconds")
    _positive(value["timeout_seconds"], int, "timeout_seconds")
    _positive(value["wall_seconds"], int, "wall_seconds")
    if type(value["wheel_path"]) is not str or not value["wheel_path"]:
        raise LearningDevelopmentError("wheel_path must be a non-empty string")
    if value["workers"] != 1 or type(value["workers"]) is not int:
        raise LearningDevelopmentError("development runs use exactly one worker")
    return value


def build_plan(
    *,
    source: LearningSource,
    seeds: Sequence[int],
    environment: dict,
    arena_revision: str,
    wheel_path: str,
    timeout_seconds: int,
    wall_seconds: int,
    score_timeout_seconds: float,
) -> dict[str, object]:
    learning = environment.get("learning") if type(environment) is dict else None
    if type(learning) is not dict or learning.get("commit") != source.commit:
        raise LearningDevelopmentError("environment does not bind the learning source")
    payload = {
        "arena_revision": arena_revision,
        "environment": environment,
        "environment_digest": document_identity(environment),
        "evaluation_kind": EVALUATION_KIND,
        "execution": _execution(
            {
                "score_timeout_seconds": score_timeout_seconds,
                "timeout_seconds": timeout_seconds,
                "wall_seconds": wall_seconds,
                "wheel_path": wheel_path,
                "workers": 1,
            }
        ),
        "learning_source": source.to_document(),
        "not_a_strength_result": True,
        "ordered_seeds": list(seeds),
        "owner_issue": OWNER_ISSUE,
        "participants": {
            ROLE_CANDIDATE: policy_identity(learning),
            ROLE_INCUMBENT: PARENT_POLICY,
        },
        "purpose": PURPOSE,
        "rules_digest": RULES_DIGEST,
        "schema": PLAN_SCHEMA,
    }
    return parse_plan({**payload, "plan_digest": document_identity(payload)})


def parse_plan(value: object) -> dict[str, object]:
    """保存済みplanを厳密に検査する（live値・ledgerは見ない）。"""
    if type(value) is not dict or value.get("schema") != PLAN_SCHEMA:
        raise LearningDevelopmentError("unsupported development plan schema")
    if set(value) != _PLAN_FIELDS:
        raise LearningDevelopmentError(
            "development plan fields do not match the schema"
        )
    seeds = value["ordered_seeds"]
    if (
        type(value["arena_revision"]) is not str
        or not _HEX40.fullmatch(value["arena_revision"])
        or value["evaluation_kind"] != EVALUATION_KIND
        or value["not_a_strength_result"] is not True
        or value["purpose"] != PURPOSE
        or value["owner_issue"] != OWNER_ISSUE
        or value["rules_digest"] != RULES_DIGEST
        or type(seeds) is not list
        or not 1 <= len(seeds) <= MAX_SEEDS
        or len(set(seeds)) != len(seeds)
        or any(type(s) is not int or s not in KNOWN_DEVELOPMENT_SEEDS for s in seeds)
    ):
        raise LearningDevelopmentError("development plan identity drifted")
    _execution(value["execution"])
    source = parse_source(value["learning_source"])
    environment = value["environment"]
    learning = environment.get("learning") if type(environment) is dict else None
    if type(learning) is not dict or learning.get("commit") != source.commit:
        raise LearningDevelopmentError("plan environment does not bind the source")
    if value["participants"] != {
        ROLE_CANDIDATE: policy_identity(learning),
        ROLE_INCUMBENT: PARENT_POLICY,
    }:
        raise LearningDevelopmentError("plan participants do not match the binding")
    if value["environment_digest"] != document_identity(environment):
        raise LearningDevelopmentError("plan environment digest mismatch")
    payload = {key: item for key, item in value.items() if key != "plan_digest"}
    if value["plan_digest"] != document_identity(payload):
        raise LearningDevelopmentError("development plan digest mismatch")
    return value


def _schedule(plan: dict) -> list[dict[str, object]]:
    return placement_schedule(plan["ordered_seeds"])


def _bindings(plan: dict) -> RecordBindings:
    return RecordBindings(
        lock_digest=plan["plan_digest"], environment_digest=plan["environment_digest"]
    )


# ---------------------------------------------------------------------------
# one hanchan (spawn worker)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LearningTask:
    """workerへ渡す1半荘分の入力（picklableなdocumentだけを持つ）。"""

    seed: int
    placement: int
    source: dict
    wheel_path: str
    score_timeout_seconds: float


class _SeatPolicy:
    """呼び出し数・判断時間を数えるproxy。Aは ``execute_policy_with_trace`` でLearningの
    summaryへ渡す。行動は変えない（返す行動はselectorの ``execute_policy`` が再検査する）。
    """

    __slots__ = ("policy", "summary", "calls", "seconds", "max_seconds")

    def __init__(self, policy, summary=None) -> None:
        self.policy = policy
        self.summary = summary
        self.calls = 0
        self.seconds = 0.0
        self.max_seconds = 0.0

    def choose_action(self, decision):
        started = time.perf_counter()
        if self.summary is None:
            action = self.policy.choose_action(decision)
        else:
            action = execute_policy_with_trace(self.policy, decision, self.summary)
        elapsed = time.perf_counter() - started
        self.calls += 1
        self.seconds += elapsed
        self.max_seconds = max(self.max_seconds, elapsed)
        return action


def development_environment(source: dict, wheel_path: str) -> dict[str, object]:
    """このprocessの実行環境とLearningのidentity。各半荘で計画時との完全一致を要求する。

    wheelは#591と同じく、pinしたlisjong sourceからbuildしたものを許す
    （``local_environment_document``。SHA-256はplanが束縛し、installed nativeとのbyte一致と
    ``SOURCE_REVISION`` とpinの一致は要求する）。
    """
    bound = bind_learning(parse_source(source))
    return {**local_environment_document(wheel_path), "learning": bound.identity}


def play_task(task: LearningTask, bound: BoundLearning | None = None):
    """1半荘を実行し、capture・Learning analysis・観測値を返す（環境の照合はcaller）。"""
    if bound is None:
        bound = bind_learning(parse_source(task.source))
    roles = placement_roles(task.placement)
    identities = {
        ROLE_CANDIDATE: policy_identity(bound.identity),
        ROLE_INCUMBENT: PARENT_POLICY,
    }
    create_parent = POLICY_CATALOG[PARENT_POLICY].factory
    selector_calls: Counter = Counter()
    completions: list = []
    seats: list[_SeatPolicy] = []
    workers: list = []
    with ExitStack() as stack:
        # 半荘ごと・seatごとに新しいPolicyとworker。成功時は正常終了を要求し、
        # 例外時は残りのworkerもkillして回収する
        for role in roles:
            if role == ROLE_CANDIDATE:
                worker = stack.enter_context(
                    bound.host.WorkerPolicy(
                        create_parent(),
                        bound.model,
                        bound.identity["model_sha256"],
                        (bound.source.worker,),
                        timeout=task.score_timeout_seconds,
                        compare_parent=True,
                    )
                )
                workers.append(worker)
                seats.append(_SeatPolicy(worker, bound.host.DecisionSummary()))
            else:
                workers.append(None)
                seats.append(_SeatPolicy(create_parent()))

        def count_selector(seat: EngineSeat) -> None:
            selector_calls[seat] += 1

        match = run_policy_hanchan(
            dict(zip(EngineSeat, seats, strict=True)),
            seed=task.seed,
            rules=locked_rules(),
            on_round_evidence_complete=completions.append,
            on_selector_call=count_selector,
        )
    capture = HanchanCapture(
        match=match,
        seed=task.seed,
        placement=task.placement,
        seats=tuple(SeatAssignment(role, identities[role]) for role in roles),
        selector_call_counts=tuple(selector_calls[seat] for seat in EngineSeat),
        policy_call_counts=tuple(seat.calls for seat in seats),
        round_evidence=tuple(completions),
    )
    analysis = {
        "placement": task.placement,
        "seats": [
            {
                "role": role,
                "summary": None if seat.summary is None else seat.summary.document(),
            }
            for role, seat in zip(roles, seats, strict=True)
        ],
        "seed": task.seed,
    }
    observed = [
        {
            "decision_seconds_max": seat.max_seconds,
            "decision_seconds_total": seat.seconds,
            "decisions": seat.calls,
            "role": role,
            "worker_usage": None if worker is None else worker.usage,
        }
        for role, seat, worker in zip(roles, seats, workers, strict=True)
    ]
    return capture, analysis, observed


def play_learning_hanchan(task: LearningTask) -> PlayedHanchan:
    """spawn worker内で1半荘を実行する（実engine・実Policy・実Rust worker）。"""
    bound = bind_learning(parse_source(task.source))
    environment = {
        **local_environment_document(task.wheel_path),
        "learning": bound.identity,
    }
    capture, analysis, observed = play_task(task, bound)
    # 最後の半荘でも、実行中のcheckout・worker・モデルの差し替えを見逃さない
    if bind_learning(parse_source(task.source)).identity != bound.identity:
        raise LearningBindingError("the learning binding changed during the hanchan")
    return PlayedHanchan(
        capture,
        environment,
        os.getpid(),
        current_peak_rss_kib(),
        policy_analysis={"analysis": analysis, "observed": observed},
    )


# ---------------------------------------------------------------------------
# analysis / summary
# ---------------------------------------------------------------------------


def _count(value: object, context: str) -> int:
    if type(value) is not int or value < 0:
        raise LearningDevelopmentError(f"{context} must be a non-negative int")
    return value


def _learning_summary(value: object, calls: int, context: str) -> dict:
    """Learningのsummaryの形と、局recordのPolicy呼び出し数との一致だけを確かめる。"""
    if type(value) is not dict or set(value) != {"schema", "routes", *_SUMMARY_COUNTS}:
        raise LearningDevelopmentError(f"{context}: unexpected learning summary")
    if value["schema"] != SUMMARY_SCHEMA:
        raise LearningDevelopmentError(f"{context}: unsupported learning summary")
    counts = {key: _count(value[key], f"{context}.{key}") for key in _SUMMARY_COUNTS}
    routes = value["routes"]
    if (
        type(routes) is not dict
        or not routes
        or any(type(k) is not str for k in routes)
    ):
        raise LearningDevelopmentError(f"{context}: routes must be named counts")
    total = sum(_count(item, f"{context}.routes") for item in routes.values())
    if (
        total != counts["decisions"]
        or counts["decisions"] != calls
        or counts["model_decisions"] > counts["decisions"]
        or counts["parent_compared"] != counts["model_decisions"]
        or counts["parent_disagreements"] > counts["parent_compared"]
    ):
        raise LearningDevelopmentError(f"{context}: learning summary is inconsistent")
    return value


def _learning_totals(plan: dict, analysis: object, hanchans) -> dict[str, object]:
    if (
        type(analysis) is not dict
        or set(analysis) != {"hanchans", "plan_digest", "schema"}
        or analysis["schema"] != ANALYSIS_SCHEMA
        or analysis["plan_digest"] != plan["plan_digest"]
        or type(analysis["hanchans"]) is not list
        or len(analysis["hanchans"]) != len(hanchans)
    ):
        raise LearningDevelopmentError("learning analysis does not belong to the plan")
    totals = dict.fromkeys(_SUMMARY_COUNTS, 0)
    routes: dict[str, int] | None = None
    for entry, row in zip(analysis["hanchans"], hanchans, strict=True):
        context = f"seed {row['seed']} placement {row['placement']}"
        if (
            type(entry) is not dict
            or set(entry) != {"placement", "seats", "seed"}
            or (entry["seed"], entry["placement"]) != (row["seed"], row["placement"])
            or type(entry["seats"]) is not list
            or len(entry["seats"]) != len(row["seats"])
        ):
            raise LearningDevelopmentError(f"{context}: analysis does not match")
        for seat, (item, assignment) in enumerate(
            zip(entry["seats"], row["seats"], strict=True)
        ):
            if (
                type(item) is not dict
                or set(item) != {"role", "summary"}
                or item["role"] != assignment["role"]
            ):
                raise LearningDevelopmentError(f"{context} seat {seat}: role mismatch")
            if item["role"] == ROLE_INCUMBENT:
                if item["summary"] is not None:
                    raise LearningDevelopmentError(
                        f"{context}: B has no learning summary"
                    )
                continue
            summary = _learning_summary(
                item["summary"],
                row["policy_call_counts"][seat],
                f"{context} seat {seat}",
            )
            if routes is None:
                routes = dict.fromkeys(summary["routes"], 0)
            if set(summary["routes"]) != set(routes):
                raise LearningDevelopmentError(f"{context}: route names differ")
            for key in _SUMMARY_COUNTS:
                totals[key] += summary[key]
            for key, item_count in summary["routes"].items():
                routes[key] += item_count

    def rate(numerator: int, denominator: int) -> float | None:
        return None if denominator == 0 else numerator / denominator

    return {
        **totals,
        "model_application_rate": rate(totals["model_decisions"], totals["decisions"]),
        "parent_disagreement_rate": rate(
            totals["parent_disagreements"], totals["parent_compared"]
        ),
        "routes": dict(sorted((routes or {}).items())),
    }


def build_summary(plan: dict, records, analysis: dict) -> dict[str, object]:
    identities = plan["participants"]
    verify_schedule(
        records.hanchans,
        [
            ExpectedHanchan(
                seed=item["seed"],
                placement=item["placement"],
                seats=tuple(
                    SeatAssignment(role, identities[role]) for role in item["roles"]
                ),
            )
            for item in _schedule(plan)
        ],
    )
    require_bindings(records, _bindings(plan))
    if records.producer_revision != plan["arena_revision"]:
        raise LearningDevelopmentError(
            "raw records were not produced by the plan revision"
        )
    blocks = block_totals(records.hanchans)
    differences = [block["difference_internal"] for block in blocks]
    payload = {
        "analysis_digest": document_identity(analysis),
        "blocks": blocks,
        "evaluation_kind": EVALUATION_KIND,
        "event_fact_status": records.event_fact_status.to_value(),
        # (S_A - S_B) / 120: final points per seat-result, positive favours A
        "final_points_difference": {
            "mean_per_seat_result": sum(differences) / (_DIVISOR * len(differences)),
            "per_block": [difference / _DIVISOR for difference in differences],
        },
        "hanchan_count": len(records.hanchans),
        "kyoku_count": sum(len(row["kyokus"]) for row in records.hanchans),
        "learning": _learning_totals(plan, analysis, records.hanchans),
        "not_a_strength_result": True,
        "plan_digest": plan["plan_digest"],
        "raw_manifest_sha256": records.manifest_sha256,
        "schema": SUMMARY_DOCUMENT_SCHEMA,
        "secondary_metrics": summarize_secondary_metrics(records),
    }
    return {**payload, "summary_digest": document_identity(payload)}


# ---------------------------------------------------------------------------
# run / verify
# ---------------------------------------------------------------------------


def prepare_plan(
    *,
    source: LearningSource,
    seeds: Sequence[int],
    wheel_path: str,
    timeout_seconds: int,
    wall_seconds: int,
    score_timeout_seconds: float,
    ledger_path: str | Path = seed_registry.DEFAULT_LEDGER_PATH,
    environment: dict | None = None,
    arena_revision: str | None = None,
) -> dict[str, object]:
    """seed規則・Arena clean HEAD・実行環境とLearningの束縛を確かめてplanを作る（対局しない）。

    ``run`` は同じ入力から同じplanを作る（``plan_digest`` が一致する）。
    """
    try:
        ledger = seed_registry.load_ledger(ledger_path)
    except seed_registry.SeedRegistryError as error:
        raise LearningDevelopmentError(
            f"seed registry cannot be used: {error}"
        ) from error
    seeds = require_development_seeds(seeds, ledger)
    if arena_revision is None:
        try:
            arena_revision = require_clean_arena_head()
        except ExecutionSafetyError as error:
            raise LearningDevelopmentError(str(error)) from error
    if environment is None:
        try:
            environment = development_environment(source.to_document(), wheel_path)
        except (
            ArtifactValidationError,
            OSError,
            ShantenBackendVerificationError,
        ) as error:
            raise LearningDevelopmentError(
                f"execution environment cannot be bound: {error}"
            ) from error
    plan = build_plan(
        source=source,
        seeds=seeds,
        environment=environment,
        arena_revision=arena_revision,
        wheel_path=wheel_path,
        timeout_seconds=timeout_seconds,
        wall_seconds=wall_seconds,
        score_timeout_seconds=score_timeout_seconds,
    )
    return plan


def run_development(
    output_dir: str | Path,
    *,
    source: LearningSource,
    seeds: Sequence[int],
    wheel_path: str,
    timeout_seconds: int,
    wall_seconds: int,
    score_timeout_seconds: float,
    ledger_path: str | Path = seed_registry.DEFAULT_LEDGER_PATH,
    play: Callable[[LearningTask], PlayedHanchan] = play_learning_hanchan,
    environment: dict | None = None,
    arena_revision: str | None = None,
    on_hanchan: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    """seedごとの6配置を実行し、全部そろったときだけ新しいdirectoryへ公開する。"""
    started = time.monotonic()
    output = Path(output_dir)
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"refusing to overwrite: {output}")
    if not output.parent.is_dir():
        raise LearningDevelopmentError("the output parent directory must exist")
    plan = prepare_plan(
        source=source,
        seeds=seeds,
        wheel_path=wheel_path,
        timeout_seconds=timeout_seconds,
        wall_seconds=wall_seconds,
        score_timeout_seconds=score_timeout_seconds,
        ledger_path=ledger_path,
        environment=environment,
        arena_revision=arena_revision,
    )
    environment, arena_revision = plan["environment"], plan["arena_revision"]
    tasks = [
        LearningTask(
            seed=item["seed"],
            placement=item["placement"],
            source=source.to_document(),
            wheel_path=wheel_path,
            score_timeout_seconds=score_timeout_seconds,
        )
        for item in _schedule(plan)
    ]
    deadline = started + wall_seconds
    executed = run_tasks(
        tasks,
        key_fields=("placement",),
        timeout_seconds=timeout_seconds,
        expected_environment=environment,
        play=play,
        on_hanchan=on_hanchan,
        remaining_seconds=lambda: deadline - time.monotonic(),
    )
    analysis = {
        "hanchans": [item.policy_analysis["analysis"] for item in executed],
        "plan_digest": plan["plan_digest"],
        "schema": ANALYSIS_SCHEMA,
    }
    observations = {
        "hanchans": [
            {
                "kyoku_count": len(item.capture.match.history),
                "peak_rss_kib": item.peak_rss_kib,
                "placement": item.capture.placement,
                "seats": item.policy_analysis["observed"],
                "seed": item.capture.seed,
                "wall_seconds": item.wall_seconds,
            }
            for item in executed
        ],
        "plan_digest": plan["plan_digest"],
        "run_wall_seconds": time.monotonic() - started,
        "schema": OBSERVATIONS_SCHEMA,
    }
    with staged_artifact_directory(output) as staging:
        write_new_artifact_file(staging / PLAN_FILENAME, canonical_json_text(plan))
        records = write_kyoku_records(
            staging / RAW_DIRNAME,
            [item.capture for item in executed],
            producer_revision=arena_revision,
            event_facts_required=True,
            bindings=_bindings(plan),
        )
        summary = build_summary(plan, records, analysis)
        for name, document in (
            (ANALYSIS_FILENAME, analysis),
            (SUMMARY_FILENAME, summary),
            (OBSERVATIONS_FILENAME, observations),
        ):
            write_new_artifact_file(staging / name, canonical_json_text(document))
    return summary


def verify_development(output_dir: str | Path) -> dict[str, object]:
    """保存物だけからsummaryを再導出し、記録値との完全一致を確かめる。"""
    output = Path(output_dir)
    try:
        plan = parse_plan(read_json_document(output / PLAN_FILENAME))
        analysis = read_json_document(output / ANALYSIS_FILENAME)
        recorded = read_json_document(output / SUMMARY_FILENAME)
        observations = read_json_document(output / OBSERVATIONS_FILENAME)
    except (ArtifactValidationError, OSError, ValueError) as error:
        raise LearningDevelopmentError(
            f"cannot read development output: {error}"
        ) from error
    if (
        type(observations) is not dict
        or observations.get("schema") != OBSERVATIONS_SCHEMA
        or observations.get("plan_digest") != plan["plan_digest"]
    ):
        raise LearningDevelopmentError("observations do not belong to the plan")
    try:
        records = read_kyoku_records(output / RAW_DIRNAME, event_facts_required=True)
        rederived = build_summary(plan, records, analysis)
    except EngineAabbRecordError as error:
        raise LearningDevelopmentError(f"raw records do not verify: {error}") from error
    if recorded != rederived:
        raise LearningDevelopmentError(
            "development summary differs from the re-derivation"
        )
    return rederived


__all__ = [
    "ANALYSIS_SCHEMA",
    "EVALUATION_KIND",
    "KNOWN_DEVELOPMENT_SEEDS",
    "MAX_SEEDS",
    "OBSERVATIONS_SCHEMA",
    "PLAN_SCHEMA",
    "SUMMARY_DOCUMENT_SCHEMA",
    "LearningDevelopmentError",
    "LearningTask",
    "build_plan",
    "build_summary",
    "development_environment",
    "parse_plan",
    "play_learning_hanchan",
    "play_task",
    "prepare_plan",
    "require_development_seeds",
    "run_development",
    "verify_development",
]
