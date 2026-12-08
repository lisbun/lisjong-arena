"""#625 pilot controller. Only the parent releases stages; never resume partial runs."""

import argparse
import ctypes
import json
import math
import multiprocessing
import os
import re
import signal
import tempfile
from pathlib import Path

from pilot_625_guard import (
    CPU_LIMIT,
    CPU_RESERVE,
    TARGET,
    WALL_LIMIT,
    WALL_RESERVE,
    boot,
    check_game,
    check_heartbeat,
    elapsed,
    group_for,
    pinned_lock,
    put,
    require,
    require_disk,
    sample,
    stamp,
    watchdog,
)
from pilot_625_science import check_allocations, plan_fields, stage

STAGES = (
    "identity",
    "TRAIN",
    "check-TRAIN",
    "freeze",
    "refit",
    "EVAL",
    "check-EVAL",
    "analyze",
    "verify",
)


def worker(function, name, lock, receipts, path):
    # One fresh POSIX process group per stage, including native calls and descendants.
    os.setsid()
    try:
        put(path, function(name, lock, receipts))
    except Exception as error:
        # Exceptions from validation may quote raw input. Keep the reason private.
        put(path.with_suffix(".error"), {"type": type(error).__name__, "stage": name})
        raise SystemExit(2) from None


def supervised(function, name, lock, receipts, tmp, tick):
    path = tmp / name
    p = multiprocessing.get_context("fork").Process(
        target=worker, args=(function, name, lock, receipts, path)
    )
    p.start()
    try:
        while p.is_alive():
            tick()
            p.join(0.25)
        tick()
        require(p.exitcode == 0, f"{name} failed (rc={p.exitcode})")
        return json.loads(path.read_bytes())
    finally:
        # Kill surviving descendants even if their direct parent already exited.
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if p.is_alive():
            p.kill()
        p.join()
        p.close()


def execute(lock, evidence, tick, stage_budget, function=stage, meter=None):
    receipts = {}
    with tempfile.TemporaryDirectory(dir=evidence) as temp:
        for name in STAGES:
            stage_budget(name)
            tick()
            start = stamp()
            before = meter() if meter else None
            result = supervised(function, name, lock, receipts, Path(temp), tick)
            if name == "verify":
                require(result == receipts["analyze"], "independent summary mismatch")
            # Parent-held receipts live outside raw; children receive a copy. Never
            # accept an expected SHA read back from the candidate artifact.
            put(
                evidence / (name + ".json"),
                {
                    "start": start,
                    "end": stamp(),
                    "resources_before": before,
                    "resources_after": meter() if meter else None,
                    "receipt": result,
                },
            )
            receipts[name] = result
            if name == "refit":
                from fractions import Fraction

                if Fraction(result["kappa"]) == 0:
                    return "NO-GO-KAPPA-ZERO"
    return "VERIFIED-PENDING-COST-AND-CLEANUP"


def authorize(lock, *, probe_only=False):
    if probe_only:
        require(lock["kind"] == "no-game-probe", "expected no-game lock")
    else:
        require(
            lock["kind"] == "pilot-625-v1"
            and re.fullmatch(
                r"https://github\.com/lisbun/lisjong-arena/issues/625#issuecomment-[0-9]+",
                lock["execution_approval"],
            ),
            "explicit future execution approval record required",
        )
    # Provenance of that approval is a human check, not inferred from a URL.
    require(lock["raw"] != lock["evidence"], "evidence must be outside raw")
    raw, evidence = (
        Path(lock[key]).resolve(strict=True) for key in ("raw", "evidence")
    )
    require(
        raw != evidence
        and not raw.is_relative_to(evidence)
        and not evidence.is_relative_to(raw)
        and all(p.stat().st_mode & 0o077 == 0 for p in (raw, evidence)),
        "private separate working and evidence directories required",
    )
    require(not any(raw.iterdir()), "fresh, empty raw directory required")
    if probe_only:
        require_disk(raw)
        return raw, evidence
    require(set(lock["stage_estimates"]) == set(STAGES), "missing stage estimates")
    for values in lock["stage_estimates"].values():
        require(
            len(values) == 2
            and all(
                type(x) in (int, float) and math.isfinite(x) and x > 0 for x in values
            ),
            "invalid CPU/wall estimate",
        )
    require_disk(raw)
    return raw, evidence


