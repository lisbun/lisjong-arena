"""Miai v2612が選べる手の条件を、公開ソースを読んで自分で書き直したもの。

engineの合法手と両方向に比べるための、test専用の独立した実装。engineからは、牌・副露・河・残り枚数
などの事実だけを読み、待ち・役・フリテン・合法手の計算は使わない。コードは取り込んでいない。

手は、engineとMiaiで同じ文字列にして比べる（``discard 5mr drawn``、``chi 2m 3m``、``ankan 1m`` など）。
``ComparedRound`` は、engineの合法手だけで1局を進めながら、すべての選択の場面で両者を比べる。
"""

from collections import Counter
from functools import cache, lru_cache
from itertools import product

from lisjong_engine import legal_action as actions
from lisjong_engine.meld import Ankan, Chi, Daiminkan, Kakan, Pon
from lisjong_engine.public_state import PublicTile
from lisjong_engine.round_phase import RoundPhase
from lisjong_engine.round_state import RoundState
from lisjong_engine.seat import Seat
from lisjong_engine.tile import STANDARD_TILE_TYPES, STANDARD_TILES
from lisjong_engine.wall import Wall
from lisjong_engine.wind import Wind

from lisjong_arena.miai_teacher.tiles import tile_name

SEATS = tuple(Seat)
KINDS = range(34)
NAMES = tuple(tile_name(PublicTile(kind)) for kind in STANDARD_TILE_TYPES)
HONORS, DRAGONS = range(27, 34), frozenset({31, 32, 33})
ORPHANS = tuple(t for t in KINDS if t >= 27 or t % 9 in (0, 8))
FIRST_DRAW = 52
DEAD_WALL = 14

_OWN_TURN = (RoundPhase.AWAITING_DISCARD, RoundPhase.AWAITING_RIICHI_DISCARD)
_DRAWS = (RoundPhase.AWAITING_DRAW, RoundPhase.AWAITING_RINSHAN_DRAW)
_BY_ID = {tile.id: tile for tile in STANDARD_TILES}


def name_of(tile) -> str:
    return tile_name(PublicTile(tile.tile_type, tile.is_red))


# ---------------------------------------------------------------------------
# 牌姿。countsは、牌の種類（0〜33）ごとの枚数
# ---------------------------------------------------------------------------


def _less(counts: tuple, *kinds: int) -> tuple:
    left = list(counts)
    for kind in kinds:
        left[kind] -= 1
    return tuple(left)


@cache
def _suit_sets(counts: tuple, runs: bool) -> tuple:
    """1種類の数牌（または字牌）を面子だけに分ける、すべての分け方。"""
    first = next((t for t, count in enumerate(counts) if count), None)
    if first is None:
        return ((),)
    found = []
    if counts[first] >= 3:
        rest = _suit_sets(_less(counts, first, first, first), runs)
        found += [((False, first), *more) for more in rest]
    if runs and all(counts[first : first + 3]) and first <= 6:
        rest = _suit_sets(_less(counts, first, first + 1, first + 2), runs)
        found += [((True, first), *more) for more in rest]
    return tuple(found)


def _readings(counts: tuple) -> list:
    """雀頭1つと面子に分ける、すべての分け方。面子は (順子か, 最小の牌)。"""
    found = []
    for pair in KINDS:
        if counts[pair] < 2:
            continue
        left = _less(counts, pair, pair)
        suits = []
        for start in (0, 9, 18, 27):
            sets = _suit_sets(left[start : start + 9], start < 27)
            suits.append([[(run, start + low) for run, low in one] for one in sets])
        found += [(pair, sum(parts, [])) for parts in product(*suits)]
    return found


def _thirteen_orphans(counts: tuple) -> bool:
    return sum(counts) == 14 == sum(counts[t] for t in ORPHANS) and all(
        counts[t] for t in ORPHANS
    )


def _seven_pairs(counts: tuple) -> bool:
    return sum(counts) == 14 and set(counts) == {0, 2}


