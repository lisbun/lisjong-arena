"""HB0 runner: `preflight`（原本を開かない）と、1回限りの`run`。

```text
python -m lisjong_arena.riichilab_hb0_feasibility preflight \
    --source-dir <Pilot dir> --stage hb0.2
python -m lisjong_arena.riichilab_hb0_feasibility run \
    --source-dir <Pilot dir> --stage hb0.2 --run-byte-limit <bytes> --output <file>
```

`run`は出力先が既にあれば何も読まずに止まる（no-clobber。1回限りのlatchの一部）。
STOPでも科学的な集計値（`results`）は出さないが、監査用の`audit`は出す（R4）。
`audit`は、完了卓の独立列挙による分母、STOPした卓の位置・段階と（列挙できて
いれば）その列挙分母、どこからunknownかを記録する。全体の率やGO判定には使わない。
出力は同じdirectoryの一時fileへ書いてからhard linkで公開し、既存fileを上書き
しない。stdoutには判定と出力のSHA-256だけを出し、pathやUUIDは出さない。
CPU・memory・実時間・diskの外側の監督は、実行票で固定した仕組みが担う。
"""

import argparse
import json
import os
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path

from lisjong.policy_contract.seat import Seat

from lisjong_arena.riichilab_downstream_qualification.replay import replay_game
from lisjong_arena.riichilab_hb0_feasibility.aggregate import Hb0Aggregate
from lisjong_arena.riichilab_hb0_feasibility.enumerator import (
    Enumeration,
    enumerate_decisions,
)
from lisjong_arena.riichilab_hb0_feasibility.guards import (
    GAME_BYTE_CAP,
    RUN_BYTE_CEILING,
    ByteBudget,
    Hb0Stop,
    require,
    require_plain_directory,
)
from lisjong_arena.riichilab_hb0_feasibility.manifest import (
    EXPECTED,
    HB0_ORDER_SALT,
    MANIFEST_BYTE_CAP,
    SCHEMA,
    Stage,
    load_selection,
    stat_selected_raw,
)
from lisjong_arena.riichilab_hb0_feasibility.raw_reader import (
    COMPRESSION_RATIO_CAP,
    read_game,
)

OUTPUT_SCHEMA = "lisjong-arena-647-hb0-feasibility/1"
OUTPUT_BYTE_CAP = 64 * 1024 * 1024
PREFLIGHT_BYTE_LIMIT = 2 * MANIFEST_BYTE_CAP
_WARNING_FRACTION = 0.8


def _identity() -> dict[str, object]:
    return {
        "compression_ratio_cap": COMPRESSION_RATIO_CAP,
        "game_byte_cap": GAME_BYTE_CAP,
        "manifest_schema": SCHEMA,
        "manifest_sha256": EXPECTED.manifest_sha256,
        "order_salt": HB0_ORDER_SALT.decode(),
        "run_byte_ceiling": RUN_BYTE_CEILING,
    }


def _bytes_section(budget: ByteBudget) -> dict[str, object]:
    warnings = []
    if budget.run_used > _WARNING_FRACTION * budget.run_limit:
        warnings.append("run_bytes_over_80_percent")
    if budget.peak_game_used > _WARNING_FRACTION * GAME_BYTE_CAP:
        warnings.append("game_bytes_over_80_percent")
    return {
        "max_game_charged": budget.peak_game_used,
        "run_charged": budget.run_used,
        "run_limit": budget.run_limit,
        "upper_bound_charged": budget.upper_bound_charged,
        "warnings": warnings,
    }


_AUDIT_USE = "audit_only_not_for_rates_or_go"
_ENUMERATED_PHASES = frozenset({"replay", "check"})


class _EnumeratedDenominators:
    """独立列挙器で数えた分母（R、D、O=3D、観測席別）の合計。"""

    def __init__(self) -> None:
        self.games = 0
        self.rounds = 0
        self.decisions_by_observer: Counter[str] = Counter()

    def add(self, enumeration: Enumeration) -> None:
        self.games += 1
        self.rounds += enumeration.rounds
        for decision in enumeration.decisions:
            self.decisions_by_observer[str(decision.actor)] += 1

    @property
    def decisions(self) -> int:
        return sum(self.decisions_by_observer.values())

    def to_value(self) -> dict[str, object]:
        observers = [str(seat) for seat in range(4)]
        return {
            "games": self.games,
            "rounds": self.rounds,
            "decisions": self.decisions,
            "opponent_rows": 3 * self.decisions,
            "decisions_by_observer_seat": {
                seat: self.decisions_by_observer[seat] for seat in observers
            },
        }


