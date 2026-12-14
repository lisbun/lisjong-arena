"""#637の実行・検証：plan / run（本評価）/ rehearse（合成）/ verify。

```text
plan      対局せずにplanを作る（runは同じ入力から同じplan_digestのplanを作る）
run       本評価。live ledgerの未消費RESERVED allocation（allocation.py）の5,000 seedを
          昇順に1開始ずつ。各開始で同じ牌山をC2・C0・Eの順に進め、最初の50開始は
          Eをもう1回走らせて記録・analysisの完全一致を確かめる（統計には入れない）
rehearse  合成牌山（engineのseedを使わない）と合成の仮モデル・localのworkerで同じ経路を
          走らせ、費用を測る。Seed Registryを読まない・変えない
verify    保存物だけから結果を再導出して完全一致を確かめる（engine・Policyを起動しない）
```

開始ごと・腕ごとに新しいarmとGateSummaryを作り、withの外で例外を捕まえて続けない。
1開始でも失敗・timeout・identity / 環境の不一致・照合の不一致・上限超過があれば全体を
STOPし、結果（result.json）を作らない。spawn processの数（workers）はplanで固定する
実行性能の設定で、開始の順序・結果の意味を変えない（結果は開始の順に並べ直す）。

出力（新しいdirectory、Git外）:

```text
plan.json          入力・identity・環境・上限・seed binding（plan_digest）
starts.jsonl       開始ごとの客観記録（1行1開始、開始の順）
analysis.jsonl     開始ごとのLearning analysis（GateSummary.document()をそのまま）
result.json        指標・対応差・分類・推奨（STOP時は作らない）
observations.json  時間・RSS・workerのCPU（再導出しない）
stopped.json       STOPの理由（STOP時だけ。途中の記録は集計・判定に使わない）
```
"""

import hashlib
import json
import multiprocessing
import os
import shutil
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

from lisjong_arena._artifact_io import (
    ArtifactValidationError,
    canonical_json_text,
    parse_json_text,
    read_json_document,
    staged_artifact_directory,
    write_new_artifact_file,
)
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
from lisjong_arena.measurement_allocation_guard import AllocationGuardError
from lisjong_arena.overall_champion_aabb.lock import document_identity

from . import allocation
from .binding import (
    PRODUCTION_IDENTITY,
    BoundOnePlayer,
    bind_one_player,
    create_arm,
    parse_source,
    rehearsal_identity,
)
from .environment import (
    MAX_DRAWS,
    ONE_PLAYER_RULES_DIGEST,
    OnePlayerStop,
    one_player_rules,
    play_start,
    seed_wall,
    synthetic_wall,
)
from .metrics import ARMS, SPEED_MARGIN, VALUE_MARGIN, MetricsError, summarize

PLAN_SCHEMA = "arena-learning-one-player-plan-v1"
RESULT_SCHEMA = "arena-learning-one-player-result-v1"
OBSERVATIONS_SCHEMA = "arena-learning-one-player-observations-v1"
STOPPED_SCHEMA = "arena-learning-one-player-stopped-v1"
PURPOSE = (
    "Learning #22 one-player diagnostic of the monzen hand-building arms C2, C0 and "
    "E on the same deals; a development comparison, not a formal or strength result"
)
REPEAT_ARM = "E"
REPEAT_STARTS = 50
REHEARSAL_MAX_STARTS = 1000
LIMITS = {
    "min_free_bytes": 1 << 30,
    "records_bytes": 16 << 20,
    "result_bytes": 1 << 20,
    "rss_kib": 2 << 20,
    "score_timeout_seconds": 5.0,
    "start_timeout_seconds": 120,
    "wall_seconds": 7200,
}
"""計画v1・#637の上限（host RSSは各spawn processのpeak RSS × workersで見積もる）。

``records_bytes`` は ``starts.jsonl`` と ``analysis.jsonl`` の**それぞれ**の上限で、実行中に
受け取った開始ごとに累計を確かめ、超えた時点でSTOPする（公開前にも全体で確かめる）。
"""
MAX_WORKERS = 8

