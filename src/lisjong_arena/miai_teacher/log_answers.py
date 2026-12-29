"""牌譜の各判断で、教師bot（Miai B）が選ぶ手と候補ごとの確率を集める（#654 段階B）。

```text
牌譜 -> prepare_game（復元・席ごとの行・合法な宣言牌） -> SeatScript
SeatScript -> ask_seat（``--analyze`` のbotへ1行ずつ） -> 検査 -> SeatAnswers
```

- どの行で何を答えるべきかは、復元した状態とイベントだけで決める。botの答え方からは決めない。
- 答えが牌譜と違っても、次の行は牌譜どおりに渡す。
- 検査に1つでも外れたら ``TeacherStop`` で止める。飛ばしたり、置き換えたりしない。例外は、待ちを
  自分で使い切った立直の宣言牌だけ（``riichi_waits``）。欠けた宣言牌に確率0を補い、印を残す。
- 記録するのは、判断の位置・選んだ手・候補ごとの確率だけ。特徴や学習用のラベルは持たない。
"""

import json
import math
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from hashlib import sha256

from lisjong.action_vocabulary import (
    ACTION_VOCABULARY_VERSION,
    decode_action,
    encode_action,
)
from lisjong.policy_contract import (
    AnkanAction,
    ChiAction,
    DaiminkanAction,
    DiscardAction,
    InternalAction,
    KakanAction,
    KyuushuKyuuhaiAction,
    MeldKind,
    PassAction,
    PolicyInput,
    PonAction,
    RiichiAction,
    RonAction,
    Seat,
    TsumoAction,
)
from riichienv import ActionType, RiichiEnv

from lisjong_arena._artifact_io import parse_json_text
from lisjong_arena.riichienv.adapter.tile_conversion import (
    tile_from_mjai,
    tile_from_physical_id,
)
from lisjong_arena.riichilab_source_pilot.materialization import (
    GameMaterialization,
    MaterializationDecisionObservation,
    UnresolvedDecision,
    materialize_game,
)

from .errors import TeacherStop
from .log_stream import SeatLine, SeatTable, seat_lines
from .mjai_replies import KYUUSHU_REASON, parse_reply
from .riichi_waits import living_declarations
from .sandbox import ExternalBot

SCHEMA = "arena-miai-teacher-log-answers-v2"
ANALYZE = ("--analyze", "--top-k", "256")
"""256は、1席が持ち得る手の数より多い。一覧は途中で切れない。"""
PROBABILITY_TOLERANCE = 1e-4
"""表示の丸め（有効6桁）だけで、合計が1からずれてよい幅。"""

_ANALYSIS_FIELDS = {"acted", "chosen_action", "frames_consumed", "reply", "top_k"}
_CANDIDATE_FIELDS = {"action_id", "label", "logit", "mjai", "prob"}


class Situation(Enum):
    """その行で、教師が答えるべき形。上から順に見分ける。"""

    OWN_REACH = "own_reach"
    """牌譜の自分の立直宣言の行。覚えていた宣言牌か、無回答。"""
    OTHER_ANKAN = "other_ankan"
    """他家の暗槓。応答は復元できないので、答えても答えなくてもよい。"""
    UNRESOLVED = "unresolved"
    """判断の機会はあったが、復元できなかった。合法手とは比べられない。"""
    SILENT = "silent"
    """自席の判断ではないか、見送りしかない。"""
    SINGLE = "single"
    """見送り以外の1つしか選べない。"""
    CHOICE = "choice"


@dataclass(frozen=True, slots=True)
class Step:
    """1行と、その行での自席の判断。"""

    line: SeatLine
    situation: Situation
    decision: MaterializationDecisionObservation | None
    declarations: tuple[DiscardAction, ...]
    """立直できる時の、合法な宣言牌。"""


@dataclass(frozen=True, slots=True)
class SeatScript:
    seat: int
    steps: tuple[Step, ...]
    supplies: bool = True
    """待ちを自分で使い切った宣言牌に、0を補うか。段階C（``own_seat``）では補わずに止める。"""


