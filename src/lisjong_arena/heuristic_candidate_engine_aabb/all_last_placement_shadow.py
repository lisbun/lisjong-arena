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
import json
import os
import platform
import resource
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
# 実行（CLI）
# ---------------------------------------------------------------------------

STOP_EXIT_CODE = 2
OBJECTIVE_PREFIX = "objective"
SHADOW_PREFIX = "shadow"
TIMING_PREFIX = "timings"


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


def parse_shard(text: str) -> tuple[int, int]:
    index, separator, count = text.partition("/")
    if not separator:
        raise argparse.ArgumentTypeError("shard must be INDEX/COUNT")
    shard_index, shard_count = int(index), int(count)
    if shard_count < 1 or not 0 <= shard_index < shard_count:
        raise argparse.ArgumentTypeError("shard must satisfy 0 <= INDEX < COUNT")
    return shard_index, shard_count


def require_committed_seeds(seeds: Sequence[int], ledger_path: Path) -> None:
    """全seedが、live ledgerのengine半荘domainでCOMMITTED（使用済み）であること。

    未使用（RESERVED）・RETIRED・未登録のseedは使わない。
    """
    from lisjong_arena import seed_registry

    ledger = seed_registry.load_ledger(ledger_path)
    committed: set[int] = set()
    other: set[int] = set()
    for record in ledger["allocations"]:
        if record["seed_domain"] != seed_registry.LISJONG_ENGINE_HANCHAN_SEED_DOMAIN:
            continue
        members = seed_registry.seeds_from_membership(record["seed_membership"])
        (committed if record["state"] == seed_registry.COMMITTED else other).update(
            members
        )
    bad = sorted(seed for seed in seeds if seed not in committed or seed in other)
    if bad:
        raise ShadowInvariantError(
            f"{len(bad)} seeds are not COMMITTED development seeds: {bad[:4]}"
        )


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
    seeds: Sequence[int],
    shard: tuple[int, int],
    output: Path,
    scope: str,
    compare_unshadowed: bool,
    max_wall_seconds: float,
    max_rss_kib: int,
    max_output_bytes: int,
    max_hanchan_seconds: float,
    candidates: Sequence[ShadowCandidate] | None = None,
    play: Callable[..., dict] = play_focus_hanchan,
    manifest: dict | None = None,
) -> dict[str, object]:
    """1 shardを逐次実行する。上限超過・不一致・例外はSTOPし、STOP.jsonを残す。

    出力は同じshardについてwrite-once（既存ファイルがあれば開始しない）。
    """
    candidates = default_candidates() if candidates is None else tuple(candidates)
    shard_index, shard_count = shard
    label = f"shard-{shard_index:03d}-of-{shard_count:03d}"
    paths = {
        prefix: output / f"{prefix}-{label}.jsonl"
        for prefix in (OBJECTIVE_PREFIX, SHADOW_PREFIX, TIMING_PREFIX)
    }
    manifest_path = output / f"manifest-{label}.json"
    done_path = output / f"DONE-{label}.json"
    stop_path = output / f"STOP-{label}.json"
    output.mkdir(parents=True, exist_ok=True)
    existing = [
        path
        for path in (*paths.values(), manifest_path, done_path, stop_path)
        if path.exists()
    ]
    if existing:
        raise ShadowInvariantError(f"output already exists: {existing[0]}")
    tasks = [
        (seed, seat)
        for position, seed in enumerate(seeds)
        if position % shard_count == shard_index
        for seat in SEATS
    ]
    manifest_document = {
        "candidates": [item.identity for item in candidates],
        "compare_unshadowed": compare_unshadowed,
        "limits": {
            "max_hanchan_seconds": max_hanchan_seconds,
            "max_output_bytes": max_output_bytes,
            "max_rss_kib": max_rss_kib,
            "max_wall_seconds": max_wall_seconds,
        },
        "scope": scope,
        "search_space_version": ALL_LAST_PLACEMENT_SEARCH_SPACE_VERSION,
        "seeds": {"first": seeds[0], "last": seeds[-1], "count": len(seeds)},
        "shadow_version": SHADOW_VERSION,
        "shard": [shard_index, shard_count],
        "task_count": len(tasks),
        **(manifest or {}),
    }
    manifest_path.write_text(canonical_json_text(manifest_document), encoding="utf-8")
    started = time.perf_counter()
    written = manifest_path.stat().st_size

    def stop(reason: str) -> dict:
        document = {"completed_tasks": completed, "reason": reason}
        stop_path.write_text(canonical_json_text(document), encoding="utf-8")
        return {"status": "STOP", **document}

    completed = 0
    for seed, seat in tasks:
        hanchan_started = time.perf_counter()
        cpu_started = time.process_time()
        try:
            unshadowed_seconds = None
            if compare_unshadowed:
                unshadowed = play(seed, seat, shadow=None)
                unshadowed_seconds = time.perf_counter() - hanchan_started
            shadow = AllLastPlacementShadow(candidates, scope=scope)
            shadowed = play(seed, seat, shadow=shadow)
            if compare_unshadowed:
                require_invariant(unshadowed, shadowed)
            observation = shadow.finish()
        except ShadowInvariantError as error:
            return stop(f"INVALID: {error}")
        except Exception as error:  # noqa: BLE001 - 実行エラーはSTOP（再試行しない）
            return stop(
                f"ERROR at seed {seed} seat {seat}: {type(error).__name__}: {error}"
            )
        wall = time.perf_counter() - hanchan_started
        timing = {
            "cpu_seconds": time.process_time() - cpu_started,
            "focus_seat": seat,
            "peak_rss_kib": _peak_rss_kib(),
            "seed": seed,
            "unshadowed_wall_seconds": unshadowed_seconds,
            "wall_seconds": wall,
        }
        written += _append_line(paths[OBJECTIVE_PREFIX], shadowed)
        written += _append_line(
            paths[SHADOW_PREFIX], {"focus_seat": seat, "seed": seed, **observation}
        )
        written += _append_line(paths[TIMING_PREFIX], timing)
        completed += 1
        if wall > max_hanchan_seconds:
            return stop(f"LIMIT: hanchan wall {wall:.1f}s > {max_hanchan_seconds}")
        if time.perf_counter() - started > max_wall_seconds:
            return stop(f"LIMIT: shard wall > {max_wall_seconds}")
        if timing["peak_rss_kib"] > max_rss_kib:
            return stop(f"LIMIT: peak RSS {timing['peak_rss_kib']} KiB > {max_rss_kib}")
        if written > max_output_bytes:
            return stop(f"LIMIT: output {written} bytes > {max_output_bytes}")
    document = {
        "completed_tasks": completed,
        "wall_seconds": time.perf_counter() - started,
    }
    done_path.write_text(canonical_json_text(document), encoding="utf-8")
    return {"status": "DONE", **document}


