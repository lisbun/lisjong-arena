"""paired producerの逐次書き出し（#605）のメモリ測定（段階A、追加の対局なし）。

```text
source  既存fixtureの1半荘（seed 598103 placement 0、A = ShantenPolicy / B = MinimalPolicy。
        test_draw_correctionのEVAL fixtureと同じ）を各workerの中で1回だけ実行する
合成    その半荘のCompletedMatch / CapturedHanchanを、planの(seed, placement)へ付け替えて
        1半荘ずつ返す（全件を事前にmaterializeしない）
method  new       逐次化したproduce_paired_split（staging検査・公開後検査を含む）
        old       231319eのproduce_paired_split（--old-src、一括書き出し・2回の全件読み戻し）
        read      newの出力をread_paired_splitで読む（consumerがmaterializeする費用）
        generate  合成の半荘を作って捨てるだけ（producerの費用から分ける基準）
N       6 / 24 / 96 / 360（各N・各methodをfresh processで実行）
```

- 合成fixtureでの測定であり、実対局の結果・科学的な結果ではない。join・κ・rは測らない
- 対局部分（`capture_live_draw_hanchan`）だけを差し替え、producerの入口から書き出し・検査まで通す。
  結果rowの射影は実際の`build_records`で行う（CompletedMatchのseedは元の半荘のものなので、
  射影後にrowの`seed`だけを付け替える）
- 各workerはsystemd user scope（`MemoryMax=4G`、`MemorySwapMax=0`、`RuntimeMaxSec`）で実行する。
  一時diskは2 GiB（5秒ごとに測り、超えたらscopeを止める）、全体のwall timeは60分。上限で
  止まった・失敗した条件は`NOT-ESTABLISHED`として記録し、再試行しない
- 出力はworkdir（0700）にだけ書き、終了時に削除する。報告JSONには数値だけを書く
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

SCHEMA = "arena-paired-producer-memory-605-v1"
SOURCE_SEED = 598103
SOURCE_PLACEMENT = 0
SYNTHETIC_SEED_BASE = 605_000_000
SIZES = (6, 24, 96, 360)
METHODS = ("new", "read", "old", "generate")
MEMORY_MAX = "4G"
DISK_LIMIT_BYTES = 2 * 1024**3
TOTAL_LIMIT_SECONDS = 3600
PER_RUN_LIMIT_SECONDS = 900
DISK_POLL_SECONDS = 5
REVISIONS = {"arena": "a" * 40, "engine": "e" * 40, "lisjong": "1" * 40}
ESTABLISHED = "ESTABLISHED"
NOT_ESTABLISHED = "NOT-ESTABLISHED"
NOT_RUN = "NOT-RUN"


def proc_status_kib(field: str) -> int:
    with open("/proc/self/status", encoding="ascii") as handle:
        for line in handle:
            if line.startswith(f"{field}:"):
                return int(line.split()[1])
    raise OSError(f"{field} is missing in /proc/self/status")


def tree_bytes(root: Path) -> int:
    total = 0
    for directory, _, files in os.walk(root):
        for name in files:
            with contextlib.suppress(FileNotFoundError):
                total += os.lstat(os.path.join(directory, name)).st_size
    return total


# ---------------------------------------------------------------------------
# worker（1 method × 1 N、fresh process）
# ---------------------------------------------------------------------------


def _participants():
    from lisjong.policies import MinimalPolicy, ShantenPolicy

    from lisjong_arena.draw_correction.participants import (
        KIND_CONSTRUCTOR,
        ParticipantSource,
    )

    def constructor(policy_class, identity):
        return {
            "artifacts": {},
            "factory": f"{policy_class.__module__}:{policy_class.__qualname__}",
            "kind": KIND_CONSTRUCTOR,
            "policy_identity": identity,
        }

    plan_values = {
        "candidate": constructor(ShantenPolicy, "shanten-policy@test"),
        "incumbent": constructor(MinimalPolicy, "minimal-policy@test"),
    }
    sources = {
        "candidate": ParticipantSource(ShantenPolicy),
        "incumbent": ParticipantSource(MinimalPolicy),
    }
    return plan_values, sources


def _synthetic_seeds(n: int) -> list[int]:
    if n % 6:
        raise ValueError("N must be a multiple of 6 placements")
    return [SYNTHETIC_SEED_BASE + index for index in range(n // 6)]


def _write_plan(path: Path, n: int):
    from lisjong_arena.draw_correction.plan import write_plan

    plan_values, _ = _participants()
    return write_plan(
        path,
        participants=plan_values,
        revisions=REVISIONS,
        minimum_blocks=2,
        train_seeds=[SYNTHETIC_SEED_BASE - 2, SYNTHETIC_SEED_BASE - 1],
        evaluation_seeds=_synthetic_seeds(n),
    )


def _play_source():
    from lisjong_engine.seat import Seat

    from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
        ROLE_CANDIDATE,
        placement_roles,
    )
    from lisjong_arena.lisjong_engine.live_draw_capture import (
        capture_live_draw_hanchan,
    )

    _, sources = _participants()
    roles = placement_roles(SOURCE_PLACEMENT)
    names = ["candidate" if r == ROLE_CANDIDATE else "incumbent" for r in roles]
    policies = {
        seat: sources[name].factory() for seat, name in zip(Seat, names, strict=True)
    }
    seats = []
    completed, captured = capture_live_draw_hanchan(
        policies,
        seed=SOURCE_SEED,
        placement=SOURCE_PLACEMENT,
        on_selector_call=seats.append,
    )
    return completed, captured, tuple(seats)


def _relabel(captured, seed: int, placement: int):
    rows = copy.deepcopy(list(captured.rows))
    for row in rows:
        row["identity"]["seed"] = seed
        row["identity"]["placement"] = placement
    return dataclasses.replace(
        captured, seed=seed, placement=placement, rows=tuple(rows)
    )


@contextlib.contextmanager
def _synthetic_hanchans(source):
    """producerの対局部分を合成の半荘に差し替える（射影は実際のbuild_records）。"""
    from lisjong_arena.draw_correction import paired_run
    from lisjong_arena.draw_correction import participants as participant_binding
    from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
        derive_round_seed,
    )

    completed, captured, seats = source
    real_build = paired_run.build_records

    def capture(policies, *, seed, placement, on_selector_call):
        for seat in seats:
            on_selector_call(seat)
        return completed, _relabel(captured, seed, placement)

    def build(captures, **kwargs):
        # 半荘ごとに元のseedで射影してから付け替える。旧producerは全件を1回で渡すので、
        # まとめて元のseedへ戻すと(seed, placement)が重複してK1に当たる
        rows = []
        for item in captures:
            (row,), _, _ = real_build(
                [dataclasses.replace(item, seed=SOURCE_SEED)], **kwargs
            )
            row["seed"] = item.seed
            for kyoku in row["kyokus"]:
                kyoku["round_seed"] = derive_round_seed(
                    item.seed, kyoku["round_ordinal"]
                )
            rows.append(row)
        return rows, None, None

    with (
        patch.object(paired_run, "capture_live_draw_hanchan", capture),
        patch.object(paired_run, "build_records", build),
        patch.object(
            participant_binding, "measure_environment", return_value=dict(REVISIONS)
        ),
    ):
        yield


def worker(method: str, n: int, workdir: Path) -> dict[str, object]:
    start = time.perf_counter()
    result: dict[str, object] = {"method": method, "n": n}
    if method == "read":
        from lisjong_arena.draw_correction.paired_run import read_paired_split
        from lisjong_arena.draw_correction.plan import read_plan

        plan = read_plan(workdir / "plan.json")
        result["baseline_hwm_kib"] = proc_status_kib("VmHWM")
        split = read_paired_split(workdir / "artifact", plan)
        result["rows"] = len(split.rows)
        result["capture_rows"] = len(split.capture.records)
        result["hwm_kib"] = proc_status_kib("VmHWM")
        result["rss_kib"] = proc_status_kib("VmRSS")
        del split
    else:
        from lisjong_arena.draw_correction import paired_run
        from lisjong_arena.draw_correction.plan import EVAL

        source = _play_source()
        result["baseline_hwm_kib"] = proc_status_kib("VmHWM")
        result["baseline_rss_kib"] = proc_status_kib("VmRSS")
        plan = _write_plan(workdir / "plan.json", n)
        _, sources = _participants()
        with _synthetic_hanchans(source):
            if method == "generate":
                for seed in plan.seeds(EVAL):
                    for placement in range(6):
                        completed, captured = paired_run.capture_live_draw_hanchan(
                            None,
                            seed=seed,
                            placement=placement,
                            on_selector_call=lambda seat: None,
                        )
                        del completed, captured
                result["rows"] = n
            else:
                produced = paired_run.produce_paired_split(
                    workdir / "artifact",
                    plan,
                    EVAL,
                    participants=sources,
                    access="synthetic measurement (#605); deleted after the run",
                    retention="deleted when the measurement ends",
                )
                if method == "new":
                    result["receipt_hanchans"] = produced.hanchans
                    result["capture_rows"] = produced.capture_rows
                else:
                    result["capture_rows"] = len(produced.capture.records)
                del produced
                result["stored_bytes"] = tree_bytes(workdir / "artifact")
        result["hwm_kib"] = proc_status_kib("VmHWM")
        result["rss_kib"] = proc_status_kib("VmRSS")
    result["wall_seconds"] = time.perf_counter() - start
    result["paired_run"] = sys.modules[
        "lisjong_arena.draw_correction.paired_run"
    ].__file__
    return result


# ---------------------------------------------------------------------------
# driver
# ---------------------------------------------------------------------------


class DiskWatch:
    """一時diskをsampledで測り、上限を超えたらscopeを止める。"""

    def __init__(self, root: Path, unit: str) -> None:
        self.root = root
        self.unit = unit
        self.peak = 0
        self.tripped = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()
        self._sample()

    def _sample(self) -> None:
        size = tree_bytes(self.root)
        self.peak = max(self.peak, size)
        if size > DISK_LIMIT_BYTES and not self.tripped:
            self.tripped = True
            subprocess.run(
                ["systemctl", "--user", "stop", f"{self.unit}.scope"], check=False
            )

    def _run(self) -> None:
        while not self._stop.wait(DISK_POLL_SECONDS):
            self._sample()


def run_one(
    method: str, n: int, workdir: Path, old_src: Path, deadline: float, index: int
):
    remaining = int(deadline - time.monotonic())
    if remaining <= 0:
        return {"method": method, "n": n, "status": NOT_RUN, "reason": "total limit"}
    limit = min(PER_RUN_LIMIT_SECONDS, remaining)
    unit = f"arena-605-stage-a-{os.getpid()}-{index}"
    environment = dict(os.environ)
    if method == "old":
        environment["PYTHONPATH"] = str(old_src)
    else:
        environment.pop("PYTHONPATH", None)
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    command = [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        f"--unit={unit}",
        "-p",
        f"MemoryMax={MEMORY_MAX}",
        "-p",
        "MemorySwapMax=0",
        "-p",
        f"RuntimeMaxSec={limit}",
        sys.executable,
        str(Path(__file__).resolve()),
        "worker",
        "--method",
        method,
        "--n",
        str(n),
        "--workdir",
        str(workdir),
    ]
    started = time.monotonic()
    with DiskWatch(workdir, unit) as disk:
        completed = subprocess.run(
            command, env=environment, capture_output=True, text=True, check=False
        )
    record: dict[str, object] = {
        "method": method,
        "n": n,
        "returncode": completed.returncode,
        "elapsed_seconds": time.monotonic() - started,
        "disk_peak_bytes": disk.peak,
        "runtime_limit_seconds": limit,
    }
    lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    if completed.returncode == 0 and lines and not disk.tripped:
        record.update(json.loads(lines[-1]))
        record["status"] = ESTABLISHED
    else:
        record["status"] = NOT_ESTABLISHED
        record["reason"] = (
            "disk limit" if disk.tripped else f"exit {completed.returncode}"
        )
        record["stderr_tail"] = completed.stderr.strip().splitlines()[-1:]
    return record


def drive(output: Path, old_src: Path, sizes, methods) -> dict[str, object]:
    if output.exists():
        raise FileExistsError(f"output already exists: {output}")
    if not (old_src / "lisjong_arena" / "draw_correction" / "paired_run.py").exists():
        raise FileNotFoundError(f"old source tree is missing: {old_src}")
    deadline = time.monotonic() + TOTAL_LIMIT_SECONDS
    report: dict[str, object] = {
        "schema": SCHEMA,
        "kind": "synthetic fixture measurement; not a game result",
        "limits": {
            "memory_max": MEMORY_MAX,
            "swap_max": 0,
            "disk_bytes": DISK_LIMIT_BYTES,
            "total_seconds": TOTAL_LIMIT_SECONDS,
            "per_run_seconds": PER_RUN_LIMIT_SECONDS,
        },
        "source": {"seed": SOURCE_SEED, "placement": SOURCE_PLACEMENT},
        "runs": [],
    }
    root = Path(tempfile.mkdtemp(prefix="arena-605-stage-a-"))
    os.chmod(root, 0o700)
    report["temp_directory_mode"] = oct(os.stat(root).st_mode & 0o777)
    started = time.monotonic()
    index = 0
    try:
        for n in sizes:
            workdir = root / f"n{n}"
            for method in methods:
                if method == "read" and not (workdir / "artifact").exists():
                    report["runs"].append(
                        {
                            "method": method,
                            "n": n,
                            "status": NOT_RUN,
                            "reason": "no artifact",
                        }
                    )
                    continue
                if method != "read" and workdir.exists():
                    shutil.rmtree(workdir)
                workdir.mkdir(mode=0o700, exist_ok=True)
                index += 1
                record = run_one(method, n, workdir, old_src, deadline, index)
                report["runs"].append(record)
                print(json.dumps(record, sort_keys=True), flush=True)
                if method != "new":
                    shutil.rmtree(workdir, ignore_errors=True)
            shutil.rmtree(workdir, ignore_errors=True)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        report["cleanup"] = {"removed": not root.exists()}
        report["total_wall_seconds"] = time.monotonic() - started
        output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        os.chmod(output, 0o600)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("worker")
    w.add_argument("--method", choices=METHODS, required=True)
    w.add_argument("--n", type=int, required=True)
    w.add_argument("--workdir", type=Path, required=True)
    d = sub.add_parser("drive")
    d.add_argument("--output", type=Path, required=True)
    d.add_argument("--old-src", type=Path, required=True)
    d.add_argument("--sizes", type=int, nargs="+", default=list(SIZES))
    d.add_argument("--methods", nargs="+", choices=METHODS, default=list(METHODS))
    args = parser.parse_args(argv)
    if args.command == "worker":
        print(json.dumps(worker(args.method, args.n, args.workdir), sort_keys=True))
        return 0
    report = drive(args.output, args.old_src, args.sizes, args.methods)
    return 0 if all(run["status"] == ESTABLISHED for run in report["runs"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
