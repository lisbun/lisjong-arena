"""牌譜の各判断で教師の答えを集め、検査する経路（#654 段階B）。合成の牌譜と偽の教師だけを使う。"""

import json
import math
import random
import unittest
from collections import Counter
from unittest import mock

from _miai_teacher_log_fixtures import (
    MODE,
    FakeLogTeacher,
    candidates,
    encode,
    environment_waits,
    kan_log,
    play,
    riichi_log,
    script_of,
)
from _riichilab_source_pilot_fixtures import (
    END_EVENTS,
    NEUTRAL_1,
    NEUTRAL_2,
    NEUTRAL_3,
    RYUKYOKU,
    ankan,
    dahai,
    none,
    start_game,
    start_kyoku,
    tsumo,
)
from lisjong.action_vocabulary import decode_action, encode_action
from lisjong.policy_contract import (
    DiscardAction,
    MeldKind,
    PublicMeld,
    RiichiAction,
    Seat,
)

from lisjong_arena.miai_teacher import log_answers
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.log_answers import (
    Situation,
    analyzing,
    ask_seat,
    prepare_game,
    require_recorded,
)
from lisjong_arena.miai_teacher.log_stream import SeatTable, seat_lines
from lisjong_arena.miai_teacher.riichi_waits import living_declarations, shape_waits
from lisjong_arena.miai_teacher.seat import require_same_replies
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai
from lisjong_arena.riichilab_source_pilot import materialization

LIMITS = {"start_seconds": 1.0, "reply_seconds": 1.0}


def ask(script, **options):
    return ask_seat(script, FakeLogTeacher(script, **options), **LIMITS)


def tile_first(*wanted):
    """手番ごとに、``(種類, 牌, ツモ切り)`` の手を先頭に並べる。"""
    turns = iter(wanted)

    def order(_step, found):
        kind, tile, tsumogiri = next(turns)

        def first(action):
            return (action["type"], action.get("pai"), action.get("tsumogiri")) != (
                kind,
                tile,
                tsumogiri,
            )

        found.sort(key=first)
        assert not first(found[0]), found
        return found

    return order


class WholeGameTest(unittest.TestCase):
    """RiichiEnvで打った半荘を、牌譜とは別の手を選ぶ教師に最後まで聞く。"""

    @classmethod
    def setUpClass(cls):
        cls.events = play(3)
        cls.game = prepare_game(
            cls.events, game_id="g", bot_ids=(1, 2, 3, 4), game_mode=MODE
        )

    def test_the_game_covers_what_the_real_logs_have(self):
        kinds = {event["type"] for event in self.events}
        self.assertLessEqual({"chi", "pon", "reach", "hora", "dora"}, kinds)
        self.assertTrue(kinds & {"ankan", "kakan", "daiminkan"})

    def test_every_choice_gets_one_checked_answer(self):
        for script in self.game.seats:
            found = ask(script)
            choices = [s for s in script.steps if s.situation is Situation.CHOICE]
            self.assertEqual(len(found.answers), len(choices))
            for step, answer in zip(choices, found.answers, strict=True):
                legal = step.decision.decision.legal_actions
                self.assertEqual(tuple(a for a, _ in answer.probabilities), legal)
                self.assertAlmostEqual(math.fsum(p for _, p in answer.probabilities), 1)
                self.assertIn(answer.chosen, legal)
                riichi = dict(answer.probabilities).get(RiichiAction(legal[0].actor), 0)
                self.assertAlmostEqual(
                    math.fsum(p for _, p in answer.declarations), riichi
                )

    def test_every_restored_decision_is_placed_once(self):
        decided = sum(
            step.decision is not None
            for script in self.game.seats
            for step in script.steps
        )
        result = self.game.materialization
        self.assertEqual(decided, len(result.rows) + result.forced_rows)

    def test_the_answers_leave_the_log(self):
        """教師の手が牌譜と違う判断が実際にあり、それでも最後まで進む。"""
        script = self.game.seats[0]
        steps = [s for s in script.steps if s.situation is Situation.CHOICE]
        pairs = zip(steps, ask(script).answers, strict=True)
        self.assertTrue(any(a.chosen != s.decision.teacher_action for s, a in pairs))

    def test_the_record_can_be_read_without_features_or_labels(self):
        found = ask(self.game.seats[1])
        record = found.to_document(game_id="g", teacher="d" * 64)
        self.assertEqual(json.loads(json.dumps(record)), record)
        self.assertEqual(
            set(record["answers"][0]),
            {
                "chosen",
                "declarations",
                "line",
                "prefix_event_index",
                "probabilities",
                "round_ordinal",
                "supplied",
            },
        )
        for item, answer in zip(record["answers"], found.answers, strict=True):
            actor = answer.chosen.actor
            read = [(decode_action(i, actor), p) for i, p in item["probabilities"]]
            self.assertEqual(read, [tuple(x) for x in answer.probabilities])
            self.assertEqual(decode_action(item["chosen"], actor), answer.chosen)

    def test_the_same_lines_must_get_the_same_bytes_again(self):
        script = self.game.seats[2]
        found = ask(script)
        again = FakeLogTeacher(script)
        require_same_replies(again, found.transcript, **LIMITS)
        other = FakeLogTeacher(script, order=lambda _step, listed: listed)
        with self.assertRaisesRegex(TeacherStop, "nondeterministic_reply"):
            require_same_replies(other, found.transcript, **LIMITS)

    def test_the_run_can_be_cancelled_between_lines(self):
        calls = mock.Mock(side_effect=[None, None, TeacherStop("time_limit")])
        script = self.game.seats[0]
        with self.assertRaisesRegex(TeacherStop, "time_limit"):
            ask_seat(script, FakeLogTeacher(script), **LIMITS, check=calls)


