"""合成した対局の全判断を、復元した判断と照合する（lisbun/lisjong-project#155 票 v3 §6）。

乱数で作った山の対局と、ルール差の表の局面を合わせて、票が必ず含めると決めた場面がすべて出たことも確かめる。
Sは通常のCI、Aは専用のjob（miai-teacher-stage-a）で動く。
"""

import random
import unittest
from collections import Counter
from dataclasses import replace
from unittest.mock import patch

import test_miai_teacher_rule_table as table
from _miai_teacher_exceptions import Item, explain
from _miai_teacher_legal import scripted_wall
from _miai_teacher_positions import KNOWN, POOR, STYLES, label
from _miai_teacher_table_log import differences, restore
from _miai_teacher_whole_rounds import _KANS as KANS
from _miai_teacher_whole_rounds import (
    Report,
    _ron_names_the_tile,
    compare,
    must_win_here,
    play_rounds,
    play_wall,
    scenes,
)
from lisjong import policy_contract as lisjong
from lisjong_engine.round_result import AbortiveDrawReason

from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai

SEED, PARTS = 1, 4
FEW_LEFT = (("orphans", 14), ("missed", 21))
"""残り4・3・0枚で応答できる局の種。場面の有無だけで選び、照合の結果では選んでいない。"""
REQUIRED = (
    "the first turn",
    *("after a chi", "after a pon"),
    *("after a ankan", "after a kakan", "after a daiminkan"),
    "ron on an added kan",
    "two kans in a round",
    "four kans by two seats",
    *("after a new dora", "before a new dora"),
    *(f"a turn with {left} left" for left in (4, 3, 1, 0)),
    *(f"an answer with {left} left" for left in (4, 3, 1, 0)),
    "an answer to a riichi",
    *("riichi is possible", "riichi with a choice"),
    *("riichi: red or plain", "riichi: drawn or held"),
)
ITEMS = {
    "A": {Item.KOKUSHI_ON_A_CLOSED_KAN, Item.USED_UP_RIICHI},
    "S": set(Item) - {Item.KOKUSHI_ON_A_CLOSED_KAN},
}


NOT_ALIGNED = (
    "not restored",
    "game_not_restored",
    "GameUnsupportedReason.REPLAY_DECISION_ALIGNMENT_FAILED",
)


def robbed_fourth_kan() -> table.Scene:
    """東家が2つ、南家が1つ暗槓した後、南家が8mを加槓する。西家は5m・8m待ち（断么九）。"""
    hands = {
        table.E: "1m 1m 1m 3p 3p 3p 8m 7s 9s E W 9p 9s",
        table.S: "N N N 8m 8m 5p 9p 1p 1s 8s S 7s 2m",
        table.W: "2s 3s 4s 4s 5s 6s 6p 7p 8p 7m 2p 2p 9s",
        table.N: "3m 2m 1p 4p 7p 1s 7s E S W P 9m F",
    }
    steps = (
        *((table.E, "ankan 1m"), (table.E, "ankan 3p"), (table.E, "discard 8m")),
        *((table.S, "pon"), (table.S, "discard S"), (table.W, "discard 9s")),
        *((table.S, "ankan N"), (table.S, "kakan 8m")),
    )
    return table.Scene(scripted_wall(hands, "1m 6m C F N", dead="3p C 8m"), steps, 62)


def _follow(steps):
    """決めた手を順に選び、ほかはツモ切りと見送り。"""
    left = list(steps)

    def choose(seat, _observation, options):
        named = {label(option): option for option in options}
        if left and left[0][0] is seat and left[0][1] in named:
            return named[left.pop(0)[1]]
        if "pass" in named:
            return named["pass"]
        return named[min(named, key=lambda x: (not x.endswith("drawn"), x))]

    return choose


