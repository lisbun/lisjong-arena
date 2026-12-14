"""CLI: ``python -B -m lisjong_arena.learning_one_player_v2 {plan,run,rehearse,verify}``。

``plan`` は本評価のplanを対局せずに標準出力へ出す（``run`` は同じ入力からplanを作り直す）。
``rehearse`` は合成牌山と合成の仮モデル（``write-models`` で書き出す）で同じ経路を走らせる。
STOPはexit 2で、resultを作らない。
"""

import argparse
import json
import sys
from pathlib import Path

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import ArtifactValidationError
from lisjong_arena.learning_discard_development.binding import LearningBindingError

from .binding import LEARNING_COMMIT, MODEL_ARMS
from .runner import (
    OnePlayerRunError,
    prepare_production_plan,
    prepare_rehearsal_plan,
    rehearsal_models,
    run_plan,
    verify_document,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -B -m " + __package__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="print the production plan without playing")
    run = commands.add_parser("run", help="run the reserved starts and publish")
    rehearse = commands.add_parser("rehearse", help="synthetic walls and models only")
    for command in (plan, run, rehearse):
        command.add_argument("--learning-root", required=True)
        command.add_argument("--worker", required=True)
        command.add_argument("--wheel", required=True)
        command.add_argument("--workers", type=int, required=True)
    for command in (plan, run):
        for name in ("--m2-model", "--m2-result", "--m0-model", "--m0-result"):
            command.add_argument(name, required=True)
        command.add_argument("--allocation-identity", required=True)
        command.add_argument("--ledger", default=str(seed_registry.DEFAULT_LEDGER_PATH))
    run.add_argument("--plan-digest", required=True, help="the approved plan")
    run.add_argument("--output", required=True)
    rehearse.add_argument("--models", required=True, help="write-models directory")
    rehearse.add_argument("--starts", type=int, required=True)
    rehearse.add_argument("--label", required=True)
    rehearse.add_argument("--output", required=True)
    models = commands.add_parser("write-models", help="write the synthetic models")
    models.add_argument("--directory", required=True)
    verify = commands.add_parser("verify", help="re-derive result.json from the output")
    verify.add_argument("--output", required=True)
    return parser


def _source(args, **files) -> dict:
    paths = {"root": args.learning_root, "worker": args.worker, **files}
    return {
        "commit": LEARNING_COMMIT,
        **{k: None if v is None else str(Path(v).absolute()) for k, v in paths.items()},
    }


def _progress(done: int, total: int) -> None:
    if done % 100 == 0 or done == total:
        print(f"start {done}/{total}", file=sys.stderr, flush=True)


def _write_models(directory: Path) -> None:
    directory.mkdir()
    for arm, data in rehearsal_models().items():
        (directory / f"{arm}.model").write_bytes(data)


def _execute(args) -> tuple[dict, str | None]:
    if args.command == "verify":
        return verify_document(args.output), None
    if args.command == "rehearse":
        models = {
            f"{arm.lower()}_model": Path(args.models) / f"{arm}.model"
            for arm in MODEL_ARMS
        }
        plan = prepare_rehearsal_plan(
            source=_source(args, **models, m2_result=None, m0_result=None),
            wheel_path=args.wheel,
            workers=args.workers,
            label=args.label,
            count=args.starts,
        )
        return run_plan(plan, args.output, on_start=_progress)
    plan = prepare_production_plan(
        source=_source(
            args,
            m2_model=args.m2_model,
            m2_result=args.m2_result,
            m0_model=args.m0_model,
            m0_result=args.m0_result,
        ),
        wheel_path=args.wheel,
        workers=args.workers,
        allocation_identity=args.allocation_identity,
        ledger_path=args.ledger,
    )
    if args.command == "plan":
        return plan, None
    return run_plan(
        plan,
        args.output,
        ledger_path=args.ledger,
        approved_digest=args.plan_digest,
        on_start=_progress,
    )


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "write-models":
            _write_models(Path(args.directory))
            return 0
        document, reason = _execute(args)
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
    if args.command in ("run", "rehearse"):
        document = document["metrics"]["judgement"]
    json.dump(document, sys.stdout, indent=2, sort_keys=True)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
