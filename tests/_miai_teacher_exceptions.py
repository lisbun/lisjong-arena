"""engineの合法手と、復元した合法手が違ってよい場面（段階C、lisbun/lisjong-project#155 票 v3 §6）。

``explain`` は、1つの判断の違いを、表の項目で全部説明できる時だけ項目を返す。起きる条件と、増減する手の
**両方**が合わなければ ``None`` で、呼ぶ側は止める。待ち・役・フリテンの計算は、engineにもRiichiEnvにも
頼らず、``_miai_teacher_legal`` の独立した実装を使う。片方が手を出さなかったことは、理由の証拠にしない。
"""

from collections.abc import Sequence
from enum import Enum

from _miai_teacher_legal import (
    KINDS,
    ORPHANS,
    SEATS,
    Hand,
    _forbidden,
    _keeps_the_waits,
    _less,
    _readings,
    _seven_pairs,
    _thirteen_orphans,
    has_yaku,
    waits,
)
from _miai_teacher_table_log import (
    Choice,
    Difference,
    PlayedRound,
    Restored,
    differences,
)
from lisjong import policy_contract as lisjong

from lisjong_arena.miai_teacher.riichi_waits import living_declarations
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai

_CATEGORIES = tuple(lisjong.TileCategory)
_KANS = ("ankan", "kakan", "daiminkan")


class Item(Enum):
    KOKUSHI_ON_A_CLOSED_KAN = 1
    CLOSED_KAN_AFTER_RIICHI = 2
    LAST_DISCARD_AFTER_A_KAN = 3
    YAKULESS_WAIT_PASSED = 4
    FURITEN_AFTER_A_CALL = 5
    CHI_WITHOUT_A_DISCARD = 6
    USED_UP_RIICHI = 7


def _kind(tile: lisjong.Tile) -> int:
    of = tile.tile_type
    return 9 * _CATEGORIES.index(of.category) + of.rank - 1


class SeenHand(Hand):
    """``PolicyInput`` だけから作る、自席の手牌と副露。"""

    def __init__(self, seen: lisjong.PolicyInput) -> None:
        held = [_kind(tile) for tile in seen.own_hand.concealed_tiles]
        self.counts = tuple(held.count(kind) for kind in KINDS)
        own = seen.players[int(seen.self_seat)]
        self.melds = []
        for meld in own.melds:
            low = min(_kind(tile) for tile in meld.tiles)
            name = {"ANKAN": "ankan", "CHI": "chi", "PON": "pon"}
            self.melds.append((name.get(meld.kind.name, "kan"), low))
        self.called = None
        self.kans = sum(kind in ("ankan", "kan") for kind, _ in self.melds)
        self.closed = all(kind == "ankan" for kind, _ in self.melds)
        self.riichi = own.riichi is lisjong.RiichiState.ACCEPTED
        turn = (int(seen.self_seat) - int(seen.round.dealer_seat)) % len(SEATS)
        prevailing = list(lisjong.Wind).index(seen.round.round_wind)
        self.valued = {31, 32, 33, 27 + turn, 27 + prevailing}


def _plus(counts: tuple, kind: int) -> tuple:
    return counts[:kind] + (counts[kind] + 1,) + counts[kind + 1 :]


def _groups(counts: tuple, *, without: int | None = None) -> set | None:
    """和了形の、雀頭と面子の分け方。``without`` の刻子を、どの分け方からも1つ除く。

    七対子か国士無双にも読める時と、``without`` の刻子がない分け方がある時は ``None``。
    """
    if _thirteen_orphans(counts) or _seven_pairs(counts):
        return None
    found = set()
    for pair, sets in _readings(counts):
        if without is not None:
            if (False, without) not in sets:
                return None
            sets = list(sets)
            sets.remove((False, without))
        found.add((pair, tuple(sorted(sets))))
    return found