def run(lock, *, probe_only=False):
    group = group_for(TARGET)
    raw, evidence = authorize(lock, probe_only=probe_only)
    require(not (evidence / "finished").exists(), "existing completion")
    put(evidence / "attempt.json", stamp())
    put(evidence / "game-clock", None)
    last_pulse = -1e9

    def resources():
        return sample(group, raw, lock["origin"], lock["prior_cpu_seconds"])

    def tick():
        nonlocal last_pulse
        check_heartbeat(evidence / "watch-pulse", 5)
        check_game(evidence / "game-clock")
        if boot() - last_pulse >= 0.8:
            resources()
            put(evidence / "main-pulse", boot(), replace=True)
            last_pulse = boot()

    def stage_budget(name):
        values = resources()
        # Do not consume TRAIN seeds when the known full path cannot fit.
        remaining = STAGES[STAGES.index(name) :]
        cpu = sum(lock["stage_estimates"][step][0] for step in remaining)
        wall = sum(lock["stage_estimates"][step][1] for step in remaining)
        require(
            values["cpu"] + cpu < CPU_LIMIT - CPU_RESERVE
            and values["wall"] + wall < WALL_LIMIT - WALL_RESERVE,
            "stage budget: " + name,
        )

    try:
        if probe_only:
            tick()
            probe()
            tick()
            status = "HOST-PROBE-PASS"
        else:
            status = execute(lock, evidence, tick, stage_budget, meter=resources)
        put(
            evidence / "finished",
            {"status": status, "resources": resources(), "end": stamp()},
        )
    except BaseException:
        put(evidence / "stopped", {"status": "STOP / inspect validity", "at": stamp()})
        raise


def dummy_hang(name, lock, receipts):
    put(Path(lock["evidence"]) / "game-clock", boot(), replace=True)
    # PyDLL retains the GIL just like an uninterruptible Python-level native call.
    ctypes.PyDLL(None).sleep(60)


def probe():
    # Isolated, shortened deadline. The real command has no timeout override.
    from unittest.mock import patch

    with (
        tempfile.TemporaryDirectory() as temp,
        patch("pilot_625_guard.GAME_SECONDS", 0.4),
    ):
        evidence = Path(temp)
        start = boot()
        put(evidence / "game-clock", None)
        try:
            supervised(
                dummy_hang,
                "native-hang",
                {"evidence": temp},
                {},
                evidence,
                lambda: check_game(evidence / "game-clock"),
            )
        except ValueError as error:
            require(str(error) == "hanchan deadline", "unexpected probe failure")
            print(f"PASS native-hang stopped after {boot() - start:.2f}s")
            return
        raise ValueError("dummy hang escaped supervision")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe")
    sub.add_parser("origin")
    for cmd in ("make-plan", "run", "watch", "host-probe", "remaining"):
        p = sub.add_parser(cmd)
        p.add_argument("lock", type=Path)
        p.add_argument("lock_sha256")
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "probe":
        return probe()
    if args.command == "origin":
        print(json.dumps(stamp(), sort_keys=True))
        return
    lock = pinned_lock(args.lock, args.lock_sha256)
    if args.command == "remaining":
        remain = int(WALL_LIMIT - WALL_RESERVE - elapsed(lock["origin"]))
        require(remain > 0, "wall budget exhausted")
        print(remain)
        return
    if args.command == "watch":
        return watchdog(lock)
    if args.command == "make-plan":
        from lisjong_arena.draw_correction.plan import write_plan

        check_allocations(lock)
        print(write_plan(Path(lock["plan"]), **plan_fields(lock)).sha256)
        return
    run(lock, probe_only=args.command == "host-probe")


if __name__ == "__main__":
    main()