def _random_rounds():
    jobs = [(style, None, part) for style in STYLES for part in range(PARTS)]
    for style, scores, part in [*jobs, ("riichi", POOR, 0)]:
        rng = random.Random(f"{SEED} {style} {scores is not None} {part}")
        found, _ = play_rounds(
            rng, style, table.rules(), table.ENGINE, rounds=1, scores=scores
        )
        yield from found
    for style, part in FEW_LEFT:
        rng = random.Random(f"last {style} {part}")
        yield from play_rounds(rng, style, table.rules(), table.ENGINE, rounds=1)[0]


def _scripted_rounds():
    for name in (*table.ROWS, *table.SAME):
        yield table.rounds(name)[0]
    last = table.known(KNOWN["last discard"][0])
    for scene in (last, robbed_fourth_kan()):
        yield play_wall(scene.wall, _follow(scene.steps), table.rules(), table.ENGINE)
    yield table.play(table.fourth_kan_by_two_seats())


class WholeRoundsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.random = list(_random_rounds())
        cls.scripted = list(_scripted_rounds())
        reports = [compare(table.ENGINE, x) for x in (*cls.random, *cls.scripted)]
        cls.report = sum(reports, Report())

    def test_every_difference_is_in_the_table(self):
        self.assertEqual([p[:-1] for p in self.report.problems], [])
        self.assertEqual(self.report.rounds, len(self.random) + len(self.scripted))
        self.assertGreater(self.report.decisions, 1_500)

    def test_every_required_scene_was_compared(self):
        missing = [name for name in REQUIRED if not self.report.scenes[name]]
        self.assertEqual(missing, [])
        self.assertEqual(set(self.report.items), ITEMS[table.ENGINE])
        self.assertGreater(self.report.added_kan, 0)

    def _problems(self, played) -> Counter:
        return Counter(p[0] for p in compare(table.ENGINE, played).problems)

    def test_a_changed_round_is_refused(self):
        """判断の欠け・重複・ずれと、手や入力の過不足。どれも、1つ変えただけで止まる。"""
        played = next(
            x
            for x in self.random
            if len(x.choices) > 30 and not compare(table.ENGINE, x).items
        )
        self.assertEqual(self._problems(played), Counter())
        keys = [k for k, c in sorted(played.choices.items()) if c.actions]
        key, other = keys[3], keys[7]
        choice = played.choices[key]
        some = next(iter(choice.actions))
        extra = lisjong.RiichiAction(lisjong.Seat(key[0]))
        own, seen = choice.input.own_hand, choice.input.round
        hand = replace(own, concealed_tiles=own.concealed_tiles[1:])
        early = replace(
            seen, live_wall_tiles_remaining=seen.live_wall_tiles_remaining + 14
        )
        without = {k: v for k, v in played.choices.items() if k != key}
        after = (key[0], key[1] + 1)
        changed = {
            "a missing decision": without,
            "a decision twice": {**played.choices, after: choice},
            "a shifted decision": {**without, after: choice},
            "two decisions swapped": {
                **without,
                key: played.choices[other],
                other: choice,
            },
            "a missing action": {
                **without,
                key: replace(choice, actions=choice.actions - {some}),
            },
            "one more or one less riichi": {
                **without,
                key: replace(choice, actions=choice.actions ^ {extra}),
            },
            "a missing tile": {
                **without,
                key: replace(choice, input=replace(choice.input, own_hand=hand)),
            },
            "the wall counted twice": {
                **without,
                key: replace(choice, input=replace(choice.input, round=early)),
            },
        }
        for name, choices in changed.items():
            with self.subTest(name=name):
                self.assertTrue(self._problems(replace(played, choices=choices)))

    def test_a_round_that_cannot_be_restored_is_refused(self):
        played = self.random[0]
        draw = next(i for i, e in enumerate(played.events) if e["type"] == "tsumo")
        events = (*played.events[:draw], *played.events[draw + 1 :])
        problems = self._problems(replace(played, events=events))
        self.assertEqual(problems, Counter({"not restored": 1}))

    def test_a_ron_names_the_very_tile(self):
        """両側が同じ間違いをしても見つかるように、ロンの牌は赤の区別までイベントと比べる。"""
        five, red = tile_from_mjai("5p"), tile_from_mjai("5pr")
        choice = next(iter(self.random[0].choices.values()))
        for thrown, named, expected in (
            ("5p", five, True),
            ("5pr", red, True),
            ("5p", red, False),
            ("5pr", five, False),
            ("4p", five, False),
        ):
            for kind in ("dahai", "kakan"):
                with self.subTest(thrown=thrown, named=named, kind=kind):
                    ron = lisjong.RonAction(lisjong.Seat(1), lisjong.Seat(0), named)
                    event = {"type": kind, "actor": 0, "pai": thrown}
                    won = replace(choice, actions=frozenset({ron}))
                    self.assertIs(_ron_names_the_tile(event, won), expected)