def _standard_keeps(hand: Hand, kind: int) -> tuple[bool, bool]:
    """標準ルールの、立直後の暗槓の条件。(副露込みの待ちが同じか, 面子の分け方も同じか)。"""
    before, after = _less(hand.counts, kind), _less(hand.counts, *[kind] * 4)
    waiting = hand.waits(before)
    # 暗槓した牌は4枚とも使うので、後の待ちには残らない
    if waiting != hand.waits(after) - {kind}:
        return False, False
    return True, all(
        (own := _groups(_plus(before, tile), without=kind)) is not None
        and own == _groups(_plus(after, tile))
        for tile in waiting
    )


class _Decision:
    """1つの判断と、それより前のイベント。"""

    def __init__(
        self, played: PlayedRound, restored: Restored, found: Difference
    ) -> None:
        self.seat, self.index = found.key
        self.played = played
        self.events: Sequence[dict] = played.events
        ours = played.choices.get(found.key)
        theirs = restored.choices.get(found.key)
        self.restored: Choice | None = theirs
        self.input = (ours or theirs).input
        self.wall = self.input.round.live_wall_tiles_remaining
        if ours is None:
            self.wall -= 14
        self.hand = SeenHand(self.input)
        self.last = self.events[self.index]

    @property
    def last_kind(self) -> int:
        name = self.last.get("pai") or self.last["consumed"][0]
        return _kind(tile_from_mjai(name))

    def _own(self, *kinds: str) -> int:
        """自席の、指定した種類の最後のイベントの位置。"""
        return max(
            (
                i
                for i, event in enumerate(self.events[: self.index + 1])
                if event["type"] in kinds and event.get("actor") == self.seat
            ),
            default=0,
        )

    def _offered_ron(self, index: int) -> bool:
        """engineが、その位置の牌へのロンを出し、この席が見送ったか。"""
        choice = self.played.choices.get((self.seat, index))
        return choice is not None and any(
            type(action) is lisjong.RonAction for action in choice.actions
        )

    # -- ロン --------------------------------------------------------------

    def ron_here(self, action: lisjong.RonAction) -> bool:
        """直前の牌への、この席のロンであること。"""
        return (
            int(action.actor) == self.seat
            and int(action.target) == self.last["actor"]
            and _kind(action.winning_tile) == self.last_kind
        )

    def _yaku(self, index: int) -> bool:
        """今の手牌で、その位置の牌にロンする役があるか。槍槓と河底も数える。

        嶺上牌の直後の打牌の河底は数えない（標準ルール）。
        """
        event = self.events[index]
        kind = _kind(tile_from_mjai(event["pai"]))
        since = self.events[index + 1 : self.index + 1]
        wall = self.wall + sum(e["type"] == "tsumo" for e in since)
        last_tile = wall == 0 and not self._after_a_kan(index)
        given = event["type"] == "kakan" or last_tile
        full = _plus(self.hand.counts, kind)
        return has_yaku(self.hand, full, kind, tsumo=False, given=given)

    def _after_a_kan(self, index: int) -> bool:
        """その位置の打牌が、嶺上牌の直後か。"""
        before = [e for e in self.events[:index] if e["type"] != "dora"]
        return (
            len(before) > 1
            and before[-1]["type"] == "tsumo"
            and before[-2]["type"] in _KANS
        )

    def _passed(self) -> list[int]:
        """自分の最後の打牌の後（立直なら宣言の後）に通った、当たり牌の形の牌。"""
        since = self._own("reach" if self.hand.riichi else "dahai")
        shape = waits(self.hand.counts)
        return [
            index
            for index in range(since + 1, self.index)
            if (event := self.events[index])["type"] in ("dahai", "kakan")
            and event["actor"] != self.seat
            and _kind(tile_from_mjai(event["pai"])) in shape
        ]

    def _wait_in_the_river(self) -> bool:
        river = {
            _kind(discard.tile) for discard in self.input.players[self.seat].discards
        }
        return bool(self.hand.waits(self.hand.counts) & river)

    def completes_by_a_discard(self) -> bool:
        """ほかの席の打牌で和了の形になり、自分の河に待ち牌がないこと。"""
        return (
            self.last["type"] == "dahai"
            and self.last["actor"] != self.seat
            and self.last_kind in self.hand.waits(self.hand.counts)
            and not self._wait_in_the_river()
        )

    def kokushi_on_a_closed_kan(self) -> bool:
        full = _plus(self.hand.counts, self.last_kind)
        return (
            self.last["type"] == "ankan"
            and self.last["actor"] != self.seat
            and sum(full[kind] for kind in ORPHANS) == 14 == sum(full)
            and all(full[kind] for kind in ORPHANS)
            and not self._wait_in_the_river()
            and not self._passed()
        )

    def last_discard_after_a_kan(self) -> bool:
        """残り0枚、嶺上牌の直後の打牌で、河底のほかに役がない。"""
        return (
            not self.wall
            and self._after_a_kan(self.index)
            and self.completes_by_a_discard()
            and not self._yaku(self.index)
            and not self._passed()
        )

    def yakuless_wait_passed(self) -> bool:
        """今の牌には役があり、同じ巡目に通った当たり牌には、どれも役がなかった。"""
        if not self.completes_by_a_discard() or not self._yaku(self.index):
            return False
        passed = self._passed()
        return bool(passed) and not any(
            self._yaku(index) or self._offered_ron(index) for index in passed
        )

    def furiten_after_a_call(self) -> bool:
        """ロンを見送った後、ツモらずに鳴いて打牌し、その後は当たり牌が通っていない。"""
        if not self.completes_by_a_discard() or not self._yaku(self.index):
            return False
        drawn, thrown = self._own("tsumo"), self._own("dahai")
        call = self._own("chi", "pon")
        if not drawn < call < thrown:
            return False
        missed = [i for i in range(drawn + 1, self.index) if self._offered_ron(i)]
        return bool(missed) and max(missed) < call and not self._passed()

    # -- そのほか ------------------------------------------------------------

    def closed_kan_after_riichi(self, action: lisjong.AnkanAction) -> str | None:
        """段階Aと標準の条件が食い違う理由（表の2a・2b・2c）。食い違わなければNone。"""
        kind, drawn = _kind(action.tiles[0]), self.input.own_hand.drawn_tile
        if (
            not self.hand.riichi
            or drawn is None
            or _kind(drawn) != kind
            or self.hand.counts[kind] != 4
            or not self.wall
            or self._kans() >= 4
        ):
            return None
        stage_a = _keeps_the_waits(self.hand.counts, kind)
        same_waits, same_groups = _standard_keeps(self.hand, kind)
        if stage_a:
            if not same_waits:
                return "2b"
            return None if same_groups else "2a"
        return "2c" if same_groups else None

    def _kans(self) -> int:
        """場の槓の数。"""
        return sum(
            meld.kind.name in ("ANKAN", "KAKAN", "DAIMINKAN")
            for player in self.input.players
            for meld in player.melds
        )

    def chi_without_a_discard(self, action: lisjong.ChiAction) -> bool:
        used = sorted(_kind(tile) for tile in action.consumed_tiles)
        left = _less(self.hand.counts, *used)
        banned = _forbidden(self.last_kind, min(self.last_kind, *used))
        return not any(left[kind] for kind in KINDS if kind not in banned)

    def used_up_riichi(self, found: Difference) -> bool:
        """復元だけが、待ちの残らない宣言牌を過不足なく余分に持つ。

        宣言牌が1つも残らない時だけ、立直そのものも復元だけにある。1つでも残れば、両方にある。
        """
        if self.restored is None or found.declarations_only_engine:
            return False
        declared = self.restored.declarations
        if not declared:
            return False
        own = self.input.players[self.seat]
        living = living_declarations(
            self.input.own_hand.concealed_tiles, own.melds, sorted(declared, key=repr)
        )
        only_restored = any(
            type(action) is lisjong.RiichiAction for action in found.only_restored
        )
        return (
            found.declarations_only_restored == declared - set(living)
            and any(
                type(action) is lisjong.RiichiAction for action in self.restored.actions
            )
            and only_restored == (not living)
        )


