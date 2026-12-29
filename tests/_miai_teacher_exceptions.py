"""engineの合法手と、復元した合法手が違ってよい場面（段階C、lisbun/lisjong-project#155 票 v3 §6）。

``explain`` は、1つの判断の違いを、表の項目で全部説明できる時だけ項目を返す。起きる条件と、増減する手の
**両方**が合わなければ ``None`` で、呼ぶ側は止める。待ち・役の計算は、engineにもRiichiEnvにも頼らず、
``_miai_teacher_legal`` の独立した実装を使う。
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
    has_yaku,
    waits,
)
from _miai_teacher_table_log import Choice, Difference, PlayedRound, Restored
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

    def completes_by_a_discard(self) -> bool:
        """ほかの席の打牌で和了の形になり、自分の河に待ち牌がないこと。"""
        if self.last["type"] != "dahai" or self.last["actor"] == self.seat:
            return False
        own_waits = self.hand.waits(self.hand.counts)
        river = {
            _kind(discard.tile) for discard in self.input.players[self.seat].discards
        }
        return self.last_kind in own_waits and not own_waits & river

    def kokushi_on_a_closed_kan(self) -> bool:
        full = _plus(self.hand.counts, self.last_kind)
        return (
            self.last["type"] == "ankan"
            and self.last["actor"] != self.seat
            and sum(full[kind] for kind in ORPHANS) == 14 == sum(full)
            and all(full[kind] for kind in ORPHANS)
        )

    def last_discard_after_a_kan(self) -> bool:
        """残り0枚、嶺上牌の直後の打牌で、河底のほかに役がない。"""
        before = [e for e in self.events[: self.index] if e["type"] != "dora"]
        rinshan = (
            len(before) > 1
            and before[-1]["type"] == "tsumo"
            and before[-2]["type"] in _KANS
        )
        if self.wall or not rinshan or not self.completes_by_a_discard():
            return False
        full, kind = _plus(self.hand.counts, self.last_kind), self.last_kind
        return not has_yaku(self.hand, full, kind, tsumo=False, given=False)

    def yakuless_wait_passed(self) -> bool:
        """自分の最後のツモ・打牌の後、engineがロンを出さなかった当たり牌が通っている。"""
        if not self.completes_by_a_discard():
            return False
        since = self._own("dahai", "tsumo")
        shape = waits(self.hand.counts)
        return any(
            event["type"] == "dahai"
            and event["actor"] != self.seat
            and _kind(tile_from_mjai(event["pai"])) in shape
            and not self._offered_ron(index)
            for index, event in enumerate(self.events[: self.index])
            if index > since
        )

    def furiten_after_a_call(self) -> bool:
        """ロンを見送った後、ツモらずに鳴いて打牌し、その後は見送りがない。"""
        if not self.completes_by_a_discard():
            return False
        drawn, thrown = self._own("tsumo"), self._own("dahai")
        call = self._own("chi", "pon")
        if not drawn < call < thrown:
            return False
        missed = [i for i in range(drawn + 1, self.index) if self._offered_ron(i)]
        return bool(missed) and max(missed) < call

    # -- そのほか ------------------------------------------------------------

    def closed_kan_after_riichi(self, action: lisjong.AnkanAction) -> bool | None:
        """段階Aの条件で、この暗槓ができるか。立直後のツモ牌の4枚目でなければNone。"""
        kind, drawn = _kind(action.tiles[0]), self.input.own_hand.drawn_tile
        if (
            not self.hand.riichi
            or drawn is None
            or _kind(drawn) != kind
            or self.hand.counts[kind] != 4
            or not self.wall
        ):
            return None
        return _keeps_the_waits(self.hand.counts, kind)

    def chi_without_a_discard(self, action: lisjong.ChiAction) -> bool:
        used = sorted(_kind(tile) for tile in action.consumed_tiles)
        left = _less(self.hand.counts, *used)
        banned = _forbidden(self.last_kind, min(self.last_kind, *used))
        return not any(left[kind] for kind in KINDS if kind not in banned)

    def used_up_riichi(self, found: Difference) -> bool:
        """復元だけが、待ちの残らない宣言牌を過不足なく余分に持つ。"""
        if self.restored is None or found.declarations_only_engine:
            return False
        declared = self.restored.declarations
        if not declared:
            return False
        own = self.input.players[self.seat]
        living = living_declarations(
            self.input.own_hand.concealed_tiles, own.melds, sorted(declared, key=repr)
        )
        return found.declarations_only_restored == declared - set(living)


def explain(
    engine: str, played: PlayedRound, restored: Restored, found: Difference
) -> frozenset[Item] | None:
    """``engine`` は ``A``（段階A専用）か ``S``（標準）。1つでも説明できなければNone。"""
    if engine not in ("A", "S"):
        raise ValueError("an unknown engine")
    if found.unresolved:
        return None
    at = _Decision(played, restored, found)
    standard, items = engine == "S", set()
    if found.declarations_only_engine or found.declarations_only_restored:
        if not at.used_up_riichi(found):
            return None
        items.add(Item.USED_UP_RIICHI)
    for action in found.only_engine:
        match action:
            case lisjong.RonAction() if not standard and at.kokushi_on_a_closed_kan():
                items.add(Item.KOKUSHI_ON_A_CLOSED_KAN)
            case lisjong.RonAction() if standard and at.yakuless_wait_passed():
                items.add(Item.YAKULESS_WAIT_PASSED)
            case lisjong.AnkanAction() if (
                standard and at.closed_kan_after_riichi(action) is False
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
            ):
                items.add(Item.CLOSED_KAN_AFTER_RIICHI)
            case lisjong.RiichiAction() if (
                Item.USED_UP_RIICHI in items
                and found.declarations_only_restored == at.restored.declarations
            ):
                pass
            case _:
                return None
    return frozenset(items)