class VisibleLinesTest(unittest.TestCase):
    def test_nothing_hidden_or_private_reaches_the_lines(self):
        log = riichi_log("5p", "5pr", ("5p", False, True))
        plain = [line.text for line in seat_lines(log, 1)]
        log[0] |= {"game_uuid": "u", "names": ["a", "b", "c", "d"]}
        log[1] |= {"bot_ids": [1, 2, 3, 4]}
        log[-3] = RYUKYOKU | {"tehais": [["1m"]], "scores": [1, 2, 3, 4]}
        log.insert(-3, none(2))
        self.assertEqual([line.text for line in seat_lines(log, 1)], plain)
        text = "".join(plain)
        for secret in ("game_uuid", "names", "bot", "delta", "ryukyoku", "none", "ura"):
            self.assertNotIn(secret, text)
        start = json.loads(plain[1])
        self.assertEqual(start["tehais"][1], NEUTRAL_1)
        for seat in (0, 2, 3):
            self.assertEqual(start["tehais"][seat], ["?"] * 13)
        for line in map(json.loads, plain):
            if line["type"] == "tsumo":
                self.assertEqual(line["pai"] == "?", line["actor"] != 1)

    def test_unknown_or_broken_events_stop(self):
        log = riichi_log("5p", "5pr", ("5p", False, False))
        broken = {
            "unknown": log[:2] + [{"type": "peek", "actor": 0}] + log[2:],
            "missing field": log[:2] + [{"type": "tsumo", "actor": 0}] + log[3:],
            "two stakes": [log[0], log[1] | {"kyoutaku": 0}, *log[2:]],
            "unfinished": log[:-1],
            "two games": log + log,
        }
        for name, events in broken.items():
            with (
                self.subTest(name),
                self.assertRaisesRegex(TeacherStop, "event_stream_mismatch"),
            ):
                seat_lines(events, 0)

    def test_every_part_of_the_table_is_compared(self):
        """渡す行の1か所だけを変えると、その席の判断との比較で止まる。"""
        script = script_of(
            riichi_log("5p", "5pr", ("5p", False, True), ("N", True, False)), 1
        )
        decided = [n for n, step in enumerate(script.steps) if step.decision]
        last = decided[-1]
        lines = [json.loads(step.line.text) for step in script.steps[: last + 1]]
        kinds = [line["type"] for line in lines]
        observed = script.steps[last].decision.decision.input

        def compare(events):
            table = SeatTable(1)
            for event in events:
                table.apply(json.dumps(event))
            table.require_same(observed)

        compare(lines)
        own_draw = next(
            n for n, x in enumerate(lines) if x["type"] == "tsumo" and x["actor"] == 1
        )
        dahai_at = kinds.index("dahai")
        changes = {
            "wind": (1, {"bakaze": "S"}),
            "hand number": (1, {"kyoku": 2}),
            "honba": (1, {"honba": 1}),
            "kyotaku": (1, {"kyotaku": 1}),
            "scores": (1, {"scores": [25000, 24000, 26000, 25000]}),
            "dora": (1, {"dora_marker": "8p"}),
            "hand": (1, {"tehais": [["?"] * 13, NEUTRAL_2, *[["?"] * 13] * 2]}),
            "draw": (own_draw, {"pai": "2m"}),
            "river tile": (dahai_at, {"pai": "4p"}),
            "river tsumogiri": (dahai_at, {"tsumogiri": True}),
        }
        for name, (index, change) in changes.items():
            with self.subTest(name), self.assertRaises(TeacherStop):
                compare([*lines[:index], lines[index] | change, *lines[index + 1 :]])
        for kind in ("reach", "reach_accepted", "tsumo", "dahai"):
            index = kinds.index(kind)
            with self.subTest(f"without {kind}"), self.assertRaises(TeacherStop):
                compare(lines[:index] + lines[index + 1 :])


