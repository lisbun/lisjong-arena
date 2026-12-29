"""合成した対局の全判断を、復元した判断と照合する（lisbun/lisjong-project#155 票 v3 §6）。

乱数で作った山の対局と、ルール差の表の局面を合わせて、票が必ず含めると決めた場面がすべて出たことも確かめる。
Sは通常のCI、Aは専用のjob（miai-teacher-stage-a）で動く。
"""

import random
import unittest
from collections import Counter
from dataclasses import replace

import test_miai_teacher_rule_table as table
from _miai_teacher_exceptions import Item, explain
from _miai_teacher_positions import KNOWN, POOR, STYLES
from _miai_teacher_table_log import differences, restore
from _miai_teacher_whole_rounds import (
    Report,
    _ron_names_the_tile,
    compare,
    play_rounds,
)
from lisjong import policy_contract as lisjong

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
    yield table.play(table.known(KNOWN["last discard"][0]))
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

    def test_the_declaration_after_a_used_up_riichi_is_not_in_the_table_yet(self):
        """立直を選んだ後の、宣言牌を切る判断。項目7と同じ余分な牌が、Rだけに出る。

        ``explain`` は立直を選ぶ判断しか認めていない。扱いが決まるまでは、照合を止める。
        """
        scene = table.riichi_on_a_used_up_wait("5p")
        steps = (*scene.steps, (table.E, "riichi"), (table.E, "discard 3p"))
        played = table.play(replace(scene, steps=steps, left=scene.left - 1))
        restored = restore(played.events)
        turn, declared = differences(played, restored)
        self.assertEqual(played.events[declared.key[1]]["type"], "reach")
        self.assertEqual(declared.key, (turn.key[0], turn.key[1] + 1))
        self.assertEqual(
            explain(table.ENGINE, played, restored, turn), {Item.USED_UP_RIICHI}
        )
        self.assertFalse(declared.only_engine)
        self.assertEqual(declared.only_restored, turn.declarations_only_restored)
        self.assertIsNone(explain(table.ENGINE, played, restored, declared))
        self.assertEqual(self._problems(played), Counter({"actions": 1}))


if __name__ == "__main__":
    unittest.main()
