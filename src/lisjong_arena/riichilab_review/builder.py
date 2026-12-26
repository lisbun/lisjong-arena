"""牌譜1つと対象席から、レビュー記録を作って保存する（Issue #663）。

保存先はGitの外に限る。牌譜とレビュー記録はcommitしない。

    <output>/logs/<uuid>.jsonl.gz        取得した牌譜（取得した場合だけ）
    <output>/games/<uuid>.json           取得した対局情報（取得した場合だけ）
    <output>/reviews/<uuid>-seat<N>.json レビュー記録
    <output>/excluded-games.jsonl        独立評価から除外する対局の一覧
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from lisjong.policy_contract import Seat

from lisjong_arena._artifact_io import sha256_bytes
from lisjong_arena.model import PolicySpec
from lisjong_arena.policy_catalog import POLICY_CATALOG
from lisjong_arena.policy_source_record.binding import teacher_identity
from lisjong_arena.riichilab_corpus.http import HttpTransport
from lisjong_arena.riichilab_corpus.models import (
    canonical_json_bytes,
    strict_json_loads,
    utc_now_text,
)
from lisjong_arena.riichilab_corpus.persistence import ensure_outside_git_worktree
from lisjong_arena.riichilab_corpus.validation import (
    parse_jsonl_gzip,
    validate_mjai_log,
)
from lisjong_arena.riichilab_self_history.pacing import RequestPacer
from lisjong_arena.riichilab_source_pilot.materialization import (
    MaterializationDecisionObservation,
    materialize_game,
)

from .answers import final_answer, other_hands_at, round_answers
from .errors import ReviewError
from .evaluation import PolicyOutcome, efficiency_value, evaluate_decisions
from .record import (
    EVALUATED,
    NOT_EVALUATED,
    REVIEW_SCHEMA_ID,
    REVIEW_SCHEMA_VERSION,
    ReviewRecord,
    action_value,
    agreement_between,
    policy_input_value,
    write_review_record,
)
from .source import (
    GAME_PAGE_URL,
    GameInfo,
    Subject,
    fetch_game_info,
    fetch_log,
    license_value,
    parse_game_id,
    parse_game_info,
    resolve_subject,
)

GAME_MODE = "4p-red-half"
STABLE_POLICY = "placement-aware-speed-call"
EXCLUDED_GAMES_FILENAME = "excluded-games.jsonl"
_BOT_ID_NOT_APPLICABLE = 0
"""``materialize_game``の行label。人間席にはbot_idがなく、記録にも残さない。"""

_POLICY_NOTE = (
    "参考意見であり、正解ラベルではない。catalog名はHeuristic Stableと同じだが、"
    "runtimeのlisjong revisionが採用版と同一とは限らない。"
    "lisjongのdocs/policy-status.mdと照合すること。"
)
_EXCLUSION_NOTE = "この対局は振り返りに使った。全席・全局・派生物を独立評価に使わない。"


@dataclass(frozen=True, slots=True)
class BuiltReview:
    path: Path
    excluded_games_path: Path
    record: ReviewRecord


def _write_new_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with path.open("xb") as stream:
            created = True
            stream.write(payload)
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


def record_excluded_game(root: Path, *, game_id: str, log_sha256: str) -> Path:
    """牌譜を開いた対局を、独立評価の除外一覧へ追記する。

    同じ対局・同じ牌譜は1行だけにし、同じ対局でもbyte列が違えば別の行を残す。
    以後の処理が失敗しても残す。既存行を読めなければ追記せず止める。
    """
    path = root / EXCLUDED_GAMES_FILENAME
    if path.exists():
        for line in path.read_bytes().splitlines():
            entry = strict_json_loads(line, EXCLUDED_GAMES_FILENAME)
            if type(entry) is not dict or type(entry.get("game_id")) is not str:
                raise ReviewError(f"除外一覧を読めません: {path}")
            if (entry["game_id"], entry.get("log_sha256")) == (game_id, log_sha256):
                return path
    root.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        stream.write(
            canonical_json_bytes(
                {
                    "game_id": game_id,
                    "log_sha256": log_sha256,
                    "reason": "riichilab_review",
                    "recorded_at": utc_now_text(),
                    "scope": "whole_table",
                }
            )
        )
    return path


@dataclass(frozen=True, slots=True)
class _Source:
    game_id: str
    info: GameInfo | None
    log: bytes
    log_origin: str


def _game_id_in_log(start: Mapping[str, object]) -> str:
    """牌譜自身が名乗る対局ID。取得元のURLやfile名では代用しない。"""
    if "game_uuid" not in start:
        raise ReviewError("牌譜にgame_uuidがなく、どの対局か確認できません")
    return parse_game_id(start["game_uuid"])


def _load_source(
    root: Path,
    *,
    game_id: str | None,
    log_file: Path | None,
    game_info_file: Path | None,
    transport: HttpTransport | None,
) -> _Source:
    """指定file、保存済みfile、取得の順で、牌譜と対局情報を1対局分だけ用意する。"""
    if log_file is not None:
        log, origin = log_file.read_bytes(), "local_file"
        in_log = _game_id_in_log(parse_jsonl_gzip(log)[0])
        if game_id not in (None, in_log):
            raise ReviewError("牌譜が指定した対局のものではありません")
        game_id = in_log
    elif game_id is None:
        raise ReviewError("対局のURLかUUID、または牌譜fileを指定してください")
    else:
        log, origin = None, "saved"

    pacer = RequestPacer()
    saved_info = root / "games" / f"{game_id}.json"
    info_bytes = None
    if game_info_file is not None:
        info_bytes = game_info_file.read_bytes()
    elif saved_info.exists():
        info_bytes = saved_info.read_bytes()
    elif transport is not None:
        pacer.before_request()
        info_bytes = fetch_game_info(transport, game_id)
        parse_game_info(info_bytes, game_id=game_id)
        _write_new_bytes(saved_info, info_bytes)
    info = None if info_bytes is None else parse_game_info(info_bytes, game_id=game_id)

    if log is None:
        saved_log = root / "logs" / f"{game_id}.jsonl.gz"
        if saved_log.exists():
            log = saved_log.read_bytes()
        elif transport is None:
            raise ReviewError(
                "牌譜がありません。牌譜fileを指定するか、取得を明示してください"
            )
        else:
            pacer.before_request()
            log, origin = fetch_log(transport, info), "fetched"
            record_excluded_game(root, game_id=game_id, log_sha256=sha256_bytes(log))
            parse_jsonl_gzip(log)
            _write_new_bytes(saved_log, log)
    return _Source(game_id, info, log, origin)


def _checked_events(source: _Source) -> tuple[list[dict], list[str] | None]:
    """全席の手牌が見える四人打ち半荘の牌譜だけを受け入れる。"""
    coverage = validate_mjai_log(source.log).hidden_information
    if (
        coverage.reconstructable_rounds != coverage.round_count
        or coverage.masked_tsumo_count
        or coverage.missing_tsumo_count
    ):
        raise ReviewError("牌譜に伏せ牌か復元できない手牌があります")
    events = list(parse_jsonl_gzip(source.log))
    start = events[0]
    if _game_id_in_log(start) != source.game_id:
        raise ReviewError("牌譜が指定した対局のものではありません")
    if start.get("game_mode", GAME_MODE) != GAME_MODE:
        raise ReviewError(f"未対応のgame_modeです: {start['game_mode']!r}")
    names = start.get("names")
    if names is not None and any(type(name) is not str for name in names):
        raise ReviewError("牌譜の表示名を読めません")
    return events, names


def _policy_choice(
    observation: MaterializationDecisionObservation, outcome: PolicyOutcome
) -> dict[str, object]:
    if outcome.action is None:
        return {
            "detail": outcome.detail,
            "reason": outcome.reason,
            "status": NOT_EVALUATED,
        }
    return {
        "action_index": observation.decision.legal_actions.index(outcome.action),
        "agreement": agreement_between(observation.teacher_action, outcome.action),
        "elapsed_ms": outcome.elapsed_ms,
        "status": EVALUATED,
    }


def decision_value(
    index: int,
    observation: MaterializationDecisionObservation,
    outcome: PolicyOutcome,
) -> dict[str, object]:
    """判断側の1件。使うのは対象席に見える情報、合法手、実際の手だけ。

    牌譜全体の位置（``prefix_event_index``）は他家の情報を数えた値なので入れない。
    """
    decision = observation.decision
    return {
        "actual_action_index": decision.legal_actions.index(observation.teacher_action),
        "actual_is_implicit_pass": observation.implicit_pass,
        "decision_index": index,
        "efficiency": efficiency_value(decision),
        "kind": observation.decision_kind.value,
        "legal_actions": [
            action_value(action, "legal_actions") for action in decision.legal_actions
        ],
        "policy_choice": _policy_choice(observation, outcome),
        "policy_input": policy_input_value(decision.input),
        "round_index": observation.round_ordinal,
    }


def _document(
    *,
    source: _Source,
    subject: Subject,
    events: Sequence[dict],
    observations: Sequence[MaterializationDecisionObservation],
    outcomes: Sequence[PolicyOutcome],
    unresolved: Mapping[str, int],
    policy: Mapping[str, object],
    runtime: Mapping[str, object],
    time_limit_seconds: float,
    workers: int,
) -> dict[str, object]:
    info = source.info
    rounds = round_answers(events, seat=subject.seat)
    played_at = None if info is None else info.played_at
    return {
        "answers": {
            "decisions": other_hands_at(
                events,
                seat=subject.seat,
                prefix_indexes=[item.prefix_event_index for item in observations],
            ),
            "final": final_answer(events, subject),
            "rounds": rounds,
        },
        "created_at": utc_now_text(),
        "decisions": [
            decision_value(index, observation, outcome)
            for index, (observation, outcome) in enumerate(
                zip(observations, outcomes, strict=True)
            )
        ],
        "evaluation": {
            "time_limit_ms": round(time_limit_seconds * 1000),
            "workers": workers,
        },
        "game": {
            "game_id": source.game_id,
            "game_type": None if info is None else info.game_type,
            "game_url": f"{GAME_PAGE_URL}{source.game_id}",
            "played_at": None if played_at is None else played_at.isoformat(),
            "round_count": len(rounds),
        },
        "independent_evaluation_exclusion": {
            "game_id": source.game_id,
            "note": _EXCLUSION_NOTE,
            "scope": "whole_table",
        },
        "policy": {**policy, "note": _POLICY_NOTE},
        "runtime": dict(runtime),
        "schema": REVIEW_SCHEMA_ID,
        "schema_version": REVIEW_SCHEMA_VERSION,
        "source": {
            "license": license_value(played_at),
            "log_byte_count": len(source.log),
            "log_origin": source.log_origin,
            "log_sha256": sha256_bytes(source.log),
            "log_url": None if info is None else info.log_url,
        },
        "subject": {
            "display_name": subject.name,
            "kind": subject.kind,
            "name_confirmed_by_log": subject.name_confirmed_by_log,
            "player_id": subject.player_id,
            "seat": subject.seat,
        },
        "unresolved": dict(unresolved),
    }


def build_review(
    output_dir: str | Path,
    *,
    runtime: Mapping[str, object],
    game_id: str | None = None,
    player_id: str | None = None,
    player_name: str | None = None,
    log_file: Path | None = None,
    game_info_file: Path | None = None,
    transport: HttpTransport | None = None,
    time_limit_seconds: float = 60.0,
    workers: int = 1,
    catalog: Mapping[str, PolicySpec] = POLICY_CATALOG,
    progress: Callable[[int, int], None] | None = None,
) -> BuiltReview:
    """1対局・1席のレビュー記録を作る。

    ``transport``を渡したときだけ、手元にない対局情報と牌譜を1対局分取得する。
    席が1つに決まらない、形式が未知、復元できない場合は記録を作らずに終える。
    """
    root = ensure_outside_git_worktree(Path(output_dir))
    policy = teacher_identity(STABLE_POLICY, catalog)
    source = _load_source(
        root,
        game_id=game_id,
        log_file=log_file,
        game_info_file=game_info_file,
        transport=transport,
    )
    excluded_games_path = record_excluded_game(
        root, game_id=source.game_id, log_sha256=sha256_bytes(source.log)
    )
    events, names = _checked_events(source)
    subject = resolve_subject(
        info=source.info, log_names=names, player_id=player_id, player_name=player_name
    )
    path = root / "reviews" / f"{source.game_id}-seat{subject.seat}.json"
    if path.exists():
        raise ReviewError(f"レビュー記録が既にあります（上書きしません）: {path}")

    observations: list[MaterializationDecisionObservation] = []
    result = materialize_game(
        events,
        game_id=source.game_id,
        target_seats={Seat(subject.seat): _BOT_ID_NOT_APPLICABLE},
        game_mode=GAME_MODE,
        decision_observer=observations.append,
    )
    if not result.supported:
        raise ReviewError(f"牌譜を復元できません: {result.unsupported_reason.value}")
    if len(observations) + result.unresolved_rows != result.decision_opportunities:
        raise ReviewError("復元した判断の数が一致しません")
    if not observations:
        raise ReviewError("対象席の判断がありません")

    outcomes = evaluate_decisions(
        catalog[STABLE_POLICY],
        [observation.decision for observation in observations],
        time_limit_seconds=time_limit_seconds,
        workers=workers,
        progress=progress,
    )
    document = _document(
        source=source,
        subject=subject,
        events=events,
        observations=observations,
        outcomes=outcomes,
        unresolved=dict(result.unresolved_reasons),
        policy=policy,
        runtime=runtime,
        time_limit_seconds=time_limit_seconds,
        workers=workers,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    record = write_review_record(path, document)
    return BuiltReview(path, excluded_games_path, record)


__all__ = [
    "BuiltReview",
    "EXCLUDED_GAMES_FILENAME",
    "GAME_MODE",
    "STABLE_POLICY",
    "build_review",
    "decision_value",
    "record_excluded_game",
]
