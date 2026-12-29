"""合成した局面：固定した局面と、乱数で作った山、それを1席ずつの行にしたもの。

ルールの比較（``test_miai_teacher_rules``）と、接続の確認（``scripts/check_miai_teacher_connection.py``）で
使う。台帳のseed、Policy、botの答えは使わない。
"""

import copy
import itertools
import random
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from _miai_teacher_legal import (
    DEAD_WALL,
    NAMES,
    ORPHANS,
    SEATS,
    ComparedRound,
    build_wall,
    scripted_wall,
    waits,
)
from lisjong_engine import action_descriptor as actions
from lisjong_engine.action_projection import project_legal_actions
from lisjong_engine.driver import run_hanchan
from lisjong_engine.legal_action import RiichiLegalAction
from lisjong_engine.match_state import MatchState
from lisjong_engine.observation import ObservationDecisionKind, SeatObservation
from lisjong_engine.public_state import PublicMeldType
from lisjong_engine.round_state import RoundState
from lisjong_engine.seat import Seat
from lisjong_engine.tile import STANDARD_TILES
from lisjong_engine.wall import Wall

from lisjong_arena.miai_teacher.mjai_stream import OPENING_EVENT, SeatEventStream
from lisjong_arena.miai_teacher.rules import stage_a_rules
from lisjong_arena.miai_teacher.seat import event_line
from lisjong_arena.miai_teacher.tiles import tile_name

E, S, W, N = SEATS

# ---------------------------------------------------------------------------
# 固定した局面。標準ルールでは差が出る場面
# ---------------------------------------------------------------------------

_QUIET = {
    E: "1m 4m 7m 1p 4p 7p 1s 4s 7s E S W N",
    S: "2m 5m 8m 2p 5p 8p 2s 5s 8s E S W N",
    W: "3m 6m 9m 3p 6p 9p 3s 6s 9s E S W N",
    N: "1m 4m 7m 1p 4p 7p 1s 4s 7s E S W N",
}
"""互いに鳴けず、当たりもしない配牌。"""


def riichi_then_draw(rule_set, hand: str, last: str, *, draws: str = "C P P F"):
    """東家が1巡目に中を切って立直し、2巡目に ``last`` を引いた場面。"""
    others = {
        S: "9m 9m 2p 3p 7p 2s 3s 7s E S W N F",
        W: "9m 7m 2p 3p 7p 2s 3s 7s E S W N F",
        N: "7m 8m 2p 3p 7p 2s 3s 7s E S W N F",
    }
    wall = scripted_wall({**others, E: hand}, f"{draws} {last}")
    compared = ComparedRound(wall, rule_set)
    compared.follow((E, "riichi"), (E, "discard C drawn"))
    while E not in compared.options():
        compared.play({})
    return compared, E


def kokushi_on_a_closed_kan(rule_set):
    """東家が9mを暗槓し、西家が国士無双の9m待ち。"""
    hands = {
        **_QUIET,
        E: "9m 9m 9m 2p 5p 8p 2s 4s 7s 1p 4p 7p 6s",
        W: "1m 1p 9p 1s 9s E S W N P F C C",
    }
    compared = ComparedRound(scripted_wall(hands, "9m"), rule_set)
    compared.follow((E, "ankan 9m"))
    return compared, W


def another_reading_after_riichi(rule_set):
    """111222333mは、刻子3つにも順子3つにも読める。1mの暗槓で待ちは変わらない。"""
    return riichi_then_draw(rule_set, "1m 1m 1m 2m 2m 2m 3m 3m 3m 7s 8s 9s 5p", "1m")


def fourth_copy_of_a_wait(rule_set):
    """1m・4m待ちで、4枚目の1mを引いた。暗槓すると、1mは使い切る。"""
    return riichi_then_draw(rule_set, "1m 1m 1m 2m 3m 4m 4m 4p 5p 6p 5s 5s 5s", "1m")


