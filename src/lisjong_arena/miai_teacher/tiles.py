"""engineの ``PublicTile`` とMJAIの牌表記の対応（34種＋赤5の37種）。"""

from lisjong_engine.public_state import PublicTile
from lisjong_engine.tile import STANDARD_TILE_TYPES, TileCategory

from .errors import TeacherStop

HIDDEN = "?"
"""他家の配牌とツモを表す、見えない牌。"""

_SUITS = {TileCategory.MANZU: "m", TileCategory.PINZU: "p", TileCategory.SOUZU: "s"}
_HONORS = ("E", "S", "W", "N", "P", "F", "C")


def _name(tile: PublicTile) -> str:
    kind = tile.tile_type
    if kind.category is TileCategory.HONOR:
        return _HONORS[kind.rank - 1]
    return f"{kind.rank}{_SUITS[kind.category]}{'r' if tile.is_red else ''}"


_NAMES = {
    tile: _name(tile)
    for kind in STANDARD_TILE_TYPES
    for tile in (
        (PublicTile(kind), PublicTile(kind, True))
        if kind.category is not TileCategory.HONOR and kind.rank == 5
        else (PublicTile(kind),)
    )
}
_TILES = {name: tile for tile, name in _NAMES.items()}


def tile_name(tile: PublicTile) -> str:
    return _NAMES[tile]


def tile_from_name(name: object) -> PublicTile:
    """既知の37種だけを受理する（``?`` や別表記は拒否する）。"""
    if type(name) is not str or name not in _TILES:
        raise TeacherStop("malformed_reply", f"unknown tile {name!r}")
    return _TILES[name]


__all__ = ["HIDDEN", "tile_from_name", "tile_name"]
