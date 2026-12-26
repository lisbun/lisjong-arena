"""レビュー記録の形式と、fail closedな読み取り（Issue #663）。

記録は1つのJSONで、判断側``decisions``と答え合わせ``answers``を別の区画に持つ。

- ``decisions``は、その席がその時点で見えた情報と合法手、実際の手、それらだけから
  計算した評価を持つ。他家の手牌、局の結果、以後の出来事は入らない。
- ``answers``は他家の手牌と局結果を持つ。判断の入力や評価には使わない。

このmoduleはRiichiEnvをimportしない。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lisjong.policy_contract import (
    DiscardAction,
    InternalAction,
    PassAction,
    PolicyInput,
    Seat,
)

from lisjong_arena._artifact_io import (
    ArtifactValidationError,
    canonical_json_text,
    expect_bool,
    expect_int,
    expect_list,
    expect_object,
    expect_str,
    parse_json_text,
    write_new_artifact_file,
)
from lisjong_arena._decision_value_codec import (
    LOCAL_GAME_RECORD_SCHEMA_VERSION_WITH_RIICHI_DECLARATION,
    _action_to_value,
    _parse_action,
    _parse_policy_input,
    _parse_tiles,
    _policy_input_to_value_v3,
)

from .errors import ReviewError

REVIEW_SCHEMA_ID = "lisjong-arena-riichilab-seat-review"
REVIEW_SCHEMA_VERSION = 1

EVALUATED = "evaluated"
NOT_EVALUATED = "not_evaluated"
NOT_EVALUATED_REASONS = frozenset(
    {"single_legal_action", "timeout", "policy_error", "worker_failed"}
)

EXACT = "exact"
SAME_TILE = "same_tile"
DIFFERENT = "different"

DECISION_KINDS = frozenset({"turn", "post_call_discard", "call_response"})
SUBJECT_RESULTS = frozenset(
    {
        "ron_win",
        "tsumo_win",
        "deal_in",
        "opponent_ron",
        "opponent_tsumo",
        "draw",
    }
)

_SEAT_COUNT = 4
_TOP_LEVEL_KEYS = {
    "answers",
    "created_at",
    "decisions",
    "evaluation",
    "game",
    "independent_evaluation_exclusion",
    "policy",
    "runtime",
    "schema",
    "schema_version",
    "source",
    "subject",
    "unresolved",
}


def agreement_between(actual: InternalAction, selected: InternalAction) -> str:
    """実際の手とPolicyの手の関係。同じ牌の手出し・ツモ切り違いは不一致にしない。"""
    if actual == selected:
        return EXACT
    if (
        isinstance(actual, DiscardAction)
        and isinstance(selected, DiscardAction)
        and actual.tile == selected.tile
    ):
        return SAME_TILE
    return DIFFERENT


def policy_input_value(policy_input: PolicyInput) -> dict[str, object]:
    return _policy_input_to_value_v3(policy_input)


def action_value(action: InternalAction, context: str) -> dict[str, object]:
    return _action_to_value(action, context)


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    """判断側の1件。``value``は保存されたJSON値そのもの。"""

    round_index: int
    kind: str
    policy_input: PolicyInput
    legal_actions: tuple[InternalAction, ...]
    actual_action: InternalAction
    policy_action: InternalAction | None
    """Policyの手。「評価なし」なら``None``。"""
    value: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    """検証済みのレビュー記録。``document``は保存されたJSON値そのもの。"""

    document: dict[str, Any]
    subject_seat: Seat
    decisions: tuple[ReviewDecision, ...]


def _index(value: object, size: int, context: str) -> int:
    index = expect_int(value, context)
    if not 0 <= index < size:
        raise ReviewError(f"{context} is out of range")
    return index


def _one_of(value: object, allowed: frozenset[str], context: str) -> str:
    text = expect_str(value, context)
    if text not in allowed:
        raise ReviewError(f"{context} has an unsupported value: {text!r}")
    return text


def _optional(parser, value: object, context: str) -> object:
    return None if value is None else parser(value, context)


def _four_ints(value: object, context: str) -> list[int]:
    items = expect_list(value, context)
    if len(items) != _SEAT_COUNT:
        raise ReviewError(f"{context} must have four entries")
    return [expect_int(item, context) for item in items]


def _check_efficiency(
    value: object, legal_actions: tuple[InternalAction, ...], context: str
) -> None:
    raw = expect_object(value, {"discards", "shanten"}, context)
    expect_int(raw["shanten"], f"{context}.shanten")
    seen = []
    for position, item in enumerate(
        expect_list(raw["discards"], f"{context}.discards")
    ):
        here = f"{context}.discards[{position}]"
        entry = expect_object(
            item, {"action_index", "effective_tiles", "shanten", "ukeire_count"}, here
        )
        seen.append(
            _index(entry["action_index"], len(legal_actions), f"{here}.action_index")
        )
        expect_int(entry["shanten"], f"{here}.shanten")
        remaining = 0
        for tile in expect_list(entry["effective_tiles"], f"{here}.effective_tiles"):
            tile_raw = expect_object(
                tile, {"category", "rank", "remaining"}, f"{here}.effective_tiles"
            )
            expect_str(tile_raw["category"], f"{here}.effective_tiles.category")
            expect_int(tile_raw["rank"], f"{here}.effective_tiles.rank")
            remaining += expect_int(
                tile_raw["remaining"], f"{here}.effective_tiles.remaining"
            )
        if expect_int(entry["ukeire_count"], f"{here}.ukeire_count") != remaining:
            raise ReviewError(f"{here}.ukeire_count does not match its tiles")
    expected = [
        index
        for index, action in enumerate(legal_actions)
        if isinstance(action, DiscardAction)
    ]
    if seen != expected:
        raise ReviewError(f"{context}.discards must cover every legal discard once")


def _parse_policy_choice(
    value: object,
    legal_actions: tuple[InternalAction, ...],
    actual: InternalAction,
    context: str,
) -> InternalAction | None:
    if type(value) is not dict:
        raise ReviewError(f"{context} must be an object")
    status = _one_of(
        value.get("status"), frozenset({EVALUATED, NOT_EVALUATED}), f"{context}.status"
    )
    if status == NOT_EVALUATED:
        raw = expect_object(value, {"detail", "reason", "status"}, context)
        reason = _one_of(raw["reason"], NOT_EVALUATED_REASONS, f"{context}.reason")
        _optional(expect_str, raw["detail"], f"{context}.detail")
        if (reason == "single_legal_action") != (len(legal_actions) == 1):
            raise ReviewError(f"{context}.reason does not match the legal actions")
        return None
    raw = expect_object(
        value, {"action_index", "agreement", "elapsed_ms", "status"}, context
    )
    selected = legal_actions[
        _index(raw["action_index"], len(legal_actions), f"{context}.action_index")
    ]
    if raw["agreement"] != agreement_between(actual, selected):
        raise ReviewError(f"{context}.agreement does not match the recorded actions")
    if expect_int(raw["elapsed_ms"], f"{context}.elapsed_ms") < 0:
        raise ReviewError(f"{context}.elapsed_ms must not be negative")
    return selected


def _parse_decision(
    value: object, *, index: int, seat: Seat, round_count: int
) -> ReviewDecision:
    context = f"decisions[{index}]"
    raw = expect_object(
        value,
        {
            "actual_action_index",
            "actual_is_implicit_pass",
            "decision_index",
            "efficiency",
            "kind",
            "legal_actions",
            "policy_choice",
            "policy_input",
            "round_index",
        },
        context,
    )
    if expect_int(raw["decision_index"], f"{context}.decision_index") != index:
        raise ReviewError(f"{context}.decision_index is out of order")
    policy_input = _parse_policy_input(
        raw["policy_input"],
        f"{context}.policy_input",
        schema_version=LOCAL_GAME_RECORD_SCHEMA_VERSION_WITH_RIICHI_DECLARATION,
    )
    if policy_input.self_seat != seat:
        raise ReviewError(f"{context}.policy_input belongs to another seat")
    legal_actions = tuple(
        _parse_action(item, f"{context}.legal_actions[{position}]")
        for position, item in enumerate(
            expect_list(raw["legal_actions"], f"{context}.legal_actions")
        )
    )
    if len(set(legal_actions)) != len(legal_actions) or any(
        action.actor != seat for action in legal_actions
    ):
        raise ReviewError(f"{context}.legal_actions are invalid")
    actual = legal_actions[
        _index(
            raw["actual_action_index"],
            len(legal_actions),
            f"{context}.actual_action_index",
        )
    ]
    if expect_bool(
        raw["actual_is_implicit_pass"], f"{context}.actual_is_implicit_pass"
    ) and not isinstance(actual, PassAction):
        raise ReviewError(f"{context}.actual_is_implicit_pass is not a pass")
    _check_efficiency(raw["efficiency"], legal_actions, f"{context}.efficiency")
    return ReviewDecision(
        round_index=_index(raw["round_index"], round_count, f"{context}.round_index"),
        kind=_one_of(raw["kind"], DECISION_KINDS, f"{context}.kind"),
        policy_input=policy_input,
        legal_actions=legal_actions,
        actual_action=actual,
        policy_action=_parse_policy_choice(
            raw["policy_choice"], legal_actions, actual, f"{context}.policy_choice"
        ),
        value=raw,
    )


def _check_win(value: object, context: str) -> None:
    raw = expect_object(
        value,
        {"deltas", "from_seat", "ura_dora_indicators", "winner", "winning_tile"},
        context,
    )
    _index(raw["winner"], _SEAT_COUNT, f"{context}.winner")
    if raw["from_seat"] is not None:
        _index(raw["from_seat"], _SEAT_COUNT, f"{context}.from_seat")
    _optional(_four_ints, raw["deltas"], f"{context}.deltas")
    _parse_tiles(raw["ura_dora_indicators"], f"{context}.ura_dora_indicators")
    if raw["winning_tile"] is not None:
        _parse_tiles([raw["winning_tile"]], f"{context}.winning_tile")


def _check_round_answer(value: object, index: int) -> None:
    context = f"answers.rounds[{index}]"
    raw = expect_object(
        value,
        {
            "dealer_seat",
            "draw",
            "end_scores",
            "end_scores_source",
            "hand_number",
            "honba",
            "riichi_sticks",
            "round_index",
            "round_wind",
            "start_scores",
            "subject_result",
            "subject_score_delta",
            "wins",
        },
        context,
    )
    if expect_int(raw["round_index"], f"{context}.round_index") != index:
        raise ReviewError(f"{context}.round_index is out of order")
    _index(raw["dealer_seat"], _SEAT_COUNT, f"{context}.dealer_seat")
    expect_str(raw["round_wind"], f"{context}.round_wind")
    for key in ("hand_number", "honba", "riichi_sticks"):
        expect_int(raw[key], f"{context}.{key}")
    _four_ints(raw["start_scores"], f"{context}.start_scores")
    _optional(_four_ints, raw["end_scores"], f"{context}.end_scores")
    _optional(expect_str, raw["end_scores_source"], f"{context}.end_scores_source")
    _optional(expect_int, raw["subject_score_delta"], f"{context}.subject_score_delta")
    result = _one_of(
        raw["subject_result"], SUBJECT_RESULTS, f"{context}.subject_result"
    )
    wins = expect_list(raw["wins"], f"{context}.wins")
    for position, win in enumerate(wins):
        _check_win(win, f"{context}.wins[{position}]")
    if raw["draw"] is not None:
        draw = expect_object(raw["draw"], {"deltas", "reason"}, f"{context}.draw")
        _optional(expect_str, draw["reason"], f"{context}.draw.reason")
        _optional(_four_ints, draw["deltas"], f"{context}.draw.deltas")
    if bool(wins) == (raw["draw"] is not None) or (result == "draw") != (not wins):
        raise ReviewError(f"{context} must be either a win or a draw")


def _check_answers(
    value: object, *, seat: Seat, round_count: int, decision_count: int
) -> None:
    raw = expect_object(value, {"decisions", "final", "rounds"}, "answers")
    rounds = expect_list(raw["rounds"], "answers.rounds")
    decisions = expect_list(raw["decisions"], "answers.decisions")
    if len(rounds) != round_count or len(decisions) != decision_count:
        raise ReviewError("answers do not cover the same rounds and decisions")
    for index, item in enumerate(rounds):
        _check_round_answer(item, index)
    others = [other for other in range(_SEAT_COUNT) if other != int(seat)]
    for index, item in enumerate(decisions):
        context = f"answers.decisions[{index}]"
        entry = expect_object(item, {"decision_index", "other_hands"}, context)
        if entry["decision_index"] != index:
            raise ReviewError(f"{context}.decision_index is out of order")
        seats = []
        for hand in expect_list(entry["other_hands"], f"{context}.other_hands"):
            hand_raw = expect_object(
                hand, {"concealed_tiles", "seat"}, f"{context}.other_hands"
            )
            seats.append(hand_raw["seat"])
            _parse_tiles(hand_raw["concealed_tiles"], f"{context}.concealed_tiles")
        if seats != others:
            raise ReviewError(f"{context}.other_hands must be the other three seats")
    final = expect_object(
        raw["final"],
        {"published_score", "scores", "subject_rank", "subject_rank_source"},
        "answers.final",
    )
    _optional(_four_ints, final["scores"], "answers.final.scores")
    _optional(expect_int, final["published_score"], "answers.final.published_score")
    rank = _optional(expect_int, final["subject_rank"], "answers.final.subject_rank")
    source = _optional(
        expect_str, final["subject_rank_source"], "answers.final.subject_rank_source"
    )
    if (rank is None) != (source is None) or (rank is not None and not 1 <= rank <= 4):
        raise ReviewError("answers.final.subject_rank is invalid")


def _check_metadata(document: dict[str, Any]) -> tuple[Seat, int]:
    expect_str(document["created_at"], "created_at")
    game = expect_object(
        document["game"],
        {"game_id", "game_type", "game_url", "played_at", "round_count"},
        "game",
    )
    game_id = expect_str(game["game_id"], "game.game_id")
    expect_str(game["game_url"], "game.game_url")
    _optional(expect_str, game["game_type"], "game.game_type")
    _optional(expect_str, game["played_at"], "game.played_at")
    round_count = expect_int(game["round_count"], "game.round_count")

    subject = expect_object(
        document["subject"],
        {"display_name", "kind", "name_confirmed_by_log", "player_id", "seat"},
        "subject",
    )
    seat = Seat(_index(subject["seat"], _SEAT_COUNT, "subject.seat"))
    for key in ("display_name", "kind", "player_id"):
        _optional(expect_str, subject[key], f"subject.{key}")
    confirmed = subject["name_confirmed_by_log"]
    if confirmed is not None and confirmed is not True:
        raise ReviewError("subject.name_confirmed_by_log must be true or null")

    source = expect_object(
        document["source"],
        {
            "license",
            "log_byte_count",
            "log_origin",
            "log_sha256",
            "log_url",
        },
        "source",
    )
    expect_int(source["log_byte_count"], "source.log_byte_count")
    expect_str(source["log_origin"], "source.log_origin")
    expect_str(source["log_sha256"], "source.log_sha256")
    _optional(expect_str, source["log_url"], "source.log_url")
    license_value = expect_object(
        source["license"],
        {
            "attribution",
            "change_notice",
            "id",
            "notes",
            "redistribution",
            "terms_url",
            "url",
        },
        "source.license",
    )
    for key in ("attribution", "change_notice", "id", "redistribution", "terms_url"):
        expect_str(license_value[key], f"source.license.{key}")
    _optional(expect_str, license_value["url"], "source.license.url")
    for note in expect_list(license_value["notes"], "source.license.notes"):
        expect_str(note, "source.license.notes")

    policy = expect_object(
        document["policy"],
        {
            "catalog_identity",
            "configuration",
            "configuration_digest",
            "note",
            "policy_class",
        },
        "policy",
    )
    for key in ("catalog_identity", "configuration_digest", "note", "policy_class"):
        expect_str(policy[key], f"policy.{key}")
    if type(document["runtime"]) is not dict or not document["runtime"]:
        raise ReviewError("runtime must be a non-empty object")
    evaluation = expect_object(
        document["evaluation"], {"time_limit_ms", "workers"}, "evaluation"
    )
    expect_int(evaluation["time_limit_ms"], "evaluation.time_limit_ms")
    expect_int(evaluation["workers"], "evaluation.workers")

    exclusion = expect_object(
        document["independent_evaluation_exclusion"],
        {"game_id", "note", "scope"},
        "independent_evaluation_exclusion",
    )
    if exclusion["game_id"] != game_id or exclusion["scope"] != "whole_table":
        raise ReviewError("independent_evaluation_exclusion must cover this table")
    expect_str(exclusion["note"], "independent_evaluation_exclusion.note")

    if type(document["unresolved"]) is not dict:
        raise ReviewError("unresolved must be an object")
    for reason, count in document["unresolved"].items():
        if expect_int(count, f"unresolved.{reason}") <= 0:
            raise ReviewError("unresolved counts must be positive")
    return seat, round_count


def parse_review_document(value: object) -> ReviewRecord:
    """JSON値をレビュー記録として検証する。未知の版・余分なfieldは拒否する。"""
    if type(value) is not dict:
        raise ReviewError("a review record must be an object")
    if value.get("schema") != REVIEW_SCHEMA_ID:
        raise ReviewError("not a RiichiLab seat review record")
    if (
        type(value.get("schema_version")) is not int
        or value["schema_version"] != REVIEW_SCHEMA_VERSION
    ):
        raise ReviewError(
            f"unsupported review schema version: {value.get('schema_version')!r}"
        )
    try:
        document = expect_object(value, _TOP_LEVEL_KEYS, "review record")
        seat, round_count = _check_metadata(document)
        decisions = tuple(
            _parse_decision(item, index=index, seat=seat, round_count=round_count)
            for index, item in enumerate(
                expect_list(document["decisions"], "decisions")
            )
        )
        rounds = [decision.round_index for decision in decisions]
        if rounds != sorted(rounds):
            raise ReviewError("decisions are not in round order")
        _check_answers(
            document["answers"],
            seat=seat,
            round_count=round_count,
            decision_count=len(decisions),
        )
    except ReviewError:
        raise
    except ArtifactValidationError as error:
        raise ReviewError(str(error)) from error
    return ReviewRecord(document=document, subject_seat=seat, decisions=decisions)


def load_review_record(path: str | Path) -> ReviewRecord:
    """保存済みのレビュー記録を読む。RiichiEnvは不要。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
        value = parse_json_text(text)
    except (json.JSONDecodeError, UnicodeError, ArtifactValidationError) as error:
        raise ReviewError(f"review record is not valid JSON: {error}") from error
    return parse_review_document(value)


def write_review_record(path: str | Path, document: dict[str, Any]) -> ReviewRecord:
    """検証に通った記録だけを新しいfileへ書く。既存fileは上書きしない。"""
    text = canonical_json_text(document)
    record = parse_review_document(parse_json_text(text))
    write_new_artifact_file(Path(path), text)
    return record


__all__ = [
    "DIFFERENT",
    "EVALUATED",
    "EXACT",
    "NOT_EVALUATED",
    "NOT_EVALUATED_REASONS",
    "REVIEW_SCHEMA_ID",
    "REVIEW_SCHEMA_VERSION",
    "ReviewDecision",
    "ReviewError",
    "ReviewRecord",
    "SAME_TILE",
    "SUBJECT_RESULTS",
    "action_value",
    "agreement_between",
    "load_review_record",
    "parse_review_document",
    "policy_input_value",
    "write_review_record",
]
