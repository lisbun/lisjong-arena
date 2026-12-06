"""lisjong #387: 6候補を同時にshadow評価する発動頻度測定（RR基準run、最初の分岐の記録）。

```text
基準run   1 seed × 焦点席 s（0..3）: 席 s = RR、他3席 = 現Heuristic Champion
          （半荘ごと・席ごとに新しいPolicy。RuleSetは``locked_rules()``）
shadow    焦点席の判断ごとに、RRの行動を先に確定して対局へ適用する。同じ
          ``DecisionContext``（同じ公開観測・合法手集合）で6候補を固定順に評価する
          （適用しない）。候補は(seed, 焦点席)ごとに新しいinstanceで、候補間で
          状態を共有しない。候補ごとに最初に行動がRRと異なった判断を記録し、
          その候補のshadowはそこで終える（以降のRR経路は候補のon-policy経路ではない）
範囲      ``all-last``: lisjongの``is_all_last``が真の判断だけ評価する（測定用）
          ``all``: 焦点席のすべての判断を評価する（不変性gate用）
```

区別して数える3つの段階（候補ごと、最初の分岐まで）:

1. ゲート到達: lisjongの``analyze_all_last_placement``が``gate_reached``
2. 規則発動: 同analysisの``fires(rules)``（候補がRRと異なる経路をとる）
3. 実際の行動変更: 候補が返した行動がRRの行動と異なる

発動していない判断で行動が変わる、打牌以外の判断で変わる、候補が例外を出す、
合法でない行動を返す、のいずれかは``ShadowInvariantError``で止める（fail closed）。
Arenaは着順・打点・規則の条件を再計算しない。lisjongのanalysisをそのまま運び、
analysisと実際の行動の整合だけを照合する。

客観記録（``CompletedMatch``のdigest・行動列digest・呼び出し数）とPolicy側の
shadow観測は別の記録として扱う。final pointsは記録しない（頻度測定でpt効果を
見ない）。
"""

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import resource
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from lisjong.policies.all_last_placement_riichi_response import (
    ALL_LAST_PLACEMENT_SEARCH_SPACE_VERSION,
    AllLastPlacementRiichiResponsePolicy,
    AllLastPlacementStage,
    all_last_placement_search_space,
    analyze_all_last_placement,
    is_all_last,
)
from lisjong.policy_contract import execute_policy
from lisjong.policy_contract.action import DiscardAction
from lisjong_engine.seat import Seat as EngineSeat

from lisjong_arena._artifact_io import canonical_json_text
from lisjong_arena.lisjong_engine.hanchan import run_policy_hanchan
from lisjong_arena.policy_catalog import POLICY_CATALOG

from .backend_check import _value_digest, canonical_engine_value
from .call_value_shadow_worker import action_sequence_digest
from .protocol import locked_rules

SHADOW_VERSION = "all-last-placement-shadow-v1"
MODULE = "lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow"
"""``python -m``で起動する完全修飾名（``__name__``は``-m``起動時に``__main__``になる）。"""
BASELINE_IDENTITY = (
    "placement-aware-speed-call-riichi-response-v1.push-dora-1.push-wall-24.fold-dora-1"
)
INCUMBENT_IDENTITY = "placement-aware-speed-call"
SCOPE_ALL_LAST = "all-last"
SCOPE_ALL = "all"
SCOPES = (SCOPE_ALL_LAST, SCOPE_ALL)
SEATS = (0, 1, 2, 3)

CHANGE_TILE_TYPE = "tile-type"
CHANGE_RED_ONLY = "red-only"
CHANGE_TSUMOGIRI_ONLY = "tsumogiri-only"


class ShadowInvariantError(Exception):
    """shadowの不変条件違反。測定をSTOPし、結果を採用しない。"""


@dataclass(frozen=True, slots=True)
class ShadowCandidate:
    """shadow評価する1候補。``factory``は(seed, 焦点席)ごとに新しいPolicyを作る。

    ``analyze(policy_input, discard_actions)``は判断のanalysis（``gate_reached``と
    ``fires(rules)``を持つ）を返す。``rules``は``fires``へ渡す値。
    """

    identity: str
    rules: object
    factory: Callable[[], object]
    analyze: Callable[[object, tuple], object]


def default_candidates() -> tuple[ShadowCandidate, ...]:
    """lisjongの探索空間v1の6候補（固定順）。"""

    def candidate(parameters) -> ShadowCandidate:
        return ShadowCandidate(
            identity=parameters.identity,
            rules=parameters.rules,
            factory=lambda: AllLastPlacementRiichiResponsePolicy(parameters),
            analyze=lambda policy_input, discards: analyze_all_last_placement(
                policy_input, discards, parameters.deal_in_points
            ),
        )

    return tuple(candidate(item) for item in all_last_placement_search_space())


def _fraction_text(value: Fraction | None) -> str | None:
    if value is None:
        return None
    return f"{value.numerator}/{value.denominator}"


def _tile_text(tile) -> str:
    suit = {"manzu": "m", "pinzu": "p", "souzu": "s", "honor": "z"}[
        tile.tile_type.category.value
    ]
    return f"{tile.tile_type.rank}{suit}{'r' if tile.is_red else ''}"


def encode_action(action) -> dict[str, object]:
    """記録用の行動表現（打牌は牌・赤・ツモ切り、それ以外は型名だけ）。"""
    if isinstance(action, DiscardAction):
        return {
            "kind": "discard",
            "tile": _tile_text(action.tile),
            "tsumogiri": action.tsumogiri,
        }
    return {"kind": type(action).__name__}


def change_kind(baseline: DiscardAction, candidate: DiscardAction) -> str:
    if baseline.tile.tile_type != candidate.tile.tile_type:
        return CHANGE_TILE_TYPE
    if baseline.tile.is_red != candidate.tile.is_red:
        return CHANGE_RED_ONLY
    return CHANGE_TSUMOGIRI_ONLY


def _analysis_document(analysis) -> dict[str, object]:
    return {
        "hand_value": _fraction_text(analysis.hand_value),
        "rank_deal": [list(item) for item in analysis.rank_deal],
        "rank_now": analysis.rank_now,
        "rank_win": analysis.rank_win,
        "stage": analysis.stage.value,
        "win_gain": _fraction_text(analysis.win_gain),
    }


class _CandidateState:
    __slots__ = (
        "evaluated",
        "gate_reached",
        "fired",
        "fired_same",
        "first_divergence",
    )

    def __init__(self) -> None:
        self.evaluated = 0
        self.gate_reached = 0
        self.fired = 0
        self.fired_same = 0
        self.first_divergence: dict | None = None


