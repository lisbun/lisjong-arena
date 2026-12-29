"""鳴いた後に、切れる牌が残るか（#654 段階C、実行票v3 §6の6）。

標準ルールのengineは、残りの手牌がすべて喰い替えで切れなくなるチーも合法手に挙げる。選ぶと次の打牌が
なく、対局を続けられない。自作席のNNの候補から外す時と、診断の分母を数える時に、同じ計算を使う。
Stableの席や、親に任せた判断の手は変えない。
"""

from collections import Counter

from lisjong.policy_contract import (
    ChiAction,
    DecisionContext,
    InternalAction,
    PonAction,
)

from .riichi_waits import _kind


def _forbidden(action: ChiAction | PonAction) -> set[int]:
    """鳴いた直後に切れない牌の種類。同じ牌と、チーなら反対側の筋。"""
    called = _kind(action.called_tile)
    found = {called}
    if type(action) is ChiAction:
        low = min(called, *map(_kind, action.consumed_tiles))
        if called == low and called % 9 < 6:
            found.add(called + 3)
        if called == low + 2 and called % 9 > 2:
            found.add(called - 3)
    return found


def can_continue(decision: DecisionContext, action: InternalAction) -> bool:
    """チーかポンの後に切れる牌があるか。その席に見える手牌だけで決まる。"""
    if type(action) not in (ChiAction, PonAction):
        raise TypeError("only a chi or a pon is asked about")
    if action not in decision.legal_actions:
        raise ValueError("the action is not legal here")
    held = Counter(map(_kind, decision.input.own_hand.concealed_tiles))
    held.subtract(map(_kind, action.consumed_tiles))
    return any(n > 0 and k not in _forbidden(action) for k, n in held.items())


__all__ = ["can_continue"]
