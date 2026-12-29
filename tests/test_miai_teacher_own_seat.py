"""自作席の記録と、対局の後の問い合わせ（#654 段階C）。対局・山・Policy・教師はすべて合成。"""

import copy
import itertools
import json
import random
import unittest
from collections import Counter
from dataclasses import replace

from _miai_teacher_legal import KINDS, SEATS, waits
from _miai_teacher_log_fixtures import FakeLogTeacher, kan_log, script_of
from _miai_teacher_positions import FULL_WALL, STYLES, SyntheticMatch, random_wall
from lisjong.policy_contract import (
    AnkanAction,
    ChiAction,
    DiscardAction,
    KakanAction,
    KyuushuKyuuhaiAction,
    PassAction,
    PonAction,
    RiichiAction,
    RonAction,
    Seat,
    TsumoAction,
)
from lisjong_engine.action_projection import project_legal_actions
from lisjong_engine.driver import run_hanchan
from lisjong_engine.legal_action import RiichiLegalAction
from lisjong_engine.rules import RiichiAnkanPolicy, RuleSet

from lisjong_arena.lisjong_engine.action_mapping import build_action_mapping
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.log_answers import Situation, ask_seat
from lisjong_arena.miai_teacher.own_seat import (
    OwnSeat,
    _answers,
    _follows,
    _require_whole,
    read_record,
    record_text,
    teacher_script,
)
from lisjong_arena.miai_teacher.riichi_waits import _kind, hand_declarations
from lisjong_arena.miai_teacher.rules import stage_a_rules
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai, tile_to_mjai

STAGE_A = hasattr(RiichiAnkanPolicy, "PRESERVE_CONCEALED_WAIT_ONLY")
SECONDS = {"start_seconds": 60.0, "reply_seconds": 60.0}