def wait_used_up_by_a_closed_kan(rule_set):
    """2mを暗槓済みの1113mに、1mを引いた。使い切った2mも待ちに数えると、待ちが変わる。"""
    hands = {
        E: "1m 1m 1m 2m 2m 2m 3m 5p 5p 5p 4s 5s 6s",
        S: "9m 9m 1p 3p 7p 2s 3s 7s E S W N F",
        W: "9m 7m 1p 3p 7p 2s 3s 7s E S W N F",
        N: "7m 8m 1p 3p 7p 2s 3s 7s E S W N F",
    }
    wall = scripted_wall(hands, "2m P P C 1m", dead="C 9p 9p 9p")
    compared = ComparedRound(wall, rule_set)
    compared.follow((E, "ankan 2m"), (E, "riichi"), (E, "discard C drawn"))
    while E not in compared.options():
        compared.play({})
    return compared, E


def last_discard_after_a_kan(rule_set):
    """最後から2枚目のツモで東家が暗槓し、嶺上牌の後に東を切る。南家は東単騎で、ほかに役がない。"""
    other = "4m 8m 1p 5p 9p 2s 4s 9s S W N P C"
    hands = {
        E: "9m 9m 9m 1p 5p 9p 2s 4s 9s E S W N",
        S: "1m 2m 3m 5m 6m 7m 2p 3p 4p 6s 7s 8s E",
        W: other,
        N: other.replace("5p", "5pr"),
    }
    dead = "F F F C 3p 3p 3s 3s 8p 8p E E"
    wall = scripted_wall(hands, "9m", dead=dead, before=68)
    compared = ComparedRound(wall, rule_set)
    compared.follow((E, "ankan 9m"), (E, "discard E"))
    return compared, S


def after_a_yakuless_wait_nobody_could_answer(rule_set):
    """1m（役なし）と4m（三色同順）の両面待ち。1mには、誰も鳴けず、全員が見送りだけになる。"""
    other = "4m 7m 1p 5p 9p 2s 7s 9s E S W N 8m"
    hands = {
        E: "9m 9m 9m 1p 5p 9p 2s 7s 9s E S W N",
        S: "2m 3m P P 2p 3p 4p 6p 7p 8p 2s 3s 4s",
        W: other,
        N: other.replace("5p", "5pr"),
    }
    compared = ComparedRound(scripted_wall(hands, "F F 1m 4m"), rule_set)
    compared.follow((W, "discard 1m drawn"))
    if any(engine or miai for engine, miai in compared.options().values()):
        raise AssertionError("somebody can answer the first tile")
    compared.follow((N, "discard 4m drawn"))
    return compared, S


def after_a_yakuless_wait_passed(rule_set):
    """南家は1m（役なし）と白（役牌）のシャンポン待ち。1mが通り、同じ巡に白が出た。"""
    other = "4m 7m 1p 5p 9p 2s 7s 9s E S W N 8m"
    hands = {
        E: "9m 9m 9m 1p 5p 9p 2s 7s 9s E S W N",
        S: "1m 1m P P 2p 3p 4p 6p 7p 8p 4s 5s 6s",
        W: other,
        N: other.replace("5p", "5pr"),
    }
    compared = ComparedRound(scripted_wall(hands, "F F 1m P"), rule_set)
    compared.follow((W, "discard 1m drawn"), (N, "discard P drawn"))
    return compared, S


KNOWN = {
    # 場面: (作り方, 外すと差が戻る設定, 席, 片方だけに出る手)
    "kokushi": (
        kokushi_on_a_closed_kan,
        {"kokushi_ankan_chankan_enabled": False},
        ("only Miai", "ron"),
    ),
    "reading": (
        another_reading_after_riichi,
        {"riichi_ankan_policy": "PRESERVE_WAIT_AND_DECOMPOSITION"},
        ("only Miai", "ankan 1m"),
    ),
    "fourth copy": (
        fourth_copy_of_a_wait,
        {"riichi_ankan_policy": "PRESERVE_WAIT_ONLY"},
        ("only Miai", "ankan 1m"),
    ),
    "used up": (
        wait_used_up_by_a_closed_kan,
        {"riichi_ankan_policy": "PRESERVE_WAIT_ONLY"},
        ("only engine", "ankan 1m"),
    ),
    "last discard": (
        last_discard_after_a_kan,
        {"houtei_after_rinshan_enabled": False},
        ("only Miai", "ron"),
    ),
    "yakuless wait without a window": (
        after_a_yakuless_wait_nobody_could_answer,
        {"yakuless_wait_furiten_enabled": False},
        ("only engine", "ron"),
    ),
    "yakuless wait": (
        after_a_yakuless_wait_passed,
        {"yakuless_wait_furiten_enabled": False},
        ("only engine", "ron"),
    ),
}