@dataclass(frozen=True, slots=True)
class GameScript:
    materialization: GameMaterialization
    seats: tuple[SeatScript, ...]


def analyzing(bot: ExternalBot) -> ExternalBot:
    """同じbotを、候補ごとの確率を答える形で動かす。"""
    return replace(bot, argv=(*bot.argv, *ANALYZE))


# -- 牌譜の側 -----------------------------------------------------------------


def legal_declarations(
    events: Sequence[Mapping],
    seat: int,
    legal_actions: Sequence[InternalAction],
    *,
    game_mode: str,
) -> tuple[DiscardAction, ...]:
    """``events`` の直後に立直した時の、合法な宣言牌。

    新しい環境で ``events`` を再生し、立直だけを加えて、続く打牌を読む。``events`` は判断の
    時点までを渡す。同じ牌の手出しとツモ切りは残る手牌が同じなので、合法かどうかも同じになる。
    """
    env = RiichiEnv(game_mode=game_mode)
    for event in events:
        env.apply_event(dict(event))
    env.apply_event({"type": "reach", "actor": seat})
    offered = env.get_observations()[seat].legal_actions()
    if any(action.action_type != ActionType.DISCARD for action in offered):
        raise TeacherStop("declaration_mismatch", "more than discards after a riichi")
    tiles = {tile_from_physical_id(action.tile) for action in offered}
    found = tuple(
        action
        for action in legal_actions
        if type(action) is DiscardAction and action.tile in tiles
    )
    if not found or {action.tile for action in found} != tiles:
        raise TeacherStop("declaration_mismatch", "a declaration tile is not legal")
    return found


def _situation(
    line: SeatLine,
    seat: int,
    decision: MaterializationDecisionObservation | None,
    unresolved: bool,
) -> Situation:
    kind, actor = line.event["type"], line.event.get("actor")
    if kind == "reach" and actor == seat:
        return Situation.OWN_REACH
    if kind == "ankan" and actor != seat:
        if decision is not None or unresolved:
            raise TeacherStop("event_stream_mismatch", "a restored answer to an ankan")
        return Situation.OTHER_ANKAN
    if unresolved:
        return Situation.UNRESOLVED
    if decision is None:
        return Situation.SILENT
    legal = decision.decision.legal_actions
    if len(legal) > 1:
        return Situation.CHOICE
    return Situation.SILENT if type(legal[0]) is PassAction else Situation.SINGLE


def _seat_script(
    events: Sequence[Mapping],
    seat: int,
    decisions: Mapping[int, MaterializationDecisionObservation],
    unresolved: frozenset[int],
    game_mode: str,
) -> SeatScript:
    steps: list[Step] = []
    table = SeatTable(seat)
    known: tuple[DiscardAction, ...] | None = ()
    """今の手番で立直した時の宣言牌。手番の判断を復元できなければNone。"""
    for line in seat_lines(events, seat):
        table.apply(line.text)
        decision = decisions.get(line.event_index)
        situation = _situation(line, seat, decision, line.event_index in unresolved)
        if decision is not None:
            table.require_same(decision.decision.input)
        if situation is Situation.OWN_REACH:
            # 牌譜が立直した時だけ、求めた宣言牌を、復元した次の判断とも比べられる
            if (
                decision is not None
                and known is not None
                and set(decision.decision.legal_actions) != set(known)
            ):
                raise TeacherStop(
                    "declaration_mismatch", "another set after the riichi"
                )
        declarations: tuple[DiscardAction, ...] = ()
        if situation is Situation.CHOICE:
            legal = decision.decision.legal_actions
            if any(type(action) is RiichiAction for action in legal):
                declarations = legal_declarations(
                    events[: line.event_index + 1], seat, legal, game_mode=game_mode
                )
        if situation is Situation.UNRESOLVED:
            known = None
        elif line.event["type"] != "dora":  # 手番と宣言の間に入れるのは、ドラの公開だけ
            known = declarations
        steps.append(Step(line, situation, decision, declarations))
    shown = {step.line.event_index for step in steps}
    if not (decisions.keys() | unresolved) <= shown:
        raise TeacherStop("event_stream_mismatch", "a decision follows no sent line")
    return SeatScript(seat, tuple(steps))


