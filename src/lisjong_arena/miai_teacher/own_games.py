"""段階Cの聞き直しで使う対局（教師2席・自作のPolicy 2席）と、1半荘ぶんの保存・検査（#654）。

```text
OwnGameSpec（実行前に固定） --digest--> 記録
OwnGames（環境を測り、specと同じ時だけ作れる）
  play -> 教師2席 + OwnSeat 2席 -> 1半荘 = 1つの記録（bytes）
                                    |- 局単位record（#439）
                                    |- 自席の行と判断（own_seat）
                                    |- engineが求めた手の一覧
                                    |- 教師とのやり取り
                                    `- run：実行ID・計算量（やり直しの時に比べない）
read_own_hanchan -> 全部を検査して読む        comparable -> run を除いたbytes
```

- **engineが求めた手の一覧**は、engineが手を適用した後に出す通知から作る。``OwnSeat`` が残した判断とは
  別に、席ごとに、局・位置・判断の種類・観測と合法手・適用した手を持つ。両方を順番どおりに1件ずつ
  比べるので、1件の欠落と1件の追加が打ち消し合うことはない。
- ファイルへの書込み、同期、やり直しの照合、台帳と計画の確認は、呼ぶ側が持つ。
- 強さの判定も、点数の集計もしない。NNの点数などの内部の値は、この記録には入れない。
"""

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from lisjong.policy_contract import DecisionContext, Policy
from lisjong_engine.match_state import MatchState
from lisjong_engine.observation import ObservationDecisionKind, SeatObservation
from lisjong_engine.public_state import PublicMeldType
from lisjong_engine.seat import Seat
from lisjong_engine.selector_decision import SelectorDecision, SelectorDecisionCommit

from lisjong_arena._artifact_io import parse_json_text
from lisjong_arena._decision_value_codec import (
    _action_to_value,
    _policy_input_to_value_v3,
)
from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError
from lisjong_arena.heuristic_candidate_engine_aabb.event_facts import (
    validate_event_fact_row,
)
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    ExpectedHanchan,
    SeatAssignment,
    canonical_line,
    placement_roles,
    validate_hanchan_row,
    verify_schedule,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import require_hex
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    HanchanCapture,
    build_records,
)
from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.overall_champion_aabb.lock import document_identity

from . import block
from .block import PLACEMENTS, ROLE_POLICY, ROLE_TEACHER
from .errors import TeacherStop
from .mjai_stream import SEAT_INDEX, WINDS
from .own_seat import OwnSeat, OwnSeatRecord, read_record
from .rules import ENGINE_REVISION, RULES, stage_a_rules
from .sandbox import ExternalBot, own_scope

PROTOCOL_ID = "arena-miai-teacher-own-hanchan-v1"
SPEC_SCHEMA = "arena-miai-teacher-own-game-spec-v1"
SCHEMA = "arena-miai-teacher-own-game-v1"
LAYOUT = replace(
    block.LAYOUT,
    protocol_id=PROTOCOL_ID,
    kyoku_record_schema="arena-miai-teacher-own-kyoku-record-v1",
    event_fact_schema="arena-miai-teacher-own-event-fact-v1",
    manifest_schema="arena-miai-teacher-own-record-manifest-v1",
)
_KIND = ObservationDecisionKind
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_FIELDS = {
    *("event_facts", "hanchan", "own_seats", "placement", "requests", "run"),
    *("schema", "seed", "spec_digest", "teacher_seats"),
}


def _wrong(detail: str) -> TeacherStop:
    return TeacherStop("record_mismatch", detail)


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise _wrong(detail)


def _same(one: object, other: object) -> bool:
    """入れ子の中の型まで同じか。``==`` では、0 と ``False`` と 0.0 が同じになる。"""
    return canonical_line(one) == canonical_line(other)


