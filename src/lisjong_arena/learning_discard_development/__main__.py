"""CLI: ``python -m lisjong_arena.learning_discard_development {run,verify}``。"""

import argparse
import json
import sys

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import ArtifactValidationError
from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError

from .binding import LearningBindingError, LearningSource
from .runner import LearningDevelopmentError, run_development, verify_development


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m " + __package__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the seed blocks and publish the output")
    run.add_argument("--learning-root", required=True)
    run.add_argument("--learning-commit", required=True)
    run.add_argument("--worker", required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--seed", type=int, action="append", required=True)
    run.add_argument("--wheel", required=True)
    run.add_argument("--timeout-seconds", type=int, required=True)
    run.add_argument("--wall-seconds", type=int, required=True)
    run.add_argument("--score-timeout-seconds", type=float, required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--ledger", default=str(seed_registry.DEFAULT_LEDGER_PATH))
    verify = commands.add_parser("verify", help="re-derive the summary from the output")
    verify.add_argument("--output", required=True)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "run":
            summary = run_development(
                args.output,
                source=LearningSource(
                    root=args.learning_root,
                    commit=args.learning_commit,
                    worker=args.worker,
                    model=args.model,
                ),
                seeds=args.seed,
                wheel_path=args.wheel,
                timeout_seconds=args.timeout_seconds,
                wall_seconds=args.wall_seconds,
                score_timeout_seconds=args.score_timeout_seconds,
                ledger_path=args.ledger,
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