def prepare_game(
    events: list[dict], *, game_id: str, bot_ids: Sequence[int], game_mode: str
) -> GameScript:
    """1半荘を復元し、4席それぞれへ渡す行と、行ごとの判断を作る。教師は使わない。"""
    seen: list[MaterializationDecisionObservation] = []
    missed: list[UnresolvedDecision] = []
    result = materialize_game(
        events,
        game_id=game_id,
        target_seats={Seat(n): bot for n, bot in enumerate(bot_ids)},
        game_mode=game_mode,
        decision_observer=seen.append,
        unresolved_observer=missed.append,
    )
    if not result.supported:
        raise TeacherStop("game_not_restored", str(result.unsupported_reason))
    scripts = []
    for seat in Seat:
        decisions = {o.prefix_event_index: o for o in seen if o.actor_seat is seat}
        unresolved = [m.prefix_event_index for m in missed if m.actor_seat is seat]
        positions = {*decisions, *unresolved}
        if len(positions) != sum(o.actor_seat is seat for o in seen) + len(unresolved):
            raise TeacherStop("event_stream_mismatch", "two decisions at one event")
        scripts.append(
            _seat_script(events, int(seat), decisions, frozenset(unresolved), game_mode)
        )
    return GameScript(result, tuple(scripts))


# -- 教師の側 -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Analysis:
    chosen: int
    reply: dict | None
    actions: tuple[dict, ...]
    identities: tuple[int, ...]
    probabilities: tuple[float, ...]


def _malformed(detail: str) -> TeacherStop:
    return TeacherStop("malformed_analysis", detail)


def parse_analysis(line: bytes) -> _Analysis:
    """``--analyze`` の1行。形だけを調べ、手の意味は見ない。"""
    try:
        value = parse_json_text(line.decode("utf-8"))
    except ValueError as error:
        raise _malformed(type(error).__name__) from None
    if type(value) is not dict or set(value) != _ANALYSIS_FIELDS:
        raise _malformed("unexpected fields")
    listed, reply = value["top_k"], value["reply"]
    if type(value["chosen_action"]) is not int or type(value["acted"]) is not bool:
        raise _malformed("unexpected types")
    if reply is not None and type(reply) is not dict:
        raise _malformed("the reply is not an object")
    if value["acted"] is not (reply is not None):
        raise _malformed("acted and reply disagree")
    if type(listed) is not list or any(
        type(item) is not dict
        or set(item) != _CANDIDATE_FIELDS
        or type(item["mjai"]) is not dict
        or type(item["action_id"]) is not int
        or type(item["prob"]) not in (int, float)
        for item in listed
    ):
        raise _malformed("unexpected candidates")
    return _Analysis(
        value["chosen_action"],
        reply,
        tuple(item["mjai"] for item in listed),
        tuple(item["action_id"] for item in listed),
        tuple(float(item["prob"]) for item in listed),
    )