# -- 実行前に固定する値 --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OwnGameSpec:
    """同じseedの6半荘の条件。seedと計画が台帳どおりかは、呼ぶ側が先に確かめる。

    ``own`` と ``environment`` は、作った時の中身を ``canonical_line`` の文字列で持つ。渡した辞書を
    後から変えても、条件もdigestも変わらない。
    """

    seed: int
    teacher: ExternalBot
    own: str
    """``canonical_line`` にした、自作席の ``identity`` と ``configuration``（モデルのSHA-256など）。"""
    arena_revision: str
    environment: str
    """``canonical_line`` にした、``measure_environment`` の値。実行するprocessの環境。"""
    plan_digest: str
    """seedと割付を固定した計画のdigest。"""

    def __post_init__(self) -> None:
        if type(self.seed) is not int or self.seed < 0:
            raise ValueError("the seed must be a whole number")
        for name in ("own", "environment"):
            text = getattr(self, name)
            if type(text) is not str or canonical_line(parse_json_text(text)) != text:
                raise ValueError(f"{name} must be the text of canonical_line")
        own = parse_json_text(self.own)
        if set(own) != {"configuration", "identity"} or not (
            type(own["identity"]) is str and own["identity"]
        ):
            raise ValueError("the own seat needs an identity and a configuration")
        if own["identity"] == self.teacher.identity:
            raise ValueError("the teacher and the own seat need different identities")
        require_hex(self.arena_revision, 40, "arena_revision")
        require_hex(self.plan_digest, 64, "plan_digest")
        provenance = parse_json_text(self.environment)["arena"]["provenance"]
        if provenance["lisjong_engine_revision"] != ENGINE_REVISION:
            raise ValueError("the environment has another lisjong-engine revision")
        if provenance["lisjong_arena_revision"] != self.arena_revision:
            raise ValueError("the environment has another Arena revision")

    @property
    def digest(self) -> str:
        return document_identity(
            {
                "arena_revision": self.arena_revision,
                "environment": parse_json_text(self.environment),
                "participants": {
                    ROLE_TEACHER: self.teacher.to_document(),
                    ROLE_POLICY: parse_json_text(self.own),
                },
                "plan_digest": self.plan_digest,
                "protocol": PROTOCOL_ID,
                "rules": RULES,
                "schema": SPEC_SCHEMA,
                "seed": self.seed,
            }
        )

    def expected(self, placement: int) -> ExpectedHanchan:
        names = {
            ROLE_TEACHER: self.teacher.identity,
            ROLE_POLICY: parse_json_text(self.own)["identity"],
        }
        return ExpectedHanchan(
            self.seed,
            placement,
            tuple(SeatAssignment(r, names[r]) for r in placement_roles(placement)),
        )


def _seats(placement: int, role: str) -> list[int]:
    return [i for i, found in enumerate(placement_roles(placement)) if found == role]


# -- engineが求めた手の一覧 ----------------------------------------------------

_CALLED = (PublicMeldType.CHI, PublicMeldType.PON, PublicMeldType.DAIMINKAN)
_KANS = (PublicMeldType.ANKAN, PublicMeldType.KAKAN, PublicMeldType.DAIMINKAN)


def _seen(decision: DecisionContext) -> str:
    """観測と合法手のdigest。"""
    return document_identity(
        {
            "input": _policy_input_to_value_v3(decision.input),
            "legal_actions": [
                _action_to_value(x, "legal_actions") for x in decision.legal_actions
            ],
        }
    )


def _place(observation: SeatObservation) -> dict[str, int]:
    """局の中の位置。その時点までに、全員が切った枚数、鳴いた回数、成立した槓の回数。"""
    kinds = Counter(m.meld_type for item in observation.melds for m in item.melds)
    # 加槓は、元のポンの1回と、槓の1回に数える
    return {
        "calls": sum(kinds[k] for k in _CALLED) + kinds[PublicMeldType.KAKAN],
        "discards": sum(len(item.discards) for item in observation.discards),
        "kans": sum(kinds[k] for k in _KANS),
    }


