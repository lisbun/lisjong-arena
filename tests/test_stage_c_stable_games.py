"""自作席2席とStable 2席の1半荘と、その記録・診断（#654 段階C）。

標準ルールのengineで動かす。山と自作席は合成で、相手だけは固定した実物のStable。棋力の確認ではない。
名前を ``test_miai_teacher_`` で始めないのは、段階A専用engineのjobで動かさないため。
"""

import copy
import dataclasses
import itertools
import json
import random
import unittest
from collections import Counter
from unittest import mock

from _engine_aabb_protocol_fixtures import (
    ARENA_REVISION,
    ENVIRONMENT,
    INCUMBENT,
    LISJONG_REVISION,
)
from _miai_teacher_legal import SEATS, scripted_wall
from _miai_teacher_positions import FULL_WALL, SyntheticMatch, label, random_wall
from _miai_teacher_table_log import play_scene
from lisjong.policies import PlacementAwareSpeedCallPolicy
from lisjong.policy_contract import (
    ChiAction,
    DecisionContext,
    PassAction,
    PonAction,
    RonAction,
    TsumoAction,
)
from lisjong.policy_contract import Seat as LisjongSeat
from lisjong_engine.action_projection import (
    ActionProjectionError,
    project_legal_actions,
)
from lisjong_engine.driver import run_hanchan
from lisjong_engine.rules import RiichiAnkanPolicy, RuleSet
from test_miai_teacher_own_seat import RandomPolicy

from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import canonical_line
from lisjong_arena.lisjong_engine.action_mapping import build_action_mapping
from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.miai_teacher import block, stable_games
from lisjong_arena.miai_teacher.calls import can_continue
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.stable_games import (
    CHOICES,
    StableGames,
    StableGameSpec,
    comparable,
    read_stable_hanchan,
    summarize,
)

STANDARD = not hasattr(RiichiAnkanPolicy, "PRESERVE_CONCEALED_WAIT_ONLY")
REFUSED = (EngineAabbRecordError, ValueError)
CALLS = (ChiAction, PonAction)
RUN, OTHER_RUN = "0" * 32, "1" * 32
OWN = {"configuration": {"model_sha256": "d" * 64}, "identity": "own-test-v1"}
MEASURED = {
    "arena": {
        **ENVIRONMENT,
        "provenance": {
            **ENVIRONMENT["provenance"],
            "lisjong_arena_revision": ARENA_REVISION,
            "lisjong_engine_revision": stable_games.ENGINE_REVISION,
            "lisjong_revision": LISJONG_REVISION,
        },
    },
    "host": {"kernel": "6.0"},
}
SPEC = StableGameSpec(
    seed=0,
    own=canonical_line(OWN),
    stable=canonical_line(INCUMBENT.to_document()),
    arena_revision=ARENA_REVISION,
    environment=canonical_line(MEASURED),
    plan_digest="2" * 64,
)


_E, _S, _W, _N = SEATS


def without_yaku(left: str, called: str = "1m"):
    """南家が3s・3p・6sをポンし、``left`` の4枚を持つ。東家が ``called`` を切る。(山, 手, 残り枚数)"""
    hands = {
        _E: "9m 9m 1p 4p 7p 2s 5s 8s E S W N 6p",
        _S: f"3s 3s 3p 3p 6s 6s 9p 9p 9s {left}",
        _W: "7m 8m 1p 4p 7p 2s 5s 8s E S W N 6p",
        _N: "6m 8m 1p 4p 7p 2s 5s 8s E S W N 6p",
    }
    steps = (
        *((_E, "discard 3s drawn"), (_S, "pon"), (_S, "discard 9s")),
        *((_W, "discard 3p drawn"), (_S, "pon"), (_S, "discard 9p")),
        *((_W, "discard 6s drawn"), (_S, "pon"), (_S, "discard 9p")),
        (_E, f"discard {called} drawn"),
    )
    return scripted_wall(hands, f"3s 3p 6s E W {called}"), steps, 64


class OwnPolicy(RandomPolicy):
    participant = OWN


