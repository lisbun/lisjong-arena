"""1席から見える情報だけで、外部botへ渡すMJAIイベント列を作る。

```text
engine run_hanchan
  on_delivery（全員に公開される順序付きの事実）--> SeatEventStream.on_delivery
  selector呼び出し（自席のSeatObservation） -----> SeatEventStream.events_for
                                                     -> 前回の判断からの新しいイベント
```

- 入力は、公開の事実（``RoundProgressFact``）と自席の観測だけ。全席の手牌を含む
  ``on_transaction_observation`` は使わない。
- engineは「誰かがツモった」という事実を配らない。順番から分かるので、その席の打牌・槓が
  届いた時に、牌を ``?`` にしたツモを直前へ補う。自分のツモは観測の ``drawn_tile`` を使う。
- 局の開始は、その局で自席が最初に判断する時に作る。それまで自席の手は動かないので、観測の
  手牌（ツモ牌を除く13枚）が配牌になる。自席が一度も判断しない局は送らない。
- 局の結果は送らず、``end_kyoku`` だけを送る。Miai v2612は ``start_kyoku`` で局の状態を
  作り直すので、前の局の結果は判断に影響しない。
- 判断のたびに、送ったイベントから組み立てた状態（手牌・河・副露・ドラ・点・供託・残り牌）が
  観測と一致することを確かめる。一致しなければ止める。
"""

from collections import Counter
from collections.abc import Iterable, Mapping

from lisjong_engine.observation import ObservationDecisionKind, SeatObservation
from lisjong_engine.public_state import PublicMeldType, PublicTile
from lisjong_engine.round_completion import MatchCompletionFact, RoundCompletionFact
from lisjong_engine.round_progress import (
    DiscardProgress,
    DoraIndicatorRevealedProgress,
    KanConfirmedProgress,
    KanDeclaredProgress,
    MeldCalledProgress,
    RiichiDeclaredProgress,
    RiichiEstablishedProgress,
    RiichiFailedProgress,
)
from lisjong_engine.seat import Seat

from .errors import TeacherStop
from .tiles import HIDDEN, tile_name

SEATS = tuple(Seat)
SEAT_INDEX = {seat: index for index, seat in enumerate(SEATS)}
DEALT_TILES = 13
LIVE_WALL = 70
RIICHI_STICK = 1_000

WINDS = {"east": "E", "south": "S", "west": "W", "north": "N"}
_CALL_TYPES = {
    PublicMeldType.CHI: "chi",
    PublicMeldType.PON: "pon",
    PublicMeldType.DAIMINKAN: "daiminkan",
}
_KIND = ObservationDecisionKind
_PROMPTS = {
    _KIND.TURN: ("tsumo", "chi", "pon"),
    _KIND.RIICHI_DISCARD: ("reach",),
    _KIND.DISCARD_REACTION: ("dahai",),
    _KIND.KAKAN_REACTION: ("kakan",),
    _KIND.ANKAN_REACTION: ("ankan",),
}
"""判断の種類ごとの、最後に送るイベント。botはこの行への返答で手を選ぶ。"""


def _stop(detail: str) -> TeacherStop:
    return TeacherStop("event_stream_mismatch", detail)


def _names(tiles: Iterable[PublicTile]) -> list[str]:
    return [tile_name(tile) for tile in tiles]


def _without(tiles: Iterable[PublicTile], removed: Iterable[PublicTile]) -> list:
    rest = list(tiles)
    for tile in removed:
        if tile not in rest:
            raise _stop("a meld does not contain the expected tile")
        rest.remove(tile)
    return rest


