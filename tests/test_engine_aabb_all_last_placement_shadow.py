"""lisjong #387 6候補同時shadow（all-last-placement-shadow-v1）の合成fixture test。

実際の発動頻度は測らない。分岐検出の正確性（非分岐・既知の最初の分岐・複数回の差）、
候補間の独立性（個別shadowと同時shadowの一致、評価順の影響なし）、基準行動への
非干渉、欠落・重複・不正行動の拒否、shadowあり / なしの客観記録の一致検査を固定する。
engineを使うtestは``MinimalPolicy``と合成候補だけで行い、RR・#387候補の対局は行わない。
"""

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from lisjong.policies.all_last_placement_riichi_response import (
    AllLastPlacementRules,
    AllLastPlacementStage,
)
from lisjong.policies.minimal import MinimalPolicy
from lisjong.policy_contract.action import DiscardAction, PassAction
from lisjong.policy_contract.decision_context import DecisionContext
from lisjong.policy_contract.discard import Discard
from lisjong.policy_contract.own_hand_state import OwnHandState
from lisjong.policy_contract.player_state import PlayerPublicState
from lisjong.policy_contract.policy_input import PolicyInput
from lisjong.policy_contract.riichi import RiichiState
from lisjong.policy_contract.round_state import RoundState
from lisjong.policy_contract.seat import Seat
from lisjong.policy_contract.tile import Tile, TileCategory, TileType
from lisjong.policy_contract.wind import Wind

from lisjong_arena.heuristic_candidate_engine_aabb import (
    all_last_placement_shadow as shadow_module,
)
from lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow import (
    SCOPE_ALL,
    SCOPE_ALL_LAST,
    SHADOW_VERSION,
    STAGE_G1,
    STAGE_G2,
    STAGE_M,
    AllLastPlacementShadow,
    ShadowCandidate,
    ShadowedPolicy,
    ShadowInvariantError,
    collect_records,
    create_plan,
    default_candidates,
    play_focus_hanchan,
    read_plan,
    require_eligible_seeds,
    require_invariant,
    run_shard,
    shard_tasks,
    summarize,
    supervise,
    verify_gate,
    verify_run,
    write_plan,
    write_verification,
)

_CATEGORIES = {
    "m": TileCategory.MANZU,
    "p": TileCategory.PINZU,
    "s": TileCategory.SOUZU,
    "z": TileCategory.HONOR,
}


def _tile(spec: str) -> Tile:
    return Tile(TileType(_CATEGORIES[spec[1]], int(spec[0])), is_red=False)


def _hand(spec: str) -> tuple[Tile, ...]:
    tiles: list[Tile] = []
    ranks = ""
    for character in spec:
        if character.isdigit():
            ranks += character
            continue
        tiles.extend(_tile(rank + character) for rank in ranks)
        ranks = ""
    return tuple(tiles)


# 123m 456p 78s 34s 55p + 9m 1z: どの打牌でも聴牌にならず、9m / 1zを切れば1向聴。
ONE_SHANTEN = "1239m45655p3478s1z"


def _player(
    score: int, *, riichi: bool = False, discards: str = ""
) -> PlayerPublicState:
    return PlayerPublicState(
        score=score,
        discards=tuple(
            Discard(tile=tile, tsumogiri=False, order=order, called_by=None)
            for order, tile in enumerate(_hand(discards))
        ),
        melds=(),
        riichi=RiichiState.ACCEPTED if riichi else RiichiState.NONE,
    )


def _input(
    scores=(30000, 20000, 31000, 19000),
    *,
    round_wind: Wind = Wind.SOUTH,
    hand_number: int = 4,
    riichi: bool = True,
    sticks: int = 1,
    dora: str = "1p",
) -> PolicyInput:
    """SEAT_0の判断。SEAT_1は河に3sだけのリーチ者（共通現物3s）。"""
    return PolicyInput(
        self_seat=Seat.SEAT_0,
        round=RoundState(
            round_wind=round_wind,
            hand_number=hand_number,
            dealer_seat=Seat.SEAT_3,
            honba=0,
            riichi_sticks=sticks,
            dora_indicators=_hand(dora),
            live_wall_tiles_remaining=40,
        ),
        players=(
            _player(scores[0]),
            _player(scores[1], riichi=riichi, discards="3s"),
            _player(scores[2]),
            _player(scores[3]),
        ),
        own_hand=OwnHandState(
            concealed_tiles=_hand(ONE_SHANTEN), drawn_tile=_tile("1z")
        ),
    )


def _decision(policy_input: PolicyInput | None = None) -> DecisionContext:
    policy_input = _input() if policy_input is None else policy_input
    seen: list[Tile] = []
    for tile in policy_input.own_hand.concealed_tiles:
        if tile not in seen:
            seen.append(tile)
    return DecisionContext(
        input=policy_input,
        legal_actions=tuple(
            DiscardAction(actor=Seat.SEAT_0, tile=tile, tsumogiri=False)
            for tile in seen
        ),
    )


def _pass_decision() -> DecisionContext:
    return DecisionContext(
        input=_input(), legal_actions=(PassAction(actor=Seat.SEAT_0),)
    )


@dataclass(frozen=True)
class _Analysis:
    gate_reached: bool
    fired: bool
    stage: AllLastPlacementStage = AllLastPlacementStage.PUSH
    hand_value: object = None
    win_gain: object = None
    rank_now: int | None = 2
    rank_win: int | None = 1
    rank_deal: tuple = ((1, 2),)

    def fires(self, rules) -> bool:
        return self.fired


class _FirstLegalPolicy:
    def choose_action(self, decision):
        return decision.legal_actions[0]


class _ScriptedPolicy:
    """判断の通し番号ごとに、基準Policyと同じ行動か別の合法手を返す合成候補。"""

    def __init__(self, state, base, differ_at, *, illegal_at=(), raise_at=()):
        self._state = state
        self._base = base
        self._differ_at = differ_at
        self._illegal_at = frozenset(illegal_at)
        self._raise_at = frozenset(raise_at)

    def choose_action(self, decision):
        index = self._state["calls"]
        self._state["calls"] += 1
        if index in self._raise_at:
            raise RuntimeError("candidate failure")
        if index in self._illegal_at:
            return DiscardAction(actor=Seat.SEAT_0, tile=_tile("9p"), tsumogiri=False)
        action = self._base.choose_action(decision)
        if index in self._differ_at:
            others = [item for item in decision.legal_actions if item != action]
            discards = [item for item in others if isinstance(item, DiscardAction)]
            if discards:
                return discards[0]
        return action