class RiichiTest(unittest.TestCase):
    """宣言の行の4通りと、宣言牌の並べ方。局面はRiichiEnvで復元する。"""

    def test_declarations_tell_red_and_drawn_tiles_apart(self):
        for held, drawn in (("5p", "5pr"), ("5pr", "5p"), ("5p", "5p")):
            script = script_of(riichi_log(held, drawn, (held, False, False)))
            step = next(s for s in script.steps if s.declarations)
            found = {
                (a["pai"], a["tsumogiri"])
                for a in candidates(step)
                if a["type"] == "reach_dahai"
            }
            with self.subTest(held=held, drawn=drawn):
                self.assertEqual(found, {("4p", False), (held, False), (drawn, True)})

    def test_declarations_do_not_depend_on_the_rest_of_the_log(self):
        first = [
            next(s for s in script_of(log).steps if s.declarations).declarations
            for log in (
                riichi_log("5p", "5pr", ("5p", False, True)),
                riichi_log("5p", "5pr", ("4p", False, True)),
                riichi_log("5p", "5pr", ("1m", False, False)),
            )
        ]
        self.assertEqual(first[0], first[1])
        self.assertEqual(first[0], first[2])

    def test_both_declare_even_with_another_tile(self):
        script = script_of(riichi_log("5p", "5pr", ("4p", False, True)))
        found = ask(script, order=tile_first(("reach_dahai", "5pr", True)))
        self.assertEqual([type(a.chosen) for a in found.answers], [RiichiAction])

    def test_only_the_log_declares(self):
        script = script_of(riichi_log("5p", "5pr", ("4p", False, True)))
        found = ask(script, order=tile_first(("dahai", "5pr", True)))
        self.assertEqual([type(a.chosen) for a in found.answers], [DiscardAction])

    def test_only_the_teacher_declares_and_then_declares_another_tile(self):
        """前に覚えた宣言牌が残らず、次に選んだ宣言牌を返す。"""
        script = script_of(
            riichi_log("5p", "5pr", ("9m", False, False), ("N", True, False))
        )
        self.assertNotIn(Situation.OWN_REACH, {s.situation for s in script.steps})
        log = riichi_log("5p", "5pr", ("5p", False, False), ("N", True, True))
        script = script_of(log)
        turns = [s for s in script.steps if s.declarations]
        self.assertEqual(len(turns), 2)
        order = tile_first(("reach_dahai", "4p", False), ("reach_dahai", "N", True))
        found = ask(script, order=order)
        self.assertEqual([type(a.chosen) for a in found.answers], [RiichiAction] * 2)

        def stale(step, answer):
            if step.situation is Situation.OWN_REACH:
                answer["reply"] = answer["reply"] | {"pai": "4p", "tsumogiri": False}

        order = tile_first(("reach_dahai", "4p", False), ("reach_dahai", "N", True))
        with self.assertRaisesRegex(TeacherStop, "reply_mismatch"):
            ask(script, order=order, change=stale)

    def test_a_dora_before_the_declaration_does_not_clear_the_tile(self):
        """手番と宣言の間に、ドラの公開が入る並び。牌譜から作る側も通す。"""
        log = riichi_log("5p", "5pr", ("4p", False, True))
        at = next(n for n, e in enumerate(log) if e["type"] == "reach")
        log.insert(at, {"type": "dora", "dora_marker": "8s"})
        script = script_of(log)
        turn = next(n for n, s in enumerate(script.steps) if s.declarations)
        self.assertEqual(
            [s.situation for s in script.steps[turn : turn + 3]],
            [Situation.CHOICE, Situation.SILENT, Situation.OWN_REACH],
        )
        self.assertEqual(script.steps[turn + 1].declarations, ())
        found = ask(script, order=tile_first(("reach_dahai", "5pr", True)))
        self.assertEqual([type(a.chosen) for a in found.answers], [RiichiAction])

        def wrong(step, answer):
            if step.situation is Situation.OWN_REACH:
                answer["reply"] = answer["reply"] | {"pai": "4p", "tsumogiri": False}

        with self.assertRaisesRegex(TeacherStop, "reply_mismatch"):
            order = tile_first(("reach_dahai", "5pr", True))
            ask(script, order=order, change=wrong)

    def test_a_wrong_set_of_tiles_stops_with_and_without_a_dora_between(self):
        real = log_answers.legal_declarations

        def short(*args, **options):
            return real(*args, **options)[1:]

        for dora in (False, True):
            log = riichi_log("5p", "5pr", ("4p", False, True))
            at = next(n for n, e in enumerate(log) if e["type"] == "reach")
            if dora:
                log.insert(at, {"type": "dora", "dora_marker": "8s"})
            with (
                self.subTest(dora=dora),
                mock.patch.object(log_answers, "legal_declarations", short),
                self.assertRaisesRegex(TeacherStop, "declaration_mismatch"),
            ):
                script_of(log)

    def test_nobody_declares(self):
        script = script_of(riichi_log("5p", "5pr", ("5pr", True, False)))
        found = ask(script, order=tile_first(("dahai", "1m", False)))
        self.assertEqual(len(found.answers), 1)

    def test_wrong_answers_after_the_declaration_stop(self):
        declared = ("reach_dahai", "5pr", True)
        kept = ("dahai", "5pr", True)
        reply = {"type": "dahai", "actor": 0, "pai": "5pr", "tsumogiri": True}
        listed = {"action_id": 1, "label": "", "logit": 0, "mjai": reply, "prob": 1}
        cases = {
            "another tile": (declared, {"reply": reply | {"pai": "5p"}}),
            "tedashi of it": (declared, {"reply": reply | {"tsumogiri": False}}),
            "no answer": (declared, {"acted": False, "reply": None}),
            "the id of a discard": (declared, {"chosen_action": 7}),
            "a list": (declared, {"top_k": [listed]}),
            "a tile never chosen": (kept, {"acted": True, "reply": reply}),
            "only a list": (kept, {"top_k": [listed]}),
        }
        script = script_of(riichi_log("5p", "5pr", ("4p", False, True)))
        for name, (first, wrong) in cases.items():

            def change(step, answer, wrong=wrong):
                if step.situation is Situation.OWN_REACH:
                    answer.update(wrong)

            with self.subTest(name), self.assertRaises(TeacherStop) as caught:
                ask(script, order=tile_first(first), change=change)
            self.assertEqual(caught.exception.context["situation"], "own_reach")


def tiles_of(names: str) -> tuple:
    return tuple(map(tile_from_mjai, names.split()))


def ankan_of(names: str) -> PublicMeld:
    return PublicMeld(MeldKind.ANKAN, tiles_of(names), None, None)


