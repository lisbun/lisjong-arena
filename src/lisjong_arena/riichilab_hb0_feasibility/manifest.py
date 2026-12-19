"""Pilot176 manifestのgateと、HB0の対象UUID選定（lisjong-arena#647 C-1・B4）。

manifestは固定のSHA-256と一致したときだけparseする。検査はArena内に持ち、
LearningのコードやLearningの変換manifestは読まない。選定の順序と対象集合の
digestはHB0.1 B（comment 7869353185）で事前に投稿した値をprotocol invariantと
して固定し、callerから変えられない。原本（raw log）はここでは開かない。
"""

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from hashlib import sha256
from pathlib import Path

from lisjong_arena.riichilab_hb0_feasibility.guards import (
    ByteBudget,
    Hb0Stop,
    read_regular_file,
    require,
    require_plain_directory,
    stat_regular_file,
    strict_json_loads,
)

MANIFEST_NAME = "manifest.json"
MANIFEST_BYTE_CAP = 8 * 1024 * 1024
SCHEMA = "issue-399-strong-bot-pilot/1"
LICENSE = "CC BY 4.0 (games that finished at or after 2026-12-13 00:00 UTC)"
LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
SOURCE_URL = "https://riichi.dev/"
WINDOW_START = datetime(2026, 12, 13, 0, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 13, 21, 0, 0, tzinfo=UTC)
TEACHERS = {245: "nanomena", 357: "KoutaChan", 358: "KoutaChan", 552: "nanomena"}
ALLOWED_PROBLEMS = ((), ("names",))
LEARNING_SALT = b"lisjong-learning-24-s2-v1"
HB0_ORDER_SALT = b"HB0-v1-dev"
SEAT_COUNT = 4
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_END_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True, slots=True)
class PilotIdentity:
    """固定のPilot176 identity。値はすべて事前に投稿・照合済みである。"""

    manifest_sha256: str
    game_count: int
    seats_per_teacher: int
    shared_games: int
    learning_train_count: int
    learning_train_digest: str
    learning_select_digest: str
    eligible_count: int
    eligible_digest: str
    prefix10_digest: str
    prefix100_digest: str


PILOT176 = PilotIdentity(
    manifest_sha256="155457e81de05a1fa936bd3adf7b1fa6b2e57156847e4fbe272ecc7d6ea675ac",
    game_count=176,
    seats_per_teacher=50,
    shared_games=24,
    learning_train_count=140,
    learning_train_digest="1044fe4048faa25d5e433ac80dc625427a872b8b3471a51086d210294480bdc1",
    learning_select_digest="f4d33a7297e971e189d04f6633c7872b1c410a09c7de6a67c1bd2507f46f4c03",
    eligible_count=174,
    eligible_digest="5dd58818b67fc50f6729c26948ff4eb1a7fea611623daa6cebb29395b8792c51",
    prefix10_digest="639169650318906a20e5967aed91aa1900714bcf319f1f4e0da2111c6ad235ce",
    prefix100_digest="f9491c7d50d567aefec0bd8b72153d5e4050e1a5998e05f8f330457f80fc7952",
)

EXPECTED = PILOT176
"""gateが照合するidentity。CLIやcallerからは変えられない。"""


class Stage(Enum):
    """HB0の段階。対象範囲はHB0の順序に対する固定のsliceである。"""

    HB0_2 = "hb0.2"
    HB0_3 = "hb0.3"


_STAGE_SLICES = {Stage.HB0_2: (0, 10), Stage.HB0_3: (10, 100)}
MAX_GAMES_PER_RUN = 90


@dataclass(frozen=True, slots=True)
class PilotGame:
    """選定された1卓。結果欄（rank・scoreなど）は読まない。"""

    game_id: str
    raw_parts: tuple[str, ...]
    raw_bytes: int
    raw_sha256: str
    seat_bots: tuple[int, int, int, int]
    teacher_seats: frozenset[int]
    learning_split: str


@dataclass(frozen=True, slots=True)
class Selection:
    stage: Stage
    games: tuple[PilotGame, ...]
    games_total: int
    names_problem_games: int
    excluded_any_seat_disconnected: int
    excluded_any_seat_penalized: int
    excluded_games: int
    eligible_games: int
    selection_digest: str

    def to_value(self) -> dict[str, object]:
        membership = {"select": 0, "train": 0}
        for game in self.games:
            membership[game.learning_split] += 1
        return {
            "eligible_games": self.eligible_games,
            "excluded_any_seat_disconnected": self.excluded_any_seat_disconnected,
            "excluded_any_seat_penalized": self.excluded_any_seat_penalized,
            "excluded_games": self.excluded_games,
            "games_total": self.games_total,
            "learning_split_membership": membership,
            "names_problem_games": self.names_problem_games,
            "planned_games": len(self.games),
            "selection_digest": self.selection_digest,
        }


def ordered_digest(game_ids: list[str]) -> str:
    """順序どおりのUUIDをLFで連結し、末尾LFを付けたbytesのSHA-256。"""
    return sha256("".join(f"{game_id}\n" for game_id in game_ids).encode()).hexdigest()


