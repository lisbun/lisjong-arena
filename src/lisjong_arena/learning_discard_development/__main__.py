"""CLI: ``python -m lisjong_arena.learning_discard_development {plan,run,verify}``。

``plan`` は対局せずにplanを標準出力へ出す（実行前の確認用。``run`` は同じ入力から同じ
``plan_digest`` のplanを作る）。
"""

import argparse
import json
import sys

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import ArtifactValidationError
from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError

from .binding import LearningBindingError, LearningSource
from .runner import (
    LearningDevelopmentError,
    prepare_plan,
    run_development,
    verify_development,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m " + __package__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="print the plan without playing")
    run = commands.add_parser("run", help="run the seed blocks and publish the output")
    for command in (plan, run):
        command.add_argument("--learning-root", required=True)
        command.add_argument("--learning-commit", required=True)
        command.add_argument("--worker", required=True)
        command.add_argument("--model", required=True)
        command.add_argument("--seed", type=int, action="append", required=True)
        command.add_argument("--wheel", required=True)
        command.add_argument("--timeout-seconds", type=int, required=True)
        command.add_argument("--wall-seconds", type=int, required=True)
        command.add_argument("--score-timeout-seconds", type=float, required=True)
        command.add_argument("--ledger", default=str(seed_registry.DEFAULT_LEDGER_PATH))
    run.add_argument("--output", required=True)
    verify = commands.add_parser("verify", help="re-derive the summary from the output")
    verify.add_argument("--output", required=True)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command in ("plan", "run"):
            inputs = {
                "source": LearningSource(
                    root=args.learning_root,
                    commit=args.learning_commit,
                    worker=args.worker,
                    model=args.model,
                ),
                "seeds": args.seed,
                "wheel_path": args.wheel,
                "timeout_seconds": args.timeout_seconds,
                "wall_seconds": args.wall_seconds,
                "score_timeout_seconds": args.score_timeout_seconds,
                "ledger_path": args.ledger,
            }
        if args.command == "plan":
            summary = prepare_plan(**inputs)
        elif args.command == "run":
            summary = run_development(
                args.output,
                **inputs,
                on_hanchan=lambda done, total: print(
                    f"hanchan {done}/{total}", file=sys.stderr
                ),
            )
        else:
            summary = verify_development(args.output)
    except (
        ArtifactValidationError,
        EngineAabbRecordError,
        FileExistsError,
        LearningBindingError,
        LearningDevelopmentError,
    ) as error:
        print(f"STOP: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    json.dump(summary, sys.stdout, indent=2, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