def run_stage(source_dir: Path, stage: Stage, run_byte_limit: int) -> dict[str, object]:
    """stageの対象卓を処理し、出力documentを返す。STOPでも例外を外へ出さない。"""
    budget = ByteBudget(run_byte_limit)
    planned: int | None = None
    started = 0
    completed = 0
    phase = "manifest"
    selection_value: dict[str, object] | None = None
    completed_tally = _EnumeratedDenominators()
    stopped_enumeration: Enumeration | None = None
    document: dict[str, object] = {
        "schema": OUTPUT_SCHEMA,
        "stage": stage.value,
        "identity": _identity(),
    }
    try:
        selection = load_selection(source_dir, stage, budget)
        selection_value = selection.to_value()
        planned = len(selection.games)
        aggregate = Hb0Aggregate()
        for game in selection.games:
            started += 1
            stopped_enumeration = None
            phase = "read"
            budget.begin_game()
            records = read_game(source_dir, game, budget)
            phase = "enumerate"
            enumeration = enumerate_decisions(records.events)
            stopped_enumeration = enumeration
            phase = "replay"
            replay = replay_game(
                records.events,
                game_id=game.game_id,
                target_seats={Seat(seat): game.seat_bots[seat] for seat in range(4)},
                record_anchors=True,
                include_wait_mechanisms=True,
                include_red_five_counts=True,
            )
            phase = "check"
            aggregate.add_game(game, records, enumeration, replay)
            budget.end_game()
            completed_tally.add(enumeration)
            completed += 1
        phase = "finish"
        require(completed == planned, "run_incomplete")
        results = aggregate.to_value()
        denominators = results["denominators"]
        assert isinstance(denominators, dict)
        require(
            denominators["decisions"] == completed_tally.decisions
            and denominators["rounds"] == completed_tally.rounds,
            "audit_denominator_mismatch",
        )
        document.update(
            verdict="COMPLETED",
            stop_reason=None,
            selection=selection_value,
            results=results,
        )
    except Hb0Stop as stop:
        document.update(verdict="STOP", stop_reason=stop.reason)
    except Exception as error:  # 型名だけを出し、値を含み得るmessageは出さない
        document.update(
            verdict="STOP", stop_reason=f"unexpected_error:{type(error).__name__}"
        )
    document["progress"] = {
        "planned_games": planned,
        "started_games": started,
        "completed_games": completed,
        "not_started_games": None if planned is None else planned - started,
    }
    stopped = document["verdict"] == "STOP"
    document["audit"] = _audit_section(
        selection_value=selection_value,
        completed_tally=completed_tally,
        stop_phase=phase if stopped else None,
        game_in_progress=stopped and started > completed,
        stopped_position=started,
        stopped_enumeration=stopped_enumeration,
        planned=planned,
        started=started,
    )
    document["bytes"] = _bytes_section(budget)
    return document


def _audit_section(
    *,
    selection_value: dict[str, object] | None,
    completed_tally: _EnumeratedDenominators,
    stop_phase: str | None,
    game_in_progress: bool,
    stopped_position: int,
    stopped_enumeration: Enumeration | None,
    planned: int | None,
    started: int,
) -> dict[str, object]:
    """監査用の分母（R4）。部分結果ではなく、全体の率やGO判定には使わない。

    STOPした卓は、列挙できた（replay・照合の段階で止まった）なら独立列挙の分母を
    「拒否された卓の既知の分母」として残し、列挙前（読込・展開・parse・列挙）で
    止まったならunknownとする（B1）。未開始の卓の分母は常にunknownである。
    `stop_phase`はmanifest / read / enumerate / replay / check / finishのどこで
    止まったか（完了ならNone）。
    """
    stopped_game: dict[str, object] | None = None
    if game_in_progress:
        enumerated = None
        if stop_phase in _ENUMERATED_PHASES and stopped_enumeration is not None:
            tally = _EnumeratedDenominators()
            tally.add(stopped_enumeration)
            enumerated = tally.to_value()
        stopped_game = {
            "position_in_plan": stopped_position,
            "denominators_known": enumerated is not None,
            "enumerated": enumerated,
        }
    return {
        "use": _AUDIT_USE,
        "stop_phase": stop_phase,
        "selection": selection_value,
        "completed_games": completed_tally.to_value(),
        "stopped_game": stopped_game,
        "unknown": {
            "selection_unknown": selection_value is None,
            "not_started_games": None if planned is None else planned - started,
            "stopped_game_denominators": (
                stopped_game is not None and not stopped_game["denominators_known"]
            ),
        },
    }


