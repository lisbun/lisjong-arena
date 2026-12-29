"""牌譜（全席のMJAI）から、1席に見える行だけを作る（#654 段階B）。

- 決めた種類の決めた項目だけを写す。他家の配牌とツモは ``?`` にし、UUID・名前・点の増減・局の
  結果・裏ドラは写さない。知らない種類の行があれば止める。
- 明示の見送り（``none``）は、その席に選択肢があったことが漏れるので渡さない。
- ``SeatTable`` は、渡した行だけから卓の状態を組み立てる。判断のたびに、復元した観測と比べる。
"""

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lisjong.policy_contract import (
    MeldKind,
    PolicyInput,
    PublicMeld,
    RiichiState,
    Seat,
    Tile,
    Wind,
)

from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai

from .errors import TeacherStop
from .mjai_stream import LIVE_WALL, OPENING_EVENT, RIICHI_STICK, require_visible
from .seat import event_line
from .tiles import HIDDEN

_COPIED = {
    "dahai": ("actor", "pai", "tsumogiri"),
    "reach": ("actor",),
    "reach_accepted": ("actor",),
    "dora": ("dora_marker",),
    "chi": ("actor", "target", "pai", "consumed"),
    "pon": ("actor", "target", "pai", "consumed"),
    "daiminkan": ("actor", "target", "pai", "consumed"),
    "ankan": ("actor", "consumed"),
    "kakan": ("actor", "pai", "consumed"),
    "end_kyoku": (),
    "end_game": (),
}
_DEAD_WALL = 14
"""``PolicyInput`` の残り牌は、王牌を含む84枚から数える（engineの観測は70枚から）。"""
_DROPPED = frozenset({"none", "hora", "ryukyoku"})
_WINDS = {"E": Wind.EAST, "S": Wind.SOUTH, "W": Wind.WEST, "N": Wind.NORTH}
_CALLS = {
    "chi": MeldKind.CHI,
    "pon": MeldKind.PON,
    "daiminkan": MeldKind.DAIMINKAN,
}


def _stop(detail: str) -> TeacherStop:
    return TeacherStop("event_stream_mismatch", detail)


@dataclass(frozen=True, slots=True)
class SeatLine:
    """渡す1行と、その元になった牌譜のイベントの位置（位置はbotへ渡さない）。"""

    event_index: int
    event: Mapping[str, object]
    text: str


def _visible(event: Mapping, seat: int) -> dict | None:
    kind = event.get("type")
    if kind in _DROPPED:
        return None
    try:
        if kind == "start_kyoku":
            sticks = {"kyotaku", "kyoutaku"} & event.keys()
            if len(sticks) != 1 or len(event["tehais"]) != len(Seat):
                raise _stop("a malformed start_kyoku")
            return {
                "type": kind,
                "bakaze": event["bakaze"],
                "dora_marker": event["dora_marker"],
                "kyoku": event["kyoku"],
                "honba": event["honba"],
                "kyotaku": event[sticks.pop()],
                "oya": event["oya"],
                "scores": list(event["scores"]),
                "tehais": [
                    list(hand) if index == seat else [HIDDEN] * len(hand)
                    for index, hand in enumerate(event["tehais"])
                ],
            }
        if kind == "tsumo":
            own = event["actor"] == seat
            tile = event["pai"] if own else HIDDEN
            return {"type": kind, "actor": event["actor"], "pai": tile}
        if type(kind) is not str or kind not in _COPIED:
            raise _stop(f"an unknown kind of event: {kind!r}")
        return {"type": kind, **{name: event[name] for name in _COPIED[kind]}}
    except KeyError as error:
        raise _stop(f"{kind} without {error}") from None


def seat_lines(events: Sequence[Mapping], seat: int) -> tuple[SeatLine, ...]:
    """1席へ渡す行。最初の1行は、席を持たない ``start_game``。"""
    kinds = [event.get("type") for event in events]
    if (
        kinds[:1] != ["start_game"]
        or kinds[-1] != "end_game"
        or kinds.count("start_game") != 1
        or kinds.count("end_game") != 1
    ):
        raise _stop("the log is not one whole game")
    found = [SeatLine(0, OPENING_EVENT, event_line(OPENING_EVENT))]
    for index, event in enumerate(events[1:], 1):
        shown = _visible(event, seat)
        if shown is not None:
            require_visible(shown, seat)
            found.append(SeatLine(index, shown, event_line(shown)))
    return tuple(found)


def _take(tiles: Counter, used: Sequence[Tile]) -> None:
    for tile in used:
        if tiles[tile] <= 0:
            raise _stop("the own hand does not hold a used tile")
        tiles[tile] -= 1


