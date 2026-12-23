"""接続の確認の道具（``scripts/check_miai_teacher_connection.py``）の試験。

正しく答える偽botと、1か所だけ壊した偽botを渡す。Miaiのコード・重み・実行物は使わない。
"""

import contextlib
import functools
import importlib.util
import io
import itertools
import json
import tempfile
import threading
import time
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _miai_teacher_positions as positions
from _engine_aabb_protocol_fixtures import ARENA_REVISION
from _miai_teacher_fake_analysis import analysis_line, answers, recorded, riichi_first
from _miai_teacher_fake_bot import digest
from _miai_teacher_fixtures import BOT, KIND, InProcessBot, encode, needs_stage_a_engine
from lisjong_engine.action_descriptor import DiscardActionDescriptor as Discard
from lisjong_engine.action_descriptor import RiichiActionDescriptor

from lisjong_arena._artifact_io import canonical_json_text
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.rules import ENGINE_REVISION

REPOSITORY = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_miai_teacher_connection",
    REPOSITORY / "scripts" / "check_miai_teacher_connection.py",
)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

# 局面の全体。変わる時は、確かめる内容が変わったことを確かめてから直す
POSITIONS_SHA256 = "7c738b6e9c52852c5649a93fc4ff26d06b4e03033e2a794c583b777701672974"
CHOICES, LINES = 1_929, 13_349


@functools.cache
def fixed() -> list:
    return positions.fixed_scripts()


@functools.cache
def every() -> list:
    return [*fixed(), *positions.random_scripts()]


class ScriptedBot(InProcessBot):
    """``SandboxedBot`` の代わり。渡された行の列ごとに、決まった答えを返す。"""

    def __init__(self, bot, seat, owner, bots, run):
        super().__init__(bot, seat, owner)
        self.argv, self.bots, self.run = bot.argv, bots, run

    def exchange(self, line, deadline):
        super().exchange(line, deadline)
        listing, reply = self.bots.known[self.seat][digest(self.lines)]
        answer = listing if "--analyze" in self.argv else reply
        answer = self.bots.change(self.run, len(self.lines) - 1, answer)
        if isinstance(answer, bytes):
            return answer
        return json.dumps(answer, separators=(",", ":")).encode()


class Bots:
    """隔離したbotの代わりに :class:`ScriptedBot` を起動する。

    ``change(run, index, answer)`` で答えを変える。``run`` は、何番目に起動したbotか。
    """

    def __init__(self, scripts, order=lambda found: found, change=None):
        self.change = change or (lambda run, index, answer: answer)
        self.created = []
        self.known = {seat: {} for seat in range(4)}
        self._lock = threading.Lock()
        for script in scripts:
            self.known[script.seat] |= recorded(script, order)

    def __call__(self, bot, seat, owner):
        with self._lock:
            running = ScriptedBot(bot, seat, owner, self, len(self.created))
            self.created.append(running)
        return running


def examine(scripts, bots, scope=None, *, started=None, units=()) -> dict:
    """道具の報告。``units`` は、最後に見つかる残ったservice。"""
    with mock.patch.object(tool, "teacher_units", return_value=list(units)):
        return tool.examine(
            BOT,
            scripts,
            scope,
            arena_revision=ARENA_REVISION,
            started=time.monotonic() if started is None else started,
            launch=bots,
        )


class Clock:
    """道具から見える時計。``skip`` で進める。"""

    def __init__(self):
        self.skipped = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.skipped

    def skip(self, seconds: float) -> None:
        self.skipped += seconds


# ---------------------------------------------------------------------------


