"""#642の本評価が使うseed allocation（Seed Registry）。予約・遷移はここでは行わない。

検査は#637と同じ関数（``learning_one_player_development.allocation``）で、populationの値は
この用途の固定定数だけを使う。本評価は、live ledgerにある未消費のRESERVED allocationで、
``arena_revision`` と ``protocol_revision`` がどちらも実行するrevisionと一致するときだけ
始まる。SEEDSは実行票で提案する範囲で、予約は個別承認の正式workflowで行う。
"""

from pathlib import Path

from lisjong_arena import measurement_allocation_guard as guard
from lisjong_arena import seed_registry
from lisjong_arena.learning_one_player_development import allocation as shared

OWNER_ISSUE = "lisbun/lisjong-arena#642"
PROTOCOL = "arena-learning-one-player-monzen-v2"
SEED_DOMAIN = shared.SEED_DOMAIN
POPULATION = "learning-one-player-29"
SPLIT = "DEVELOPMENT"
PROVENANCE_REFERENCE = (
    "https://github.com/lisbun/lisjong-learning/issues/29#issuecomment-7699643606"
)
"""Learning #29 計画v1.1（v1への差分）。"""
START_COUNT = 10_000
SEEDS = tuple(range(642_000, 642_000 + START_COUNT))
"""昇順。各seedのmatch seedの東1局（ordinal 1）を1開始に使う。"""
USED_RANGES = (
    *shared.USED_RANGES,
    range(shared.SEEDS[0], shared.SEEDS[-1] + 1),
)
"""#637の範囲（COMMITTED）を加えたもの。"""


def preset() -> guard.AllocationPreset:
    return guard.AllocationPreset(
        owner_issue=OWNER_ISSUE,
        protocol=PROTOCOL,
        seed_domain=SEED_DOMAIN,
        population=POPULATION,
        split=SPLIT,
        seeds=SEEDS,
        splits=((SPLIT, SEEDS),),
        split_sizes=(START_COUNT,),
        used_ranges=USED_RANGES,
    )


def authorize(
    ledger_path: str | Path, allocation_identity: str, arena_revision: str
) -> dict[str, object]:
    """live ledgerのRESERVED allocationを検査し、planに残すbindingを返す。"""
    return shared.authorize_preset(
        ledger_path, allocation_identity, arena_revision, preset(), PROVENANCE_REFERENCE
    )


def require_still_reserved(
    ledger_path: str | Path, binding: dict, arena_revision: str
) -> None:
    """runの始めと終わりに、planを作った時と同じallocationがRESERVEDのままであること。"""
    shared.require_unchanged(
        authorize(ledger_path, binding["allocation_identity"], arena_revision), binding
    )


def collisions(ledger_path: str | Path) -> list:
    """提案範囲と既存allocationの重なり（全domain、予約前のfreshness確認用）。"""
    ledger = seed_registry.load_ledger(ledger_path, strict_serialization=False)
    return sorted(set(SEEDS) & seed_registry.allocated_seeds(ledger))


__all__ = [
    "OWNER_ISSUE",
    "POPULATION",
    "PROTOCOL",
    "PROVENANCE_REFERENCE",
    "SEEDS",
    "SEED_DOMAIN",
    "SPLIT",
    "START_COUNT",
    "USED_RANGES",
    "authorize",
    "collisions",
    "preset",
    "require_still_reserved",
]