class _Round:
    """1局の、送ったイベントと同じ内容だけを持つ状態。"""

    def __init__(self, seat: Seat, observation: SeatObservation, facts: list) -> None:
        hand = list(observation.hand_tiles)
        if observation.drawn_tile is not None:
            hand.remove(observation.drawn_tile)
        if len(hand) != DEALT_TILES:
            raise _stop("the first decision of a round does not hold 13 dealt tiles")
        if any(
            isinstance(f, RiichiEstablishedProgress) and f.seat is seat for f in facts
        ):
            raise _stop("own riichi before the first decision")
        sticks = Counter(
            fact.seat for fact in facts if isinstance(fact, RiichiEstablishedProgress)
        )
        self.seat = seat
        self.hand = Counter(hand)
        self.scores = {
            item.seat: item.points + RIICHI_STICK * sticks[item.seat]
            for item in observation.scores
        }
        self.kyotaku = observation.riichi_sticks - sticks.total()
        self.dora = [observation.dora_indicators[0]]
        self.live_wall = LIVE_WALL
        self.rivers = {item: [] for item in SEATS}
        self.melds = {item: [] for item in SEATS}
        self.drawer: Seat | None = observation.dealer_seat
        self.discarder: Seat | None = None
        self.last_discard: tuple[Seat, PublicTile] | None = None
        self.own_reach = False
        self.start_event = {
            "type": "start_kyoku",
            "bakaze": WINDS[observation.prevailing_wind.value],
            "dora_marker": tile_name(self.dora[0]),
            "kyoku": observation.hand_number,
            "honba": observation.honba,
            "kyotaku": self.kyotaku,
            "oya": SEAT_INDEX[observation.dealer_seat],
            "scores": [self.scores[item] for item in SEATS],
            "tehais": [
                _names(sorted(hand, key=lambda t: (t.tile_type.id, t.is_red)))
                if item is seat
                else [HIDDEN] * DEALT_TILES
                for item in SEATS
            ],
        }

    # -- 公開の事実 ---------------------------------------------------------

    def apply(self, facts: list) -> list[dict]:
        events: list[dict] = []
        for index, fact in enumerate(facts):
            if isinstance(fact, DiscardProgress):
                # engineは打牌の直後に宣言を並べる。MJAIではreachが打牌の前になる
                following = facts[index + 1 : index + 2]
                riichi = any(isinstance(f, RiichiDeclaredProgress) for f in following)
                events += self._discard(fact, riichi=riichi)
            elif isinstance(fact, RiichiDeclaredProgress):
                if self.last_discard != (fact.seat, fact.tile):
                    raise _stop("a riichi declaration does not follow its discard")
            elif isinstance(fact, MeldCalledProgress):
                events.append(self._call(fact))
            elif isinstance(fact, KanDeclaredProgress):
                events += self._kan(fact)
            elif isinstance(fact, KanConfirmedProgress):
                self._confirm_kan(fact)
            elif isinstance(fact, RiichiEstablishedProgress):
                self.scores[fact.seat] -= RIICHI_STICK
                self.kyotaku += 1
                events.append(
                    {"type": "reach_accepted", "actor": SEAT_INDEX[fact.seat]}
                )
            elif isinstance(fact, DoraIndicatorRevealedProgress):
                self.dora.append(fact.indicator)
                events.append(
                    {"type": "dora", "dora_marker": tile_name(fact.indicator)}
                )
            elif not isinstance(fact, RiichiFailedProgress):
                raise _stop(f"unsupported progress fact {type(fact).__name__}")
        return events

    def _hidden_draw(self, seat: Seat) -> list[dict]:
        """他家の打牌・槓の直前に、見えないツモを補う。"""
        if self.drawer is not seat:
            if self.discarder is seat:
                return []
            raise _stop("a seat acted out of turn")
        if seat is self.seat:
            raise _stop("the own draw was not delivered before the own action")
        return [self._draw(seat, HIDDEN)]

    def _draw(self, seat: Seat, name: str) -> dict:
        self.drawer = None
        self.discarder = seat
        self.live_wall -= 1
        return {"type": "tsumo", "actor": SEAT_INDEX[seat], "pai": name}

    def _discard(self, fact: DiscardProgress, *, riichi: bool) -> list[dict]:
        events = self._hidden_draw(fact.seat)
        actor = SEAT_INDEX[fact.seat]
        if fact.seat is self.seat:
            if riichi is not self.own_reach:
                raise _stop("the own riichi differs from the selected action")
            self.own_reach = False
            self._remove_own([fact.tile])
        elif riichi:
            events.append({"type": "reach", "actor": actor})
        events.append(
            {
                "type": "dahai",
                "actor": actor,
                "pai": tile_name(fact.tile),
                "tsumogiri": fact.is_tsumogiri,
            }
        )
        self.rivers[fact.seat].append((fact.tile, fact.is_tsumogiri, riichi))
        self.last_discard = (fact.seat, fact.tile)
        self.discarder = None
        self.drawer = SEATS[(actor + 1) % len(SEATS)]
        return events

    def _call(self, fact: MeldCalledProgress) -> dict:
        meld = fact.meld
        if self.last_discard != (meld.from_seat, meld.called_tile):
            raise _stop("a call does not take the last discard")
        consumed = _without(meld.tiles, [meld.called_tile])
        if fact.seat is self.seat:
            self._remove_own(consumed)
        self.melds[fact.seat].append(meld)
        kan = meld.meld_type is PublicMeldType.DAIMINKAN
        self.drawer = fact.seat if kan else None
        self.discarder = None if kan else fact.seat
        return {
            "type": _CALL_TYPES[meld.meld_type],
            "actor": SEAT_INDEX[fact.seat],
            "target": SEAT_INDEX[meld.from_seat],
            "pai": tile_name(meld.called_tile),
            "consumed": _names(consumed),
        }

    def _kan(self, fact: KanDeclaredProgress) -> list[dict]:
        events = self._hidden_draw(fact.seat)
        actor = SEAT_INDEX[fact.seat]
        self.discarder = None
        if fact.meld.meld_type is PublicMeldType.ANKAN:
            consumed = _names(fact.meld.tiles)
            return [*events, {"type": "ankan", "actor": actor, "consumed": consumed}]
        pon = self._pon(fact)
        added = _without(fact.meld.tiles, pon.tiles)[0]
        return [
            *events,
            {
                "type": "kakan",
                "actor": actor,
                "pai": tile_name(added),
                "consumed": _names(pon.tiles),
            },
        ]

    def _pon(self, fact):
        kind = fact.meld.tiles[0].tile_type
        for meld in self.melds[fact.seat]:
            if (
                meld.meld_type is PublicMeldType.PON
                and meld.tiles[0].tile_type == kind
                and meld.from_seat is fact.meld.from_seat
            ):
                return meld
        raise _stop("an added kan has no matching pon")

    def _confirm_kan(self, fact: KanConfirmedProgress) -> None:
        melds = self.melds[fact.seat]
        used = list(fact.meld.tiles)
        if fact.meld.meld_type is PublicMeldType.ANKAN:
            melds.append(fact.meld)
        else:
            pon = self._pon(fact)
            used = _without(used, pon.tiles)
            melds[melds.index(pon)] = fact.meld
        if fact.seat is self.seat:
            self._remove_own(used)
        self.drawer = fact.seat

    def _remove_own(self, tiles: Iterable[PublicTile]) -> None:
        for tile in tiles:
            if self.hand[tile] <= 0:
                raise _stop("the own hand does not hold a used tile")
            self.hand[tile] -= 1

    # -- 自席の観測 ---------------------------------------------------------

    def decide(self, observation: SeatObservation) -> list[dict]:
        kind = observation.decision_kind
        if kind is _KIND.RIICHI_DISCARD:
            if self.own_reach or self.discarder is not self.seat:
                raise _stop("the riichi discard does not follow an own turn")
            self.own_reach = True
            return [{"type": "reach", "actor": SEAT_INDEX[self.seat]}]
        if kind is not _KIND.TURN:
            return []
        tile = observation.drawn_tile
        if tile is None:
            if self.discarder is not self.seat:
                raise _stop("an own turn has neither a draw nor a call")
            return []
        if self.drawer is not self.seat:
            raise _stop("the own draw is out of turn")
        self.hand[tile] += 1
        return [self._draw(self.seat, tile_name(tile))]

    def reconcile(self, observation: SeatObservation) -> None:
        """送ったイベントだけから組み立てた状態が、観測と一致すること。"""
        checks = {
            "hand": (+self.hand, Counter(observation.hand_tiles)),
            "dora": (tuple(self.dora), observation.dora_indicators),
            "live_wall": (self.live_wall, observation.remaining_live_wall_count),
            "kyotaku": (self.kyotaku, observation.riichi_sticks),
            "scores": (
                self.scores,
                {item.seat: item.points for item in observation.scores},
            ),
            "rivers": (
                self.rivers,
                {
                    item.seat: [
                        (d.tile, d.is_tsumogiri, d.is_riichi_declaration)
                        for d in item.discards
                    ]
                    for item in observation.discards
                },
            ),
            "melds": (
                self.melds,
                {item.seat: list(item.melds) for item in observation.melds},
            ),
        }
        wrong = sorted(name for name, (sent, seen) in checks.items() if sent != seen)
        if wrong:
            raise _stop(f"the sent events disagree with the observation: {wrong}")