def ron_on_an_added_kan(rule_set):
    """東家が3mをポンし、後で4枚目を加える。西家は3m待ちで、ほかに役がない。"""
    hands = {
        E: "3m 3m 1p 5p 9p 2s 4s 9s E S W N 9m",
        S: "7m 9m 1p 5p 8p 2s 4s 9s E S W N F",
        W: "1m 2m 5m 6m 7m 2p 3p 4p 6s 7s 8s 9p 9p",
        N: "7m 9m 1p 5p 8p 2s 4s 9s E S W N F",
    }
    compared = ComparedRound(scripted_wall(hands, "C 3m P P P 3m"), rule_set)
    compared.follow((S, "discard 3m drawn"), (E, "pon"), (E, "discard E"))
    compared.follow((E, "kakan 3m"))
    return compared, W


def added_kan_with_another_pon(rule_set):
    """東家が5m（赤を含む）と白をポンし、どちらの4枚目も持つ。加槓が2つ並ぶ。"""
    other = "7m 9m 1p 5p 8p 2s 4s 9s E S W N F"
    hands = {
        E: "P P P 5m 5mr 1p 9p 2s 4s 9s E S W",
        S: other,
        W: other,
        N: other.replace("W", "C"),
    }
    wall = scripted_wall(hands, "3p 5m P C 3p 3p 5m")
    compared = ComparedRound(wall, rule_set)
    compared.follow((S, "discard 5m drawn"), (E, "pon red"), (E, "discard 1p"))
    compared.follow((S, "discard P drawn"), (E, "pon"), (E, "discard 9p"))
    while E not in compared.options():
        compared.play({})
    return compared, E


def win_on_the_last_draw(rule_set):
    """南家が、最後のツモで東単騎を引く。"""
    other = "4m 8m 1p 5p 9p 2s 4s 9s S W N P C"
    hands = {
        E: "9m 9m 9m 1p 5p 9p 2s 4s 9s P S W N",
        S: "1m 2m 3m 5m 6m 7m 2p 3p 4p 6s 7s 8s E",
        W: other,
        N: other.replace("5p", "5pr"),
    }
    compared = ComparedRound(
        scripted_wall(hands, "E", dead="F F F F E E", before=69), rule_set
    )
    while S not in compared.options() or compared.state.remaining_count:
        compared.play({})
    return compared, S


def calls_with_red_fives(rule_set):
    """南家は、赤と普通の5を両方持つ。4pのチーを見送った後、5mが出る。"""
    hands = {
        E: "9m 9m 1p 4p 9p 2s 4s 9s E S W N P",
        S: "5m 5m 5mr 5p 5pr 6p 3p 1s 9s E S W C",
        W: "7m 9m 1p 2p 8p 2s 4s 9s E S W N F",
        N: "7m 9m 1p 2p 8p 2s 4s 9s E S W N F",
    }
    compared = ComparedRound(scripted_wall(hands, "C 1m 5m"), rule_set)
    compared.follow((E, "discard 4p"), (W, "discard 5m drawn"))
    return compared, S


OTHERS = {
    "added kan with another pon": added_kan_with_another_pon,
    "ron on an added kan": ron_on_an_added_kan,
    "win on the last draw": win_on_the_last_draw,
    "calls with red fives": calls_with_red_fives,
}
"""差はないが、乱数では出にくい場面。"""


# ---------------------------------------------------------------------------
# 乱数で作った山
# ---------------------------------------------------------------------------

