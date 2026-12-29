"""段階Cの前に固定する、ルール差の表（lisbun/lisjong-project#155 票 v3 §6）。

A＝段階A専用のengineとルール、S＝標準のengineとルール、R＝段階Bの教材を作った復元（RiichiEnv）。
同じ合成局面を、入っているengineとRの両方に通し、**全判断**の合法手と宣言牌を比べる。Sは通常のCI、Aは
専用のjob（miai-teacher-stage-a）で動く。

表の ``ROWS`` は、実行の前に決めた期待値。ここにない違いが1つでも出れば失敗する。
"""

import random
import unittest
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache

from _miai_teacher_exceptions import Item, _Decision, _standard_keeps, explain
from _miai_teacher_legal import KINDS, SEATS, Hand, scripted_wall, waits
from _miai_teacher_positions import KNOWN, OTHERS, riichi_then_draw
from _miai_teacher_table_log import (
    ADDED_KAN,
    Choice,
    Difference,
    PlayedRound,
    Restored,
    differences,
    input_differences,
    play_scene,
    restore,
    with_added_kan,
)
from lisjong import policy_contract as lisjong
from lisjong_engine.kan import is_riichi_ankan_allowed
from lisjong_engine.meld import Ankan
from lisjong_engine.rules import RiichiAnkanPolicy, RuleSet
from lisjong_engine.tile import STANDARD_TILES

from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.rules import stage_a_rules
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai

E, S, W, N = SEATS
STAGE_A = hasattr(RiichiAnkanPolicy, "PRESERVE_CONCEALED_WAIT_ONLY")
ENGINE = "A" if STAGE_A else "S"


def rules() -> RuleSet:
    return stage_a_rules() if STAGE_A else RuleSet.default()


# ---------------------------------------------------------------------------
# 局面
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scene:
    wall: object
    steps: tuple
    left: int
    """対象の判断での残り枚数。"""


def known(position, *, more: int = 0) -> Scene:
    compared, _ = position(rules())
    compared.options()
    left = compared.state.remaining_count - more
    return Scene(compared.wall, tuple(compared.steps), left)


def after_a_call() -> Scene:
    """1m・4m待ちを見逃し、中をポンして白を切る。待ちは変わらず、また1mが出る。"""
    other = "4m 7m 1p 5p 9p 2s 7s 9s E S W N 8m"
    hands = {
        E: "9m 9m 9m 1p 5p 9p 2s 7s 9s E S W N",
        S: "2m 3m P P P 2p 3p 4p C C 4s 5s 6s",
        W: other,
        N: other.replace("5p", "5pr"),
    }
    steps = (
        *((W, "discard 1m drawn"), (N, "discard C drawn")),
        *((S, "pon"), (S, "discard P")),
    )
    return Scene(scripted_wall(hands, "F F 1m C 1m"), steps, 65)


def three_melds(left: str) -> Scene:
    """南家が發・中・白をポンし、``left`` の4枚を持つ。東家が1mを切る。"""
    hands = {
        E: "9m 9m 1p 4p 7p 2s 5s 8s E S W N 6p",
        S: f"P P F F C C 9p 9p 9s {left}",
        W: "7m 8m 1p 4p 7p 2s 5s 8s E S W N 6p",
        N: "6m 8m 1p 4p 7p 2s 5s 8s E S W N 6p",
    }
    steps = (
        *((E, "discard P drawn"), (S, "pon"), (S, "discard 9s")),
        *((W, "discard F drawn"), (S, "pon"), (S, "discard 9p")),
        *((W, "discard C drawn"), (S, "pon"), (S, "discard 9p")),
        (E, "discard 1m drawn"),
    )
    return Scene(scripted_wall(hands, "P F C E W 1m"), steps, 64)


def riichi_on_a_used_up_wait(drawn: str) -> Scene:
    """東家が4pを暗槓し、3p5pの4p待ち（使い切り）を残して ``drawn`` を引く。"""
    hands = {
        E: "1m 2m 3m 7m 8m 9m E E 3p 5p 4p 4p 4p",
        S: "2p 3p 6p 7p 8p 1s 2s 4s 5s 6s 7s 8s 9s",
        W: "2p 2p 7p 8p 8p W W N N C C F F",
        N: "P P F F 6s 6s 7s 7s 8s 8s W W C",
    }
    wall = scripted_wall(hands, "4p", dead=drawn)
    return Scene(wall, ((E, "ankan 4p"),), 68)


def riichi_on_four_held_tiles() -> Scene:
    """1m単騎だが、1mは手の内で4枚とも使っている。東家の最初の手番。"""
    hands = {
        E: "1m 1m 1m 1m 4m 5m 6m 7m 8m 9m E E E",
        S: "2p 3p 6p 7p 8p 1s 2s 4s 5s 6s 7s 8s 9s",
        W: "2p 2p 7p 8p 8p W W N N C C F F",
        N: "P P F F 6s 6s 7s 7s 8s 8s W W C",
    }
    return Scene(scripted_wall(hands, "S"), ((E, "discard S drawn"),), 67)