class AllLastPlacementShadow:
    """1つの(seed, 焦点席)の基準runで、候補を同時にshadow評価する観測器。"""

    def __init__(
        self, candidates: Sequence[ShadowCandidate], *, scope: str = SCOPE_ALL_LAST
    ) -> None:
        candidates = tuple(candidates)
        if not candidates or not all(
            isinstance(item, ShadowCandidate) for item in candidates
        ):
            raise TypeError(
                "candidates must be a non-empty sequence of ShadowCandidate"
            )
        identities = [item.identity for item in candidates]
        if len(set(identities)) != len(identities):
            raise ValueError("candidate identities must be unique")
        if scope not in SCOPES:
            raise ValueError(f"scope must be one of {SCOPES}")
        self._candidates = candidates
        self._scope = scope
        # 候補ごとに独立したinstance（候補間・(seed, 席)間で共有しない）
        self._policies = {item.identity: item.factory() for item in candidates}
        self._states = {item.identity: _CandidateState() for item in candidates}
        self._decisions = 0
        self._scoped_decisions = 0
        self._finished = False

    def observe(self, decision, baseline_action) -> None:
        """RRの行動を確定した後に呼ぶ。候補の行動は対局へ適用しない。"""
        if self._finished:
            raise ShadowInvariantError("observe() after finish()")
        index = self._decisions
        self._decisions += 1
        policy_input = decision.input
        if self._scope == SCOPE_ALL_LAST and not is_all_last(policy_input):
            return
        self._scoped_decisions += 1
        discards = tuple(
            action
            for action in decision.legal_actions
            if isinstance(action, DiscardAction)
        )
        for candidate in self._candidates:
            state = self._states[candidate.identity]
            if state.first_divergence is not None:
                continue
            state.evaluated += 1
            analysis = candidate.analyze(policy_input, discards) if discards else None
            gate = analysis is not None and analysis.gate_reached
            fired = analysis is not None and analysis.fires(candidate.rules)
            try:
                action = execute_policy(self._policies[candidate.identity], decision)
            except Exception as error:
                raise ShadowInvariantError(
                    f"{candidate.identity}: candidate failed at decision {index}: "
                    f"{type(error).__name__}: {error}"
                ) from error
            state.gate_reached += gate
            state.fired += fired
            if action == baseline_action:
                state.fired_same += fired
                continue
            if not fired:
                raise ShadowInvariantError(
                    f"{candidate.identity}: action differs from RR at decision {index} "
                    "without a fired rule"
                )
            if not (
                isinstance(action, DiscardAction)
                and isinstance(baseline_action, DiscardAction)
            ):
                raise ShadowInvariantError(
                    f"{candidate.identity}: a non-discard decision differs at {index}"
                )
            round_state = policy_input.round
            state.first_divergence = {
                "analysis": _analysis_document(analysis),
                "baseline_action": encode_action(baseline_action),
                "candidate_action": encode_action(action),
                "change": change_kind(baseline_action, action),
                "decision_index": index,
                "dealer": policy_input.self_seat == round_state.dealer_seat,
                "honba": round_state.honba,
                "round": f"{round_state.round_wind.value}-{round_state.hand_number}",
            }

    def finish(self) -> dict[str, object]:
        """Policy側のshadow観測（客観記録とは別に保存する）。"""
        self._finished = True
        return {
            "candidates": [
                {
                    "evaluated_decisions": state.evaluated,
                    "fired_decisions": state.fired,
                    "fired_same_action_decisions": state.fired_same,
                    "first_divergence": state.first_divergence,
                    "gate_reached_decisions": state.gate_reached,
                    "identity": candidate.identity,
                }
                for candidate in self._candidates
                for state in (self._states[candidate.identity],)
            ],
            "focus_decisions": self._decisions,
            "scope": self._scope,
            "scoped_decisions": self._scoped_decisions,
            "shadow_version": SHADOW_VERSION,
        }


class ShadowedPolicy:
    """基準Policyの行動を先に確定して返し、shadowへは観測だけを渡すproxy。"""

    __slots__ = ("_baseline", "_shadow")

    def __init__(self, baseline, shadow: AllLastPlacementShadow | None) -> None:
        if not callable(getattr(baseline, "choose_action", None)):
            raise TypeError("baseline must provide choose_action()")
        self._baseline = baseline
        self._shadow = shadow

    def choose_action(self, decision):
        action = execute_policy(self._baseline, decision)
        if self._shadow is not None:
            self._shadow.observe(decision, action)
        return action


class _RecordingPolicy:
    """呼び出し数と返した行動の列だけを記録するproxy。判断には触れない。"""

    __slots__ = ("_policy", "actions")

    def __init__(self, policy) -> None:
        self._policy = policy
        self.actions: list = []

    def choose_action(self, decision):
        action = self._policy.choose_action(decision)
        self.actions.append(action)
        return action


def _catalog_factory(identity: str) -> Callable[[], object]:
    spec = POLICY_CATALOG.get(identity)
    if spec is None:
        raise ShadowInvariantError(f"unknown catalog policy {identity!r}")
    return spec.factory


def play_focus_hanchan(
    seed: int,
    focus_seat: int,
    *,
    shadow: AllLastPlacementShadow | None,
    baseline_factory: Callable[[], object] | None = None,
    incumbent_factory: Callable[[], object] | None = None,
    rules=None,
) -> dict[str, object]:
    """基準run（焦点席RR、他3席Champion）を1半荘行い、客観記録を返す。

    ``shadow``がNoneなら観測なし（不変性gateの比較対象）。factoryの省略時は
    ``policy_catalog``のRR / Championを使う（testだけが差し替える）。
    """
    if type(seed) is not int or type(focus_seat) is not int or focus_seat not in SEATS:
        raise ValueError("seed must be an int and focus_seat one of 0..3")
    baseline_factory = baseline_factory or _catalog_factory(BASELINE_IDENTITY)
    incumbent_factory = incumbent_factory or _catalog_factory(INCUMBENT_IDENTITY)
    recorders = {}
    for index, seat in enumerate(EngineSeat):
        if index == focus_seat:
            policy = ShadowedPolicy(baseline_factory(), shadow)
        else:
            policy = incumbent_factory()
        recorders[seat] = _RecordingPolicy(policy)
    selector_calls: Counter = Counter()

    def count_selector(seat: EngineSeat) -> None:
        selector_calls[seat] += 1

    match = run_policy_hanchan(
        recorders,
        seed=seed,
        rules=locked_rules() if rules is None else rules,
        on_selector_call=count_selector,
    )
    return {
        "action_sequence_sha256": [
            action_sequence_digest(recorders[seat].actions) for seat in EngineSeat
        ],
        "completed_match_sha256": _value_digest(canonical_engine_value(match)),
        "end_reason": match.end_reason.name,
        "focus_seat": focus_seat,
        "round_count": len(match.history),
        "seed": seed,
        "selector_call_counts": [selector_calls[seat] for seat in EngineSeat],
    }


def require_invariant(unshadowed: dict, shadowed: dict) -> None:
    """shadowあり / なしの客観記録の完全一致を要求する（不一致はSTOP）。"""
    if unshadowed != shadowed:
        differing = sorted(
            key
            for key in set(unshadowed) | set(shadowed)
            if unshadowed.get(key) != shadowed.get(key)
        )
        raise ShadowInvariantError(
            "shadowed and unshadowed runs differ for "
            f"seed {shadowed.get('seed')} seat {shadowed.get('focus_seat')}: {differing}"
        )


# ---------------------------------------------------------------------------
# 集計（全(seed, 焦点席)がそろったときだけ）
# ---------------------------------------------------------------------------


def _round_group(round_label: str) -> str:
    return "south-4" if round_label == "south-4" else "west-or-later"


def _require_counts(shadow: dict, key) -> None:
    """件数の整合: 0 ≤ 発動 ≤ ゲート到達 ≤ 評価 ≤ 範囲内 ≤ 焦点席の判断。

    発動 = 発動したが行動が同じ + 分岐（0か1）。scope ``all``では範囲内 = 全判断。
    """

    def count(document: dict, name: str) -> int:
        value = document.get(name)
        if type(value) is not int or value < 0:
            raise ShadowInvariantError(f"{name} is not a count at {key}")
        return value

    focus = count(shadow, "focus_decisions")
    scoped = count(shadow, "scoped_decisions")
    if scoped > focus or (shadow["scope"] == SCOPE_ALL and scoped != focus):
        raise ShadowInvariantError(f"scoped decisions are inconsistent at {key}")
    for entry in shadow["candidates"]:
        evaluated = count(entry, "evaluated_decisions")
        gate = count(entry, "gate_reached_decisions")
        fired = count(entry, "fired_decisions")
        fired_same = count(entry, "fired_same_action_decisions")
        divergence = entry.get("first_divergence")
        if divergence is not None and type(divergence) is not dict:
            raise ShadowInvariantError(f"first_divergence is malformed at {key}")
        if not (
            fired <= gate <= evaluated <= scoped
            and fired == fired_same + (divergence is not None)
        ):
            raise ShadowInvariantError(
                f"{entry.get('identity')}: counts are inconsistent at {key}"
            )