class UsedUpDeclarationTest(unittest.TestCase):
    """使い切りの立直を選んだ後の、宣言牌を切る判断。項目7の続きとして認める範囲。"""

    @classmethod
    def setUpClass(cls):
        scene = table.riichi_on_a_used_up_wait("5p")
        steps = (*scene.steps, (table.E, "riichi"), (table.E, "discard 3p"))
        cls.played = table.play(replace(scene, steps=steps, left=scene.left - 1))
        cls.restored = restore(cls.played.events)
        cls.turn, cls.declared = differences(cls.played, cls.restored)

    def _explain(self, *, played=None, restored=None, found=None):
        return explain(
            table.ENGINE,
            played or self.played,
            restored or self.restored,
            found or self.declared,
        )

    def _changed(self, side, key, **values):
        choice = replace(side.choices[key], **values)
        return replace(side, choices={**side.choices, key: choice})

    def test_the_same_extra_tiles_are_item_7(self):
        self.assertEqual(self.played.events[self.declared.key[1]]["type"], "reach")
        self.assertEqual(self.declared.key, (0, self.turn.key[1] + 1))
        self.assertEqual(
            self.declared.only_restored, self.turn.declarations_only_restored
        )
        self.assertEqual(self._explain(), {Item.USED_UP_RIICHI})
        report = compare(table.ENGINE, self.played)
        self.assertEqual(report.problems, [])
        self.assertEqual(report.items, {Item.USED_UP_RIICHI: 2})

    def test_anything_else_is_refused(self):
        played, restored = self.played, self.restored
        turn, key = self.turn.key, self.declared.key
        extra = self.turn.declarations_only_restored
        [good] = played.choices[key].actions
        some = next(iter(extra))
        ours, theirs = played.choices, restored.choices
        riichi = next(a for a in ours[turn].actions if type(a) is lisjong.RiichiAction)

        def event(index, **values):
            events = list(played.events)
            events[index] = {**events[index], **values}
            return replace(played, events=tuple(events))

        cases = {
            "another seat": {"played": event(key[1], actor=1)},
            "another seat drew": {"played": event(turn[1], actor=1)},
            "another seat discarded": {"played": event(key[1] + 1, actor=1)},
            "a used-up tile was thrown": {"played": event(key[1] + 1, pai="5p")},
            "thrown as drawn": {"played": event(key[1] + 1, tsumogiri=True)},
            "one extra tile only": {
                "found": replace(self.declared, only_restored=frozenset({some}))
            },
            "an extra tile on the engine": {
                "found": replace(self.declared, only_engine=frozenset({some}))
            },
            "declarations again": {
                "found": replace(self.declared, declarations_only_restored=extra)
            },
            "no difference before": {
                "played": self._changed(
                    played, turn, declarations=theirs[turn].declarations
                )
            },
            "no riichi on the engine before": {
                "played": self._changed(
                    played,
                    turn,
                    actions=ours[turn].actions - {riichi},
                    declarations=frozenset(),
                )
            },
            "a good tile lost by the engine": {
                "played": self._changed(played, key, actions=frozenset())
            },
            "a good tile lost by the restoration": {
                "restored": self._changed(restored, key, actions=extra)
            },
            # 余分な集合は同じまま、両側から同じ有効な牌が落ちる
            "a good tile lost by both": {
                "played": self._changed(played, key, actions=frozenset()),
                "restored": self._changed(restored, key, actions=extra),
            },
        }
        other = next(
            a
            for a in theirs[turn].actions
            if type(a) is lisjong.DiscardAction and a not in theirs[key].actions
        )
        for name, change in {
            # 両側に同じ変化があるので、2つの判断の違いだけでは分からない
            "a wrong tile on both": lambda c, at: (
                {"actions": c.actions | {other}} if at == key else {}
            ),
            "declarations on both": lambda c, at: (
                {"declarations": frozenset({good})} if at == key else {}
            ),
            "no riichi on both": lambda c, at: (
                {"actions": c.actions - {riichi}} if at == turn else {}
            ),
        }.items():
            sides = [played, restored]
            for number, side in enumerate(sides):
                for at in (turn, key):
                    side = self._changed(side, at, **change(side.choices[at], at))
                sides[number] = side
            cases[name] = {"played": sides[0], "restored": sides[1]}
        # 直前の判断の違いが、項目7として過不足のある時
        part = self._changed(
            played, turn, declarations=ours[turn].declarations | {some}
        )
        cases["the difference before is not item 7"] = {
            "played": self._changed(part, key, actions=ours[key].actions | {some}),
            "found": replace(self.declared, only_restored=extra - {some}),
        }
        for name, changed in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(self._explain(**changed))
        self.assertIn(good, theirs[key].actions)
        after = (0, key[1] + 1)
        moved = [
            replace(side, choices={**side.choices, after: side.choices[key]})
            for side in (played, restored)
        ]
        shifted = replace(self.declared, key=after)
        self.assertIsNone(
            self._explain(played=moved[0], restored=moved[1], found=shifted)
        )

    def test_tiles_lost_by_both_sides_are_found_without_a_difference(self):
        """違いのない立直でも、両側から同じ宣言牌が落ちれば止まる。"""
        key = self.declared.key
        same = self._changed(
            self.restored, key, actions=self.played.choices[key].actions
        )
        with patch("_miai_teacher_whole_rounds.restore", return_value=same):
            report = compare(table.ENGINE, self.played)
        self.assertEqual([p[:2] for p in report.problems], [("declaration", key)])


