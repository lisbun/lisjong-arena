"""教師bot（Miai B）へ渡すイベント列と、返答の対応付け（lisjong-project#155 T1 段階A）。

``RealEngineTest`` だけが実engineを使う。botは自作の偽botで、Miaiのコード・重みは使わない。
"""

import itertools
import json
import random
import unittest
from collections import Counter

from _miai_teacher_fixtures import (
    KIND,
    E,
    InProcessBot,
    N,
    S,
    W,
    encode,
    needs_stage_a_engine,
    observe,
    tiles,
)
from lisjong_engine import action_descriptor as actions
from lisjong_engine.driver import run_hanchan
from lisjong_engine.match_state import MatchState
from lisjong_engine.public_state import PublicMeld, PublicMeldType
from lisjong_engine.round_progress import (
    DiscardProgress,
    DoraIndicatorRevealedProgress,
    KanConfirmedProgress,
    KanDeclaredProgress,
    MeldCalledProgress,
    RiichiDeclaredProgress,
    RiichiEstablishedProgress,
    RiichiFailedProgress,
)

from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.mjai_replies import (
    parse_reply,
    require_no_action,
    select_action,
)
from lisjong_arena.miai_teacher.mjai_stream import (
    SEAT_INDEX,
    SEATS,
    SeatEventStream,
    require_visible,
)
from lisjong_arena.miai_teacher.rules import stage_a_rules
from lisjong_arena.miai_teacher.seat import TeacherSeat, require_same_replies
from lisjong_arena.miai_teacher.tiles import tile_from_name, tile_name

HAND = "1m 2m 3m 4p 5p 6p 7s 8s 9s E E S W"
RIVER_1P = [("1p", True, False)]
_SUITED = [f"{rank}{suit}" for suit in "mps" for rank in range(1, 10)]
ALL_TILES = [*_SUITED, "5mr", "5pr", "5sr", *"ESWNPFC"]


def tile(name):
    return tile_from_name(name)


def discard(seat, name, tsumogiri=True):
    return DiscardProgress(seat, tile(name), tsumogiri)


def meld(kind, names, source=None, called=None):
    return PublicMeld(
        PublicMeldType[kind],
        tiles(names),
        source,
        None if called is None else tile(called),
    )


def kinds(events):
    return [event["type"] for event in events]


class TileTest(unittest.TestCase):
    def test_all_37_tiles_round_trip(self):
        self.assertEqual(len(ALL_TILES), 37)
        self.assertEqual([tile_name(tile(name)) for name in ALL_TILES], ALL_TILES)

    def test_other_names_are_rejected(self):
        for name in ("?", "0m", "10m", "5zr", "1mr", "e", "", None, 1, ["1m"]):
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                tile_from_name(name)