def closed_kan_allowed_by_both(rule_set):
    """1mの使い方は刻子だけで、待ちは5p・8p。暗槓しても何も変わらない。"""
    return riichi_then_draw(rule_set, "1m 1m 1m 4s 5s 6s 4p 5p 6p 6p 7p 9s 9s", "1m")


def fourth_kan_by_two_seats() -> Scene:
    """東家と南家が2つずつ槓する。西家は8m単騎（断么九）。4つ目の嶺上牌は8m。"""
    hands = {
        E: "1m 1m 1m 3p 3p 3p 7s 9s E S W 9p 9s",
        S: "7m 7m 7m N N N 2m 5p 9p 2p 1p 1s 8s",
        W: "2s 3s 4s 4s 5s 6s 6p 7p 8p 4m 5m 6m 8m",
        N: "3m 2m 1p 4p 7p 1s 7s E S W P 9m F",
    }
    wall = scripted_wall(hands, "1m 7m", dead="3p C N 8m")
    kans = ((E, "ankan 1m"), (E, "ankan 3p"), (E, "discard C drawn"))
    return Scene(wall, (*kans, (S, "ankan 7m"), (S, "ankan N")), 60)


# ---------------------------------------------------------------------------
# 表。(項目, 局面, 席, Aだけ/Sだけにあって、Rと違う手)
# ---------------------------------------------------------------------------

RON, ANKAN, CHI, RIICHI = "RonAction", "AnkanAction", "ChiAction", "RiichiAction"
ENGINE_ONLY, RESTORED_ONLY = "engine only", "restored only"


@dataclass(frozen=True)
class Row:
    item: Item
    make: object
    seat: int
    a: tuple[str, str] | None
    """Aを復元と比べた時の (手がある側, 手)。Noneは一致。"""
    s: tuple[str, str] | None
    declarations: int = 0
    """復元だけにある宣言牌の数（手出しとツモ切りは別に数える）。"""


def _known(name: str, **more):
    return lambda: known(KNOWN[name][0], **more)


ROWS = {
    "kokushi on a closed kan": Row(
        Item.KOKUSHI_ON_A_CLOSED_KAN, _known("kokushi"), 2, (ENGINE_ONLY, RON), None
    ),
    "closed kan: another reading": Row(
        Item.CLOSED_KAN_AFTER_RIICHI,
        _known("reading"),
        0,
        None,
        (RESTORED_ONLY, ANKAN),
    ),
    "closed kan: fourth copy of a wait": Row(
        Item.CLOSED_KAN_AFTER_RIICHI,
        _known("fourth copy"),
        0,
        None,
        (RESTORED_ONLY, ANKAN),
    ),
    "closed kan: a wait used up before": Row(
        Item.CLOSED_KAN_AFTER_RIICHI,
        _known("used up"),
        0,
        None,
        (ENGINE_ONLY, ANKAN),
    ),
    "yakuless wait, nobody could answer": Row(
        Item.YAKULESS_WAIT_PASSED,
        _known("yakuless wait without a window"),
        1,
        None,
        (ENGINE_ONLY, RON),
    ),
    "yakuless wait, passed": Row(
        Item.YAKULESS_WAIT_PASSED,
        _known("yakuless wait"),
        1,
        None,
        (ENGINE_ONLY, RON),
    ),
    "a call after a missed ron": Row(
        Item.FURITEN_AFTER_A_CALL, after_a_call, 1, None, (RESTORED_ONLY, RON)
    ),
    "chi without a discard": Row(
        Item.CHI_WITHOUT_A_DISCARD,
        lambda: three_melds("2m 3m 4m 4m"),
        1,
        None,
        (ENGINE_ONLY, CHI),
    ),
    "used-up riichi: every tile": Row(
        Item.USED_UP_RIICHI,
        lambda: riichi_on_a_used_up_wait("S"),
        0,
        (RESTORED_ONLY, RIICHI),
        (RESTORED_ONLY, RIICHI),
        declarations=1,
    ),
    "used-up riichi: one of two tiles": Row(
        Item.USED_UP_RIICHI,
        lambda: riichi_on_a_used_up_wait("5p"),
        0,
        None,
        None,
        declarations=2,
    ),
}
"""項目3（嶺上牌の後の最後の打牌）は、見送ると復元できないので、下で別に確かめる。"""

SAME = {
    "closed kan allowed by both": lambda: known(closed_kan_allowed_by_both),
    "chi with a discard left": lambda: three_melds("2m 3m 4m 5m"),
    "added kan with another pon": lambda: known(OTHERS["added kan with another pon"]),
    "win on the last draw": lambda: known(OTHERS["win on the last draw"]),
    "four held copies of the wait": riichi_on_four_held_tiles,
    "calls with red fives": lambda: known(OTHERS["calls with red fives"]),
    "ron on an added kan": lambda: known(OTHERS["ron on an added kan"], more=1),
}
"""違いが1つも出ない局面（対照）。"""


def play(scene: Scene) -> PlayedRound:
    return play_scene(scene.wall, scene.steps, rules(), left_tiles=scene.left)


@cache
def rounds(name: str) -> tuple[PlayedRound, Restored]:
    """表と対照の局面を、1回だけ作る。"""
    made = play(ROWS[name].make() if name in ROWS else SAME[name]())
    return made, restore(made.events)