class LivingDeclarationsTest(unittest.TestCase):
    """待ちの残る宣言牌の計算。"""

    def living(self, hand: str, declared: str, *kans: str) -> set[str]:
        tiles = tiles_of(hand)
        found = living_declarations(
            tiles,
            tuple(map(ankan_of, kans)),
            [
                DiscardAction(Seat(0), t, False)
                for t in dict.fromkeys(tiles_of(declared))
            ],
        )
        return {encode(action)["pai"] for action in found}

    def test_only_the_own_hand_and_kans_use_a_wait_up(self):
        base = "1m 2m 3m 7m 8m 9m E E "
        cases = {
            "4p in the kan": (base + "3p 5p N", "N", ["4p 4p 4p 4p"], set()),
            "a red five": (base + "4p 6p N", "N", ["5pr 5p 5p 5p"], set()),
            "one of two waits": (base + "4p 5p N", "N", ["3p 3p 3p 3p"], {"N"}),
            "another kan": (base + "3p 5p N", "N", ["S S S S"], {"N"}),
            "one of two tiles": (
                base + "3p 5p 6p",
                "3p 6p",
                ["4p 4p 4p 4p"],
                {"3p"},
            ),
            # 切る牌は数えない：4pを切れば手に残るのは3枚
            "the thrown copy": (
                "1m 1m 1m 1m 2m 3m 7m 8m 9m E E E N N",
                "1m",
                [],
                {"1m"},
            ),
            # 手の内と暗槓の合計：7m単騎に見えて、7mは手の内で4枚
            "hand alone": (
                "7m 7m 7m 7m 1p 2p 3p 4p 5p 6p 7p 8p 9p N",
                "N 7m",
                [],
                {"7m"},
            ),
        }
        for name, (hand, declared, kans, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.living(hand, declared, *kans), expected)

    def test_what_cannot_be_counted_stops(self):
        base = "1m 2m 3m 7m 8m 9m E E 3p 5p "
        pon = PublicMeld(MeldKind.PON, tiles_of("4p 4p 4p"), Seat(1), tiles_of("4p")[0])
        tile = [DiscardAction(Seat(0), tiles_of("N")[0], False)]
        cases = {
            "an open hand": (base + "N", (pon,), tile),
            "13 tiles": (base, (ankan_of("4p 4p 4p 4p"),), tile),
            "five copies": (base + "4p", (ankan_of("4p 4p 4p 4p"),), tile),
            "a tile not held": (base + "S", (ankan_of("4p 4p 4p 4p"),), tile),
            "no wait": (
                "1m 2m 3m 7m 8m 9m E E 3p 6p N",
                (ankan_of("4p 4p 4p 4p"),),
                tile,
            ),
        }
        for name, (hand, melds, declared) in cases.items():
            with (
                self.subTest(name),
                self.assertRaisesRegex(TeacherStop, "waits_unknown"),
            ):
                living_declarations(tiles_of(hand), melds, declared)

    def test_the_shapes_agree_with_the_environment(self):
        """RiichiEnvは5枚目を待ちに数えるかを約束しないので、持てる牌だけで比べる。"""
        rng, ready = random.Random(5), 0
        pool = [kind for kind in (*range(9), 27, 28) for _ in range(4)]
        for size in (13, 10, 7, 4):
            for _ in range(700):
                held = Counter(rng.sample(pool, size))
                counts = [held[kind] for kind in range(34)]
                theirs = environment_waits(held)
                ours = {kind for kind in shape_waits(counts) if held[kind] < 4}
                self.assertEqual(ours, {k for k in theirs if held[k] < 4}, counts)
                ready += bool(ours)
        self.assertGreater(ready, 300)