class EventStreamTest(unittest.TestCase):
    def test_dealer_starts_with_the_dealt_hand_and_the_own_draw(self):
        stream = SeatEventStream(E)
        events = stream.events_for(observe(E, KIND.TURN, HAND, drawn="5mr", wall=69))
        start, draw = events
        self.assertEqual(start["tehais"][0], HAND.split())
        self.assertEqual(start["tehais"][1:], [["?"] * 13] * 3)
        del start["tehais"]
        self.assertEqual(
            start,
            {
                "type": "start_kyoku",
                "bakaze": "E",
                "dora_marker": "9s",
                "kyoku": 1,
                "honba": 0,
                "kyotaku": 0,
                "oya": 0,
                "scores": [25_000] * 4,
            },
        )
        self.assertEqual(draw, {"type": "tsumo", "actor": 0, "pai": "5mr"})

    def test_another_seats_draw_is_hidden(self):
        stream = SeatEventStream(S)
        stream.on_delivery((discard(E, "1p", False),))
        events = stream.events_for(
            observe(
                S,
                KIND.DISCARD_REACTION,
                HAND,
                wall=69,
                rivers={E: [("1p", False, False)]},
            )
        )
        self.assertEqual(
            list(events[1:]),
            [
                {"type": "tsumo", "actor": 0, "pai": "?"},
                {"type": "dahai", "actor": 0, "pai": "1p", "tsumogiri": False},
            ],
        )

    def _riichi(self, stream):
        """親Eが1pで立直し、Sが反応を尋ねられるところまで。"""
        stream.on_delivery((discard(E, "1p"), RiichiDeclaredProgress(E, tile("1p"))))
        return stream.events_for(
            observe(
                S,
                KIND.DISCARD_REACTION,
                HAND,
                wall=69,
                rivers={E: [("1p", True, True)]},
            )
        )

    def test_riichi_is_announced_before_its_discard(self):
        events = self._riichi(SeatEventStream(S))
        self.assertEqual(kinds(events), ["start_kyoku", "tsumo", "reach", "dahai"])

    def test_riichi_is_accepted_before_the_call_that_takes_its_tile(self):
        # engineはMeldCalled -> RiichiEstablishedの順に渡す。MJAIでは成立が先
        stream = SeatEventStream(S)
        self._riichi(stream)
        pon = meld("PON", "1p 1p 1p", E, "1p")
        stream.on_delivery(
            (
                DoraIndicatorRevealedProgress(N, tile("4s")),
                MeldCalledProgress(W, pon),
                RiichiEstablishedProgress(E),
            )
        )
        stream.on_delivery((discard(W, "9m", False),))
        events = stream.events_for(
            observe(
                S,
                KIND.DISCARD_REACTION,
                HAND,
                wall=69,
                rivers={E: [("1p", True, True)], W: [("9m", False, False)]},
                melds={W: [pon]},
                dora="9s 4s",
                sticks=1,
                scores=(24_000, 25_000, 25_000, 25_000),
                established=(E,),
            )
        )
        self.assertEqual(kinds(events), ["reach_accepted", "dora", "pon", "dahai"])
        self.assertEqual(
            events[2],
            {
                "type": "pon",
                "actor": 2,
                "target": 0,
                "pai": "1p",
                "consumed": ["1p", "1p"],
            },
        )

    def test_a_round_that_starts_after_a_riichi_restores_scores_and_sticks(self):
        stream = SeatEventStream(S)
        stream.on_delivery(
            (
                discard(E, "1p"),
                RiichiDeclaredProgress(E, tile("1p")),
                RiichiEstablishedProgress(E),
            )
        )
        events = stream.events_for(
            observe(
                S,
                KIND.TURN,
                HAND,
                drawn="F",
                wall=68,
                rivers={E: [("1p", True, True)]},
                sticks=3,
                scores=(24_000, 25_000, 24_500, 23_500),
                established=(E,),
            )
        )
        self.assertEqual(events[0]["scores"], [25_000, 25_000, 24_500, 23_500])
        self.assertEqual(events[0]["kyotaku"], 2)
        self.assertEqual(
            kinds(events),
            ["start_kyoku", "tsumo", "reach", "dahai", "reach_accepted", "tsumo"],
        )

    def test_a_failed_riichi_is_not_accepted(self):
        stream = SeatEventStream(S)
        self._riichi(stream)
        stream.on_delivery((RiichiFailedProgress(E),))
        self.assertEqual(stream._round.apply(list(stream._facts)), [])

    def test_own_riichi_is_sent_when_the_declared_tile_is_asked(self):
        stream = SeatEventStream(E)
        stream.events_for(observe(E, KIND.TURN, HAND, drawn="W", wall=69))
        events = stream.events_for(
            observe(E, KIND.RIICHI_DISCARD, HAND, drawn="W", wall=69)
        )
        self.assertEqual(events, ({"type": "reach", "actor": 0},))
        stream.on_delivery(
            (
                discard(E, "S", False),
                RiichiDeclaredProgress(E, tile("S")),
                RiichiEstablishedProgress(E),
            )
        )
        stream.on_delivery((discard(S, "9p"),))
        events = stream.events_for(
            observe(
                E,
                KIND.DISCARD_REACTION,
                "1m 2m 3m 4p 5p 6p 7s 8s 9s E E W W",
                wall=68,
                rivers={E: [("S", False, True)], S: [("9p", True, False)]},
                sticks=1,
                scores=(24_000, 25_000, 25_000, 25_000),
                established=(E,),
            )
        )
        self.assertEqual(kinds(events), ["dahai", "reach_accepted", "tsumo", "dahai"])

    def test_closed_and_added_kans(self):
        stream = SeatEventStream(S)
        pon = meld("PON", "5m 5m 5mr", S, "5m")
        ankan = meld("ANKAN", "C C C C")
        kakan = meld("KAKAN", "5m 5m 5m 5mr", S, "5m")
        stream.on_delivery(
            (
                KanDeclaredProgress(E, ankan),
                KanConfirmedProgress(E, ankan),
                DoraIndicatorRevealedProgress(E, tile("1s")),
            )
        )
        stream.on_delivery((discard(E, "1p"),))
        first = observe(
            S,
            KIND.TURN,
            HAND,
            drawn="5m",
            wall=67,
            rivers={E: RIVER_1P},
            melds={E: [ankan]},
            dora="9s 1s",
        )
        events = stream.events_for(first)
        self.assertEqual(
            kinds(events),
            ["start_kyoku", "tsumo", "ankan", "dora", "tsumo", "dahai", "tsumo"],
        )
        self.assertEqual(events[2]["consumed"], ["C"] * 4)

        # Sの5mをWがポンし、同じ5mを後で加槓する
        stream.on_delivery((discard(S, "5m"),))
        stream.on_delivery((MeldCalledProgress(W, pon),))
        stream.on_delivery((discard(W, "9m", False),))
        for seat, name in ((N, "9m"), (E, "9m")):
            stream.on_delivery((discard(seat, name),))
        rivers = {
            E: [*RIVER_1P, ("9m", True, False)],
            S: [("5m", True, False)],
            W: [("9m", False, False)],
            N: [("9m", True, False)],
        }
        common = {"rivers": rivers, "dora": "9s 1s"}
        stream.events_for(
            observe(
                S,
                KIND.TURN,
                HAND,
                drawn="9p",
                wall=64,
                melds={E: [ankan], W: [pon]},
                **common,
            )
        )
        stream.on_delivery((discard(S, "9p"),))
        rivers[S].append(("9p", True, False))
        stream.on_delivery((KanDeclaredProgress(W, kakan),))
        events = stream.events_for(
            observe(
                S,
                KIND.KAKAN_REACTION,
                HAND,
                wall=63,
                melds={E: [ankan], W: [pon]},
                **common,
            )
        )
        self.assertEqual(
            events[-1],
            {
                "type": "kakan",
                "actor": 2,
                "pai": "5m",
                "consumed": ["5m", "5m", "5mr"],
            },
        )
        stream.on_delivery(
            (
                KanConfirmedProgress(W, kakan),
                DoraIndicatorRevealedProgress(W, tile("2s")),
            )
        )
        stream.on_delivery((discard(W, "8p"),))
        rivers[W].append(("8p", True, False))
        events = stream.events_for(
            observe(
                S,
                KIND.DISCARD_REACTION,
                HAND,
                wall=62,
                rivers=rivers,
                dora="9s 1s 2s",
                melds={E: [ankan], W: [kakan]},
            )
        )
        self.assertEqual(kinds(events), ["dora", "tsumo", "dahai"])

    def test_the_dora_of_an_open_kan_comes_before_the_call_of_its_discard(self):
        stream = SeatEventStream(S)
        kan = meld("DAIMINKAN", "C C C C", E, "C")
        pon = meld("PON", "E E E", W, "E")
        rivers = {E: [("C", True, False)], W: [("E", True, False)]}
        stream.on_delivery((discard(E, "C"),))
        stream.on_delivery((MeldCalledProgress(W, kan),))
        stream.on_delivery((discard(W, "E"),))
        common = {"wall": 68, "rivers": rivers}
        before = observe(S, KIND.DISCARD_REACTION, HAND, melds={W: [kan]}, **common)
        events = stream.events_for(before)
        # 大明槓のドラは、次の打牌がロンされないと決まるまで公開されない
        self.assertEqual(
            kinds(events),
            ["start_kyoku", "tsumo", "dahai", "daiminkan", "tsumo", "dahai"],
        )
        self.assertEqual(
            events[3],
            {
                "type": "daiminkan",
                "actor": 2,
                "target": 0,
                "pai": "C",
                "consumed": ["C"] * 3,
            },
        )
        self.assertEqual((events[4]["actor"], events[4]["pai"]), (2, "?"))
        # engineは、ドラの公開と、その打牌への鳴きを1回で配る
        stream.on_delivery(
            (DoraIndicatorRevealedProgress(W, tile("2s")), MeldCalledProgress(S, pon))
        )
        after = observe(
            S,
            KIND.TURN,
            HAND.replace("E E ", ""),
            dora="9s 2s",
            melds={W: [kan], S: [pon]},
            **common,
        )
        events = stream.events_for(after)
        # 返答を求める鳴きが最後になる
        self.assertEqual(kinds(events), ["dora", "pon"])

    def test_any_disagreement_with_the_observation_stops(self):
        correct = {"drawn": "F", "wall": 68, "rivers": {E: RIVER_1P}}
        for changes in (
            {"wall": 67},
            {"rivers": {E: [("1p", False, False)]}},
            {"rivers": {E: [("2p", True, False)]}},
            {"rivers": {}},
            {"dora": "9s 9s"},
            {"melds": {E: [meld("ANKAN", "C C C C")]}},
        ):
            with self.subTest(changes=changes):
                stream = SeatEventStream(S)
                stream.on_delivery((discard(E, "1p"),))
                values = {**correct, **changes}
                with self.assertRaisesRegex(TeacherStop, "event_stream_mismatch"):
                    stream.events_for(observe(S, KIND.TURN, HAND, **values))

        for changes in (
            {"hand": HAND.replace("1m", "2m")},
            {"sticks": 1},
            {"scores": (26_000, 24_000, 25_000, 25_000)},
        ):
            with self.subTest(changes=changes):
                stream = SeatEventStream(S)
                stream.on_delivery((discard(E, "1p"),))
                stream.events_for(observe(S, KIND.TURN, HAND, **correct))
                stream.on_delivery((discard(S, "F"), discard(W, "9m")))
                values = {
                    "hand": HAND,
                    "wall": 67,
                    "rivers": {
                        E: RIVER_1P,
                        S: [("F", True, False)],
                        W: [("9m", True, False)],
                    },
                    **changes,
                }
                with self.assertRaisesRegex(TeacherStop, "event_stream_mismatch"):
                    stream.events_for(
                        observe(S, KIND.DISCARD_REACTION, values.pop("hand"), **values)
                    )

    def test_another_seats_observation_is_rejected(self):
        with self.assertRaisesRegex(TeacherStop, "event_stream_mismatch"):
            SeatEventStream(S).events_for(
                observe(E, KIND.TURN, HAND, drawn="F", wall=69)
            )

    def test_visible_tiles_of_other_seats_are_never_sent(self):
        hidden = ["?"] * 13
        start = {
            "type": "start_kyoku",
            "bakaze": "E",
            "dora_marker": "1m",
            "honba": 0,
            "kyoku": 1,
            "kyotaku": 0,
            "oya": 0,
            "scores": [25_000] * 4,
            "tehais": [HAND.split(), hidden, hidden, hidden],
        }
        require_visible(start, 0)
        require_visible({"type": "tsumo", "actor": 0, "pai": "1m"}, 0)
        for event in (
            {**start, "tehais": [HAND.split(), ["1m", *hidden[1:]], hidden, hidden]},
            {"type": "tsumo", "actor": 1, "pai": "1m"},
        ):
            with self.assertRaisesRegex(TeacherStop, "hidden_information"):
                require_visible(event, 0)
        with self.assertRaisesRegex(TeacherStop, "hidden_information"):
            require_visible(start, 1)

    def test_unknown_events_and_extra_fields_are_never_sent(self):
        discard = {"type": "dahai", "actor": 1, "pai": "1m", "tsumogiri": True}
        require_visible(discard, 0)
        for event in (
            {**discard, "hand": ["1m"]},
            {"type": "dahai", "actor": 1, "pai": "1m"},
            {"type": "hora", "actor": 1, "uradora_markers": ["1m"]},
            {"type": "start_game", "seed": 1},
            {"actor": 1},
        ):
            with self.subTest(event=event):
                with self.assertRaisesRegex(TeacherStop, "hidden_information"):
                    require_visible(event, 0)


