"""Linux resource envelope for #625. No game imports; also used by no-game probes."""

import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

GIB = 1 << 30
CPU_LIMIT = 41616
WALL_LIMIT = 54583
CPU_RESERVE = 900
WALL_RESERVE = 1800
GAME_SECONDS = 900
TARGET = "pilot625-run.service"
WATCH = "pilot625-watch.service"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def boot():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def put(path, obj, *, replace=False):
    data = json.dumps(obj, sort_keys=True, allow_nan=False) + "\n"
    path = Path(path)
    if replace:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(data, encoding="utf-8")
        temporary.replace(path)
    else:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())


def stamp():
    return {
        "utc": time.time(),
        "boot": boot(),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }


def elapsed(origin):
    now = stamp()
    wall, uptime = now["utc"] - origin["utc"], now["boot"] - origin["boot"]
    require(
        now["boot_id"] == origin["boot_id"]
        and min(wall, uptime) >= 0
        and abs(wall - uptime) <= 5,
        "clock drift, reboot or invalid origin",
    )
    return max(wall, uptime)


def group_for(unit):
    rel = Path("/proc/self/cgroup").read_text().strip().removeprefix("0::/")
    group = Path("/sys/fs/cgroup") / rel
    require(
        group.name == unit and group.parent.name == "pilot625.slice",
        "wrong systemd unit/slice",
    )
    return group.parent


def counters(path):
    return {
        k: int(v) for k, v in (line.split() for line in path.read_text().splitlines())
    }


def sample(group, raw, origin, cpu_before):
    quota, period = (group / "cpu.max").read_text().split()
    require(0 < int(quota) <= int(period), "one-core quota missing")
    require(
        int((group / "memory.max").read_text()) == 8 * GIB
        and int((group / "memory.swap.max").read_text()) == 0,
        "invalid hard limits",
    )
    require(math.isfinite(cpu_before) and cpu_before >= 0, "invalid prior CPU")
    peak = int((group / "memory.peak").read_text())
    events = counters(group / "memory.events")
    disk = shutil.disk_usage(raw)
    require(disk.total <= 4 * GIB and disk.free > GIB // 4, "disk limit")
    require(
        peak < 6 * GIB
        and int((group / "memory.swap.current").read_text()) == 0
        and all(events[k] == 0 for k in ("oom", "oom_kill", "max")),
        "memory limit",
    )
    cpu = cpu_before + counters(group / "cpu.stat")["usage_usec"] / 1e6
    wall = elapsed(origin)
    require(
        cpu < CPU_LIMIT - CPU_RESERVE and wall < WALL_LIMIT - WALL_RESERVE,
        "insufficient recovery margin",
    )
    return {"cpu": cpu, "wall": wall, "memory_peak": peak, "disk_used": disk.used}


def check_heartbeat(path, maximum):
    pulse = read(path)
    age = boot() - pulse
    require(0 <= age < maximum, "missing/stale heartbeat: " + path.name)


def check_game(path):
    start = read(path)
    if start is not None:
        require(0 <= boot() - start < GAME_SECONDS, "hanchan deadline")


def notify(message):
    addr = os.environ["NOTIFY_SOCKET"]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect("\0" + addr[1:] if addr.startswith("@") else addr)
        sock.sendall(message.encode())


def watchdog(lock):
    group = group_for(WATCH)
    evidence = Path(lock["evidence"])
    raw = Path(lock["raw"])
    # Type=notify startup completes before the launcher starts the target.
    started = boot()
    observed = False
    while True:
        values = sample(group, raw, lock["origin"], lock["prior_cpu_seconds"])
        pulse = evidence / "main-pulse"
        if (evidence / "finished").exists() and observed:
            # The launcher stops us after the target has exited; BindsTo would
            # otherwise kill the target during its successful exit.
            notify("WATCHDOG=1")
            time.sleep(1)
            continue
        if pulse.exists():
            check_heartbeat(pulse, 8)
            observed = True
        else:
            require(not observed and boot() - started < 30, "main startup timeout")
        if observed:
            check_game(evidence / "game-clock")
        put(evidence / "watch-pulse", boot(), replace=True)
        put(evidence / "resources", values, replace=True)
        notify("READY=1\nWATCHDOG=1")
        with (evidence / "resource-samples.jsonl").open("a", encoding="utf8") as stream:
            stream.write(json.dumps(values, sort_keys=True) + "\n")
        time.sleep(1)


def require_disk(raw):
    fs = subprocess.check_output(
        ["findmnt", "-n", "--target", str(raw), "-o", "FSTYPE"], text=True
    ).strip()
    use = shutil.disk_usage(raw)
    require(
        fs in ("ext4", "xfs") and use.total <= 4 * GIB and use.free >= 2 * GIB,
        "private ext4/xfs working volume required",
    )


def pinned_lock(path, expected):
    payload = Path(path).read_bytes()
    require(hashlib.sha256(payload).hexdigest() == expected, "execution lock digest")
    return json.loads(payload)
