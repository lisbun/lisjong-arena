"""#642の実行・検証：plan / run（本評価）/ rehearse（合成）/ verify。

```text
plan      対局せずにplanを作る（runは同じ入力から同じplan_digestのplanを作る）
run       本評価。実際に作ったplanのdigestが承認値と同じときだけ始める。
          live ledgerの未消費RESERVED allocationの10,000 seedを昇順に1開始ずつ。
          各開始で同じ牌山をM2・M0・E・HSの順に進め、最初の50開始はEとHSをもう1回
          走らせて記録・analysisの完全一致を確かめる（統計には入れない）
rehearse  合成牌山（engineのseedを使わない）・合成モデル・実際のHS方策で同じ経路を走らせ、
          費用を測る。Seed Registryを読まない・変えない
verify    保存物だけから結果を再導出して完全一致を確かめ、検証した全fileのSHA-256を返す
          （engine・Policyを起動しない）
```

局の進行・採点・記録は#637の ``environment``、並列実行・完全性の検査・公開・再導出の手順は
#637の ``runner`` を共有し、腕・identity・判定・schemaはこのpackageだけが持つ。1開始でも
失敗・timeout・identity / 環境の不一致・上限超過があれば全体をSTOPし、result.jsonを作らない。

wallの上限は実行中の予備で、全工程（4時間）・全process合計のmemory・swap・生存processの
監督は、外側の起動役がRAW時計とcgroupで行う（実行票で固定）。
"""

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from lisjong_arena._artifact_io import ArtifactValidationError, canonical_json_text
from lisjong_arena._execution_safety import (
    ExecutionSafetyError,
    require_clean_arena_head,
    require_merged_arena_revision,
)
from lisjong_arena.heuristic_candidate_engine_aabb.executor import current_peak_rss_kib
from lisjong_arena.heuristic_candidate_engine_aabb.riichi_response_hanchan import (
    local_environment_document,
)
from lisjong_arena.learning_discard_development.binding import LearningBindingError
from lisjong_arena.learning_one_player_development import runner as shared
from lisjong_arena.learning_one_player_development.environment import (
    MAX_DRAWS,
    ONE_PLAYER_RULES_DIGEST,
    OnePlayerStop,
    one_player_rules,
    play_start,
    seed_wall,
    synthetic_wall,
)
from lisjong_arena.learning_one_player_development.runner import OnePlayerRunError
from lisjong_arena.measurement_allocation_guard import AllocationGuardError
from lisjong_arena.overall_champion_aabb.lock import document_identity

from . import allocation
from .binding import (
    ARMS,
    EXPECTED_REVISIONS,
    MODEL_ARMS,
    PRODUCTION_IDENTITY,
    BoundOnePlayer,
    bind_one_player,
    create_arm,
    parse_source,
    rehearsal_identity,
    require_revisions,
)
from .metrics import MetricsError, rules_document, summarize

PLAN_SCHEMA = "arena-learning-one-player-plan-v2"
RESULT_SCHEMA = "arena-learning-one-player-result-v2"
OBSERVATIONS_SCHEMA = "arena-learning-one-player-observations-v2"
STOPPED_SCHEMA = "arena-learning-one-player-stopped-v2"
PURPOSE = (
    "Learning #29 (S3) one-player comparison of the monzen hand-building arms M2, M0, "
    "E and HS on the same deals; a development comparison that selects a hand-building "
    "model, not a four-player strength, adoption or Stable result"
)
REPEAT_ARMS = ("E", "HS")
REPEAT_STARTS = 50
REHEARSAL_MAX_STARTS = 1000
LIMITS = {
    "min_free_bytes": 1 << 30,
    "output_bytes": 256 << 20,
    "records_bytes": 64 << 20,
    "result_bytes": 1 << 20,
    "rss_kib": 2 << 20,
    "score_timeout_seconds": 5.0,
    "start_timeout_seconds": 120,
    "wall_seconds": 12_600,
}
"""計画v1.1 §3の上限。``records_bytes`` は ``starts.jsonl`` と ``analysis.jsonl`` の
それぞれ。``rss_kib`` は1つのspawn processのpeakと照合する。全process合計の2 GiBは外側の
cgroupが強制する（HSは1判断だけ大きく使うことがあり、peak × workersは実際の合計ではない）。"""
MAX_WORKERS = 4