def declares_its_own_tiles(side: PlayedRound | Restored, key: tuple) -> bool:
    """立直を選んだ直後の打牌の候補が、直前の判断でその側が示した宣言牌と、過不足なく同じか。

    赤と、手出し・ツモ切りも区別する。両側から同じ牌が落ちても、ここで分かる。
    """
    before, now = side.choices.get((key[0], key[1] - 1)), side.choices.get(key)
    return (
        before is not None
        and now is not None
        and bool(before.declarations)
        and any(type(action) is lisjong.RiichiAction for action in before.actions)
        and now.actions == before.declarations
        and not now.declarations
    )


def _continues_a_used_up_riichi(
    engine: str, played: PlayedRound, restored: Restored, found: Difference
) -> bool:
    """直前の判断で認めた項目7の、同じ余分な宣言牌が、宣言牌を切る判断にも出ているだけか。"""
    seat, index = found.key
    drawn, reach, thrown = played.events[index - 1 : index + 2]
    if (
        (reach["type"], reach["actor"]) != ("reach", seat)
        or (drawn["type"], drawn.get("actor")) != ("tsumo", seat)
        or (thrown["type"], thrown.get("actor")) != ("dahai", seat)
        or found.only_engine
        or found.declarations_only_engine
        or found.declarations_only_restored
    ):
        return False
    before = [
        one for one in differences(played, restored) if one.key == (seat, index - 1)
    ]
    if (
        len(before) != 1
        # 立直そのものは両方にあり、宣言牌の一部だけが違うこと
        or before[0].only_engine
        or before[0].only_restored
        or explain(engine, played, restored, before[0]) != {Item.USED_UP_RIICHI}
        or not declares_its_own_tiles(played, found.key)
        or not declares_its_own_tiles(restored, found.key)
    ):
        return False
    chosen = lisjong.DiscardAction(
        lisjong.Seat(seat), tile_from_mjai(thrown["pai"]), thrown["tsumogiri"]
    )
    both = played.choices[found.key].actions & restored.choices[found.key].actions
    return (
        found.only_restored == before[0].declarations_only_restored and chosen in both
    )