OPENING_EVENT = {"type": "start_game"}
"""対局の前に1回だけ渡す行。席は起動時の引数で決まる。"""


class SeatEventStream:
    """1席・1半荘分のイベント列（``OPENING_EVENT`` の後から）。"""

    def __init__(self, seat: Seat) -> None:
        self._seat = seat
        self._facts: list = []
        self._round: _Round | None = None
        self._close_round = False

    def on_delivery(self, items: tuple) -> None:
        """engineの1 transactionが公開した事実を、順番どおりに受け取る。"""
        batch = []
        for item in items:
            if isinstance(item, MatchCompletionFact):
                continue
            if isinstance(item, RoundCompletionFact):
                if self._round is not None:
                    self._close_round = True
                self._round = None
                self._facts.clear()
                continue
            batch.append(item)
        if any(isinstance(item, MeldCalledProgress) for item in batch):
            # engineは「宣言牌が鳴かれた」時、鳴きの後に立直の成立を並べる。MJAIでは成立が
            # 先になる。逆だと、鳴きで消えるはずの一発がbot側に残り、botが判断を返す行
            # （鳴き）も最後の行ではなくなる。
            batch.sort(key=lambda item: not isinstance(item, RiichiEstablishedProgress))
        self._facts += batch

    def events_for(self, observation: SeatObservation) -> tuple[dict, ...]:
        """前回の判断より後のイベント。最後の1件への返答が、この判断の答えになる。"""
        if observation.viewer_seat is not self._seat:
            raise _stop("the observation belongs to another seat")
        events: list[dict] = []
        if self._close_round:
            self._close_round = False
            events.append({"type": "end_kyoku"})
        if self._round is None:
            self._round = _Round(self._seat, observation, self._facts)
            events.append(self._round.start_event)
        events += self._round.apply(self._facts)
        self._facts.clear()
        events += self._round.decide(observation)
        self._round.reconcile(observation)
        if events[-1]["type"] not in _PROMPTS[observation.decision_kind]:
            raise _stop(
                f"{observation.decision_kind.value} follows {events[-1]['type']}"
            )
        for event in events:
            require_visible(event, SEAT_INDEX[self._seat])
        return tuple(events)

    def finish(self) -> tuple[dict, ...]:
        """半荘の終わり。返答は ``none`` だけを受理する。"""
        closing = [{"type": "end_kyoku"}] if self._close_round else []
        return (*closing, {"type": "end_game"})