STYLES = {
    # 種類: (順子より刻子を作る割合, 鳴く割合, 槓する割合, 立直する割合, 和了する割合)
    "mixed": (0.45, 0.45, 0.8, 0.6, 0.15),
    "riichi": (0.75, 0.02, 0.8, 1.0, 0.15),
    "last tiles": (0.7, 0.45, 0.8, 0.6, 0.15),
    "calls": (0.35, 0.9, 0.05, 0.1, 0.15),
    "orphans": (0.45, 0.05, 0.8, 0.6, 0.15),
    "missed": (0.45, 0.6, 0.8, 0.05, 0.0),
}


def random_wall(rng: random.Random, style: str, *, live: int | None = None) -> Wall:
    """聴牌に近い配牌と、``style`` の場面が起きやすいツモ順の山。

    ``live`` は配牌を含む枚数。指定しなければ、短い山も混ぜる。
    """
    pool = list(STANDARD_TILES)
    rng.shuffle(pool)
    triplets = STYLES[style][0]

    def take(kind: int) -> list:
        for index, tile in enumerate(pool):
            if tile.tile_type.id == kind:
                return [pool.pop(index)]
        return []

    hands = []
    for _ in SEATS:
        hand = []
        if rng.random() < (0.5 if style == "orphans" else 0.08):
            hand = [tile for kind in ORPHANS for tile in take(kind)]
        while len(hand) < 11 and rng.random() < 0.95:
            if rng.random() < triplets:
                kinds = [rng.randrange(34)] * rng.choice((2, 3, 3, 4))
            else:
                low = rng.randrange(3) * 9 + rng.randrange(7)
                kinds = [low, low + 1, low + 2]
            hand += [tile for kind in kinds for tile in take(kind)]
        pool += hand[13:]
        hand = hand[:13]
        while len(hand) < 13:
            hand.append(pool.pop())
        hands.append(hand)
    first = set()
    for hand in hands:
        held = Counter(tile.tile_type.id for tile in hand)
        if style == "missed":
            first |= waits(tuple(held[kind] for kind in range(34)))
            first |= {kind for kind in held if held[kind] == 2}
        elif style != "calls":
            first |= {kind for kind in held if held[kind] == 3}
    rng.shuffle(pool)
    pool.sort(key=lambda tile: tile.tile_type.id not in first)
    short = style == "last tiles"
    if live is None:
        live = rng.choice((58, 59, 60, 61) if short else (122, 90, 66))
    draws = pool[: live - 52]
    if rng.random() < 0.5:
        rng.shuffle(draws)
    left = pool[live - 52 :]
    return build_wall(hands, draws, left[:DEAD_WALL], [], live)


# ---------------------------------------------------------------------------
# 1席ずつの行。対局と同じengineの進行と、同じイベント列で作る
# ---------------------------------------------------------------------------

FULL_WALL = 122
"""配牌を含む、王牌を除いた全部の枚数。Miaiは残り70枚で局を始める。"""


@dataclass(frozen=True)
class Step:
    """botへ渡す1行。自席の判断なら、その観測とengineの合法手を持つ。"""

    line: str
    observation: SeatObservation | None = None
    options: tuple[actions.ActionDescriptor, ...] = ()
    declarations: tuple[actions.ActionDescriptor, ...] = ()
    """立直できる時の、宣言牌の合法手。この後で立直を選ぶかどうかによらない。"""

    @property
    def has_choice(self) -> bool:
        """見送りだけの場面は除く。engineは聞くが、Miaiは手を並べない。"""
        passes = [type(x) is actions.PassActionDescriptor for x in self.options]
        return not all(passes)


@dataclass(frozen=True)
class SeatScript:
    name: str
    seat: int
    steps: tuple[Step, ...]

    @property
    def choices(self) -> list[Step]:
        return [step for step in self.steps if step.has_choice]