@needs_stage_a_engine
class PositionsTest(unittest.TestCase):
    def test_every_fixed_position_is_reached(self):
        """最後に聞かれた場面が、ルールの比較と同じ局面・同じ合法手であること。"""
        scripts = {(script.name, script.seat): script for script in fixed()}
        known = {name: position for name, (position, _, _) in positions.KNOWN.items()}
        for name, position in (known | positions.OTHERS).items():
            with self.subTest(name=name):
                compared, seat = position(positions.stage_a_rules())
                engine, _ = compared.options()[seat]
                script = scripts[name, positions.SEATS.index(seat)]
                asked = [step for step in script.steps if step.options]
                last = {positions.label(option) for option in asked[-1].options}
                self.assertEqual(last - {"pass"}, set(engine))

    def test_the_other_positions_agree_too(self):
        for name, position in positions.OTHERS.items():
            with self.subTest(name=name):
                compared, seat = position(positions.stage_a_rules())
                engine, miai = compared.options()[seat]
                self.assertEqual(set(engine), miai)
                self.assertFalse(compared.differences)

    def test_the_riichi_discards_are_those_of_the_next_question(self):
        """コピーで立直した時の宣言牌が、実際に立直した後の合法手と同じこと。"""
        declared = Counter()
        for script in every():
            for step, after in itertools.pairwise(script.steps):
                kinds = {type(option) for option in step.options}
                self.assertEqual(
                    bool(step.declarations), RiichiActionDescriptor in kinds
                )
                asked = after.observation is not None
                follows = (
                    asked and after.observation.decision_kind is KIND.RIICHI_DISCARD
                )
                if follows:
                    self.assertEqual(after.options, step.declarations)
                declared[bool(step.declarations), follows] += 1
        self.assertGreater(declared[True, True], 0)
        self.assertGreater(declared[True, False], 0)

    def test_only_full_walls_are_used(self):
        for script in every():
            starts = [i for i, s in enumerate(script.steps) if "start_kyoku" in s.line]
            self.assertTrue(starts)
            for step in script.choices:
                self.assertLessEqual(step.observation.remaining_live_wall_count, 69)
        rounds = Counter()
        for script in every():
            if script.name.startswith("random") and script.seat == 0:
                name = script.name.rsplit(" ", 1)[0]
                rounds[name] += sum('"start_kyoku"' in s.line for s in script.steps)
        self.assertEqual(set(rounds.values()), {positions.RANDOM_ROUNDS})
        self.assertEqual(len(rounds), len(positions.STYLES) + 1)


@needs_stage_a_engine
class AgreementTest(unittest.TestCase):
    def test_a_correct_bot_passes_every_position(self):
        """局面の全体を固定する。生成が変われば、確かめた内容も変わる。"""
        bots = Bots(every())
        report = examine(every(), bots, "a.scope")
        self.assertTrue(report["passed"], report["stopped"])
        self.assertEqual(report["positions_sha256"], POSITIONS_SHA256)
        self.assertEqual((report["choices"], report["lines"]), (CHOICES, LINES))
        self.assertLessEqual(positions.REQUIRED, set(report["covered"]))
        self.assertEqual(report["engine_revision"], ENGINE_REVISION)
        self.assertEqual(report["bot"], BOT.to_document())
        self.assertGreater(report["cpu_microseconds"], 0)
        self.assertGreater(report["memory_peak_bytes"], 1_000)
        self.assertEqual(len(bots.created), 3 * len(every()))
        for bot in bots.created:
            self.assertTrue(bot.closed and bot.finished)
            self.assertEqual(bot.owner, "a.scope")
        modes = Counter(bot.argv for bot in bots.created)
        listing = (*BOT.argv, "--analyze", "--top-k", "256")
        self.assertEqual(modes, {BOT.argv: 2 * len(every()), listing: len(every())})

    def test_a_bot_that_declares_riichi_passes(self):
        """bot自身が立直を選んだ時は、次の行で宣言牌を答える。"""
        scripts = [riichi_script()]
        bots = Bots(scripts, riichi_first)
        used = tool.Check(BOT, None, time.monotonic(), bots).run(scripts)
        self.assertEqual(len(used), 1)


def riichi_script():
    """宣言牌の候補が2つ以上ある立直と、見送りだけの場面を含む、いちばん短い行の列。"""
    found = [
        script
        for script in every()
        if _choice_of_riichi_discard(script)
        and any(step.options and not step.has_choice for step in script.steps)
    ]
    return min(found, key=lambda script: len(script.steps))


def _choice_of_riichi_discard(script) -> int | None:
    for index, step in enumerate(script.steps):
        asked = step.observation is not None
        if asked and step.observation.decision_kind is KIND.RIICHI_DISCARD:
            if len(step.options) > 1:
                return index
    return None


def edited(**values):
    return lambda answer: {**answer, **values}


