"""待ち牌を自分で使い切った立直の宣言牌を見分ける（#654 段階B）。

Miaiは、宣言牌を切った後の待ちのうち「手牌と自分の副露・槓で4枚とも持っている牌」を除き、待ちが
残らない宣言牌では立直を候補にしない。RiichiEnvは候補にするので、牌譜から復元した合法手とそこだけが
違う。河・他家の牌・ドラ表示牌・切る牌は、枚数に数えない。公開ソースを読んで自分で書いたもので、
コードは取り込んでいない（``docs/miai-teacher-connection.md`` §8）。
"""

from collections import Counter
from collections.abc import Iterable, Sequence
from functools import lru_cache

from lisjong.policy_contract import (
    DecisionContext,
    DiscardAction,
    MeldKind,
    PublicMeld,
    RiichiAction,
    Tile,
    TileCategory,
)

from .errors import TeacherStop

_KINDS = 34
_COPIES = 4
_CATEGORIES = tuple(TileCategory)  # 萬子・筒子・索子・字牌の順
_ORPHANS = tuple(k for k in range(_KINDS) if k >= 27 or k % 9 in (0, 8))


def _kind(tile: Tile) -> int:
    """赤と通常を区別しない、牌の種類の番号。"""
    of = tile.tile_type
    return 9 * _CATEGORIES.index(of.category) + of.rank - 1


@lru_cache(50_000)
def _only_sets(counts: tuple[int, ...]) -> bool:
    first = next((k for k, count in enumerate(counts) if count), None)
    if first is None:
        return True
    left = list(counts)
    if left[first] >= 3:
        left[first] -= 3
        if _only_sets(tuple(left)):
            return True
        left[first] += 3
    if first >= 27 or first % 9 > 6 or not (left[first + 1] and left[first + 2]):
        return False
    for kind in (first, first + 1, first + 2):
        left[kind] -= 1
    return _only_sets(tuple(left))


def _complete(counts: list[int]) -> bool:
    """和了の形。1種類が5枚でもよい。"""
    if sum(counts) == 14:
        if sum(count == 2 for count in counts) == 7:
            return True
        orphans = [counts[kind] for kind in _ORPHANS]
        if all(orphans) and sum(orphans) == 14:
            return True
    for kind, count in enumerate(counts):
        if count >= 2:
            left = list(counts)
            left[kind] -= 2
            if _only_sets(tuple(left)):
                return True
    return False


def shape_waits(counts: Sequence[int]) -> tuple[int, ...]:
    """手の内の枚数の、形だけの待ち。4枚とも持っている牌も入る。"""
    found = []
    for kind in range(_KINDS):
        full = list(counts)
        full[kind] += 1
        if _complete(full):
            found.append(kind)
    return tuple(found)


def living_declarations(
    concealed: Iterable[Tile],
    melds: Sequence[PublicMeld],
    declarations: Sequence[DiscardAction],
) -> tuple[DiscardAction, ...]:
    """``declarations`` のうち、切った後に、自分で使い切っていない待ちが残るもの。

    ``concealed`` は切る前の手の内（ツモった牌を含む）、``melds`` は自分の副露。計算の前提が崩れて
    いれば止める。
    """
    hand = Counter(map(_kind, concealed))
    kans = Counter(_kind(tile) for meld in melds for tile in meld.tiles)
    if any(meld.kind is not MeldKind.ANKAN for meld in melds):
        raise TeacherStop("waits_unknown", "a riichi with an open hand")
    if hand.total() + 3 * len(melds) != 14 or any(
        count != _COPIES for count in kans.values()
    ):
        raise TeacherStop("waits_unknown", "not a hand of 14 tiles")
    if any((hand + kans)[kind] > _COPIES for kind in hand | kans):
        raise TeacherStop("waits_unknown", "more than four copies")
    found = []
    for discard in declarations:
        after = [hand[kind] for kind in range(_KINDS)]
        after[_kind(discard.tile)] -= 1
        if min(after) < 0:
            raise TeacherStop("waits_unknown", "a declaration tile that is not held")
        waits = shape_waits(after)
        if not waits:
            raise TeacherStop("waits_unknown", "a declaration without a wait")
        if any(after[kind] + kans[kind] < _COPIES for kind in waits):
            found.append(discard)
    return tuple(found)


def hand_declarations(decision: DecisionContext) -> tuple[DiscardAction, ...]:
    """立直できる手番の、宣言牌になる打牌。立直できなければ空。

    自席の手牌だけで求める。切ると聴牌で、自分で使い切っていない待ちが残るもの。
    """
    legal = decision.legal_actions
    if not any(type(action) is RiichiAction for action in legal):
        return ()
    tiles = decision.input.own_hand.concealed_tiles
    held = Counter(map(_kind, tiles))
    ready = []
    for action in legal:
        if type(action) is DiscardAction:
            left = held - Counter([_kind(action.tile)])
            if shape_waits([left[kind] for kind in range(_KINDS)]):
                ready.append(action)
    melds = decision.input.players[int(decision.input.self_seat)].melds
    found = living_declarations(tiles, melds, ready)
    if not found:
        raise TeacherStop("declaration_mismatch", "a riichi without a declaration tile")
    return found


__all__ = ["hand_declarations", "living_declarations", "shape_waits"]