class CallingPolicy(OwnPolicy):
    """多めに鳴く。切れる牌の残らないチーは選ばない。"""

    wins = True

    def choose_action(self, decision):
        calls = [x for x in decision.legal_actions if type(x) in CALLS]
        able = [x for x in calls if can_continue(decision, x)]
        if able and self._rng.random() < 0.8:
            return able[0]
        # 残りは、鳴きを除いて選ぶ。鳴ける時は必ず見送れるので、空にならない
        legal = tuple(x for x in decision.legal_actions if x not in calls)
        if not self.wins:
            kinds = (TsumoAction, RonAction)
            legal = tuple(x for x in legal if type(x) not in kinds) or legal
        return super().choose_action(dataclasses.replace(decision, legal_actions=legal))


class NeverWins(CallingPolicy):
    """和了を見送り、長く続ける。"""

    wins = False


def patches(style, measured=MEASURED):
    def match(seed, rules):
        # 末尾の番号は、診断の全項目が0にならない山を選んだもの
        rng = random.Random(f"stable games {style} 0 1")
        walls = (random_wall(rng, style, live=FULL_WALL) for _ in itertools.count())
        return SyntheticMatch(walls, seed=seed, rules=rules)

    return (
        mock.patch.object(block, "measure_environment", lambda path: measured),
        mock.patch.object(stable_games, "MatchState", match),
    )


def play(
    style, placement, *, spec=SPEC, run_id=RUN, policy=None, measured=MEASURED, **more
):
    first, second = patches(style, measured)
    with first, second:
        games = StableGames(
            spec,
            policy or (lambda i: CallingPolicy(random.Random(i), 0.5)),
            wheel_path="unused",
            **more,
        )
        return games.play(placement, run_id)