PLAN_FILENAME = "plan.json"
STARTS_FILENAME = "starts.jsonl"
ANALYSIS_FILENAME = "analysis.jsonl"
RESULT_FILENAME = "result.json"
OBSERVATIONS_FILENAME = "observations.json"
STOPPED_FILENAME = "stopped.json"

_REHEARSAL_WEIGHTS = {
    "C0": ("discard-batch-local-v1", 8),
    "C2": ("discard-batch-semantic-v1", 19),
}


class OnePlayerRunError(RuntimeError):
    """planを作れない・保存物が契約に合わない（STOPと同じく結果を作らない）。"""


def rehearsal_models() -> dict[str, bytes]:
    """合成リハーサル用の仮モデル（決定的な定数の重み。#19のモデルではない）。"""
    models = {}
    for arm, (header, count) in _REHEARSAL_WEIGHTS.items():
        weights = " ".join(f"{((i * 7) % 11 - 5) * 0.173:.3f}" for i in range(count))
        models[arm] = f"{header} {weights}\n".encode()
    return models


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def _protocol(starts: int, repeat: int) -> dict[str, object]:
    return {
        "arms": list(ARMS),
        "margins": {"income_points": VALUE_MARGIN, "r10_rate": SPEED_MARGIN},
        "max_draws": MAX_DRAWS,
        "protocol": allocation.PROTOCOL,
        "repeat_arm": REPEAT_ARM,
        "repeat_starts": repeat,
        "rules_digest": ONE_PLAYER_RULES_DIGEST,
        "starts": starts,
    }