def _learning_digest(game_ids: list[str]) -> str:
    return sha256("\n".join(game_ids).encode()).hexdigest()


def _is_int(value: object) -> bool:
    return type(value) is int


def _parse_end(value: object) -> datetime:
    require(type(value) is str, "window_mismatch")
    assert type(value) is str
    try:
        return datetime.strptime(value, _END_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        raise Hb0Stop("window_mismatch") from None


def _parse_retrieved(value: object) -> datetime:
    require(type(value) is str, "retrieved_at_invalid")
    assert type(value) is str
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise Hb0Stop("retrieved_at_invalid") from None
    offset = moment.utcoffset()
    require(offset is not None and not offset.total_seconds(), "retrieved_at_invalid")
    return moment


@dataclass(frozen=True, slots=True)
class _Entry:
    game: PilotGame
    names_problem: bool
    disconnected: bool
    penalized: bool


def _check_game(value: object, seen_ids: set[str], seen_hashes: set[str]) -> _Entry:
    require(type(value) is dict, "game_entry_invalid")
    assert isinstance(value, dict)
    game_id = value.get("game_id")
    require(type(game_id) is str and _UUID.fullmatch(game_id), "invalid_game_id")
    assert type(game_id) is str
    require(game_id not in seen_ids, "duplicate_game_id")
    seen_ids.add(game_id)
    ended = _parse_end(value.get("played_at_utc_end"))
    require(WINDOW_START <= ended < WINDOW_END, "window_mismatch")
    log = value.get("log")
    require(type(log) is dict, "log_entry_invalid")
    assert isinstance(log, dict)
    require(ended <= _parse_retrieved(log.get("retrieved_at")), "window_mismatch")
    url = f"https://logs.riichi.dev/mjai-logs/{ended:%Y/%m/%d}/{game_id}.jsonl.gz"
    relative = f"raw/games/{game_id}.jsonl.gz"
    require(
        log.get("url") == url and log.get("path") == relative, "log_location_mismatch"
    )
    digest = log.get("sha256")
    require(type(digest) is str and _SHA256.fullmatch(digest), "invalid_log_digest")
    assert type(digest) is str
    require(digest not in seen_hashes, "duplicate_log_digest")
    seen_hashes.add(digest)
    size = log.get("bytes")
    require(_is_int(size) and size > 0, "invalid_log_bytes")
    assert type(size) is int
    problems = value.get("problems")
    require(
        type(problems) is list and all(type(item) is str for item in problems),
        "problems_invalid",
    )
    assert isinstance(problems, list)
    require(tuple(problems) in ALLOWED_PROBLEMS, "unexpected_problem")
    validation = value.get("validation")
    require(type(validation) is dict, "validation_invalid")
    assert isinstance(validation, dict)
    require(validation.get("lifecycle_valid") is True, "lifecycle_invalid")

    seats = value.get("seats")
    require(type(seats) is list and len(seats) == SEAT_COUNT, "seats_invalid")
    assert isinstance(seats, list)
    table: dict[int, tuple[int, object, bool, bool]] = {}
    for entry in seats:
        require(type(entry) is dict, "seats_invalid")
        seat, bot = entry.get("seat"), entry.get("bot_id")
        require(
            _is_int(seat)
            and 0 <= seat < SEAT_COUNT
            and seat not in table
            and _is_int(bot)
            and bot >= 0,
            "seats_invalid",
        )
        flags = (entry.get("is_disconnected"), entry.get("is_penalized"))
        require(all(type(flag) is bool for flag in flags), "flag_type_invalid")
        table[seat] = (bot, entry.get("owner_name"), flags[0], flags[1])

    selected = value.get("selected_for")
    require(type(selected) is list and selected, "selected_seat_mismatch")
    assert isinstance(selected, list)
    teacher_seats: set[int] = set()
    for entry in selected:
        require(type(entry) is dict, "selected_seat_mismatch")
        seat, bot = entry.get("seat"), entry.get("bot_id")
        row = table.get(seat) if _is_int(seat) else None
        require(
            _is_int(bot)
            and bot in TEACHERS
            and row is not None
            and row[0] == bot
            and row[1] == TEACHERS[bot]
            and row[2] is False
            and row[3] is False
            and seat not in teacher_seats,
            "selected_seat_mismatch",
        )
        teacher_seats.add(seat)

    game = PilotGame(
        game_id=game_id,
        raw_parts=("raw", "games", f"{game_id}.jsonl.gz"),
        raw_bytes=size,
        raw_sha256=digest,
        seat_bots=tuple(table[seat][0] for seat in range(SEAT_COUNT)),
        teacher_seats=frozenset(teacher_seats),
        learning_split="",
    )
    return _Entry(
        game=game,
        names_problem=tuple(problems) == ("names",),
        disconnected=any(row[2] for row in table.values()),
        penalized=any(row[3] for row in table.values()),
    )


def _order_key(game_id: str) -> bytes:
    return sha256(HB0_ORDER_SALT + b"\x00" + game_id.encode()).digest()


def load_selection(source_dir: Path, stage: Stage, budget: ByteBudget) -> Selection:
    """manifestを固定digestで照合してから検査し、stageの対象卓を返す。

    manifestの読込とparseは`budget`（run全体）へ計上する。どの検査に失敗しても
    `Hb0Stop`で止め、除外による母集団の救済はしない。
    """
    if not isinstance(stage, Stage):
        raise TypeError("stage must be a Stage")
    require(not budget.game_open, "budget_game_already_open")
    identity = EXPECTED
    require_plain_directory(source_dir)
    data = read_regular_file(
        source_dir,
        (MANIFEST_NAME,),
        declared_size=None,
        cap=MANIFEST_BYTE_CAP,
        budget=budget,
    )
    require(sha256(data).hexdigest() == identity.manifest_sha256, "manifest_mismatch")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Hb0Stop("manifest_not_utf8") from None
    budget.charge(len(data))
    manifest = strict_json_loads(text, invalid_reason="manifest_not_json")

    require(type(manifest) is dict, "schema_mismatch")
    assert isinstance(manifest, dict)
    require(manifest.get("schema") == SCHEMA, "schema_mismatch")
    attribution = manifest.get("attribution")
    require(
        manifest.get("license") == LICENSE
        and manifest.get("license_url") == LICENSE_URL
        and type(attribution) is str
        and SOURCE_URL in attribution,
        "license_or_attribution_mismatch",
    )
    games = manifest.get("games")
    require(
        type(games) is list and len(games) == identity.game_count,
        "games_count_mismatch",
    )
    assert isinstance(games, list)
    seen_ids: set[str] = set()
    seen_hashes: set[str] = set()
    entries = [_check_game(game, seen_ids, seen_hashes) for game in games]

    per_teacher = dict.fromkeys(TEACHERS, 0)
    for entry in entries:
        for seat in entry.game.teacher_seats:
            per_teacher[entry.game.seat_bots[seat]] += 1
    require(
        all(count == identity.seats_per_teacher for count in per_teacher.values()),
        "teacher_count_mismatch",
    )
    shared = sum(len(entry.game.teacher_seats) == 2 for entry in entries)
    require(
        shared == identity.shared_games
        and all(len(entry.game.teacher_seats) <= 2 for entry in entries),
        "shared_game_count_mismatch",
    )

    ids = [entry.game.game_id for entry in entries]
    split = sorted(
        ids, key=lambda gid: sha256(LEARNING_SALT + b"\0" + gid.encode()).digest()
    )
    train = split[: identity.learning_train_count]
    require(
        _learning_digest(train) == identity.learning_train_digest
        and _learning_digest(split[identity.learning_train_count :])
        == identity.learning_select_digest,
        "learning_split_mismatch",
    )
    train_ids = frozenset(train)

    eligible = [
        entry for entry in entries if not (entry.disconnected or entry.penalized)
    ]
    keys = {entry.game.game_id: _order_key(entry.game.game_id) for entry in eligible}
    require(len(set(keys.values())) == len(keys), "order_key_collision")
    order = sorted(keys, key=lambda gid: (keys[gid], gid))
    require(
        len(order) == identity.eligible_count
        and ordered_digest(order) == identity.eligible_digest,
        "eligible_set_mismatch",
    )
    require(
        ordered_digest(order[:10]) == identity.prefix10_digest
        and ordered_digest(order[:100]) == identity.prefix100_digest,
        "prefix_digest_mismatch",
    )

    start, stop = _STAGE_SLICES[stage]
    require(len(order) >= stop, "eligible_below_stage_end")
    by_id = {entry.game.game_id: entry.game for entry in eligible}
    selected_games = tuple(
        replace(by_id[gid], learning_split="train" if gid in train_ids else "select")
        for gid in order[start:stop]
    )
    require(0 < len(selected_games) <= MAX_GAMES_PER_RUN, "stage_game_count_invalid")
    return Selection(
        stage=stage,
        games=selected_games,
        games_total=len(entries),
        names_problem_games=sum(entry.names_problem for entry in entries),
        excluded_any_seat_disconnected=sum(entry.disconnected for entry in entries),
        excluded_any_seat_penalized=sum(entry.penalized for entry in entries),
        excluded_games=len(entries) - len(eligible),
        eligible_games=len(order),
        selection_digest=(
            identity.prefix10_digest
            if stage is Stage.HB0_2
            else identity.prefix100_digest
        ),
    )


def stat_selected_raw(source_dir: Path, selection: Selection) -> dict[str, int]:
    """preflight: 対象卓の原本をopenせず、containment・regular file・sizeだけ確かめる。"""
    checked = 0
    for game in selection.games:
        status = stat_regular_file(source_dir, game.raw_parts)
        require(status.st_size == game.raw_bytes, "file_size_mismatch")
        checked += 1
    return {"regular_size_match": checked}


__all__ = [
    "EXPECTED",
    "PILOT176",
    "PilotGame",
    "PilotIdentity",
    "Selection",
    "Stage",
    "load_selection",
    "ordered_digest",
    "stat_selected_raw",
]