@unittest.skipUnless(STANDARD, "the standard lisjong-engine is needed")
class StableGamesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # seedごとに1つの山で6配置。どちらのブロックも、順番を決めずに集計へ渡す
        cls.data = {p: play("calls", p) for p in range(6)}
        cls.second = dataclasses.replace(SPEC, seed=1)
        cls.more = {
            p: play("mixed", p, spec=cls.second, run_id=OTHER_RUN) for p in range(6)
        }

    def _read(self, data, placement=0, **changes):
        given = {"spec": SPEC, "placement": placement, "run_id": RUN, **changes}
        return read_stable_hanchan(data, **given)

    def test_a_hanchan_is_saved_and_read(self):
        total = {role: Counter() for role in "AB"}
        blocks = (
            *((SPEC, RUN, p, data) for p, data in self.data.items()),
            *((self.second, OTHER_RUN, p, data) for p, data in self.more.items()),
        )
        for spec, run_id, placement, data in blocks:
            found = self._read(data, placement, spec=spec, run_id=run_id)
            for seat, row in zip(found.hanchan["seats"], found.choices, strict=True):
                total[seat["role"]].update(row)
        for role, row in total.items():
            for name in CHOICES:
                with self.subTest(role=role, name=name):
                    self.assertGreater(row[name], 0)
        # 選んでも、他家の優先で成立しないことがある
        self.assertGreater(total["A"]["chi_chosen"], total["A"]["chi_formed"])

    def test_only_the_run_may_change(self):
        again = play("calls", 0, run_id=OTHER_RUN)
        self.assertNotEqual(again, self.data[0])
        self.assertEqual(comparable(again), comparable(self.data[0]))
        with self.assertRaisesRegex(TeacherStop, "another run"):
            self._read(again)

    def test_a_record_of_something_else_is_refused(self):
        for name, changes in {
            "placement": {"placement": 1},
            "plan": {"spec": dataclasses.replace(SPEC, plan_digest="3" * 64)},
            "seed": {"spec": dataclasses.replace(SPEC, seed=1)},
            "run": {"run_id": OTHER_RUN},
            "model": {
                "spec": dataclasses.replace(
                    SPEC, own=canonical_line({**OWN, "configuration": {}})
                )
            },
        }.items():
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                self._read(self.data[0], **changes)
        for placement in (6, True, 0.0):
            with self.assertRaises(ValueError):
                self._read(self.data[0], placement)

    def test_changed_records_are_refused(self):
        base = json.loads(self.data[0])

        def refuse(name, change):
            document = copy.deepcopy(base)
            change(document)
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                self._read(canonical_line(document).encode())

        for seat, row in enumerate(base["choices"]):
            for name, value in row.items():
                # 率の分母だけは、ほかの値と矛盾しない範囲の変更を行からは見つけられない
                for other in (float(value), -1, 10**6):
                    refuse(
                        f"{seat} {name} {other}",
                        lambda d, s=seat, n=name, o=other: d["choices"][s].update(
                            {n: o}
                        ),
                    )
            for name in (
                *("decisions", "riichi", "chi_formed", "pon_formed"),
                *("calls_continuable", "calls_passed", "calls_chi", "calls_pon"),
            ):
                refuse(
                    f"{seat} {name} + 1",
                    lambda d, s=seat, n=name: d["choices"][s].update(
                        {n: d["choices"][s][n] + 1}
                    ),
                )

        def identity(document):
            for seat in document["hanchan"]["seats"]:
                if seat["policy_identity"] == OWN["identity"]:
                    seat["policy_identity"] = "another"

        refuse("a missing seat", lambda d: d["choices"].pop())
        refuse("the order of the seats", lambda d: d["choices"].reverse())
        refuse("a missing count", lambda d: d["choices"][0].pop("riichi"))
        refuse("a new count", lambda d: d["choices"][0].update(more=1))
        refuse("a missing fact", lambda d: d["event_facts"]["kyokus"].pop())
        refuse("the name of a participant", identity)
        refuse("a new field", lambda d: d.update(more=1))
        refuse("a new field of the run", lambda d: d["run"].update(more=1))
        refuse("the seed", lambda d: d.update(seed=False))
        refuse("the schema", lambda d: d.update(schema="v0"))
        for data in (self.data[0][:-1], b"", b"\xff", b" " + self.data[0]):
            with self.assertRaises(TeacherStop):
                self._read(data)

    # -- 実行 ---------------------------------------------------------------

    def test_the_participants_are_those_of_the_spec(self):
        class Another(CallingPolicy):
            participant = {**OWN, "configuration": {}}

        class Changing(CallingPolicy):
            def choose_action(self, decision):
                self.participant = {**OWN, "configuration": {}}
                return super().choose_action(decision)

        shared = CallingPolicy(random.Random(0), 0.5)
        for policy in (
            lambda i: Another(random.Random(i), 0.5),
            lambda i: Changing(random.Random(i), 0.5),
            lambda i: shared,
        ):
            with self.assertRaisesRegex(TeacherStop, "participant_mismatch"):
                play("mixed", 0, policy=policy)
        with self.assertRaisesRegex(TeacherStop, "environment_mismatch"):
            play("mixed", 0, measured={**MEASURED, "host": {}})

        def check():
            raise TeacherStop("time_limit")

        with self.assertRaisesRegex(TeacherStop, "time_limit"):
            play("mixed", 0, check=check)

    def test_a_seat_without_a_tile_to_discard_stops(self):
        """どちらのroleの席でも、2344mで1mをチーすれば止まる。記録は残らない。"""
        for placement in range(6):
            wall, steps, _ = without_yaku("2m 3m 4m 4m")
            left = [*steps, (_S, "chi 2m 3m")]

            def selector(seat, policy, left=left):
                def select(observation, options):
                    named = {label(option): option for option in options}
                    if left and left[0][0] is seat and left[0][1] in named:
                        return named[left.pop(0)[1]]
                    if "pass" in named:
                        return named["pass"]
                    return named[min(named, key=lambda x: (not x.endswith("drawn"), x))]

                return select

            def match(seed, rules, wall=wall):
                return SyntheticMatch(iter([wall]), seed=seed, rules=rules)

            with (
                self.subTest(placement=placement),
                mock.patch.object(block, "measure_environment", lambda path: MEASURED),
                mock.patch.object(stable_games, "MatchState", match),
                mock.patch.object(stable_games, "PolicySeatSelector", selector),
                self.assertRaisesRegex(TeacherStop, "no_legal_action") as caught,
            ):
                games = StableGames(
                    SPEC, lambda i: OwnPolicy(random.Random(i), 0.5), wheel_path=""
                )
                games.play(placement, RUN)
            self.assertEqual(left, [])
            self.assertEqual(caught.exception.context["placement"], placement)

    # -- 集計 ---------------------------------------------------------------

    def test_only_the_whole_plan_is_summarized(self):
        spec = self.second
        specs = [spec, SPEC]
        hanchans = {
            **{(0, p): (data, RUN) for p, data in self.data.items()},
            **{(1, p): (data, OTHER_RUN) for p, data in self.more.items()},
        }
        found = summarize(specs, hanchans)
        self.assertEqual(found["seeds"], [1, 0])
        for difference, seed in zip(found["differences_internal"], (1, 0), strict=True):
            points = Counter()
            for p in range(6):
                row = json.loads(hanchans[seed, p][0])["hanchan"]
                for seat, score in zip(row["seats"], row["final_score"], strict=True):
                    points[seat["role"]] += score["final_points"]
            self.assertEqual(difference, points["A"] - points["B"])
        for role in "AB":
            wanted = Counter()
            for data, _ in hanchans.values():
                document = json.loads(data)
                for seat, row in zip(
                    document["hanchan"]["seats"], document["choices"], strict=True
                ):
                    if seat["role"] == role:
                        wanted.update(row)
            self.assertEqual(found["choices"][role], dict(wanted))
        self.assertNotIn("classification", canonical_line(found))

        other = dataclasses.replace(spec, plan_digest="3" * 64)
        first = {key: item for key, item in hanchans.items() if key[0] == 0}
        replanned = dict(hanchans)
        for p in range(6):  # 別の計画の条件で、それだけなら正しい記録
            document = {**json.loads(hanchans[1, p][0]), "spec_digest": other.digest}
            replanned[1, p] = (canonical_line(document).encode(), OTHER_RUN)
            self._read(replanned[1, p][0], p, spec=other, run_id=OTHER_RUN)
        lost = {key: item for key, item in hanchans.items() if key != (0, 5)}
        for name, plan, given in (
            ("nothing", [], {}),
            ("a lost hanchan", specs, lost),
            ("an extra block", [SPEC], hanchans),
            ("a block twice", [SPEC, SPEC], first),
            ("blocks of two plans", [other, SPEC], replanned),
            ("another plan", [other, SPEC], hanchans),
            ("swapped", specs, {**hanchans, (0, 1): hanchans[0, 0]}),
        ):
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                summarize(plan, given)