class UsedUpRiichiTest(unittest.TestCase):
    """待ちを使い切った宣言牌を、教師が挙げない局面。"""

    NONE = ("N", True, False)

    def riichi_step(self, script):
        return next(
            s
            for s in script.steps
            if s.declarations and len(s.decision.decision.legal_actions) < 13
        )

    def answer(self, log, order=None, change=lambda *_: None):
        """暗槓の後の手番の答え。その前の手番（和了・暗槓できる）は並べ替えない。"""
        script = script_of(log)
        step = self.riichi_step(script)

        def ordered(now, found):
            if now is step and order is not None:
                found.sort(key=lambda a: (a["type"], a.get("pai")) != order)
                assert (found[0]["type"], found[0]["pai"]) == order, found
            return found

        def changed(now, answer):
            if now is step:
                change(answer)

        found = ask(script, order=ordered, change=changed)
        at = step.decision.prefix_event_index
        [answer] = [a for a in found.answers if a.prefix_event_index == at]
        self.recorded(found)
        return step, answer, found

    def recorded(self, found, change=lambda _: None):
        document = json.loads(
            json.dumps(found.to_document(game_id="g", teacher="d" * 64))
        )
        change(document["answers"])
        require_recorded(found.seat, document["answers"], found.transcript)

    def names(self, actions):
        return [encode(action)["pai"] for action in actions]

    def test_every_tile_is_left_out(self):
        for declared in (False, True):  # 牌譜がここで立直しても、教師は答えない
            log = kan_log("N", ("N", True, declared), ("N", True, False))
            step, answer, _ = self.answer(log)
            with self.subTest(declared=declared):
                self.assertEqual(self.names(answer.supplied), ["N"])
                self.assertEqual([p for _, p in answer.declarations], [0.0])
                shares = dict(answer.probabilities)
                self.assertEqual(shares[RiichiAction(Seat(0))], 0.0)
                self.assertAlmostEqual(math.fsum(shares.values()), 1, 12)
                self.assertEqual(set(shares), set(step.decision.decision.legal_actions))
                self.assertIs(type(answer.chosen), DiscardAction)

    def test_a_tile_never_chosen_is_not_answered_after_the_riichi(self):
        script = script_of(kan_log("N", ("N", True, True)))
        reply = {"type": "dahai", "actor": 0, "pai": "N", "tsumogiri": True}

        def change(step, answer):
            if step.situation is Situation.OWN_REACH:
                answer.update(acted=True, reply=reply)

        with self.assertRaisesRegex(TeacherStop, "unexpected_action"):
            ask(script, change=change)

    def test_some_tiles_are_left_out_and_the_teacher_declares(self):
        for declared in ("3p", "6p", None):
            tile = declared or "6p"
            log = kan_log("6p", (tile, tile == "6p", declared is not None))
            step, answer, _ = self.answer(log, ("reach_dahai", "3p"))
            with self.subTest(log=declared):
                self.assertEqual(sorted(self.names(step.declarations)), ["3p", "6p"])
                self.assertEqual(self.names(answer.supplied), ["6p"])
                shares = {self.names([a])[0]: p for a, p in answer.declarations}
                self.assertGreater(shares["3p"], 0)
                self.assertEqual(shares["6p"], 0)
                self.assertIs(type(answer.chosen), RiichiAction)
                riichi = dict(answer.probabilities)[RiichiAction(Seat(0))]
                self.assertEqual(riichi, shares["3p"])

    def test_the_line_after_a_partial_riichi_is_checked(self):
        script = script_of(kan_log("6p", ("3p", False, True)))
        step = self.riichi_step(script)

        def order(now, found):
            if now is step:
                found.sort(key=lambda a: a["type"] != "reach_dahai")
            return found

        def change(now, answer):
            if now.situation is Situation.OWN_REACH:
                wrong = {"pai": "6p", "tsumogiri": True}
                answer["reply"] = answer["reply"] | wrong

        ask(script, order=order)
        with self.assertRaisesRegex(TeacherStop, "reply_mismatch"):
            ask(script, order=order, change=change)

    def test_some_tiles_are_left_out_and_the_teacher_discards(self):
        _, answer, _ = self.answer(kan_log("6p", ("6p", True, False)), ("dahai", "1m"))
        self.assertEqual(self.names(answer.supplied), ["6p"])
        self.assertIs(type(answer.chosen), DiscardAction)
        self.assertGreater(dict(answer.probabilities)[RiichiAction(Seat(0))], 0)

    @staticmethod
    def add(pai, tsumogiri, share=0.0):
        """教師の一覧に、立直の候補を1つ足す。"""

        def change(answer):
            listed = {"type": "reach_dahai", "actor": 0, "pai": pai}
            answer["top_k"].append(
                {
                    **answer["top_k"][-1],
                    "action_id": 900 + len(answer["top_k"]),
                    "mjai": listed | {"tsumogiri": tsumogiri},
                    "prob": share,
                }
            )

        return change

    def test_a_whole_list_is_taken_as_it_is(self):
        """使い切りの形でも、教師が全部挙げれば補わない。挙げた確率0とも区別する。"""
        for drawn in ("N", "6p"):
            log = kan_log(drawn, (drawn, True, False))
            _, answer, _ = self.answer(log, change=self.add(drawn, True))
            with self.subTest(drawn):
                self.assertEqual(answer.supplied, ())
                shares = {self.names([a])[0]: p for a, p in answer.declarations}
                self.assertEqual(shares[drawn], 0)

    def test_every_other_difference_stops(self):
        def drop(kind, pai=None):
            def change(answer):
                items = answer["top_k"]
                gone = next(
                    x
                    for x in items[1:]
                    if x["mjai"]["type"] == kind and pai in (None, x["mjai"]["pai"])
                )
                items.remove(gone)
                items[0]["prob"] += gone["prob"]

            return change

        def both(*changes):
            def change(answer):
                for one in changes:
                    one(answer)

            return change

        all_left, some_left = ("N", ("N", True, False)), ("6p", ("6p", True, False))
        alive = {"kan": "S S S S"}
        cases = {
            "a living tile is missing": (some_left, {}, drop("reach_dahai", "3p")),
            "only the used-up tile": (
                some_left,
                {},
                both(drop("reach_dahai", "3p"), self.add("6p", True)),
            ),
            "a living riichi is missing": (all_left, alive, drop("reach_dahai")),
            "a discard is missing too": (all_left, {}, drop("dahai", "2m")),
            "a tile that is not legal": (all_left, {}, self.add("1m", False)),
            "the used-up tile from the hand": (all_left, {}, self.add("N", False)),
            "a living tile twice": (some_left, {}, self.add("3p", False)),
            "a wrong sum": (all_left, {}, lambda a: a["top_k"][0].update(prob=0.9)),
            "a negative share": (
                all_left,
                {},
                lambda a: a["top_k"][-1].update(prob=-1),
            ),
            "another reply": (
                all_left,
                {},
                lambda a: a.update(reply=a["top_k"][1]["mjai"]),
            ),
        }
        for name, ((drawn, turn), more, change) in cases.items():
            with self.subTest(name), self.assertRaises(TeacherStop) as caught:
                self.answer(kan_log(drawn, turn, **more), change=change)
            self.assertNotEqual(caught.exception.reason, "waits_unknown")

    def test_copies_outside_the_own_hand_do_not_excuse(self):
        """4pを自分で3枚・他家が1枚。公開牌で残り0でも、教師が挙げなければ止まる。"""
        hand = "1m 2m 3m 7m 8m 9m 3p 5p 4p 4p".split()

        def drop(answer):
            listed = answer["top_k"]
            kept = [x for x in listed if x["mjai"]["type"] != "reach_dahai"]
            lost = math.fsum(x["prob"] for x in listed) - math.fsum(
                x["prob"] for x in kept
            )
            kept[0]["prob"] += lost
            answer.update(
                top_k=kept, reply=kept[0]["mjai"], chosen_action=kept[0]["action_id"]
            )

        for more in ({"river": "4p"}, {"dora": "4p"}):
            log = kan_log(
                "N", *[("N", True, False)] * 2, kan="S S S S", hand=hand, **more
            )
            script = script_of(log)
            turns = [s for s in script.steps if s.declarations]
            ask(script)
            last = turns[-1]

            def change(step, answer, last=last):
                if step is last:
                    drop(answer)

            with (
                self.subTest(more),
                self.assertRaisesRegex(TeacherStop, "action_mismatch"),
            ):
                ask(script, change=change)

    def test_a_changed_record_is_found(self):
        def answers(log, first):
            found = self.answer(log, first)[2]
            at = [n for n, a in enumerate(found.answers) if a.supplied][-1]
            return found, at

        some, at = answers(kan_log("6p", ("6p", True, False)), ("reach_dahai", "3p"))
        every, last = answers(kan_log("N", ("N", True, False)), None)
        living = encode_action(some.answers[at].declarations[0][0])
        gone = encode_action(some.answers[at].supplied[0])
        if living == gone:
            living = encode_action(some.answers[at].declarations[1][0])

        def edit(index, **fields):
            return lambda listed: listed[index].update(fields)

        def riichi(index, share):
            def change(listed):
                for pair in listed[index]["probabilities"]:
                    if type(decode_action(pair[0], Seat(0))) is RiichiAction:
                        pair[1] = share

            return change

        share = some.answers[at].probabilities
        share = next(p for a, p in share if type(a) is RiichiAction)
        cases = {
            "no mark": (some, edit(at, supplied=[])),
            "the mark on the living tile": (some, edit(at, supplied=[living])),
            "both marked": (some, edit(at, supplied=[living, gone])),
            "marked twice": (some, edit(at, supplied=[gone, gone])),
            "the supplied tile twice": (
                some,
                edit(at, declarations=[[living, share], [gone, 0.0], [gone, 0.0]]),
            ),
            "an action twice": (
                some,
                lambda listed: listed[at]["probabilities"].append(
                    listed[at]["probabilities"][0]
                ),
            ),
            "a share for the supplied": (
                some,
                edit(at, declarations=[[living, share], [gone, 0.01]]),
            ),
            "another share": (some, riichi(at, share / 2)),
            "without the tile": (every, edit(last, declarations=[], supplied=[])),
            "a share where there was none": (every, riichi(last, 0.1)),
            "another line": (some, edit(at, line=0)),
        }
        for name, (found, change) in cases.items():
            with self.subTest(name), self.assertRaises(TeacherStop):
                self.recorded(found, change)
        # ここの限界。宣言牌の全部は、読む側が復元した判断と比べる
        self.recorded(some, edit(at, declarations=[[living, share]], supplied=[]))

    def test_a_mark_where_a_wait_is_left_is_found(self):
        """記録と生の答えが揃って書き換わっても、待ちの計算し直しで分かる。"""
        found = ask(script_of(riichi_log("5p", "5pr", ("5p", False, False))))
        document = json.loads(json.dumps(found.to_document(game_id="g", teacher="t")))
        [answer] = document["answers"]
        lost = answer["declarations"][0][0]
        lines = [list(pair) for pair in found.transcript]
        raw = json.loads(lines[answer["line"]][1])
        name = encode(decode_action(lost, Seat(0)))
        kept = [
            x
            for x in raw["top_k"]
            if (x["mjai"]["type"], x["mjai"].get("pai"), x["mjai"].get("tsumogiri"))
            != ("reach_dahai", name["pai"], name["tsumogiri"])
        ]
        lines[answer["line"]][1] = json.dumps(raw | {"top_k": kept})
        total = math.fsum(x["prob"] for x in kept)
        shares = [x["prob"] / total for x in kept if x["mjai"]["type"] == "reach_dahai"]
        ids = {i: 0.0 for i, _ in answer["declarations"]}
        for x in kept:
            if x["mjai"]["type"] == "reach_dahai":
                action = DiscardAction(
                    Seat(0), tile_from_mjai(x["mjai"]["pai"]), x["mjai"]["tsumogiri"]
                )
                ids[encode_action(action)] = x["prob"] / total
        answer.update(declarations=[list(x) for x in ids.items()], supplied=[lost])
        for pair in answer["probabilities"]:
            if type(decode_action(pair[0], Seat(0))) is RiichiAction:
                pair[1] = math.fsum(shares)
        with self.assertRaisesRegex(TeacherStop, "has a wait that is left"):
            require_recorded(0, document["answers"], lines)

    def test_a_stop_says_where_and_what(self):
        with self.assertRaises(TeacherStop) as caught:
            self.answer(kan_log("N", ("N", True, False)), change=self.add("1m", False))
        context = caught.exception.context
        self.assertEqual(context["situation"], "choice")
        self.assertIn("reach_dahai", context["answer"])
        self.assertGreater(len(context["legal"]), 2)
        self.assertEqual(len(context["declarations"]), 1)
        self.assertEqual(json.loads(json.dumps(context)), context)
        self.assertNotIn("reach_dahai", str(caught.exception))