def _candidate(
    identity: str,
    differ_at=(),
    *,
    fired_at=None,
    gate_at=None,
    illegal_at=(),
    raise_at=(),
    base=_FirstLegalPolicy,
) -> ShadowCandidate:
    """``differ_at``等は、その候補が評価した判断の通し番号（0始まり）。"""
    differ_at = frozenset(differ_at)
    fired_at = differ_at if fired_at is None else frozenset(fired_at)
    gate_at = fired_at if gate_at is None else frozenset(gate_at)
    state = {"calls": 0}

    def factory():
        state["calls"] = 0
        return _ScriptedPolicy(
            state, base(), differ_at, illegal_at=illegal_at, raise_at=raise_at
        )

    def analyze(policy_input, discards):
        index = state["calls"]
        return _Analysis(gate_reached=index in gate_at, fired=index in fired_at)

    return ShadowCandidate(
        identity=identity,
        rules=AllLastPlacementRules.BOTH,
        factory=factory,
        analyze=analyze,
    )


def _run(candidates, decisions, *, scope=SCOPE_ALL, baseline=None) -> dict:
    shadow = AllLastPlacementShadow(candidates, scope=scope)
    policy = ShadowedPolicy(baseline or _FirstLegalPolicy(), shadow)
    for decision in decisions:
        policy.choose_action(decision)
    return shadow.finish()


def _by_identity(observation: dict) -> dict[str, dict]:
    return {entry["identity"]: entry for entry in observation["candidates"]}


class DivergenceDetectionTest(unittest.TestCase):
    def test_no_divergence(self) -> None:
        observation = _run(
            [_candidate("same", fired_at=(1,), gate_at=(0, 1))], [_decision()] * 4
        )
        entry = _by_identity(observation)["same"]
        self.assertIsNone(entry["first_divergence"])
        self.assertEqual(entry["evaluated_decisions"], 4)
        self.assertEqual(entry["gate_reached_decisions"], 2)
        self.assertEqual(entry["fired_decisions"], 1)
        self.assertEqual(entry["fired_same_action_decisions"], 1)
        self.assertEqual(observation["shadow_version"], SHADOW_VERSION)

    def test_known_first_divergence_and_later_differences(self) -> None:
        observation = _run([_candidate("c", differ_at=(2, 3, 5))], [_decision()] * 7)
        entry = _by_identity(observation)["c"]
        divergence = entry["first_divergence"]
        self.assertEqual(divergence["decision_index"], 2)
        self.assertEqual(divergence["baseline_action"]["tile"], "1m")
        self.assertEqual(divergence["candidate_action"]["tile"], "2m")
        self.assertEqual(divergence["change"], "tile-type")
        self.assertEqual(divergence["round"], "south-4")
        self.assertFalse(divergence["dealer"])
        # 最初の分岐でその候補のshadowは終わる（3・5の差は数えない）
        self.assertEqual(entry["evaluated_decisions"], 3)
        self.assertEqual(entry["fired_decisions"], 1)
        self.assertEqual(observation["focus_decisions"], 7)

    def test_baseline_action_is_unchanged(self) -> None:
        shadow = AllLastPlacementShadow([_candidate("c", differ_at=(0, 1))])
        policy = ShadowedPolicy(_FirstLegalPolicy(), shadow)
        decision = _decision()
        self.assertEqual(policy.choose_action(decision), decision.legal_actions[0])
        unshadowed = ShadowedPolicy(_FirstLegalPolicy(), None)
        self.assertEqual(unshadowed.choose_action(decision), decision.legal_actions[0])

    def test_scope_all_last_skips_other_decisions(self) -> None:
        east = _decision(_input(round_wind=Wind.EAST, hand_number=1))
        south3 = _decision(_input(hand_number=3))
        west = _decision(_input(round_wind=Wind.WEST, hand_number=1))
        observation = _run(
            [_candidate("c", differ_at=(1,))],
            [east, south3, _decision(), west],
            scope=SCOPE_ALL_LAST,
        )
        entry = _by_identity(observation)["c"]
        self.assertEqual(observation["scoped_decisions"], 2)
        # 候補が見た2番目の判断（全体では4番目、西1局）で分岐する
        self.assertEqual(entry["first_divergence"]["decision_index"], 3)
        self.assertEqual(entry["first_divergence"]["round"], "west-1")


class RejectionTest(unittest.TestCase):
    def test_difference_without_fired_rule_stops(self) -> None:
        with self.assertRaisesRegex(ShadowInvariantError, "without a fired rule"):
            _run([_candidate("c", differ_at=(1,), fired_at=())], [_decision()] * 2)

    def test_illegal_candidate_action_stops(self) -> None:
        with self.assertRaisesRegex(ShadowInvariantError, "candidate failed"):
            _run([_candidate("c", illegal_at=(0,))], [_decision()])

    def test_candidate_exception_stops(self) -> None:
        with self.assertRaisesRegex(ShadowInvariantError, "candidate failed"):
            _run([_candidate("c", raise_at=(0,))], [_decision()])

    def test_non_discard_difference_stops(self) -> None:
        class _CallingPolicy:
            def choose_action(self, decision):
                return decision.legal_actions[-1]

        decision = DecisionContext(
            input=_input(),
            legal_actions=(
                PassAction(actor=Seat.SEAT_0),
                DiscardAction(actor=Seat.SEAT_0, tile=_tile("1z"), tsumogiri=False),
            ),
        )
        candidate = ShadowCandidate(
            identity="c",
            rules=AllLastPlacementRules.BOTH,
            factory=_CallingPolicy,
            analyze=lambda policy_input, discards: _Analysis(True, True),
        )
        with self.assertRaisesRegex(ShadowInvariantError, "non-discard"):
            _run([candidate], [decision])

    def test_rejects_invalid_configuration(self) -> None:
        with self.assertRaises(TypeError):
            AllLastPlacementShadow([])
        with self.assertRaises(ValueError):
            AllLastPlacementShadow([_candidate("a"), _candidate("a")])
        with self.assertRaises(ValueError):
            AllLastPlacementShadow([_candidate("a")], scope="everything")
        shadow = AllLastPlacementShadow([_candidate("a")])
        shadow.finish()
        with self.assertRaises(ShadowInvariantError):
            shadow.observe(_decision(), _decision().legal_actions[0])


class IndependenceTest(unittest.TestCase):
    SPECS = (("a", (4,)), ("b", (1, 2)), ("c", ()), ("d", (6,)))

    def _decisions(self) -> list:
        return [_decision(), _pass_decision(), _decision(), _decision()] * 2

    def _candidates(self, specs):
        return [_candidate(identity, differ_at) for identity, differ_at in specs]

    def test_simultaneous_equals_individual(self) -> None:
        together = _by_identity(_run(self._candidates(self.SPECS), self._decisions()))
        for spec in self.SPECS:
            alone = _by_identity(_run(self._candidates([spec]), self._decisions()))
            self.assertEqual(alone[spec[0]], together[spec[0]], spec)

    def test_evaluation_order_does_not_matter(self) -> None:
        forward = _by_identity(_run(self._candidates(self.SPECS), self._decisions()))
        backward = _by_identity(
            _run(self._candidates(reversed(self.SPECS)), self._decisions())
        )
        self.assertEqual(forward, backward)

    def test_pass_decision_has_no_analysis(self) -> None:
        # 打牌のない判断ではanalysisを呼ばず、ゲート到達・発動に数えない
        observation = _run(
            [_candidate("c", gate_at=(0,), fired_at=())], [_pass_decision()]
        )
        self.assertEqual(_by_identity(observation)["c"]["gate_reached_decisions"], 0)