@unittest.skipUnless(STANDARD, "the standard lisjong-engine is needed")
class CanContinueTest(unittest.TestCase):
    """鳴いた後に切れる牌が残るか。"""

    def _decision(self, left: str, called: str = "1m") -> DecisionContext:
        """役のない3つのポンをした南家が ``left`` の4枚を持ち、東家が ``called`` を切った所。"""
        scene = without_yaku(left, called)
        wall, steps, left_tiles = scene
        played = play_scene(wall, steps, RuleSet.default(), left_tiles=left_tiles)
        key = max((k for k in played.choices if k[0] == 1), key=lambda k: k[1])
        choice = played.choices[key]
        legal = sorted(choice.actions, key=repr)
        return DecisionContext(choice.input, (*legal, PassAction(LisjongSeat(1))))

    def test_the_two_hands_of_the_ticket(self):
        for left, expected in (("2m 3m 4m 4m", False), ("2m 3m 4m 5m", True)):
            decision = self._decision(left)
            calls = [x for x in decision.legal_actions if type(x) is ChiAction]
            with self.subTest(left=left):
                self.assertEqual([can_continue(decision, x) for x in calls], [expected])
                # 2344mは1mで和了の形だが、役がないので、ロンは合法手にない
                self.assertNotIn(RonAction, map(type, decision.legal_actions))

    def test_the_other_side_of_a_chi_stays_in_the_suit(self):
        """7p8p9pや1p2p3pの外側に、隣の種類の牌を数えない。"""
        for left, called in (("8p 9p 1s 1s", "7p"), ("1p 2p 9m 9m", "3p")):
            decision = self._decision(left, called)
            calls = [x for x in decision.legal_actions if type(x) is ChiAction]
            with self.subTest(left=left):
                self.assertEqual([can_continue(decision, x) for x in calls], [True])

    def test_other_actions_are_not_asked_about(self):
        decision = self._decision("2m 3m 4m 5m")
        with self.assertRaises(TypeError):
            can_continue(decision, decision.legal_actions[-1])
        chi = next(x for x in decision.legal_actions if type(x) is ChiAction)
        with self.assertRaisesRegex(ValueError, "not legal"):
            can_continue(self._decision("1p 2p 9m 9m", "3p"), chi)

    def test_every_call_of_a_hanchan(self):
        """全部のチーとポンを状態のコピーで実際に鳴き、切れる牌の有無を確かめる。

        切れる牌の残らないチーがある応答では、固定したStableがそれを選ばないことも確かめる。
        """
        rng = random.Random("stuck calls 2")  # 切れる牌の残らないチーが現れる山
        walls = (random_wall(rng, "calls", live=FULL_WALL) for _ in itertools.count())
        match = SyntheticMatch(walls, rules=RuleSet.default())
        seen, stable = Counter(), Counter()

        def selector(policy):
            def select(observation, options):
                found = build_decision(observation, options)
                context = found.context
                calls = [x for x in context.legal_actions if type(x) in CALLS]
                able = {x: can_continue(context, x) for x in calls}
                for action, one in able.items():
                    seen[type(action), one] += 1
                    wanted = _discards_after(match, observation, options, action)
                    self.assertIs(one, wanted)
                if False in able.values():
                    chosen = PlacementAwareSpeedCallPolicy().choose_action(context)
                    self.assertTrue(able.get(chosen, True))
                    stable[type(chosen)] += 1
                return found.mapping.resolve(policy.choose_action(context))

            return select

        run_hanchan(match, {s: selector(NeverWins(rng, 0.5)) for s in SEATS})
        self.assertGreater(seen[ChiAction, True], 100)
        self.assertGreater(seen[PonAction, True], 100)
        self.assertGreater(seen[ChiAction, False], 2)
        self.assertGreater(stable[PassAction], 0)

    def test_the_fixed_stable_passes_the_scenes_of_the_ticket(self):
        for left in ("2m 3m 4m 4m", "2m 3m 4m 5m"):
            chosen = PlacementAwareSpeedCallPolicy().choose_action(self._decision(left))
            with self.subTest(left=left):
                self.assertIs(type(chosen), PassAction)


