"""自作のPolicyの席を記録し、対局が終わってから教師に聞ける形にする（#654 段階C）。

```text
対局中    SeatObservation -> OwnSeat -> Policy -> engine
                               渡した行・判断・選んだ手を残す（教師は動かない）
対局の後  OwnSeatRecord -> 保存 -> read_record（全部を検査） -> teacher_script -> ask_seat
```

- 行は ``SeatEventStream`` が作る。教師の席に渡すものと同じで、席から見える情報だけを含む。
- 記録は、渡した行だけから卓を組み立て直した状態と、すべての判断で一致しなければ読まない。
- 宣言牌はengineの合法手に無いので、自席の手牌から求める。実際に立直した時は、engineが次に示す
  打牌と同じことを確かめる。
- 教師の答えの検査は段階Bと同じ。ただし、待ちを自分で使い切った宣言牌も補わない。
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lisjong.policy_contract import (
    AnkanAction,
    ChiAction,
    DaiminkanAction,
    DecisionContext,
    DiscardAction,
    InternalAction,
    KakanAction,
    KyuushuKyuuhaiAction,
    PassAction,
    Policy,
    PonAction,
    RiichiAction,
    RonAction,
    TsumoAction,
    execute_policy,
)
from lisjong_engine.action_descriptor import ActionDescriptor
from lisjong_engine.observation import SeatObservation
from lisjong_engine.round_completion import RoundCompletionFact
from lisjong_engine.seat import Seat as EngineSeat

from lisjong_arena._artifact_io import (
    ArtifactValidationError,
    expect_int,
    expect_list,
    expect_object,
    expect_str,
    parse_json_text,
)
from lisjong_arena._decision_value_codec import (
    LOCAL_GAME_RECORD_SCHEMA_VERSION_WITH_RIICHI_DECLARATION as _INPUT_VERSION,
)
from lisjong_arena._decision_value_codec import (
    _action_to_value,
    _parse_action,
    _parse_policy_input,
    _policy_input_to_value_v3,
)
from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai, tile_to_mjai

from .errors import TeacherStop
from .log_answers import SeatScript, Situation, Step
from .log_stream import SeatLine, SeatTable
from .mjai_stream import OPENING_EVENT, SEAT_INDEX, SeatEventStream, require_visible
from .riichi_waits import hand_declarations
from .seat import event_line

SCHEMA = "arena-miai-teacher-own-seat-v1"
_ENDS = ("end_kyoku", "end_game")


@dataclass(frozen=True, slots=True)
class OwnDecision:
    """自席の判断1つ。``line`` への返答として、``chosen`` を選んだ。"""

    line: int
    """直前に渡した行の、``OwnSeatRecord.lines`` での番号。"""
    round_ordinal: int
    """0始まりの局の通し番号。自席が一度も判断しなかった局も数える。"""
    decision: DecisionContext
    chosen: InternalAction


@dataclass(frozen=True, slots=True)
class OwnSeatRecord:
    """1席・1半荘分。席から見える情報だけを含む。"""

    seat: int
    lines: tuple[str, ...]
    decisions: tuple[OwnDecision, ...]

    def to_document(self) -> dict[str, object]:
        return {
            "decisions": [
                {
                    "chosen": _action_to_value(item.chosen, "chosen"),
                    "input": _policy_input_to_value_v3(item.decision.input),
                    "legal_actions": [
                        _action_to_value(action, "legal_actions")
                        for action in item.decision.legal_actions
                    ],
                    "line": item.line,
                    "round_ordinal": item.round_ordinal,
                }
                for item in self.decisions
            ],
            "lines": list(self.lines),
            "schema": SCHEMA,
            "seat": self.seat,
        }


class OwnSeat:
    """1席・1半荘分のengine ``ActionSelector``。``policy`` は新しいもの。"""

    def __init__(self, seat: EngineSeat, policy: Policy) -> None:
        self._seat, self._policy = seat, policy
        self._stream = SeatEventStream(seat)
        self._round = 0
        self._lines = [event_line(OPENING_EVENT)]
        self._decisions: list[OwnDecision] = []
        self._closed = False

    def on_delivery(self, items: tuple) -> None:
        self._stream.on_delivery(items)
        self._round += sum(isinstance(item, RoundCompletionFact) for item in items)

    def __call__(
        self, observation: SeatObservation, options: tuple[ActionDescriptor, ...]
    ) -> ActionDescriptor:
        if self._closed:
            raise TeacherStop("event_stream_mismatch", "a decision after the end")
        self._lines += map(event_line, self._stream.events_for(observation))
        found = build_decision(observation, options)
        chosen = execute_policy(self._policy, found.context)
        self._decisions.append(
            OwnDecision(len(self._lines) - 1, self._round, found.context, chosen)
        )
        return found.mapping.resolve(chosen)

    def close(self) -> OwnSeatRecord:
        """半荘の終わり。記録は、保存した物を読む時と同じ検査に通ってから渡す。"""
        if self._closed:
            raise TeacherStop("event_stream_mismatch", "the seat is already closed")
        self._closed = True
        self._lines += map(event_line, self._stream.finish())
        record = OwnSeatRecord(
            SEAT_INDEX[self._seat], tuple(self._lines), tuple(self._decisions)
        )
        teacher_script(record)
        return record


# -- 読込と検査 ----------------------------------------------------------------


def _wrong(detail: str) -> TeacherStop:
    return TeacherStop("record_mismatch", detail)


def read_record(document: object) -> OwnSeatRecord:
    """``to_document`` の値を読む。形が違うか、行と判断が合わなければ止める。"""
    try:
        record = _parse(document)
    except (ArtifactValidationError, TypeError, ValueError) as error:
        raise _wrong(f"not a record of a seat: {error}") from None
    teacher_script(record)
    return record


def _parse(document: object) -> OwnSeatRecord:
    raw = expect_object(document, {"decisions", "lines", "schema", "seat"}, "record")
    if raw["schema"] != SCHEMA:
        raise ValueError("an unknown schema")
    seat = expect_int(raw["seat"], "seat")
    if seat not in SEAT_INDEX.values():
        raise ValueError("an unknown seat")
    lines = tuple(expect_str(x, "lines") for x in expect_list(raw["lines"], "lines"))
    decisions = []
    for value in expect_list(raw["decisions"], "decisions"):
        item = expect_object(
            value,
            {"chosen", "input", "legal_actions", "line", "round_ordinal"},
            "decision",
        )
        legal = expect_list(item["legal_actions"], "legal_actions")
        decisions.append(
            OwnDecision(
                expect_int(item["line"], "line"),
                expect_int(item["round_ordinal"], "round_ordinal"),
                DecisionContext(
                    _parse_policy_input(
                        item["input"], "input", schema_version=_INPUT_VERSION
                    ),
                    tuple(_parse_action(x, "legal_actions") for x in legal),
                ),
                _parse_action(item["chosen"], "chosen"),
            )
        )
    return OwnSeatRecord(seat, lines, tuple(decisions))


def _events(record: OwnSeatRecord) -> list[dict]:
    events = []
    for text in record.lines:
        event = parse_json_text(text)
        if type(event) is not dict or event_line(event) != text:
            raise _wrong("a line is not one event")
        require_visible(event, record.seat)
        events.append(event)
    _require_whole([event["type"] for event in events])
    return events


def _require_whole(kinds: Sequence[str]) -> None:
    """``start_game → (start_kyoku … end_kyoku)* → end_game`` であること。

    自席が一度も判断しなかった局は、開始も終了も渡していない。
    """
    if len(kinds) < 2 or (kinds[0], kinds[-1]) != ("start_game", "end_game"):
        raise _wrong("the lines are not one whole game")
    inside = False
    for kind in kinds[1:-1]:
        if kind in ("start_game", "end_game") or inside is (kind == "start_kyoku"):
            raise _wrong(f"{kind} at a wrong place")
        inside = kind != "end_kyoku"
    if inside:
        raise _wrong("a round without its end")


def _asks(event: Mapping, seat: int) -> bool:
    """その行の後で、必ず自席が選ぶか。ツモ、チー、ポン、立直の宣言。"""
    return event.get("actor") == seat and event["type"] in (
        "tsumo",
        "chi",
        "pon",
        "reach",
    )


_OWN_TURN = {
    "tsumo": (
        *(DiscardAction, RiichiAction, AnkanAction, KakanAction),
        *(TsumoAction, KyuushuKyuuhaiAction),
    ),
    "chi": (DiscardAction,),
    "pon": (DiscardAction,),
    "reach": (DiscardAction,),
}
_REACTION = {
    "dahai": (PassAction, ChiAction, PonAction, DaiminkanAction, RonAction),
    "kakan": (PassAction, RonAction),
    "ankan": (PassAction, RonAction),
}
"""判断を置ける行と、その行への手の種類。ほかの行には置けない。"""
_CALLS = {ChiAction: "chi", PonAction: "pon", DaiminkanAction: "daiminkan"}


def _answers(action: InternalAction, event: Mapping, seat: int) -> bool:
    """``event`` の直後に選べる種類の手で、相手と牌もその行と合うか。"""
    own = event.get("actor") == seat
    if type(action) not in (_OWN_TURN if own else _REACTION).get(event["type"], ()):
        return False
    if type(action) is TsumoAction:
        return tile_to_mjai(action.winning_tile) == event["pai"]
    if type(action) is RonAction:
        tile, source = action.winning_tile, action.target
    elif type(action) in _CALLS:
        tile, source = action.called_tile, action.target
    else:
        return True
    if source != event["actor"]:
        return False
    if event["type"] == "ankan":  # どの1枚かは決まらない
        return tile.tile_type == tile_from_mjai(event["consumed"][0]).tile_type
    return tile_to_mjai(tile) == event["pai"]


def _own_line(action: InternalAction, seat: int) -> dict | None:
    """自席の番に選んだ手が、すぐ次に作る行。局を終える手はNone。"""
    if type(action) is DiscardAction:
        tile, drawn = tile_to_mjai(action.tile), action.tsumogiri
        return {"type": "dahai", "actor": seat, "pai": tile, "tsumogiri": drawn}
    if type(action) is RiichiAction:
        return {"type": "reach", "actor": seat}
    if type(action) is AnkanAction:
        tiles = sorted(map(tile_to_mjai, action.tiles))
        return {"type": "ankan", "actor": seat, "consumed": tiles}
    if type(action) is KakanAction:
        # 元のポンの3枚は、卓を組み立てる時に確かめる
        return {"type": "kakan", "actor": seat, "pai": tile_to_mjai(action.added_tile)}
    return None


def _follows(chosen: InternalAction, events: Sequence[Mapping], seat: int) -> bool:
    """選んだ手と、その後の行が合うか。``events`` は判断の次の行から。

    最後の判断から局の終わりまでの行は、渡していない。そのため、局の最後の判断だけは、終局で説明
    できる手なら通る。保存する側が、engineへ返した手と比べる。
    """
    after = events[0]
    if after["type"] in _ENDS:
        return type(chosen) is not RiichiAction  # 宣言牌を選ぶ判断が必ず続く
    if type(chosen) in (TsumoAction, RonAction, KyuushuKyuuhaiAction):
        return False
    wanted = _own_line(chosen, seat)
    if wanted is not None:
        shown = {name: after.get(name) for name in wanted}
        if "consumed" in wanted:
            shown["consumed"] = sorted(shown["consumed"] or ())
        return shown == wanted
    # 応答。立直の成立と槓ドラは、鳴きやツモより先に並ぶ
    after = next(x for x in events if x["type"] not in ("reach_accepted", "dora"))
    kind, own = after["type"], after.get("actor") == seat
    if own and kind != "tsumo":
        return (
            kind == _CALLS.get(type(chosen))
            and after["target"] == chosen.target
            and after["pai"] == tile_to_mjai(chosen.called_tile)
            and sorted(after["consumed"])
            == sorted(map(tile_to_mjai, chosen.consumed_tiles))
        )
    if type(chosen) is ChiAction:
        # チーに優先するポンと大明槓。ロンなら局が終わっている
        return kind in ("pon", "daiminkan")
    if type(chosen) is PassAction:
        return kind in ("tsumo", "chi", "pon", "daiminkan")
    return False  # 同じ牌を、2席がポンか大明槓することはない


@dataclass(frozen=True, slots=True)
class _Asked:
    """``Step.decision`` のうち、答えの検査が読む項目。"""

    decision: DecisionContext
    round_ordinal: int
    prefix_event_index: int
    """ここでは、渡した行の番号。ほかの席のイベントは数えない。"""


def teacher_script(record: OwnSeatRecord) -> SeatScript:
    """教師へ渡す行と、行ごとの判断。記録の行と判断が1か所でも合わなければ止める。"""
    events = _events(record)
    by_line = {item.line: item for item in record.decisions}
    if [*by_line] != sorted(by_line) or len(by_line) != len(record.decisions):
        raise _wrong("the decisions are repeated or out of order")
    table = SeatTable(record.seat)
    steps: list[Step] = []
    known: tuple[DiscardAction, ...] = ()
    """直前の手番で立直した時の宣言牌。"""
    rounds: list[int] = []
    for index, (event, text) in enumerate(zip(events, record.lines, strict=True)):
        item = by_line.pop(index, None)
        # 槓への応答の時、engineの観測は、その槓をまだ副露に入れていない
        kan = event["type"] in ("kakan", "ankan")
        if item is not None and kan:
            table.require_same(item.decision.input, dead_wall=0)
        table.apply(text)
        if event["type"] == "start_kyoku":
            rounds.append(-1)
        if event["type"] == "end_kyoku" and steps[-1].decision is None:
            # 局の始まりは最初の判断と一緒に渡し、最後の判断の後の行は渡していない
            raise _wrong("a round does not end with a decision")
        line = SeatLine(index, event, text)
        if item is None:
            if _asks(event, record.seat):
                raise _wrong("a decision of the seat is missing")
            steps.append(Step(line, Situation.SILENT, None, ()))
            continue
        decision = item.decision
        # engineの観測は、王牌を含まない残り牌を数える
        if not kan:
            table.require_same(decision.input, dead_wall=0)
        if item.chosen not in decision.legal_actions:
            raise _wrong("the chosen action is not legal")
        if not all(_answers(x, event, record.seat) for x in decision.legal_actions):
            raise _wrong("the legal actions do not answer this line")
        if not _follows(item.chosen, events[index + 1 :], record.seat):
            raise _wrong("the next line is not that of the chosen action")
        if rounds[-1] not in (-1, item.round_ordinal) or (
            rounds[-1] == -1 and item.round_ordinal <= max(rounds)
        ):
            raise _wrong("the rounds of the decisions are out of order")
        rounds[-1] = item.round_ordinal
        situation = _situation(event, record.seat, decision.legal_actions)
        if situation is Situation.OWN_REACH and set(decision.legal_actions) != set(
            known
        ):
            raise TeacherStop("declaration_mismatch", "another set after the riichi")
        known = hand_declarations(decision)
        steps.append(
            Step(
                line,
                situation,
                _Asked(decision, item.round_ordinal, index),
                known if situation is Situation.CHOICE else (),
            )
        )
    if by_line:
        raise _wrong("a decision without its line")
    return SeatScript(record.seat, tuple(steps), supplies=False)


def _situation(event: Mapping, seat: int, legal: Sequence[InternalAction]) -> Situation:
    if event["type"] == "reach" and event["actor"] == seat:
        return Situation.OWN_REACH
    if len(legal) > 1:
        return Situation.CHOICE
    return Situation.SILENT if type(legal[0]) is PassAction else Situation.SINGLE


def record_text(record: OwnSeatRecord) -> str:
    """保存する1行。"""
    return json.dumps(
        record.to_document(), ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )


__all__ = [
    "OwnDecision",
    "OwnSeat",
    "OwnSeatRecord",
    "SCHEMA",
    "read_record",
    "record_text",
    "teacher_script",
]
