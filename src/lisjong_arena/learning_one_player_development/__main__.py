"""CLI: ``python -B -m lisjong_arena.learning_one_player_development {plan,run,rehearse,verify}``。

``plan`` は本評価のplanを対局せずに標準出力へ出す（``run`` は同じ入力からplanを作り直す）。
``rehearse`` は合成牌山と合成の仮モデル（``--write-models`` で書き出す）で同じ経路を走らせる。
STOPはexit 2で、resultを作らない。
"""

import argparse
import json
import sys
from pathlib import Path

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import ArtifactValidationError
from lisjong_arena.learning_discard_development.binding import LearningBindingError

from .binding import LEARNING_COMMIT
from .runner import (
    OnePlayerRunError,
    prepare_production_plan,
    prepare_rehearsal_plan,
    rehearsal_models,
    run_plan,
    verify_output,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -B -m " + __package__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="print the production plan without playing")
    run = commands.add_parser("run", help="run the reserved starts and publish")
    for command in (plan, run):
        command.add_argument("--learning-root", required=True)
        command.add_argument("--worker", required=True)
        command.add_argument("--c0-model", required=True)
        command.add_argument("--c2-model", required=True)
        command.add_argument("--reference", required=True)
        command.add_argument("--wheel", required=True)
        command.add_argument("--workers", type=int, required=True)
        command.add_argument("--allocation-identity", required=True)
        command.add_argument("--ledger", default=str(seed_registry.DEFAULT_LEDGER_PATH))
    run.add_argument("--output", required=True)
    models = commands.add_parser("write-models", help="write the synthetic models")
    models.add_argument("--directory", required=True)
    rehearse = commands.add_parser("rehearse", help="synthetic walls and models only")
    rehearse.add_argument("--learning-root", required=True)
    rehearse.add_argument("--worker", required=True)
    rehearse.add_argument("--models", required=True, help="write-models directory")
    rehearse.add_argument("--wheel", required=True)
    rehearse.add_argument("--workers", type=int, required=True)
    rehearse.add_argument("--starts", type=int, required=True)
    rehearse.add_argument("--label", required=True)
    rehearse.add_argument("--output", required=True)
    verify = commands.add_parser("verify", help="re-derive result.json from the output")
    verify.add_argument("--output", required=True)
    return parser


def _source(args, c0: str, c2: str, reference: str | None) -> dict:
    return {
        "c0_model": str(Path(c0).absolute()),
        "c2_model": str(Path(c2).absolute()),
        "commit": LEARNING_COMMIT,
        "reference": None if reference is None else str(Path(reference).absolute()),
        "root": str(Path(args.learning_root).absolute()),
        "worker": str(Path(args.worker).absolute()),
    }


def _progress(done: int, total: int) -> None:
    if done % 100 == 0 or done == total:
        print(f"start {done}/{total}", file=sys.stderr)


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "write-models":
            directory = Path(args.directory)
            directory.mkdir()
            for arm, data in rehearsal_models().items():
                (directory / f"{arm}.model").write_bytes(data)
            print(directory)
            return 0
        if args.command in ("plan", "run"):
            plan = prepare_production_plan(
                source=_source(args, args.c0_model, args.c2_model, args.reference),
                wheel_path=args.wheel,
                workers=args.workers,
                allocation_identity=args.allocation_identity,
                ledger_path=args.ledger,
            )
            if args.command == "plan":
                json.dump(plan, sys.stdout, indent=2, sort_keys=True)
                print()
                return 0
            result, reason = run_plan(
                plan, args.output, ledger_path=args.ledger, on_start=_progress
            )
        elif args.command == "rehearse":
            models = Path(args.models)
            plan = prepare_rehearsal_plan(
                source=_source(args, models / "C0.model", models / "C2.model", None),
                wheel_path=args.wheel,
                workers=args.workers,
                label=args.label,
                count=args.starts,
            )
            result, reason = run_plan(plan, args.output, on_start=_progress)
        else:
            result, reason = verify_output(args.output), None
    except (
        ArtifactValidationError,
        FileExistsError,
        LearningBindingError,
        OnePlayerRunError,
        OSError,
    ) as error:
        print(f"STOP: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    if reason is not None:
        print(f"STOP: {reason}", file=sys.stderr)
        return 2
    json.dump(result["metrics"]["classification"], sys.stdout, indent=2, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