def _workers(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_WORKERS:
        raise OnePlayerRunError(f"workers must be an int from 1 to {MAX_WORKERS}")
    return value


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
    elif mode == "rehearsal":
        count = starts.get("count")
        if type(count) is not int or not 2 <= count <= REHEARSAL_MAX_STARTS:
            raise OnePlayerRunError("rehearsal starts must be 2 to 1000")
    else:
        raise OnePlayerRunError("mode must be production or rehearsal")
    payload = {
        "arena_revision": arena_revision,
        "environment": environment,
        "environment_digest": document_identity(environment),
        "evaluation_kind": "DEVELOPMENT",
        "execution": {
            **LIMITS,
            "wheel_path": wheel_path,
            "workers": _workers(workers),
        },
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
    if value["mode"] == "production":
        binding = value["starts"]
        if (
            type(binding) is not dict
            or binding.get("seeds") != list(allocation.SEEDS)
            or binding.get("seed_domain") != allocation.SEED_DOMAIN
            or binding.get("arena_revision") != value["arena_revision"]
            or binding.get("protocol_revision") != value["arena_revision"]
        ):
            raise OnePlayerRunError("plan seed binding differs from the population")
    elif (
        set(value["starts"]) != {"count", "label"}
        or type(value["starts"]["label"]) is not str
    ):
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


def _process_binding(task: StartTask) -> tuple[BoundOnePlayer, dict]:
    """processごとに1回だけbindし、以後は開始ごとにfileのSHA-256を照合する。"""
    key = json.dumps([task.source, task.expected, task.wheel_path], sort_keys=True)
    if _PROCESS.get("key") != key:
        bound = bind_one_player(parse_source(task.source), task.expected)
        environment = {
            **local_environment_document(task.wheel_path),
            "learning": bound.identity,
        }
        _PROCESS.update(key=key, bound=bound, environment=environment)
    bound = _PROCESS["bound"]
    for name, path in (
        ("worker_sha256", bound.source.worker),
        ("c0_model_sha256", bound.source.c0_model),
        ("c2_model_sha256", bound.source.c2_model),
    ):
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != bound.identity[name]:
            raise LearningBindingError(f"{name} changed during the run")
    return bound, _PROCESS["environment"]


def _check_analysis(
    document: object,
    decisions: int,
    arm: str,
    schema: str = PRODUCTION_IDENTITY["summary_schema"],
) -> dict:
    """Learningが公開した関係（件数の和・G内の件数・再介入）だけを確かめる。"""
    if (
        type(document) is not dict
        or document.get("schema") != schema
        or document.get("arm") != arm
        or document.get("decisions") != decisions
    ):
        raise OnePlayerStop(f"{arm}: the Learning analysis does not match the start")
    stages, reasons = document["stages"], document["reasons"]
    if (
        sum(stages.values()) != decisions
        or sum(reasons.values()) != decisions
        or document["g_decisions"] != reasons["in_g"]
        or document["g_decisions"] > stages["turn"]
        or document["reentries"] > document["g_decisions"]
    ):
        raise OnePlayerStop(f"{arm}: the Learning analysis relations do not hold")
    return document


def _play_arm(bound, arm, wall, task, rules):
    summary = bound.host.GateSummary(arm)
    started = time.perf_counter()
    with create_arm(bound, arm, task.score_timeout_seconds) as policy:
        record = play_start(policy, summary, wall, match_seed=task.seed, rules=rules)
    seconds = time.perf_counter() - started
    analysis = _check_analysis(summary.document(), record["decisions"], arm)
    return record, analysis, {"seconds": seconds, "worker_usage": policy.usage}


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
    records, analyses, observed = {}, {}, {}
    for arm in ARMS:
        records[arm], analyses[arm], observed[arm] = _play_arm(
            bound, arm, wall, task, rules
        )
    repeat = None
    if task.repeat:
        again, again_analysis, repeat = _play_arm(bound, REPEAT_ARM, wall, task, rules)
        if again != records[REPEAT_ARM] or again_analysis != analyses[REPEAT_ARM]:
            raise OnePlayerStop(f"start {task.index}: the repeated E run differs")
    dealt = {
        (r.pop("dealt_shanten"), r.pop("dealt_engine_tenpai")) for r in records.values()
    }
    if len(dealt) != 1:
        raise OnePlayerStop(f"start {task.index}: the arms saw different deals")
    ((shanten, tenpai),) = dealt
    return {
        "analysis": {"arms": analyses, "index": task.index},
        "environment": environment,
        "observed": {
            "arms": observed,
            "index": task.index,
            "peak_rss_kib": current_peak_rss_kib(),
            "pid": os.getpid(),
            "repeat": repeat,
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
    try:
        return play_start_task(task)
    except BaseException as error:  # spawn境界を越えて理由だけを返す（STOP）
        raise OnePlayerStop(
            f"start {task.index}: {type(error).__name__}: {error}"
        ) from None


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------


def _jsonl(rows: list[dict]) -> str:
    return "".join(
        json.dumps(
            row,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
        for row in rows
    )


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


def execute(
    plan: dict, on_start=None, play=_guarded, tasks: list | None = None
) -> tuple[list[dict], str | None, float]:
    """全開始を実行し、(開始の順の結果, STOPの理由かNone, 経過秒) を返す。

    ``tasks`` は別protocol（#642）が自分の開始の列を渡すときだけ使う。
    """
    execution = plan["execution"]
    workers = execution["workers"]
    started = time.monotonic()
    deadline = started + execution["wall_seconds"]
    pending = list(reversed(_tasks(plan) if tasks is None else tasks))
    results: dict[int, dict] = {}
    record_bytes = {"starts": 0, "analysis": 0}
    running: dict = {}
    pool = ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn")
    )
    reason = None
    try:
        while pending or running:
            while pending and len(running) < 2 * workers:
                task = pending.pop()
                running[pool.submit(play, task)] = (task, time.monotonic())
            now = time.monotonic()
            limit = min(
                deadline,
                *(t + execution["start_timeout_seconds"] for _, t in running.values()),
            )
            done, _ = wait(
                running, timeout=max(0.0, limit - now), return_when=FIRST_COMPLETED
            )
            if not done:
                late = time.monotonic() >= deadline
                reason = (
                    "the run wall time limit was reached"
                    if late
                    else "a start exceeded the start timeout"
                )
                break
            for future in done:
                task, _ = running.pop(future)
                try:
                    item = future.result()
                except Exception as error:
                    reason = f"{type(error).__name__}: {error}"
                    break
                if item["environment"] != plan["environment"]:
                    reason = (
                        f"start {task.index}: worker environment differs from the plan"
                    )
                    break
                if item["start"]["index"] != task.index:
                    reason = "a worker returned a different start"
                    break
                results[task.index] = item
                record_bytes["starts"] += len(_jsonl([item["start"]]).encode())
                record_bytes["analysis"] += len(_jsonl([item["analysis"]]).encode())
                if max(record_bytes.values()) > execution["records_bytes"]:
                    reason = "the records exceeded the size limit"
                    break
                if on_start is not None:
                    on_start(len(results), len(results) + len(running) + len(pending))
            if reason is not None:
                break
        # 最後の開始が上限の直後に届いても、上限を過ぎたrunは成功にしない
        if reason is None and time.monotonic() > deadline:
            reason = "the run wall time limit was reached"
    finally:
        if reason is not None:
            pool.kill_workers()
        pool.shutdown(wait=True, cancel_futures=True)
    ordered = [results[i] for i in sorted(results)]
    return ordered, reason, time.monotonic() - started


def _observations(plan: dict, items: list[dict], wall_seconds: float) -> dict:
    per_arm = {arm: [] for arm in ARMS}
    worker_peaks, process_peaks, repeat_seconds = [], [], []
    for item in items:
        observed = item["observed"]
        process_peaks.append(observed["peak_rss_kib"] or 0)
        for arm in ARMS:
            per_arm[arm].append(observed["arms"][arm]["seconds"])
            usage = observed["arms"][arm]["worker_usage"]
            if usage is not None:
                worker_peaks.append(usage["peak_rss_bytes"])
        if observed["repeat"] is not None:
            repeat_seconds.append(observed["repeat"]["seconds"])
    arm_starts = sum(len(v) for v in per_arm.values()) + len(repeat_seconds)
    workers = plan["execution"]["workers"]
    full = 3 * allocation.START_COUNT + REPEAT_STARTS
    busy = sum(sum(v) for v in per_arm.values()) + sum(repeat_seconds)
    return {
        "arm_seconds": {
            arm: {
                "max": max(v, default=None),
                "mean": sum(v) / len(v) if v else None,
                "total": sum(v),
            }
            for arm, v in per_arm.items()
        },
        "arm_starts": arm_starts,
        "extrapolation": {
            "arm_starts": full,
            "sequential_seconds": None if not arm_starts else busy / arm_starts * full,
            "wall_seconds_at_workers": (
                None if not arm_starts else wall_seconds / arm_starts * full
            ),
            "workers": workers,
        },
        "host_rss_estimate_kib": max(process_peaks, default=0) * workers,
        "plan_digest": plan["plan_digest"],
        "process_peak_rss_kib_max": max(process_peaks, default=None),
        "processes": len({item["observed"]["pid"] for item in items}),
        "repeat_seconds_total": sum(repeat_seconds),
        "run_wall_seconds": wall_seconds,
        "schema": OBSERVATIONS_SCHEMA,
        "starts": [item["observed"] for item in items],
        "worker_peak_rss_bytes_max": max(worker_peaks, default=None),
    }


def build_result(plan: dict, starts: list[dict], analyses: list[dict]) -> dict:
    """保存記録から結果を導く（runとverifyで同じ関数）。"""
    _require_complete(plan, starts, analyses)
    try:
        metrics = summarize(starts, [a["arms"] for a in analyses])
    except (KeyError, TypeError, MetricsError) as error:
        raise OnePlayerRunError(f"records do not summarize: {error}") from None
    payload = {
        "analysis_sha256": hashlib.sha256(_jsonl(analyses).encode()).hexdigest(),
        "arm_starts": 3 * len(starts) + sum(s["repeated"] for s in starts),
        "determinism": {
            "arm": REPEAT_ARM,
            "identical_repeats": sum(s["repeated"] for s in starts),
        },
        "metrics": metrics,
        "mode": plan["mode"],
        "plan_digest": plan["plan_digest"],
        "schema": RESULT_SCHEMA,
        "starts_sha256": hashlib.sha256(_jsonl(starts).encode()).hexdigest(),
    }
    return {**payload, "result_digest": document_identity(payload)}


_RECORD_FIELDS = frozenset(
    {
        "accepted",
        "actions",
        "declaration",
        "decisions",
        "draws",
        "first_riichi_legal",
        "first_tenpai_after_discard",
        "first_tenpai_discard",
        "first_tsumo_legal",
        "riichi_legal_tsumo_chosen",
        "win",
    }
)


def _require_complete(plan: dict, starts: list[dict], analyses: list[dict]) -> None:
    """全開始・全腕がそろい、開始の順・seed・決定性の再実行がplanのとおりであること。"""
    require_complete_records(
        starts,
        analyses,
        seeds=_start_seeds(plan),
        repeat=plan["protocol"]["repeat_starts"],
        arms=ARMS,
        summary_schema=PRODUCTION_IDENTITY["summary_schema"],
    )


def require_complete_records(
    starts: list[dict],
    analyses: list[dict],
    *,
    seeds: list[int | None],
    repeat: int,
    arms: tuple[str, ...],
    summary_schema: str,
) -> None:
    """``_require_complete`` の本体。期待値は呼び出すprotocolのplanから渡す（#642と共有）。"""
    if len(starts) != len(seeds) or len(analyses) != len(seeds):
        raise OnePlayerRunError("the records do not cover every planned start")
    for index, (start, analysis, seed) in enumerate(
        zip(starts, analyses, seeds, strict=True)
    ):
        if (
            type(start) is not dict
            or set(start)
            != {
                "arms",
                "dealt_engine_tenpai",
                "dealt_shanten",
                "index",
                "repeated",
                "seed",
            }
            or start["index"] != index
            or start["seed"] != seed
            or start["repeated"] is not (index < repeat)
            or type(start["dealt_shanten"]) is not int
            or type(start["dealt_engine_tenpai"]) is not bool
            or type(start["arms"]) is not dict
            or set(start["arms"]) != set(arms)
            or any(
                type(r) is not dict or set(r) != _RECORD_FIELDS
                for r in start["arms"].values()
            )
            or any(
                r["draws"] > MAX_DRAWS or (r["win"] is None and r["draws"] != MAX_DRAWS)
                for r in start["arms"].values()
            )
        ):
            raise OnePlayerRunError(
                f"start {index}: the record does not match the plan"
            )
        if (
            type(analysis) is not dict
            or set(analysis) != {"arms", "index"}
            or analysis["index"] != index
            or type(analysis["arms"]) is not dict
            or set(analysis["arms"]) != set(arms)
        ):
            raise OnePlayerRunError(f"start {index}: the analysis does not match")
        for arm in arms:
            try:
                _check_analysis(
                    analysis["arms"][arm],
                    start["arms"][arm]["decisions"],
                    arm,
                    summary_schema,
                )
            except (OnePlayerStop, KeyError, TypeError) as error:
                raise OnePlayerRunError(f"start {index}: {error}") from None


# ---------------------------------------------------------------------------
# run / rehearse / verify
# ---------------------------------------------------------------------------


def _prepare_output(output: Path) -> None:
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"refusing to overwrite: {output}")
    if not output.parent.is_dir():
        raise OnePlayerRunError("the output parent directory must exist")
    if shutil.disk_usage(output.parent).free < LIMITS["min_free_bytes"]:
        raise OnePlayerRunError("less than 1 GiB is free for the output")


def _bound_environment(source: dict, expected: dict, wheel_path: str) -> dict:
    try:
        bound = bind_one_player(parse_source(source), expected)
        return {**local_environment_document(wheel_path), "learning": bound.identity}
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
    environment = _bound_environment(source, PRODUCTION_IDENTITY, wheel_path)
    return parse_plan(
        build_plan(
            mode="production",
            source=source,
            expected_identity=PRODUCTION_IDENTITY,
            environment=environment,
            arena_revision=revision,
            wheel_path=wheel_path,
            workers=workers,
            starts={**binding, "seeds": list(allocation.SEEDS)},
        )
    )


def prepare_rehearsal_plan(
    *,
    source: dict,
    wheel_path: str,
    workers: int,
    label: str,
    count: int,
    arena_revision: str | None = None,
) -> dict[str, object]:
    """合成リハーサルのplan。仮モデル・workerのSHA-256を期待値にする。"""
    models = {"C0": Path(source["c0_model"]), "C2": Path(source["c2_model"])}
    if source.get("reference") is not None:
        raise OnePlayerRunError("rehearsals bind no #19 reference")
    try:
        data = {arm: path.read_bytes() for arm, path in models.items()}
        worker = hashlib.sha256(Path(source["worker"]).read_bytes()).hexdigest()
    except OSError as error:
        raise OnePlayerRunError(f"cannot read the rehearsal inputs: {error}") from None
    if data != rehearsal_models():
        raise OnePlayerRunError("rehearsals use the fixed synthetic models only")
    expected = rehearsal_identity(worker, data["C0"], data["C2"])
    if arena_revision is None:
        try:
            arena_revision = require_clean_arena_head()
        except ExecutionSafetyError as error:
            raise OnePlayerRunError(str(error)) from None
    environment = _bound_environment(source, expected, wheel_path)
    return parse_plan(
        build_plan(
            mode="rehearsal",
            source=source,
            expected_identity=expected,
            environment=environment,
            arena_revision=arena_revision,
            wheel_path=wheel_path,
            workers=workers,
            starts={"count": count, "label": label},
        )
    )


def _require_production_start(plan: dict, ledger_path) -> None:
    """本評価は開始前に、planを作った条件（clean・merged revision、未消費RESERVED）を再確認する。

    CLIの ``prepare_production_plan`` を経ずに ``run_plan`` を直接呼んでも、
    1開始も行わずに止まる。
    """
    if ledger_path is None:
        raise OnePlayerRunError("a production run needs the live ledger")
    try:
        revision = require_merged_arena_revision(require_clean_arena_head())
        if revision != plan["arena_revision"]:
            raise OnePlayerRunError("the Arena checkout is not the planned revision")
        allocation.require_still_reserved(ledger_path, plan["starts"], revision)
    except (ExecutionSafetyError, AllocationGuardError) as error:
        raise OnePlayerRunError(str(error)) from None


def run_plan(
    plan: dict,
    output_dir: str | Path,
    *,
    ledger_path=None,
    on_start=None,
    play=_guarded,
):
    """planを実行して新しいdirectoryへ公開する。STOPなら理由を返す（resultなし）。"""
    output = Path(output_dir)
    _prepare_output(output)
    plan = parse_plan(plan)
    if plan["mode"] == "production":
        _require_production_start(plan, ledger_path)
    items, reason, wall_seconds = execute(plan, on_start=on_start, play=play)
    starts = [item["start"] for item in items]
    analyses = [item["analysis"] for item in items]
    observations = _observations(plan, items, wall_seconds)
    result = None
    if reason is None and observations["host_rss_estimate_kib"] > LIMITS["rss_kib"]:
        reason = "the host RSS estimate exceeded the limit"
    if reason is None and plan["mode"] == "production":
        try:
            if require_clean_arena_head() != plan["arena_revision"]:
                raise OnePlayerRunError("the Arena checkout moved during the run")
            allocation.require_still_reserved(
                ledger_path, plan["starts"], plan["arena_revision"]
            )
        except (ExecutionSafetyError, AllocationGuardError, OnePlayerRunError) as error:
            reason = str(error)
    starts_text, analysis_text = _jsonl(starts), _jsonl(analyses)
    if reason is None and any(
        len(text.encode()) > plan["execution"]["records_bytes"]
        for text in (starts_text, analysis_text)
    ):
        reason = "the records exceeded the size limit"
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
        result, reason = None, "result.json exceeded 1 MiB"
    publish(
        output,
        plan=plan,
        starts=starts,
        texts=(starts_text, analysis_text),
        observations=observations,
        result=result,
        reason=reason,
        stopped_schema=STOPPED_SCHEMA,
    )
    return result, reason


def publish(
    output: Path,
    *,
    plan: dict,
    starts: list[dict],
    texts: tuple[str, str],
    observations: dict,
    result: dict | None,
    reason: str | None,
    stopped_schema: str,
) -> None:
    """記録を新しいdirectoryへ一度に公開する。STOPならresultの代わりに理由を残す。"""
    starts_text, analysis_text = texts
    with staged_artifact_directory(output) as staging:
        write_new_artifact_file(staging / PLAN_FILENAME, canonical_json_text(plan))
        write_new_artifact_file(staging / STARTS_FILENAME, starts_text)
        write_new_artifact_file(staging / ANALYSIS_FILENAME, analysis_text)
        write_new_artifact_file(
            staging / OBSERVATIONS_FILENAME, canonical_json_text(observations)
        )
        if result is None:
            stopped = {
                "completed_starts": len(starts),
                "plan_digest": plan["plan_digest"],
                "reason": reason,
                "schema": stopped_schema,
            }
            write_new_artifact_file(
                staging / STOPPED_FILENAME, canonical_json_text(stopped)
            )
        else:
            write_new_artifact_file(
                staging / RESULT_FILENAME, canonical_json_text(result)
            )


def _read_jsonl(path: Path) -> list:
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        raise OnePlayerRunError(f"{path.name} does not end with a newline")
    return [parse_json_text(line) for line in text.splitlines()]


def verify_output(output_dir: str | Path) -> dict[str, object]:
    """保存物だけから結果を再導出し、記録値との完全一致を確かめる。"""
    return verify_saved(
        output_dir,
        parse=parse_plan,
        build=build_result,
        observations_schema=OBSERVATIONS_SCHEMA,
    )


def verify_saved(
    output_dir: str | Path, *, parse, build, observations_schema: str
) -> dict[str, object]:
    """``verify_output`` の本体。planの検査と再導出は各protocolの関数（#642と共有）。"""
    output = Path(output_dir)
    if (output / STOPPED_FILENAME).exists():
        raise OnePlayerRunError("the run stopped; its records are not summarized")
    expected = {
        PLAN_FILENAME,
        STARTS_FILENAME,
        ANALYSIS_FILENAME,
        OBSERVATIONS_FILENAME,
        RESULT_FILENAME,
    }
    try:
        present = {entry.name for entry in output.iterdir()}
    except OSError as error:
        raise OnePlayerRunError(f"cannot read the output: {error}") from None
    if present != expected or any(
        not (output / name).is_file() or (output / name).is_symlink()
        for name in expected
    ):
        raise OnePlayerRunError("the output files are not exactly the published set")
    try:
        plan = parse(read_json_document(output / PLAN_FILENAME))
        starts = _read_jsonl(output / STARTS_FILENAME)
        analyses = _read_jsonl(output / ANALYSIS_FILENAME)
        recorded = read_json_document(output / RESULT_FILENAME)
    except (ArtifactValidationError, OSError, ValueError, KeyError, TypeError) as error:
        raise OnePlayerRunError(f"cannot read the output: {error}") from None
    if _jsonl(starts) != (output / STARTS_FILENAME).read_text(
        encoding="utf-8"
    ) or _jsonl(analyses) != (output / ANALYSIS_FILENAME).read_text(encoding="utf-8"):
        raise OnePlayerRunError("the JSON Lines are not in canonical form")
    rederived = build(plan, starts, analyses)
    if recorded != rederived:
        raise OnePlayerRunError("result.json differs from the re-derivation")
    _check_observations(output, plan, rederived, observations_schema)
    return rederived


def _check_observations(output: Path, plan: dict, result: dict, schema: str) -> None:
    """``observations.json`` は資源の観測値（時間・RSS）で、再導出できない未検証の値。

    科学集計（``result.json``）には入らない。ここでは同じplan・同じ件数の文書であることだけ確かめる。
    """
    try:
        observations = read_json_document(output / OBSERVATIONS_FILENAME)
    except (ArtifactValidationError, OSError, ValueError) as error:
        raise OnePlayerRunError(f"cannot read the observations: {error}") from None
    if (
        type(observations) is not dict
        or observations.get("schema") != schema
        or observations.get("plan_digest") != plan["plan_digest"]
        or observations.get("arm_starts") != result["arm_starts"]
    ):
        raise OnePlayerRunError("observations.json does not belong to this run")


__all__ = [
    "LIMITS",
    "PLAN_SCHEMA",
    "REPEAT_STARTS",
    "RESULT_SCHEMA",
    "OnePlayerRunError",
    "StartTask",
    "build_plan",
    "build_result",
    "execute",
    "parse_plan",
    "play_bound_start",
    "play_start_task",
    "prepare_production_plan",
    "prepare_rehearsal_plan",
    "publish",
    "rehearsal_models",
    "require_complete_records",
    "run_plan",
    "verify_output",
    "verify_saved",
]
