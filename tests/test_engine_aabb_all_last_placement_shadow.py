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
    AllLastPlacementShadow,
    ShadowCandidate,
    ShadowedPolicy,
    ShadowInvariantError,
    collect_records,
    default_candidates,
    play_focus_hanchan,
    require_committed_seeds,
    require_invariant,
    run_shard,
    summarize,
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
    return {
        "objective": {"seed": seed, "focus_seat": seat},
        "shadow": {
            "candidates": [
                {
                    "evaluated_decisions": 3,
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
            "scoped_decisions": 5 if seat != 2 else 0,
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
        self.assertEqual(summary["all_last_reached_targets"], 9)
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


class RunShardTest(unittest.TestCase):
    LIMITS = {
        "max_wall_seconds": 1e9,
        "max_rss_kib": 1 << 40,
        "max_output_bytes": 1 << 40,
        "max_hanchan_seconds": 1e9,
    }

    @staticmethod
    def _play(seed, seat, *, shadow):
        if shadow is not None:
            shadow.observe(_decision(), _decision().legal_actions[0])
        return {"seed": seed, "focus_seat": seat, "completed_match_sha256": "m"}

    @staticmethod
    def _collect(output, shard_count):
        return collect_records(
            output,
            shard_count,
            seeds=(5, 6, 7),
            scope=SCOPE_ALL,
            candidate_identities=("a",),
        )

    def _run(self, output, **overrides):
        options = {
            "seeds": (5, 6, 7),
            "shard": (0, 1),
            "output": output,
            "scope": SCOPE_ALL,
            "compare_unshadowed": True,
            "candidates": [_candidate("a", differ_at=(0,))],
            "play": self._play,
            **self.LIMITS,
        }
        options.update(overrides)
        return run_shard(**options)

    def test_shards_collect_and_summarize(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for index in range(2):
                result = self._run(output, shard=(index, 2))
                self.assertEqual(result["status"], "DONE")
            self.assertEqual(result["completed_tasks"], 4)
            records = self._collect(output, 2)
            summary = summarize(
                records, seeds=(5, 6, 7), candidate_identities=("a",), scope=SCOPE_ALL
            )
            self.assertEqual(summary["candidates"][0]["divergent_targets"], 12)
            self.assertEqual(summary["candidates"][0]["divergent_seed_count"], 3)
            timings = shadow_module.timing_summary(output, 2)
            self.assertEqual(timings["hanchan_count"], 12)
            self.assertGreater(timings["output_bytes"], 0)
            with self.assertRaisesRegex(ShadowInvariantError, "already exists"):
                self._run(output, shard=(0, 2))

    def test_invariance_mismatch_stops(self) -> None:
        def play(seed, seat, *, shadow):
            document = self._play(seed, seat, shadow=shadow)
            if shadow is not None and seed == 6:
                document["completed_match_sha256"] = "changed"
            return document

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = self._run(output, play=play)
            self.assertEqual(result["status"], "STOP")
            self.assertEqual(result["completed_tasks"], 4)
            self.assertIn("INVALID", result["reason"])
            with self.assertRaisesRegex(ShadowInvariantError, "stopped"):
                self._collect(output, 1)

    def test_limits_and_errors_stop(self) -> None:
        def failing(seed, seat, *, shadow):
            raise RuntimeError("engine failure")

        cases = (
            ({"max_output_bytes": 1}, "LIMIT: output"),
            ({"max_rss_kib": 1}, "LIMIT: peak RSS"),
            ({"max_hanchan_seconds": -1.0}, "LIMIT: hanchan wall"),
            ({"max_wall_seconds": -1.0}, "LIMIT: shard wall"),
            ({"play": failing}, "ERROR"),
        )
        for overrides, reason in cases:
            with self.subTest(reason), tempfile.TemporaryDirectory() as directory:
                result = self._run(Path(directory), **overrides)
                self.assertEqual(result["status"], "STOP")
                self.assertIn(reason, result["reason"])
                stop = json.loads(
                    (Path(directory) / "STOP-shard-000-of-001.json").read_text()
                )
                self.assertIn(reason, stop["reason"])

    def test_incomplete_shard_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._run(output, shard=(0, 2))
            with self.assertRaisesRegex(ShadowInvariantError, "not complete"):
                self._collect(output, 2)

    def test_shards_from_another_run_are_rejected(self) -> None:
        cases = (
            ({"manifest": {"arena_revision": "other"}}, "differs from shard 0"),
            ({"seeds": (5, 6, 7, 8)}, "differs from the plan"),
            ({"scope": SCOPE_ALL_LAST}, "differs from the plan"),
        )
        for overrides, message in cases:
            with self.subTest(message), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                self._run(output, shard=(0, 2), manifest={"arena_revision": "a"})
                options = {"shard": (1, 2), "manifest": {"arena_revision": "a"}}
                options.update(overrides)
                self._run(output, **options)
                with self.assertRaisesRegex(ShadowInvariantError, message):
                    self._collect(output, 2)

    def test_tampered_record_count_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._run(output)
            path = output / "shadow-shard-000-of-001.jsonl"
            lines = path.read_text().splitlines(keepends=True)
            path.write_text("".join(lines[:-1]))
            with self.assertRaisesRegex(ShadowInvariantError, "record counts"):
                self._collect(output, 1)


class SeedLedgerTest(unittest.TestCase):
    def test_requires_committed_engine_seeds(self) -> None:
        from lisjong_arena import seed_registry

        def record(first, last, state):
            return {
                "seed_domain": seed_registry.LISJONG_ENGINE_HANCHAN_SEED_DOMAIN,
                "seed_membership": {"kind": "range", "first": first, "last": last},
                "state": state,
            }

        ledger = {
            "allocations": [
                record(100, 199, seed_registry.COMMITTED),
                record(200, 299, seed_registry.RESERVED),
            ]
        }
        original = seed_registry.load_ledger
        seed_registry.load_ledger = lambda path: ledger
        try:
            require_committed_seeds(range(100, 200), Path("ledger.json"))
            for seeds in ((199, 200), (300,)):
                with self.subTest(seeds), self.assertRaises(ShadowInvariantError):
                    require_committed_seeds(seeds, Path("ledger.json"))
        finally:
            seed_registry.load_ledger = original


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
    def test_seed_range_and_shard(self) -> None:
        import argparse

        self.assertEqual(shadow_module.parse_seed_range("5..7"), (5, 6, 7))
        self.assertEqual(shadow_module.parse_shard("1/4"), (1, 4))
        for text in ("7..5", "5", "-1..2"):
            with self.subTest(text), self.assertRaises(argparse.ArgumentTypeError):
                shadow_module.parse_seed_range(text)
        for text in ("4/4", "1", "0/0"):
            with self.subTest(text), self.assertRaises(argparse.ArgumentTypeError):
                shadow_module.parse_shard(text)


if __name__ == "__main__":
    unittest.main()