def _types(found) -> list[str]:
    return sorted(type(action).__name__ for action in found)


def _last_turn(side) -> tuple[int, int]:
    """東家の最後の手番。"""
    return max(
        key
        for key, choice in side.choices.items()
        if key[0] == 0 and choice.input.own_hand.drawn_tile is not None
    )


def _won(events: list, actor: int, target: int, tile: str) -> list:
    """最後の牌へのロンで終わる記録。点の増減は、合法手の復元には使われない。"""
    deltas = [0, 0, 0, 0]
    deltas[actor], deltas[target] = 1_000, -1_000
    return [
        *events,
        {
            "type": "hora",
            "actor": actor,
            "target": target,
            "pai": tile,
            "deltas": deltas,
            "ura_markers": [],
        },
        {"type": "end_kyoku"},
        {"type": "end_game"},
    ]


class RuleTableTest(unittest.TestCase):
    def test_each_scene_differs_only_where_the_table_says(self):
        for name, row in ROWS.items():
            with self.subTest(name=name, engine=ENGINE):
                played, restored = rounds(name)
                self.assertEqual(input_differences(played, restored), [])
                found = differences(played, restored)
                expected = row.a if STAGE_A else row.s
                if expected is None and not row.declarations:
                    self.assertEqual(found, [])
                    self._offered_by_both(name, row, played, restored)
                    continue
                self.assertEqual(len(found), 1)
                [one] = found
                self.assertEqual(one.key[0], row.seat)
                sides = {
                    ENGINE_ONLY: _types(one.only_engine),
                    RESTORED_ONLY: _types(one.only_restored),
                }
                wanted = {ENGINE_ONLY: [], RESTORED_ONLY: []}
                if expected is not None:
                    wanted[expected[0]] = [expected[1]]
                self.assertEqual(sides, wanted)
                self.assertFalse(one.declarations_only_engine)
                self.assertEqual(len(one.declarations_only_restored), row.declarations)
                self.assertEqual(
                    explain(ENGINE, played, restored, one), frozenset({row.item})
                )

    def _offered_by_both(self, name, row, played, restored) -> None:
        """一致した側でも、対象の判断が実際に比べられていること。"""
        other = row.s if STAGE_A else row.a
        if other is None or ENGINE == "S":
            return
        side, kind = other
        last = max(key for key in restored.choices if key[0] == row.seat)
        with_it = kind in _types(restored.choices[last].actions)
        # Rに手があり、Sにない項目なら、AとRの両方にある。逆なら、両方にない
        if kind == RON and side == ENGINE_ONLY:
            last = max(
                index
                for index, event in enumerate(played.events)
                if event["type"] == "dahai" and event["actor"] == 3
            )
            choice = restored.choices.get((row.seat, last))
            self.assertNotIn(RON, _types(choice.actions) if choice else [])
        elif side == RESTORED_ONLY:
            self.assertTrue(with_it, name)
        else:
            self.assertFalse(with_it, name)

    def test_scenes_without_a_difference(self):
        for name in SAME:
            with self.subTest(name=name, engine=ENGINE):
                played, restored = rounds(name)
                self.assertEqual(differences(played, restored), [])
                self.assertGreaterEqual(len(played.choices), 3)

    def test_a_wait_held_four_times_is_never_a_declaration(self):
        """手の内だけで4枚使い切った待ちは、復元も宣言牌にしない（項目7との境目）。

        南を切ると1m単騎で、1mは4枚とも手の内にある。1mを切れば南単騎なので、立直自体はできる。
        """
        for side in rounds("four held copies of the wait"):
            first = min(key for key in side.choices if key[0] == 0)
            self.assertIn(RIICHI, _types(side.choices[first].actions))
            self.assertEqual(
                {action.tile for action in side.choices[first].declarations},
                {tile_from_mjai("1m")},
            )

    def test_an_added_kan_is_a_meld_only_in_the_restoration_during_the_reaction(self):
        """加槓への応答では、復元だけが、加えた牌を先に副露へ入れる。選べる手はロンだけ。"""
        played, restored = rounds("ron on an added kan")
        [(key, name)] = input_differences(played, restored)
        self.assertEqual((key[0], name), (2, ADDED_KAN))
        self.assertEqual(played.events[key[1]]["type"], "kakan")
        for side in (played, restored):
            self.assertEqual(_types(side.choices[key].actions), [RON])
        # 違いは1つだけなので、この後の共通の判断は、入力も一致に戻っている
        common = played.choices.keys() & restored.choices.keys()
        self.assertTrue(any(index > key[1] for _, index in common))

    def test_only_the_added_tile_may_differ_during_the_reaction(self):
        """加槓の牌が1枚加わる以外の違いは、隠さずに報告する。"""
        played, restored = rounds("ron on an added kan")
        [(key, _)] = input_differences(played, restored)
        seen = restored.choices[key].input
        first, second, *rest = seen.players
        [kan] = first.melds
        tile, seat = tile_from_mjai, lisjong.Seat
        other = lisjong.PublicMeld(
            lisjong.MeldKind.PON, (tile("9s"),) * 3, seat(3), tile("9s")
        )
        wrong = lisjong.PublicMeld(
            lisjong.MeldKind.KAKAN, (tile("4m"),) * 4, kan.from_seat, tile("4m")
        )
        for name, players in {
            "another tile": (replace(first, melds=(wrong,)), second, *rest),
            "another source": (
                replace(first, melds=(replace(kan, from_seat=seat(3)),)),
                second,
                *rest,
            ),
            "one more meld": (replace(first, melds=(kan, other)), second, *rest),
            "another seat": (first, replace(second, melds=(other,)), *rest),
            "the river": (replace(first, discards=()), second, *rest),
        }.items():
            with self.subTest(name=name):
                changed = replace(seen, players=players)
                choice = replace(restored.choices[key], input=changed)
                choices = {**restored.choices, key: choice}
                self.assertEqual(
                    input_differences(played, replace(restored, choices=choices)),
                    [(key, "players")],
                )

    def test_the_red_five_of_an_added_kan(self):
        """対象のポンは元の3枚で選び、加える牌の赤も区別する。"""
        played, _ = rounds("ron on an added kan")
        players = next(iter(played.choices.values())).input.players
        five, red = tile_from_mjai("5m"), tile_from_mjai("5mr")
        nine = tile_from_mjai("9s")
        pons = tuple(
            lisjong.PublicMeld(lisjong.MeldKind.PON, tiles, lisjong.Seat(1), tiles[0])
            for tiles in ((nine,) * 3, (five,) * 3)
        )
        table = (replace(players[0], melds=pons), *players[1:])
        kan = {"type": "kakan", "actor": 0, "pai": "5mr", "consumed": ["5m"] * 3}
        shown = with_added_kan(kan, table)
        self.assertEqual(shown[1:], table[1:])
        self.assertEqual(shown[0].melds[0], pons[0])
        self.assertEqual(shown[0].melds[1].kind, lisjong.MeldKind.KAKAN)
        self.assertEqual(sorted(shown[0].melds[1].tiles, key=repr).count(red), 1)
        self.assertNotEqual(with_added_kan({**kan, "pai": "5m"}, table), shown)
        for wrong in (
            {"consumed": ["5m", "5m", "5mr"]},
            {"pai": "4m"},
            {"actor": 1},
            {"type": "daiminkan"},
        ):
            self.assertIsNone(with_added_kan({**kan, **wrong}, table), wrong)

    def test_a_closed_kan_that_changes_nothing_is_offered_by_both(self):
        for side in rounds("closed kan allowed by both"):
            self.assertIn(ANKAN, _types(side.choices[_last_turn(side)].actions))

    def test_the_last_discard_after_a_kan(self):
        """項目3。Aと復元はロンを出し、Sは出さない。見送った局は、復元そのものができない。"""
        played = play(known(KNOWN["last discard"][0]))
        discard = len(played.events) - 4
        self.assertEqual(played.events[discard]["type"], "dahai")
        ours = played.choices.get((1, discard))
        self.assertEqual(_types(ours.actions) if ours else [], [RON] * STAGE_A)

        won = _won(list(played.events[: discard + 1]), 1, 0, "E")
        restored = restore(won)
        self.assertEqual(_types(restored.choices[1, discard].actions), [RON])
        found = differences(played, restored)
        if STAGE_A:
            self.assertEqual(found, [])
        else:
            [one] = found
            self.assertEqual(
                explain("S", played, restored, one),
                frozenset({Item.LAST_DISCARD_AFTER_A_KAN}),
            )
        with self.assertRaisesRegex(TeacherStop, "alignment_failed|ALIGNMENT_FAILED"):
            restore(played.events)

    def test_a_kokushi_ron_on_a_closed_kan_cannot_be_restored(self):
        """項目1。ロンした記録は復元できず、見送った記録では、機会があったことも分からない。"""
        played, restored = rounds("kokushi on a closed kan")
        kan = next(i for i, e in enumerate(played.events) if e["type"] == "ankan")
        self.assertNotIn((2, kan), restored.choices)
        with self.assertRaisesRegex(TeacherStop, "ANKAN_RESPONSE"):
            restore(_won(list(played.events[: kan + 1]), 2, 0, "9m"))

    def test_the_engine_ends_at_the_fourth_kan(self):
        """四槓散了。engineは打牌の前に終える。復元は、その後の打牌とロンも受け付ける。"""
        played = play(fourth_kan_by_two_seats())
        self.assertTrue(played.ended)
        last = [e["type"] for e in played.events[:-3] if e["type"] != "dora"][-1]
        self.assertEqual(last, "ankan")
        restored = restore(played.events)
        self.assertEqual(differences(played, restored), [])
        self.assertEqual(input_differences(played, restored), [])

        longer = [
            *played.events[:-3],
            {"type": "tsumo", "actor": 1, "pai": "8m"},
            {"type": "dahai", "actor": 1, "pai": "8m", "tsumogiri": True},
        ]
        choices = restore(_won(longer, 2, 1, "8m")).choices
        self.assertIn(RON, _types(choices[2, len(longer) - 1].actions))
        self.assertNotIn((2, len(longer) - 1), played.choices)