def _request(asked: SelectorDecision, round_ordinal: int) -> dict[str, object]:
    """engineが適用した1つの手。``OwnSeat`` の記録は使わない。"""
    found = build_decision(asked.observation, asked.legal_actions)
    chosen = [
        action
        for action in found.context.legal_actions
        if found.mapping.resolve(action) == asked.selected_action
    ]
    if len(chosen) != 1:
        raise _wrong("the applied action is not one legal action")
    return {
        **_place(asked.observation),
        "chosen": _action_to_value(chosen[0], "chosen"),
        "kind": asked.observation.decision_kind.value,
        "round": round_ordinal,
        "seen": _seen(found.context),
    }


_LINE_KINDS = {
    "tsumo": _KIND.TURN,
    "chi": _KIND.TURN,
    "pon": _KIND.TURN,
    "reach": _KIND.RIICHI_DISCARD,
    "dahai": _KIND.DISCARD_REACTION,
    "kakan": _KIND.KAKAN_REACTION,
    "ankan": _KIND.ANKAN_REACTION,
}


def _recorded(record: OwnSeatRecord) -> list[dict[str, object]]:
    """自席の記録を、``_request`` と同じ形にする。位置は、渡した行だけから数える。"""
    events = [json.loads(line) for line in record.lines]
    found, count, at = [], Counter(), 0
    for item in record.decisions:
        for event in events[at : item.line + 1]:
            kind = event["type"]
            if kind == "start_kyoku":
                count.clear()
            count[kind] += 1
        at = item.line + 1
        kind = events[item.line]["type"]
        found.append(
            {
                "calls": count["chi"] + count["pon"] + count["daiminkan"],
                "chosen": _action_to_value(item.chosen, "chosen"),
                "discards": count["dahai"],
                "kans": count["daiminkan"]
                + count["ankan"]
                + count["kakan"]
                # 応答を求められている槓は、まだ成立していない
                - (kind in ("ankan", "kakan")),
                "kind": _LINE_KINDS[kind].value,
                "round": item.round_ordinal,
                "seen": _seen(item.decision),
            }
        )
    return found


def require_same_requests(record: OwnSeatRecord, requests: Sequence[Mapping]) -> None:
    """自席の判断が、engineが求めた手と、順番どおりに1件ずつ同じこと。"""
    found = _recorded(record)
    for index, (own, asked) in enumerate(zip(found, requests, strict=False)):
        if not _same(own, asked):
            names = [k for k in sorted(own) if not _same(own[k], asked.get(k))]
            raise _wrong(
                f"seat {record.seat}: request {index} differs: {names or ['fields']}"
            )
    if len(found) != len(requests):
        raise _wrong(
            f"seat {record.seat}: {len(found)} decisions for {len(requests)} requests"
        )


def _require_rounds(record: OwnSeatRecord, hanchan: Mapping) -> None:
    """判断ごとの局の番号が指す局と、渡した局の始まりが同じこと。"""
    starts = [
        (index, event)
        for index, event in enumerate(map(json.loads, record.lines))
        if event["type"] == "start_kyoku"
    ]
    for index, event in starts:
        # どの局にも判断があることは、記録を読む時に確かめてある
        number = next(x.round_ordinal for x in record.decisions if x.line > index)
        kyoku = hanchan["kyokus"][number]
        _require(
            [event[k] for k in ("bakaze", "kyoku", "honba", "kyotaku", "oya", "scores")]
            == [
                WINDS[kyoku["prevailing_wind"]],
                *(kyoku[k] for k in ("hand_number", "honba", "riichi_sticks_before")),
                *(kyoku[k] for k in ("dealer_seat", "points_before")),
            ],
            f"seat {record.seat}: round {number} differs from the round records",
        )


# -- 対局 ----------------------------------------------------------------------