class LastRonTest(unittest.TestCase):
    """見送ると復元できなくなるロン。合成の対局では必ず選び、見送った局は止まる。"""

    @staticmethod
    def _play(scene, **options):
        return play_wall(
            scene.wall, _follow(scene.steps), table.rules(), table.ENGINE, **options
        )

    def test_a_fourth_added_kan_is_always_won(self):
        played = self._play(robbed_fourth_kan())
        kan = len(played.events) - 4
        self.assertEqual(played.events[kan]["type"], "kakan")
        self.assertEqual(played.events[kan + 1]["type"], "hora")
        for side in (played, restore(played.events)):
            [ron] = side.choices[2, kan].actions
            self.assertEqual(
                ron,
                lisjong.RonAction(
                    lisjong.Seat(2), lisjong.Seat(1), tile_from_mjai("8m")
                ),
            )
        report = compare(table.ENGINE, played)
        self.assertEqual((report.problems, report.branches), ([], []))
        # 槍槓で終わった局は、槓のイベントが4つあっても、四槓散了ではない
        self.assertEqual(sum(e["type"] in KANS for e in played.events), 4)
        name = "four kans by two seats"
        self.assertFalse(report.scenes[name])
        drawn = table.play(table.fourth_kan_by_two_seats())
        self.assertEqual(scenes(drawn)[name], 1)
        self.assertFalse(scenes(replace(drawn, result=None))[name])
        self.assertFalse(scenes(replace(played, result=drawn.result))[name])

    def test_a_passed_fourth_added_kan_is_refused(self):
        played = self._play(robbed_fourth_kan(), must_win=False)
        self.assertIs(played.result.reason, AbortiveDrawReason.FOUR_KANS)
        [problem] = compare(table.ENGINE, played).problems
        self.assertEqual(problem[:3], NOT_ALIGNED)

    def test_the_last_discard(self):
        """項目3。Aは最初からロンする。Sにはロンがないので、比較用の分岐で比べる。"""
        scene = table.known(KNOWN["last discard"][0])
        played = self._play(scene)
        report = compare(table.ENGINE, played)
        self.assertEqual(report.problems, [])
        if table.STAGE_A:
            self.assertEqual(played.events[-3]["type"], "hora")
            self.assertEqual(report.branches, [])
            passed = compare("A", self._play(scene, must_win=False))
            self.assertEqual([p[:3] for p in passed.problems], [NOT_ALIGNED])
            self.assertEqual(passed.branches, [])
        else:
            [(original, branch, items)] = report.branches
            self.assertIs(original, played)
            self.assertEqual(played.events[-3]["type"], "ryukyoku")
            self.assertEqual(branch.events[-3]["type"], "hora")
            self.assertEqual(branch.events[-3]["actor"], 1)
            self.assertEqual(items, {Item.LAST_DISCARD_AFTER_A_KAN})

    def test_another_failure_is_never_hidden_by_a_ron(self):
        """元の失敗が所定のものでなければ、ロンに替えれば復元できる局でも止まる。"""
        played = self._play(table.known(KNOWN["last discard"][0]), must_win=False)

        for reason, detail in (
            ("event_stream_mismatch", ""),
            ("game_not_restored", "GameUnsupportedReason.SOMETHING_ELSE"),
        ):

            def broken(events, reason=reason, detail=detail):
                if events == played.events:
                    raise TeacherStop(reason, detail)
                return restore(events)

            with (
                self.subTest(reason=reason),
                patch("_miai_teacher_whole_rounds.restore", broken),
            ):
                report = compare(table.ENGINE, played)
                self.assertEqual(
                    [p[:3] for p in report.problems], [("not restored", reason, detail)]
                )
                self.assertEqual(report.branches, [])

    def test_a_ron_without_an_explanation_is_no_branch(self):
        """ロンに替えて復元できても、項目3・5で説明できなければ使わない。"""
        played = self._play(table.known(KNOWN["last discard"][0]), must_win=False)
        for why in (None, frozenset({Item.YAKULESS_WAIT_PASSED})):
            with patch("_miai_teacher_whole_rounds.explain", return_value=why):
                [problem] = compare(table.ENGINE, played).problems
            self.assertEqual(problem[:3], NOT_ALIGNED)

    def test_where_a_ron_must_be_taken(self):
        def kans(*by, last="kakan"):
            types = ["ankan"] * (len(by) - 1) + [last]
            return [{"type": t, "actor": a} for t, a in zip(types, by, strict=True)]

        thrown = [{"type": "dahai", "actor": 0}]
        for events, left, expected in (
            (kans(0, 0, 1, 1), 40, True),
            (kans(0, 1, 1, 1), 40, True),
            (kans(1, 1, 1, 1), 40, False),
            (kans(0, 0, 1), 40, False),
            (kans(0, 0, 1, 1, last="ankan"), 40, False),
            ([*kans(0, 0, 1, 1), *thrown], 1, False),
            (thrown, 0, True),
            (thrown, 1, False),
        ):
            with self.subTest(events=events, left=left):
                self.assertIs(must_win_here(events, left), expected)


if __name__ == "__main__":
    unittest.main()