def explain(
    engine: str, played: PlayedRound, restored: Restored, found: Difference
) -> frozenset[Item] | None:
    """``engine`` は ``A``（段階A専用）か ``S``（標準）。1つでも説明できなければNone。"""
    if engine not in ("A", "S"):
        raise ValueError("an unknown engine")
    if found.unresolved:
        return None
    if played.events[found.key[1]]["type"] == "reach":
        if _continues_a_used_up_riichi(engine, played, restored, found):
            return frozenset({Item.USED_UP_RIICHI})
        return None
    at = _Decision(played, restored, found)
    standard, items = engine == "S", set()
    if found.declarations_only_engine or found.declarations_only_restored:
        if not at.used_up_riichi(found):
            return None
        items.add(Item.USED_UP_RIICHI)
    for action in (*found.only_engine, *found.only_restored):
        if type(action) is lisjong.RonAction and not at.ron_here(action):
            return None
    for action in found.only_engine:
        match action:
            case lisjong.RonAction() if not standard and at.kokushi_on_a_closed_kan():
                items.add(Item.KOKUSHI_ON_A_CLOSED_KAN)
            case lisjong.RonAction() if standard and at.yakuless_wait_passed():
                items.add(Item.YAKULESS_WAIT_PASSED)
            case lisjong.AnkanAction() if (
                standard and at.closed_kan_after_riichi(action) == "2c"
            ):
                items.add(Item.CLOSED_KAN_AFTER_RIICHI)
            case lisjong.ChiAction() if standard and at.chi_without_a_discard(action):
                items.add(Item.CHI_WITHOUT_A_DISCARD)
            case _:
                return None
    for action in found.only_restored:
        match action:
            case lisjong.RonAction() if standard and at.last_discard_after_a_kan():
                items.add(Item.LAST_DISCARD_AFTER_A_KAN)
            case lisjong.RonAction() if standard and at.furiten_after_a_call():
                items.add(Item.FURITEN_AFTER_A_CALL)
            case lisjong.AnkanAction() if standard and at.closed_kan_after_riichi(
                action
            ) in ("2a", "2b"):
                items.add(Item.CLOSED_KAN_AFTER_RIICHI)
            case lisjong.RiichiAction() if Item.USED_UP_RIICHI in items:
                pass  # 宣言牌との対応は、used_up_riichiが確かめている
            case _:
                return None
    return frozenset(items)