class OwnGames:
    """``spec`` の半荘を実行する。環境がspecと違えば作れない。

    ``policy`` は席の番号を受け取り、新しいPolicyを返す。Policyは、実際に読んだモデルから作った
    ``participant``（``spec.own`` と同じ形）を持つ。
    """

    def __init__(
        self,
        spec: OwnGameSpec,
        policy: Callable[[int], Policy],
        *,
        wheel_path: str,
        check: Callable[[], None] = lambda: None,
    ) -> None:
        if canonical_line(block.measure_environment(wheel_path)) != spec.environment:
            raise TeacherStop("environment_mismatch", "the spec has another one")
        self._spec, self._policy, self._check = spec, policy, check
        self._given: list[Policy] = []

    def _new_policy(self, index: int) -> Policy:
        policy = self._policy(index)
        self._require_participant(policy)
        if any(policy is other for other in self._given):
            raise TeacherStop("participant_mismatch", "a policy is used again")
        self._given.append(policy)
        return policy

    def _require_participant(self, policy: Policy) -> None:
        """両席とも、実行前に固定した同じ文字列と比べる。"""
        if canonical_line(policy.participant) != self._spec.own:
            raise TeacherStop("participant_mismatch", "another own seat than the spec")

    def play(self, placement: int, run_id: str) -> bytes:
        """1半荘を実行し、読む時と同じ検査に通った記録を返す。"""
        spec = self._spec
        if not _RUN_ID.fullmatch(run_id):
            raise ValueError("run_id must be 32-hex")
        own: dict[int, OwnSeat] = {}
        requests: dict[int, list] = {i: [] for i in _seats(placement, ROLE_POLICY)}
        counts = [0, 0, 0, 0]

        def own_seat(index: int, seat: Seat) -> OwnSeat:
            own[index] = OwnSeat(seat, self._new_policy(index))
            return own[index]

        def deliver(items: tuple) -> None:
            for seat in own.values():
                seat.on_delivery(items)

        def committed(commit: SelectorDecisionCommit, finished_rounds: int) -> None:
            for asked in commit.decisions:
                index = SEAT_INDEX[asked.seat]
                counts[index] += 1
                if index in requests:
                    requests[index].append(_request(asked, finished_rounds))

        played = block.play_with_teachers(
            spec.teacher,
            placement,
            MatchState(seed=spec.seed, rules=stage_a_rules()),
            own_seat,
            owner=own_scope(),
            check=self._check,
            on_delivery=deliver,
            on_commit=committed,
        )
        records = {}
        for index, seat in own.items():
            with block.at_seat(placement, index):
                records[index] = seat.close()
        for policy in self._given[-len(own) :]:
            self._require_participant(policy)  # 対局の間も変わっていないこと
        hanchans, events, _ = build_records(
            [
                HanchanCapture(
                    match=played.match,
                    seed=spec.seed,
                    placement=placement,
                    seats=spec.expected(placement).seats,
                    # engineが適用した手の数と、各席が残した判断の数が同じことを要求する
                    selector_call_counts=tuple(counts),
                    policy_call_counts=tuple(
                        len(records[i].decisions)
                        if i in records
                        else len(played.teachers[i]["decision_lines"])
                        for i in range(len(counts))
                    ),
                    round_evidence=played.evidence,
                )
            ],
            event_facts_required=True,
            layout=LAYOUT,
        )
        data = canonical_line(
            {
                "event_facts": events[0],
                "hanchan": hanchans[0],
                "own_seats": [records[i].to_document() for i in sorted(records)],
                "placement": placement,
                "requests": [requests[i] for i in sorted(requests)],
                "run": {
                    "run_id": run_id,
                    "teacher_usage": [
                        played.teachers[i]["usage"] for i in sorted(played.teachers)
                    ],
                },
                "schema": SCHEMA,
                "seed": spec.seed,
                "spec_digest": spec.digest,
                "teacher_seats": [
                    {
                        "decision_lines": played.teachers[i]["decision_lines"],
                        "seat": i,
                        "transcript": played.teachers[i]["transcript"],
                    }
                    for i in sorted(played.teachers)
                ],
            }
        ).encode("utf-8")
        read_own_hanchan(data, spec, placement, run_id)
        return data


