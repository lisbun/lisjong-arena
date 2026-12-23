"""段階Aの計画・実行・検査のcommand（``docs/miai-teacher-connection.md`` §7）。

```text
plan-measurement  計測の計画を作る（対局しない）
plan-match        検査済みの計測と、予約済みのseedから、対局の計画を作る（対局しない）
run               計画どおりに実行する。計画が示すsystemd scopeの中だけで動く
verify            保存物を、計画と受領記録に照合し、集計をやり直す（対局しない）
```

どのcommandも、botの取得、seedの予約、台帳の変更はしない。
"""

import argparse
import json
import signal
import sys
from pathlib import Path

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import (
    canonical_json_text,
    read_json_document,
    write_new_artifact_file,
)

from .block import measure_environment
from .sandbox import BoundFile, ExternalBot, SandboxLimits, SystemFile
from .stage_a import measurement_evidence, read_stage, run_stage
from .stage_a_plan import (
    MATCH,
    MEASUREMENT,
    MEASUREMENT_SEEDS,
    StagePlan,
    plan_from_document,
)


def read_bot(path: str) -> ExternalBot:
    """botの指定。置き場所（source）を含むので、保存物には入れない。"""
    document = read_json_document(Path(path))
    try:
        return ExternalBot(
            identity=document["identity"],
            argv=tuple(document["argv"]),
            files=tuple(BoundFile(**item) for item in document["files"]),
            system_files=tuple(SystemFile(**x) for x in document["system_files"]),
            limits=SandboxLimits(**document["limits"]),
        )
    except (KeyError, TypeError) as error:
        raise ValueError(f"the description of the bot is broken: {error}") from error


def scope_command(plan: StagePlan) -> list[str]:
    """``run`` をこの後ろに付けて起動する。上限が違えば、``run`` は対局の前に止まる。"""
    return [
        *("systemd-run", "--user", "--scope"),
        *("-p", f"MemoryMax={plan.arena_bytes // 1024}K", "-p", "MemorySwapMax=0"),
        *("-p", "OOMPolicy=kill", "-p", f"RuntimeMaxSec={plan.wall_seconds}"),
    ]


def _save_plan(plan: StagePlan, output: str) -> dict[str, object]:
    write_new_artifact_file(Path(output), canonical_json_text(plan.to_document()))
    return {
        "plan_digest": plan.digest,
        "scope": " ".join(scope_command(plan)),
        "wall_seconds": plan.wall_seconds,
        "workers": plan.workers,
    }


def _plan_measurement(arguments) -> dict[str, object]:
    plan = StagePlan(
        run_kind=MEASUREMENT,
        owner_issue=arguments.owner_issue,
        teacher=read_bot(arguments.bot),
        environment=measure_environment(arguments.wheel),
        process_bytes=arguments.process_mebibytes * 1024**2,
        spent_seconds=arguments.spent_seconds,
        spent_bytes=arguments.spent_bytes,
        seeds=MEASUREMENT_SEEDS,
    )
    return _save_plan(plan, arguments.output)


def _plan_match(arguments) -> dict[str, object]:
    bot = read_bot(arguments.bot)
    measured = plan_from_document(
        read_json_document(Path(arguments.measurement_plan)), bot
    )
    stage = read_stage(
        arguments.measurement,
        measured,
        receipt_sha256=arguments.measurement_receipt,
    )
    ledger = seed_registry.load_ledger(arguments.ledger)
    record = seed_registry.find_allocation(ledger, arguments.allocation)
    plan = StagePlan(
        run_kind=MATCH,
        owner_issue=arguments.owner_issue,
        teacher=bot,
        environment=measured.environment,
        process_bytes=measured.process_bytes,
        spent_seconds=arguments.spent_seconds,
        spent_bytes=arguments.spent_bytes,
        seeds=seed_registry.seeds_from_membership(record["seed_membership"]),
        allocation=seed_registry.allocation_binding(ledger, arguments.allocation),
        evidence=measurement_evidence(measured, stage),
    )
    return _save_plan(plan, arguments.output)


def _result(stage) -> dict[str, object]:
    summary = stage.summary
    return {
        "fast_enough": summary["fast_enough"],
        "receipt_sha256": stage.receipt_sha256,
        "run_id": stage.run_id,
        "teacher": summary["teacher"],
        "timing": stage.timing,
        "verdict": summary.get("verdict"),
    }


def _terminate(*_arguments) -> None:
    """OSの時間切れや停止の依頼でも、botを片付けてから終わる。片付けは2度目の依頼で中断しない。"""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.exit("terminated")


def _run(arguments) -> dict[str, object]:
    plan = plan_from_document(
        read_json_document(Path(arguments.plan)), read_bot(arguments.bot)
    )
    ledger = seed_registry.load_ledger(arguments.ledger) if arguments.ledger else None
    signal.signal(signal.SIGTERM, _terminate)
    return _result(
        run_stage(arguments.output, plan, wheel_path=arguments.wheel, ledger=ledger)
    )


def _verify(arguments) -> dict[str, object]:
    plan = plan_from_document(
        read_json_document(Path(arguments.plan)), read_bot(arguments.bot)
    )
    return _result(read_stage(arguments.stage, plan, receipt_sha256=arguments.receipt))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m lisjong_arena.miai_teacher")
    commands = parser.add_subparsers(required=True)

    def command(name, action, *names, numbers=(), optional=()):
        added = commands.add_parser(name)
        added.set_defaults(action=action)
        for item in names:
            added.add_argument(f"--{item}", required=item not in optional)
        for item in numbers:
            added.add_argument(f"--{item}", required=True, type=int)

    spent = ("spent-seconds", "spent-bytes")
    command(
        "plan-measurement",
        _plan_measurement,
        *("bot", "wheel", "owner-issue", "output"),
        numbers=("process-mebibytes", *spent),
    )
    command(
        "plan-match",
        _plan_match,
        *("bot", "measurement-plan", "measurement", "measurement-receipt"),
        *("ledger", "allocation", "owner-issue", "output"),
        numbers=spent,
    )
    command(
        "run",
        _run,
        *("bot", "plan", "wheel", "ledger", "output"),
        optional=("ledger",),
    )
    command("verify", _verify, "bot", "plan", "receipt", "stage")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    document = arguments.action(arguments)
    print(json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