class SyntheticMatch(MatchState):
    """山だけを差し替えた半荘。局の進行・精算・終了はengineのまま。"""

    def __init__(self, walls: Iterator[Wall], **options):
        rules = options.pop("rules", None) or stage_a_rules()
        super().__init__(seed=options.pop("seed", 0), rules=rules, **options)
        self._walls = walls

    def start_round(self) -> RoundState:
        super().start_round()
        self._active_round = RoundState(
            next(self._walls),
            round_start_points=self.scores.as_dict(),
            dealer_seat=self.position.dealer_seat,
            prevailing_wind=self.position.prevailing_wind,
            rules=self.rules,
        )
        self._active_round.deal()
        return self._active_round


def _declarations(match: MatchState, seat: Seat, options: tuple) -> tuple:
    """同じ状態のコピーで立直を選び、engineが次に聞く打牌の合法手を得る。"""
    if not any(type(x) is actions.RiichiActionDescriptor for x in options):
        return ()
    branch = copy.deepcopy(match.active_round)
    branch.apply(seat, RiichiLegalAction(), expected_revision=branch.revision)
    return project_legal_actions(branch.legal_actions(seat), branch).options


class _Enough(Exception):
    """必要な所まで進んだ。"""


Choose = Callable[[Seat, SeatObservation, tuple], actions.ActionDescriptor]


def seat_scripts(
    name: str, match: MatchState, choose: Choose, *, rounds: int
) -> tuple[list[SeatScript], int]:
    """``choose`` の手で ``rounds`` 局まで進める。選択のあった席の行と、終わった局数を返す。"""
    streams = {seat: SeatEventStream(seat) for seat in SEATS}
    steps = {seat: [Step(event_line(OPENING_EVENT))] for seat in SEATS}
    finished = []

    def selector(seat: Seat):
        def select(observation, options):
            *before, last = streams[seat].events_for(observation)
            steps[seat] += [Step(event_line(event)) for event in before]
            declarations = _declarations(match, seat, options)
            asked = Step(event_line(last), observation, options, declarations)
            steps[seat].append(asked)
            return choose(seat, observation, options)

        return select

    def deliver(items: tuple) -> None:
        for stream in streams.values():
            stream.on_delivery(items)

    def completed(evidence) -> None:
        finished.append(evidence)
        if len(finished) == rounds:
            raise _Enough

    try:
        run_hanchan(
            match,
            {seat: selector(seat) for seat in SEATS},
            on_delivery=deliver,
            on_round_evidence_complete=completed,
        )
    except _Enough:
        pass
    for seat in SEATS:
        steps[seat] += [Step(event_line(event)) for event in streams[seat].finish()]
    scripts = [SeatScript(name, i, tuple(steps[s])) for i, s in enumerate(SEATS)]
    return [script for script in scripts if script.choices], len(finished)


def label(action: actions.ActionDescriptor) -> str:
    """``_miai_teacher_legal`` と同じ書き方の手。"""
    kind = type(action).__name__.removesuffix("ActionDescriptor").lower()
    match action:
        case actions.DiscardActionDescriptor():
            drawn = " drawn" if action.is_tsumogiri else ""
            return f"discard {tile_name(action.tile)}{drawn}"
        case actions.AnkanActionDescriptor():
            return f"ankan {NAMES[action.tiles[0].tile_type.id]}"
        case actions.KakanActionDescriptor():
            return f"kakan {NAMES[action.tile.tile_type.id]}"
        case actions.PonActionDescriptor() | actions.ChiActionDescriptor():
            used = action.consumed_tiles
            red = " red" if any(tile.is_red for tile in used) else ""
            names = [NAMES[tile.tile_type.id] for tile in used]
            return f"pon{red}" if kind == "pon" else f"chi {' '.join(names)}{red}"
        case actions.NineTerminalsActionDescriptor():
            return "nine terminals"
    return kind


def _follow(steps: list[tuple[Seat, str]], target: Seat, wall: int) -> Choose:
    """決めた手を順に選び、残り ``wall`` 枚で ``target`` が判断する所で終える。"""
    left = list(steps)

    def choose(seat, observation, options):
        there = observation.remaining_live_wall_count == wall
        if not left and seat is target and there:
            raise _Enough
        named = {label(option): option for option in options}
        if left and left[0][0] is seat and left[0][1] in named:
            return named[left.pop(0)[1]]
        if "pass" in named:
            return named["pass"]
        return named[min(named, key=lambda name: (not name.endswith("drawn"), name))]

    return choose