class ExplainTest(unittest.TestCase):
    """条件か手のどちらかが表と違えば、例外にしない。"""

    @classmethod
    def setUpClass(cls):
        cls.rounds = {name: rounds(name) for name in (*ROWS, *SAME)}

    def test_a_missing_action_anywhere_else_is_not_explained(self):
        """一致している手を1つずつ片側から消した、すべての場合。"""
        none, tried = frozenset(), 0
        for name, (played, restored) in self.rounds.items():
            wrong = {one.key for one in differences(played, restored)}
            for key in played.choices.keys() & restored.choices.keys() - wrong:
                for action in played.choices[key].actions:
                    one = frozenset({action})
                    for changed in (
                        Difference(key, one, none, none, none, False),
                        Difference(key, none, one, none, none, False),
                    ):
                        for engine in ("A", "S"):
                            tried += 1
                            found = explain(engine, played, restored, changed)
                            if found is not None:
                                self._really_an_exception(name, engine, found)
        self.assertGreater(tried, 5_000)

    def _really_an_exception(self, name, engine, found) -> None:
        """Aのengineで一致している判断も、Sなら本当に例外になる。それ以外は誤り。"""
        self.assertEqual((ENGINE, engine), ("A", "S"), (name, found))
        self.assertEqual(found, frozenset({ROWS[name].item}))

    def test_the_real_differences_with_one_more_change_are_refused(self):
        for name, (played, restored) in self.rounds.items():
            for one in differences(played, restored):
                with self.subTest(name=name):
                    self.assertIsNotNone(explain(ENGINE, played, restored, one))
                    discard = lisjong.DiscardAction(
                        lisjong.Seat(one.key[0]),
                        lisjong.Tile(lisjong.TileType(lisjong.TileCategory.HONOR, 1)),
                        False,
                    )
                    more = frozenset({discard})
                    for changes in (
                        {"unresolved": True},
                        {"only_engine": one.only_engine | more},
                        {"only_restored": one.only_restored | more},
                        {"declarations_only_engine": more},
                        {
                            "declarations_only_restored": one.declarations_only_restored
                            | more
                        },
                        {
                            "only_engine": one.only_restored,
                            "only_restored": one.only_engine,
                        },
                    ):
                        changed = replace(one, **changes)
                        if changed != one:
                            self.assertIsNone(
                                explain(ENGINE, played, restored, changed), changes
                            )

    def test_the_other_engine_does_not_share_the_exceptions(self):
        other = "S" if STAGE_A else "A"
        for name, (played, restored) in self.rounds.items():
            for one in differences(played, restored):
                shared = ROWS[name].item is Item.USED_UP_RIICHI
                with self.subTest(name=name):
                    found = explain(other, played, restored, one)
                    self.assertEqual(found is not None, shared)

    def test_part_of_the_used_up_tiles_is_refused(self):
        played, restored = self.rounds["used-up riichi: one of two tiles"]
        [one] = differences(played, restored)
        for tile in one.declarations_only_restored:
            rest = one.declarations_only_restored - {tile}
            changed = replace(one, declarations_only_restored=rest)
            self.assertIsNone(explain(ENGINE, played, restored, changed))

    def test_an_unknown_engine_is_refused(self):
        played, restored = self.rounds["used-up riichi: every tile"]
        [one] = differences(played, restored)
        with self.assertRaises(ValueError):
            explain("R", played, restored, one)


