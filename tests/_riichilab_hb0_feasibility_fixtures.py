"""lisjong-arena#647 HB0 adapterのwholly synthetic fixture。

Pilotの実データ・RiichiLabのlogは一切使わない。UUID・manifest・MJAI eventはすべて
ここで組み立てた値である。選定順序とdigestの期待値は、gateとは別にこのfixture
内で計算する。
"""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

from _riichilab_downstream_qualification_fixtures import (
    PLAIN_HAND_B,
    PLAIN_HAND_C,
    PLAIN_HAND_D,
    dahai,
    end_game,
    end_kyoku,
    reach,
    reach_accepted,
    ryukyoku,
    start_kyoku,
    tsumo,
)

from lisjong_arena.riichilab_hb0_feasibility.manifest import (
    LICENSE,
    LICENSE_URL,
    SCHEMA,
    PilotIdentity,
)

TEACHER_ORDER = (
    (245, "nanomena"),
    (357, "KoutaChan"),
    (358, "KoutaChan"),
    (552, "nanomena"),
)

# 123m 4m 5mr 6m 789p 11s 45s: 3s（両面の低い側）と6s（高い側）待ち。
RIICHI_HAND = [
    "1m",
    "2m",
    "3m",
    "4m",
    "5mr",
    "6m",
    "7p",
    "8p",
    "9p",
    "1s",
    "1s",
    "4s",
    "5s",
]


def synthetic_uuid(index: int) -> str:
    digest = hashlib.sha256(f"hb0-synthetic-{index}".encode()).hexdigest()
    return (
        f"{digest[0:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"
    )


def start_game_with_uuid(game_id: str, **extra) -> dict:
    return {
        "type": "start_game",
        "game_uuid": game_id,
        "names": ["A", "B", "C", "D"],
        **extra,
    }


def riichi_game(game_id: str, **start_extra) -> list[dict]:
    """seat0が立直（3s / 6s待ち）し、他の3席も聴牌の1局。

    record番号（0始まり）と独立に期待するdecision key:
    3 reach(0) TURN / 4 dahai(0) RIICHI_DISCARD / 7 dahai(1) TURN /
    9 dahai(2) TURN / 11 dahai(3) TURN / 13 dahai(0) TURN（立直成立後）。
    """
    return [
        start_game_with_uuid(game_id, **start_extra),
        start_kyoku(hands=[RIICHI_HAND, PLAIN_HAND_B, PLAIN_HAND_C, PLAIN_HAND_D]),
        tsumo(0, "E"),
        reach(0),
        dahai(0, "E", tsumogiri=True),
        reach_accepted(0),
        tsumo(1, "1p"),
        dahai(1, "1p", tsumogiri=True),
        tsumo(2, "2s"),
        dahai(2, "2s", tsumogiri=True),
        tsumo(3, "P"),
        dahai(3, "P", tsumogiri=True),
        tsumo(0, "N"),
        dahai(0, "N", tsumogiri=True),
        ryukyoku(),
        end_kyoku(),
        end_game(),
    ]


RIICHI_GAME_KEYS = (
    (0, 3, 0, "turn", 3),
    (0, 4, 0, "riichi_discard", 4),
    (0, 7, 1, "turn", 7),
    (0, 9, 2, "turn", 9),
    (0, 11, 3, "turn", 11),
    (0, 13, 0, "turn", 13),
)
"""(round, record, actor, kind, applied prefix)。手で数えた値。"""


def gzip_events(events: list[dict]) -> bytes:
    text = "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)
    return gzip.compress(text.encode("utf-8"), mtime=0)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lf_digest(ids: list[str]) -> str:
    return hashlib.sha256("".join(f"{gid}\n" for gid in ids).encode()).hexdigest()


def independent_order(ids: list[str]) -> list[str]:
    """HB0の順序: SHA-256(b"HB0-v1-dev" + 0x00 + UUID)の昇順、同値ならUUID。"""
    return sorted(
        ids,
        key=lambda gid: (
            hashlib.sha256(b"HB0-v1-dev\x00" + gid.encode()).digest(),
            gid,
        ),
    )