def internal_action(
    action: Mapping, seat: int, observed: PolicyInput
) -> InternalAction:
    """botの手（MJAI）を、lisjongの手にする。合法かどうかは見ない。"""
    value = parse_reply(json.dumps(action), seat)
    actor, kind = Seat(seat), value["type"]
    try:
        if kind == "none":
            return PassAction(actor)
        if kind == "reach":
            return RiichiAction(actor)
        if kind == "ryukyoku":
            if value["reason"] != KYUUSHU_REASON:
                raise ValueError("unexpected reason")
            return KyuushuKyuuhaiAction(actor)
        if kind == "ankan":
            return AnkanAction(actor, _tiles(value["consumed"], 4))
        tile = tile_from_mjai(value["pai"])
        if kind == "dahai":
            return DiscardAction(actor, tile, value["tsumogiri"])
        if kind == "kakan":
            used = Counter(_tiles(value["consumed"], 3))
            for meld in observed.players[seat].melds:
                if meld.kind is MeldKind.PON and Counter(meld.tiles) == used:
                    return KakanAction(actor, tile, meld.from_seat, meld.called_tile)
            raise ValueError("the added kan does not extend an own pon")
        source = Seat(value["target"])
        if kind == "hora":
            if source is actor:
                return TsumoAction(actor, tile)
            return RonAction(actor, source, tile)
        made, count = {
            "chi": (ChiAction, 2),
            "pon": (PonAction, 2),
            "daiminkan": (DaiminkanAction, 3),
        }[kind]
        return made(actor, source, tile, _tiles(value["consumed"], count))
    except (TypeError, ValueError) as error:
        raise TeacherStop("malformed_reply", f"{kind}: {error}") from None


def _tiles(names: object, count: int) -> tuple:
    if type(names) is not list or len(names) != count:
        raise ValueError(f"expected {count} tiles")
    return tuple(tile_from_mjai(name) for name in names)


def _discard(action: Mapping) -> dict:
    """立直の候補に付いた宣言牌を、宣言の行で返す形にする。"""
    return {**action, "type": "dahai"}


def _require_same(
    listed: Sequence[InternalAction], legal: Sequence[InternalAction], what: str
) -> None:
    if len(set(listed)) != len(listed):
        raise TeacherStop("action_mismatch", f"the bot lists {what} twice")
    if missing := set(legal) - set(listed):
        names = sorted(type(action).__name__ for action in missing)
        raise TeacherStop("action_mismatch", f"the bot does not list {what}: {names}")
    if set(listed) != set(legal):
        raise TeacherStop("action_mismatch", f"the bot lists {what} that is not legal")


def _left_out(step: Step, tiles: Sequence[DiscardAction]) -> tuple[DiscardAction, ...]:
    """教師が挙げなくてよい宣言牌。挙げた牌が、待ちの残る宣言牌と過不足なく同じ時だけ返す。

    それ以外は空を返すので、続く合法手との比較で止まる。
    """
    legal = step.declarations
    if len(set(tiles)) != len(tiles) or set(tiles) == set(legal):
        return ()
    observed = step.decision.decision.input
    own = observed.players[int(observed.self_seat)]
    living = living_declarations(observed.own_hand.concealed_tiles, own.melds, legal)
    if set(tiles) != set(living):
        return ()
    return tuple(action for action in legal if action not in set(living))


@dataclass(frozen=True, slots=True)
class TeacherAnswer:
    """選ぶ余地のある判断1つの答え。"""

    round_ordinal: int
    prefix_event_index: int
    chosen: InternalAction
    """実際の返答。"""
    probabilities: tuple[tuple[InternalAction, float], ...]
    """合法手の順。立直は1つにまとめ、合計は1。"""
    declarations: tuple[tuple[DiscardAction, float], ...]
    """宣言牌ごとの、立直の確率の内訳。合法な宣言牌の全部で、``supplied`` は0。"""
    supplied: tuple[DiscardAction, ...]
    """教師が挙げなかったので、0を補った宣言牌。教師が挙げた確率0とは区別する。"""
    line: int
    """答えた行の、``SeatAnswers.transcript`` での番号。"""