class WrongAnswerTest(unittest.TestCase):
    """自分の判断と、選ぶ余地のない場面で、1か所だけ違う答えは止まる。"""

    @classmethod
    def setUpClass(cls):
        # 2巡目は立直後なので、ツモ切りしか選べない
        cls.script = script_of(
            riichi_log("5p", "5pr", ("4p", False, True), ("N", True, False))
        )

    def _stop(self, situation, change) -> TeacherStop:
        changed = []

        def once(step, answer):
            if step.situation is situation and not changed:
                changed.append(step)
                change(answer)

        with self.assertRaises(TeacherStop) as caught:
            ask(self.script, change=once)
        self.assertEqual(caught.exception.context["situation"], situation.value)
        return caught.exception

    def test_the_positions_are_there(self):
        found = Counter(step.situation for step in self.script.steps)
        self.assertEqual(found[Situation.CHOICE], 1)
        self.assertEqual(found[Situation.SINGLE], 1)
        self.assertEqual(found[Situation.OWN_REACH], 1)
        ask(self.script)

    def test_a_list_that_differs_from_the_legal_actions(self):
        def drop(kind):
            def change(answer):
                items = answer["top_k"]
                gone = next(x for x in items[1:] if x["mjai"]["type"] == kind)
                items.remove(gone)
                items[0]["prob"] += gone["prob"]

            return change

        def add(**fields):
            def change(answer):
                items = answer["top_k"]
                extra = {**items[-1], "action_id": 999, "prob": 0}
                items.append(extra | {"mjai": {**extra["mjai"], **fields}})

            return change

        def bare_riichi(answer):
            answer["top_k"][-1]["mjai"] = {"type": "reach", "actor": 0}

        def empty(answer):
            answer.update(top_k=[])

        choice = Situation.CHOICE
        cases = {
            "a missing discard": drop("dahai"),
            "a missing declaration tile": drop("reach_dahai"),
            "a repeated action": add(),
            "a tile not held": add(type="dahai", pai="E", tsumogiri=False),
            "an illegal declaration": add(
                type="reach_dahai", pai="1m", tsumogiri=False
            ),
            "a red tile as a plain one": add(type="dahai", pai="5p", tsumogiri=True),
            "a riichi without its tile": bare_riichi,
            "an empty list": empty,
        }
        for name, change in cases.items():
            with self.subTest(name):
                self._stop(choice, change)

    def test_probabilities_and_the_chosen_action(self):
        def share(value, index=0):
            def change(answer):
                answer["top_k"][index]["prob"] = value

            return change

        def swap(answer):
            items = answer["top_k"]
            items[0]["prob"], items[1]["prob"] = items[1]["prob"], items[0]["prob"]

        cases = {
            "negative": share(-0.1),
            "too much": share(0.9),
            "text": share("0.5"),
            "a flag": share(True),
            "not the largest": swap,
            "another chosen id": lambda a: a.update(chosen_action=101),
            "the same id twice": lambda a: a["top_k"][1].update(action_id=100),
            "another reply": lambda a: a.update(reply=a["top_k"][1]["mjai"]),
            "no reply": lambda a: a.update(acted=False, reply=None),
            "an extra field": lambda a: a.update(note=1),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self._stop(Situation.CHOICE, change)
        for value in (math.nan, math.inf):
            with self.subTest(value):
                self._stop(Situation.CHOICE, share(value))

    def test_rounding_alone_does_not_stop(self):
        def tie(step, answer):
            if step.situation is Situation.CHOICE:
                items = answer["top_k"]
                both = items[0]["prob"] + items[1]["prob"]
                items[0]["prob"] = items[1]["prob"] = float(f"{both / 2:.6g}")
                items[2]["prob"] += 5e-5

        answer = ask(self.script, change=tie).answers[0]
        self.assertAlmostEqual(math.fsum(p for _, p in answer.probabilities), 1, 12)

    def test_a_forced_action_is_listed_alone(self):
        def two(answer):
            first = answer["top_k"][0]
            other = {**first["mjai"], "pai": "1m", "tsumogiri": False}
            answer["top_k"].append({**first, "action_id": 3, "mjai": other, "prob": 0})

        def silent(answer):
            answer.update(acted=False, reply=None, top_k=[])

        for name, change in {"two actions": two, "silence": silent}.items():
            with self.subTest(name):
                self._stop(Situation.SINGLE, change)

    def test_an_answer_without_an_own_decision_stops(self):
        reply = {"type": "none"}
        listed = {"action_id": 1, "label": "", "logit": 0, "mjai": reply, "prob": 1}
        cases = {
            "a reply": lambda a: a.update(acted=True, reply=reply),
            "a list": lambda a: a.update(top_k=[listed]),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self._stop(Situation.SILENT, change)


class OptionalAnswerTest(unittest.TestCase):
    """復元できないことが分かっている場面は、答えの有無を数えるだけにする。"""

    @staticmethod
    def _answering(situation):
        reply = {"type": "none"}

        def change(step, answer):
            if step.situation is situation:
                answer.update(acted=True, reply=reply)

        return change

    def test_a_concealed_kan_of_another_seat(self):
        kan = ["1s", "1s", "1s", "1s"]
        hand = [*kan, "2p", "3p", "4p", "6p", "7p", "8p", "2s", "4s", "9m"]
        log = [
            start_game(),
            start_kyoku(
                [
                    hand,
                    NEUTRAL_2,
                    NEUTRAL_3,
                    ["9p"] * 3 + ["1m"] * 3 + ["2m"] * 3 + ["3m"] * 3 + ["E"],
                ]
            ),
            tsumo(0, "9m"),
            ankan(0, kan),
            {"type": "dora", "dora_marker": "8s"},
            tsumo(0, "S"),
            dahai(0, "S", tsumogiri=True),
            RYUKYOKU,
            *END_EVENTS,
        ]
        script = script_of(log, 1)
        kinds = [s.situation for s in script.steps]
        self.assertEqual(kinds.count(Situation.OTHER_ANKAN), 1)
        change = self._answering(Situation.OTHER_ANKAN)
        self.assertEqual(ask(script, change=change).optional, (("other_ankan", 1),))
        self.assertEqual(ask(script).optional, (("other_ankan", 0),))

    TURN, AFTER = "tsumo", "reach"

    def _partly(self, *lost):
        """席0の、``lost`` の行の判断だけを復元できなかったことにした台本。"""
        log = riichi_log("5p", "5pr", ("5p", False, True))
        build = materialization._build_row

        def fail(entry, **options):
            kind = log[entry.prefix_event_index]["type"]
            if entry.seat == 0 and kind in lost:
                build(entry, **options | {"decision_observer": None})
                raise materialization._RowUnresolved(
                    materialization.RowUnresolvedReason.DRAWN_TILE_SLOTS_RESTRICTED
                )
            return build(entry, **options)

        with mock.patch.object(materialization, "_build_row", fail):
            return script_of(log)

    @staticmethod
    def _listing(*tiles, reply=None, **more):
        """復元できなかった手番に、立直の候補を並べて答え、宣言の行でも答える教師。"""
        reach = {"type": "reach_dahai", "actor": 0}
        listed = [{**reach, "pai": pai, "tsumogiri": pai == "5pr"} for pai in tiles]
        declared = {**listed[0], "type": "dahai"}
        shares = more.pop("shares", [1 / len(tiles)] * len(tiles))

        def change(step, answer):
            if step.situation is Situation.UNRESOLVED:
                answer.update(
                    acted=True,
                    chosen_action=100,
                    reply={"type": "reach", "actor": 0},
                    top_k=[
                        {"action_id": 100 + n, "label": "", "logit": 0} | item
                        for n, item in enumerate(
                            {"mjai": m, "prob": p}
                            for m, p in zip(listed, shares, strict=True)
                        )
                    ],
                )
            if step.situation is Situation.OWN_REACH:
                answer.update(
                    acted=True, chosen_action=100, reply=reply or declared, **more
                )

        return change

    def test_each_side_of_a_riichi_can_be_unresolved(self):
        for lost in ((self.TURN,), (self.AFTER,), (self.TURN, self.AFTER)):
            script = self._partly(*lost)
            by_kind = {
                s.line.event["type"]: s
                for s in script.steps
                if s.line.event.get("actor") == 0
            }
            turn, after = by_kind["tsumo"], by_kind["reach"]
            with self.subTest(lost=lost):
                self.assertEqual(turn.decision is None, self.TURN in lost)
                self.assertEqual(after.decision is None, self.AFTER in lost)
                if self.TURN in lost:
                    self.assertIs(turn.situation, Situation.UNRESOLVED)
                    for change, count in (
                        (self._listing("5pr", "4p"), 1),
                        (lambda *_: None, 0),
                    ):
                        found = ask(script, change=change)
                        self.assertEqual(found.optional, (("unresolved", count),))
                        self.assertEqual(found.answers, ())
                else:
                    order = tile_first(("reach_dahai", "5pr", True))
                    found = ask(script, order=order)
                    self.assertEqual(len(found.answers), 1)

    def test_an_unresolved_turn_excuses_nothing_else(self):
        tile = {"type": "dahai", "actor": 0, "pai": "5pr", "tsumogiri": True}
        extra = {"action_id": 1, "label": "", "logit": 0, "mjai": tile, "prob": 1}
        cases = {
            "a list after the riichi": self._listing("5pr", top_k=[extra]),
            "another tile than its first": self._listing(
                "5pr", "4p", reply=tile | {"pai": "4p", "tsumogiri": False}
            ),
            "not a number": self._listing("5pr", "4p", shares=[math.nan, 0.5]),
            "negative": self._listing("5pr", "4p", shares=[1.5, -0.5]),
            "a wrong sum": self._listing("5pr", "4p", shares=[0.5, 0.4]),
            "the first is not the largest": self._listing(
                "5pr", "4p", shares=[0.4, 0.6]
            ),
            "the same tile twice": self._listing("4p", "4p"),
        }
        for lost in ((self.TURN,), (self.TURN, self.AFTER)):
            script = self._partly(*lost)
            for name, change in cases.items():
                with self.subTest(name, lost=lost), self.assertRaises(TeacherStop):
                    ask(script, change=change)

        def silent_after(step, answer):
            if step.situation is not Situation.OWN_REACH:
                self._listing("5pr")(step, answer)

        def only_after(step, answer):
            if step.situation is Situation.OWN_REACH:
                self._listing("5pr")(step, answer)

        def without_list(step, answer):
            if step.situation is Situation.UNRESOLVED:
                answer.update(acted=True, reply={"type": "reach", "actor": 0})

        for change in (silent_after, only_after, without_list):
            with self.assertRaises(TeacherStop):
                ask(script, change=change)

    def test_the_declared_tile_is_compared_with_the_restored_line(self):
        """手番を復元できなくても、宣言後を復元できれば、宣言できない牌は止まる。"""
        change = self._listing("1m")
        with self.assertRaisesRegex(TeacherStop, "declaration_mismatch"):
            ask(self._partly(self.TURN), change=change)
        ask(self._partly(self.TURN, self.AFTER), change=change)  # 比べる相手がない

    def test_a_restored_turn_is_checked_when_the_next_line_is_not(self):
        script = self._partly(self.AFTER)

        def another(step, answer):
            if step.situation is Situation.OWN_REACH:
                answer["reply"] = answer["reply"] | {"pai": "4p", "tsumogiri": False}

        order = tile_first(("reach_dahai", "5pr", True))
        with self.assertRaisesRegex(TeacherStop, "reply_mismatch"):
            ask(script, order=order, change=another)

    def test_an_unsupported_game_stops(self):
        log = riichi_log("5p", "5pr", ("5p", False, False))
        log[-3] = RYUKYOKU | {"reason": "sanchaho"}
        with self.assertRaisesRegex(TeacherStop, "game_not_restored"):
            script_of(log)


class IdentityTest(unittest.TestCase):
    def test_the_analyzing_bot_is_another_identity(self):
        from _miai_teacher_fixtures import BOT

        bot = analyzing(BOT)
        self.assertEqual(bot.argv[-3:], ("--analyze", "--top-k", "256"))
        self.assertNotEqual(bot.to_document(), BOT.to_document())
        self.assertEqual(bot.files, BOT.files)


if __name__ == "__main__":
    unittest.main()