def relisted(edit):
    """並べる手だけを変える。返答は先頭の手のまま。"""

    def change(answer):
        before = [item["mjai"] for item in answer["top_k"]]
        after = edit(list(before))
        return analysis_line(answer["reply"] if after else None, after)

    return change


SILENT = analysis_line(None, [])


@needs_stage_a_engine
class FaultTest(unittest.TestCase):
    """1か所だけ違う答えで、必ず止まる。"""

    @classmethod
    def setUpClass(cls):
        cls.script = script = riichi_script()
        steps = script.steps
        cls.declared = _choice_of_riichi_discard(script)
        cls.riichi = cls.declared - 1
        kinds = [
            None if s.observation is None else s.observation.decision_kind
            for s in steps
        ]
        cls.turn = next(
            i
            for i, s in enumerate(steps)
            if kinds[i] is KIND.TURN
            and len(s.options) > 2
            and RiichiActionDescriptor not in map(type, s.options)
        )
        cls.unasked = kinds.index(None, 1)
        cls.only_pass = next(
            i for i, s in enumerate(steps) if kinds[i] and not s.has_choice
        )
        cls.table = answers(script, riichi_first)

    def _stop(self, number, index, edit) -> TeacherStop:
        def change(run, line, answer):
            return edit(answer) if (run, line) == (number, index) else answer

        bots = Bots([self.script], riichi_first, change)
        with self.assertRaises(TeacherStop) as caught:
            tool.Check(BOT, None, time.monotonic(), bots).run([self.script])
        self.assertTrue(all(bot.closed for bot in bots.created))
        self.assertEqual(len(bots.created), number + 1, "it stopped in another run")
        return caught.exception

    def _assert_stops(self, reason, number, index, edit):
        stop = self._stop(number, index, edit)
        self.assertEqual(stop.reason, reason, stop.detail)

    def test_the_list_must_be_the_same_in_both_directions(self):
        seat, turn = self.script.seat, self.turn
        stranger = {"type": "ankan", "actor": seat, "consumed": ["P"] * 4}
        for name, reason, edit in (
            ("missing", "action_mismatch", lambda found: found[:-1]),
            ("twice", "action_mismatch", lambda found: [*found, found[-1]]),
            ("replaced", "action_mismatch", lambda found: [*found[:-1], found[0]]),
            ("illegal", "illegal_action", lambda found: [*found, stranger]),
        ):
            with self.subTest(name=name):
                self._assert_stops(reason, 0, turn, relisted(edit))
        self._assert_stops("action_mismatch", 0, turn, lambda _: SILENT)

    def test_it_must_be_silent_without_a_choice(self):
        discard = self.table[self.turn][0]
        for name, index in {"unasked": self.unasked, "pass": self.only_pass}.items():
            for reply in (discard, {"type": "none"}):
                with self.subTest(name=name, reply=reply["type"]):
                    self._assert_stops(
                        "unexpected_action", 0, index, edited(acted=True, reply=reply)
                    )

    def test_the_reply_is_the_first_listed_action(self):
        last = self.table[self.turn][1][-1]
        self._assert_stops("reply_mismatch", 0, self.turn, edited(reply=last))
        chosen = self.table[self.declared][0]
        others = [x for x in self.table[self.riichi][1] if x["type"] == "reach_dahai"]
        other = {**others[1], "type": "dahai"}
        self.assertNotEqual(other, chosen)
        self._assert_stops("reply_mismatch", 0, self.declared, edited(reply=other))
        self._assert_stops("reply_mismatch", 0, self.declared, lambda _: SILENT)
        listed = analysis_line(chosen, [chosen])
        self._assert_stops("reply_mismatch", 0, self.declared, lambda _: listed)

    def test_the_game_gives_the_same_answer_twice(self):
        last = self.table[self.turn][1][-1]
        self._assert_stops("reply_mismatch", 1, self.turn, lambda _: last)
        self._assert_stops("nondeterministic_reply", 2, self.turn, lambda _: last)

        def spaced(answer):
            return json.dumps(answer).encode()

        self._assert_stops("nondeterministic_reply", 2, self.turn, spaced)
        stop = self._stop(2, self.turn, lambda _: last)
        shown = stop.context["lines"][-2:]
        line = self.script.steps[self.turn].line
        self.assertEqual((shown[0], json.loads(shown[1])), (line, last))
        self.assertIn(self.table[self.turn][0]["pai"], stop.detail)
        # 残すのは、止まった回の行だけ
        self.assertEqual(len(self._stop(2, 1, spaced).context["lines"]), 4)

    def test_a_malformed_list_is_refused(self):
        def without(name):
            return lambda answer: {k: v for k, v in answer.items() if k != name}

        first = analysis_line(*self.table[self.turn])["top_k"][0]
        for name, edit in {
            "not json": lambda _: b"mikiri",
            "not utf-8": lambda _: b"\xff",
            "not an object": lambda _: [],
            "repeated key": lambda _: b'{"acted":false,"acted":false}',
            "missing field": without("frames_consumed"),
            "new field": edited(outcome=[]),
            "no list": edited(top_k=None),
            "no mjai": edited(top_k=[{**first, "mjai": None}]),
            "new item field": edited(top_k=[{**first, "outcome": []}]),
            "acted without a reply": edited(reply=None),
            "a reply without acting": edited(acted=False),
            "a list without a reply": edited(acted=False, reply=None),
        }.items():
            with self.subTest(name=name):
                self._assert_stops("malformed_analysis", 0, self.turn, edit)

    def test_the_place_is_reported(self):
        stop = self._stop(0, self.turn, relisted(lambda found: found[:-1]))
        self.assertEqual(stop.context["position"], self.script.name)
        self.assertEqual(stop.context["seat"], self.script.seat)
        lines = stop.context["lines"]
        self.assertLessEqual(len(lines), tool.SHOWN_LINES)
        self.assertEqual(lines[-2], self.script.steps[self.turn].line)
        missing = positions.label(self._last_option())
        self.assertIn(missing, stop.detail)

    def _last_option(self):
        step, last = self.script.steps[self.turn], self.table[self.turn][1][-1]
        return next(x for x in step.options if encode(x, step.observation) == last)