class ReplyTest(unittest.TestCase):
    def _turn(self, **changes):
        return observe(E, KIND.TURN, HAND, **{"drawn": "F", "wall": 69, **changes})

    def _reaction(self):
        return observe(S, KIND.DISCARD_REACTION, HAND, wall=69, rivers={E: RIVER_1P})

    def test_malformed_replies_are_rejected(self):
        good = '{"type":"dahai","actor":0,"pai":"1m","tsumogiri":false}'
        parse_reply(good, 0)
        for line in (
            "",
            "none",
            "[]",
            "null",
            '{"type":"start_game"}',
            '{"type":["none"]}',
            '{"actor":0}',
            '{"type":"none","actor":0}',
            '{"type":"none","type":"none"}',
            good.replace("false", "0"),
            good.replace("false", 'false,"q":1'),
            good.replace(',"tsumogiri":false', ""),
            good.replace('"actor":0', '"actor":1'),
            good.replace('"actor":0', '"actor":false'),
            good + good,
            '{"type":"hora","actor":0,"target":4,"pai":"1m"}',
            '{"type":"hora","actor":0,"target":"1","pai":"1m"}',
        ):
            with self.subTest(line=line):
                with self.assertRaisesRegex(TeacherStop, "malformed_reply"):
                    parse_reply(line, 0)

    def test_an_added_kan_names_the_pon_of_its_tile(self):
        """ポンが2つある時も、加える牌と同じ種類の、赤まで同じ3枚だけを受け付ける。"""
        melds = [
            meld("PON", "E E E", S, "E"),
            meld("PON", "5m 5m 5mr", S, "5m"),
            meld("CHI", "1p 2p 3p", N, "1p"),
        ]
        turn = self._turn(melds={E: melds})
        options = tuple(actions.KakanActionDescriptor(tile(x)) for x in ("E", "5m"))
        right = [["E"] * 3, ["5m", "5m", "5mr"]]
        for option, pai, consumed in zip(options, ("E", "5m"), right, strict=True):
            reply = {"type": "kakan", "actor": 0, "pai": pai, "consumed": consumed}
            self.assertEqual(encode(option, turn), {**reply, "consumed": consumed})
            self.assertIs(select_action(reply, turn, options), option)
            wrong = [names for names in right if names is not consumed]
            for names in (*wrong, ["5m"] * 3, ["P"] * 3, ["1p", "2p", "3p"]):
                with self.subTest(pai=pai, consumed=names):
                    with self.assertRaisesRegex(TeacherStop, "own pon of its tile"):
                        select_action({**reply, "consumed": names}, turn, options)

    def test_a_reply_selects_exactly_the_same_legal_action(self):
        options = (
            actions.PassActionDescriptor(tile("5m"), E),
            actions.RonActionDescriptor(tile("5m"), E),
            actions.ChiActionDescriptor(tile("5m"), tiles("4m 6m"), E),
            actions.ChiActionDescriptor(tile("5m"), tiles("6m 7m"), E),
            actions.PonActionDescriptor(tile("5m"), tiles("5m 5m"), E),
            actions.PonActionDescriptor(tile("5m"), tiles("5m 5mr"), E),
            actions.DaiminkanActionDescriptor(tile("5m"), tiles("5m 5m 5mr"), E),
        )
        for option in options:
            with self.subTest(option=option):
                reply = encode(option, self._reaction())
                self.assertIs(select_action(reply, self._reaction(), options), option)
        reply = encode(options[2], self._reaction())
        for changes in (
            {"consumed": ["3m", "4m"]},
            {"pai": "5mr"},
            {"target": 2},
            {"type": "pon"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(TeacherStop, "illegal_action"):
                    select_action({**reply, **changes}, self._reaction(), options)
        for consumed in ("4m", ["4m"], ["4m", "?"], ["4m", 6], None):
            with self.subTest(consumed=consumed):
                with self.assertRaisesRegex(TeacherStop, "malformed_reply"):
                    select_action(
                        {**reply, "consumed": consumed}, self._reaction(), options
                    )

    def test_an_illegal_reply_is_never_replaced(self):
        options = (
            actions.DiscardActionDescriptor(tile("F"), True),
            actions.DiscardActionDescriptor(tile("1m"), False),
        )
        for reply in (
            {"type": "none"},
            {"type": "reach", "actor": 0},
            {"type": "dahai", "actor": 0, "pai": "F", "tsumogiri": False},
            {"type": "dahai", "actor": 0, "pai": "9m", "tsumogiri": False},
            {"type": "hora", "actor": 0, "target": 0, "pai": "F"},
            {"type": "ryukyoku", "actor": 0, "reason": "kyuushu"},
            {"type": "ankan", "actor": 0, "consumed": ["1m"] * 4},
        ):
            with self.subTest(reply=reply):
                with self.assertRaisesRegex(TeacherStop, "illegal_action"):
                    select_action(reply, self._turn(), options)
        with self.assertRaisesRegex(TeacherStop, "malformed_reply"):
            select_action(
                {"type": "ryukyoku", "actor": 0, "reason": "other"},
                self._turn(),
                (actions.NineTerminalsActionDescriptor(),),
            )

    def test_added_kan_names_the_whole_pon(self):
        pon = meld("PON", "5m 5m 5mr", S, "5m")
        observation = self._turn(melds={E: [pon]})
        options = (actions.KakanActionDescriptor(tile("5m")),)
        reply = encode(options[0], observation)
        self.assertIs(select_action(reply, observation, options), options[0])
        with self.assertRaisesRegex(TeacherStop, "malformed_reply"):
            select_action({**reply, "consumed": ["5m"] * 3}, observation, options)

    def test_a_closed_kan_is_a_decision_only_when_it_can_be_ronned(self):
        """段階Aのルールでは、国士無双で暗槓をロンできる。"""
        hand = "1m 1p 9p 1s 9s E S W N P F C C"
        ankan = meld("ANKAN", "9m 9m 9m 9m")
        stream = SeatEventStream(W)
        stream.on_delivery((KanDeclaredProgress(E, ankan),))
        observation = observe(W, KIND.ANKAN_REACTION, hand, wall=69)
        events = stream.events_for(observation)
        self.assertEqual(kinds(events), ["start_kyoku", "tsumo", "ankan"])
        ron = actions.RonActionDescriptor(tile("9m"), E)
        options = (actions.PassActionDescriptor(tile("9m"), E), ron)
        reply = encode(ron, observation)
        self.assertEqual(reply, {"type": "hora", "actor": 2, "target": 0, "pai": "9m"})
        self.assertIs(select_action(reply, observation, options), ron)
        # 判断を求めていない席が、同じ手を返せば止める
        with self.assertRaisesRegex(TeacherStop, "unexpected_action"):
            require_no_action(reply, events[-1])

    def test_only_none_is_accepted_without_a_decision(self):
        require_no_action({"type": "none"}, {"type": "dahai"})
        with self.assertRaisesRegex(TeacherStop, "unexpected_action"):
            require_no_action(
                {"type": "hora", "actor": 0, "target": 1, "pai": "E"}, {"type": "dahai"}
            )


class _ScriptedBot(InProcessBot):
    """次の判断の答えをtestから受け取る。判断でない行には ``none`` を返す。"""

    script = None

    def answer(self, event):
        is_prompt, self.script = event == self.prompt, self.script
        return self.script if is_prompt else {"type": "none"}


class _EnoughRounds(Exception):
    pass


@needs_stage_a_engine
class RealEngineTest(unittest.TestCase):
    WEIGHTS = {
        "RiichiActionDescriptor": 100,
        "AnkanActionDescriptor": 100,
        "KakanActionDescriptor": 100,
        "DaiminkanActionDescriptor": 5,
        "PonActionDescriptor": 2,
        "PassActionDescriptor": 5,
    }

    def test_every_seat_follows_random_legal_play(self):
        """全席の手を乱択し、MJAIへ変換した返答が同じ手に戻ること。"""
        rng = random.Random(155)
        seen = Counter()
        rounds = itertools.count(1)
        teachers = {}
        for seat in SEATS:
            bot = _ScriptedBot(None, SEAT_INDEX[seat])
            bot.prompt = None
            teachers[seat] = TeacherSeat(seat, bot, start_seconds=60, reply_seconds=60)
            teachers[seat].open()

        def selector(seat):
            teacher = teachers[seat]

            def select(observation, options):
                weights = [self.WEIGHTS.get(type(o).__name__, 1) for o in options]
                chosen = rng.choices(options, weights)[0]
                teacher._bot.script = encode(chosen, observation)
                original = teacher._stream.events_for

                def events_for(current):
                    events = original(current)
                    # 同じ局・同じ判断の中で、最後の行だけが答えになる
                    teacher._bot.prompt = events[-1]
                    self.assertEqual(events.count(events[-1]), 1)
                    return events

                teacher._stream.events_for = events_for
                try:
                    action = teacher(observation, options)
                finally:
                    teacher._stream.events_for = original
                self.assertIs(action, chosen)
                seen[type(chosen).__name__] += 1
                return action

            return select

        def deliver(items):
            for teacher in teachers.values():
                teacher.on_delivery(items)

        def completed(_evidence):
            if next(rounds) == 5:
                raise _EnoughRounds

        with self.assertRaises(_EnoughRounds):
            run_hanchan(
                MatchState(seed=472_005, rules=stage_a_rules()),
                {seat: selector(seat) for seat in SEATS},
                on_delivery=deliver,
                on_round_evidence_complete=completed,
            )
        for name in ("Discard", "Pass", "Chi", "Pon"):
            self.assertGreater(seen[f"{name}ActionDescriptor"], 0, name)
        for seat, teacher in teachers.items():
            events = [json.loads(line) for line, _ in teacher.transcript]
            self.assertEqual(events[0], {"type": "start_game"})
            self.assertGreaterEqual(kinds(events).count("start_kyoku"), 4)
            for event in events:
                require_visible(event, SEAT_INDEX[seat])


class ReplayTest(unittest.TestCase):
    def test_the_same_lines_need_the_same_replies(self):
        lines = [
            ('{"type":"start_game"}', '{"type":"none"}'),
            (
                '{"type":"tsumo","actor":0,"pai":"1m"}',
                '{"type":"dahai","actor":0,"pai":"1m","tsumogiri":true}',
            ),
        ]
        limits = {"start_seconds": 1.0, "reply_seconds": 1.0}
        require_same_replies(InProcessBot(None, 0), lines, **limits)
        lines[1] = (lines[1][0], lines[1][1].replace("true", "false"))
        with self.assertRaisesRegex(TeacherStop, "nondeterministic_reply"):
            require_same_replies(InProcessBot(None, 0), lines, **limits)


if __name__ == "__main__":
    unittest.main()