# ---------------------------------------------------------------------------
# 起きる条件を1か所だけ変えたもの
# ---------------------------------------------------------------------------


def _tile(name: str) -> lisjong.Tile:
    return tile_from_mjai(name)


@dataclass(frozen=True)
class Case:
    """1つの本物の例外。``change`` は、どれも1か所だけを変える。"""

    played: PlayedRound
    restored: Restored
    found: Difference

    def explained(self, engine: str = ENGINE) -> frozenset | None:
        return explain(engine, self.played, self.restored, self.found)

    def event(self, index: int, **changes) -> Case:
        events = list(self.played.events)
        events[index] = {**events[index], **changes}
        return replace(self, played=replace(self.played, events=tuple(events)))

    def seen(self, change: Callable) -> Case:
        """この判断の観測を、engineの側と復元の側の両方で変える。"""

        def changed(choices: dict) -> dict:
            key = self.found.key
            if key not in choices:
                return choices
            own = replace(choices[key], input=change(choices[key].input))
            return {**choices, key: own}

        return replace(
            self,
            played=replace(self.played, choices=changed(self.played.choices)),
            restored=replace(self.restored, choices=changed(self.restored.choices)),
        )

    def hand(self, tiles: str) -> Case:
        held = tuple(map(_tile, tiles.split()))
        return self.seen(
            lambda seen: replace(seen, own_hand=lisjong.OwnHandState(held, None))
        )

    def drawn(self, tile: str) -> Case:
        return self.seen(
            lambda seen: replace(
                seen, own_hand=replace(seen.own_hand, drawn_tile=_tile(tile))
            )
        )

    def own(self, **changes) -> Case:
        seat = self.found.key[0]

        def change(seen):
            players = list(seen.players)
            players[seat] = replace(players[seat], **changes)
            return replace(seen, players=tuple(players))

        return self.seen(change)

    def river(self, tile: str) -> Case:
        """自分の最初の打牌を ``tile`` だったことにする。"""
        key = self.found.key
        side = self.played.choices.get(key) or self.restored.choices[key]
        discards = side.input.players[key[0]].discards
        if not discards:
            borrowed = rounds("yakuless wait, passed")[0].choices.values()
            discards = max((c.input.players[0].discards for c in borrowed), key=len)[:1]
        first, *rest = discards
        return self.own(discards=(replace(first, tile=_tile(tile)), *rest))

    def wall(self, left: int) -> Case:
        def change(seen):
            now = seen.round.live_wall_tiles_remaining
            hidden = 14 if self.found.key not in self.played.choices else 0
            count = left + hidden
            if now == count:
                raise AssertionError("nothing changes")
            table = replace(seen.round, live_wall_tiles_remaining=count)
            return replace(seen, round=table)

        return self.seen(change)

    def ron_offered(self, index: int, offered: bool) -> Case:
        """``index`` の牌に、engineがロンを出していたかどうか。"""
        seat, choices = self.found.key[0], dict(self.played.choices)
        if offered:
            source = lisjong.Seat((seat + 1) % 4)
            ron = lisjong.RonAction(lisjong.Seat(seat), source, _tile("1m"))
            any_input = next(iter(choices.values())).input
            choices[seat, index] = Choice(any_input, frozenset({ron}), frozenset())
        else:
            del choices[seat, index]
        return replace(self, played=replace(self.played, choices=choices))

    def four_kans(self) -> Case:
        """ほかの1席が、すでに4つ槓している。"""
        seat = (self.found.key[0] + 1) % 4
        melds = tuple(
            lisjong.PublicMeld(lisjong.MeldKind.ANKAN, (_tile(name),) * 4, None, None)
            for name in ("E", "S", "W", "N")
        )

        def change(seen):
            players = list(seen.players)
            players[seat] = replace(players[seat], melds=melds)
            return replace(seen, players=tuple(players))

        return self.seen(change)

    def ron_on(self, tile: str) -> Case:
        """今の牌と、そのロンの両方を ``tile`` に変える。"""

        def changed(found):
            return frozenset(replace(ron, winning_tile=_tile(tile)) for ron in found)

        found = replace(
            self.found,
            only_engine=changed(self.found.only_engine),
            only_restored=changed(self.found.only_restored),
        )
        return replace(self.event(self.found.key[1], pai=tile), found=found)

    def open_with(self, tiles: str, *more: str) -> Case:
        """自分の副露を、その牌の3枚か4枚のポン・大明槓だけにする。"""
        melds = []
        for group in (tiles, *more):
            held = tuple(map(_tile, group.split()))
            kind = "PON" if len(held) == 3 else "DAIMINKAN"
            source = lisjong.Seat((self.found.key[0] + 1) % 4)
            melds.append(
                lisjong.PublicMeld(lisjong.MeldKind[kind], held, source, held[0])
            )
        return self.own(melds=tuple(melds))

    def where(self, kind: str, **fields) -> int:
        """最後に起きた、その種類のイベントの位置。"""
        wanted = {"type": kind, **fields}.items()
        return max(
            i for i, e in enumerate(self.played.events) if wanted <= _flat(e).items()
        )