def riichi_last(found: list[dict]) -> list[dict]:
    return sorted(found, key=lambda action: action["type"] == "reach_dahai")


@needs_stage_a_engine
class RiichiTest(unittest.TestCase):
    """宣言牌の一覧。合成側がその手番で立直しなくても、違いを見逃さない。"""

    def _turn(self, declared: bool, red: bool = False):
        """立直できて、合成側が立直した（しなかった）、いちばん短い行の列と手番。

        宣言牌の候補は2つ以上あり、宣言牌にできない打牌もある。
        """
        found = []
        for script in every():
            for index, step in enumerate(script.steps[:-1]):
                after = script.steps[index + 1].observation
                follows = after and after.decision_kind is KIND.RIICHI_DISCARD
                discards = {x for x in step.options if type(x) is Discard}
                if bool(follows) is not declared or len(step.declarations) < 2:
                    continue
                if red and not any(x.tile.is_red for x in step.declarations):
                    continue
                if set(step.declarations) < discards:
                    found.append((len(script.steps), script.name, script, index))
        *_, script, index = min(found, key=lambda item: item[:2])
        return script, index

    def _assert_stops(self, reasons, script, index, edit):
        def change(run, line, answer):
            return edit(answer) if (run, line) == (0, index) else answer

        # botは普通の打牌を選ぶ。立直の候補の違いは、一覧からしか分からない
        bots = Bots([script], riichi_last, change)
        with self.assertRaises(TeacherStop) as caught:
            tool.Check(BOT, None, time.monotonic(), bots).run([script])
        self.assertIn(caught.exception.reason, reasons, caught.exception.detail)
        self.assertEqual(len(bots.created), 1)
        last = caught.exception.context["lines"][-2]
        self.assertEqual(last, script.steps[index].line, "it stopped at another line")

    def test_the_discards_must_be_the_same_at_every_riichi_turn(self):
        def riichi(found):
            return [x for x in found if x["type"] == "reach_dahai"]

        def others(found):
            return [x for x in found if x["type"] != "reach_dahai"]

        def another(found):
            tiles = {(x["pai"], x["tsumogiri"]) for x in riichi(found)}
            wrong = next(
                x
                for x in found
                if x["type"] == "dahai" and (x["pai"], x["tsumogiri"]) not in tiles
            )
            return [*found, {**wrong, "type": "reach_dahai"}]

        def changed(name, value):
            def edit(found):
                last = found[-1]
                return [*found[:-1], {**last, name: value(last[name])}]

            return edit

        mismatch, illegal = ("action_mismatch",), ("illegal_action",)
        for declared in (False, True):
            script, index = self._turn(declared)
            seat = script.seat
            bare = {"type": "reach", "actor": seat}
            for name, reasons, edit in (
                ("missing", mismatch, lambda found: found[:-1]),
                ("twice", mismatch, lambda found: [*found, found[-1]]),
                ("replaced", mismatch, lambda found: [*found[:-1], riichi(found)[0]]),
                ("not ready", illegal, another),
                ("no riichi", mismatch, others),
                ("only reach", mismatch, lambda found: [*others(found), bare]),
                ("reach too", mismatch, lambda found: [*found, bare]),
                ("seat", ("malformed_reply",), changed("actor", lambda x: x ^ 1)),
                # 手出しとツモ切りの両方が候補なら、違法ではなく重複になる
                ("held", mismatch + illegal, changed("tsumogiri", lambda x: not x)),
            ):
                with self.subTest(declared=declared, name=name):
                    self._assert_stops(reasons, script, index, relisted(edit))

    def test_a_red_five_is_not_a_plain_five(self):
        def plain(found):
            return [
                {**x, "pai": x["pai"].removesuffix("r")}
                if x["type"] == "reach_dahai"
                else x
                for x in found
            ]

        script, index = self._turn(False, red=True)
        reasons = ("action_mismatch", "illegal_action")
        self._assert_stops(reasons, script, index, relisted(plain))

    def test_a_riichi_without_a_legal_one_is_refused(self):
        script, _ = self._turn(True)
        index = next(
            i
            for i, step in enumerate(script.steps)
            if step.has_choice
            and not step.declarations
            and step.observation.decision_kind is KIND.TURN
        )

        def edit(found):
            discard = next(x for x in found if x["type"] == "dahai")
            return [*found, {**discard, "type": "reach_dahai"}]

        self._assert_stops(("illegal_action",), script, index, relisted(edit))


