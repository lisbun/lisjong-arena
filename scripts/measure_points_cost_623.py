"""Approved local #623 calibration only. Run using the systemd unit in the run sheet."""

import argparse
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from calibration_623_costs import project
from measure_live_draw_capture_cost_600 import tree_bytes

CPU_LIMIT = 10800
WALL_LIMIT = 14400
GIB = 1024**3
RESERVE = 60
SEEDS = (591000, 591001)
REPO = Path(__file__).resolve().parents[1]


class Budget(Exception):
    pass


def schedule():
    yield ("environment", 0, "")
    for seed, arms in zip(
        SEEDS, (("normal", "capture"), ("capture", "normal")), strict=True
    ):
        for arm in arms:
            yield ("real", seed, arm)
            yield ("verify-real", seed, arm)
        yield ("compare", seed, "")
    for n in (6, 24, 240):
        yield ("setup", n, "")
        if n > 6:
            yield ("make-train", n, "")
            yield ("freeze", n, "")
        for op in ("make-eval", "shape", "analyze", "verify"):
            yield (op, n, "")
    yield ("recover", 0, "")


def stage_key(stage):
    return "-".join(map(str, stage))


def estimate(stage, history):
    """Admission estimate in seconds, per CPU/wall budget. Never extend the limits."""
    op, n, arm = stage
    if op == "real":
        return max(
            [420] + [1.25 * r["wall"] for r in history if r["stage"][0] == "real"]
        )
    if op == "verify-real":
        return 60
    if n == 240 and op in (
        "make-eval",
        "make-train",
        "freeze",
        "shape",
        "analyze",
        "verify",
    ):
        prev = next(r for r in history if r["stage"] == (op, 24, arm))
        return max(60, 12.5 * max(prev["wall"], prev["cpu"])) + (
            900 if op in ("analyze", "verify") else 0
        )
    return 60


def cgroup():
    rows = Path("/proc/self/cgroup").read_text().splitlines()
    relative = next(row[3:] for row in rows if row.startswith("0::/"))
    if not re.fullmatch(r"(.*/)?arena-623-calibration\.service", relative):
        raise ValueError("use the dedicated #623 transient service")
    group = Path("/sys/fs/cgroup") / relative.lstrip("/")

    def setting(key):
        return (group / key).read_text().strip()

    quota, period = map(int, setting("cpu.max").split())
    if (
        int(setting("memory.max")) != 8 * GIB
        or int(setting("memory.swap.max")) != 0
        or quota <= 0
        or quota > period
    ):
        raise ValueError("cgroup limits differ from the run sheet")
    return group


def require_disk(output):
    # Sampled directory size alone cannot cap writes between watchdog polls.
    fs = subprocess.check_output(
        ["findmnt", "-n", "--target", str(output), "-o", "FSTYPE"], text=True
    ).strip()
    usage = shutil.disk_usage(output)
    if fs not in ("xfs", "ext4") or usage.total > 4 * GIB or usage.free < 2 * GIB:
        raise Budget(
            "dedicated ext4/xfs volume <=4 GiB with >=2 GiB available required"
        )


def counters(path):
    return {
        key: int(value)
        for key, value in (s.split() for s in path.read_text().splitlines())
    }


def snapshot(group, output, started):
    return dict(
        cpu=counters(group / "cpu.stat")["usage_usec"] / 1e6,
        wall=time.monotonic() - started,
        memory=int((group / "memory.peak").read_text()),
        swap=int((group / "memory.swap.current").read_text()),
        disk=tree_bytes(output),
        events=counters(group / "memory.events"),
    )


def guard(now, projected=0):
    if (
        now["memory"] >= 6 * GIB
        or now["swap"]
        or now["disk"] >= 4 * GIB
        or any(now["events"][k] for k in ("max", "oom", "oom_kill"))
    ):
        raise RuntimeError("resource limit")
    if now["cpu"] >= CPU_LIMIT - 5 or now["wall"] >= WALL_LIMIT - 5:
        raise RuntimeError("time limit")
    if projected and (
        now["cpu"] + projected + RESERVE >= CPU_LIMIT
        or now["wall"] + projected + RESERVE >= WALL_LIMIT
    ):
        raise Budget("insufficient remaining budget")


def child(pipe, root, stage, head, wheel, receipts):
    # Raw data and exception text must not reach output, stderr or the journal.
    try:
        import resource

        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
        from calibration_623_stages import execute

        if stage[0] == "recover":
            shutil.rmtree(root)
            result, timings, calls = {"raw_removed": not root.exists()}, {}, 0
        else:
            result, timings, calls = execute(root, stage, head, wheel, receipts)
        pipe.send(
            (
                True,
                result,
                timings,
                calls,
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            )
        )
    except BaseException as exc:
        pipe.send((False, type(exc).__name__))
    finally:
        pipe.close()


