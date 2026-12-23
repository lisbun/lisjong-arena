"""外部botの返答（MJAIの1行）を、engineが示した合法手の1つへ対応付ける。

合法手の一覧はbotへ渡さない。botが自分で選んだ手が一覧にあることを、ここで確かめる。
無ければ止める。見送り、ツモ切り、近い手などへ置き換えることはしない。

Miai v2612の出力（公開ソースで確認）だけを受理し、fieldの過不足も拒否する。
"""

from collections.abc import Iterable, Mapping, Sequence

from lisjong_engine.action_descriptor import (
    ActionDescriptor,
    AnkanActionDescriptor,
    ChiActionDescriptor,
    DaiminkanActionDescriptor,
    DiscardActionDescriptor,
    KakanActionDescriptor,
    NineTerminalsActionDescriptor,
    PassActionDescriptor,
    PonActionDescriptor,
    RiichiActionDescriptor,
    RonActionDescriptor,
    TsumoActionDescriptor,
)
from lisjong_engine.observation import SeatObservation
from lisjong_engine.public_state import PublicMeldType, PublicTile

from lisjong_arena._artifact_io import parse_json_text

from .errors import TeacherStop
from .mjai_stream import SEATS
from .tiles import tile_from_name

NONE_REPLY = {"type": "none"}

_FIELDS = {
    "none": frozenset(),
    "dahai": frozenset({"actor", "pai", "tsumogiri"}),
    "reach": frozenset({"actor"}),
    "chi": frozenset({"actor", "consumed", "pai", "target"}),
    "pon": frozenset({"actor", "consumed", "pai", "target"}),
    "daiminkan": frozenset({"actor", "consumed", "pai", "target"}),
    "ankan": frozenset({"actor", "consumed"}),
    "kakan": frozenset({"actor", "consumed", "pai"}),
    "hora": frozenset({"actor", "pai", "target"}),
    "ryukyoku": frozenset({"actor", "reason"}),
}
_CALLS = {
    "chi": (ChiActionDescriptor, 2),
    "pon": (PonActionDescriptor, 2),
    "daiminkan": (DaiminkanActionDescriptor, 3),
}
KYUUSHU_REASON = "kyuushu"


def _malformed(detail: str) -> TeacherStop:
    return TeacherStop("malformed_reply", detail)


def parse_reply(line: str, seat: int) -> dict:
    """1行を、typeごとのfieldと席まで検査したobjectにする。"""
    try:
        value = parse_json_text(line)
    except ValueError as error:
        raise _malformed(f"not a JSON object: {type(error).__name__}") from None
    kind = value.get("type") if type(value) is dict else None
    if type(kind) is not str or kind not in _FIELDS:
        raise _malformed("unsupported reply type")
    if set(value) != _FIELDS[kind] | {"type"}:
        raise _malformed(f"unexpected fields in a {kind} reply")
    if "actor" in value and (type(value["actor"]) is not int or value["actor"] != seat):
        raise _malformed("the reply names another seat")
    if "target" in value and (
        type(value["target"]) is not int or not 0 <= value["target"] < len(SEATS)
    ):
        raise _malformed("invalid target")
    if "tsumogiri" in value and type(value["tsumogiri"]) is not bool:
        raise _malformed("invalid tsumogiri")
    return value


def _tiles(names: object, count: int) -> tuple[PublicTile, ...]:
    if type(names) is not list or len(names) != count:
        raise _malformed(f"expected {count} consumed tiles")
    return tuple(tile_from_name(name) for name in names)


def _same_tiles(left: Iterable[PublicTile], right: Iterable[PublicTile]) -> bool:
    def order(tiles):
        return sorted((tile.tile_type.id, tile.is_red) for tile in tiles)

    return order(left) == order(right)


def _descriptor(
    reply: Mapping, observation: SeatObservation
) -> ActionDescriptor | None:
    kind = reply["type"]
    if kind == "dahai":
        return DiscardActionDescriptor(tile_from_name(reply["pai"]), reply["tsumogiri"])
    if kind == "reach":
        return RiichiActionDescriptor()
    if kind == "ankan":
        return AnkanActionDescriptor(_tiles(reply["consumed"], 4))
    if kind == "ryukyoku":
        if reply["reason"] != KYUUSHU_REASON:
            raise _malformed("unexpected ryukyoku reason")
        return NineTerminalsActionDescriptor()
    if kind == "none":
        return None
    tile = tile_from_name(reply["pai"])
    if kind == "kakan":
        own = next(m for m in observation.melds if m.seat is observation.viewer_seat)
        consumed = _tiles(reply["consumed"], 3)
        if not any(
            meld.meld_type is PublicMeldType.PON
            and meld.tiles[0].tile_type == tile.tile_type
            and _same_tiles(meld.tiles, consumed)
            for meld in own.melds
        ):
            raise _malformed("the added kan does not extend the own pon of its tile")
        return KakanActionDescriptor(tile)
    source = SEATS[reply["target"]]
    if kind == "hora":
        if source is observation.viewer_seat:
            return TsumoActionDescriptor(tile)
        return RonActionDescriptor(tile, source)
    descriptor, count = _CALLS[kind]
    return descriptor(tile, _tiles(reply["consumed"], count), source)


def select_action(
    reply: Mapping,
    observation: SeatObservation,
    options: Sequence[ActionDescriptor],
) -> ActionDescriptor:
    """返答に対応する合法手を返す。無ければ止める。"""
    if reply["type"] == "none":
        matches = [item for item in options if isinstance(item, PassActionDescriptor)]
    else:
        wanted = _descriptor(reply, observation)
        matches = [item for item in options if item == wanted]
    if len(matches) == 1:
        return matches[0]
    raise TeacherStop(
        "illegal_action",
        f"{reply['type']} is not among the {len(options)} legal actions",
    )


def require_no_action(reply: Mapping, event: Mapping) -> None:
    """自席の判断ではない行への返答は ``none`` だけ。"""
    if reply == NONE_REPLY:
        return
    raise TeacherStop(
        "unexpected_action",
        f"{reply['type']} in reply to {event['type']} without an own decision",
    )


__all__ = [
    "KYUUSHU_REASON",
    "NONE_REPLY",
    "parse_reply",
    "require_no_action",
    "select_action",
]
