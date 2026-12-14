"""#637の本評価が使うseed allocation（Seed Registry）。予約・遷移はここでは行わない。

populationの値はすべてこの用途の固定定数で、引数から作らない
（``measurement_allocation_guard.AllocationPreset``）。本評価は、live ledgerにある
未消費のRESERVED allocationで、そのallocationの ``arena_revision`` と
``protocol_revision`` がどちらも実行するclean Arena revisionと一致するときだけ始まる。
``require_allocation_binding`` には無いrevisionの検査をここで足す。成功後のCOMMITTED、
STOP・中止後のRETIREDは、別承認の正式workflowで記録する。

SEEDSは実行票で提案する範囲で、予約の承認前は ``authorize`` が必ず止まる
（ledgerにallocationがない）。範囲を変えるときはこの定数を変えるPRが要る。
"""

from pathlib import Path

from lisjong_arena import measurement_allocation_guard as guard
from lisjong_arena import seed_registry

OWNER_ISSUE = "lisbun/lisjong-arena#637"
PROTOCOL = "arena-learning-one-player-monzen-v1"
SEED_DOMAIN = "lisjong-engine-project-standard-v1-hanchan-v1"
POPULATION = "learning-one-player-22"
SPLIT = "DEVELOPMENT"
PROVENANCE_REFERENCE = (
    "https://github.com/lisbun/lisjong-learning/issues/22#issuecomment-7670384042"
)
START_COUNT = 5000
SEEDS = tuple(range(637_000, 637_000 + START_COUNT))
"""実行票で提案する範囲（昇順）。各seedのmatch seedの東1局（ordinal 1）を1開始に使う。"""
USED_RANGES = (range(0, 2500), range(472_000, 472_007))
"""全domainを塞ぐ旧domainと、registry外で使った#472の開発seed。"""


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
    return authorize_preset(
        ledger_path, allocation_identity, arena_revision, preset(), PROVENANCE_REFERENCE
    )


def authorize_preset(
    ledger_path: str | Path,
    allocation_identity: str,
    arena_revision: str,
    fixed: guard.AllocationPreset,
    provenance_reference: str,
) -> dict[str, object]:
    """``authorize`` の本体。``fixed`` は呼び出すprotocolの固定定数（#642と共有）。"""
    ledger = guard.load_live_ledger(Path(ledger_path))
    binding, record = guard.authorize(
        ledger, allocation_identity, fixed, arena_revision=arena_revision
    )
    if record["protocol_revision"] != arena_revision:
        raise guard.AllocationGuardError(
            f"allocation protocol_revision {record['protocol_revision']} is not the "
            f"executing revision {arena_revision}"
        )
    if record["provenance_reference"] != provenance_reference:
        raise guard.AllocationGuardError("allocation provenance_reference differs")
    return {
        **binding,
        "arena_revision": record["arena_revision"],
        "protocol_revision": record["protocol_revision"],
        "state": record["state"],
    }


def require_still_reserved(
    ledger_path: str | Path, binding: dict, arena_revision: str
) -> None:
    """runの終わりにも同じallocationがRESERVEDのままであること。

    ``ledger_revision`` は無関係な予約・遷移でも進むので比べない（seed_registryと同じ）。
    """
    require_unchanged(
        authorize(ledger_path, binding["allocation_identity"], arena_revision), binding
    )


def require_unchanged(current: dict, binding: dict) -> None:
    if {k: v for k, v in current.items() if k != "ledger_revision"} != {
        k: v for k, v in binding.items() if k not in ("ledger_revision", "seeds")
    }:
        raise guard.AllocationGuardError("the allocation changed during the run")


def collisions(ledger_path: str | Path) -> list:
    """提案範囲と、live ledgerの既存allocationとの重なり（予約前のfreshness確認用）。"""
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
    "authorize_preset",
    "collisions",
    "preset",
    "require_still_reserved",
    "require_unchanged",
]