def _rr():
    from lisjong.policies import RiichiResponsePlacementAwareSpeedCallPolicy
    from lisjong.policies.all_last_placement_riichi_response import (
        RIICHI_RESPONSE_PARENT_PARAMETERS,
    )

    return RiichiResponsePlacementAwareSpeedCallPolicy(
        RIICHI_RESPONSE_PARENT_PARAMETERS
    )


class RealCandidateTest(unittest.TestCase):
    """lisjongの6候補を合成入力で: 規則とLで分岐する候補だけが分岐を記録する。"""

    def test_push_fixture(self) -> None:
        # 現在2着、和了（2,000 + 供託1,000）で1着。L=3,900の放銃は2着のまま
        # （PUSH）、L=8,000ではリーチ者に抜かれる（どちらもなし）。
        # RRは共通現物3sへ降りる（dora 0）。
        no_gate = _decision(_input(round_wind=Wind.EAST, hand_number=1))
        observation = _run(default_candidates(), [no_gate, _decision()], baseline=_rr())
        entries = observation["candidates"]
        self.assertEqual(
            [entry["identity"].rsplit(":", 2)[1:] for entry in entries],
            [
                ["deal-in-3900", "rules-push"],
                ["deal-in-3900", "rules-fold"],
                ["deal-in-3900", "rules-both"],
                ["deal-in-8000", "rules-push"],
                ["deal-in-8000", "rules-fold"],
                ["deal-in-8000", "rules-both"],
            ],
        )
        diverged = [entry["first_divergence"] is not None for entry in entries]
        self.assertEqual(diverged, [True, False, True, False, False, False])
        self.assertEqual(
            [entry["gate_reached_decisions"] for entry in entries], [1] * 6
        )
        self.assertEqual(
            [entry["fired_decisions"] for entry in entries], [1, 0, 1, 0, 0, 0]
        )
        divergence = entries[0]["first_divergence"]
        self.assertEqual(divergence["decision_index"], 1)
        self.assertEqual(divergence["baseline_action"]["tile"], "3s")
        self.assertEqual(divergence["analysis"]["stage"], "push")
        self.assertEqual(divergence["analysis"]["hand_value"], "2000/1")
        self.assertEqual(divergence["analysis"]["win_gain"], "3000/1")
        self.assertEqual(
            (divergence["analysis"]["rank_now"], divergence["analysis"]["rank_win"]),
            (2, 1),
        )
        self.assertEqual(divergence["analysis"]["rank_deal"], [[1, 2]])

    def test_rr_baseline_with_real_candidates_on_fold_fixture(self) -> None:
        from lisjong.policies import RiichiResponsePlacementAwareSpeedCallPolicy
        from lisjong.policies.all_last_placement_riichi_response import (
            RIICHI_RESPONSE_PARENT_PARAMETERS,
        )

        # dora 1・共通現物あり: RRは押し返す。FOLD条件（放銃でリーチ者に抜かれる）で
        # foldを使う候補は共通現物3sへ降りる。
        decision = _decision(_input((30000, 27000, 40000, 3000), dora="7s"))
        shadow = AllLastPlacementShadow(default_candidates())
        baseline = RiichiResponsePlacementAwareSpeedCallPolicy(
            RIICHI_RESPONSE_PARENT_PARAMETERS
        )
        applied = ShadowedPolicy(baseline, shadow).choose_action(decision)
        self.assertNotEqual(applied.tile, _tile("3s"))
        entries = shadow.finish()["candidates"]
        self.assertEqual(
            [entry["first_divergence"] is not None for entry in entries],
            [False, True, True, False, True, True],
        )
        for entry in entries:
            if entry["first_divergence"] is not None:
                self.assertEqual(
                    entry["first_divergence"]["candidate_action"]["tile"], "3s"
                )
                self.assertEqual(entry["first_divergence"]["analysis"]["stage"], "fold")


def _record(seed, seat, identities, divergences=()):
    scoped = 0 if seat == 2 and not divergences else 5
    return {
        "objective": {"seed": seed, "focus_seat": seat},
        "shadow": {
            "candidates": [
                {
                    "evaluated_decisions": 3 if scoped else 0,
                    "fired_decisions": 1 if identity in divergences else 0,
                    "fired_same_action_decisions": 0,
                    "first_divergence": (
                        {
                            "analysis": {"rank_now": 2, "stage": "push"},
                            "change": "tile-type",
                            "dealer": seat == 3,
                            "round": "south-4",
                        }
                        if identity in divergences
                        else None
                    ),
                    "gate_reached_decisions": 1 if identity in divergences else 0,
                    "identity": identity,
                }
                for identity in identities
            ],
            "focus_decisions": 50,
            "scope": SCOPE_ALL_LAST,
            "scoped_decisions": scoped,
            "shadow_version": SHADOW_VERSION,
        },
    }


class SummaryTest(unittest.TestCase):
    IDS = ("a", "b")

    def _records(self):
        records = [
            _record(seed, seat, self.IDS) for seed in (10, 11, 12) for seat in range(4)
        ]
        records[1] = _record(10, 1, self.IDS, divergences=("a",))
        records[2] = _record(10, 2, self.IDS, divergences=("a", "b"))
        records[7] = _record(11, 3, self.IDS, divergences=("a",))
        return records

    def test_counts_and_denominators(self) -> None:
        summary = summarize(
            self._records(), seeds=(10, 11, 12), candidate_identities=self.IDS
        )
        self.assertEqual(summary["target_count"], 12)
        self.assertEqual(summary["seed_count"], 3)
        self.assertEqual(summary["all_last_reached_targets"], 10)
        a, b = summary["candidates"]
        self.assertEqual((a["divergent_targets"], a["divergent_seed_count"]), (3, 2))
        self.assertEqual((b["divergent_targets"], b["divergent_seed_count"]), (1, 1))
        self.assertEqual(a["gate_reached_targets"], 3)
        self.assertEqual(a["breakdown"]["dealer"], {"child": 2, "dealer": 1})
        self.assertEqual(a["breakdown"]["rule"], {"push": 3})

    def test_rejects_missing_duplicate_unplanned_and_mismatch(self) -> None:
        records = self._records()
        cases = {
            "missing": records[:-1],
            "duplicate": [*records, records[0]],
            "unplanned": [*records[:-1], _record(99, 3, self.IDS)],
            "candidate list": [*records[:-1], _record(12, 3, ("b", "a"))],
        }
        for name, value in cases.items():
            with self.subTest(name), self.assertRaises(ShadowInvariantError):
                summarize(value, seeds=(10, 11, 12), candidate_identities=self.IDS)
        wrong = self._records()
        wrong[0]["shadow"]["shadow_version"] = "other"
        with self.assertRaises(ShadowInvariantError):
            summarize(wrong, seeds=(10, 11, 12), candidate_identities=self.IDS)
        with self.assertRaises(ShadowInvariantError):
            summarize(
                self._records(),
                seeds=(10, 11, 12),
                candidate_identities=self.IDS,
                scope=SCOPE_ALL,
            )