@needs_stage_a_engine
class AddedKanTest(unittest.TestCase):
    def test_the_added_kan_names_its_own_pon(self):
        """ポンが2つある時、別のポンの牌を並べた加槓は受け付けない。"""
        script = next(
            script
            for script in fixed()
            if script.name == "added kan with another pon" and script.seat == 0
        )
        index = max(i for i, step in enumerate(script.steps) if step.has_choice)
        kans = [x for x in answers(script)[index][1] if x["type"] == "kakan"]
        self.assertEqual(
            sorted((x["pai"], sorted(x["consumed"])) for x in kans),
            [("5m", ["5m", "5m", "5mr"]), ("P", ["P", "P", "P"])],
        )
        for wrong in (["P"] * 3, ["5m"] * 3):

            def change(run, line, answer, wrong=wrong):
                if (run, line) != (0, index):
                    return answer
                return relisted(
                    lambda found: [
                        {**x, "consumed": wrong}
                        if x.get("pai") == "5m" and x in kans
                        else x
                        for x in found
                    ]
                )(answer)

            with self.subTest(wrong=wrong):
                bots = Bots([script], change=change)
                with self.assertRaisesRegex(TeacherStop, "malformed_reply.*own pon"):
                    tool.Check(BOT, None, time.monotonic(), bots).run([script])