def _flat(event: dict) -> dict:
    return {key: value for key, value in event.items() if not isinstance(value, list)}


def case(name: str) -> Case:
    played, restored = rounds(name)
    [found] = differences(played, restored)
    return Case(played, restored, found)


def last_discard_case() -> Case:
    played = play(known(KNOWN["last discard"][0]))
    discard = len(played.events) - 4
    restored = restore(_won(list(played.events[: discard + 1]), 1, 0, "E"))
    [found] = differences(played, restored)
    return Case(played, restored, found)


def _hand_with_four(rng: random.Random) -> tuple | None:
    """4枚目を引いた聴牌の手。3回に1回は、先に暗槓を1つ持つ。(手, 牌, 手の牌, 副露)"""
    kinds, melds = [], ()
    kind, start = rng.randrange(34), rng.randrange(3) * 9
    own_kan = rng.random() < 1 / 3
    if own_kan:
        melds = (rng.randrange(start, start + 9),)
    for _ in range(3 - own_kan):
        low = start + rng.randrange(7)
        run = rng.random() < 0.7
        kinds += [low, low + 1, low + 2] if run else [start + rng.randrange(9)] * 3
    if rng.random() < 0.7:
        kind = start + rng.randrange(9)
    if not own_kan and rng.random() < 0.2:
        # 刻子3つにも順子3つにも読める形を、必ず一定数含める
        kind = start + rng.randrange(7)
        kinds[:6] = [kind + 1] * 3 + [kind + 2] * 3
    kinds += [kind] * 3 + [start + rng.randrange(9)]
    held = Counter([*kinds, kind])
    if held[kind] != 4 or any(
        held[tile] + 4 * (tile in melds) > 4 for tile in (*held, *melds)
    ):
        return None
    hand = object.__new__(Hand)
    hand.counts = tuple(held[tile] for tile in KINDS)
    hand.melds = [("ankan", low) for low in melds]
    before = tuple(n - (tile == kind) for tile, n in enumerate(hand.counts))
    if not waits(before) or not hand.waits(before):
        return None
    copies = {tile: iter(_copies(tile)) for tile in KINDS}
    tiles = tuple(next(copies[tile]) for tile in held.elements())
    return hand, kind, tiles, tuple(Ankan(_copies(low)) for low in melds)