@lru_cache(20_000)
def waits(counts: tuple) -> frozenset:
    """手の内の枚数だけで数えた待ち。"""
    if sum(counts) % 3 != 1:
        return frozenset()
    found = set()
    for kind in KINDS:
        if counts[kind] < 4:
            full = counts[:kind] + (counts[kind] + 1,) + counts[kind + 1 :]
            if _thirteen_orphans(full) or _seven_pairs(full) or _readings(full):
                found.add(kind)
    return frozenset(found)


class Hand:
    """1席の手牌と副露。"""

    def __init__(self, state: RoundState, seat: Seat):
        self.tiles = state.hand_tiles(seat)
        held = Counter(tile.tile_type.id for tile in self.tiles)
        self.counts = tuple(held[kind] for kind in KINDS)
        self.melds: list[tuple[str, int]] = []
        """(種類, 最小の牌)"""
        self.called: int | None = None
        """最後の鳴きで取った牌。"""
        for meld in state.melds(seat):
            if isinstance(meld, Ankan):
                self.melds.append(("ankan", meld.tiles[0].tile_type.id))
                continue
            self.called = meld.called_tile.tile_type.id
            if isinstance(meld, Chi):
                used = [tile.tile_type.id for tile in meld.consumed_tiles]
                self.melds.append(("chi", min(self.called, *used)))
            elif isinstance(meld, Pon):
                self.melds.append(("pon", self.called))
            else:
                assert isinstance(meld, (Daiminkan, Kakan))
                self.melds.append(("kan", self.called))
        self.kans = sum(kind in ("ankan", "kan") for kind, _ in self.melds)
        self.closed = all(kind == "ankan" for kind, _ in self.melds)
        self.riichi = state.is_riichi_established(seat)
        winds = tuple(Wind)
        self.valued = DRAGONS | {
            27 + winds.index(state.seat_wind(seat)),
            27 + winds.index(state.prevailing_wind),
        }

    def waits(self, counts: tuple) -> frozenset:
        """自分で4枚使い切った牌を除いた待ち。"""
        melded = Counter()
        for kind, low in self.melds:
            if kind == "chi":
                melded.update(range(low, low + 3))
            else:
                melded[low] += 3 if kind == "pon" else 4
        return frozenset(t for t in waits(counts) if counts[t] + melded[t] < 4)


def _edge(kind: int) -> bool:
    return kind in ORPHANS