class SeatTable:
    """渡した行だけから組み立てた、1席から見える卓。"""

    def __init__(self, seat: int) -> None:
        self._seat = seat
        self._started = False

    def apply(self, text: str) -> None:
        """botへ渡すのと同じ1行。"""
        event = json.loads(text)
        kind = event["type"]
        if kind in ("start_game", "end_kyoku", "end_game"):
            self._started = False
            return
        if kind == "start_kyoku":
            return self._start(event)
        if not self._started:
            raise _stop(f"{kind} outside a round")
        if kind == "dora":
            self._dora.append(tile_from_mjai(event["dora_marker"]))
            return
        getattr(self, f"_on_{kind}")(event, event["actor"])

    def _start(self, event: dict) -> None:
        seats = range(len(Seat))
        self._started = True
        self._round = (
            _WINDS[event["bakaze"]],
            event["kyoku"],
            Seat(event["oya"]),
            event["honba"],
        )
        self._sticks = event["kyotaku"]
        self._dora = [tile_from_mjai(event["dora_marker"])]
        self._wall = LIVE_WALL
        self._scores = list(event["scores"])
        self._hand = Counter(map(tile_from_mjai, event["tehais"][self._seat]))
        self._drawn: Tile | None = None
        self._river: list[list] = [[] for _ in seats]
        self._melds: list[list[PublicMeld]] = [[] for _ in seats]
        self._riichi = [RiichiState.NONE for _ in seats]
        self._declared: list[int | None] = [None for _ in seats]
        self._discards = 0

    def _on_tsumo(self, event: dict, actor: int) -> None:
        self._wall -= 1
        if actor == self._seat:
            self._drawn = tile_from_mjai(event["pai"])
            self._hand[self._drawn] += 1

    def _on_dahai(self, event: dict, actor: int) -> None:
        tile = tile_from_mjai(event["pai"])
        if actor == self._seat:
            if event["tsumogiri"] and tile != self._drawn:
                raise _stop("the own discard is not the drawn tile")
            _take(self._hand, [tile])
            self._drawn = None
        if self._riichi[actor] is RiichiState.DECLARED:
            self._declared[actor] = self._discards
        self._river[actor].append([tile, event["tsumogiri"], self._discards, None])
        self._discards += 1

    def _on_reach(self, _event: dict, actor: int) -> None:
        self._riichi[actor] = RiichiState.DECLARED

    def _on_reach_accepted(self, _event: dict, actor: int) -> None:
        self._riichi[actor] = RiichiState.ACCEPTED
        self._scores[actor] -= RIICHI_STICK
        self._sticks += 1

    def _call(self, event: dict, actor: int) -> None:
        called = tile_from_mjai(event["pai"])
        used = [tile_from_mjai(name) for name in event["consumed"]]
        river = self._river[event["target"]]
        if not river or river[-1][0] != called or river[-1][2] != self._discards - 1:
            raise _stop("a call does not take the last discard")
        river[-1][3] = Seat(actor)
        if actor == self._seat:
            _take(self._hand, used)
        meld = PublicMeld(
            _CALLS[event["type"]], (called, *used), Seat(event["target"]), called
        )
        self._melds[actor].append(meld)

    _on_chi = _on_pon = _on_daiminkan = _call

    def _on_ankan(self, event: dict, actor: int) -> None:
        used = [tile_from_mjai(name) for name in event["consumed"]]
        if actor == self._seat:
            _take(self._hand, used)
            self._drawn = None
        self._melds[actor].append(PublicMeld(MeldKind.ANKAN, tuple(used), None, None))

    def _on_kakan(self, event: dict, actor: int) -> None:
        added = tile_from_mjai(event["pai"])
        melds = self._melds[actor]
        for index, meld in enumerate(melds):
            if meld.kind is MeldKind.PON and meld.tiles[0].tile_type == added.tile_type:
                break
        else:
            raise _stop("an added kan has no matching pon")
        if Counter(map(tile_from_mjai, event["consumed"])) != Counter(meld.tiles):
            raise _stop("an added kan names other tiles than its pon")
        melds[index] = PublicMeld(
            MeldKind.KAKAN, (*meld.tiles, added), meld.from_seat, meld.called_tile
        )
        if actor == self._seat:
            _take(self._hand, [added])
            self._drawn = None

    def own_tiles(self) -> tuple[tuple[Tile, ...], tuple[PublicMeld, ...]]:
        """自分の手の内（ツモった牌を含む）と副露。"""
        if not self._started:
            raise _stop("no hand outside a round")
        return tuple(self._hand.elements()), tuple(self._melds[self._seat])

    def require_same(
        self, observed: PolicyInput, *, dead_wall: int = _DEAD_WALL
    ) -> None:
        """渡した行から分かる状態が、観測と同じこと。

        ``dead_wall`` は、観測の残り牌に含まれる王牌の数。復元した観測は14、engineの観測は0。
        """
        table = observed.round
        checks = {
            "seat": (Seat(self._seat), observed.self_seat),
            "round": (
                self._round,
                (table.round_wind, table.hand_number, table.dealer_seat, table.honba),
            ),
            "kyotaku": (self._sticks, table.riichi_sticks),
            "dora": (tuple(self._dora), table.dora_indicators),
            "live_wall": (self._wall + dead_wall, table.live_wall_tiles_remaining),
            "hand": (+self._hand, Counter(observed.own_hand.concealed_tiles)),
            "drawn": (self._drawn, observed.own_hand.drawn_tile),
        }
        for seat, player in enumerate(observed.players):
            seen = [
                [d.tile, d.tsumogiri, d.order, d.called_by] for d in player.discards
            ]
            checks |= {
                f"score {seat}": (self._scores[seat], player.score),
                f"river {seat}": (self._river[seat], seen),
                f"melds {seat}": (tuple(self._melds[seat]), player.melds),
                f"riichi {seat}": (
                    (self._riichi[seat], self._declared[seat]),
                    (player.riichi, player.riichi_declaration_discard_order),
                ),
            }
        if not self._started:
            raise _stop("a decision outside a round")
        if wrong := [name for name, (sent, seen) in checks.items() if sent != seen]:
            raise _stop(f"the sent lines disagree with the observation: {wrong}")


__all__ = ["SeatLine", "SeatTable", "seat_lines"]