def _discards_after(match, observation, options, action) -> bool:
    """engineの状態のコピーで、ほかの2席が見送り、この席だけが鳴いた後に、打牌が合法か。"""
    seat = observation.viewer_seat
    state = copy.deepcopy(match.active_round)
    wanted = build_action_mapping(observation, options).resolve(action)
    choices = {}
    for other in state.reacting_seats:
        projection = project_legal_actions(state.legal_actions(other), state)
        descriptor = (
            wanted
            if other is seat
            else next(x for x in projection.options if "Pass" in type(x).__name__)
        )
        choices[other] = projection.resolve(descriptor)
    state.resolve_reactions(choices, expected_revision=state.revision)
    try:
        return bool(project_legal_actions(state.legal_actions(seat), state).options)
    except ActionProjectionError:
        return False


class PossibleChoicesTest(unittest.TestCase):
    """件数の検査が、あり得る判断の並びから作れる件数だけを受理すること。"""

    NN = ("riichi_offered", "riichi_offered_to_nn")
    KINDS = (
        (),
        ("riichi",),  # 和了も合法だった立直
        ("riichi_offered",),
        ("riichi_offered", "riichi_declared", "riichi"),
        NN,
        (*NN, "riichi_declared", "riichi_declared_by_nn", "riichi"),
        ("calls_offered",),
        ("calls_offered", "calls_continuable", "calls_passed"),
        ("calls_offered", "chi_chosen"),  # 切れる牌の残らないチー。成立すれば止まる
        *(
            (*condition, f"{call}_chosen", *formed)
            for call in ("chi", "pon")
            for condition in (
                (),
                ("calls_offered", "calls_continuable", f"calls_{call}"),
            )
            for formed in ((), (f"{call}_formed",))
        ),
    )
    """1つの判断で1になる項目の、全部の組。"""

    def _row(self, *kinds):
        return Counter(x for kind in kinds for x in ("decisions", *kind))

    def test_exactly_the_possible_counts_are_accepted(self):
        def key(row):
            return tuple(row[name] for name in CHOICES)

        rows = {
            size: {
                key(self._row(*kinds))
                for kinds in itertools.combinations_with_replacement(self.KINDS, size)
            }
            for size in range(4)
        }
        possible = set().union(*rows.values())
        changed = set(possible)
        steps = [(i, d) for i in range(len(CHOICES)) for d in (-1, 1)]
        for row in rows[0] | rows[1] | rows[2]:
            for (i, one), (j, other) in itertools.combinations(steps, 2):
                for moves in (((i, one),), ((i, one), (j, other))):
                    values = list(row)
                    for index, step in moves:
                        values[index] += step
                    if min(values) >= 0:
                        changed.add(tuple(values))
        wrong = [
            row
            for row in changed
            if stable_games._possible(dict(zip(CHOICES, row, strict=True)))
            is not (row in possible)
        ]
        self.assertEqual(wrong, [])
        self.assertGreater(len(changed - possible), 1000)

    def test_the_examples_of_the_review(self):
        """100判断のうち、NNの条件での立直が1件。記録全体の検査で確かめる。"""
        row = dict.fromkeys(CHOICES, 0) | self._row(self.KINDS[5], *[()] * 99)
        empty = dict.fromkeys(CHOICES, 0)
        hanchan = {"selector_call_counts": [100, 0, 0, 0]}
        events = {"kyokus": [{"facts": [{"seat": 0, "type": "riichi_declared"}]}]}
        for changes, accepted in (
            ({}, True),
            ({"calls_offered": 99}, True),
            ({"calls_offered": 100}, False),
            ({"riichi_declared_by_nn": 0}, False),
            ({"riichi_declared_by_nn": 0, "riichi_offered_to_nn": 0}, True),
            ({"riichi_declared_by_nn": 0, "riichi_offered": 2}, True),
        ):
            choices = [{**row, **changes}, empty, empty, empty]
            with self.subTest(changes=changes):
                if accepted:
                    stable_games._require_choices(choices, hanchan, events)
                    continue
                with self.assertRaisesRegex(TeacherStop, "contradict"):
                    stable_games._require_choices(choices, hanchan, events)


class StableGameSpecTest(unittest.TestCase):
    def test_wrong_values_are_refused(self):
        def provenance(**changes):
            arena = MEASURED["arena"]
            found = {**arena["provenance"], **changes}
            changed = {**MEASURED, "arena": {**arena, "provenance": found}}
            return canonical_line(changed)

        stable = INCUMBENT.to_document()
        for changes in (
            {"seed": True},
            {"own": OWN},
            {"own": canonical_line({**OWN, "identity": INCUMBENT.policy_identity})},
            {"stable": stable},
            {"stable": json.dumps(stable, indent=1)},
            {"stable": canonical_line({**stable, "more": 1})},
            {"plan_digest": None},
            {"arena_revision": "0" * 40},
            {"environment": MEASURED},
            {"environment": provenance(lisjong_engine_revision="0" * 40)},
            {"environment": provenance(lisjong_revision="0" * 40)},
        ):
            with self.subTest(changes=changes), self.assertRaises(REFUSED):
                dataclasses.replace(SPEC, **changes)


if __name__ == "__main__":
    unittest.main()