class RandomPolicy:
    """和了を半分は見送り、立直と鳴きを混ぜ、聴牌を保って切る。強さに意味はない。"""

    def __init__(self, rng: random.Random, call: float) -> None:
        self._rng, self._call = rng, call

    def choose_action(self, decision):
        legal = decision.legal_actions
        for action in legal:
            if type(action) in (TsumoAction, RonAction) and self._rng.random() < 0.5:
                return action
            if type(action) is RiichiAction and self._rng.random() < 0.8:
                return action
        discards = [x for x in legal if type(x) is DiscardAction]
        others = [
            x for x in legal if type(x) not in (DiscardAction, PassAction, RiichiAction)
        ]
        if others and self._rng.random() < self._call:
            return self._rng.choice(others)
        if not discards:
            return next((x for x in legal if type(x) is PassAction), legal[0])
        held = Counter(map(_kind, decision.input.own_hand.concealed_tiles))

        def loss(action):
            kind = _kind(action.tile)
            left = held - Counter([kind])
            near = [k for k in range(kind - 2, kind + 3) if k // 9 == kind // 9]
            return (
                not waits(tuple(left[k] for k in KINDS)),
                3 * held[kind] + (kind < 27) * sum(left[k] for k in near),
                self._rng.random(),
            )

        return min(discards, key=loss)


class Checked(OwnSeat):
    """立直できる手番ごとに、求めた宣言牌をengineの答えと比べる。立直を選ばない時も。"""

    compared: Counter = Counter()

    def __init__(self, match, seat, policy) -> None:
        super().__init__(seat, policy)
        self._match, self._engine_seat = match, seat

    def __call__(self, observation, options):
        mapping = build_action_mapping(observation, options)
        riichi = any(type(x) is RiichiAction for x in mapping.candidates)
        expected = set()
        if riichi:
            branch = copy.deepcopy(self._match.active_round)
            seat = self._engine_seat
            branch.apply(seat, RiichiLegalAction(), expected_revision=branch.revision)
            offered = project_legal_actions(branch.legal_actions(seat), branch).options
            expected = {(x.tile, x.is_tsumogiri) for x in offered}
        taken = super().__call__(observation, options)
        found = hand_declarations(self._decisions[-1].decision)
        resolved = {mapping.resolve(action) for action in found}
        if {(x.tile, x.is_tsumogiri) for x in resolved} != expected:
            raise AssertionError("other declaration tiles than those of the engine")
        Checked.compared["turns"] += riichi
        Checked.compared["choices"] += len({x.tile for x in found}) > 1
        Checked.compared["red"] += len({x.tile.tile_type for x in found}) < len(
            {x.tile for x in found}
        )
        return taken


def play(style: str, number: int, call: float) -> list:
    """合成した山の1半荘を、4席とも記録する。"""
    rng = random.Random(f"own seat {style} {number}")
    walls = (random_wall(rng, style, live=FULL_WALL) for _ in itertools.count())
    match = SyntheticMatch(
        walls, rules=stage_a_rules() if STAGE_A else RuleSet.default()
    )
    seats = {seat: Checked(match, seat, RandomPolicy(rng, call)) for seat in SEATS}

    def deliver(items):
        for seat in seats.values():
            seat.on_delivery(items)

    run_hanchan(match, seats, on_delivery=deliver)
    return [seat.close() for seat in seats.values()]


class OwnSeatTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Checked.compared = Counter()
        cls.records = [
            record
            for style in STYLES
            for number, call in enumerate((0.1, 0.5))
            for record in play(style, number, call)
        ]
        if STAGE_A:
            cls.records += play("riichi", 3, 0.5)  # 暗槓への国士無双のロンを含む
        cls.record = next(
            record
            for record in cls.records
            if {"chi", "reach"} <= {k for k, _ in _own(record)}
        )

    def test_the_declaration_tiles_are_those_of_the_engine(self):
        """比較は対局中に、立直できる全部の手番で済んでいる。"""
        self.assertGreater(Checked.compared["turns"], 30)
        self.assertGreater(Checked.compared["choices"], 5)

    def test_a_record_is_read_back_and_asked(self):
        """保存した記録だけから、全部の判断を教師に聞ける。"""
        seen = Counter()
        for record in self.records:
            again = read_record(json.loads(record_text(record)))
            self.assertEqual(again, record)
            script = teacher_script(again)
            self.assertFalse(script.supplies)
            found = ask_seat(script, FakeLogTeacher(script), **SECONDS)
            asked = [s for s in script.steps if s.situation is Situation.CHOICE]
            self.assertEqual(
                [(a.line, a.prefix_event_index) for a in found.answers],
                [(s.line.event_index,) * 2 for s in asked],
            )
            by_line = {d.line: d for d in record.decisions}
            for answer in found.answers:
                item = by_line[answer.line]
                self.assertEqual(answer.round_ordinal, item.round_ordinal)
                self.assertEqual(
                    [action for action, _ in answer.probabilities],
                    list(item.decision.legal_actions),
                )
                self.assertEqual(answer.supplied, ())
            seen.update(step.situation for step in script.steps if step.decision)
            seen.update(s.line.event["type"] for s in script.steps if s.decision)
            seen["rounds"] = max(seen["rounds"], record.decisions[-1].round_ordinal)
        self.assertGreater(seen[Situation.CHOICE], 500)
        self.assertGreater(seen[Situation.OWN_REACH], 10)
        self.assertGreater(seen["rounds"], 3)
        self.assertGreater(seen["kakan"], 0)
        if STAGE_A:
            self.assertGreater(seen["ankan"], 0)

    def test_the_teacher_never_sees_another_hand(self):
        for record in self.records:
            for text in record.lines:
                event = json.loads(text)
                if event["type"] == "tsumo" and event["actor"] != record.seat:
                    self.assertEqual(event["pai"], "?")

    def test_a_missing_declaration_tile_is_not_supplied(self):
        """教師が立直を全部か一部だけ挙げなければ、補わずに止める。"""
        done = set()
        for record in self.records:
            script = teacher_script(record)
            for step in script.steps:
                tiles = len(step.declarations)
                name = "part" if tiles > 1 else "all"
                if not tiles or name in done:
                    continue
                done.add(name)
                with self.subTest(name=name), self.assertRaises(TeacherStop) as caught:
                    teacher = FakeLogTeacher(
                        script,
                        order=lambda s, found, at=step: (
                            _without_a_riichi(found) if s is at else found
                        ),
                    )
                    ask_seat(script, teacher, **SECONDS)
                self.assertEqual(caught.exception.reason, "action_mismatch")
        self.assertEqual(done, {"part", "all"})

    def _document(self):
        return json.loads(record_text(self.record))

    def test_a_changed_record_is_refused(self):
        def at(kind):
            return next(
                n
                for n, item in enumerate(self.record.decisions)
                if item.chosen.__class__.__name__ == kind
            )

        discard, riichi = at("DiscardAction"), at("RiichiAction")
        tsumo = self.record.decisions[discard].line
        last = len(self.record.decisions) - 1

        def change(document, name):
            decisions, lines = document["decisions"], document["lines"]
            one = decisions[discard]
            match name:
                case "schema":
                    document["schema"] += "x"
                case "one more field":
                    document["model"] = "x"
                case "another seat":
                    document["seat"] = (document["seat"] + 1) % 4
                case "no such seat":
                    document["seat"] = 4
                case "a missing turn":
                    del decisions[discard]
                case "a repeated decision":
                    decisions.insert(discard, one)
                case "decisions out of order":
                    decisions[0], decisions[1] = decisions[1], decisions[0]
                case "a shifted decision":
                    one["line"] += 1
                case "a decision after the end":
                    decisions[last]["line"] = len(lines)
                case "another choice":
                    one["chosen"] = next(
                        x for x in one["legal_actions"] if x != one["chosen"]
                    )
                case "an illegal choice":
                    one["chosen"] = {"actor": document["seat"], "kind": "pass"}
                case "a riichi that is not in the lines":
                    decisions[riichi]["chosen"] = next(
                        x
                        for x in decisions[riichi]["legal_actions"]
                        if x["kind"] == "discard"
                    )
                case "a missing declaration tile":
                    decisions[riichi + 1]["legal_actions"].append(
                        next(
                            x
                            for x in decisions[riichi]["legal_actions"]
                            if x["kind"] == "discard"
                            and x not in decisions[riichi + 1]["legal_actions"]
                        )
                    )
                case "the wall":
                    one["input"]["round"]["live_wall_tiles_remaining"] += 14
                case "a score":
                    one["input"]["players"][0]["score"] += 100
                case "a round":
                    one["round_ordinal"] += 1
                case "a round without a decision":
                    start = next(x for x in lines if '"start_kyoku"' in x)
                    lines[-1:] = [start, lines[-1]]
                case "a missing line":
                    del lines[tsumo]
                case "a line with a space":
                    lines[tsumo] = lines[tsumo].replace(",", ", ", 1)
                case "no end":
                    lines.pop()
                case "one more decision after the end":
                    decisions.append({**decisions[last], "line": len(lines)})
                case "a second end of a round":
                    lines.insert(-1, lines[-2])
                case "a missing end of a round":
                    del lines[-2]
                case "a round that starts twice":
                    lines.insert(2, lines[1])
                case "a line between two rounds":
                    lines.insert(-1, next(x for x in lines if '"dahai"' in x))
                case "a line after the last decision":
                    lines.insert(-2, next(x for x in lines if '"dahai"' in x))
                case "a second start of the game":
                    lines.insert(1, lines[0])
                case "a line after the end":
                    lines.append(lines[-2])
                case "a hidden tile":
                    index, event = next(
                        (n, json.loads(x))
                        for n, x in enumerate(lines)
                        if '"?"' in x and '"tsumo"' in x
                    )
                    event["pai"] = "1m"
                    lines[index] = json.dumps(event, separators=(",", ":"))
                case _:
                    raise AssertionError(name)

        read_record(self._document())
        for name in (
            *("schema", "one more field", "another seat", "no such seat"),
            *("a missing turn", "a repeated decision", "decisions out of order"),
            *("a shifted decision", "a decision after the end"),
            *("another choice", "an illegal choice"),
            "a riichi that is not in the lines",
            "a missing declaration tile",
            *("the wall", "a score", "a round", "a round without a decision"),
            *("a missing line", "a line with a space", "no end", "a hidden tile"),
            *("a second end of a round", "a missing end of a round"),
            *("a round that starts twice", "a line between two rounds"),
            *("a line after the last decision", "a second start of the game"),
            "a line after the end",
            "one more decision after the end",
        ):
            document = self._document()
            change(document, name)
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                read_record(document)

    def _changed_at(self, wanted, change):
        """``wanted`` に当たる最初の判断を持つ記録を、1か所だけ変える。"""
        for record in self.records:
            for number, item in enumerate(record.decisions):
                if wanted(json.loads(record.lines[item.line]), item):
                    document = json.loads(record_text(record))
                    change(document["decisions"][number])
                    return document
        raise AssertionError("no such decision")

    def test_the_answer_to_a_kan_is_compared_with_the_table_before_it(self):
        def wall(decision):
            decision["input"]["round"]["live_wall_tiles_remaining"] += 14

        for kind in ("kakan", "ankan")[: 1 + STAGE_A]:
            document = self._changed_at(lambda e, _, k=kind: e["type"] == k, wall)
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(TeacherStop, "live_wall"),
            ):
                read_record(document)

    def test_a_choice_that_was_not_legal_is_refused(self):
        kinds = set()
        for record in self.records:
            for index, item in enumerate(record.decisions):
                kind = type(item.chosen)
                others = [x for x in item.decision.legal_actions if x != item.chosen]
                if kind in kinds or not others or kind is RiichiAction:
                    continue
                kinds.add(kind)
                document = json.loads(record_text(record))
                one = document["decisions"][index]
                one["legal_actions"].remove(one["chosen"])
                with (
                    self.subTest(kind=kind),
                    self.assertRaisesRegex(TeacherStop, "chosen action is not legal"),
                ):
                    read_record(document)
        self.assertLessEqual({DiscardAction, PassAction}, kinds)

    def test_the_order_of_the_rounds(self):
        first, last, start, end = "start_game", "end_game", "start_kyoku", "end_kyoku"
        one = [start, "dora", end]
        for kinds in ([first, last], [first, *one, last], [first, *one, *one, last]):
            _require_whole(kinds)
        for kinds in (
            *([], [first], [last], [last, first], [first, *one], [*one, last]),
            *([first, first, last], [first, last, last], [first, end, last]),
            *([first, start, first, end, last], [first, start, last, end, last]),
            *([end, last], [first, end]),
            [first, *one, end, last],
            [first, start, *one, last],
            [first, start, last],
            [first, *one, "dora", last],
            [first, "dora", *one, last],
        ):
            with self.subTest(kinds=kinds), self.assertRaises(TeacherStop):
                _require_whole(kinds)

    def test_a_line_after_the_last_decision_of_a_round_is_refused(self):
        """選んだ打牌と合う行でも、渡していないはずの所にあれば止める。"""
        for record in self.records:
            item = record.decisions[-1]
            if type(item.chosen) is DiscardAction:
                break
        else:
            raise AssertionError("no such record")
        thrown = {
            "type": "dahai",
            "actor": record.seat,
            "pai": tile_to_mjai(item.chosen.tile),
            "tsumogiri": item.chosen.tsumogiri,
        }
        document = json.loads(record_text(record))
        document["lines"].insert(-2, json.dumps(thrown, separators=(",", ":")))
        with self.assertRaisesRegex(TeacherStop, "does not end with a decision"):
            read_record(document)

    def test_an_answer_to_a_kan_moved_to_the_draw_before_it_is_refused(self):
        """他家のツモの後と、その槓を反映する前は、卓が同じ。行の種類で見分ける。"""
        for kind in ("kakan", "ankan")[: 1 + STAGE_A]:
            found = 0
            for record in self.records:
                for number, item in enumerate(record.decisions):
                    drawn, event = map(
                        json.loads, record.lines[item.line - 1 : item.line + 1]
                    )
                    if event["type"] != kind or drawn["type"] != "tsumo":
                        continue
                    found += 1
                    document = json.loads(record_text(record))
                    document["decisions"][number]["line"] -= 1
                    with (
                        self.subTest(kind=kind),
                        self.assertRaisesRegex(TeacherStop, "do not answer this line"),
                    ):
                        read_record(document)
            self.assertGreater(found, 0)

    def test_another_choice_never_agrees_with_the_lines_inside_a_round(self):
        """全判断で、選んだ手をほかの合法手に変える。行で決まらないものだけが残る。"""
        seen = Counter()
        for record in self.records:
            events = [json.loads(text) for text in record.lines]
            for item in record.decisions:
                after = events[item.line + 1 :]
                self.assertTrue(_follows(item.chosen, after, record.seat))
                last = after[0]["type"] == "end_kyoku"
                called = next(
                    x for x in after if x["type"] not in ("reach_accepted", "dora")
                )
                lost = called["type"] in ("pon", "daiminkan") and (
                    called["actor"] != record.seat
                )
                for other in item.decision.legal_actions:
                    if other == item.chosen or not _follows(other, after, record.seat):
                        seen["refused"] += other != item.chosen
                        continue
                    pair = {type(other), type(item.chosen)}
                    self.assertTrue(last or (lost and pair <= {ChiAction, PassAction}))
                    seen["last" if last else "lost chi"] += 1
        self.assertGreater(seen["refused"], 3_000)
        self.assertGreater(seen["last"], 0)

    def test_what_may_follow_a_reaction(self):
        """東家（席0）の5mに、南家（席1）が答える。"""
        five, red = tile_from_mjai("5m"), tile_from_mjai("5mr")
        me, east = Seat(1), Seat(0)
        chi = ChiAction(me, east, five, tuple(map(tile_from_mjai, ("4m", "6m"))))
        pon, plain = PonAction(me, east, five, (five, red)), (five, five)
        ron, none = RonAction(me, east, five), PassAction(me)
        base = {"actor": 1, "target": 0, "pai": "5m"}
        called = {**base, "type": "chi", "consumed": ["4m", "6m"]}
        ponned = {**base, "type": "pon", "consumed": ["5m", "5mr"]}
        theirs = {**ponned, "actor": 2}
        kan = {**theirs, "type": "daiminkan", "consumed": ["5m", "5m", "5mr"]}
        draw = {"type": "tsumo", "actor": 1, "pai": "9s"}
        accepted = {"type": "reach_accepted", "actor": 0}
        dora = {"type": "dora", "dora_marker": "1m"}
        end = {"type": "end_kyoku"}
        for chosen, after, expected in (
            (none, [draw], True),
            (none, [accepted, dora, draw], True),
            (chi, [draw], False),
            (pon, [draw], False),
            (ron, [draw], False),
            (ron, [accepted, draw], False),
            (none, [ponned], False),
            (none, [accepted, ponned], False),
            (none, [accepted, called], False),
            (pon, [ponned], True),
            (pon, [accepted, ponned], True),
            (chi, [accepted, called], True),
            (chi, [ponned], False),
            (pon, [{**ponned, "consumed": ["5m", "5m"]}], False),
            (replace(pon, consumed_tiles=plain), [ponned], False),
            (pon, [{**ponned, "target": 3}], False),
            (pon, [{**ponned, "pai": "5mr"}], False),
            (chi, [theirs], True),
            (chi, [accepted, kan], True),
            (none, [theirs], True),
            (none, [{**called, "actor": 2}], True),
            (pon, [theirs], False),
            (chi, [{**called, "actor": 2}], False),
            (none, [{**draw, "type": "dahai", "tsumogiri": True}], False),
            (none, [{"type": "dahai", "actor": 2, "pai": "9s"}], False),
            *((x, [end], True) for x in (none, chi, pon, ron)),
        ):
            with self.subTest(chosen=chosen, after=after):
                self.assertIs(_follows(chosen, after, 1), expected)

    def test_what_may_follow_an_own_turn(self):
        me, end = Seat(1), {"type": "end_kyoku"}
        nine, five, red = map(tile_from_mjai, ("9m", "5m", "5mr"))
        ankan = AnkanAction(me, (five, five, five, red))
        kakan = KakanAction(me, red, Seat(0), five)
        four = {"type": "ankan", "actor": 1, "consumed": ["5mr", "5m", "5m", "5m"]}
        added = {"type": "kakan", "actor": 1, "pai": "5mr", "consumed": ["5m"] * 3}
        thrown = {"type": "dahai", "actor": 1, "pai": "9m", "tsumogiri": True}
        for chosen, after, expected in (
            (ankan, four, True),
            (ankan, {**four, "consumed": ["9m"] * 4}, False),
            (ankan, {**four, "actor": 2}, False),
            (kakan, added, True),
            (kakan, {**added, "pai": "5m"}, False),
            (kakan, four, False),
            (DiscardAction(me, nine, True), thrown, True),
            (DiscardAction(me, nine, False), thrown, False),
            (RiichiAction(me), thrown, False),
            (TsumoAction(me, nine), thrown, False),
            (KyuushuKyuuhaiAction(me), thrown, False),
            (RiichiAction(me), end, False),
            *((x, end, True) for x in (ankan, kakan, TsumoAction(me, nine))),
            (KyuushuKyuuhaiAction(me), end, True),
        ):
            with self.subTest(chosen=chosen, after=after):
                self.assertIs(_follows(chosen, [after], 1), expected)

    def test_what_a_line_may_be_answered_with(self):
        me, east, south = Seat(1), Seat(0), Seat(2)
        five, red, nine = map(tile_from_mjai, ("5m", "5mr", "9m"))
        thrown = {"type": "dahai", "actor": 0, "pai": "5m", "tsumogiri": False}
        added = {"type": "kakan", "actor": 0, "pai": "5mr", "consumed": ["5m"] * 3}
        closed = {"type": "ankan", "actor": 0, "consumed": ["9m"] * 4}
        drawn = {"type": "tsumo", "actor": 1, "pai": "5mr"}
        hidden = {"type": "tsumo", "actor": 0, "pai": "?"}
        pon = PonAction(me, east, five, (five, red))
        for action, event, expected in (
            (RonAction(me, east, five), thrown, True),
            (RonAction(me, east, red), thrown, False),
            (RonAction(me, south, five), thrown, False),
            (pon, thrown, True),
            (replace(pon, target=south), thrown, False),
            (replace(pon, called_tile=red, consumed_tiles=(five, five)), thrown, False),
            (RonAction(me, east, red), added, True),
            (RonAction(me, east, five), added, False),
            (replace(pon, called_tile=red, consumed_tiles=(five, five)), added, False),
            (RonAction(me, east, nine), closed, True),
            (RonAction(me, east, five), closed, False),
            (PassAction(me), closed, True),
            (PassAction(me), hidden, False),
            (PassAction(me), drawn, False),
            (PassAction(me), {**thrown, "actor": 1}, False),
            (PassAction(me), {"type": "dora", "dora_marker": "1m"}, False),
            (PassAction(me), {"type": "reach_accepted", "actor": 0}, False),
            (TsumoAction(me, red), drawn, True),
            (TsumoAction(me, five), drawn, False),
            (DiscardAction(me, nine, False), {"type": "reach", "actor": 1}, True),
            (RiichiAction(me), {**thrown, "type": "chi", "actor": 1}, False),
            (DiscardAction(me, nine, False), hidden, False),
        ):
            with self.subTest(action=action, event=event):
                self.assertIs(_answers(action, event, 1), expected)

    def test_a_riichi_without_its_line_is_refused(self):
        """立直できる手番で打牌を選んだ記録を、立直を選んだことに書き換える。"""

        def declare(decision):
            seat = decision["chosen"]["actor"]
            decision["chosen"] = {"actor": seat, "kind": "riichi"}

        document = self._changed_at(
            lambda _, item: (
                type(item.chosen) is DiscardAction
                and any(type(x) is RiichiAction for x in item.decision.legal_actions)
            ),
            declare,
        )
        with self.assertRaisesRegex(TeacherStop, "the next line"):
            read_record(document)

    def test_a_used_up_riichi_is_not_supplied(self):
        """段階Bでは0を補う形（全欠落と一部欠落）も、段階Cの問い合わせでは止まる。"""
        for drawn in ("N", "6p"):
            script = script_of(kan_log(drawn, (drawn, True, False)))
            found = ask_seat(script, FakeLogTeacher(script), **SECONDS)
            self.assertEqual(sum(bool(a.supplied) for a in found.answers), 1)
            strict = replace(script, supplies=False)
            with self.subTest(drawn=drawn), self.assertRaises(TeacherStop) as caught:
                ask_seat(strict, FakeLogTeacher(strict), **SECONDS)
            self.assertEqual(caught.exception.reason, "action_mismatch")

    def test_a_closed_seat_plays_no_more(self):
        seat = OwnSeat(SEATS[0], RandomPolicy(random.Random(0), 0.0))
        # 最初の手番の前に半荘が終わった席は、判断のない記録になる
        empty = seat.close()
        self.assertEqual((len(empty.lines), empty.decisions), (2, ()))
        self.assertEqual(read_record(empty.to_document()), empty)
        with self.assertRaises(TeacherStop):
            seat(None, ())
        with self.assertRaises(TeacherStop):
            seat.close()


def _own(record):
    """自席の行の種類。"""
    for text in record.lines:
        event = json.loads(text)
        if event.get("actor") == record.seat:
            yield event["type"], Seat(record.seat)


def _without_a_riichi(found: list) -> list:
    gone = next(x for x in found if x["type"] == "reach_dahai")
    return sorted(
        (x for x in found if x != gone), key=lambda x: x["type"] == "reach_dahai"
    )


if __name__ == "__main__":
    unittest.main()