class InvarianceTest(unittest.TestCase):
    def test_require_invariant(self) -> None:
        document = {"seed": 1, "focus_seat": 0, "completed_match_sha256": "x"}
        require_invariant(document, dict(document))
        with self.assertRaisesRegex(ShadowInvariantError, "completed_match_sha256"):
            require_invariant(document, {**document, "completed_match_sha256": "y"})

    def test_engine_hanchan_shadow_does_not_change_the_match(self) -> None:
        """``MinimalPolicy``の半荘で、shadowあり / なしの客観記録が一致する。

        合成候補の1つは焦点席の最初の判断から行動が異なる（適用されない）。
        """
        seed, seat = 20260824, 1
        factories = {
            "baseline_factory": MinimalPolicy,
            "incumbent_factory": MinimalPolicy,
        }
        unshadowed = play_focus_hanchan(seed, seat, shadow=None, **factories)
        candidates = [
            _candidate("same", base=MinimalPolicy),
            _candidate("differs", differ_at=range(10_000), base=MinimalPolicy),
        ]
        shadow = AllLastPlacementShadow(candidates, scope=SCOPE_ALL)
        shadowed = play_focus_hanchan(seed, seat, shadow=shadow, **factories)
        require_invariant(unshadowed, shadowed)
        observation = _by_identity(shadow.finish())
        self.assertIsNone(observation["same"]["first_divergence"])
        self.assertEqual(
            observation["same"]["evaluated_decisions"],
            shadowed["selector_call_counts"][seat],
        )
        self.assertIsNotNone(observation["differs"]["first_divergence"])
        self.assertGreater(shadowed["round_count"], 0)


class CountInvariantTest(unittest.TestCase):
    IDS = ("a",)

    def _records(self):
        return [_record(10, seat, self.IDS, divergences=("a",)) for seat in range(4)]

    def test_inconsistent_counts_are_rejected(self) -> None:
        def entry(record):
            return record["shadow"]["candidates"][0]

        mutations = {
            "fired above gate": lambda r: entry(r).update(fired_decisions=2),
            "gate above evaluated": lambda r: entry(r).update(gate_reached_decisions=4),
            "evaluated above scoped": lambda r: entry(r).update(evaluated_decisions=6),
            "scoped above focus": lambda r: r["shadow"].update(focus_decisions=4),
            "fired without split": lambda r: entry(r).update(
                fired_same_action_decisions=1
            ),
            "divergence without fired": lambda r: entry(r).update(
                fired_decisions=0, gate_reached_decisions=0
            ),
            "negative": lambda r: entry(r).update(evaluated_decisions=-1),
            "not int": lambda r: entry(r).update(evaluated_decisions=1.0),
        }
        summarize(self._records(), seeds=(10,), candidate_identities=self.IDS)
        for name, mutate in mutations.items():
            records = self._records()
            mutate(records[1])
            with self.subTest(name), self.assertRaises(ShadowInvariantError):
                summarize(records, seeds=(10,), candidate_identities=self.IDS)

    def test_scope_all_requires_every_decision_in_scope(self) -> None:
        records = self._records()
        for record in records:
            record["shadow"]["scope"] = SCOPE_ALL
        with self.assertRaisesRegex(ShadowInvariantError, "scoped decisions"):
            summarize(
                records, seeds=(10,), candidate_identities=self.IDS, scope=SCOPE_ALL
            )


_REVISION = "a" * 40
_WHEEL = "b" * 64
_SOURCE = {
    "allocation_identity": shadow_module.ELIGIBLE_SEED_SOURCE["allocation_identity"],
    "ledger_revision": "c" * 40,
    "ledger_sha256": "d" * 64,
}
_LIMITS = {
    "max_cpu_seconds": 3600.0,
    "max_output_bytes": 1_000_000,
    "max_pair_seconds": 60.0,
    "max_rss_kib": 1_048_576,
    "max_shard_output_bytes": 1_000_000,
    "max_shard_wall_seconds": 600.0,
    "max_wall_seconds": 3600.0,
}
_IDS = [item.identity for item in default_candidates()]


def _plan(stage=STAGE_G1, *, seeds=(386000,), shard_count=2, **overrides):
    options = {
        "stage": stage,
        "seeds": seeds,
        "shard_count": shard_count,
        "parallelism": 2,
        "limits": dict(_LIMITS),
        "seed_source": dict(_SOURCE),
        "arena_revision": _REVISION,
        "wheel_sha256": _WHEEL,
        "gates": (),
    }
    options.update(overrides)
    return create_plan(**options)


def _gate(stage, *, verify_sha256, gates=(), seeds=(386000, 386000), **overrides):
    document = {
        "arena_revision": _REVISION,
        "candidates": list(_IDS),
        "gates": list(gates),
        "seed_source": dict(_SOURCE),
        "seeds": {"count": 1, "first": seeds[0], "last": seeds[1]},
        "stage": stage,
        "usage": {"cpu_seconds": 100.0, "output_bytes": 1000, "wall_seconds": 50.0},
        "verify_sha256": verify_sha256,
        "wheel_sha256": _WHEEL,
    }
    document.update(overrides)
    return document


def _fake_play(seed, seat, *, shadow):
    return {"completed_match_sha256": f"m{seed}", "focus_seat": seat, "seed": seed}


def _binding(plan):
    return {
        "arena_revision": plan["arena_revision"],
        "environment": {"native": {"wheel_sha256": plan["wheel_sha256"]}},
    }


def _run_all(output, plan, plan_sha256, play=_fake_play):
    for index in range(plan["shard_count"]):
        result = run_shard(
            plan=plan,
            plan_sha256=plan_sha256,
            shard_index=index,
            output=output,
            play=play,
            manifest=_binding(plan),
        )
        if result["status"] != "DONE":
            return result
    return result


def _rebind_done(output, label):
    """DONEのfile digestを実物へ合わせる（DONEより深い検査を通すためのtest helper）."""
    from lisjong_arena._artifact_io import canonical_json_text

    path = output / f"DONE-{label}.json"
    done = json.loads(path.read_text())
    for name in ("manifest", "objective", "shadow", "timings"):
        target = output / (
            f"{name}-{label}.json" if name == "manifest" else f"{name}-{label}.jsonl"
        )
        done["files"][name] = {
            "bytes": target.stat().st_size,
            "sha256": shadow_module._file_sha256(target),
        }
    path.write_text(canonical_json_text(done))


