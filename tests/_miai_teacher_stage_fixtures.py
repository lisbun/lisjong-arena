"""段階Aの試験の部品。対局・隔離・systemdを使わず、ブロックの中身だけを合成する。

``*_block`` は、親が作るprocessへ渡すので、module-levelの関数として置く。
"""

import contextlib
import os
import time
from unittest import mock

from _engine_aabb_protocol_fixtures import ARENA_REVISION
from _engine_aabb_record_fixtures import SCRIPT_X, SCRIPT_Y
from _miai_teacher_block_fixtures import synthetic
from _miai_teacher_fixtures import BOT, MEASURED

from lisjong_arena import seed_registry
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import SEED_DOMAIN
from lisjong_arena.miai_teacher import block, stage_a, stage_a_plan
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.stage_a_plan import (
    MATCH,
    MEASUREMENT,
    MEASUREMENT_SEEDS,
    StagePlan,
)

OWNER = "lisbun/lisjong-arena#900"
SEEDS = tuple(range(654_000, 654_040))
PROCESS_BYTES = 512 * 1024**2
MEASURED_PLAN = StagePlan(
    run_kind=MEASUREMENT,
    owner_issue=OWNER,
    teacher=BOT,
    environment=MEASURED,
    process_bytes=PROCESS_BYTES,
    spent_seconds=0,
    spent_bytes=0,
    seeds=MEASUREMENT_SEEDS,
)
EVIDENCE = {
    "bytes": 1_000_000,
    "collect_nanoseconds": 10**9,
    "condition_digest": MEASURED_PLAN.condition_digest,
    "cpu_microseconds": 100_000_000,
    "decisions": 1_000,
    "longest_block_nanoseconds": 600 * 10**9,
    "plan_digest": "1" * 64,
    "receipt_sha256": "2" * 64,
    "spent_bytes": 0,
    "spent_seconds": 0,
    "wall_nanoseconds": 700 * 10**9,
}


def allocation(**changes) -> dict:
    values = {
        "owner_issue": OWNER,
        "protocol": stage_a_plan.STAGE_PROTOCOL,
        "seed_domain": SEED_DOMAIN,
        "purpose": "test",
        "population": stage_a_plan.POPULATION,
        "split": stage_a_plan.SPLIT,
        "seeds": SEEDS,
        "arena_revision": ARENA_REVISION,
        "protocol_revision": "v1",
        "provenance_reference": "test",
        "allocation_timestamp": "2026-12-23T00:00:00Z",
        **changes,
    }
    return seed_registry.build_allocation_record(**values)


def ledger_of(*records: dict) -> dict:
    ledger = seed_registry.new_ledger()
    ledger["allocations"] = sorted(records, key=seed_registry._sort_key)
    return seed_registry.validate_ledger(ledger)


RECORD = allocation()
LEDGER = ledger_of(RECORD)


def match_plan(**changes) -> StagePlan:
    values = {
        "run_kind": MATCH,
        "owner_issue": OWNER,
        "teacher": BOT,
        "environment": MEASURED,
        "process_bytes": PROCESS_BYTES,
        "spent_seconds": 700,
        "spent_bytes": 1_000_000,
        "seeds": SEEDS,
        "allocation": seed_registry.allocation_binding(
            LEDGER, RECORD["allocation_identity"]
        ),
        "evidence": EVIDENCE,
        **changes,
    }
    return StagePlan(**values)


def os_limits(plan: StagePlan) -> dict:
    return {
        "memory_max_bytes": plan.arena_bytes,
        "memory_swap_max_bytes": 0,
        "runtime_max_seconds": float(plan.wall_seconds),
        "unit": "test.scope",
    }


@contextlib.contextmanager
def outside(plan: StagePlan, player, **changes):
    """実行環境・systemd・対局を、合成した値に差し替える。止めたbotの持ち主を返す。"""
    owners: list[int] = []
    attributes = {
        "_live_head": lambda: ARENA_REVISION,
        "measure_environment": lambda _wheel: MEASURED,
        "probe_os_limits": lambda: os_limits(plan),
        "remove_units": lambda owner, _seconds: owners.append(owner),
        "run_planned_block": player,
        "teacher_units": lambda: [],
        **changes,
    }
    with mock.patch.multiple(stage_a, **attributes):
        yield owners


# ---------------------------------------------------------------------------
# ブロックのprocessで動く、偽の対局
# ---------------------------------------------------------------------------


def synthetic_block(destination, spec, *, wheel_path, check, script=None):
    """保存・検査は本物。seedが3の倍数の時だけ、教師がわずかに負ける配置を1つ混ぜる。"""

    def played(_spec, placement, run_id, check):
        check()
        mixed = SCRIPT_X if placement == 0 and spec.seed % 3 == 0 else SCRIPT_Y
        return synthetic(spec, placement, script or mixed, run_id)

    with mock.patch.multiple(
        block, measure_environment=lambda _wheel: MEASURED, play_hanchan=played
    ):
        return block.run_planned_block(
            destination, spec, wheel_path=wheel_path, check=check
        )


def _wait_for_the_stop(destination, check) -> None:
    """止める合図を待つ。受け取ったら、証拠に保存先を作る。"""
    for _ in range(2_000):
        try:
            check()
        except TeacherStop:
            destination.mkdir()
            raise
        time.sleep(0.01)
    raise AssertionError("the stop never came")


def one_stops(destination, spec, *, wheel_path, check):
    """1つのブロックだけが止まる。ほかは、合図が来るまで対局を続ける。"""
    if destination.name == "01":
        raise TeacherStop("illegal_action", "the fake bot failed", lines=[["a", "b"]])
    _wait_for_the_stop(destination, check)


def all_wait(destination, spec, *, wheel_path, check):
    _wait_for_the_stop(destination, check)


def one_dies(destination, spec, *, wheel_path, check):
    if destination.name == "01":
        os._exit(7)
    _wait_for_the_stop(destination, check)


def one_is_slow(destination, spec, *, wheel_path, check):
    """1つが止まった後も、ほかは2秒だけ合図を見ない。"""
    if destination.name == "01":
        raise TeacherStop("illegal_action")
    time.sleep(2)
    _wait_for_the_stop(destination, check)


def one_never_listens(destination, spec, *, wheel_path, check):
    if destination.name == "01":
        raise TeacherStop("illegal_action")
    time.sleep(60)


def one_differs(destination, spec, *, wheel_path, check):
    script = SCRIPT_X if destination.name == "02" else SCRIPT_Y
    return synthetic_block(
        destination, spec, wheel_path=wheel_path, check=check, script=script
    )