_REHEARSAL_WEIGHTS = {
    # 向聴差・受入差・種類差を嫌うだけの仮の方策。手が進み、待ち計算・立直を通る
    "M2": (0,) * 8 + (-8, -4, -1) + (0,) * 8,
    # 意味のない固定の重み（#637のリハーサルと同じ並び）
    "M0": tuple(((i * 7) % 11 - 5) * 0.173 for i in range(19)),
}


def rehearsal_models() -> dict[str, bytes]:
    """合成リハーサル用の仮モデル（決定的な定数。M2・M0の実モデルではない）。"""
    return {
        arm: (
            "discard-batch-semantic-v1 " + " ".join(f"{w:.3f}" for w in weights) + "\n"
        ).encode()
        for arm, weights in _REHEARSAL_WEIGHTS.items()
    }


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def arm_starts(starts: int, repeat: int) -> int:
    return len(ARMS) * starts + len(REPEAT_ARMS) * repeat


def _protocol(starts: int, repeat: int) -> dict[str, object]:
    return {
        "arm_starts": arm_starts(starts, repeat),
        "arms": list(ARMS),
        "judgement": rules_document(),
        "max_draws": MAX_DRAWS,
        "protocol": allocation.PROTOCOL,
        "repeat_arms": list(REPEAT_ARMS),
        "repeat_starts": repeat,
        "revisions": dict(EXPECTED_REVISIONS),
        "rules_digest": ONE_PLAYER_RULES_DIGEST,
        "starts": starts,
    }


def build_plan(
    *,
    mode: str,
    source: dict,
    expected_identity: dict,
    environment: dict,
    arena_revision: str,
    wheel_path: str,
    workers: int,
    starts: dict,
) -> dict[str, object]:
    if mode == "production":
        count = allocation.START_COUNT
        if expected_identity != PRODUCTION_IDENTITY:
            raise OnePlayerRunError("production runs bind the production identity")
        if workers != MAX_WORKERS:
            raise OnePlayerRunError(f"production runs use {MAX_WORKERS} workers")
    elif mode == "rehearsal":
        count = starts.get("count")
        if type(count) is not int or not 2 <= count <= REHEARSAL_MAX_STARTS:
            raise OnePlayerRunError("rehearsal starts must be 2 to 1000")
    else:
        raise OnePlayerRunError("mode must be production or rehearsal")
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise OnePlayerRunError(f"workers must be an int from 1 to {MAX_WORKERS}")
    payload = {
        "arena_revision": arena_revision,
        "environment": environment,
        "environment_digest": document_identity(environment),
        "evaluation_kind": "DEVELOPMENT",
        "execution": {**LIMITS, "wheel_path": wheel_path, "workers": workers},
        "expected_identity": expected_identity,
        "learning_source": source,
        "mode": mode,
        "owner_issue": allocation.OWNER_ISSUE,
        "protocol": _protocol(count, min(REPEAT_STARTS, count)),
        "purpose": PURPOSE,
        "schema": PLAN_SCHEMA,
        "starts": starts,
    }
    return {**payload, "plan_digest": document_identity(payload)}


def parse_plan(value: object) -> dict[str, object]:
    """保存済みplanを検査する（live値・ledgerは見ない）。"""
    if type(value) is not dict or value.get("schema") != PLAN_SCHEMA:
        raise OnePlayerRunError("unsupported one-player plan schema")
    payload = {k: v for k, v in value.items() if k != "plan_digest"}
    if value.get("plan_digest") != document_identity(payload):
        raise OnePlayerRunError("one-player plan digest mismatch")
    rebuilt = build_plan(
        mode=value["mode"],
        source=value["learning_source"],
        expected_identity=value["expected_identity"],
        environment=value["environment"],
        arena_revision=value["arena_revision"],
        wheel_path=value["execution"]["wheel_path"],
        workers=value["execution"]["workers"],
        starts=value["starts"],
    )
    if rebuilt != value:
        raise OnePlayerRunError("one-player plan fields drifted from the schema")
    if value["environment"].get("learning") != value["expected_identity"]:
        raise OnePlayerRunError("plan environment does not bind the expected identity")
    parse_source(value["learning_source"])
    try:
        require_revisions(value["environment"])
    except (LearningBindingError, KeyError, AttributeError) as error:
        raise OnePlayerRunError(f"plan environment: {error}") from None
    starts = value["starts"]
    if value["mode"] == "production":
        if (
            type(starts) is not dict
            or starts.get("seeds") != list(allocation.SEEDS)
            or starts.get("seed_domain") != allocation.SEED_DOMAIN
            or starts.get("arena_revision") != value["arena_revision"]
            or starts.get("protocol_revision") != value["arena_revision"]
        ):
            raise OnePlayerRunError("plan seed binding differs from the population")
    elif set(starts) != {"count", "label"} or type(starts["label"]) is not str:
        raise OnePlayerRunError("rehearsal starts need a label and a count")
    return value