class PlanTest(unittest.TestCase):
    def test_stage_protocol_is_fixed_by_the_stage(self) -> None:
        g1 = _plan(STAGE_G1)
        self.assertEqual((g1["scope"], g1["compare_unshadowed"]), (SCOPE_ALL, True))
        g2 = _plan(STAGE_G2, gates=[_gate(STAGE_G1, verify_sha256="1" * 64)])
        self.assertEqual(
            (g2["scope"], g2["compare_unshadowed"]), (SCOPE_ALL_LAST, True)
        )
        m = _plan(
            STAGE_M,
            seeds=tuple(range(386000, 386004)),
            gates=[
                _gate(STAGE_G1, verify_sha256="1" * 64),
                _gate(STAGE_G2, verify_sha256="2" * 64, gates=["1" * 64]),
            ],
        )
        self.assertEqual((m["scope"], m["compare_unshadowed"]), (SCOPE_ALL_LAST, False))
        self.assertEqual(m["gates"], ["1" * 64, "2" * 64])
        self.assertEqual(m["gate_usage"]["cpu_seconds"], 200.0)
        self.assertNotEqual(_plan()["run_id"], _plan()["run_id"])

    def test_gates_bind_the_next_stage(self) -> None:
        g1 = _gate(STAGE_G1, verify_sha256="1" * 64)
        g2 = _gate(STAGE_G2, verify_sha256="2" * 64, gates=["1" * 64])
        cases = {
            "G2 without G1": (STAGE_G2, []),
            "M without G2": (STAGE_M, [g1]),
            "M gates out of order": (STAGE_M, [g2, g1]),
            "G2 not on this G1": (
                STAGE_M,
                [g1, _gate(STAGE_G2, verify_sha256="2" * 64, gates=["9" * 64])],
            ),
            "other revision": (
                STAGE_G2,
                [_gate(STAGE_G1, verify_sha256="1" * 64, arena_revision="e" * 40)],
            ),
            "other wheel": (
                STAGE_G2,
                [_gate(STAGE_G1, verify_sha256="1" * 64, wheel_sha256="e" * 64)],
            ),
            "other seed source": (
                STAGE_G2,
                [_gate(STAGE_G1, verify_sha256="1" * 64, seed_source={})],
            ),
            "gate seeds outside": (
                STAGE_G2,
                [_gate(STAGE_G1, verify_sha256="1" * 64, seeds=(385999, 386000))],
            ),
        }
        for name, (stage, gates) in cases.items():
            with self.subTest(name), self.assertRaises(ShadowInvariantError):
                _plan(stage, seeds=tuple(range(386000, 386004)), gates=gates)

    def test_budget_and_memory_caps(self) -> None:
        heavy = _gate(
            STAGE_G1,
            verify_sha256="1" * 64,
            usage={
                "cpu_seconds": 30 * 3600 - 100,
                "output_bytes": 0,
                "wall_seconds": 0,
            },
        )
        with self.assertRaisesRegex(ShadowInvariantError, "remaining overall"):
            _plan(STAGE_G2, gates=[heavy])
        for name, value in (
            ("max_cpu_seconds", 30 * 3600 + 1),
            ("max_wall_seconds", 9 * 3600 + 1),
            ("max_output_bytes", 100_000_001),
        ):
            with self.subTest(name), self.assertRaises(ShadowInvariantError):
                _plan(limits={**_LIMITS, name: value})
        with self.assertRaisesRegex(ShadowInvariantError, "memory cap"):
            _plan(parallelism=4, limits={**_LIMITS, "max_rss_kib": 1_572_865})
        with self.assertRaises(ShadowInvariantError):
            _plan(parallelism=5)
        with self.assertRaises(ShadowInvariantError):
            _plan(limits={**_LIMITS, "extra": 1})

    def test_shard_tasks_follow_the_plan(self) -> None:
        measure = _plan(
            STAGE_M,
            seeds=tuple(range(386000, 386200)),
            shard_count=16,
            gates=[
                _gate(STAGE_G1, verify_sha256="1" * 64),
                _gate(STAGE_G2, verify_sha256="2" * 64, gates=["1" * 64]),
            ],
        )
        shards = [shard_tasks(measure, index) for index in range(16)]
        self.assertEqual({len(tasks) for tasks in shards}, {50})
        self.assertEqual(
            sorted(pair for tasks in shards for pair in tasks),
            [(seed, seat) for seed in range(386000, 386200) for seat in range(4)],
        )
        gate = _plan(seeds=tuple(range(386000, 386004)), shard_count=4)
        self.assertEqual({len(shard_tasks(gate, i)) for i in range(4)}, {4})
        with self.assertRaises(ShadowInvariantError):
            shard_tasks(gate, 4)

    def test_plan_file_is_write_once_and_canonical(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            plan = _plan()
            digest = write_plan(output, plan)
            self.assertEqual(read_plan(output), (plan, digest))
            with self.assertRaisesRegex(ShadowInvariantError, "not empty"):
                write_plan(output, plan)
            (output / "plan.json").write_text(json.dumps(plan, indent=1))
            with self.assertRaisesRegex(ShadowInvariantError, "canonical"):
                read_plan(output)


class CollectTest(unittest.TestCase):
    """同じ設定の別run・別shardの記録、timingの欠落・重複・置換、DONEの不一致."""

    def _runs(self, directory):
        root = Path(directory)
        runs = []
        for name in ("a", "b"):
            output = root / name
            plan = _plan(seeds=(386000, 386001))
            digest = write_plan(output, plan)
            self.assertEqual(_run_all(output, plan, digest)["status"], "DONE")
            runs.append((output, plan, digest))
        return runs

    def test_complete_run_is_collected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (output, plan, digest), _ = self._runs(directory)
            collected = collect_records(output, plan, digest)
            self.assertEqual(
                [(row["seed"], row["focus_seat"]) for row in collected["timing"]],
                shard_tasks(plan, 0) + shard_tasks(plan, 1),
            )

    def test_records_from_another_run_with_the_same_settings(self) -> None:
        label = "shard-001-of-002"
        for name in ("shadow", "objective", "timings", "DONE", "manifest"):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                (output, plan, digest), (other, _, _) = self._runs(directory)
                suffix = "json" if name in ("DONE", "manifest") else "jsonl"
                (output / f"{name}-{label}.{suffix}").write_bytes(
                    (other / f"{name}-{label}.{suffix}").read_bytes()
                )
                with self.assertRaises(ShadowInvariantError):
                    collect_records(output, plan, digest)

    def test_row_from_another_run_is_rejected_even_with_rebound_done(self) -> None:
        label = "shard-000-of-002"
        with tempfile.TemporaryDirectory() as directory:
            (output, plan, digest), (other, _, _) = self._runs(directory)
            path = output / f"shadow-{label}.jsonl"
            lines = path.read_text().splitlines(keepends=True)
            lines[1] = (
                (other / f"shadow-{label}.jsonl")
                .read_text()
                .splitlines(keepends=True)[1]
            )
            path.write_text("".join(lines))
            with self.assertRaisesRegex(ShadowInvariantError, "differs from DONE"):
                collect_records(output, plan, digest)
            _rebind_done(output, label)
            with self.assertRaisesRegex(ShadowInvariantError, "another plan"):
                collect_records(output, plan, digest)

    def test_timing_rows_missing_duplicated_or_swapped(self) -> None:
        label = "shard-000-of-002"

        def missing(lines):
            return lines[:-1]

        def duplicated(lines):
            return [*lines, lines[-1]]

        def swapped(lines):
            return [lines[1], lines[0], *lines[2:]]

        for edit in (missing, duplicated, swapped):
            with self.subTest(edit.__name__), tempfile.TemporaryDirectory() as root:
                (output, plan, digest), _ = self._runs(root)
                path = output / f"timings-{label}.jsonl"
                lines = path.read_text().splitlines(keepends=True)
                path.write_text("".join(edit(lines)))
                with self.assertRaisesRegex(ShadowInvariantError, "differs from DONE"):
                    collect_records(output, plan, digest)
                _rebind_done(output, label)
                with self.assertRaisesRegex(ShadowInvariantError, "timing rows"):
                    collect_records(output, plan, digest)

    def test_files_outside_the_plan_and_done_mismatch(self) -> None:
        extras = (
            "STOP-shard-000-of-002.json",
            "DONE-shard-002-of-002.json",
            "objective-shard-000-of-003.jsonl",
            "SUPERVISOR-STOP.json",
        )
        for name in extras:
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                (output, plan, digest), _ = self._runs(directory)
                (output / name).write_text("{}")
                with self.assertRaisesRegex(ShadowInvariantError, "outside the plan"):
                    collect_records(output, plan, digest)
        with tempfile.TemporaryDirectory() as directory:
            (output, plan, digest), _ = self._runs(directory)
            path = output / "DONE-shard-000-of-002.json"
            done = json.loads(path.read_text())
            done["completed_tasks"] -= 1
            path.write_text(json.dumps(done))
            with self.assertRaisesRegex(ShadowInvariantError, "manifest differs"):
                collect_records(output, plan, digest)
        with tempfile.TemporaryDirectory() as directory:
            (output, plan, digest), _ = self._runs(directory)
            (output / "DONE-shard-001-of-002.json").unlink()
            with self.assertRaisesRegex(ShadowInvariantError, "not complete"):
                collect_records(output, plan, digest)

    def test_manifest_revision_and_wheel_must_match_the_plan(self) -> None:
        for key, value in (
            ("arena_revision", "f" * 40),
            ("environment", {"native": {"wheel_sha256": "f" * 64}}),
        ):
            with self.subTest(key), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                plan = _plan()
                digest = write_plan(output, plan)
                for index in range(2):
                    run_shard(
                        plan=plan,
                        plan_sha256=digest,
                        shard_index=index,
                        output=output,
                        play=_fake_play,
                        manifest={**_binding(plan), key: value},
                    )
                with self.assertRaisesRegex(ShadowInvariantError, "revision or wheel"):
                    collect_records(output, plan, digest)


class RunShardTest(unittest.TestCase):
    def test_invariance_mismatch_stops(self) -> None:
        def play(seed, seat, *, shadow):
            document = _fake_play(seed, seat, shadow=shadow)
            if shadow is not None and seat == 1:
                document["completed_match_sha256"] = "changed"
            return document

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            plan = _plan(shard_count=1)
            digest = write_plan(output, plan)
            result = _run_all(output, plan, digest, play=play)
            self.assertEqual(result["status"], "STOP")
            self.assertEqual(result["completed_tasks"], 1)
            self.assertIn("INVALID", result["reason"])
            with self.assertRaisesRegex(ShadowInvariantError, "outside the plan"):
                collect_records(output, plan, digest)

    def test_limits_and_errors_stop(self) -> None:
        def failing(seed, seat, *, shadow):
            raise RuntimeError("engine failure")

        cases = (
            ({"max_shard_output_bytes": 1}, None, "LIMIT: output"),
            ({"max_rss_kib": 1}, None, "LIMIT: peak RSS"),
            ({"max_pair_seconds": 1e-9}, None, "LIMIT: pair wall"),
            ({"max_shard_wall_seconds": 1e-9}, None, "LIMIT: shard wall"),
            ({}, failing, "ERROR"),
        )
        for limits, play, reason in cases:
            with self.subTest(reason), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                plan = _plan(shard_count=1, limits={**_LIMITS, **limits})
                digest = write_plan(output, plan)
                result = _run_all(output, plan, digest, play=play or _fake_play)
                self.assertEqual(result["status"], "STOP")
                self.assertIn(reason, result["reason"])
                stop = json.loads((output / "STOP-shard-000-of-001.json").read_text())
                self.assertEqual(stop["plan_sha256"], digest)

    def test_output_is_write_once_and_candidates_follow_the_plan(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            plan = _plan(shard_count=1)
            digest = write_plan(output, plan)
            _run_all(output, plan, digest)
            with self.assertRaisesRegex(ShadowInvariantError, "already exists"):
                _run_all(output, plan, digest)
            with self.assertRaisesRegex(ShadowInvariantError, "candidates differ"):
                run_shard(
                    plan=plan,
                    plan_sha256=digest,
                    shard_index=0,
                    output=output,
                    candidates=[_candidate("a")],
                )


_CHILD = """
import sys, time
from pathlib import Path
from lisjong_arena.heuristic_candidate_engine_aabb import (
    all_last_placement_shadow as shadow,
)

output, index, mode = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
if mode == "hang":
    time.sleep(3600)
if mode == "fail":
    raise SystemExit(3)
if mode == "burn":
    deadline = time.time() + 30
    while time.time() < deadline:
        pass
plan, digest = shadow.read_plan(output)


def play(seed, seat, *, shadow):
    return {"completed_match_sha256": f"m{seed}", "focus_seat": seat, "seed": seed}


binding = {
    "arena_revision": plan["arena_revision"],
    "environment": {"native": {"wheel_sha256": plan["wheel_sha256"]}},
}
result = shadow.run_shard(
    plan=plan, plan_sha256=digest, shard_index=index, output=output,
    play=play, manifest=binding,
)
raise SystemExit(0 if result["status"] == "DONE" else 2)
"""


@unittest.skipUnless(Path("/proc/self/stat").exists(), "needs Linux /proc")
class SupervisorTest(unittest.TestCase):
    """子processを実際に起動し、外側の上限・停止・残存processの確認を検査する."""

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.child = self.root / "child.py"
        self.child.write_text(_CHILD)

    def tearDown(self) -> None:
        self._directory.cleanup()

    def _supervise(self, modes, *, limits=None, stage=STAGE_G1, gates=(), **options):
        import sys

        output = self.root / f"run-{stage}"
        plan = _plan(
            stage,
            seeds=(386000, 386001),
            limits={**_LIMITS, **(limits or {})},
            gates=gates,
        )
        write_plan(output, plan)

        def command(index):
            return [
                sys.executable,
                str(self.child),
                str(output),
                str(index),
                modes[index],
            ]

        options.setdefault("poll_seconds", 0.05)
        options.setdefault("terminate_grace_seconds", 2.0)
        return output, supervise(output, command=command, **options)

    def _assert_stopped(self, output, result, reason):
        self.assertEqual(result["status"], "STOP")
        self.assertIn(reason, result["reason"])
        self.assertEqual(result["residual_shards"], [])
        self.assertTrue((output / "SUPERVISOR-STOP.json").exists())
        self.assertFalse((output / "SUPERVISOR-DONE.json").exists())
        with self.assertRaises(ShadowInvariantError):
            verify_run(output)

    def test_complete_stage_verifies_and_binds_the_next_plan(self) -> None:
        output, result = self._supervise(["ok", "ok"])
        self.assertEqual(result["status"], "DONE", result)
        verify = write_verification(output)
        summary = json.loads((output / "summary.json").read_text())
        timings = summary["timings"]
        self.assertEqual(timings["pair_count"], 8)
        self.assertEqual(timings["unshadowed_hanchan_count"], 8)
        self.assertIn("shadowed_to_unshadowed_ratio", timings)
        self.assertEqual(summary["target_count"], 8)
        gate = verify_gate(output)
        self.assertEqual(gate["plan_sha256"], verify["plan_sha256"])
        with self.assertRaisesRegex(ShadowInvariantError, "already exists"):
            write_verification(output)
        g2 = _plan(STAGE_G2, seeds=(386000, 386001), gates=[gate])
        self.assertEqual(g2["gates"], [gate["verify_sha256"]])
        (output / "summary.json").write_text("{}")
        with self.assertRaisesRegex(ShadowInvariantError, "readback differs"):
            verify_gate(output)

    def test_hung_shard_is_stopped_with_the_others(self) -> None:
        output, result = self._supervise(
            ["hang", "hang"],
            limits={"max_pair_seconds": 0.2},
            stall_grace_seconds=0.5,
        )
        self._assert_stopped(output, result, "no progress")

    def test_failed_shard_stops_every_shard(self) -> None:
        output, result = self._supervise(["fail", "hang"])
        self._assert_stopped(output, result, "shard 0 exited with 3")

    def test_stage_cpu_and_output_caps(self) -> None:
        output, result = self._supervise(
            ["burn", "burn"], limits={"max_cpu_seconds": 0.5}
        )
        self._assert_stopped(output, result, "stage cpu_seconds")
        output, result = self._supervise(
            ["hang", "hang"],
            limits={"max_output_bytes": 10},
            stage=STAGE_G2,
            gates=[_gate(STAGE_G1, verify_sha256="1" * 64)],
        )
        self._assert_stopped(output, result, "stage output_bytes")

    def test_child_exiting_while_unreadable_is_reaped_normally(self) -> None:
        def exiting(pid):
            import os

            # 監督のwait4が「実行中」と見た直後に子が終了し、未回収のまま読めなくなる
            # （CIで観測した競合）を毎回起こす: 終了まで待ってから読めないと答える
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
            raise shadow_module.MonitorUnavailableError("no VmHWM while exiting")

        output, result = self._supervise(["ok", "ok"], usage_reader=exiting)
        self.assertEqual(result["status"], "DONE", result)
        write_verification(output)

    def test_unreadable_monitor_fails_closed(self) -> None:
        def unreadable(pid):
            raise shadow_module.MonitorUnavailableError("no /proc")

        output, result = self._supervise(["hang", "hang"], usage_reader=unreadable)
        self._assert_stopped(output, result, "MONITOR")

    def test_supervisor_requires_a_fresh_directory(self) -> None:
        output, result = self._supervise(["ok", "ok"])
        with self.assertRaisesRegex(ShadowInvariantError, "only plan.json"):
            supervise(output, command=lambda index: ["true"])

    def test_exited_unreaped_child_is_not_a_monitor_failure(self) -> None:
        import os
        import subprocess
        import sys
        import time

        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            state = ""
            deadline = time.monotonic() + 30
            while state != "Z" and time.monotonic() < deadline:
                stat = Path(f"/proc/{child.pid}/stat").read_text(encoding="ascii")
                state = stat.rsplit(")", 1)[1].split()[0]
                time.sleep(0.01)
            self.assertEqual(state, "Z")
            usage = shadow_module.read_process_usage(child.pid)
            self.assertEqual(usage["peak_rss_kib"], 0)
            self.assertGreaterEqual(usage["cpu_seconds"], 0)
        finally:
            _, status = os.waitpid(child.pid, 0)
            child.returncode = os.waitstatus_to_exitcode(status)

    def test_read_process_usage(self) -> None:
        import os

        usage = shadow_module.read_process_usage(os.getpid())
        self.assertGreater(usage["peak_rss_kib"], 0)
        self.assertGreaterEqual(usage["cpu_seconds"], 0)
        with self.assertRaises(shadow_module.MonitorUnavailableError):
            shadow_module.read_process_usage(2**22 + 12345)


_ENTRYPOINT = """
import json, runpy, subprocess, sys
from pathlib import Path

output, ledger, wheel, decoy, record = sys.argv[1:6]
plan = json.loads(Path(output, "plan.json").read_text())

import lisjong_arena._execution_safety as safety
from lisjong_arena import seed_registry
from lisjong_arena.heuristic_candidate_engine_aabb import riichi_response_hanchan

# 対局せずに本番の`python -m ... supervise`経路を通すため、環境の検査だけを差し替える
safety.require_clean_arena_head = lambda: plan["arena_revision"]
safety.require_merged_arena_revision = lambda revision, **_: revision
seed_registry.load_ledger = lambda path: json.loads(Path(path).read_text())
riichi_response_hanchan.local_environment_document = lambda path: {
    "native": {"wheel_sha256": plan["wheel_sha256"]}
}
launched = []
real = subprocess.Popen


class Recording(real):
    def __init__(self, args, *rest, **options):
        if isinstance(args, list) and "run-shard" in args:
            launched.append(list(args))
            args = list(args)
            # 子は本物の-m entrypointで起動するが、計画のない出力先を読ませて対局前に止める
            args[args.index("--output") + 1] = decoy
        super().__init__(args, *rest, **options)


subprocess.Popen = Recording
module = "lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow"
sys.argv = [module, "supervise", "--output", output, "--ledger", ledger, "--wheel", wheel]
code = 0
try:
    runpy.run_module(module, run_name="__main__", alter_sys=True)
except SystemExit as error:
    code = error.code
Path(record).write_text(json.dumps({"code": code, "launched": launched}))
"""


@unittest.skipUnless(Path("/proc/self/stat").exists(), "needs Linux /proc")
class CliEntrypointTest(unittest.TestCase):
    """本番CLI（``python -m``の``supervise``）が子processを起動できること（対局なし）."""

    def test_module_constant_is_the_real_module_name(self) -> None:
        self.assertEqual(shadow_module.MODULE, shadow_module.__spec__.name)
        command = shadow_module._shard_command(Path("out"), "w.whl", Path("l.json"))
        argv = command(3)
        self.assertEqual(argv[1:4], ["-m", shadow_module.MODULE, "run-shard"])
        self.assertTrue(Path(argv[argv.index("--output") + 1]).is_absolute())

    def test_supervise_entrypoint_launches_run_shard_workers(self) -> None:
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / "seed-ledger.json"
            ledger.write_text(
                json.dumps({"allocations": [shadow_module.ELIGIBLE_SEED_SOURCE]})
            )
            wheel = root / "lisjong_native.whl"
            wheel.write_bytes(b"not a wheel")
            source = {
                "allocation_identity": _SOURCE["allocation_identity"],
                "ledger_revision": "c" * 40,
                "ledger_sha256": shadow_module._file_sha256(ledger),
            }
            output = root / "g1"
            write_plan(output, _plan(seed_source=source))
            decoy = root / "decoy"
            decoy.mkdir()
            script = root / "entrypoint.py"
            script.write_text(_ENTRYPOINT)
            record = root / "record.json"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    str(output),
                    str(ledger),
                    str(wheel),
                    str(decoy),
                    str(record),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            result = json.loads(record.read_text())
            self.assertEqual(result["code"], shadow_module.STOP_EXIT_CODE)
            self.assertEqual(len(result["launched"]), 2)
            for index, argv in enumerate(result["launched"]):
                self.assertEqual(
                    argv,
                    [
                        sys.executable,
                        "-m",
                        shadow_module.MODULE,
                        "run-shard",
                        "--output",
                        str(output.resolve()),
                        "--shard",
                        str(index),
                        "--wheel",
                        str(wheel.resolve()),
                        "--ledger",
                        str(ledger.resolve()),
                    ],
                )
                log = (output / f"log-shard-{index:03d}-of-002.txt").read_text()
                # -m entrypointが解決し、run-shardの引数を受け付けて計画の読込まで進んだ
                self.assertIn("STOP:", log)
                self.assertIn("plan.json is missing", log)
                self.assertNotIn("module specification", log)
            stop = json.loads((output / "SUPERVISOR-STOP.json").read_text())
            self.assertIn("exited with 2", stop["reason"])
            self.assertEqual(stop["residual_shards"], [])
            self.assertEqual(list(decoy.iterdir()), [])


class SeedLedgerTest(unittest.TestCase):
    """#387の固定allocation・split・domain・owner・許可範囲だけを受け付ける."""

    REVISION = "c" * 40

    def _record(self, first, last, **overrides):
        from lisjong_arena import seed_registry

        record = {
            "allocation_identity": f"other-{first}",
            "seed_domain": seed_registry.LISJONG_ENGINE_HANCHAN_SEED_DOMAIN,
            "seed_membership": {"kind": "range", "first": first, "last": last},
            "split": "FORMAL-TEST",
            "state": seed_registry.COMMITTED,
        }
        record.update(overrides)
        return record

    def _check(self, allocations, seeds=tuple(range(386000, 386200))):
        from lisjong_arena import seed_registry

        ledger = {"allocations": allocations}
        original = seed_registry.load_ledger
        seed_registry.load_ledger = lambda path: ledger
        try:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "seed-ledger.json"
                path.write_text(json.dumps(ledger))
                return require_eligible_seeds(
                    seeds, path, ledger_revision=self.REVISION
                )
        finally:
            seed_registry.load_ledger = original

    def _fixed(self, **overrides):
        return {**shadow_module.ELIGIBLE_SEED_SOURCE, **overrides}

    def test_the_fixed_development_allocation_is_accepted(self) -> None:
        source = self._check([self._fixed(), self._record(390000, 390099)])
        self.assertEqual(
            source["allocation_identity"],
            "a299249d70bd7fd097961a664925bb8dc6adcdfea8162f2ea5fe85e8856e2fea",
        )
        self.assertEqual(source["ledger_revision"], self.REVISION)
        self.assertRegex(source["ledger_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(shadow_module.PERMITTED_SEED_RANGE, (386000, 386199))

    def test_other_used_or_unused_allocations_are_rejected(self) -> None:
        from lisjong_arena import seed_registry

        overlapping = {
            "committed formal test": self._record(386150, 386160),
            "committed offline eval": self._record(
                386100, 386100, split="OFFLINE-EVAL"
            ),
            "reserved": self._record(386000, 386000, state=seed_registry.RESERVED),
            "retired": self._record(386199, 386199, state=seed_registry.RETIRED),
        }
        for name, record in overlapping.items():
            with (
                self.subTest(name),
                self.assertRaisesRegex(ShadowInvariantError, "overlap"),
            ):
                self._check([self._fixed(), record])

    def test_the_fixed_allocation_must_match_exactly(self) -> None:
        from lisjong_arena import seed_registry

        cases = {
            "missing": [],
            "twice": [self._fixed(), self._fixed()],
            "split": [self._fixed(split="FORMAL-TEST")],
            "state": [self._fixed(state=seed_registry.RESERVED)],
            "domain": [self._fixed(seed_domain="other")],
            "owner": [self._fixed(owner_issue="lisbun/lisjong#1")],
            "membership": [
                self._fixed(
                    seed_membership={"first": 386000, "kind": "range", "last": 386099}
                )
            ],
        }
        for name, allocations in cases.items():
            with self.subTest(name), self.assertRaises(ShadowInvariantError):
                self._check(allocations)

    def test_seeds_outside_the_permitted_range(self) -> None:
        for seeds in ((386200,), (385999, 386000), ()):
            with self.subTest(seeds), self.assertRaises(ShadowInvariantError):
                self._check([self._fixed()], seeds=seeds)
        with self.assertRaisesRegex(ShadowInvariantError, "full commit"):
            self.REVISION = "main"
            self._check([self._fixed()])


class DefaultCandidatesTest(unittest.TestCase):
    def test_six_independent_instances(self) -> None:
        candidates = default_candidates()
        self.assertEqual(len(candidates), 6)
        first = [item.factory() for item in candidates]
        second = [item.factory() for item in candidates]
        self.assertTrue(all(a is not b for a, b in zip(first, second)))
        self.assertEqual(
            [item.placement_parameters.identity for item in first],
            [item.identity for item in candidates],
        )
        self.assertEqual(
            shadow_module.BASELINE_IDENTITY,
            "placement-aware-speed-call-riichi-response-v1"
            ".push-dora-1.push-wall-24.fold-dora-1",
        )


class ArgumentTest(unittest.TestCase):
    def test_seed_range(self) -> None:
        import argparse

        self.assertEqual(shadow_module.parse_seed_range("5..7"), (5, 6, 7))
        for text in ("7..5", "5", "-1..2"):
            with self.subTest(text), self.assertRaises(argparse.ArgumentTypeError):
                shadow_module.parse_seed_range(text)


if __name__ == "__main__":
    unittest.main()
