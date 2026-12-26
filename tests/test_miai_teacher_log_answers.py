"""牌譜の各判断で教師の答えを集め、検査する経路（#654 段階B）。合成の牌譜と偽の教師だけを使う。"""

import json
import math
import unittest
from collections import Counter
from dataclasses import replace
from unittest import mock

from _miai_teacher_log_fixtures import (
    MODE,
    FakeLogTeacher,
    candidates,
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
from lisjong.action_vocabulary import decode_action
from lisjong.policy_contract import DiscardAction, RiichiAction

from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.log_answers import (
    Situation,
    analyzing,
    ask_seat,
    prepare_game,
)
from lisjong_arena.miai_teacher.log_stream import SeatTable, seat_lines
from lisjong_arena.miai_teacher.seat import require_same_replies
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
                "prefix_event_index",
                "probabilities",
                "round_ordinal",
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

    def test_a_line_before_the_declaration_does_not_clear_the_tile(self):
        """嶺上ツモと宣言の間に、ドラの公開が入る並び。"""
        script = script_of(riichi_log("5p", "5pr", ("4p", False, True)))
        steps = list(script.steps)
        at = next(n for n, s in enumerate(steps) if s.declarations) + 1
        quiet = next(s for s in steps if s.situation is Situation.SILENT)
        script = replace(script, steps=(*steps[:at], quiet, *steps[at:]))
        found = ask(script, order=tile_first(("reach_dahai", "5pr", True)))
        self.assertEqual([type(a.chosen) for a in found.answers], [RiichiAction])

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

    def test_a_decision_that_could_not_be_restored(self):
        for declared in (False, True):
            with self.subTest(declared=declared):
                self._unresolved(declared)

    def _unresolved(self, declared):
        log = riichi_log("5p", "5pr", ("5p", False, declared))
        build = materialization._build_row

        def fail(entry, **options):
            if entry.seat == 0:
                build(entry, **options | {"decision_observer": None})
                raise materialization._RowUnresolved(
                    materialization.RowUnresolvedReason.DRAWN_TILE_SLOTS_RESTRICTED
                )
            return build(entry, **options)

        with mock.patch.object(materialization, "_build_row", fail):
            script = script_of(log)
        found = [s for s in script.steps if s.situation is Situation.UNRESOLVED]
        self.assertEqual([s.line.event["type"] for s in found], ["tsumo"])
        self.assertIsNone(found[0].decision)
        change = self._answering(Situation.UNRESOLVED)
        self.assertEqual(ask(script, change=change).optional, (("unresolved", 1),))
        if declared:  # 教師も立直を選んだなら、宣言の行でも答える
            late = self._answering(Situation.OWN_REACH)
            self.assertEqual(ask(script, change=late).optional, (("unresolved", 1),))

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