def summarize(
    records: Iterable[dict],
    *,
    seeds: Sequence[int],
    candidate_identities: Sequence[str],
    scope: str = SCOPE_ALL_LAST,
) -> dict[str, object]:
    """``{"objective": ..., "shadow": ...}``の記録から候補別の頻度を集計する。

    計画した全(seed, 焦点席)がちょうど1件ずつそろい、shadowのversion・scope・
    候補の並びが一致しなければ``ShadowInvariantError``（欠落・重複・不整合）。
    分母は全seed × 4席（候補間で共通）。判定・区間は出さない。
    """
    seeds = tuple(seeds)
    if len(set(seeds)) != len(seeds) or not seeds:
        raise ShadowInvariantError("seeds must be non-empty and unique")
    identities = tuple(candidate_identities)
    expected = {(seed, seat) for seed in seeds for seat in SEATS}
    seen: dict[tuple[int, int], dict] = {}
    for record in records:
        objective = record.get("objective")
        shadow = record.get("shadow")
        if type(objective) is not dict or type(shadow) is not dict:
            raise ShadowInvariantError("record must have objective and shadow")
        key = (objective.get("seed"), objective.get("focus_seat"))
        if key not in expected:
            raise ShadowInvariantError(f"unplanned record {key}")
        if key in seen:
            raise ShadowInvariantError(f"duplicate record {key}")
        if (
            shadow.get("shadow_version") != SHADOW_VERSION
            or shadow.get("scope") != scope
        ):
            raise ShadowInvariantError(f"shadow version / scope mismatch at {key}")
        entries = shadow.get("candidates")
        if type(entries) is not list or [
            entry.get("identity") for entry in entries
        ] != list(identities):
            raise ShadowInvariantError(f"candidate list mismatch at {key}")
        _require_counts(shadow, key)
        seen[key] = shadow
    missing = sorted(expected - set(seen))
    if missing:
        raise ShadowInvariantError(
            f"{len(missing)} planned records are missing: {missing[:4]}"
        )

    all_last_reached = sum(1 for shadow in seen.values() if shadow["scoped_decisions"])
    summary_candidates = []
    for position, identity in enumerate(identities):
        gate_targets = fired_targets = 0
        gate_decisions = fired_decisions = fired_same = 0
        divergent_seeds: set[int] = set()
        breakdown: dict[str, Counter] = {
            name: Counter()
            for name in ("change", "dealer", "rank_now", "round", "rule")
        }
        divergences = 0
        for (seed, _seat), shadow in sorted(seen.items()):
            entry = shadow["candidates"][position]
            gate_decisions += entry["gate_reached_decisions"]
            fired_decisions += entry["fired_decisions"]
            fired_same += entry["fired_same_action_decisions"]
            gate_targets += entry["gate_reached_decisions"] > 0
            fired_targets += entry["fired_decisions"] > 0
            divergence = entry["first_divergence"]
            if divergence is None:
                continue
            if entry["fired_decisions"] < 1:
                raise ShadowInvariantError(
                    f"divergence without a fired rule: {identity}"
                )
            divergences += 1
            divergent_seeds.add(seed)
            analysis = divergence["analysis"]
            breakdown["rule"][analysis["stage"]] += 1
            breakdown["round"][_round_group(divergence["round"])] += 1
            breakdown["dealer"]["dealer" if divergence["dealer"] else "child"] += 1
            breakdown["rank_now"][str(analysis["rank_now"])] += 1
            breakdown["change"][divergence["change"]] += 1
        summary_candidates.append(
            {
                "breakdown": {
                    name: dict(sorted(counter.items()))
                    for name, counter in breakdown.items()
                },
                "divergent_seed_count": len(divergent_seeds),
                "divergent_targets": divergences,
                "fired_decisions": fired_decisions,
                "fired_same_action_decisions": fired_same,
                "fired_targets": fired_targets,
                "gate_reached_decisions": gate_decisions,
                "gate_reached_targets": gate_targets,
                "identity": identity,
            }
        )
    return {
        "all_last_reached_targets": all_last_reached,
        "candidates": summary_candidates,
        "seed_count": len(seeds),
        "shadow_version": SHADOW_VERSION,
        "target_count": len(expected),
        "scope": scope,
    }


# ---------------------------------------------------------------------------
# 実行計画・seedの適格性
# ---------------------------------------------------------------------------

PLAN_KIND = "all-last-placement-shadow-plan-v1"
PLAN_FILE = "plan.json"
STAGE_G1 = "G1"
STAGE_G2 = "G2"
STAGE_M = "M"
STAGES = (STAGE_G1, STAGE_G2, STAGE_M)
STAGE_PROTOCOL = {
    STAGE_G1: {"scope": SCOPE_ALL, "compare_unshadowed": True},
    STAGE_G2: {"scope": SCOPE_ALL_LAST, "compare_unshadowed": True},
    STAGE_M: {"scope": SCOPE_ALL_LAST, "compare_unshadowed": False},
}
"""段階ごとのscopeとshadowなしとの比較（protocolの不変条件。callerは選べない）。"""
STAGE_GATES = {STAGE_G1: (), STAGE_G2: (STAGE_G1,), STAGE_M: (STAGE_G1, STAGE_G2)}
"""各段階の前に独立readbackでPASSしている必要がある段階（この順）。"""

OVERALL_LIMITS = {
    "cpu_seconds": 30 * 3600,
    "output_bytes": 100_000_000,
    "wall_seconds": 9 * 3600,
}
"""G1 + G2 + Mの累積上限（#387の実行計画）。"""
MAX_PARALLELISM = 4
MAX_TOTAL_RSS_KIB = 6 * 1024 * 1024
"""同時に動くshardのpeak RSS上限の合計（parallelism × max_rss_kib）。"""
STALL_GRACE_SECONDS = 300.0
"""起動（import・環境検査）と1組の上限に加える、進捗のない時間の猶予。"""

ELIGIBLE_SEED_SOURCE = {
    "allocation_identity": (
        "a299249d70bd7fd097961a664925bb8dc6adcdfea8162f2ea5fe85e8856e2fea"
    ),
    "owner_issue": "lisbun/lisjong#384",
    "owner_repository": "lisbun/lisjong-arena",
    "seed_domain": "lisjong-engine-project-standard-v1-hanchan-v1",
    "seed_membership": {"first": 386000, "kind": "range", "last": 388399},
    "split": "DEVELOPMENT-SELECT",
    "state": "COMMITTED",
}
"""#387の頻度測定に使ってよい唯一のallocation（#384のDEVELOPMENT-SELECT、使用済み）。"""
PERMITTED_SEED_RANGE = (386000, 386199)
"""上のallocationのうち、#387の計画が使う範囲（両端を含む）。"""


def parse_seed_range(text: str) -> tuple[int, ...]:
    first, separator, last = text.partition("..")
    if not separator:
        raise argparse.ArgumentTypeError("seed range must be FIRST..LAST")
    first_seed, last_seed = int(first), int(last)
    if first_seed < 0 or last_seed < first_seed:
        raise argparse.ArgumentTypeError(
            "seed range must be ascending and non-negative"
        )
    return tuple(range(first_seed, last_seed + 1))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def require_eligible_seeds(
    seeds: Sequence[int], ledger_path: Path, *, ledger_revision: str
) -> dict[str, object]:
    """seedが#387の固定したallocation・split・domain・owner・許可範囲に入ることを要求する。

    live ledgerのsnapshot（``ledger_path``、``seed-registry`` branchの``ledger_revision``
    から取り出したもの）に、固定したallocationがちょうど1件、固定した内容で
    COMMITTEDとして存在し、同じdomainの他のallocation（状態を問わない。COMMITTEDの
    formal test・OFFLINE-EVAL・RESERVED・RETIREDを含む）がseedと重ならないこと。
    満たせば、計画へ記録する出所（allocation identity・ledgerのrevisionとSHA-256）を返す。
    """
    from lisjong_arena import seed_registry

    if _FULL_COMMIT.fullmatch(str(ledger_revision)) is None:
        raise ShadowInvariantError("ledger revision must be a full commit ID")
    seeds = tuple(seeds)
    first, last = PERMITTED_SEED_RANGE
    if not seeds or any(type(seed) is not int for seed in seeds):
        raise ShadowInvariantError("seeds must be a non-empty sequence of int")
    outside = [seed for seed in seeds if not first <= seed <= last]
    if outside:
        raise ShadowInvariantError(
            f"{len(outside)} seeds are outside the permitted range "
            f"{first}..{last}: {outside[:4]}"
        )
    ledger_sha256 = _file_sha256(ledger_path)
    ledger = seed_registry.load_ledger(ledger_path)
    identity = ELIGIBLE_SEED_SOURCE["allocation_identity"]
    fixed = [
        record
        for record in ledger["allocations"]
        if record.get("allocation_identity") == identity
    ]
    if len(fixed) != 1:
        raise ShadowInvariantError(
            f"the eligible allocation is not in the ledger exactly once ({len(fixed)})"
        )
    for key, value in ELIGIBLE_SEED_SOURCE.items():
        if fixed[0].get(key) != value:
            raise ShadowInvariantError(
                f"the eligible allocation differs from the fixed source at {key}"
            )
    members = set(seed_registry.seeds_from_membership(fixed[0]["seed_membership"]))
    if not set(seeds) <= members:
        raise ShadowInvariantError("seeds are not members of the eligible allocation")
    for record in ledger["allocations"]:
        if record is fixed[0] or record.get("seed_domain") != fixed[0]["seed_domain"]:
            continue
        overlap = set(seeds) & set(
            seed_registry.seeds_from_membership(record["seed_membership"])
        )
        if overlap:
            raise ShadowInvariantError(
                f"seeds overlap another allocation "
                f"({record.get('split')} / {record.get('state')}): "
                f"{sorted(overlap)[:4]}"
            )
    return {
        "allocation_identity": identity,
        "ledger_revision": ledger_revision,
        "ledger_sha256": ledger_sha256,
    }