@needs_stage_a_engine
class WholeRunTest(unittest.TestCase):
    def test_one_failure_stops_the_other_seats(self):
        scripts = fixed()

        def change(run, index, answer):
            return b"broken" if (run, index) == (0, 3) else answer

        bots = Bots(scripts, change=change)
        with self.assertRaises(TeacherStop) as caught:
            tool.Check(BOT, None, time.monotonic(), bots).run(scripts)
        self.assertEqual(caught.exception.reason, "malformed_analysis")
        # 最初の数行で止まる。止めなければ、ほかの席の分をすべて（3回ずつ）起動する
        self.assertLess(len(bots.created), len(scripts))
        self.assertTrue(all(bot.closed for bot in bots.created))

    def test_the_reason_is_the_failure_and_not_the_cancelled_seat(self):
        """先に頼んだ席が、後の席の失敗で取り消された時も、元の理由を報告する。"""
        scripts, broken = fixed()[:2], threading.Event()

        def change(run, index, answer):
            if index != 3:
                return answer
            if bots.created[run].lines[1].decode() == scripts[0].steps[1].line:
                broken.wait(10)
                time.sleep(0.2)
                return answer
            broken.set()
            return b"broken"

        bots = Bots(scripts, change=change)
        with self.assertRaises(TeacherStop) as caught:
            tool.Check(BOT, None, time.monotonic(), bots).run(scripts)
        self.assertEqual(caught.exception.reason, "malformed_analysis")
        self.assertEqual(caught.exception.context["seat"], scripts[1].seat)
        self.assertEqual(len(bots.created), 2)

    def test_a_failure_is_reported_with_its_place(self):
        """隔離の側が付けた情報も、場所と一緒に残す。"""

        def change(run, index, answer):
            if index == 3:
                raise TeacherStop("reply_timeout", "no line", unit="a.service")
            return answer

        bots = Bots(fixed()[:1], change=change)
        with mock.patch.object(tool, "REQUIRED", frozenset()):
            report = examine(fixed()[:1], bots, units=["lisjong-teacher-1.service"])
        self.assertFalse(report["passed"])
        stopped, left = json.loads(canonical_json_text(report))["stopped"]
        self.assertEqual(left["reason"], "leftover_units")
        lines = stopped.pop("lines")
        self.assertEqual(lines[-1], fixed()[0].steps[3].line)
        expected = {"detail": "no line", "reason": "reply_timeout", "unit": "a.service"}
        place = {"position": fixed()[0].name, "seat": fixed()[0].seat}
        self.assertEqual(stopped, expected | place)

    def test_a_missing_situation_fails_before_any_bot_starts(self):
        bots = Bots(fixed())
        report = examine(fixed(), bots)
        self.assertFalse(report["passed"])
        (stopped,) = report["stopped"]
        self.assertEqual(stopped["reason"], "missing_positions")
        self.assertIn("ankan: red", stopped["detail"])
        self.assertEqual(bots.created, [])

    def test_a_question_with_only_a_pass_does_not_count(self):
        only = [
            replace(script, steps=tuple(s for s in script.steps if not s.has_choice))
            for script in fixed()
        ]
        with mock.patch.object(tool, "REQUIRED", frozenset({"pass"})):
            tool.coverage(fixed())
            with self.assertRaisesRegex(TeacherStop, "missing_positions"):
                tool.coverage(only)