def _copies(kind: int) -> tuple:
    return tuple(tile for tile in STANDARD_TILES if tile.tile_type.id == kind)


class ConditionTest(unittest.TestCase):
    """手の違いは表のままで、起きる条件だけが違うもの。すべて例外にしない。"""

    def _refused(self, base: Case, changed: dict[str, Case]) -> None:
        self.assertIsNotNone(base.explained())
        for name, one in changed.items():
            with self.subTest(name=name):
                self.assertNotEqual(one, base)
                self.assertIsNone(one.explained())

    def test_kokushi(self):
        if not STAGE_A:
            return self._never_offered("kokushi on a closed kan")
        base = case("kokushi on a closed kan")
        kan = base.where("ankan")
        self._refused(
            base,
            {
                "an added kan": base.event(kan, type="kakan", pai="9m"),
                "a kan of its own": base.event(kan, actor=2),
                "another hand": base.hand("1m 1p 9p 1s 9s E S W N P F C 2m"),
                "another tile": base.event(kan, consumed=["8m"] * 4),
                "the wait in the own river": base.river("9m"),
                "the wait has passed": base.event(kan - 1, type="dahai", pai="9m"),
            },
        )

    def _never_offered(self, name: str) -> None:
        self.assertEqual(differences(*rounds(name)), [])

    def test_a_closed_kan_after_riichi(self):
        names = [name for name in ROWS if name.startswith("closed kan")]
        for name in names:
            if STAGE_A:
                self._never_offered(name)
                continue
            base = case(name)
            none = lisjong.RiichiState.NONE
            self._refused(
                base,
                {
                    f"{name}: before riichi": base.own(
                        riichi=none, riichi_declaration_discard_order=None
                    ),
                    f"{name}: another drawn tile": base.drawn("3m"),
                    f"{name}: the last tile": base.wall(0),
                    f"{name}: four kans": base.four_kans(),
                    f"{name}: the other side": replace(
                        base,
                        found=replace(
                            base.found,
                            only_engine=base.found.only_restored,
                            only_restored=base.found.only_engine,
                        ),
                    ),
                },
            )

    def test_a_closed_kan_allowed_by_both_rules(self):
        """標準でも合法な暗槓が片側から消えた違いは、どちら向きでも例外にしない（R1）。"""
        played, restored = rounds("closed kan allowed by both")
        none, key = frozenset(), _last_turn(played)
        [kan] = [a for a in played.choices[key].actions if type(a).__name__ == ANKAN]
        one = frozenset({kan})
        for only in ((one, none), (none, one)):
            found = Difference(key, *only, none, none, False)
            for engine in ("A", "S"):
                self.assertIsNone(explain(engine, played, restored, found))

    def test_a_closed_kan_refused_by_both_rules(self):
        """どちらのルールでも待ちが変わる暗槓は、片側にだけあっても例外にしない。"""
        if STAGE_A:
            return self._never_offered("closed kan: another reading")
        for name in (
            "closed kan: another reading",
            "closed kan: a wait used up before",
        ):
            base = case(name).own(melds=())
            # 槓の前は2m・3m待ち、後は2mだけ
            changed = base.hand("1m 1m 1m 1m 2m 4p 5p 6p 4s 5s 6s 9s 9s 9s")
            self.assertIsNone(changed.drawn("1m").explained(), name)

    def test_which_closed_kan_it_is(self):
        """2a・2b・2cの、どれで食い違うのか。段階Aのengineでも、同じ局面から求まる。"""
        for name, reason in {
            "closed kan: another reading": "2a",
            "closed kan: fourth copy of a wait": "2b",
            "closed kan: a wait used up before": "2c",
            "closed kan allowed by both": None,
        }.items():
            with self.subTest(name=name):
                played, restored = rounds(name)
                key = _last_turn(played)
                none = frozenset()
                at = _Decision(
                    played, restored, Difference(key, none, none, none, none, False)
                )
                kan = lisjong.AnkanAction(lisjong.Seat(0), (_tile("1m"),) * 4)
                self.assertEqual(at.closed_kan_after_riichi(kan), reason)

    def test_the_standard_condition_agrees_with_the_engine(self):
        """標準の暗槓の条件の書き直しを、合成した聴牌の手で、engineの判定と両方向に比べる。"""
        rng, seen = random.Random(155), Counter()
        policies = (
            RiichiAnkanPolicy.PRESERVE_WAIT_ONLY,
            RiichiAnkanPolicy.PRESERVE_WAIT_AND_DECOMPOSITION,
        )
        while sum(seen.values()) < 600:
            made = _hand_with_four(rng)
            if made is None:
                continue
            hand, kind, tiles, melds = made
            four = tuple(tile for tile in tiles if tile.tile_type.id == kind)
            expected = tuple(
                is_riichi_ankan_allowed(
                    hand_tiles=tiles,
                    melds=melds,
                    drawn_tile=four[0],
                    tile_ids=tuple(tile.id for tile in four),
                    policy=policy,
                )
                for policy in policies
            )
            found = _standard_keeps(hand, kind)
            self.assertEqual(found, expected, (hand.counts, kind, hand.melds))
            seen[found] += 1
        self.assertEqual(len(seen), 3)
        self.assertGreater(min(seen.values()), 30)

    def test_the_last_discard_after_a_kan(self):
        if STAGE_A:
            return  # Aは復元と同じ（RuleTableTest）
        base = last_discard_case()
        self._refused(
            base,
            {
                "a tile is left": base.wall(1),
                "no kan": base.event(base.where("ankan"), type="pon"),
                "another yaku": base.hand("2m 3m 4m 2p 3p 4p 2s 3s 4s 6s 7s 8s E"),
                "another wait": base.hand("1m 2m 3m 5m 6m 7m 2p 3p 4p 6s 7s 8s S"),
                "the wait in the own river": base.river("E"),
                "the wait has passed": base.event(
                    base.where("tsumo", actor=3) + 1, pai="E"
                ),
            },
        )

    def test_a_yakuless_wait_that_passed(self):
        if STAGE_A:
            return self._never_offered("yakuless wait, passed")
        base = case("yakuless wait, passed")
        passed = base.where("dahai", pai="1m")
        self._refused(
            base,
            {
                "the ron was offered": base.ron_offered(passed, True),
                "nothing passed": base.event(passed, pai="9p"),
                # R2：ロンが出なかったことは、役がなかった証拠にならない
                "the passed tile had a yaku": base.event(passed, pai="P"),
                "the tile now has no yaku": base.ron_on("1m"),
                "a ron on another tile": replace(base, found=base.ron_on("1m").found),
                "the passed tile was an added kan": base.event(passed, type="kakan"),
                "an own discard since": base.event(
                    passed + 1, type="dahai", actor=1, tsumogiri=True, pai="F"
                ),
                "the wait in the own river": base.river("P"),
                "another tile now": base.event(base.found.key[1], pai="9s"),
                "a kan now": base.event(base.found.key[1], type="kakan"),
            },
        )

    def test_a_call_after_a_missed_ron(self):
        if STAGE_A:
            return self._never_offered("a call after a missed ron")
        base = case("a call after a missed ron")
        call = base.where("pon", actor=1)
        [missed] = [
            index
            for (seat, index), choice in base.played.choices.items()
            if seat == 1 and RON in _types(choice.actions)
        ]
        self.assertLess(missed, call)
        self._refused(
            base,
            {
                "nothing was missed": base.ron_offered(missed, False),
                "missed again": base.ron_offered(call + 1, True),
                "a wait passed after the discard": base.event(
                    call + 2, type="dahai", pai="4m"
                ),
                "a wait passed as an added kan": base.event(
                    call + 2, type="kakan", pai="4m"
                ),
                "no yaku now": base.open_with("9s 9s 9s"),
                "no discard after the call": base.event(call + 1, actor=3),
                "no call": base.event(call, actor=3),
                "a draw since": base.event(call + 2, actor=1),
                "the wait in the own river": base.river("1m"),
            },
        )

    def test_a_used_up_riichi(self):
        """立直そのものと宣言牌の対応を、両方向で確かめる（R3）。どちらのengineでも同じ。"""
        riichi = frozenset({lisjong.RiichiAction(lisjong.Seat(0))})
        whole = case("used-up riichi: every tile")
        part = case("used-up riichi: one of two tiles")
        self.assertEqual(whole.found.only_restored, riichi)
        self._refused(
            whole,
            {
                "the engine still offers riichi": replace(
                    whole, found=replace(whole.found, only_restored=frozenset())
                )
            },
        )
        self._refused(
            part,
            {
                "the engine lost riichi": replace(
                    part, found=replace(part.found, only_restored=riichi)
                ),
                "neither offers riichi": replace(
                    part,
                    restored=replace(
                        part.restored,
                        choices={
                            key: replace(choice, actions=choice.actions - riichi)
                            for key, choice in part.restored.choices.items()
                        },
                    ),
                ),
            },
        )

    def test_a_chi_without_a_discard(self):
        if STAGE_A:
            return self._never_offered("chi without a discard")
        base = case("chi without a discard")
        self._refused(
            base,
            {
                "one more tile": base.hand("2m 3m 4m 5m"),
                "a tile of another suit": base.hand("2m 3m 4m 4p"),
            },
        )
        self.assertIsNotNone(base.hand("2m 3m 1m 4m").explained())

    def test_the_exceptions_of_the_standard_engine_do_not_hold_for_stage_a(self):
        if STAGE_A:
            return
        for name, row in ROWS.items():
            if row.s is not None and row.item is not Item.USED_UP_RIICHI:
                with self.subTest(name=name):
                    self.assertIsNone(case(name).explained("A"))
        self.assertIsNone(last_discard_case().explained("A"))


if __name__ == "__main__":
    unittest.main()