def has_yaku(hand: Hand, counts: tuple, winning: int, *, tsumo: bool, given: bool):
    """和了形に役があるか。``given`` は、嶺上・海底・河底・槍槓のどれかが付くこと。"""
    if not hand.melds and _thirteen_orphans(counts):
        return True
    if given or hand.riichi or (tsumo and hand.closed) or hand.kans >= 3:
        return True
    if not hand.melds and _seven_pairs(counts):
        return True
    kinds = {kind for kind in KINDS if counts[kind]}
    for meld, low in hand.melds:
        kinds.update(range(low, low + 3) if meld == "chi" else (low,))
    edges = [_edge(kind) for kind in kinds]
    suits = {kind // 9 for kind in kinds if kind < 27}
    if not any(edges) or all(edges) or len(suits) <= 1:
        return True  # 断么九、混老頭・清老頭・字一色、混一色・清一色
    return any(
        _reading_has_yaku(hand, pair, sets, winning, tsumo)
        for pair, sets in _readings(counts)
    )


def _reading_has_yaku(
    hand: Hand, pair: int, sets: list, winning: int, tsumo: bool
) -> bool:
    runs = [low for is_run, low in sets if is_run]
    triplets = [low for is_run, low in sets if not is_run]
    own_runs, own_triplets = tuple(runs), tuple(triplets)
    quads = 0
    for meld, low in hand.melds:
        (runs if meld == "chi" else triplets).append(low)
        quads += meld == "ankan"
    if not runs or hand.valued & set(triplets):
        return True  # 対々和、役牌
    if (
        _edge(pair)
        and all(_edge(low) for low in triplets)
        and all(low % 9 in (0, 6) for low in runs)
    ):
        return True  # 混全帯么九
    if any({suit, suit + 3, suit + 6} <= set(runs) for suit in (0, 9, 18)):
        return True  # 一気通貫
    if any(
        {rank, rank + 9, rank + 18} <= set(group)
        for group in (runs, triplets)
        for rank in range(9)
    ):
        return True  # 三色同順・三色同刻
    if pair in DRAGONS and len(DRAGONS & set(triplets)) == 2:
        return True  # 小三元
    if hand.closed:
        if len(set(runs)) < len(runs):
            return True  # 一盃口
        both_sides = any(
            (winning == low and low % 9 < 6) or (winning == low + 2 and low % 9 > 0)
            for low in own_runs
        )
        if len(runs) == 4 and pair not in hand.valued and both_sides:
            return True  # 平和
    concealed = quads + len(own_triplets)
    in_a_run = any(low <= winning <= low + 2 for low in own_runs)
    if not tsumo and winning in own_triplets and winning != pair and not in_a_run:
        concealed -= 1  # ロンした牌で完成した刻子
    return concealed >= 3  # 三暗刻


# ---------------------------------------------------------------------------
# 選べる手
# ---------------------------------------------------------------------------


class MiaiMemory:
    """Miaiが打牌をまたいで覚えている状態。"""

    def __init__(self):
        self.furiten: set[Seat] = set()
        """当たり牌を見逃した席（役のない当たり牌も含む）。"""
        self.discarded: set[Seat] = set()
        self.uninterrupted = True
        self.rinshan = False

    def release(self, seat: Seat, *, riichi: bool) -> None:
        if not riichi:
            self.furiten.discard(seat)


def _forbidden(called: int, low: int) -> set[int]:
    """チーの直後に切れない牌（同じ牌と、反対側の筋）。"""
    found = {called}
    if called == low and called % 9 < 6:
        found.add(called + 3)
    if called == low + 2 and called % 9 > 2:
        found.add(called - 3)
    return found


def _own_turn(state: RoundState, seat: Seat, memory: MiaiMemory) -> set[str]:
    hand, drawn, wall = Hand(state, seat), state.drawn_tile, state.remaining_count

    def discards(allowed) -> set[str]:
        return {
            f"discard {name_of(tile)}"
            + (" drawn" if drawn is not None and tile.id == drawn.id else "")
            for tile in hand.tiles
            if tile.tile_type.id in allowed
        }

    counts = hand.counts
    held = {kind for kind in KINDS if counts[kind]}
    ready = {kind for kind in held if hand.waits(_less(counts, kind))}
    if state.phase is RoundPhase.AWAITING_RIICHI_DISCARD:
        return discards(ready)
    if drawn is None:
        meld, low = hand.melds[-1]
        bad = _forbidden(hand.called, low) if meld == "chi" else {low}
        return discards(held - bad)
    new = drawn.tile_type.id
    if hand.riichi:
        found = {f"discard {name_of(drawn)} drawn"}
    else:
        found = discards(held)
        points = state.round_start_points[seat]
        if hand.closed and points >= 1_000 and wall >= 4 and ready:
            found.add("riichi")
    given = memory.rinshan or wall == 0
    if new in hand.waits(_less(counts, new)) and has_yaku(
        hand, counts, new, tsumo=True, given=given
    ):
        found.add("tsumo")
    if wall and sum(Hand(state, other).kans for other in SEATS) < 4:
        for kind in held:
            if counts[kind] == 4 and (
                not hand.riichi or (kind == new and _keeps_the_waits(counts, kind))
            ):
                found.add(f"ankan {NAMES[kind]}")
            if ("pon", kind) in hand.melds and not hand.riichi:
                found.add(f"kakan {NAMES[kind]}")
    untouched = memory.uninterrupted and seat not in memory.discarded
    if untouched and sum(counts[kind] > 0 for kind in ORPHANS) >= 9:
        found.add("nine terminals")
    return found


def _keeps_the_waits(counts: tuple, kind: int) -> bool:
    """立直後の暗槓。手の内の枚数だけで、前と後の待ちを比べる。"""
    before = waits(_less(counts, kind))
    return bool(before) and before == waits(_less(counts, *[kind] * 4))


def _open_tile(state: RoundState) -> tuple[RoundPhase, Seat, object]:
    """ほかの席が反応できる牌。反応の場面の種類、持ち主、牌。"""
    if state.phase is RoundPhase.AWAITING_REACTIONS:
        return state.phase, state.pending_discarder, state.pending_discard.tile
    kakan = state.phase is RoundPhase.AWAITING_KAKAN_REACTIONS
    pending = state.pending_kakan if kakan else state.pending_ankan
    return state.phase, pending.seat, pending.target_tile


def completes(state: RoundState, seat: Seat, kind: int) -> bool:
    """役やフリテンに関係なく、その牌で和了の形になるか。"""
    return kind in waits(Hand(state, seat).counts)


def _reaction(
    state: RoundState,
    seat: Seat,
    memory: MiaiMemory,
    phase: RoundPhase,
    source: Seat,
    tile,
) -> set[str]:
    hand, wall = Hand(state, seat), state.remaining_count
    counts, kind = hand.counts, tile.tile_type.id
    full = counts[:kind] + (counts[kind] + 1,) + counts[kind + 1 :]
    own_waits = hand.waits(counts)
    river = {item.tile.tile_type.id for item in state.discards(seat)}
    if phase is RoundPhase.AWAITING_ANKAN_REACTIONS:
        yaku = _thirteen_orphans(full)
    else:
        kakan = phase is RoundPhase.AWAITING_KAKAN_REACTIONS
        yaku = has_yaku(hand, full, kind, tsumo=False, given=kakan or wall == 0)
    found = set()
    furiten = seat in memory.furiten or own_waits & river
    if kind in own_waits and yaku and not furiten:
        found.add("ron")
    if phase is not RoundPhase.AWAITING_REACTIONS or hand.riichi or not wall:
        return found
    red = Counter(item.tile_type.id for item in hand.tiles if item.is_red)
    if counts[kind] - red[kind] >= 2:
        found.add("pon")
    if counts[kind] > red[kind] > 0:
        found.add("pon red")
    if counts[kind] == 3 and sum(Hand(state, other).kans for other in SEATS) < 4:
        found.add("daiminkan")
    if kind < 27 and SEATS[(SEATS.index(source) + 1) % 4] is seat:
        for low in (kind, kind - 1, kind - 2):
            if low // 9 != kind // 9 or low % 9 > 6 or low < 0:
                continue
            first, second = (t for t in (low, low + 1, low + 2) if t != kind)
            if not counts[first] or not counts[second]:
                continue
            left = _less(counts, first, second)
            if not any(left[t] for t in set(KINDS) - _forbidden(kind, low)):
                continue  # 鳴いた後に切れる牌がない
            name = f"chi {NAMES[first]} {NAMES[second]}"
            if counts[first] > red[first] and counts[second] > red[second]:
                found.add(name)
            if red[first] or red[second]:
                found.add(f"{name} red")
    return found


def engine_options(state: RoundState, seat: Seat) -> dict[str, object]:
    """engineの合法手（見送りを除く）。同じ文字列になる手は、選んでも結果が同じ。"""
    found = {}
    for action in state.legal_actions(seat).actions:
        match action:
            case actions.PassLegalAction():
                continue
            case actions.DiscardLegalAction():
                drawn = " drawn" if action.tile_id == state.drawn_tile_id else ""
                name = f"discard {name_of(_BY_ID[action.tile_id])}{drawn}"
            case actions.AnkanLegalAction():
                name = f"ankan {NAMES[_BY_ID[action.tile_ids[0]].tile_type.id]}"
            case actions.KakanLegalAction():
                name = f"kakan {NAMES[_BY_ID[action.added_tile_id].tile_type.id]}"
            case actions.PonLegalAction() | actions.ChiLegalAction():
                used = [_BY_ID[item] for item in action.consumed_tile_ids]
                name = "pon"
                if isinstance(action, actions.ChiLegalAction):
                    low, high = sorted(tile.tile_type.id for tile in used)
                    name = f"chi {NAMES[low]} {NAMES[high]}"
                name += " red" if any(tile.is_red for tile in used) else ""
            case actions.NineTerminalsLegalAction():
                name = "nine terminals"
            case _:
                name = type(action).__name__.removesuffix("LegalAction").lower()
        found[name] = action
    return found


# ---------------------------------------------------------------------------
# 1局
# ---------------------------------------------------------------------------


class ComparedRound:
    """engineの合法手だけで1局を進め、選択の場面ごとに両者を比べる。"""

    def __init__(self, wall: Wall, rules, **options):
        options.setdefault("round_start_points", dict.fromkeys(SEATS, 25_000))
        options.setdefault("dealer_seat", SEATS[0])
        options.setdefault("prevailing_wind", Wind.EAST)
        self.wall = wall
        self.steps: list[tuple[Seat, str]] = []
        """``follow`` で選んだ手。山と合わせると、同じ局面をもう一度作れる。"""
        self.state = RoundState(wall, rules=rules, **options)
        self.state.deal()
        self.memory = MiaiMemory()
        self.offered: Counter[str] = Counter()
        """engineかMiaiが出した手の種類と、その回数。"""
        self.differences: Counter[tuple[str, str]] = Counter()
        """(片方だけが出した側, 手)。"""
        self.decisions = 0
        self._current: tuple[int, dict] | None = None

    def options(self) -> dict[Seat, tuple[dict, set]]:
        """次の選択の場面まで進め、選ぶ席ごとの (engineの手, Miaiの手) を返す。"""
        state = self.state
        while state.phase in _DRAWS:
            seat = state.current_seat
            self.memory.rinshan = state.phase is RoundPhase.AWAITING_RINSHAN_DRAW
            if self.memory.rinshan:
                state.draw_rinshan(seat)
                self.memory.uninterrupted = False
            else:
                state.draw(seat)
            self.memory.release(seat, riichi=state.is_riichi_established(seat))
        if self._current is None or self._current[0] != state.revision:
            own = state.phase in _OWN_TURN
            seats = (state.current_seat,) if own else state.reacting_seats
            found = {seat: self._compare(seat) for seat in seats}
            self._current = (state.revision, found)
        return self._current[1]

    def _compare(self, seat: Seat) -> tuple[dict, set]:
        state = self.state
        engine = engine_options(state, seat)
        if state.phase in _OWN_TURN:
            miai = _own_turn(state, seat, self.memory)
        else:
            miai = _reaction(state, seat, self.memory, *_open_tile(state))
        self.decisions += 1
        self._count(set(engine), miai)
        return engine, miai

    def _count(self, engine: set[str], miai: set[str]) -> None:
        self.offered.update(name.split()[0] for name in engine | miai)
        self.differences.update(("only Miai", name) for name in miai - engine)
        self.differences.update(("only engine", name) for name in engine - miai)

    def play(self, chosen: dict[Seat, str]) -> None:
        """選ばなかった席は、ツモ切りか見送りにする。"""
        state, memory, found = self.state, self.memory, self.options()
        if state.phase in _OWN_TURN:
            ((seat, (engine, _)),) = found.items()
            default = min(engine, key=lambda name: (not name.endswith("drawn"), name))
            action = engine[chosen.get(seat, default)]
            state.apply(seat, action, expected_revision=state.revision)
            if isinstance(action, actions.DiscardLegalAction):
                memory.discarded.add(seat)
                memory.release(seat, riichi=state.is_riichi_established(seat))
                tile = _BY_ID[action.tile_id]
                self._unopened(RoundPhase.AWAITING_REACTIONS, seat, tile)
            elif isinstance(action, actions.AnkanLegalAction):
                tile = _BY_ID[action.tile_ids[0]]
                self._unopened(RoundPhase.AWAITING_ANKAN_REACTIONS, seat, tile)
            return
        self._pass(*_open_tile(state))
        picked = {}
        for seat, (engine, _) in found.items():
            picked[seat] = engine.get(chosen.get(seat)) or next(
                action
                for action in state.legal_actions(seat).actions
                if isinstance(action, actions.PassLegalAction)
            )
        state.resolve_reactions(picked, expected_revision=state.revision)
        if state.phase in (*_OWN_TURN, RoundPhase.AWAITING_RINSHAN_DRAW):
            memory.uninterrupted = False

    def _unopened(self, phase: RoundPhase, source: Seat, tile) -> None:
        """engineが反応を聞かずに進めた牌。Miaiに選べる手があれば、差に数える。"""
        if self.state.reacting_seats:
            return
        for seat in SEATS:
            if seat is not source:
                miai = _reaction(self.state, seat, self.memory, phase, source, tile)
                self._count(set(), miai)
        self._pass(phase, source, tile)

    def _pass(self, phase: RoundPhase, source: Seat, tile) -> None:
        """牌が通った。打牌なら役のない当たり牌でも、槓ならロンできた時だけ、見逃しになる。"""
        for seat in SEATS:
            if seat is source:
                continue
            if phase is RoundPhase.AWAITING_REACTIONS:
                missed = completes(self.state, seat, tile.tile_type.id)
            else:
                missed = "ron" in _reaction(
                    self.state, seat, self.memory, phase, source, tile
                )
            if missed:
                self.memory.furiten.add(seat)

    def follow(self, *steps: tuple[Seat, str]) -> None:
        """決めた手を順に選ぶ。間の選択は、ツモ切りと見送り。"""
        self.steps += steps
        left = list(steps)
        while left:
            found = self.options()
            if not found:
                raise AssertionError(f"the round ended before {left[0]}")
            seat, name = left[0]
            ready = seat in found and name in found[seat][0]
            self.play({seat: left.pop(0)[1]} if ready else {})

    @property
    def finished(self) -> bool:
        return not self.options()


def scripted_wall(
    hands: dict, draws: str, *, live: int = 122, dead: str = "", before: int = 0
) -> Wall:
    """東家が親の山。``draws`` は配牌の後のツモ順、``dead`` の先頭4枚が嶺上牌。

    ``before`` は、``draws`` より前に、残りの牌から並べるツモの数。
    """
    pool = list(STANDARD_TILES)

    def take(names: str) -> list:
        taken = []
        for name in names.split():
            index = next(i for i, tile in enumerate(pool) if name_of(tile) == name)
            taken.append(pool.pop(index))
        return taken

    dead_wall, drawn = take(dead), take(draws)
    dealt = [take(hands[seat]) for seat in SEATS]
    drawn = pool[:before] + drawn
    return build_wall(dealt, drawn, dead_wall, pool[before:], live)


def build_wall(hands: list, draws: list, dead_wall: list, pool: list, live: int):
    """配牌・ツモ・王牌を並べ、残りを ``pool`` の先頭から埋める。"""
    order = [None] * FIRST_DRAW
    for index, hand in enumerate(hands):
        places = [*range(16 * 3)]
        own = [place for place in places if place // 4 % 4 == index] + [48 + index]
        for place, tile in zip(own, hand, strict=True):
            order[place] = tile
    rest = iter(pool)
    live_wall = [*order, *draws]
    live_wall += [next(rest) for _ in range(live - len(live_wall))]
    dead = [*dead_wall]
    dead += [next(rest) for _ in range(DEAD_WALL - len(dead))]
    return Wall(tuple(live_wall), tuple(dead))
