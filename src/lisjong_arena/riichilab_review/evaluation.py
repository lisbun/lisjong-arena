"""判断ごとの向聴数・受入と、時間上限付きのPolicy評価（Issue #663）。

入力は``DecisionContext``（その席に見える情報と合法手）だけである。
"""

from __future__ import annotations

import multiprocessing
import signal
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from multiprocessing.connection import Connection, wait

from lisjong.policy_contract import (
    DecisionContext,
    DiscardAction,
    InternalAction,
    execute_policy,
)
from lisjong.structural_efficiency import (
    StructuralShantenEvaluator,
    effective_tile_types,
    evaluate_post_discard_hands,
    known_tile_counts,
)

from lisjong_arena._parallel_execution import (
    check_policy_spec_serializable,
    validate_max_workers,
)
from lisjong_arena.model import PolicySpec

from .errors import ReviewError

_SPAWN = multiprocessing.get_context("spawn")
_STARTUP_LIMIT_SECONDS = 120.0
_MAX_STARTUP_FAILURES = 3
"""一度でも起動できた後に、続けて許す起動失敗の回数。"""
_COPIES_PER_TILE_TYPE = 4


def efficiency_value(decision: DecisionContext) -> dict[str, object]:
    """現在の向聴数と、合法な打牌ごとの打牌後向聴数・受入（見えていない残り枚数）。"""
    policy_input = decision.input
    evaluator = StructuralShantenEvaluator()
    known = known_tile_counts(policy_input)
    indexed = [
        (index, action)
        for index, action in enumerate(decision.legal_actions)
        if isinstance(action, DiscardAction)
    ]
    discards = []
    for (index, _), evaluation in zip(
        indexed,
        evaluate_post_discard_hands(
            policy_input, [action for _, action in indexed], evaluator
        ),
        strict=True,
    ):
        tiles = [
            {
                "category": tile_type.category.value,
                "rank": tile_type.rank,
                "remaining": _COPIES_PER_TILE_TYPE - known.get(tile_type, 0),
            }
            for tile_type in effective_tile_types(
                evaluation.post_discard_hand,
                evaluation.post_discard_shanten,
                evaluator,
            )
        ]
        discards.append(
            {
                "action_index": index,
                "effective_tiles": tiles,
                "shanten": evaluation.post_discard_shanten,
                "ukeire_count": sum(tile["remaining"] for tile in tiles),
            }
        )
    return {
        "discards": discards,
        "shanten": evaluator.calculate(policy_input.own_hand.concealed_tiles),
    }


@dataclass(frozen=True, slots=True)
class PolicyOutcome:
    """1判断の評価結果。``action``が``None``なら「評価なし」で``reason``を持つ。"""

    action: InternalAction | None = None
    elapsed_ms: int | None = None
    reason: str | None = None
    detail: str | None = None


def _worker_main(connection: Connection, factory: Callable[[], object]) -> None:
    # 中断は親が受け、workerは親が止める。
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    factory()
    connection.send(None)
    while True:
        try:
            decision = connection.recv()
        except EOFError:
            return
        started = time.perf_counter()
        try:
            # 判断の順番や担当workerで結果が変わらないよう、毎回新しく作る。
            action, error = execute_policy(factory(), decision), None
        except Exception as exc:
            action, error = None, type(exc).__name__
        connection.send((action, error, time.perf_counter() - started))


class _Worker:
    """1つの評価process。``index``は評価中の判断、``None``は起動中か待機中。"""

    def __init__(self, factory: Callable[[], object]) -> None:
        self.connection, child = _SPAWN.Pipe()
        self.process = _SPAWN.Process(
            target=_worker_main, args=(child, factory), daemon=True
        )
        self.process.start()
        child.close()
        self.ready = False
        self.index: int | None = None
        self.deadline = time.monotonic() + _STARTUP_LIMIT_SECONDS

    def assign(self, index: int, decision: DecisionContext, limit: float) -> None:
        self.index = index
        self.connection.send(decision)
        self.deadline = time.monotonic() + limit

    def stop(self) -> None:
        self.process.kill()
        self.process.join()
        self.connection.close()