def _read_lines(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


_SHARD_SPECIFIC_FIELDS = frozenset({"shard", "task_count"})


def collect_records(
    output: Path,
    shard_count: int,
    *,
    seeds: Sequence[int],
    scope: str,
    candidate_identities: Sequence[str],
) -> list[dict]:
    """全shardがDONEで、STOPが1つもないときだけ記録を集める。

    全shardのmanifestが、shard固有のfieldを除いて一致し（同じrun・revision・
    環境・上限）、計画したseed範囲・scope・shard数・候補と一致することを要求する。
    """
    if type(shard_count) is not int or shard_count < 1:
        raise ShadowInvariantError("shard_count must be a positive int")
    if any(output.glob("STOP-*.json")):
        raise ShadowInvariantError("a shard stopped; the measurement is not adopted")
    seeds = tuple(seeds)
    expected_seeds = {"count": len(seeds), "first": seeds[0], "last": seeds[-1]}
    if seeds != tuple(range(seeds[0], seeds[-1] + 1)):
        raise ShadowInvariantError("seeds must be one ascending range")
    common: dict | None = None
    records = []
    for index in range(shard_count):
        label = f"shard-{index:03d}-of-{shard_count:03d}"
        if not (output / f"DONE-{label}.json").exists():
            raise ShadowInvariantError(f"{label} is not complete")
        manifest = json.loads((output / f"manifest-{label}.json").read_text())
        if manifest.get("shard") != [index, shard_count]:
            raise ShadowInvariantError(f"{label}: manifest shard mismatch")
        if (
            manifest.get("seeds") != expected_seeds
            or manifest.get("scope") != scope
            or manifest.get("candidates") != list(candidate_identities)
            or manifest.get("shadow_version") != SHADOW_VERSION
        ):
            raise ShadowInvariantError(f"{label}: manifest differs from the plan")
        shared = {
            key: value
            for key, value in manifest.items()
            if key not in _SHARD_SPECIFIC_FIELDS
        }
        if common is None:
            common = shared
        elif shared != common:
            raise ShadowInvariantError(f"{label}: manifest differs from shard 0")
        objectives = _read_lines(output / f"{OBJECTIVE_PREFIX}-{label}.jsonl")
        shadows = _read_lines(output / f"{SHADOW_PREFIX}-{label}.jsonl")
        if len(objectives) != len(shadows) or len(objectives) != manifest.get(
            "task_count"
        ):
            raise ShadowInvariantError(
                f"{label}: record counts differ from the manifest"
            )
        for objective, shadow in zip(objectives, shadows):
            if (objective["seed"], objective["focus_seat"]) != (
                shadow["seed"],
                shadow["focus_seat"],
            ):
                raise ShadowInvariantError(f"{label}: objective / shadow order differs")
            records.append({"objective": objective, "shadow": shadow})
    return records


def timing_summary(output: Path, shard_count: int) -> dict[str, object]:
    """全shardの時間・メモリ・保存容量（記述のみ）。"""
    rows = []
    for index in range(shard_count):
        label = f"shard-{index:03d}-of-{shard_count:03d}"
        rows.extend(_read_lines(output / f"{TIMING_PREFIX}-{label}.jsonl"))
    if not rows:
        raise ShadowInvariantError("no timing rows")
    walls = [row["wall_seconds"] for row in rows]
    cpus = [row["cpu_seconds"] for row in rows]
    return {
        "cpu_seconds_total": sum(cpus),
        "hanchan_count": len(rows),
        "output_bytes": sum(
            path.stat().st_size for path in output.iterdir() if path.is_file()
        ),
        "peak_rss_kib_max": max(row["peak_rss_kib"] for row in rows),
        "wall_seconds_max": max(walls),
        "wall_seconds_mean": sum(walls) / len(walls),
        "wall_seconds_total": sum(walls),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="all-last-placement-shadow")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--seeds", type=parse_seed_range, required=True)
    run.add_argument("--shard", type=parse_shard, default=(0, 1))
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--ledger", type=Path, required=True)
    run.add_argument("--wheel", required=True)
    run.add_argument("--scope", choices=SCOPES, default=SCOPE_ALL_LAST)
    run.add_argument("--compare-unshadowed", action="store_true")
    run.add_argument("--max-wall-seconds", type=float, required=True)
    run.add_argument("--max-hanchan-seconds", type=float, required=True)
    run.add_argument("--max-rss-kib", type=int, required=True)
    run.add_argument("--max-output-bytes", type=int, required=True)
    summary = commands.add_parser("summarize")
    summary.add_argument("--seeds", type=parse_seed_range, required=True)
    summary.add_argument("--shards", type=int, required=True)
    summary.add_argument("--output", type=Path, required=True)
    summary.add_argument("--scope", choices=SCOPES, default=SCOPE_ALL_LAST)
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "run":
            from lisjong_arena._execution_safety import require_clean_arena_head

            arena_revision = require_clean_arena_head()
            require_committed_seeds(arguments.seeds, arguments.ledger)
            result = run_shard(
                seeds=arguments.seeds,
                shard=arguments.shard,
                output=arguments.output,
                scope=arguments.scope,
                compare_unshadowed=arguments.compare_unshadowed,
                max_wall_seconds=arguments.max_wall_seconds,
                max_rss_kib=arguments.max_rss_kib,
                max_output_bytes=arguments.max_output_bytes,
                max_hanchan_seconds=arguments.max_hanchan_seconds,
                manifest={
                    "arena_revision": arena_revision,
                    "environment": _environment(arguments.wheel),
                },
            )
            print(json.dumps(result, sort_keys=True))
            return 0 if result["status"] == "DONE" else STOP_EXIT_CODE
        identities = [item.identity for item in default_candidates()]
        records = collect_records(
            arguments.output,
            arguments.shards,
            seeds=arguments.seeds,
            scope=arguments.scope,
            candidate_identities=identities,
        )
        document = summarize(
            records,
            seeds=arguments.seeds,
            candidate_identities=identities,
            scope=arguments.scope,
        )
        document["timings"] = timing_summary(arguments.output, arguments.shards)
        path = arguments.output / "summary.json"
        if path.exists():
            raise ShadowInvariantError(f"{path} already exists")
        path.write_text(canonical_json_text(document), encoding="utf-8")
        print(path)
        return 0
    except ShadowInvariantError as error:
        print(f"STOP: {error}", file=sys.stderr)
        return STOP_EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BASELINE_IDENTITY",
    "INCUMBENT_IDENTITY",
    "SCOPES",
    "SCOPE_ALL",
    "SCOPE_ALL_LAST",
    "SHADOW_VERSION",
    "AllLastPlacementShadow",
    "AllLastPlacementStage",
    "ShadowCandidate",
    "ShadowInvariantError",
    "ShadowedPolicy",
    "change_kind",
    "collect_records",
    "default_candidates",
    "encode_action",
    "play_focus_hanchan",
    "require_committed_seeds",
    "require_invariant",
    "run_shard",
    "summarize",
    "timing_summary",
]