def fixed_scripts() -> list[SeatScript]:
    """``KNOWN`` と ``OTHERS`` の場面。"""
    scripts = []
    known = {name: position for name, (position, _, _) in KNOWN.items()}
    for name, position in (known | OTHERS).items():
        compared, target = position(stage_a_rules())
        compared.options()  # 次の判断まで進めてから、残りの枚数を読む
        choose = _follow(compared.steps, target, compared.state.remaining_count)
        match = SyntheticMatch(iter([compared.wall]))
        found, finished = seat_scripts(name, match, choose, rounds=1)
        if finished:
            raise AssertionError(f"the round ended before the position: {name}")
        scripts += found
    return scripts


def _at_random(rng: random.Random, style: str) -> Choose:
    """場面ごとの選択。聴牌を保つ打牌、鳴き、槓、立直、見逃しを混ぜる。"""
    _, call, kan, reach, win = STYLES[style]
    chance = {
        actions.AnkanActionDescriptor: kan,
        actions.KakanActionDescriptor: kan,
        actions.DaiminkanActionDescriptor: kan,
        actions.NineTerminalsActionDescriptor: 0.1,
        actions.PassActionDescriptor: 0.0,
        actions.RiichiActionDescriptor: reach,
        actions.RonActionDescriptor: win,
        actions.TsumoActionDescriptor: win,
    }

    def choose(_seat, observation, options):
        mixed = rng.sample(options, len(options))
        discards = [x for x in mixed if type(x) is actions.DiscardActionDescriptor]
        for option in mixed:
            if option not in discards and rng.random() < chance.get(type(option), call):
                return option
        if not discards:
            kind = actions.PassActionDescriptor
            return next(option for option in options if type(option) is kind)
        if rng.random() < 0.15:
            return discards[0]
        held = Counter(tile.tile_type.id for tile in observation.hand_tiles)
        return min(discards, key=lambda option: _loss(held, option.tile.tile_type.id))

    return choose