_FULL_COMMIT = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _environment(wheel_path: str) -> dict[str, object]:
    """実行環境（#591と同じlocal wheelの束縛に、CPU・platform・thread設定を加える）。"""
    from .riichi_response_hanchan import local_environment_document

    return {
        **local_environment_document(wheel_path),
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "thread_environment": {
            name: os.environ.get(name)
            for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "RAYON_NUM_THREADS")
        },
    }


def shard_tasks(plan: dict, shard_index: int) -> list[tuple[int, int]]:
    """計画からshardの(seed, 焦点席)を順に導く。全(seed, 席)を通し番号でshardへ配る。"""
    seeds = _plan_seeds(plan)
    shard_count = plan["shard_count"]
    if type(shard_index) is not int or not 0 <= shard_index < shard_count:
        raise ShadowInvariantError(f"shard index {shard_index!r} is not in the plan")
    pairs = [(seed, seat) for seed in seeds for seat in SEATS]
    return [
        pair
        for position, pair in enumerate(pairs)
        if position % shard_count == shard_index
    ]


def _plan_seeds(plan: dict) -> tuple[int, ...]:
    seeds = plan["seeds"]
    return tuple(range(seeds["first"], seeds["last"] + 1))


def _check_limits(limits: dict) -> None:
    names = {
        "max_cpu_seconds",
        "max_output_bytes",
        "max_pair_seconds",
        "max_rss_kib",
        "max_shard_output_bytes",
        "max_shard_wall_seconds",
        "max_wall_seconds",
    }
    if type(limits) is not dict or set(limits) != names:
        raise ShadowInvariantError(f"limits must have exactly {sorted(names)}")
    for name, value in limits.items():
        if type(value) not in (int, float) or not value > 0:
            raise ShadowInvariantError(f"limit {name} must be positive")


def create_plan(
    *,
    stage: str,
    seeds: Sequence[int],
    shard_count: int,
    parallelism: int,
    limits: dict,
    seed_source: dict,
    arena_revision: str,
    wheel_sha256: str,
    gates: Sequence[dict] = (),
    run_id: str | None = None,
) -> dict[str, object]:
    """実行前に固定する計画。段階のprotocol・上限・seedの出所・revision・wheelを束ねる。

    ``gates``は``verify_gate``の結果（この段階の前にPASSした段階、``STAGE_GATES``の順）。
    段階の上限は、全体の上限からgateの実使用量を引いた残りに収まらなければならない。
    """
    if stage not in STAGES:
        raise ShadowInvariantError(f"stage must be one of {STAGES}")
    seeds = tuple(seeds)
    if not seeds or seeds != tuple(range(seeds[0], seeds[-1] + 1)):
        raise ShadowInvariantError("seeds must be one ascending range")
    if type(shard_count) is not int or not 1 <= shard_count <= len(seeds) * 4:
        raise ShadowInvariantError("shard_count must be in 1..number of pairs")
    if type(parallelism) is not int or not 1 <= parallelism <= MAX_PARALLELISM:
        raise ShadowInvariantError(f"parallelism must be in 1..{MAX_PARALLELISM}")
    _check_limits(limits)
    if parallelism * limits["max_rss_kib"] > MAX_TOTAL_RSS_KIB:
        raise ShadowInvariantError("parallelism × max_rss_kib exceeds the memory cap")
    if _FULL_COMMIT.fullmatch(str(arena_revision)) is None:
        raise ShadowInvariantError("arena_revision must be a full commit ID")
    if _SHA256.fullmatch(str(wheel_sha256)) is None:
        raise ShadowInvariantError("wheel_sha256 must be a SHA-256")
    gates = [dict(gate) for gate in gates]
    if [gate.get("stage") for gate in gates] != list(STAGE_GATES[stage]):
        raise ShadowInvariantError(
            f"stage {stage} needs the passed gates {STAGE_GATES[stage]}"
        )
    candidates = [item.identity for item in default_candidates()]
    for gate in gates:
        if (
            gate.get("arena_revision") != arena_revision
            or gate.get("wheel_sha256") != wheel_sha256
            or gate.get("seed_source") != seed_source
            or gate.get("candidates") != candidates
        ):
            raise ShadowInvariantError(
                f"gate {gate.get('stage')} ran with another revision, wheel, "
                "seed source or candidates"
            )
        gate_seeds = gate.get("seeds")
        if not (seeds[0] <= gate_seeds["first"] <= gate_seeds["last"] <= seeds[-1]):
            raise ShadowInvariantError(f"gate {gate['stage']} seeds are not in range")
    if len(gates) == 2 and gates[1].get("gates") != [gates[0]["verify_sha256"]]:
        raise ShadowInvariantError("G2 did not pass on top of this G1")
    used = {name: sum(gate["usage"][name] for gate in gates) for name in OVERALL_LIMITS}
    remaining = {name: OVERALL_LIMITS[name] - used[name] for name in OVERALL_LIMITS}
    for name in OVERALL_LIMITS:
        if limits[f"max_{name}"] > remaining[name]:
            raise ShadowInvariantError(
                f"max_{name} {limits[f'max_{name}']} exceeds the remaining overall "
                f"budget {remaining[name]}"
            )
    return {
        "arena_revision": arena_revision,
        "candidates": candidates,
        "gates": [gate["verify_sha256"] for gate in gates],
        "gate_usage": used,
        "limits": dict(limits),
        "overall_limits": dict(OVERALL_LIMITS),
        "parallelism": parallelism,
        "plan_kind": PLAN_KIND,
        "run_id": run_id if run_id is not None else secrets.token_hex(16),
        "search_space_version": ALL_LAST_PLACEMENT_SEARCH_SPACE_VERSION,
        "seed_source": dict(seed_source),
        "seeds": {"count": len(seeds), "first": seeds[0], "last": seeds[-1]},
        "shadow_version": SHADOW_VERSION,
        "shard_count": shard_count,
        "stage": stage,
        **STAGE_PROTOCOL[stage],
        "wheel_sha256": wheel_sha256,
    }


def write_plan(output: Path, plan: dict) -> str:
    """空のdirectoryへ計画を書き、そのSHA-256（run identity）を返す。"""
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ShadowInvariantError(f"{output} is not empty")
    path = output / PLAN_FILE
    path.write_text(canonical_json_text(plan), encoding="utf-8")
    return _file_sha256(path)


def read_plan(output: Path) -> tuple[dict, str]:
    path = output / PLAN_FILE
    if not path.is_file():
        raise ShadowInvariantError(f"{path} is missing")
    data = path.read_bytes()
    plan = json.loads(data)
    if type(plan) is not dict or plan.get("plan_kind") != PLAN_KIND:
        raise ShadowInvariantError("not an all-last placement shadow plan")
    if data.decode("utf-8") != canonical_json_text(plan):
        raise ShadowInvariantError("plan is not in canonical form")
    stage = plan.get("stage")
    if stage not in STAGES or any(
        plan.get(key) != value for key, value in STAGE_PROTOCOL[stage].items()
    ):
        raise ShadowInvariantError("plan stage protocol mismatch")
    if (
        plan.get("shadow_version") != SHADOW_VERSION
        or plan.get("search_space_version") != ALL_LAST_PLACEMENT_SEARCH_SPACE_VERSION
        or plan.get("candidates") != [item.identity for item in default_candidates()]
    ):
        raise ShadowInvariantError("plan was made for another shadow version")
    _check_limits(plan.get("limits"))
    return plan, _sha256_bytes(data)


