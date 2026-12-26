"""RiichiLab対局の1席分のレビュー記録を作るCLI（Issue #663）。

    python -m lisjong_arena.riichilab_review build \\
      --game https://riichi.dev/games/<uuid> --player-name <表示名> \\
      --output-dir <Git外の保存先> --fetch

``--fetch``を付けたときだけ、その1対局の対局情報と牌譜をRiichiLabから取得する。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from .errors import ReviewError
from .record import ReviewRecord, load_review_record

_PROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lisjong_arena.riichilab_review",
        description="RiichiLab対局の1席分のレビュー記録を作る",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", help="レビュー記録を1つ作る")
    build.add_argument("--game", help="対局ページのURL、または対局UUID")
    build.add_argument("--log-file", type=Path, help="手元の牌譜（.jsonl.gz）")
    build.add_argument("--game-info-file", type=Path, help="手元の対局情報JSON")
    player = build.add_mutually_exclusive_group(required=True)
    player.add_argument("--player-id", help="人間のプレーヤーID（対局情報が必要）")
    player.add_argument("--player-name", help="表示名（完全一致）")
    build.add_argument("--output-dir", type=Path, required=True, help="Gitの外の保存先")
    build.add_argument(
        "--fetch",
        action="store_true",
        help="手元にない対局情報と牌譜を、この1対局分だけ取得する",
    )
    build.add_argument(
        "--time-limit-seconds",
        type=float,
        default=60.0,
        help="1判断の評価時間の上限（既定60秒。超過は「評価なし」）",
    )
    build.add_argument(
        "--workers",
        type=int,
        default=min(4, os.cpu_count() or 1),
        help="同時に評価する数（既定は最大4）",
    )

    show = commands.add_parser("show", help="保存済みの記録を検証し、件数を表示する")
    show.add_argument("record", type=Path)
    return parser


def _summary(record: ReviewRecord) -> list[str]:
    choices = [decision.value["policy_choice"] for decision in record.decisions]
    agreements = Counter(
        choice["agreement"] for choice in choices if choice["status"] == "evaluated"
    )
    reasons = Counter(
        choice["reason"] for choice in choices if choice["status"] == "not_evaluated"
    )
    unresolved = record.document["unresolved"]
    return [
        f"対象席: {int(record.subject_seat)}（{record.document['subject']['display_name']}）",
        f"局数: {record.document['game']['round_count']}",
        f"判断: {len(choices)}（復元できず: {sum(unresolved.values())} {unresolved}）",
        f"評価あり: {sum(agreements.values())} {dict(agreements)}",
        f"評価なし: {sum(reasons.values())} {dict(reasons)}",
        f"利用条件: {record.document['source']['license']['id']}",
    ]


def _build(args: argparse.Namespace) -> None:
    # RiichiEnvと評価用の依存は、作成時だけ読み込む。
    from lisjong_arena.policy_source_record.binding import runtime_binding
    from lisjong_arena.riichilab_corpus.http import StdlibHttpTransport

    from .builder import build_review
    from .source import parse_game_reference

    def progress(done: int, total: int) -> None:
        print(f"\r評価 {done}/{total}", end="", file=sys.stderr, flush=True)
        if done == total:
            print(file=sys.stderr)

    built = build_review(
        args.output_dir,
        runtime=runtime_binding(_PROJECT),
        game_id=None if args.game is None else parse_game_reference(args.game),
        player_id=args.player_id,
        player_name=args.player_name,
        log_file=args.log_file,
        game_info_file=args.game_info_file,
        transport=StdlibHttpTransport() if args.fetch else None,
        time_limit_seconds=args.time_limit_seconds,
        workers=args.workers,
        progress=progress,
    )
    print(f"レビュー記録: {built.path}")
    print("\n".join(_summary(built.record)))
    game_id = built.record.document["game"]["game_id"]
    print(f"独立評価からの除外（卓ごと）: {game_id}")
    print(f"除外一覧: {built.excluded_games_path}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "build":
            _build(args)
        else:
            print("\n".join(_summary(load_review_record(args.record))))
    except (ReviewError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