class SeatCheck:
    """1席・1半荘の答えを、行の順に調べる。"""

    def __init__(self, seat: int, *, supplies: bool = True) -> None:
        self._seat, self._supplies = seat, supplies
        self._pending: tuple[int, dict] | None = None
        """教師が直前の判断で立直を選んだ時の、手の番号と宣言牌。"""
        self._line = -1
        self.answers: list[TeacherAnswer] = []
        self.optional: Counter[str] = Counter()
        """答えてもよい行で、実際に答えた件数。"""

    def take(self, step: Step, line: bytes) -> None:
        self._line += 1
        found = parse_analysis(line)
        if step.situation is Situation.SILENT:
            # ドラの公開などが宣言との間に入っても、覚えた宣言牌は消えない
            if found.reply is not None or found.actions:
                raise TeacherStop("unexpected_action", "an answer without a choice")
            return
        if step.situation is Situation.OTHER_ANKAN:
            self.optional[step.situation.value] += found.reply is not None
            return
        pending, self._pending = self._pending, None
        if step.situation is Situation.UNRESOLVED:
            self._unresolved(found)
        elif step.situation is Situation.OWN_REACH:
            self._after_riichi(step, found, pending)
        else:
            self._choice(step, found)

    def _unresolved(self, found: _Analysis) -> None:
        """合法手を復元できない行。省くのは合法手との比較だけで、答え自体は調べる。

        教師が立直を選んだかは答えから分かるので、宣言の行はいつもと同じに調べられる。
        """
        self.optional[Situation.UNRESOLVED.value] += found.reply is not None
        if not found.actions:
            if found.reply is not None:
                raise TeacherStop("reply_mismatch", "a reply without a list")
            return
        self._probabilities(found)
        read = []
        for action in found.actions:
            if action.get("type") == "reach":
                raise _malformed("a riichi without its tile")
            riichi = action.get("type") == "reach_dahai"
            plain = _discard(action) if riichi else dict(action)
            read.append((riichi, parse_reply(json.dumps(plain), self._seat)))
        if any(item in read[:index] for index, item in enumerate(read)):
            raise TeacherStop("action_mismatch", "the bot lists an action twice")
        self._first(found)

    def _first(self, found: _Analysis) -> dict:
        """返答は先頭の候補と同じ。立直なら、宣言の行で返すはずの牌を覚える。"""
        first = found.actions[0]
        if first["type"] == "reach_dahai":
            self._pending = (found.chosen, _discard(first))
            first = {"type": "reach", "actor": self._seat}
        if found.reply != first:
            raise TeacherStop("reply_mismatch", "not the first listed action")
        return first

    def _after_riichi(
        self, step: Step, found: _Analysis, pending: tuple[int, dict] | None
    ) -> None:
        if found.actions:
            raise TeacherStop("unexpected_action", "a list after the own riichi")
        if pending is None:
            if found.reply is not None:
                raise TeacherStop("unexpected_action", "a declaration never chosen")
        elif (found.chosen, found.reply) != pending:
            raise TeacherStop("reply_mismatch", "another discard after the riichi")
        elif step.decision is not None:
            # 手番を復元できなかった時も、復元できた宣言後の合法手とは比べられる
            observed = step.decision.decision
            if self._read(pending[1], observed.input) not in observed.legal_actions:
                raise TeacherStop("declaration_mismatch", "the bot declares another")

    def _choice(self, step: Step, found: _Analysis) -> None:
        observed = step.decision.decision
        if not found.actions:
            raise TeacherStop("action_mismatch", "an empty list for an own decision")
        total = self._probabilities(found)
        merged: dict[InternalAction, float] = {}
        declared: dict[DiscardAction, float] = {}
        listed: list[InternalAction] = []
        tiles: list[InternalAction] = []
        for action, value in zip(found.actions, found.probabilities, strict=True):
            share = value / total
            if action.get("type") == "reach_dahai":
                discard = self._read(_discard(action), observed.input)
                tiles.append(discard)
                declared[discard] = share
                continue
            taken = self._read(action, observed.input)
            if type(taken) is RiichiAction:
                raise _malformed("a riichi without its tile")
            listed.append(taken)
            merged[taken] = share
        first = self._first(found)
        # ここまでは教師の生の答えだけの検査。補うのは、合法手と比べる時だけ
        supplied = _left_out(step, tiles) if self._supplies else ()
        declared |= dict.fromkeys(supplied, 0.0)
        if declared:
            riichi = RiichiAction(Seat(self._seat))
            listed.append(riichi)
            merged[riichi] = math.fsum(declared.values())
        _require_same(listed, observed.legal_actions, "an action")
        _require_same([*tiles, *supplied], step.declarations, "a declaration tile")
        if step.situation is Situation.SINGLE:
            return
        self.answers.append(
            TeacherAnswer(
                step.decision.round_ordinal,
                step.decision.prefix_event_index,
                self._read(first, observed.input),
                tuple((action, merged[action]) for action in observed.legal_actions),
                tuple((action, declared[action]) for action in step.declarations),
                supplied,
                self._line,
            )
        )

    def _read(self, action: Mapping, observed: PolicyInput) -> InternalAction:
        return internal_action(action, self._seat, observed)

    @staticmethod
    def _probabilities(found: _Analysis) -> float:
        """まとめる前の確率と、選んだ手の整合。戻り値は合計。"""
        values = found.probabilities
        if any(not math.isfinite(value) or value < 0 for value in values):
            raise TeacherStop("probability_mismatch", "not a finite share")
        total = math.fsum(values)
        if abs(total - 1) > PROBABILITY_TOLERANCE:
            raise TeacherStop("probability_mismatch", "the shares do not sum to 1")
        if values[0] != max(values):
            raise TeacherStop("probability_mismatch", "the first is not the largest")
        if len(set(found.identities)) != len(found.identities):
            raise _malformed("an action id is listed twice")
        if found.chosen != found.identities[0]:
            raise TeacherStop("reply_mismatch", "the chosen action is not the first")
        return total