def save(output, report):
    target = output / "report.json"
    temp = output / "report.tmp"
    temp.write_text(
        json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    temp.replace(target)


def run(output, head, wheel, approval):
    started = time.monotonic()
    os.umask(0o077)
    group = cgroup()
    if (
        output == REPO
        or REPO in output.parents
        or not output.parent.is_dir()
        or output.parent.stat().st_mode & 0o077
    ):
        raise ValueError(
            "supply a new path under a private directory outside the repository"
        )
    output.mkdir(mode=0o700)
    root = output / "private"
    root.mkdir(mode=0o700)
    os.environ["TMPDIR"] = str(root)
    report = dict(
        status="STOP/INVALID",
        owner="lisbun/lisjong-arena#623",
        head=head,
        approval=approval,
        stages=[],
        disk_peak_sampled=0,
        stop="incomplete",
        limits=dict(
            cpu=CPU_LIMIT,
            wall=WALL_LIMIT,
            soft_memory=6 * GIB,
            hard_memory=8 * GIB,
            disk=4 * GIB,
            aws_usd=0,
        ),
    )
    receipts = {}
    costs = None
    # Fresh interpreters keep native workload and cache state local to each stage.
    context = multiprocessing.get_context("spawn")

    def sample():
        now = snapshot(group, output, started)
        report["last_sample"] = now
        report["disk_peak_sampled"] = max(report["disk_peak_sampled"], now["disk"])
        return now

    try:
        if subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO, text=True
        ).strip() != head or subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=REPO
        ):
            raise ValueError("reviewed clean checkout required")
        require_disk(output)
        thread_vars = (
            "OMP_NUM_THREADS",
            "MKL_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "RAYON_NUM_THREADS",
        )
        if (
            any(os.environ.get(key) != "1" for key in thread_vars)
            or os.environ.get("PYTHONHASHSEED") != "0"
            or os.environ.get("LISJONG_SHANTEN_BACKEND") != "rust"
        ):
            raise ValueError("use the locked single-worker environment")
        for stage in schedule():
            report["active"] = stage
            save(output, report)
            before = sample()
            guard(before, estimate(stage, report["stages"]))
            recv, send = context.Pipe(duplex=False)
            proc = context.Process(
                target=child, args=(send, root, stage, head, wheel, receipts)
            )
            proc.start()
            send.close()
            try:
                last_checkpoint = time.monotonic()
                while not recv.poll(1):
                    guard(sample())
                    if time.monotonic() - last_checkpoint >= 30:
                        save(output, report)
                        last_checkpoint = time.monotonic()
                    if not proc.is_alive() and not recv.poll():
                        raise RuntimeError("worker exited")
                packet = recv.recv()
                proc.join(3)
                if proc.exitcode != 0 or not packet[0]:
                    raise RuntimeError(
                        "stage failed: "
                        + str(packet[1] if not packet[0] else proc.exitcode)
                    )
            finally:
                if proc.is_alive():
                    proc.kill()
                    proc.join()
                recv.close()
            after = sample()
            guard(after)
            _, result, timings, calls, peak = packet
            receipts[stage_key(stage)] = result
            cpu = after["cpu"] - before["cpu"]
            residual = cpu - sum(v["cpu"] for v in timings.values())
            if residual < -0.1:
                raise RuntimeError("CPU ledger inconsistent")
            report["stages"].append(
                dict(
                    stage=stage,
                    cpu=cpu,
                    wall=after["wall"] - before["wall"],
                    rss_peak_kib=peak,
                    exclusive=timings,
                    unattributed_cpu=residual,
                    native_core_calls=calls,
                    result=result,
                )
            )
        costs = project(report["stages"])
    except Budget as exc:
        report.update(
            status="NOT-STARTED-BUDGET"
            if not report["stages"]
            else "INCONCLUSIVE-BUDGET",
            stop=str(exc),
        )
    except (Exception, KeyboardInterrupt) as exc:
        report["stop"] = (
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        )
    finally:
        report["raw_retained"] = root.exists()
        save(output, report)
        try:
            final = sample()
            guard(final)
            report["total_cpu_seconds"] = final["cpu"]
            report["outside_stages_cpu_seconds"] = final["cpu"] - sum(
                r["cpu"] for r in report["stages"]
            )
            if costs is not None:
                report.update(
                    status="COMPLETED", stop=None, active=None, conditional_costs=costs
                )
        except Exception as exc:
            report.update(status="STOP/INVALID", stop=type(exc).__name__)
        save(output, report)
    return report["status"] == "COMPLETED"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-head", required=True)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    a = parser.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", a.approved_head) or not re.fullmatch(
        r"https://github\.com/lisbun/lisjong-arena/issues/623#issuecomment-[0-9]+",
        a.approval,
    ):
        parser.error(
            "expected the reviewed commit and the #623 execution-approval record"
        )
    signal.signal(signal.SIGTERM, lambda *args: sys.exit(1))
    return (
        0
        if run(a.output.resolve(), a.approved_head, a.wheel.resolve(), a.approval)
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