def _start_seeds(plan: dict) -> list[int | None]:
    if plan["mode"] == "production":
        return list(plan["starts"]["seeds"])
    return [None] * plan["starts"]["count"]


# ---------------------------------------------------------------------------
# one start (spawn worker)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StartTask:
    """1開始の入力（picklableな値だけ）。"""

    index: int
    seed: int | None
    label: str | None
    repeat: bool
    source: dict
    expected: dict
    wheel_path: str
    score_timeout_seconds: float


_PROCESS: dict[str, object] = {}


def _environment(wheel_path: str, bound: BoundOnePlayer) -> dict:
    environment = {**local_environment_document(wheel_path), "learning": bound.identity}
    require_revisions(environment)
    return environment


def _process_binding(task: StartTask) -> tuple[BoundOnePlayer, dict]:
    """processごとに1回だけbindし、以後は開始ごとにfileのSHA-256を照合する。"""
    key = json.dumps([task.source, task.expected, task.wheel_path], sort_keys=True)
    if _PROCESS.get("key") != key:
        bound = bind_one_player(parse_source(task.source), task.expected)
        _PROCESS.update(
            key=key, bound=bound, environment=_environment(task.wheel_path, bound)
        )
    bound = _PROCESS["bound"]
    for name in ("worker", "m2_model", "m0_model"):
        data = Path(getattr(bound.source, name)).read_bytes()
        if hashlib.sha256(data).hexdigest() != bound.identity[f"{name}_sha256"]:
            raise LearningBindingError(f"{name} changed during the run")
    return bound, _PROCESS["environment"]


def play_start_task(task: StartTask) -> dict[str, object]:
    """spawn worker内で1開始の全腕（と決定性の再実行）を進める。"""
    bound, environment = _process_binding(task)
    return play_bound_start(task, bound, environment)


def play_bound_start(task: StartTask, bound, environment: dict) -> dict[str, object]:
    """束縛済みのhostで1開始を進める（試験はLearningのない偽hostを渡す）。"""
    rules = one_player_rules()
    wall = (
        synthetic_wall(task.label, task.index)
        if task.seed is None
        else seed_wall(task.seed)
    )

    def play(arm):
        summary = bound.host.GateSummary(arm)
        started = shared.time.perf_counter()
        with create_arm(bound, arm, task.score_timeout_seconds) as policy:
            record = play_start(
                policy, summary, wall, match_seed=task.seed, rules=rules
            )
        seconds = shared.time.perf_counter() - started
        analysis = shared._check_analysis(
            summary.document(),
            record["decisions"],
            arm,
            PRODUCTION_IDENTITY["summary_schema"],
        )
        return record, analysis, {"seconds": seconds, "worker_usage": policy.usage}

    records, analyses, observed, repeats = {}, {}, {}, {}
    for arm in ARMS:
        records[arm], analyses[arm], observed[arm] = play(arm)
    if task.repeat:
        for arm in REPEAT_ARMS:
            record, analysis, repeats[arm] = play(arm)
            if record != records[arm] or analysis != analyses[arm]:
                raise OnePlayerStop(f"the repeated {arm} run differs from the first")
    dealt = {
        (r.pop("dealt_shanten"), r.pop("dealt_engine_tenpai")) for r in records.values()
    }
    if len(dealt) != 1:
        raise OnePlayerStop("the arms saw different deals")
    ((shanten, tenpai),) = dealt
    return {
        "analysis": {"arms": analyses, "index": task.index},
        "environment": environment,
        "observed": {
            "arms": observed,
            "index": task.index,
            "peak_rss_kib": current_peak_rss_kib(),
            "pid": os.getpid(),
            "repeats": repeats,
        },
        "start": {
            "arms": records,
            "dealt_engine_tenpai": tenpai,
            "dealt_shanten": shanten,
            "index": task.index,
            "repeated": task.repeat,
            "seed": task.seed,
        },
    }