@dataclass(frozen=True, slots=True)
class SeatAnswers:
    seat: int
    answers: tuple[TeacherAnswer, ...]
    optional: tuple[tuple[str, int], ...]
    transcript: tuple[tuple[str, str], ...]
    """渡した行と、botの答えそのもの。``require_same_replies`` で聞き直しに使う。"""

    def transcript_sha256(self) -> str:
        return sha256(json.dumps(self.transcript).encode("ascii")).hexdigest()

    def to_document(self, *, game_id: str, teacher: str) -> dict[str, object]:
        """保存する記録。手はlisjongの行動語彙の番号で書く。``teacher`` はbotのdigest。

        ``prefix_event_index`` は全席のイベントを数えた値なので、特徴や対局の判断に使わない。
        """
        return {
            "action_vocabulary": ACTION_VOCABULARY_VERSION,
            "answers": [
                {
                    "chosen": encode_action(item.chosen),
                    "declarations": _shares(item.declarations),
                    "line": item.line,
                    "prefix_event_index": item.prefix_event_index,
                    "probabilities": _shares(item.probabilities),
                    "round_ordinal": item.round_ordinal,
                    "supplied": [encode_action(action) for action in item.supplied],
                }
                for item in self.answers
            ],
            "game_id": game_id,
            "optional": dict(self.optional),
            "schema": SCHEMA,
            "seat": self.seat,
            "teacher": teacher,
            "transcript_sha256": self.transcript_sha256(),
        }


def _shares(items: Sequence[tuple[InternalAction, float]]) -> list[list]:
    return [[encode_action(action), share] for action, share in items]