def evaluate_decisions(
    spec: PolicySpec,
    decisions: Sequence[DecisionContext],
    *,
    time_limit_seconds: float,
    workers: int,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[PolicyOutcome, ...]:
    """選択肢が2つ以上の判断を、別processで1件ずつ時間上限付きで評価する。

    上限を超えた判断はprocessごと止めて「評価なし」にし、残りを続ける。processの
    起動時間は上限に含めない。

    processの起動失敗は、個々の判断の失敗と分けて扱う。

    - 一度も起動できなければ、環境の問題として``ReviewError``で全体を止める。
    - 一度でも起動できた後の失敗（作り直したprocessなど）では、済んだ評価を捨てない。
      起動し直し、続けて``_MAX_STARTUP_FAILURES``回失敗したら増やすのをやめる。動く
      processがなくなれば、残りを``worker_failed``（``startup_failed``）にする。
    """
    validate_max_workers(workers)
    if not 0 < time_limit_seconds <= 3600:
        raise ReviewError("時間上限は0秒より大きく3600秒以下にしてください")
    check_policy_spec_serializable(spec)
    outcomes: dict[int, PolicyOutcome] = {
        index: PolicyOutcome(reason="single_legal_action")
        for index, decision in enumerate(decisions)
        if len(decision.legal_actions) == 1
    }
    queue = deque(index for index in range(len(decisions)) if index not in outcomes)
    total, skipped = len(queue), len(outcomes)
    pool = [_Worker(spec.factory) for _ in range(min(workers, total))]
    started = False
    startup_failures = 0

    def finish(worker: _Worker, outcome: PolicyOutcome) -> None:
        outcomes[worker.index] = outcome
        worker.index = None
        if progress is not None:
            progress(len(outcomes) - skipped, total)

    def replace(worker: _Worker) -> None:
        worker.stop()
        pool.remove(worker)
        if queue and startup_failures < _MAX_STARTUP_FAILURES:
            pool.append(_Worker(spec.factory))

    def startup_failed(worker: _Worker) -> None:
        nonlocal startup_failures
        startup_failures += 1
        if started:
            replace(worker)
        else:
            worker.stop()
            pool.remove(worker)

    try:
        while len(outcomes) < len(decisions):
            if not pool:
                if not started:
                    raise ReviewError("評価用のprocessを起動できません")
                for index in queue:
                    outcomes[index] = PolicyOutcome(
                        reason="worker_failed", detail="startup_failed"
                    )
                break
            for worker in list(pool):
                if worker.ready and worker.index is None and queue:
                    index = queue.popleft()
                    try:
                        worker.assign(index, decisions[index], time_limit_seconds)
                    except OSError:
                        finish(worker, PolicyOutcome(reason="worker_failed"))
                        replace(worker)
            waiting = [w for w in pool if not w.ready or w.index is not None]
            if not waiting:
                continue
            nearest = min(worker.deadline for worker in waiting)
            signaled = wait(
                [worker.connection for worker in waiting],
                timeout=max(0.0, nearest - time.monotonic()),
            )
            for worker in waiting:
                if worker.connection in signaled:
                    try:
                        message = worker.connection.recv()
                    except EOFError, OSError:
                        if not worker.ready:
                            startup_failed(worker)
                            continue
                        finish(worker, PolicyOutcome(reason="worker_failed"))
                        replace(worker)
                        continue
                    if not worker.ready:
                        worker.ready = started = True
                        startup_failures = 0
                        continue
                    action, error, elapsed = message
                    if error is not None:
                        outcome = PolicyOutcome(reason="policy_error", detail=error)
                    elif elapsed > time_limit_seconds:
                        outcome = PolicyOutcome(reason="timeout")
                    else:
                        outcome = PolicyOutcome(
                            action=action, elapsed_ms=round(elapsed * 1000)
                        )
                    finish(worker, outcome)
                elif time.monotonic() >= worker.deadline:
                    if not worker.ready:
                        startup_failed(worker)
                        continue
                    finish(worker, PolicyOutcome(reason="timeout"))
                    replace(worker)
    finally:
        for worker in pool:
            worker.stop()
    return tuple(outcomes[index] for index in range(len(decisions)))


__all__ = ["PolicyOutcome", "efficiency_value", "evaluate_decisions"]