def _loss(held: Counter, kind: int) -> tuple:
    """聴牌を保ち、浮いた牌から切る順。"""
    left = held - Counter([kind])
    near = [t for t in range(kind - 2, kind + 3) if kind < 27 and t // 9 == kind // 9]
    return (
        not waits(tuple(left[item] for item in range(34))),
        3 * held[kind] + sum(held[item] for item in near if item != kind),
    )


RANDOM_SEED = 155
"""乱数の種。台帳のseedとは関係なく、対局のseedとしては使わない。"""
RANDOM_ROUNDS = 5
"""山の種類ごとの局数。点数がなくなって終われば、次の半荘で続ける。"""
POOR = dict(zip(SEATS, (25_000, 900, 1_000, 73_100), strict=True))
"""立直できない点数の席を含む、開始時の点数。"""


def random_scripts() -> list[SeatScript]:
    rng = random.Random(RANDOM_SEED)
    scripts = []
    starts = {style: (style, None) for style in STYLES}
    starts["few points"] = ("riichi", POOR)
    for name, (style, scores) in starts.items():
        walls = (random_wall(rng, style, live=FULL_WALL) for _ in itertools.count())
        choose = _at_random(rng, style)
        left = RANDOM_ROUNDS
        for number in itertools.count(1):
            match = SyntheticMatch(walls, starting_scores=scores)
            found, finished = seat_scripts(
                f"random: {name} {number}", match, choose, rounds=left
            )
            scripts += found
            left -= finished
            if not left:
                break
    return scripts


# ---------------------------------------------------------------------------
# 確かめた手の種類
# ---------------------------------------------------------------------------

_KIND = ObservationDecisionKind
REQUIRED = frozenset(
    {
        *("discard", "riichi", "tsumo", "ron", "ankan", "kakan", "daiminkan"),
        *("pon", "chi", "pass", "nineterminals"),
        *("riichi: choice", "riichi: red", "riichi: drawn or held"),
        *("riichi: not enough points", "riichi discard"),
        *("discard: red or plain", "discard: drawn or held", "discard: after a call"),
        *("chi: red or plain", "pon: red or plain", "ankan: red", "kakan: red"),
        *("daiminkan: red", "kakan: another pon", "ron: added kan"),
        *("ron: closed kan", "ron: last tile", "tsumo: last tile"),
    }
)
"""1度も出なければ、確かめたことにしない場面。"""


def covered(step: Step) -> set[str]:
    """1つの選択が、合法手として含む場面。"""
    observation = step.observation
    where, wall = observation.decision_kind, observation.remaining_live_wall_count
    kinds = (type(option).__name__ for option in step.options)
    found = {kind.removesuffix("ActionDescriptor").lower() for kind in kinds}
    if wall == 0:
        found |= {f"{kind}: last tile" for kind in ("ron", "tsumo") if kind in found}
    for option in step.options:
        match option:
            case actions.AnkanActionDescriptor():
                found |= _with_red("ankan", option.tiles)
            case actions.DaiminkanActionDescriptor():
                found |= _with_red("daiminkan", option.consumed_tiles)
            case actions.KakanActionDescriptor():
                pons = _own_pons(observation)
                kind = option.tile.tile_type
                same = [tile for pon in pons for tile in pon if tile.tile_type == kind]
                found |= _with_red("kakan", [*same, option.tile])
                if len(pons) > 1:
                    found.add("kakan: another pon")
    for kind, name in _CALLS.items():
        used = [x.consumed_tiles for x in step.options if type(x) is kind]
        plain = [tuple(tile.tile_type for tile in tiles) for tiles in used]
        if len(set(plain)) < len(plain):
            found.add(f"{name}: red or plain")
    if where is _KIND.TURN:
        found |= _discards("discard", step.options)
        if observation.drawn_tile is None:
            found.add("discard: after a call")
        if step.declarations:
            found |= _discards("riichi", step.declarations)
        if _poor_but_ready(observation):
            found.add("riichi: not enough points")
    if where is _KIND.RIICHI_DISCARD:
        found.add("riichi discard")
    if "ron" in found and where is _KIND.KAKAN_REACTION:
        found.add("ron: added kan")
    if "ron" in found and where is _KIND.ANKAN_REACTION:
        found.add("ron: closed kan")
    return found


_CALLS = {actions.ChiActionDescriptor: "chi", actions.PonActionDescriptor: "pon"}


def _with_red(name: str, tiles) -> set[str]:
    return {f"{name}: red"} if any(tile.is_red for tile in tiles) else set()


def _own_pons(observation: SeatObservation) -> list[tuple]:
    seat = observation.viewer_seat
    own = next(item.melds for item in observation.melds if item.seat is seat)
    return [meld.tiles for meld in own if meld.meld_type is PublicMeldType.PON]


def _discards(name: str, options) -> set[str]:
    """打牌（または立直の宣言牌）の候補の、赤・手出しの使い分け。"""
    chosen = {
        (option.tile, option.is_tsumogiri)
        for option in options
        if type(option) is actions.DiscardActionDescriptor
    }
    tiles = {tile for tile, _ in chosen}
    found = {f"{name}: choice"} if len(tiles) > 1 else set()
    found |= _with_red(name, tiles)
    if len({tile.tile_type for tile in tiles}) < len(tiles):
        found.add(f"{name}: red or plain")
    if len(tiles) < len(chosen):
        found.add(f"{name}: drawn or held")
    return found


def _poor_but_ready(observation: SeatObservation) -> bool:
    """門前で聴牌し、点数だけが足りない。"""
    seat, held = observation.viewer_seat, observation.hand_tiles
    points = next(item.points for item in observation.scores if item.seat is seat)
    if points >= 1_000 or len(held) != 14 or observation.remaining_live_wall_count < 4:
        return False
    counts = Counter(tile.tile_type.id for tile in held)
    return any(
        waits(tuple((counts - Counter([kind]))[item] for item in range(34)))
        for kind in counts
    )