@needs_stage_a_engine
class TimeLimitTest(unittest.TestCase):
    """上限は、局面を作る前から、残ったbotを調べ終わるまでの全体にかかる。"""

    def setUp(self):
        self.clock = Clock()
        self.enterContext(mock.patch.object(tool, "time", self.clock))
        self.enterContext(mock.patch.object(tool, "REQUIRED", frozenset()))
        self.scripts = fixed()[:1]

    def _reasons(self, bots, started=None) -> list[str]:
        started = self.clock.monotonic() if started is None else started
        report = examine(self.scripts, bots, started=started)
        self.assertEqual(report["passed"], not report["stopped"])
        return [stopped["reason"] for stopped in report["stopped"]]

    def test_no_bot_starts_after_the_limit(self):
        bots = Bots(self.scripts)
        started = self.clock.monotonic() - tool.LIMIT_SECONDS
        self.assertEqual(self._reasons(bots, started), ["time_limit"] * 2)
        self.assertEqual(bots.created, [])
        self.assertEqual(self._reasons(bots, started + 60), [])

    def test_an_answer_after_the_limit_fails_on_any_line_of_any_run(self):
        last = len(self.scripts[0].steps) - 1
        for number, line in ((0, 0), (0, last), (1, last), (2, 3), (2, last)):

            def change(run, index, answer, place=(number, line)):
                if (run, index) == place:
                    self.clock.skip(tool.LIMIT_SECONDS)
                return answer

            with self.subTest(run=number, line=line):
                bots = Bots(self.scripts, change=change)
                self.assertEqual(self._reasons(bots), ["time_limit"] * 2)
                self.assertEqual(len(bots.created), number + 1)
                self.assertTrue(all(bot.closed for bot in bots.created))

    def test_the_end_of_the_run_counts_too(self):
        """最後のbotの終了と、残ったbotの確認の間に上限を過ぎても、成功にしない。"""

        def slowly(*_):
            self.clock.skip(tool.LIMIT_SECONDS)
            return []

        with mock.patch.object(ScriptedBot, "finish", slowly):
            self.assertIn("time_limit", self._reasons(Bots(self.scripts)))
        with mock.patch.object(ScriptedBot, "__exit__", slowly):
            self.assertIn("time_limit", self._reasons(Bots(self.scripts)))
        with mock.patch.object(tool, "teacher_units", slowly):
            report = tool.examine(
                BOT,
                self.scripts,
                None,
                arena_revision=ARENA_REVISION,
                started=self.clock.monotonic(),
                launch=Bots(self.scripts),
            )
        self.assertFalse(report["passed"])
        self.assertEqual([x["reason"] for x in report["stopped"]], ["time_limit"])
        self.assertGreater(report["seconds"], tool.LIMIT_SECONDS)

    def test_a_wait_ends_at_the_limit(self):
        deadlines = []

        class Waiting(ScriptedBot):
            def exchange(self, line, deadline):
                deadlines.append(deadline)
                return super().exchange(line, deadline)

        started = self.clock.monotonic() - tool.LIMIT_SECONDS + 20
        with mock.patch(f"{__name__}.ScriptedBot", Waiting):
            self.assertEqual(self._reasons(Bots(self.scripts), started), [])
        self.assertEqual(set(deadlines), {started + tool.LIMIT_SECONDS})

    def test_a_reply_that_never_comes_is_reported_as_the_limit(self):
        def change(run, index, answer):
            self.clock.skip(tool.LIMIT_SECONDS)
            raise TeacherStop("reply_timeout", "no line")

        bots = Bots(self.scripts, change=change)
        self.assertEqual(self._reasons(bots), ["time_limit"] * 2)


class CommandTest(unittest.TestCase):
    """command。対局も局面の生成もしない。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name, "report.json")
        self.units = []
        values = {
            "_live_head": lambda: ARENA_REVISION,
            "_vcs_revision": lambda name: ENGINE_REVISION,
            "examine": mock.Mock(return_value={"passed": True, "bot": {}}),
            "fixed_scripts": self._positions,
            "own_scope": lambda: "a.scope",
            "random_scripts": lambda: ["random"],
            "read_bot": lambda path: BOT,
            "teacher_units": lambda: self.units,
        }
        self.enterContext(mock.patch.multiple(tool, **values))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def _positions(self) -> list[str]:
        self.built = time.monotonic()
        return ["fixed"]

    def _main(self) -> int:
        return tool.main(["--bot", "bot.json", "--output", str(self.output)])

    def test_the_result_is_written_once(self):
        self.assertEqual(self._main(), 0)
        (positional, named) = tool.examine.call_args
        self.assertEqual(positional, (BOT, ["fixed", "random"], "a.scope"))
        self.assertEqual(named.pop("arena_revision"), ARENA_REVISION)
        self.assertLess(named.pop("started"), self.built)
        self.assertEqual(named, {})
        self.assertTrue(json.loads(self.output.read_text())["passed"])
        with self.assertRaisesRegex(SystemExit, "already there"):
            self._main()
        tool.examine.assert_called_once()

    def test_a_failure_is_written_too(self):
        tool.examine.return_value = {"passed": False, "bot": {}}
        self.assertEqual(self._main(), 1)
        self.assertFalse(json.loads(self.output.read_text())["passed"])

    def test_nothing_starts_in_a_wrong_environment(self):
        self.units = ["lisjong-teacher-1.service"]
        with self.assertRaisesRegex(SystemExit, "still there"):
            self._main()
        self.units = []
        with mock.patch.object(tool, "_vcs_revision", lambda name: "0" * 40):
            with self.assertRaisesRegex(SystemExit, "stage A needs"):
                self._main()
        tool.examine.assert_not_called()
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