# ---------------------------------------------------------------------------
# 1 shardの実行（監督processから起動される子process）
# ---------------------------------------------------------------------------

STOP_EXIT_CODE = 2
OBJECTIVE_PREFIX = "objective"
SHADOW_PREFIX = "shadow"
TIMING_PREFIX = "timings"
RECORD_PREFIXES = (OBJECTIVE_PREFIX, SHADOW_PREFIX, TIMING_PREFIX)


def _label(shard_index: int, shard_count: int) -> str:
    return f"shard-{shard_index:03d}-of-{shard_count:03d}"


def _shard_files(output: Path, shard_index: int, shard_count: int) -> dict[str, Path]:
    label = _label(shard_index, shard_count)
    return {
        **{prefix: output / f"{prefix}-{label}.jsonl" for prefix in RECORD_PREFIXES},
        "manifest": output / f"manifest-{label}.json",
        "done": output / f"DONE-{label}.json",
        "stop": output / f"STOP-{label}.json",
        "log": output / f"log-{label}.txt",
    }


def _append_line(path: Path, document: dict) -> int:
    text = json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    return len(text.encode("utf-8"))


def _peak_rss_kib() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def run_shard(
    *,
    plan: dict,
    plan_sha256: str,
    shard_index: int,
    output: Path,
    candidates: Sequence[ShadowCandidate] | None = None,
    play: Callable[..., dict] = play_focus_hanchan,
    manifest: dict | None = None,
) -> dict[str, object]:
    """計画の1 shardを逐次実行する。上限超過・不一致・例外はSTOPし、STOPを残す。

    記録の各行と完了markerに計画のSHA-256を入れ、完了markerには各記録fileの
    SHA-256を入れる（同じ設定の別runや別shardの記録と取り違えない）。
    出力はwrite-once（既存ファイルがあれば開始しない）。
    """
    candidates = default_candidates() if candidates is None else tuple(candidates)
    if [item.identity for item in candidates] != plan["candidates"]:
        raise ShadowInvariantError("candidates differ from the plan")
    shard_count = plan["shard_count"]
    tasks = shard_tasks(plan, shard_index)
    files = _shard_files(output, shard_index, shard_count)
    existing = [path for name, path in files.items() if name != "log" and path.exists()]
    if existing:
        raise ShadowInvariantError(f"output already exists: {existing[0]}")
    limits = plan["limits"]
    scope = plan["scope"]
    compare_unshadowed = plan["compare_unshadowed"]
    manifest_document = {
        **(manifest or {}),
        "plan_sha256": plan_sha256,
        "run_id": plan["run_id"],
        "shard": [shard_index, shard_count],
        "task_count": len(tasks),
    }
    files["manifest"].write_text(
        canonical_json_text(manifest_document), encoding="utf-8"
    )
    started = time.perf_counter()
    written = files["manifest"].stat().st_size
    completed = 0

    def stop(reason: str) -> dict:
        document = {
            "completed_tasks": completed,
            "plan_sha256": plan_sha256,
            "reason": reason,
        }
        files["stop"].write_text(canonical_json_text(document), encoding="utf-8")
        return {"status": "STOP", **document}

    for seed, seat in tasks:
        pair_started = time.perf_counter()
        try:
            unshadowed = None
            unshadowed_time = None
            if compare_unshadowed:
                cpu_started = time.process_time()
                unshadowed = play(seed, seat, shadow=None)
                unshadowed_time = {
                    "cpu_seconds": time.process_time() - cpu_started,
                    "wall_seconds": time.perf_counter() - pair_started,
                }
            shadowed_started = time.perf_counter()
            cpu_started = time.process_time()
            shadow = AllLastPlacementShadow(candidates, scope=scope)
            shadowed = play(seed, seat, shadow=shadow)
            shadowed_time = {
                "cpu_seconds": time.process_time() - cpu_started,
                "wall_seconds": time.perf_counter() - shadowed_started,
            }
            if compare_unshadowed:
                require_invariant(unshadowed, shadowed)
            observation = shadow.finish()
        except ShadowInvariantError as error:
            return stop(f"INVALID: {error}")
        except Exception as error:  # noqa: BLE001 - 実行エラーはSTOP（再試行しない）
            return stop(
                f"ERROR at seed {seed} seat {seat}: {type(error).__name__}: {error}"
            )
        wall = time.perf_counter() - pair_started
        timing = {
            "focus_seat": seat,
            "pair_wall_seconds": wall,
            "peak_rss_kib": _peak_rss_kib(),
            "plan_sha256": plan_sha256,
            "seed": seed,
            "shadowed": shadowed_time,
            "unshadowed": unshadowed_time,
        }
        written += _append_line(
            files[OBJECTIVE_PREFIX],
            {**shadowed, "plan_sha256": plan_sha256, "unshadowed": unshadowed},
        )
        written += _append_line(
            files[SHADOW_PREFIX],
            {
                "focus_seat": seat,
                "plan_sha256": plan_sha256,
                "seed": seed,
                **observation,
            },
        )
        written += _append_line(files[TIMING_PREFIX], timing)
        completed += 1
        if wall > limits["max_pair_seconds"]:
            return stop(f"LIMIT: pair wall {wall:.1f}s > {limits['max_pair_seconds']}")
        if time.perf_counter() - started > limits["max_shard_wall_seconds"]:
            return stop(f"LIMIT: shard wall > {limits['max_shard_wall_seconds']}")
        if timing["peak_rss_kib"] > limits["max_rss_kib"]:
            return stop(
                f"LIMIT: peak RSS {timing['peak_rss_kib']} KiB > {limits['max_rss_kib']}"
            )
        if written > limits["max_shard_output_bytes"]:
            return stop(
                f"LIMIT: output {written} bytes > {limits['max_shard_output_bytes']}"
            )
    document = {
        "completed_tasks": completed,
        "files": {
            name: {
                "bytes": files[name].stat().st_size,
                "sha256": _file_sha256(files[name]),
            }
            for name in ("manifest", *RECORD_PREFIXES)
            if files[name].exists()
        },
        "plan_sha256": plan_sha256,
        "wall_seconds": time.perf_counter() - started,
    }
    files["done"].write_text(canonical_json_text(document), encoding="utf-8")
    return {"status": "DONE", **document}


# ---------------------------------------------------------------------------
# 監督process（全shardを束ね、累積上限・ハング・残存processを外から強制する）
# ---------------------------------------------------------------------------

SUPERVISOR_DONE = "SUPERVISOR-DONE.json"
SUPERVISOR_STOP = "SUPERVISOR-STOP.json"
SUMMARY_FILE = "summary.json"
VERIFY_FILE = "VERIFY-PASS.json"
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


EXIT_RACE_RETRIES = 20
EXIT_RACE_SECONDS = 0.05
"""読めない子を回収できるか確かめる回数と間隔（合計約1秒）。"""


class MonitorUnavailableError(Exception):
    """子processの資源を読めない（監視不能はfail closed）。"""