def preflight_stage(source_dir: Path, stage: Stage) -> dict[str, object]:
    """manifest gate・選定・原本のlstat（size）だけを行う。原本はopenしない。"""
    budget = ByteBudget(PREFLIGHT_BYTE_LIMIT)
    document: dict[str, object] = {
        "schema": OUTPUT_SCHEMA,
        "mode": "preflight",
        "stage": stage.value,
        "identity": _identity(),
    }
    try:
        selection = load_selection(source_dir, stage, budget)
        document.update(
            verdict="PREFLIGHT_PASS",
            stop_reason=None,
            selection=selection.to_value(),
            raw_stat=stat_selected_raw(source_dir, selection),
        )
    except Hb0Stop as stop:
        document.update(verdict="STOP", stop_reason=stop.reason)
    except Exception as error:  # 型名だけを出す
        document.update(
            verdict="STOP", stop_reason=f"unexpected_error:{type(error).__name__}"
        )
    document["bytes"] = _bytes_section(budget)
    return document


def encode_document(document: dict[str, object]) -> bytes:
    data = (
        json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("ascii")
    require(len(data) <= OUTPUT_BYTE_CAP, "output_over_cap")
    return data


def check_output_target(output: Path) -> None:
    """書込み前の確認: 絶対path、親がlinkでないdirectory、出力先が未作成。"""
    require(isinstance(output, Path) and output.is_absolute(), "path_not_absolute")
    require_plain_directory(output.parent)
    require(not os.path.lexists(output), "output_exists")
    require(not os.path.lexists(_partial_path(output)), "output_partial_exists")


def _partial_path(output: Path) -> Path:
    return output.with_name(f".{output.name}.partial")


def publish_no_clobber(output: Path, data: bytes) -> None:
    """一時fileへ書いてfsyncし、hard linkで公開する。既存fileは上書きしない。"""
    check_output_target(output)
    partial = _partial_path(output)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    descriptor = os.open(partial, flags, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.link(partial, output)
    finally:
        os.unlink(partial)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lisjong_arena.riichilab_hb0_feasibility"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preflight", "run"):
        command = commands.add_parser(name)
        command.add_argument("--source-dir", required=True, type=Path)
        command.add_argument(
            "--stage", required=True, choices=[stage.value for stage in Stage]
        )
    run = commands.choices["run"]
    run.add_argument("--run-byte-limit", required=True, type=int)
    run.add_argument("--output", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    stage = Stage(arguments.stage)
    if arguments.command == "preflight":
        document = preflight_stage(arguments.source_dir, stage)
        sys.stdout.write(encode_document(document).decode("ascii"))
        return 0 if document["verdict"] == "PREFLIGHT_PASS" else 2

    limit = arguments.run_byte_limit
    if not 0 < limit <= RUN_BYTE_CEILING:
        sys.stdout.write(
            encode_document(
                {"verdict": "STOP", "stop_reason": "run_byte_limit_invalid"}
            ).decode("ascii")
        )
        return 2
    try:
        check_output_target(arguments.output)
    except Hb0Stop as stop:
        sys.stdout.write(
            encode_document({"verdict": "STOP", "stop_reason": stop.reason}).decode(
                "ascii"
            )
        )
        return 2
    document = run_stage(arguments.source_dir, stage, limit)
    data = encode_document(document)
    publish_no_clobber(arguments.output, data)
    summary = {
        "output_sha256": sha256(data).hexdigest(),
        "stop_reason": document["stop_reason"],
        "verdict": document["verdict"],
    }
    sys.stdout.write(encode_document(summary).decode("ascii"))
    return 0 if document["verdict"] == "COMPLETED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