def require_recorded(
    seat: int,
    answers: Sequence[Mapping],
    transcript: Sequence[Sequence[str]],
) -> None:
    """記録した答えの宣言牌・確率・補った印を、渡した行と生の答えから作り直して比べる。

    ``answers`` は ``to_document`` の答え。牌譜は要らない。待ちは、渡した行だけから組み立てた
    手牌で計算し直す。

    合法な宣言牌の全部が記録にあるかは、ここでは分からない。補った牌を印ごと失った記録は通る
    ので、読む側が、復元した判断から ``legal_declarations`` で求めた全部と比べる。
    """

    def stop(detail: str) -> TeacherStop:
        return TeacherStop("record_mismatch", detail)

    by_line = {answer["line"]: answer for answer in answers}
    if len(by_line) != len(answers) or list(by_line) != sorted(by_line):
        raise stop("the lines of the answers are not in order")
    table = SeatTable(seat)
    for index, (text, raw) in enumerate(transcript):
        table.apply(text)
        answer = by_line.pop(index, None)
        if answer is None:
            continue
        found = parse_analysis(raw.encode("utf-8"))
        total = math.fsum(found.probabilities)
        listed = {
            encode_action(_declared_tile(action, seat)): share / total
            for action, share in zip(found.actions, found.probabilities, strict=True)
            if action.get("type") == "reach_dahai"
        }
        shares = dict(map(tuple, answer["declarations"]))
        taken = dict(map(tuple, answer["probabilities"]))
        if len(shares) != len(answer["declarations"]) or len(taken) != len(
            answer["probabilities"]
        ):
            raise stop("an action is recorded twice")
        supplied = answer["supplied"]
        if len(set(supplied)) != len(supplied) or listed.keys() & set(supplied):
            raise stop("a tile that the bot listed is marked as supplied")
        if shares != listed | dict.fromkeys(supplied, 0.0):
            raise stop("the declaration tiles are not those of the answer")
        riichi = taken.get(encode_action(RiichiAction(Seat(seat))))
        if riichi != (math.fsum(shares.values()) if shares else None):
            raise stop("the share of the riichi is not that of its tiles")
        if supplied:
            legal = [decode_action(i, Seat(seat)) for i in shares]
            living = living_declarations(*table.own_tiles(), legal)
            if listed.keys() != {encode_action(action) for action in living}:
                raise stop("a supplied tile has a wait that is left")
    if by_line:
        raise stop("an answer without its line")


def _declared_tile(action: Mapping, seat: int) -> DiscardAction:
    value = parse_reply(json.dumps(_discard(action)), seat)
    return DiscardAction(Seat(seat), tile_from_mjai(value["pai"]), value["tsumogiri"])


def ask_seat(
    script: SeatScript,
    bot,
    *,
    start_seconds: float,
    reply_seconds: float,
    check: Callable[[], None] = lambda: None,
) -> SeatAnswers:
    """起動済みのbotへ1半荘を渡す。``bot`` の寿命と終了の確認はcallerが持つ。

    ``check`` は1行ごとに呼び、止めるべき時に例外を上げる。
    """
    checked = SeatCheck(script.seat, supplies=script.supplies)
    transcript: list[tuple[str, str]] = []
    for index, step in enumerate(script.steps):
        check()
        seconds = reply_seconds if index else start_seconds
        text = step.line.text
        raw = None
        try:
            raw = bot.exchange(text.encode("ascii"), time.monotonic() + seconds)
            checked.take(step, raw)
        except TeacherStop as error:
            context = {
                "event_index": step.line.event_index,
                "line": index,
                "seat": script.seat,
                "situation": step.situation.value,
                **_compared(step, raw),
            }
            raise TeacherStop(
                error.reason, error.detail, **error.context, **context
            ) from error
        transcript.append((text, raw.decode("utf-8")))
    return SeatAnswers(
        script.seat,
        tuple(checked.answers),
        tuple(sorted(checked.optional.items())),
        tuple(transcript),
    )


def _compared(step: Step, raw: bytes | None) -> dict[str, object]:
    """止まった行の合法手と、教師の生の答え。手元の記録にだけ残し、公開しない。"""
    legal = step.decision.decision.legal_actions if step.decision else ()
    return {
        "legal": [encode_action(action) for action in legal],
        "declarations": [encode_action(action) for action in step.declarations],
        "answer": None if raw is None else raw.decode("utf-8", "replace"),
    }


__all__ = [
    "ANALYZE",
    "GameScript",
    "SCHEMA",
    "SeatAnswers",
    "SeatCheck",
    "SeatScript",
    "Situation",
    "Step",
    "TeacherAnswer",
    "analyzing",
    "ask_seat",
    "internal_action",
    "legal_declarations",
    "parse_analysis",
    "prepare_game",
    "require_recorded",
]