def read_process_usage(pid: int) -> dict[str, float]:
    """Linuxの``/proc``から子processのCPU時間とpeak RSS（VmHWM）を読む。

    終了してまだ回収していない子（zombie、state ``Z``）はmemoryを手放しており
    VmHWMがない。そのときはpeak RSSを0として返し（監督は既に読んだ値と、回収時の
    rusageの``ru_maxrss``を使う）、監視不能とはみなさない。
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        status = Path(f"/proc/{pid}/status").read_text(encoding="ascii")
    except OSError as error:
        raise MonitorUnavailableError(f"cannot read /proc/{pid}: {error}") from error
    fields = stat.rsplit(")", 1)[1].split()
    cpu = (int(fields[11]) + int(fields[12])) / _CLOCK_TICKS
    match = re.search(r"^VmHWM:\s+(\d+) kB$", status, re.MULTILINE)
    if match is None:
        if fields[0] == "Z":
            return {"cpu_seconds": cpu, "peak_rss_kib": 0}
        raise MonitorUnavailableError(f"/proc/{pid}/status has no VmHWM")
    return {"cpu_seconds": cpu, "peak_rss_kib": int(match.group(1))}


def _kill_on_parent_death() -> None:  # pragma: no cover - 子processで実行
    """監督processが消えたら子processも止まるようにする（Linuxのprctl）。"""
    import ctypes
    import signal

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
    if os.getppid() == 1:
        os._exit(STOP_EXIT_CODE)


def _directory_bytes(output: Path) -> int:
    return sum(path.stat().st_size for path in output.iterdir() if path.is_file())


def supervise(
    output: Path,
    *,
    command: Callable[[int], list[str]],
    poll_seconds: float = 2.0,
    terminate_grace_seconds: float = 10.0,
    stall_grace_seconds: float = STALL_GRACE_SECONDS,
    usage_reader: Callable[[int], dict[str, float]] = read_process_usage,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    """計画の全shardを最大``parallelism``個ずつ子processで実行し、外から上限を強制する。

    - 段階の累積CPU（終了した子のrusage + 実行中の子の``/proc``）・経過時間・保存容量、
      子ごとのpeak RSS、1組の上限 + 猶予を超えて進捗（timing行）がない子
    - 子のSTOP・異常終了・監視不能（``/proc``を読めない等）
    のどれかで全shardを止め（SIGTERM → 猶予後SIGKILL、process groupごと）、残存
    processがないことを確かめて``SUPERVISOR-STOP.json``を残す。自動再試行はしない。
    全shardがDONEで正常終了したときだけ``SUPERVISOR-DONE.json``を書く。
    """
    import signal
    import subprocess

    plan, plan_sha256 = read_plan(output)
    if sorted(path.name for path in output.iterdir()) != [PLAN_FILE]:
        raise ShadowInvariantError(f"{output} must hold only {PLAN_FILE}")
    limits = plan["limits"]
    shard_count = plan["shard_count"]
    pending = list(range(shard_count))
    running: dict[int, dict] = {}
    finished: dict[int, dict] = {}
    started = clock()
    stall_limit = limits["max_pair_seconds"] * (2 if plan["compare_unshadowed"] else 1)
    stall_limit += stall_grace_seconds
    reason: str | None = None

    def launch(index: int) -> None:
        log = _shard_files(output, index, shard_count)["log"].open("wb")
        process = subprocess.Popen(
            command(index),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            preexec_fn=_kill_on_parent_death if sys.platform == "linux" else None,
        )
        log.close()
        running[index] = {
            "cpu_seconds": 0.0,
            "last_progress": clock(),
            "peak_rss_kib": 0,
            "process": process,
            "progress_bytes": 0,
        }

    def reap(index: int, status: int, rusage) -> None:
        entry = running.pop(index)
        entry["process"].returncode = os.waitstatus_to_exitcode(status)
        finished[index] = {
            "cpu_seconds": rusage.ru_utime + rusage.ru_stime,
            "exit_code": entry["process"].returncode,
            "peak_rss_kib": max(entry["peak_rss_kib"], rusage.ru_maxrss),
        }

    def usage() -> dict[str, object]:
        return {
            "cpu_seconds": sum(item["cpu_seconds"] for item in finished.values())
            + sum(item["cpu_seconds"] for item in running.values()),
            "output_bytes": _directory_bytes(output),
            "peak_rss_kib": max(
                [
                    item["peak_rss_kib"]
                    for item in (*finished.values(), *running.values())
                ]
                or [0]
            ),
            "wall_seconds": clock() - started,
        }

    def stop_all() -> list[int]:
        for entry in running.values():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(entry["process"].pid, signal.SIGTERM)
        deadline = clock() + terminate_grace_seconds
        while running and clock() < deadline:
            _reap_ready()
            time.sleep(min(0.1, poll_seconds))
        for entry in running.values():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(entry["process"].pid, signal.SIGKILL)
        for index in list(running):
            pid = running[index]["process"].pid
            _, status, rusage = os.wait4(pid, 0)
            reap(index, status, rusage)
        residual = []
        for index in finished:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(running_pids[index], 0)
                residual.append(index)
        return residual

    def _reap_ready() -> None:
        for index in list(running):
            pid, status, rusage = os.wait4(running[index]["process"].pid, os.WNOHANG)
            if pid:
                reap(index, status, rusage)

    running_pids: dict[int, int] = {}
    try:
        while pending or running:
            while pending and len(running) < plan["parallelism"]:
                index = pending.pop(0)
                launch(index)
                running_pids[index] = running[index]["process"].pid
            for index in list(running):
                entry = running[index]
                # 子は終了の途中（memoryを手放した後、回収できるようになる前）に
                # VmHWMを読めなくなる。読めなければ短く待って回収を試し、回収できれば
                # 通常の終了として扱う。生きたまま読めない状態が続けば監視不能（STOP）
                for attempt in range(EXIT_RACE_RETRIES + 1):
                    pid, status, rusage = os.wait4(entry["process"].pid, os.WNOHANG)
                    if pid:
                        break
                    try:
                        reading = usage_reader(entry["process"].pid)
                        break
                    except MonitorUnavailableError:
                        if attempt == EXIT_RACE_RETRIES:
                            raise
                        time.sleep(EXIT_RACE_SECONDS)
                if pid:
                    reap(index, status, rusage)
                    if finished[index]["exit_code"] != 0:
                        reason = (
                            f"shard {index} exited with {finished[index]['exit_code']}"
                        )
                        break
                    continue
                entry["cpu_seconds"] = reading["cpu_seconds"]
                entry["peak_rss_kib"] = max(
                    entry["peak_rss_kib"], reading["peak_rss_kib"]
                )
                timings = _shard_files(output, index, shard_count)[TIMING_PREFIX]
                size = timings.stat().st_size if timings.exists() else 0
                if size != entry["progress_bytes"]:
                    entry["progress_bytes"] = size
                    entry["last_progress"] = clock()
                elif clock() - entry["last_progress"] > stall_limit:
                    reason = f"LIMIT: shard {index} made no progress for {stall_limit}s"
                if entry["peak_rss_kib"] > limits["max_rss_kib"]:
                    reason = f"LIMIT: shard {index} peak RSS > {limits['max_rss_kib']}"
                if reason:
                    break
            if reason is None:
                current = usage()
                for name in OVERALL_LIMITS:
                    if current[name] > limits[f"max_{name}"]:
                        reason = f"LIMIT: stage {name} > {limits[f'max_{name}']}"
            if reason is not None:
                break
            if pending or running:
                time.sleep(poll_seconds)
    except MonitorUnavailableError as error:
        reason = f"MONITOR: {error}"
    except BaseException as error:
        reason = f"SUPERVISOR: {type(error).__name__}: {error}"
        residual = stop_all()
        _write_supervisor_stop(output, plan_sha256, reason, usage(), finished, residual)
        raise
    if reason is None:
        missing = [
            index
            for index in range(shard_count)
            if not _shard_files(output, index, shard_count)["done"].exists()
        ]
        if missing:
            reason = f"shards without DONE: {missing}"
    if reason is not None:
        residual = stop_all()
        document = _write_supervisor_stop(
            output, plan_sha256, reason, usage(), finished, residual
        )
        return {"status": "STOP", **document}
    document = {
        "plan_sha256": plan_sha256,
        "shards": {str(index): finished[index] for index in sorted(finished)},
        "usage": usage(),
    }
    (output / SUPERVISOR_DONE).write_text(
        canonical_json_text(document), encoding="utf-8"
    )
    return {"status": "DONE", **document}


def _write_supervisor_stop(
    output: Path,
    plan_sha256: str,
    reason: str,
    usage: dict,
    finished: dict,
    residual: list[int],
) -> dict:
    document = {
        "plan_sha256": plan_sha256,
        "reason": reason,
        "residual_shards": residual,
        "shards": {str(index): finished[index] for index in sorted(finished)},
        "usage": usage,
    }
    (output / SUPERVISOR_STOP).write_text(
        canonical_json_text(document), encoding="utf-8"
    )
    return document


# ---------------------------------------------------------------------------
# 独立readback（別processで、計画・記録・完了marker・監督記録を突き合わせる）
# ---------------------------------------------------------------------------


def _read_lines(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _expected_names(shard_count: int) -> set[str]:
    names = {PLAN_FILE, SUPERVISOR_DONE, SUMMARY_FILE, VERIFY_FILE}
    for index in range(shard_count):
        label = _label(index, shard_count)
        names |= {f"{prefix}-{label}.jsonl" for prefix in RECORD_PREFIXES}
        names |= {f"manifest-{label}.json", f"DONE-{label}.json", f"log-{label}.txt"}
    return names


def collect_records(output: Path, plan: dict, plan_sha256: str) -> dict[str, list]:
    """計画どおりの全shardがDONEで、計画外のfileがないときだけ記録を集める。

    - 計画外のfile（STOP、別のshard数・番号、監督のSTOP等）があれば拒否
    - manifest・DONE・各行が同じ計画（SHA-256・run_id）を指し、DONEの各fileの
      SHA-256・byte数が実物と一致すること
    - shardごとの(seed, 焦点席)の順序・件数が計画から導いたものと一致し、
      objective・shadow・timingの3列がすべて同じ順序でそろうこと
    - manifestがshard固有のfieldを除いて一致すること（同じ環境）
    """
    shard_count = plan["shard_count"]
    unexpected = sorted(
        path.name
        for path in output.iterdir()
        if path.name not in _expected_names(shard_count)
    )
    if unexpected:
        raise ShadowInvariantError(f"files outside the plan: {unexpected[:4]}")
    common: dict | None = None
    collected: dict[str, list] = {"objective": [], "shadow": [], "timing": []}
    for index in range(shard_count):
        files = _shard_files(output, index, shard_count)
        label = _label(index, shard_count)
        if not files["done"].exists():
            raise ShadowInvariantError(f"{label} is not complete")
        done = json.loads(files["done"].read_text(encoding="utf-8"))
        manifest = json.loads(files["manifest"].read_text(encoding="utf-8"))
        tasks = shard_tasks(plan, index)
        if done.get("plan_sha256") != plan_sha256:
            raise ShadowInvariantError(f"{label}: DONE belongs to another plan")
        if (
            manifest.get("plan_sha256") != plan_sha256
            or manifest.get("run_id") != plan["run_id"]
            or manifest.get("shard") != [index, shard_count]
            or manifest.get("task_count") != len(tasks)
            or done.get("completed_tasks") != len(tasks)
        ):
            raise ShadowInvariantError(f"{label}: manifest differs from the plan")
        if manifest.get("arena_revision") != plan["arena_revision"] or (
            manifest.get("environment", {}).get("native", {}).get("wheel_sha256")
            != plan["wheel_sha256"]
        ):
            raise ShadowInvariantError(f"{label}: revision or wheel differs from plan")
        recorded = done.get("files")
        names = ("manifest", *RECORD_PREFIXES)
        if type(recorded) is not dict or set(recorded) != set(names):
            raise ShadowInvariantError(f"{label}: DONE does not bind every file")
        for name in names:
            if recorded[name] != {
                "bytes": files[name].stat().st_size,
                "sha256": _file_sha256(files[name]),
            }:
                raise ShadowInvariantError(f"{label}: {name} differs from DONE")
        shared = {
            key: value
            for key, value in manifest.items()
            if key not in ("shard", "task_count")
        }
        if common is None:
            common = shared
        elif shared != common:
            raise ShadowInvariantError(f"{label}: manifest differs from shard 0")
        rows = {
            "objective": _read_lines(files[OBJECTIVE_PREFIX]),
            "shadow": _read_lines(files[SHADOW_PREFIX]),
            "timing": _read_lines(files[TIMING_PREFIX]),
        }
        for name, lines in rows.items():
            keys = [(line.get("seed"), line.get("focus_seat")) for line in lines]
            if keys != tasks:
                raise ShadowInvariantError(
                    f"{label}: {name} rows differ from the planned (seed, seat) order"
                )
            if any(line.get("plan_sha256") != plan_sha256 for line in lines):
                raise ShadowInvariantError(f"{label}: {name} row from another plan")
            collected[name].extend(lines)
    return collected


def _check_unshadowed(objectives: list[dict], compare_unshadowed: bool) -> None:
    for objective in objectives:
        unshadowed = objective.get("unshadowed")
        if not compare_unshadowed:
            if unshadowed is not None:
                raise ShadowInvariantError("unplanned unshadowed record")
            continue
        shadowed = {
            key: value
            for key, value in objective.items()
            if key not in ("plan_sha256", "unshadowed")
        }
        if type(unshadowed) is not dict:
            raise ShadowInvariantError("unshadowed record is missing")
        require_invariant(unshadowed, shadowed)


def _distribution(values: list[float]) -> dict[str, float]:
    return {
        "max": max(values),
        "mean": sum(values) / len(values),
        "total": sum(values),
    }


def timing_summary(timings: list[dict], *, compare_unshadowed: bool) -> dict:
    """時間・メモリの記述集計。1組 = shadowなし + shadowありの2半荘（G1・G2）。"""
    if not timings:
        raise ShadowInvariantError("no timing rows")
    document = {
        "pair_count": len(timings),
        "pair_wall_seconds": _distribution(
            [row["pair_wall_seconds"] for row in timings]
        ),
        "peak_rss_kib_max": max(row["peak_rss_kib"] for row in timings),
        "shadowed": {
            name: _distribution([row["shadowed"][name] for row in timings])
            for name in ("cpu_seconds", "wall_seconds")
        },
        "shadowed_hanchan_count": len(timings),
        "unshadowed": None,
        "unshadowed_hanchan_count": 0,
    }
    if compare_unshadowed:
        document["unshadowed"] = {
            name: _distribution([row["unshadowed"][name] for row in timings])
            for name in ("cpu_seconds", "wall_seconds")
        }
        document["unshadowed_hanchan_count"] = len(timings)
        document["shadowed_to_unshadowed_ratio"] = {
            name: document["shadowed"][name]["total"]
            / document["unshadowed"][name]["total"]
            for name in ("cpu_seconds", "wall_seconds")
        }
    return document


def verify_run(output: Path) -> dict[str, object]:
    """記録を読み戻して検査し、summaryとPASSの文書を返す（書かない）。

    監督の完了記録が同じ計画を指し、段階の上限内で、残存processがないこと。
    G1・G2はshadowあり / なしの客観記録の一致を記録から再確認する。
    """
    plan, plan_sha256 = read_plan(output)
    supervisor_path = output / SUPERVISOR_DONE
    if not supervisor_path.is_file():
        raise ShadowInvariantError("the supervisor did not finish the stage")
    supervisor = json.loads(supervisor_path.read_text(encoding="utf-8"))
    if supervisor.get("plan_sha256") != plan_sha256:
        raise ShadowInvariantError("supervisor record belongs to another plan")
    usage = supervisor["usage"]
    for name in OVERALL_LIMITS:
        if usage[name] > plan["limits"][f"max_{name}"]:
            raise ShadowInvariantError(f"stage {name} exceeded the plan")
    if set(supervisor["shards"]) != {str(i) for i in range(plan["shard_count"])} or any(
        shard["exit_code"] != 0 for shard in supervisor["shards"].values()
    ):
        raise ShadowInvariantError("supervisor record does not cover every shard")
    collected = collect_records(output, plan, plan_sha256)
    _check_unshadowed(collected["objective"], plan["compare_unshadowed"])
    seeds = _plan_seeds(plan)
    summary = summarize(
        [
            {"objective": objective, "shadow": shadow}
            for objective, shadow in zip(collected["objective"], collected["shadow"])
        ],
        seeds=seeds,
        candidate_identities=plan["candidates"],
        scope=plan["scope"],
    )
    summary["plan_sha256"] = plan_sha256
    summary["stage"] = plan["stage"]
    summary["timings"] = timing_summary(
        collected["timing"], compare_unshadowed=plan["compare_unshadowed"]
    )
    summary["usage"] = usage
    summary_text = canonical_json_text(summary)
    verify = {
        "arena_revision": plan["arena_revision"],
        "candidates": plan["candidates"],
        "gates": plan["gates"],
        "plan_sha256": plan_sha256,
        "seed_source": plan["seed_source"],
        "seeds": plan["seeds"],
        "stage": plan["stage"],
        "summary_sha256": _sha256_bytes(summary_text.encode("utf-8")),
        "supervisor_sha256": _file_sha256(supervisor_path),
        "usage": {name: usage[name] for name in OVERALL_LIMITS},
        "wheel_sha256": plan["wheel_sha256"],
    }
    return {"summary_text": summary_text, "verify": verify}


def write_verification(output: Path) -> dict[str, object]:
    """独立readbackでPASSしたときだけ``summary.json``と``VERIFY-PASS.json``を書く。"""
    for name in (SUMMARY_FILE, VERIFY_FILE):
        if (output / name).exists():
            raise ShadowInvariantError(f"{output / name} already exists")
    result = verify_run(output)
    (output / SUMMARY_FILE).write_text(result["summary_text"], encoding="utf-8")
    (output / VERIFY_FILE).write_text(
        canonical_json_text(result["verify"]), encoding="utf-8"
    )
    return result["verify"]


def verify_gate(output: Path) -> dict[str, object]:
    """次の段階の計画へ結び付けるgate。保存済みのPASSを読み戻しで再現できること。"""
    path = output / VERIFY_FILE
    if not path.is_file():
        raise ShadowInvariantError(f"{output} has no {VERIFY_FILE}")
    result = verify_run(output)
    if path.read_text(encoding="utf-8") != canonical_json_text(result["verify"]):
        raise ShadowInvariantError(f"{output}: readback differs from {VERIFY_FILE}")
    if (output / SUMMARY_FILE).read_text(encoding="utf-8") != result["summary_text"]:
        raise ShadowInvariantError(f"{output}: readback differs from {SUMMARY_FILE}")
    return {**result["verify"], "verify_sha256": _file_sha256(path)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _shard_command(output: Path, wheel: str, ledger: Path) -> Callable[[int], list]:
    """監督が起動する子processのargv（固定の完全修飾module名と絶対path）。"""
    output, ledger = output.resolve(), ledger.resolve()
    wheel = str(Path(wheel).resolve())

    def command(index: int) -> list[str]:
        return [
            sys.executable,
            "-m",
            MODULE,
            "run-shard",
            "--output",
            str(output),
            "--shard",
            str(index),
            "--wheel",
            wheel,
            "--ledger",
            str(ledger),
        ]

    return command


def _require_plan_environment(plan: dict, ledger: Path, wheel: str) -> dict:
    """実行時の環境が計画と同じであること（clean・merge済みHEAD、wheel、seedの出所）。"""
    from lisjong_arena._execution_safety import (
        require_clean_arena_head,
        require_merged_arena_revision,
    )

    revision = require_clean_arena_head()
    require_merged_arena_revision(revision)
    if revision != plan["arena_revision"]:
        raise ShadowInvariantError("Arena HEAD differs from the plan")
    source = require_eligible_seeds(
        _plan_seeds(plan),
        ledger,
        ledger_revision=plan["seed_source"]["ledger_revision"],
    )
    if source != plan["seed_source"]:
        raise ShadowInvariantError("seed source differs from the plan")
    environment = _environment(wheel)
    if environment["native"]["wheel_sha256"] != plan["wheel_sha256"]:
        raise ShadowInvariantError("wheel differs from the plan")
    return {"arena_revision": revision, "environment": environment}


def _limits_from(arguments) -> dict:
    return {
        "max_cpu_seconds": arguments.max_cpu_seconds,
        "max_output_bytes": arguments.max_output_bytes,
        "max_pair_seconds": arguments.max_pair_seconds,
        "max_rss_kib": arguments.max_rss_kib,
        "max_shard_output_bytes": arguments.max_shard_output_bytes,
        "max_shard_wall_seconds": arguments.max_shard_wall_seconds,
        "max_wall_seconds": arguments.max_wall_seconds,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="all-last-placement-shadow")
    commands = parser.add_subparsers(dest="command", required=True)
    plan_parser = commands.add_parser("plan")
    plan_parser.add_argument("--stage", choices=STAGES, required=True)
    plan_parser.add_argument("--seeds", type=parse_seed_range, required=True)
    plan_parser.add_argument("--shards", type=int, required=True)
    plan_parser.add_argument("--parallelism", type=int, required=True)
    plan_parser.add_argument("--output", type=Path, required=True)
    plan_parser.add_argument("--ledger", type=Path, required=True)
    plan_parser.add_argument("--ledger-revision", required=True)
    plan_parser.add_argument("--wheel", required=True)
    plan_parser.add_argument("--gate", type=Path, action="append", default=[])
    for name in (
        "cpu-seconds",
        "wall-seconds",
        "pair-seconds",
        "shard-wall-seconds",
    ):
        plan_parser.add_argument(f"--max-{name}", type=float, required=True)
    for name in ("output-bytes", "shard-output-bytes", "rss-kib"):
        plan_parser.add_argument(f"--max-{name}", type=int, required=True)
    for name in ("supervise", "run-shard", "verify"):
        sub = commands.add_parser(name)
        sub.add_argument("--output", type=Path, required=True)
        if name != "verify":
            sub.add_argument("--ledger", type=Path, required=True)
            sub.add_argument("--wheel", required=True)
        if name == "run-shard":
            sub.add_argument("--shard", type=int, required=True)
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "plan":
            from lisjong_arena._execution_safety import (
                require_clean_arena_head,
                require_merged_arena_revision,
            )

            revision = require_clean_arena_head()
            require_merged_arena_revision(revision)
            source = require_eligible_seeds(
                arguments.seeds,
                arguments.ledger,
                ledger_revision=arguments.ledger_revision,
            )
            wheel_sha256 = _environment(arguments.wheel)["native"]["wheel_sha256"]
            plan = create_plan(
                stage=arguments.stage,
                seeds=arguments.seeds,
                shard_count=arguments.shards,
                parallelism=arguments.parallelism,
                limits=_limits_from(arguments),
                seed_source=source,
                arena_revision=revision,
                wheel_sha256=wheel_sha256,
                gates=[verify_gate(path) for path in arguments.gate],
            )
            print(write_plan(arguments.output, plan))
            return 0
        if arguments.command == "verify":
            print(json.dumps(write_verification(arguments.output), sort_keys=True))
            return 0
        plan, plan_sha256 = read_plan(arguments.output)
        binding = _require_plan_environment(plan, arguments.ledger, arguments.wheel)
        if arguments.command == "supervise":
            result = supervise(
                arguments.output,
                command=_shard_command(
                    arguments.output, arguments.wheel, arguments.ledger
                ),
            )
        else:
            result = run_shard(
                plan=plan,
                plan_sha256=plan_sha256,
                shard_index=arguments.shard,
                output=arguments.output,
                manifest=binding,
            )
        print(json.dumps({"reason": result.get("reason"), "status": result["status"]}))
        return 0 if result["status"] == "DONE" else STOP_EXIT_CODE
    except ShadowInvariantError as error:
        print(f"STOP: {error}", file=sys.stderr)
        return STOP_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BASELINE_IDENTITY",
    "MODULE",
    "ELIGIBLE_SEED_SOURCE",
    "INCUMBENT_IDENTITY",
    "OVERALL_LIMITS",
    "PERMITTED_SEED_RANGE",
    "SCOPES",
    "SCOPE_ALL",
    "SCOPE_ALL_LAST",
    "SHADOW_VERSION",
    "STAGES",
    "STAGE_PROTOCOL",
    "AllLastPlacementShadow",
    "AllLastPlacementStage",
    "MonitorUnavailableError",
    "ShadowCandidate",
    "ShadowInvariantError",
    "ShadowedPolicy",
    "change_kind",
    "collect_records",
    "create_plan",
    "default_candidates",
    "encode_action",
    "play_focus_hanchan",
    "read_plan",
    "read_process_usage",
    "require_eligible_seeds",
    "require_invariant",
    "run_shard",
    "shard_tasks",
    "summarize",
    "supervise",
    "timing_summary",
    "verify_gate",
    "verify_run",
    "write_plan",
    "write_verification",
]