def manifest_game(
    game_id: str, raw: bytes, *, index: int, disconnected: bool = False
) -> dict:
    teacher_seat = index % 4
    bot, owner = TEACHER_ORDER[index % 4]
    seats = []
    for seat in range(4):
        if seat == teacher_seat:
            seats.append(
                {
                    "seat": seat,
                    "bot_id": bot,
                    "owner_name": owner,
                    "is_disconnected": False,
                    "is_penalized": False,
                }
            )
        else:
            seats.append(
                {
                    "seat": seat,
                    "bot_id": 900 + seat,
                    "owner_name": f"other{seat}",
                    "is_disconnected": disconnected and seat == (teacher_seat + 1) % 4,
                    "is_penalized": False,
                }
            )
    return {
        "game_id": game_id,
        "played_at_utc_end": "2026-12-13 01:00:00",
        "log": {
            "retrieved_at": "2026-12-14T00:00:00+00:00",
            "url": f"https://logs.riichi.dev/mjai-logs/2026/12/13/{game_id}.jsonl.gz",
            "path": f"raw/games/{game_id}.jsonl.gz",
            "sha256": _sha256(raw),
            "bytes": len(raw),
        },
        "problems": [],
        "validation": {"lifecycle_valid": True},
        "seats": seats,
        "selected_for": [{"seat": teacher_seat, "bot_id": bot}],
    }


def manifest_document(games: list[dict]) -> dict:
    return {
        "schema": SCHEMA,
        "license": LICENSE,
        "license_url": LICENSE_URL,
        "attribution": "Synthetic fixture modelled on logs from https://riichi.dev/",
        "games": games,
    }


def encode_manifest(document: dict) -> bytes:
    return json.dumps(document, indent=1).encode("utf-8")


def identity_for(
    manifest_bytes: bytes, document: dict, *, train_count: int
) -> PilotIdentity:
    """gateとは別のcodeで、synthetic manifestの期待identityを計算する。"""
    ids = [game["game_id"] for game in document["games"]]
    eligible = [
        game["game_id"]
        for game in document["games"]
        if not any(
            seat["is_disconnected"] or seat["is_penalized"] for seat in game["seats"]
        )
    ]
    order = independent_order(eligible)
    split = sorted(
        ids,
        key=lambda gid: hashlib.sha256(
            b"lisjong-learning-24-s2-v1\x00" + gid.encode()
        ).digest(),
    )
    per_teacher: dict[int, int] = {}
    shared = 0
    for game in document["games"]:
        shared += len(game["selected_for"]) == 2
        for entry in game["selected_for"]:
            per_teacher[entry["bot_id"]] = per_teacher.get(entry["bot_id"], 0) + 1
    counts = set(per_teacher.values())
    assert len(counts) == 1 and len(per_teacher) == 4
    return PilotIdentity(
        manifest_sha256=_sha256(manifest_bytes),
        game_count=len(ids),
        seats_per_teacher=counts.pop(),
        shared_games=shared,
        learning_train_count=train_count,
        learning_train_digest=hashlib.sha256(
            "\n".join(split[:train_count]).encode()
        ).hexdigest(),
        learning_select_digest=hashlib.sha256(
            "\n".join(split[train_count:]).encode()
        ).hexdigest(),
        eligible_count=len(order),
        eligible_digest=_lf_digest(order),
        prefix10_digest=_lf_digest(order[:10]),
        prefix100_digest=_lf_digest(order[:100]),
    )


def build_source(
    directory: Path,
    *,
    game_count: int = 12,
    disconnected_indices: tuple[int, ...] = (11,),
    events_for=riichi_game,
    train_count: int = 8,
) -> tuple[PilotIdentity, list[str], dict]:
    """synthetic Pilot dirを作る。返り値は(期待identity, 独立に並べたeligible順, manifest)。"""
    raw_dir = directory / "raw" / "games"
    raw_dir.mkdir(parents=True)
    games = []
    for index in range(game_count):
        game_id = synthetic_uuid(index)
        raw = gzip_events(events_for(game_id))
        (raw_dir / f"{game_id}.jsonl.gz").write_bytes(raw)
        games.append(
            manifest_game(
                game_id, raw, index=index, disconnected=index in disconnected_indices
            )
        )
    document = manifest_document(games)
    data = encode_manifest(document)
    (directory / "manifest.json").write_bytes(data)
    identity = identity_for(data, document, train_count=train_count)
    eligible = [
        game["game_id"]
        for game in games
        if not any(seat["is_disconnected"] for seat in game["seats"])
    ]
    return identity, independent_order(eligible), document


def rewrite_manifest(
    directory: Path, data: bytes, document: dict, *, train_count: int = 8
) -> PilotIdentity:
    """manifestのbytesを差し替え、そのbytesに合わせた期待identityを返す。"""
    (directory / "manifest.json").write_bytes(data)
    return identity_for(data, document, train_count=train_count)