def _guarded(task: StartTask) -> dict[str, object]:
    """spawn workerの入口。どの失敗も開始番号つきの1つの例外にする（picklable）。"""
    try:
        return play_start_task(task)
    except Exception as error:
        raise OnePlayerStop(
            f"start {task.index}: {type(error).__name__}: {error}"
        ) from None


def _tasks(plan: dict) -> list[StartTask]:
    label = None if plan["mode"] == "production" else plan["starts"]["label"]
    repeat = plan["protocol"]["repeat_starts"]
    return [
        StartTask(
            index=index,
            seed=seed,
            label=label,
            repeat=index < repeat,
            source=plan["learning_source"],
            expected=plan["expected_identity"],
            wheel_path=plan["execution"]["wheel_path"],
            score_timeout_seconds=plan["execution"]["score_timeout_seconds"],
        )
        for index, seed in enumerate(_start_seeds(plan))
    ]


# ---------------------------------------------------------------------------
# observations and result
# ---------------------------------------------------------------------------


def _distribution(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    ordered = sorted(values)

    def rank(q):  # nearest rank
        return ordered[max(0, -(-len(ordered) * q // 100) - 1)]

    return {
        "count": len(values),
        "max": ordered[-1],
        "mean": sum(values) / len(values),
        "p50": rank(50),
        "p95": rank(95),
        "p99": rank(99),
        "total": sum(values),
    }


def _observations(plan: dict, items: list[dict], wall_seconds: float) -> dict:
    """時間・RSS。本評価への外挿は、腕ごとの平均と、実測した並列の効率から作る。"""
    observed = [item["observed"] for item in items]
    per_arm = {
        arm: [
            *(o["arms"][arm]["seconds"] for o in observed),
            *(o["repeats"][arm]["seconds"] for o in observed if arm in o["repeats"]),
        ]
        for arm in ARMS
    }
    usages = [
        o["arms"][arm]["worker_usage"]
        for o in observed
        for arm in MODEL_ARMS
        if o["arms"][arm]["worker_usage"] is not None
    ]
    start_seconds = [
        sum(v["seconds"] for v in (*o["arms"].values(), *o["repeats"].values()))
        for o in observed
    ]
    busy = sum(start_seconds)
    full_busy = None
    if observed:
        full_busy = sum(
            sum(v)
            / len(v)
            * (allocation.START_COUNT + (arm in REPEAT_ARMS) * REPEAT_STARTS)
            for arm, v in per_arm.items()
        )
    workers = plan["execution"]["workers"]
    peaks = [o["peak_rss_kib"] or 0 for o in observed]
    return {
        "arm_seconds": {arm: _distribution(v) for arm, v in per_arm.items()},
        "arm_starts": sum(len(v) for v in per_arm.values()),
        "extrapolation": {
            "arm_starts": arm_starts(allocation.START_COUNT, REPEAT_STARTS),
            "busy_seconds": full_busy,
            "wall_seconds_at_workers": (
                None if not busy else full_busy * wall_seconds / busy
            ),
            "workers": workers,
        },
        "host_rss_estimate_kib": max(peaks, default=0) * workers,
        "plan_digest": plan["plan_digest"],
        "process_peak_rss_kib_max": max(peaks, default=None),
        "processes": len({o["pid"] for o in observed}),
        "run_wall_seconds": wall_seconds,
        "schema": OBSERVATIONS_SCHEMA,
        "start_seconds": _distribution(start_seconds),
        "starts": observed,
        "worker_peak_rss_bytes_max": max(
            (u["peak_rss_bytes"] for u in usages), default=None
        ),
    }


def build_result(plan: dict, starts: list[dict], analyses: list[dict]) -> dict:
    """保存記録から結果を導く（runとverifyで同じ関数）。"""
    shared.require_complete_records(
        starts,
        analyses,
        seeds=_start_seeds(plan),
        repeat=plan["protocol"]["repeat_starts"],
        arms=ARMS,
        summary_schema=PRODUCTION_IDENTITY["summary_schema"],
    )
    try:
        metrics = summarize(starts, [a["arms"] for a in analyses])
    except (KeyError, TypeError, MetricsError) as error:
        raise OnePlayerRunError(f"records do not summarize: {error}") from None
    repeated = sum(s["repeated"] for s in starts)
    payload = {
        "analysis_sha256": hashlib.sha256(shared._jsonl(analyses).encode()).hexdigest(),
        "arm_starts": arm_starts(len(starts), repeated),
        "determinism": {"arms": list(REPEAT_ARMS), "identical_repeats": repeated},
        "metrics": metrics,
        "mode": plan["mode"],
        "plan_digest": plan["plan_digest"],
        "schema": RESULT_SCHEMA,
        "starts_sha256": hashlib.sha256(shared._jsonl(starts).encode()).hexdigest(),
    }
    return {**payload, "result_digest": document_identity(payload)}


# ---------------------------------------------------------------------------
# run / rehearse / verify
# ---------------------------------------------------------------------------


def _bound_environment(source: dict, expected: dict, wheel_path: str) -> dict:
    try:
        bound = bind_one_player(parse_source(source), expected)
        return _environment(wheel_path, bound)
    except (LearningBindingError, ArtifactValidationError, OSError) as error:
        raise OnePlayerRunError(f"cannot bind the execution: {error}") from None
    except Exception as error:  # shanten backend等の検査
        raise OnePlayerRunError(f"cannot bind the environment: {error}") from None


def prepare_production_plan(
    *,
    source: dict,
    wheel_path: str,
    workers: int,
    allocation_identity: str,
    ledger_path: str | Path,
) -> dict[str, object]:
    """本評価のplan（対局しない）。clean・merged Arena revisionとRESERVEDを要求する。"""
    try:
        revision = require_merged_arena_revision(require_clean_arena_head())
        binding = allocation.authorize(ledger_path, allocation_identity, revision)
    except (ExecutionSafetyError, AllocationGuardError) as error:
        raise OnePlayerRunError(str(error)) from None
    return parse_plan(
        build_plan(
            mode="production",
            source=source,
            expected_identity=PRODUCTION_IDENTITY,
            environment=_bound_environment(source, PRODUCTION_IDENTITY, wheel_path),
            arena_revision=revision,
            wheel_path=wheel_path,
            workers=workers,
            starts={**binding, "seeds": list(allocation.SEEDS)},
        )
    )


def prepare_rehearsal_plan(
    *, source: dict, wheel_path: str, workers: int, label: str, count: int
) -> dict[str, object]:
    """合成リハーサルのplan。固定の合成モデル以外を受け付けない。"""
    if source.get("m2_result") is not None or source.get("m0_result") is not None:
        raise OnePlayerRunError("rehearsals bind no training result")
    try:
        data = {
            arm: Path(source[f"{arm.lower()}_model"]).read_bytes() for arm in MODEL_ARMS
        }
        worker = hashlib.sha256(Path(source["worker"]).read_bytes()).hexdigest()
    except OSError as error:
        raise OnePlayerRunError(f"cannot read the rehearsal inputs: {error}") from None
    if data != rehearsal_models():
        raise OnePlayerRunError("rehearsals use the fixed synthetic models only")
    expected = rehearsal_identity(worker, data)
    try:
        revision = require_clean_arena_head()
    except ExecutionSafetyError as error:
        raise OnePlayerRunError(str(error)) from None
    return parse_plan(
        build_plan(
            mode="rehearsal",
            source=source,
            expected_identity=expected,
            environment=_bound_environment(source, expected, wheel_path),
            arena_revision=revision,
            wheel_path=wheel_path,
            workers=workers,
            starts={"count": count, "label": label},
        )
    )


def _require_production_start(plan: dict, ledger_path, approved_digest) -> None:
    """``run_plan`` を直接呼んでも、承認されたplan・計画版・未消費RESERVEDでなければ止める。

    plan digestは入力・identity・環境・seed binding（ledger revisionを含む）の全体を束縛する。
    """
    if approved_digest is None:
        raise OnePlayerRunError("a production run needs the approved plan digest")
    if plan["plan_digest"] != approved_digest:
        raise OnePlayerRunError("the plan is not the approved plan")
    if ledger_path is None:
        raise OnePlayerRunError("a production run needs the live ledger")
    try:
        revision = require_merged_arena_revision(require_clean_arena_head())
        if revision != plan["arena_revision"]:
            raise OnePlayerRunError("the Arena checkout is not the planned revision")
        allocation.require_still_reserved(ledger_path, plan["starts"], revision)
    except (ExecutionSafetyError, AllocationGuardError) as error:
        raise OnePlayerRunError(str(error)) from None


def _after_run(plan: dict, ledger_path, observations: dict, sizes: list[int]):
    """全開始の後に残る停止条件。理由かNoneを返す。"""
    limits = plan["execution"]
    if (observations["process_peak_rss_kib_max"] or 0) > limits["rss_kib"]:
        return "a process exceeded the RSS limit"
    if max(sizes[:2]) > limits["records_bytes"]:
        return "the records exceeded the size limit"
    if sum(sizes) > limits["output_bytes"]:
        return "the output exceeded the size limit"
    if plan["mode"] == "production":
        try:
            if require_clean_arena_head() != plan["arena_revision"]:
                return "the Arena checkout moved during the run"
            allocation.require_still_reserved(
                ledger_path, plan["starts"], plan["arena_revision"]
            )
        except (ExecutionSafetyError, AllocationGuardError) as error:
            return str(error)
    return None


def run_plan(
    plan: dict,
    output_dir: str | Path,
    *,
    ledger_path=None,
    approved_digest=None,
    on_start=None,
    play=_guarded,
):
    """planを実行して新しいdirectoryへ公開する。STOPなら理由を返す（resultなし）。"""
    output = Path(output_dir)
    shared._prepare_output(output)
    plan = parse_plan(plan)
    if plan["mode"] == "production":
        _require_production_start(plan, ledger_path, approved_digest)
    items, reason, wall_seconds = shared.execute(
        plan, on_start=on_start, play=play, tasks=_tasks(plan)
    )
    starts = [item["start"] for item in items]
    analyses = [item["analysis"] for item in items]
    observations = _observations(plan, items, wall_seconds)
    texts = (shared._jsonl(starts), shared._jsonl(analyses))
    result = None
    if reason is None:
        documents = (
            *texts,
            canonical_json_text(observations),
            canonical_json_text(plan),
        )
        sizes = [len(text.encode()) for text in documents]
        reason = _after_run(plan, ledger_path, observations, sizes)
    if reason is None:
        try:
            result = build_result(plan, starts, analyses)
        except OnePlayerRunError as error:
            reason = str(error)
    if (
        result is not None
        and len(canonical_json_text(result).encode())
        > plan["execution"]["result_bytes"]
    ):
        result, reason = None, "result.json exceeded the size limit"
    shared.publish(
        output,
        plan=plan,
        starts=starts,
        texts=texts,
        observations=observations,
        result=result,
        reason=reason,
        stopped_schema=STOPPED_SCHEMA,
    )
    return result, reason


def verify_output(output_dir: str | Path) -> dict[str, object]:
    """保存物だけから結果を再導出し、記録値との完全一致を確かめる。"""
    return shared.verify_saved(
        output_dir,
        parse=parse_plan,
        build=build_result,
        observations_schema=OBSERVATIONS_SCHEMA,
    )


def _manifest(output: Path) -> dict[str, dict]:
    return {
        path.name: {
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        for path in sorted(output.iterdir())
    }


def verify_document(output_dir: str | Path) -> dict[str, object]:
    """``verify_output`` に、検証した全fileのSHA-256を付ける（外側がコピーと照合する）。

    検証の前後でfileが変わっていれば拒否する。``observations.json`` は再導出できない観測値で、
    ここでも同じfileであることだけを示す。
    """
    output = Path(output_dir)
    files = _manifest(output)
    result = verify_output(output)
    if _manifest(output) != files:
        raise OnePlayerRunError("the output changed during the verification")
    return {
        "files": files,
        "judgement": result["metrics"]["judgement"],
        "plan_digest": result["plan_digest"],
        "result_digest": result["result_digest"],
    }


__all__ = [
    "LIMITS",
    "MAX_WORKERS",
    "PLAN_SCHEMA",
    "REPEAT_ARMS",
    "REPEAT_STARTS",
    "RESULT_SCHEMA",
    "OnePlayerRunError",
    "StartTask",
    "arm_starts",
    "build_plan",
    "build_result",
    "parse_plan",
    "play_bound_start",
    "play_start_task",
    "prepare_production_plan",
    "prepare_rehearsal_plan",
    "rehearsal_models",
    "run_plan",
    "verify_document",
    "verify_output",
]