_FIELDS = {
    "start_game": (),
    "start_kyoku": (
        "bakaze",
        "dora_marker",
        "honba",
        "kyoku",
        "kyotaku",
        "oya",
        "scores",
        "tehais",
    ),
    "tsumo": ("actor", "pai"),
    "dahai": ("actor", "pai", "tsumogiri"),
    "reach": ("actor",),
    "reach_accepted": ("actor",),
    "dora": ("dora_marker",),
    "chi": ("actor", "consumed", "pai", "target"),
    "pon": ("actor", "consumed", "pai", "target"),
    "daiminkan": ("actor", "consumed", "pai", "target"),
    "ankan": ("actor", "consumed"),
    "kakan": ("actor", "consumed", "pai"),
    "end_kyoku": (),
    "end_game": (),
}
"""渡してよい行の種類と項目。これ以外が混ざれば送らずに止める。"""
_TYPES = {
    **dict.fromkeys(("actor", "honba", "kyoku", "kyotaku", "oya", "target"), int),
    **dict.fromkeys(("bakaze", "dora_marker", "pai"), str),
    "tsumogiri": bool,
}


def _typed(name: str, value: object) -> bool:
    """値の型。``==`` では同じになる 0・``False``・0.0 を区別する。"""
    if name == "tehais":
        return type(value) is list and all(_typed("consumed", x) for x in value)
    if name in ("consumed", "scores"):
        item = int if name == "scores" else str
        return type(value) is list and all(type(x) is item for x in value)
    return type(value) is _TYPES[name]


def require_visible(event: Mapping, seat: int) -> None:
    """決めた項目と型だけを持ち、他家の配牌とツモが ``?`` だけであること。

    送る直前と、保存物の読込時に使う。
    """
    kind = event.get("type")
    if kind not in _FIELDS or set(event) != {"type", *_FIELDS[kind]}:
        raise TeacherStop("hidden_information", f"unexpected fields in {kind!r}")
    if not all(_typed(name, event[name]) for name in _FIELDS[kind]):
        raise TeacherStop("event_stream_mismatch", f"a value of another type in {kind}")
    if kind == "start_kyoku":
        hidden = [hand for index, hand in enumerate(event["tehais"]) if index != seat]
    elif kind == "tsumo" and event["actor"] != seat:
        hidden = [[event["pai"]]]
    else:
        return
    if any(tile != HIDDEN for hand in hidden for tile in hand):
        raise TeacherStop("hidden_information", "an event shows another seat's tile")


__all__ = [
    "OPENING_EVENT",
    "SEATS",
    "SEAT_INDEX",
    "SeatEventStream",
    "WINDS",
    "require_visible",
]