# -- 読込と検査 ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VerifiedOwnHanchan:
    """検査に通った1半荘。強さの判定ではない。"""

    hanchan: dict
    event_facts: dict
    own_seats: tuple[OwnSeatRecord, OwnSeatRecord]
    teacher_seats: tuple[dict, dict]
    teacher_usage: tuple[dict, dict]


def _document(data: bytes) -> dict:
    """形の合う記録。合わなければ ``ValueError``。"""
    text = data.decode("utf-8")
    document = parse_json_text(text)
    if type(document) is not dict or set(document) != _FIELDS:
        raise ValueError("not a record of a hanchan")
    if document["schema"] != SCHEMA or canonical_line(document) != text:
        raise ValueError("an unknown schema or another form")
    run = document["run"]
    if type(run) is not dict or set(run) != {"run_id", "teacher_usage"}:
        raise ValueError("unknown values of the run")
    return document


def comparable(data: bytes) -> bytes:
    """やり直した時に同じになるはずの部分。実行IDと計算量だけを除く。"""
    document = _document(data)
    del document["run"]
    return canonical_line(document).encode("utf-8")


def read_own_hanchan(
    data: bytes, spec: OwnGameSpec, placement: int, run_id: str
) -> VerifiedOwnHanchan:
    """``spec``・``placement``・``run_id`` は、記録の外で決めた値を渡す。"""
    if type(placement) is not int or placement not in PLACEMENTS:
        raise ValueError("the placement must be in 0..5")
    try:
        document = _document(data)
        _require(
            _same(
                [document[k] for k in ("spec_digest", "seed", "placement")],
                [spec.digest, spec.seed, placement],
            ),
            "the record belongs to another spec or hanchan",
        )
        _require(document["run"]["run_id"] == run_id, "the record is of another run")
        return _verified(document, spec, placement)
    except (AttributeError, LookupError, TypeError, ValueError) as error:
        raise _wrong(f"{type(error).__name__}: {error}") from error
    except EngineAabbRecordError as error:
        raise _wrong(f"{type(error).__name__}: {error}") from error


def _verified(document: Mapping, spec: OwnGameSpec, placement: int):
    hanchan = validate_hanchan_row(document["hanchan"], LAYOUT)
    events = validate_event_fact_row(document["event_facts"], hanchan, LAYOUT)
    verify_schedule([hanchan], [spec.expected(placement)])
    counts = hanchan["selector_call_counts"]

    records = tuple(map(read_record, document["own_seats"]))
    seats = _seats(placement, ROLE_POLICY)
    _require([x.seat for x in records] == seats, "other own seats")
    for record, requests in zip(records, document["requests"], strict=True):
        require_same_requests(record, requests)
        _require(len(requests) == counts[record.seat], "another number of requests")
        _require_rounds(record, hanchan)

    rows, usages = document["teacher_seats"], document["run"]["teacher_usage"]
    _require(
        _same([row["seat"] for row in rows], _seats(placement, ROLE_TEACHER)),
        "other teacher seats",
    )
    for row, usage in zip(rows, usages, strict=True):
        _require(
            set(row) == {"decision_lines", "seat", "transcript"},
            "unknown fields of a teacher seat",
        )
        where = f"placement {placement} seat {row['seat']}"
        block.verify_usage(usage, where)
        block.verify_transcript(row, hanchan, where)
    return VerifiedOwnHanchan(hanchan, events, records, tuple(rows), tuple(usages))


__all__ = [
    "LAYOUT",
    "OwnGameSpec",
    "OwnGames",
    "PROTOCOL_ID",
    "VerifiedOwnHanchan",
    "comparable",
    "read_own_hanchan",
    "require_same_requests",
]
