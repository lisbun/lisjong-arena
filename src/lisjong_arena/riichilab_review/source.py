"""対局の指定、対局情報、対象席、牌譜の場所、利用条件（Issue #663）。

対局情報の形と牌譜URLの規則は、2026-12-26にRiichiLabの公開文書と公開ページから
確認したもの。知らない``game_type``・人数・席の形は推測せず拒否する。serverは新しい
fieldを追加し得るため、使わないfieldは無視する。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

from lisjong_arena.riichilab_corpus.http import HttpTransport, get_with_bounded_retry
from lisjong_arena.riichilab_corpus.models import (
    API_BASE_URL,
    CorpusError,
    strict_json_loads,
)

from .errors import ReviewError

GAME_PAGE_URL = "https://riichi.dev/games/"
TERMS_URL = "https://riichi.dev/terms"
_LOG_HOST_URL = "https://logs.riichi.dev"
_LOG_DIRECTORY = {"playtest": "playtest-logs", "ranked": "mjai-logs"}
_SEAT_COUNT = 4
_GAME_PATH = re.compile(r"/games/([^/]+)/?")

CC_BY_START = datetime(2026, 12, 13, tzinfo=timezone.utc)
"""これ以降に終了した対局の牌譜はCC BY 4.0（RiichiLab規約）。"""


def parse_game_reference(text: str) -> str:
    """対局ページのURLまたはUUIDから、正規形のUUIDを得る。"""
    candidate = text.strip()
    if "://" in candidate:
        parts = urlsplit(candidate)
        match = _GAME_PATH.fullmatch(parts.path)
        if parts.scheme != "https" or parts.netloc != "riichi.dev" or match is None:
            raise ReviewError(f"対局ページのURLではありません: {text!r}")
        candidate = match.group(1)
    return parse_game_id(candidate)


def parse_game_id(value: object) -> str:
    try:
        parsed = uuid.UUID(value) if type(value) is str else None
    except ValueError:
        parsed = None
    if parsed is None or str(parsed) != value.lower():
        raise ReviewError(f"対局UUIDの形式ではありません: {value!r}")
    return str(parsed)


@dataclass(frozen=True, slots=True)
class GamePlayer:
    seat: int
    kind: str
    player_id: str
    name: str
    rank: int | None
    score: int | None


@dataclass(frozen=True, slots=True)
class GameInfo:
    game_id: str
    game_type: str
    played_at: datetime
    players: tuple[GamePlayer, ...]

    @property
    def log_url(self) -> str:
        """牌譜のURL。日付は``played_at``のUTC日付。"""
        return (
            f"{_LOG_HOST_URL}/{_LOG_DIRECTORY[self.game_type]}/"
            f"{self.played_at:%Y/%m/%d}/{self.game_id}.jsonl.gz"
        )


def _parse_played_at(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(value) if type(value) is str else None
    except ValueError:
        parsed = None
    if parsed is None:
        raise ReviewError("対局情報のplayed_atを読めません")
    # RiichiLabのplayed_atはtimezoneなしのUTC。公開ページもUTCとして扱う。
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_player(value: object) -> GamePlayer:
    if type(value) is not dict:
        raise ReviewError("対局情報のplayersを読めません")
    kinds = [
        kind
        for kind, key in (("human", "player_id"), ("bot", "bot_id"))
        if value.get(key) is not None
    ]
    if len(kinds) != 1:
        raise ReviewError("対局情報の席が人間かBotか決まりません")
    kind = kinds[0]
    prefix = "player" if kind == "human" else "bot"
    identity, name = value[f"{prefix}_id"], value.get(f"{prefix}_name")
    if type(identity) not in (str, int) or identity == "" or type(name) is not str:
        raise ReviewError("対局情報のIDまたは表示名を読めません")
    seat, rank, score = value.get("seat"), value.get("rank"), value.get("score")
    if type(seat) is not int or not 0 <= seat < _SEAT_COUNT:
        raise ReviewError("対局情報のseatを読めません")
    if rank is not None and (type(rank) is not int or not 1 <= rank <= _SEAT_COUNT):
        raise ReviewError("対局情報のrankを読めません")
    if score is not None and type(score) is not int:
        raise ReviewError("対局情報のscoreを読めません")
    return GamePlayer(seat, kind, str(identity), name, rank, score)


def parse_game_info(payload: bytes, *, game_id: str) -> GameInfo:
    """``GET /api/v1/games/<uuid>``の応答を検証する。"""
    try:
        value = strict_json_loads(payload, "game info")
    except CorpusError as error:
        raise ReviewError(str(error)) from error
    data = value.get("data") if type(value) is dict else None
    if type(data) is not dict or value.get("ok") is not True:
        raise ReviewError("対局情報の応答形式を確認できません")
    if data.get("id") != game_id:
        raise ReviewError("対局情報が指定した対局のものではありません")
    game_type = data.get("game_type")
    if type(game_type) is not str or game_type not in _LOG_DIRECTORY:
        raise ReviewError(f"未対応のgame_typeです: {game_type!r}")
    if data.get("player_count") != _SEAT_COUNT:
        raise ReviewError("四人打ちの対局ではありません")
    raw_players = data.get("players")
    if type(raw_players) is not list:
        raise ReviewError("対局情報のplayersを読めません")
    players = tuple(
        sorted((_parse_player(item) for item in raw_players), key=lambda p: p.seat)
    )
    if [player.seat for player in players] != list(range(_SEAT_COUNT)):
        raise ReviewError("対局情報が4席を1つずつ持っていません")
    return GameInfo(
        game_id, game_type, _parse_played_at(data.get("played_at")), players
    )


@dataclass(frozen=True, slots=True)
class Subject:
    """対象席。対局情報がなければ``kind``と``player_id``は不明（``None``）。

    ``name_confirmed_by_log``は、牌譜の同じ席の表示名と一致すれば``True``、牌譜が
    表示名を持たなければ``None``。食い違えば対象席を作らない。
    """

    seat: int
    kind: str | None
    player_id: str | None
    name: str
    rank: int | None
    score: int | None
    name_confirmed_by_log: bool | None


def resolve_subject(
    *,
    info: GameInfo | None,
    log_names: Sequence[str] | None,
    player_id: str | None = None,
    player_name: str | None = None,
) -> Subject:
    """``player_id``または表示名の完全一致で、対象席をちょうど1つに決める。"""
    if (player_id is None) == (player_name is None):
        raise ReviewError("player_idか表示名の、どちらか一方を指定してください")
    if info is None:
        if player_id is not None:
            raise ReviewError("player_idで席を決めるには対局情報が必要です")
        if log_names is None:
            raise ReviewError("牌譜に表示名がなく、席を決められません")
        seats = [seat for seat, name in enumerate(log_names) if name == player_name]
        if len(seats) != 1:
            raise ReviewError(f"表示名に一致する席が{len(seats)}件あります")
        return Subject(seats[0], None, None, player_name, None, None, True)

    matches = [
        player
        for player in info.players
        if (
            player.name == player_name
            if player_id is None
            else player.kind == "human" and player.player_id == player_id
        )
    ]
    if len(matches) != 1:
        raise ReviewError(f"指定したプレーヤーに一致する席が{len(matches)}件あります")
    player = matches[0]
    confirmed = None
    if log_names is not None:
        # 改名でも起こり得るが、席の取り違えと区別できないので受け入れない。
        if log_names[player.seat] != player.name:
            raise ReviewError("対局情報と牌譜で、対象席の表示名が一致しません")
        confirmed = True
    return Subject(
        player.seat,
        player.kind,
        player.player_id,
        player.name,
        player.rank,
        player.score,
        confirmed,
    )


def license_value(played_at: datetime | None) -> dict[str, object]:
    """牌譜の利用条件。日付が分からなければ、厳しい方の条件として扱う。

    ``played_at``が開始・終了のどちらを指すかは未確認。基準時刻以降なら、どちらでも
    終了は基準時刻以降になる。基準時刻より前なら、厳しい方の条件にする。
    """
    notes = ["RiichiLab規約に、人間が参加した卓の牌譜への個別の言及はない。"]
    common = {
        "attribution": "RiichiLab (https://riichi.dev)",
        "change_notice": (
            "牌譜から1席分の判断と局結果を取り出し、向聴数・受入・"
            "参考Policyの選択を加えた派生記録。"
        ),
        "notes": notes,
        "terms_url": TERMS_URL,
    }
    if played_at is not None and played_at >= CC_BY_START:
        return {
            **common,
            "id": "CC-BY-4.0",
            "redistribution": "allowed_with_attribution",
            "url": "https://creativecommons.org/licenses/by/4.0/",
        }
    notes.append(
        "対局日時が分からないため、厳しい方の条件として扱う。"
        if played_at is None
        else "2026-12-13 00:00 UTCより前の日時なので、旧条件として扱う。"
    )
    return {
        **common,
        "id": "riichilab-personal-noncommercial-research",
        "redistribution": "not_permitted",
        "url": None,
    }


def fetch_game_info(transport: HttpTransport, game_id: str) -> bytes:
    return get_with_bounded_retry(transport, f"{API_BASE_URL}/games/{game_id}").body


def fetch_log(transport: HttpTransport, info: GameInfo) -> bytes:
    return get_with_bounded_retry(transport, info.log_url).body


__all__ = [
    "CC_BY_START",
    "GAME_PAGE_URL",
    "GameInfo",
    "GamePlayer",
    "Subject",
    "TERMS_URL",
    "fetch_game_info",
    "fetch_log",
    "license_value",
    "parse_game_id",
    "parse_game_info",
    "parse_game_reference",
    "resolve_subject",
]
