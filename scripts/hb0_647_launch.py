"""lisjong-arena#647 HB0.2: launch the one data run in one systemd service, then accept it.

    python -I -B hb0_647_launch.py plan     ...   print the canonical plan (no side effect)
    python -I -B hb0_647_launch.py check    ...   environment and systemd checks; no unit
    python -I -B hb0_647_launch.py rehearse ...   synthetic probes in real units; no data
    python -I -B hb0_647_launch.py start    ...   the one HB0.2 run: latch, service, accept

Design: execution ticket v1.2 (lisjong-arena#647 comment 7880830649) and its review
(comment 7880866345). One transient user service holds the launcher and every child
(identity probe, preflight, run). systemd enforces the last line on its own: one CPU
(CPUQuota=100%), memory without swap, RuntimeMaxSec plus TimeoutStopSec, and
KillMode=control-group, so the whole group ends with the launcher. The service has no
writable persistent path: it writes only its stdout and stderr files, which systemd
opens and LimitFSIZE bounds, and tmpfs mounts that count as memory.

`start` runs outside the service. It latches the evidence directory before anything is
read, starts the service with --remain-after-exit so that systemd keeps the unit and its
cgroup after the launcher exits, waits with a fixed deadline, and then accepts: it reads
systemd's own result, exit status, timestamps and counters, the cgroup counters, and the
framed records the launcher wrote, re-validates the preflight and run outputs on its
own, stops the unit and writes acceptance.json. A missing, partial or late acceptance is
INVALID. Nothing here retries.

Stdlib only. The launcher never imports lisjong_arena: it is run from a separate fixed
revision by absolute path, while the science code is the installed adapter revision.
Outputs never carry UUIDs, local paths or raw values; stop reasons are fixed codes.
"""

from __future__ import annotations

import argparse
import base64
import csv
import errno
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Fixed identity (protocol invariants: not caller-configurable)
# ---------------------------------------------------------------------------

ISSUE = 647
STAGE = "hb0.2"
PLAN_SCHEMA = "lisjong-arena-647-hb02-plan/1"
FRAME_SCHEMA = "lisjong-arena-647-hb02-frame/1"
LAUNCH_SCHEMA = "lisjong-arena-647-hb02-launch/1"
ACCEPTANCE_SCHEMA = "lisjong-arena-647-hb02-acceptance/2"
LATCH_SCHEMA = "lisjong-arena-647-hb02-latch/1"
OUTPUT_SCHEMA = "lisjong-arena-647-hb0-feasibility/1"

ADAPTER_REVISION = "075652f6a5a306395dc4b65187ec490316f9e786"
ADAPTER_PACKAGE = "lisjong_arena"
ADAPTER_MODULE = "lisjong_arena.riichilab_hb0_feasibility"
ADAPTER_BLOBS = {
    # git blob ids at ADAPTER_REVISION of the files the HB0 run executes
    "lisjong_arena/riichilab_hb0_feasibility/__init__.py": "8ecf783c7b88dc9fa890877f208b26de25f0eafc",
    "lisjong_arena/riichilab_hb0_feasibility/__main__.py": "559aa0224c22354df00279098ab77953a5f14b17",
    "lisjong_arena/riichilab_hb0_feasibility/aggregate.py": "db7554852ed8229d175ea98556d0bef8456a98c1",
    "lisjong_arena/riichilab_hb0_feasibility/enumerator.py": "49abab0a84ba6385f17ec349674a3241f4084701",
    "lisjong_arena/riichilab_hb0_feasibility/guards.py": "aae0eedf5f64432fcb529c2f789aaa752460f925",
    "lisjong_arena/riichilab_hb0_feasibility/manifest.py": "64851fe7c8aebbf28891d223c61f9edba6faf308",
    "lisjong_arena/riichilab_hb0_feasibility/raw_reader.py": "f728a81a52a5126531decdc600128e7ca7abe0d1",
    "lisjong_arena/riichilab_downstream_qualification/replay.py": "79b31a5016bddacf0dbbc162c50ba1ccbe8a6402",
    "lisjong_arena/riichilab_downstream_qualification/hidden_truth.py": "ad39b63e56be125f4b5403a21596802a8b3c2e7b",
    "lisjong_arena/riichilab_downstream_qualification/player_safe.py": "13f7cad06bac3cb2a36ce8e1815c6bbb88cafba7",
    "lisjong_arena/riichilab_downstream_qualification/behavior.py": "d32a1eede114f0d8333e753a327d9cde466089ff",
    "lisjong_arena/phase2_training_anchor/structural_wait.py": "6849d80c0122ff4105ac4c44be38dcb7aabfa759",
    "lisjong_arena/riichilab_corpus/validation.py": "8c751dbb1068e2467d639873994deb295df081d1",
}
LISJONG_REVISION = "c0bf758d30696296839d67bad9ad4b95b4385651"
ENGINE_REVISION = "91af75e3aa11520c3b0543719dc74bb4c517ee06"
VCS_REVISIONS = {
    "lisjong-arena": ("https://github.com/lisbun/lisjong-arena", ADAPTER_REVISION),
    "lisjong": ("https://github.com/lisbun/lisjong", LISJONG_REVISION),
    "lisjong-engine": ("https://github.com/lisbun/lisjong-engine", ENGINE_REVISION),
}
# A wheel built from a fixed commit and installed from an archive has no VCS direct_url.
# It is accepted only when its archive sha256 is listed here (distribution -> sha256 of the
# built wheel, recorded with the repository and commit it was built from in a v2 run
# sheet). Empty in this version: the only accepted identity is the VCS direct_url with the
# fixed repository URL and commit.
VCS_WHEEL_LEDGER: dict[str, tuple[str, str, str]] = {}
NATIVE_DISTRIBUTION = "lisjong-native"
NATIVE_WHEEL_NAME = "lisjong_native-0.1.0-cp314-cp314-manylinux_2_28_x86_64.whl"
NATIVE_WHEEL_SHA256 = "7f7ed6cdbf728685c92c296808c3b6f339130339022f619602284a5bc0cc0d76"
NATIVE_API_VERSION = 3
NATIVE_SCORING_API_VERSION = 1
REQUIRED_DISTRIBUTIONS = (
    "lisjong-arena",
    "lisjong",
    "lisjong-engine",
    NATIVE_DISTRIBUTION,
    "riichienv",
    "websockets",
)
PYTHON_VERSION = "3.14.7"


@dataclass(frozen=True)
class Expected:
    """What the HB0.2 preflight and run must report (the posted HB0.1 B result)."""

    manifest_sha256: str
    games_total: int
    eligible_games: int
    selection_digest: str
    planned_games: int
    identity: dict


EXPECTED = Expected(
    manifest_sha256="155457e81de05a1fa936bd3adf7b1fa6b2e57156847e4fbe272ecc7d6ea675ac",
    games_total=176,
    eligible_games=174,
    selection_digest="639169650318906a20e5967aed91aa1900714bcf319f1f4e0da2111c6ad235ce",
    planned_games=10,
    identity={
        "compression_ratio_cap": 200,
        "game_byte_cap": 2 * 1024 * 1024,
        "manifest_schema": "issue-399-strong-bot-pilot/1",
        "manifest_sha256": "155457e81de05a1fa936bd3adf7b1fa6b2e57156847e4fbe272ecc7d6ea675ac",
        "order_salt": "HB0-v1-dev",
        "run_byte_ceiling": 512 * 1024 * 1024,
    },
)
ELIGIBLE_DIGEST = "5dd58818b67fc50f6729c26948ff4eb1a7fea611623daa6cebb29395b8792c51"
PREFIX100_DIGEST = "f9491c7d50d567aefec0bd8b72153d5e4050e1a5998e05f8f330457f80fc7952"

MIB = 1024 * 1024
GIB = 1024 * MIB
RUN_BYTE_LIMIT = 24 * MIB
PREFLIGHT_BYTE_LIMIT = 16 * MIB  # the adapter's fixed preflight budget
GAME_BYTE_CAP = 2 * MIB
BYTE_WARNINGS = frozenset({"run_bytes_over_80_percent", "game_bytes_over_80_percent"})
SEATS = ("0", "1", "2", "3")
UNAVAILABLE_REASONS = frozenset({"unstable_hand_size"})
WAIT_MECHANISMS = (
    "tanki",
    "shanpon",
    "kanchan",
    "penchan",
    "ryanmen_low_side",
    "ryanmen_high_side",
    "kokushi",
)
AUDIT_USE = "audit_only_not_for_rates_or_go"


@dataclass(frozen=True)
class Limits:
    """Every effective limit. Production values are fixed; rehearsal probes shrink them."""

    memory_max: int = 1920 * MIB  # + OUTER_DATA_LIMIT + CHILD_DATA_LIMIT <= 2 GiB
    tasks_max: int = 32
    runtime_max_sec: int = 840
    timeout_stop_sec: int = 10
    timeout_start_sec: int = 30
    preflight_deadline: float = 120.0  # RAW seconds since the launcher's first sample
    run_deadline: float = 600.0
    readback_deadline: float = 800.0
    self_stop_deadline: float = 820.0
    service_cpu_limit: float = 850.0  # accept: CPUUsageNSec
    service_wall_limit: float = 850.0  # accept: main exit since activation
    fsize: int = 48 * MIB  # LimitFSIZE for the service stdout and stderr files
    stdout_normal: int = 40 * MIB  # the last 8 MiB stays free for the stop record
    work_size: int = 40 * MIB  # tmpfs at WORK
    tmp_size: int = 16 * MIB  # tmpfs /tmp
    run_output_cap: int = 16 * MIB
    preflight_stdout_cap: int = 1 * MIB
    run_stdout_cap: int = 64 * 1024
    probe_stdout_cap: int = 1 * MIB
    child_stderr_cap: int = 4 * MIB
    identity_deadline: float = 90.0

    def to_value(self) -> dict:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


PRODUCTION_LIMITS = Limits()
CPU_MAX = "100000 100000"  # CPUQuota=100% with the default 100 ms period
OUTER_DATA_LIMIT = (
    64 * MIB
)  # RLIMIT_DATA of the start / accept / rehearse process itself
CHILD_DATA_LIMIT = (
    32 * MIB
)  # RLIMIT_DATA of each systemctl / systemd-run it runs (one at a time)
REHEARSAL_DISK_LIMIT = 128 * MIB  # bytes of everything the rehearsal root holds
OUTER_CPU_RLIMIT = 15  # seconds, RLIMIT_CPU soft limit of start / accept
OUTER_CPU_LIMIT = 10.0  # accept: self + children CPU seconds of start / accept
OUTER_RSS_LIMIT = 64 * MIB
START_WALL_LIMIT = 30.0  # latch and service start, RAW seconds
ACCEPT_WALL_LIMIT = 30.0  # from the end of the service to acceptance.json
SETTLE_LIMIT = 5.0  # from the end of the service (inside the accept budget): systemd
# must show the unit's end state by then; a later answer is not used
SETTLE_TICK = 0.1
WAIT_MARGIN = 20.0  # extra RAW seconds start waits past the service's own limit
FREE_DISK_MIN = 3 * GIB
REHEARSAL_WALL_LIMIT = 600.0  # the first approval: check / rehearse 10 min, 5 CPU min
REHEARSAL_CPU_LIMIT = 300.0
REHEARSAL_OUTER_CPU_RLIMIT = 120
CHECK_OUTER_CPU_RLIMIT = 60
SMALL_FILE_CAP = 1 * MIB  # plan, latch, acceptance
TICK = 0.5
SYSTEMCTL_OUTPUT_CAP = 64 * 1024  # bytes of stdout or stderr of one systemctl call
MAX_GAP = 5.0
MAX_SUSPEND = 1.0
MAX_UTC_STEP = 30.0
MAX_UTC_DRIFT = (30.0, 0.05)
WARNING_FRACTION = 0.8
EVENT_KEYS = ("max", "oom", "oom_kill", "oom_group_kill")
CGROUP_ROOT = Path("/sys/fs/cgroup")

DEFAULT_BASE = "lisjong-runs/arena647"
DEFAULT_SOURCE = "/mnt/c/Dev/lisjong-artifacts/issue-399/strong-bot-pilot-20261214"
SOURCE_FILESYSTEM_PROBE = "/mnt/c/Dev/lisjong-artifacts"
# The tmpfs of the unit (TemporaryFileSystem) and its working directory. The mount point
# must already exist: an unprivileged user manager cannot create one in `/`. Only the
# unit's own mount namespace is covered; the host directory is not changed.
WORK = "/srv"
TMP_DIR = "/tmp"  # the second tmpfs of the unit
DONE_SCHEMA = "lisjong-arena-647-hb02-done/1"
REHEARSAL_DONE_SCHEMA = "lisjong-arena-647-hb02-rehearsal-done/1"
# One slice holds the outer process (start / accept / rehearse / check), every child it
# runs and the service. The kernel enforces its limits on the whole tree (R3): the
# service's own MemoryMax stays 1920 MiB, so the outer side has at most 128 MiB.
CAP_SLICE = "hb02-cap.slice"
CAP_MEMORY = 2048 * MIB
CAP_TASKS = 64
CAP_SLICE_PROPERTIES = (
    "MemoryAccounting=yes",
    f"MemoryMax={CAP_MEMORY}",
    "MemorySwapMax=0",
    "CPUAccounting=yes",
    "CPUQuota=100%",
    "CPUQuotaPeriodSec=100ms",
    f"TasksMax={CAP_TASKS}",
)
CAP_SLICE_EXPECTED = {
    "MemoryMax": str(CAP_MEMORY),
    "MemorySwapMax": "0",
    "CPUQuotaPerSecUSec": 1_000_000,
    "CPUQuotaPeriodUSec": 100_000,
    "TasksMax": str(CAP_TASKS),
}
CAP_SLICE_SHOW = tuple(CAP_SLICE_EXPECTED)
PRODUCTION_UNIT = "hb02-launch"
EVIDENCE_FILES = ("latch.json", "plan.json", "service.out", "service.err")

UUID = re.compile(
    rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
SHA256 = re.compile(r"[0-9a-f]{64}")
SHA1 = re.compile(r"[0-9a-f]{40}")
SAFE_KEY = re.compile(r"[a-z0-9][a-z0-9_|:.+-]{0,63}")
# Labels in the adapter's count maps: dimension values such as "open/13+" and
# tile labels such as "tile:E" (aggregate.py). Printable ASCII words only.
LABEL_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_|:./+-]{0,63}")
UNIT_NAME = re.compile(r"hb02-[a-z0-9-]{1,40}")


class Stop(Exception):
    """The launch (or acceptance) is over with this fixed reason code."""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or not re.fullmatch(r"[a-z0-9_:.-]{1,96}", reason):
            reason = "invalid_reason_code"
        super().__init__(reason)
        self.reason = reason


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Stop(reason)


# ---------------------------------------------------------------------------
# Canonical JSON, strict parsing, frames
# ---------------------------------------------------------------------------


def canonical(value) -> bytes:
    return (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unique(pairs):
    keys = [key for key, _ in pairs]
    require(len(set(keys)) == len(keys), "json_duplicate_key")
    return dict(pairs)


def _no_constant(_value):
    raise Stop("json_non_finite")


def _finite(text: str) -> float:
    value = float(text)
    require(math.isfinite(value), "json_non_finite")
    return value


def strict_loads(data: bytes, reason: str = "json_invalid"):
    """Strict JSON: UTF-8, no duplicate keys, no NaN / Infinity, no trailing data."""
    require(isinstance(data, bytes), reason)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Stop(reason) from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique,
            parse_constant=_no_constant,
            parse_float=_finite,
        )
    except json.JSONDecodeError:
        raise Stop(reason) from None
    except RecursionError:
        raise Stop(reason) from None


FRAME_KINDS = ("begin", "event", "preflight", "runsum", "run", "launch")
_FRAME_HEADER = re.compile(
    rb"HB02 (begin|event|preflight|runsum|run|launch) (0|[1-9][0-9]{0,9}) ([0-9a-f]{64})"
)
FRAME_HEADER_MAX = 128


def encode_frame(kind: str, payload: bytes) -> bytes:
    require(kind in FRAME_KINDS and isinstance(payload, bytes), "frame_invalid")
    header = f"HB02 {kind} {len(payload)} {sha256_hex(payload)}\n".encode("ascii")
    return header + payload + b"\n"


def first_frame(data: bytes) -> tuple[str, bytes]:
    """The first frame alone, fully verified, whatever follows it (or fails to parse)."""
    end = data.find(b"\n", 0, FRAME_HEADER_MAX + 1)
    require(end >= 0, "begin_invalid")
    match = _FRAME_HEADER.fullmatch(data[:end])
    require(match is not None, "begin_invalid")
    start = end + 1
    stop = start + int(match.group(2))
    require(stop + 1 <= len(data) and data[stop : stop + 1] == b"\n", "begin_invalid")
    payload = data[start:stop]
    require(sha256_hex(payload) == match.group(3).decode("ascii"), "begin_invalid")
    return match.group(1).decode("ascii"), payload


def parse_frames(data: bytes) -> list[tuple[str, bytes]]:
    """Every byte of the stdout file belongs to exactly one complete frame, in order."""
    frames = []
    position = 0
    while position < len(data):
        end = data.find(b"\n", position, position + FRAME_HEADER_MAX + 1)
        require(end >= 0, "frame_header_invalid")
        match = _FRAME_HEADER.fullmatch(data[position:end])
        require(match is not None, "frame_header_invalid")
        kind = match.group(1).decode("ascii")
        length = int(match.group(2))
        start = end + 1
        stop = start + length
        require(
            stop + 1 <= len(data) and data[stop : stop + 1] == b"\n", "frame_truncated"
        )
        payload = data[start:stop]
        require(
            sha256_hex(payload) == match.group(3).decode("ascii"),
            "frame_digest_mismatch",
        )
        frames.append((kind, payload))
        position = stop + 1
    return frames


def frame_sequence(frames: list[tuple[str, bytes]]) -> dict:
    """begin first, launch last, each once; preflight < runsum < run, each at most once."""
    require(bool(frames) and frames[0][0] == "begin", "frame_sequence_invalid")
    kinds = [kind for kind, _ in frames]
    require(kinds[-1] == "launch", "frame_sequence_invalid")
    for kind in ("begin", "launch"):
        require(kinds.count(kind) == 1, "frame_sequence_invalid")
    for kind in ("preflight", "runsum", "run"):
        require(kinds.count(kind) <= 1, "frame_sequence_invalid")
    order = [kind for kind in kinds if kind in ("preflight", "runsum", "run")]
    require(
        order == ["preflight", "runsum", "run"][: len(order)], "frame_sequence_invalid"
    )
    by_kind = {kind: payload for kind, payload in frames if kind != "event"}
    return {
        "begin": by_kind["begin"],
        "preflight": by_kind.get("preflight"),
        "runsum": by_kind.get("runsum"),
        "run": by_kind.get("run"),
        "launch": by_kind["launch"],
        "events": [payload for kind, payload in frames if kind == "event"],
    }


# ---------------------------------------------------------------------------
# Readback: preflight and run outputs (ticket v1.1 B1, v1.2 small fixes)
# ---------------------------------------------------------------------------


def _is_int(value) -> bool:
    return type(value) is int


def _count(value) -> bool:
    return type(value) is int and value >= 0


def _keys(value, keys, reason: str) -> None:
    require(type(value) is dict and set(value) == set(keys), reason)


def _check_bytes(value, run_limit: int, reason: str) -> dict:
    _keys(
        value,
        (
            "max_game_charged",
            "run_charged",
            "run_limit",
            "upper_bound_charged",
            "warnings",
        ),
        reason,
    )
    require(same(value["run_limit"], run_limit), reason)
    for name in ("max_game_charged", "run_charged", "upper_bound_charged"):
        require(_count(value[name]), reason)
    require(
        value["run_charged"] <= run_limit
        and value["max_game_charged"] <= GAME_BYTE_CAP,
        reason,
    )
    # the conservative part is a share of the run's charge; one game is part of the run
    require(
        value["upper_bound_charged"] <= value["run_charged"]
        and value["max_game_charged"] <= value["run_charged"],
        reason,
    )
    warnings = value["warnings"]
    require(
        type(warnings) is list and all(w in BYTE_WARNINGS for w in warnings), reason
    )
    require(len(set(warnings)) == len(warnings), reason)
    return value


UUID_TEXT = re.compile(UUID.pattern.decode("ascii"))


def no_uuid_decoded(value, depth: int = 0) -> None:
    """After JSON decoding: no key or string anywhere may hold a UUID (escapes included)."""
    require(depth <= 12, "uuid_in_output")
    if type(value) is dict:
        for key, item in value.items():
            require(
                type(key) is str and UUID_TEXT.search(key) is None, "uuid_in_output"
            )
            no_uuid_decoded(item, depth + 1)
    elif type(value) is list:
        for item in value:
            no_uuid_decoded(item, depth + 1)
    elif type(value) is str:
        require(UUID_TEXT.search(value) is None, "uuid_in_output")


def same(left, right) -> bool:
    """Equality that never lets False == 0 or 10.0 == 10 through (types must match)."""
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return set(left) == set(right) and all(same(left[k], right[k]) for k in left)
    if type(left) is list:
        return len(left) == len(right) and all(map(same, left, right))
    return left == right


def no_uuid(data: bytes) -> None:
    """A UUID-shaped string anywhere is a STOP. It is never echoed."""
    require(UUID.search(data) is None, "uuid_in_output")


def check_selection(value, expected: Expected) -> dict:
    reason = "selection_invalid"
    _keys(
        value,
        (
            "eligible_games",
            "excluded_any_seat_disconnected",
            "excluded_any_seat_penalized",
            "excluded_games",
            "games_total",
            "learning_split_membership",
            "names_problem_games",
            "planned_games",
            "selection_digest",
        ),
        reason,
    )
    require(same(value["games_total"], expected.games_total), reason)
    require(same(value["eligible_games"], expected.eligible_games), reason)
    require(
        same(value["excluded_games"], expected.games_total - expected.eligible_games),
        reason,
    )
    for name in ("excluded_any_seat_disconnected", "excluded_any_seat_penalized"):
        require(_count(value[name]) and value[name] <= value["excluded_games"], reason)
    require(
        _count(value["names_problem_games"])
        and value["names_problem_games"] <= value["games_total"],
        reason,
    )
    require(same(value["planned_games"], expected.planned_games), reason)
    require(same(value["selection_digest"], expected.selection_digest), reason)
    membership = value["learning_split_membership"]
    _keys(membership, ("select", "train"), reason)
    require(_count(membership["select"]) and _count(membership["train"]), reason)
    require(
        same(membership["select"] + membership["train"], expected.planned_games),
        reason,
    )
    return value


def check_preflight(stdout: bytes, exit_code, expected: Expected = None) -> dict:
    """The preflight's own stdout is its JSON document (no output digest field)."""
    expected = expected or EXPECTED
    require(same(exit_code, 0), "preflight_exit_nonzero")
    no_uuid(stdout)
    document = strict_loads(stdout, "preflight_json_invalid")
    no_uuid_decoded(document)
    reason = "preflight_schema_invalid"
    _keys(
        document,
        (
            "schema",
            "mode",
            "stage",
            "identity",
            "verdict",
            "stop_reason",
            "selection",
            "raw_stat",
            "bytes",
        ),
        reason,
    )
    require(
        document["schema"] == OUTPUT_SCHEMA and document["mode"] == "preflight", reason
    )
    require(
        document["stage"] == STAGE and same(document["identity"], expected.identity),
        reason,
    )
    require(
        document["verdict"] == "PREFLIGHT_PASS" and document["stop_reason"] is None,
        "preflight_not_pass",
    )
    check_selection(document["selection"], expected)
    require(
        same(document["raw_stat"], {"regular_size_match": expected.planned_games}),
        "preflight_raw_stat_invalid",
    )
    _check_bytes(document["bytes"], PREFLIGHT_BYTE_LIMIT, "preflight_bytes_invalid")
    return document["selection"]


CATEGORIES = ("riichi_accepted", "riichi_declared", "open", "menzen_non_riichi")
TURN_BUCKETS = ("1-6", "7-12", "13+")
WAIT_CLASSES = ("1_9", "2_8", "3_7", "4_6", "5", "wind", "dragon")
SHAPES = (
    "ryanmen",
    "ryanmen_low_side",
    "ryanmen_high_side",
    "kanchan",
    "penchan",
    "shanpon",
    "tanki",
    "kokushi",
)
TILE_LABELS = tuple(
    [f"{rank}{suit}" for suit in "mps" for rank in range(1, 10)] + list("ESWNPFC")
)
SEAT_LABELS = frozenset(("0", "1", "2", "3"))
_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
# The adapter's own slice names (enumerator slice_name / pending kinds / response types)
# and the manifest's teacher ids: fixed tables, not a pattern.
DECISION_SLICES = frozenset(
    {
        "turn_discard",
        "turn_discard_after_riichi",
        "riichi_discard",
        "post_call_discard",
        "turn_ankan",
        "turn_kakan",
        "turn_reach",
        "turn_hora",
        "turn_ryukyoku",  # kyushukyuhai, recorded by the adapter as a turn decision
    }
    | {f"call_response_{r}" for r in ("chi", "pon", "daiminkan", "hora", "none")}
)
TEACHER_BOTS = frozenset(("245", "357", "358", "552", "non_teacher"))
# dimension -> predicate on the label. Every value is from the adapter's own tables.
STRATA_VOCABULARY = {
    "category_turn": lambda v: (
        v in {f"{c}/{b}" for c in CATEGORIES for b in TURN_BUCKETS}
    ),
    "target_category": lambda v: v in CATEGORIES,
    "decision_slice": lambda v: v in DECISION_SLICES,
    "observer_seat": lambda v: v in SEAT_LABELS,
    "target_seat": lambda v: v in SEAT_LABELS,
    "target_offset": lambda v: v in ("1", "2", "3"),
    "target_dealer": lambda v: v in ("dealer", "non_dealer"),
    "target_selected": lambda v: v in ("teacher_seat", "other_seat"),
    "target_bot": lambda v: v in TEACHER_BOTS,
    "observer_riichi": lambda v: v in ("none", "declared", "accepted"),
    "accepted_riichi_opponents": lambda v: v in ("0", "1", "2", "3"),
    "wait_class": lambda v: v in WAIT_CLASSES,
}
STRATA_STATUSES = frozenset(("positive", "negative", "unavailable"))
STRATA_ENTRY_CAP = 4096


def check_strata(value) -> None:
    """dimension -> value -> status -> {rows, episodes, uuids}; sparse ranges are legal."""
    reason = "strata_schema_invalid"
    require(type(value) is dict and set(value) <= set(STRATA_VOCABULARY), reason)
    entries = 0
    for dimension, values in value.items():
        accepts = STRATA_VOCABULARY[dimension]
        require(type(values) is dict and values, reason)
        for label, statuses in values.items():
            require(type(label) is str and bool(accepts(label)), reason)
            require(
                type(statuses) is dict
                and statuses
                and set(statuses) <= STRATA_STATUSES,
                reason,
            )
            for leaf in statuses.values():
                _keys(leaf, ("rows", "episodes", "uuids"), reason)
                require(all(_count(leaf[name]) for name in leaf), reason)
                require(
                    leaf["uuids"] <= leaf["episodes"] <= leaf["rows"]
                    and leaf["rows"] > 0,
                    reason,
                )
                entries += 1
                require(entries <= STRATA_ENTRY_CAP, reason)


def _pair(value, reason: str) -> None:
    _keys(value, ("episodes", "uuids"), reason)
    require(_count(value["episodes"]) and _count(value["uuids"]), reason)
    require(value["uuids"] <= value["episodes"], reason)


def check_fixed_maps(results: dict, total_decisions: int) -> None:
    """The count maps outside the surfaces have fixed keys and shapes (sparse ones aside)."""
    reason = "results_schema_invalid"
    _keys(results["validation_totals"], ("rounds", "tsumo"), reason)
    require(all(_count(v) for v in results["validation_totals"].values()), reason)
    _keys(results["start_game"], ("game_mode_absent", "game_mode_present"), reason)
    require(all(_count(v) for v in results["start_game"].values()), reason)
    slices = results["decision_slices"]
    require(
        type(slices) is dict
        and all(k in DECISION_SLICES and _count(v) for k, v in slices.items()),
        reason,
    )
    require(sum(slices.values()) == total_decisions, reason)
    categories = results["category_episodes"]
    _keys(categories, CATEGORIES, reason)
    leaf_keys = [
        f"{status}_{unit}"
        for status in ("positive", "negative", "unavailable")
        for unit in ("episodes", "uuids")
    ]
    for entry in categories.values():
        _keys(entry, leaf_keys, reason)
        require(all(_count(v) for v in entry.values()), reason)
    support = results["riichi_accepted_support"]
    _keys(
        support,
        (
            "positive_episodes",
            "positive_uuids",
            "zero_wait",
            "wait_classes",
            "shapes",
            "tiles_low_support",
        ),
        reason,
    )
    require(
        _count(support["positive_episodes"]) and _count(support["positive_uuids"]),
        reason,
    )
    _keys(support["zero_wait"], ("rows", "episodes", "uuids"), reason)
    require(all(_count(v) for v in support["zero_wait"].values()), reason)
    _keys(support["wait_classes"], WAIT_CLASSES, reason)
    for entry in support["wait_classes"].values():
        _pair(entry, reason)
    _keys(support["shapes"], SHAPES, reason)
    for entry in support["shapes"].values():
        _pair(entry, reason)
    _keys(support["tiles_low_support"], TILE_LABELS, reason)
    require(all(_count(v) for v in support["tiles_low_support"].values()), reason)
    red = results["red_five"]
    _keys(red, ("m", "p", "s"), reason)
    for entry in red.values():
        _keys(entry, ("holding", "not_holding"), reason)
        for leaf in entry.values():
            _keys(leaf, ("episodes", "rows", "uuids"), reason)
            require(all(_count(v) for v in leaf.values()), reason)
            require(leaf["uuids"] <= leaf["episodes"] <= leaf["rows"], reason)


def _generic_counts(value, depth: int = 0) -> None:
    """Results outside the checked surfaces: nested dicts of safe keys and counts only."""
    require(depth <= 8, "results_schema_invalid")
    if type(value) is dict:
        for key, item in value.items():
            require(
                type(key) is str and LABEL_KEY.fullmatch(key) is not None,
                "results_schema_invalid",
            )
            _generic_counts(item, depth + 1)
        return
    require(_count(value), "results_schema_invalid")


def _seat_map(value, reason: str) -> dict:
    _keys(value, SEATS, reason)
    require(all(_count(value[seat]) for seat in SEATS), reason)
    return value


def check_run(
    summary: bytes, exit_code, output: bytes, selection: dict, expected: Expected = None
) -> dict:
    """Validate the run (stdout summary + output file) and return the coverage verdict.

    Order (ticket v1.1 B1.3): procedure and consistency first (any failure is a Stop),
    then coverage, which yields PASS or HOLD. HOLD: a seat with D = 0, or S-H2 below 95%
    with known reasons only. Nothing here reads a free string into the result.
    """
    expected = expected or EXPECTED
    require(same(exit_code, 0), "run_exit_nonzero")
    no_uuid(summary)
    head = strict_loads(summary, "run_summary_invalid")
    no_uuid_decoded(head)
    _keys(head, ("output_sha256", "stop_reason", "verdict"), "run_summary_invalid")
    require(
        head["verdict"] == "COMPLETED" and head["stop_reason"] is None,
        "run_not_completed",
    )
    require(
        type(head["output_sha256"]) is str
        and SHA256.fullmatch(head["output_sha256"]) is not None,
        "run_summary_invalid",
    )
    require(len(output) <= PRODUCTION_LIMITS.run_output_cap, "run_output_over_cap")
    require(sha256_hex(output) == head["output_sha256"], "run_output_digest_mismatch")
    no_uuid(output)
    document = strict_loads(output, "run_output_json_invalid")
    no_uuid_decoded(document)
    reason = "run_schema_invalid"
    _keys(
        document,
        (
            "schema",
            "stage",
            "identity",
            "verdict",
            "stop_reason",
            "progress",
            "bytes",
            "audit",
            "selection",
            "results",
        ),
        reason,
    )
    require(document["schema"] == OUTPUT_SCHEMA and document["stage"] == STAGE, reason)
    require(same(document["identity"], expected.identity), reason)
    require(
        document["verdict"] == "COMPLETED" and document["stop_reason"] is None,
        "run_not_completed",
    )
    require(same(document["selection"], selection), "run_selection_mismatch")
    planned = expected.planned_games
    require(
        same(
            document["progress"],
            {
                "planned_games": planned,
                "started_games": planned,
                "completed_games": planned,
                "not_started_games": 0,
            },
        ),
        "run_progress_invalid",
    )
    _check_bytes(document["bytes"], RUN_BYTE_LIMIT, "run_bytes_invalid")

    results = document["results"]
    _keys(
        results,
        (
            "denominators",
            "validation_totals",
            "start_game",
            "decision_slices",
            "surfaces",
            "strata",
            "category_episodes",
            "riichi_accepted_support",
            "red_five",
        ),
        "results_schema_invalid",
    )
    for name in (
        "validation_totals",
        "start_game",
        "decision_slices",
        "category_episodes",
        "riichi_accepted_support",
        "red_five",
    ):
        require(type(results[name]) is dict, "results_schema_invalid")
    check_strata(results["strata"])

    den = results["denominators"]
    reason = "denominators_invalid"
    _keys(
        den,
        (
            "games",
            "rounds",
            "decisions",
            "opponent_rows",
            "decisions_by_observer_seat",
            "opponent_rows_by_observer_seat",
        ),
        reason,
    )
    require(
        all(
            _count(den[name])
            for name in ("games", "rounds", "decisions", "opponent_rows")
        ),
        reason,
    )
    seat_d = _seat_map(den["decisions_by_observer_seat"], reason)
    seat_o = _seat_map(den["opponent_rows_by_observer_seat"], reason)
    total_d = den["decisions"]
    require(den["games"] == planned and total_d == sum(seat_d.values()), reason)
    require(den["opponent_rows"] == 3 * total_d, reason)
    require(all(seat_o[s] == 3 * seat_d[s] for s in SEATS), reason)
    require(_count(den["rounds"]), reason)

    check_fixed_maps(results, total_d)

    audit = document["audit"]
    reason = "audit_invalid"
    _keys(
        audit,
        (
            "use",
            "stop_phase",
            "selection",
            "completed_games",
            "stopped_game",
            "unknown",
        ),
        reason,
    )
    require(
        audit["use"] == AUDIT_USE
        and audit["stop_phase"] is None
        and audit["stopped_game"] is None,
        reason,
    )
    require(same(audit["selection"], selection), reason)
    require(
        same(
            audit["unknown"],
            {
                "selection_unknown": False,
                "not_started_games": 0,
                "stopped_game_denominators": False,
            },
        ),
        reason,
    )
    completed = audit["completed_games"]
    _keys(
        completed,
        ("games", "rounds", "decisions", "opponent_rows", "decisions_by_observer_seat"),
        reason,
    )
    require(
        all(
            _count(completed[name])
            for name in ("games", "rounds", "decisions", "opponent_rows")
        ),
        "audit_denominator_mismatch",
    )
    require(
        same(completed["games"], den["games"])
        and same(completed["rounds"], den["rounds"])
        and same(completed["decisions"], total_d)
        and same(completed["opponent_rows"], 3 * total_d)
        and same(completed["decisions_by_observer_seat"], seat_d),
        "audit_denominator_mismatch",
    )

    surfaces = results["surfaces"]
    _keys(
        surfaces,
        (
            "player_safe_snapshot",
            "hidden_counts_red",
            "structural_wait",
            "wait_mechanisms",
        ),
        "results_schema_invalid",
    )
    sp = surfaces["player_safe_snapshot"]
    reason = "player_safe_mismatch"
    _keys(
        sp,
        (
            "all_decisions",
            "exact_decisions",
            "known_unsupported_decisions",
            "game_rejected_decisions",
            "unknown_decisions",
            "exact_decisions_by_observer_seat",
        ),
        reason,
    )
    require(
        same(sp["all_decisions"], total_d) and same(sp["exact_decisions"], total_d),
        reason,
    )
    require(
        same(sp["known_unsupported_decisions"], 0)
        and same(sp["game_rejected_decisions"], 0)
        and same(sp["unknown_decisions"], 0),
        reason,
    )
    require(
        same(_seat_map(sp["exact_decisions_by_observer_seat"], reason), seat_d), reason
    )

    h1 = surfaces["hidden_counts_red"]
    reason = "hidden_counts_mismatch"
    _keys(h1, ("all_rows", "exact_rows", "exact_rows_by_observer_seat"), reason)
    require(
        same(h1["all_rows"], 3 * total_d) and same(h1["exact_rows"], 3 * total_d),
        reason,
    )
    require(same(_seat_map(h1["exact_rows_by_observer_seat"], reason), seat_o), reason)

    h2 = surfaces["structural_wait"]
    reason = "structural_wait_inconsistent"
    _keys(
        h2,
        (
            "all_rows",
            "stable_rows",
            "exact_rows",
            "positive_rows",
            "negative_rows",
            "unavailable_rows",
            "by_observer_seat",
        ),
        reason,
    )
    for name in (
        "all_rows",
        "stable_rows",
        "exact_rows",
        "positive_rows",
        "negative_rows",
    ):
        require(_count(h2[name]), reason)
    unavailable = h2["unavailable_rows"]
    require(
        type(unavailable) is dict and all(_count(v) for v in unavailable.values()),
        reason,
    )
    require(set(unavailable) <= UNAVAILABLE_REASONS, "structural_wait_unknown_reason")
    unavailable_total = sum(unavailable.values())
    require(h2["all_rows"] == 3 * total_d, reason)
    require(h2["exact_rows"] == h2["positive_rows"] + h2["negative_rows"], reason)
    require(h2["stable_rows"] == h2["exact_rows"], reason)
    require(h2["all_rows"] == h2["stable_rows"] + unavailable_total, reason)
    by_seat = h2["by_observer_seat"]
    _keys(by_seat, SEATS, reason)
    seat_rows = {}
    for seat in SEATS:
        row = by_seat[seat]
        _keys(row, ("all_rows", "positive", "negative", "unavailable"), reason)
        require(all(_count(row[name]) for name in row), reason)
        require(row["all_rows"] == seat_o[seat], reason)
        require(
            row["all_rows"] == row["positive"] + row["negative"] + row["unavailable"],
            reason,
        )
        seat_rows[seat] = row
    require(
        sum(r["positive"] for r in seat_rows.values()) == h2["positive_rows"], reason
    )
    require(
        sum(r["negative"] for r in seat_rows.values()) == h2["negative_rows"], reason
    )
    require(
        sum(r["unavailable"] for r in seat_rows.values()) == unavailable_total, reason
    )

    mech = surfaces["wait_mechanisms"]
    reason = "wait_mechanisms_inconsistent"
    _keys(mech, ("rows", "rows_with_mechanism"), reason)
    require(same(mech["rows"], h2["exact_rows"]), reason)
    _keys(mech["rows_with_mechanism"], WAIT_MECHANISMS, reason)
    require(
        all(
            _count(v) and v <= mech["rows"]
            for v in mech["rows_with_mechanism"].values()
        ),
        reason,
    )

    hold = []
    for seat in SEATS:
        if seat_d[seat] == 0:
            hold.append(f"seat_{seat}_no_decisions")
    if 20 * h2["exact_rows"] < 19 * h2["all_rows"]:
        hold.append("structural_wait_below_95_overall")
    for seat in SEATS:
        row = seat_rows[seat]
        if 20 * (row["positive"] + row["negative"]) < 19 * row["all_rows"]:
            hold.append(f"structural_wait_below_95_seat_{seat}")
    coverage = {
        "games": den["games"],
        "rounds": den["rounds"],
        "decisions": total_d,
        "decisions_by_observer_seat": dict(seat_d),
        "opponent_rows": den["opponent_rows"],
        "player_safe": {"all": sp["all_decisions"], "exact": sp["exact_decisions"]},
        "hidden_counts_red": {"all": h1["all_rows"], "exact": h1["exact_rows"]},
        "structural_wait": {
            "all": h2["all_rows"],
            "exact": h2["exact_rows"],
            "unavailable": dict(sorted(unavailable.items())),
            "by_observer_seat": {
                seat: {
                    "all": seat_rows[seat]["all_rows"],
                    "exact": seat_rows[seat]["positive"] + seat_rows[seat]["negative"],
                }
                for seat in SEATS
            },
        },
        "wait_mechanism_rows": mech["rows"],
        "run_bytes_charged": document["bytes"]["run_charged"],
    }
    return {
        "verdict": "HOLD" if hold else "PASS",
        "hold_reasons": hold,
        "coverage": coverage,
    }


# ---------------------------------------------------------------------------
# Plan (the approved object; its canonical SHA-256 is what the user approves)
# ---------------------------------------------------------------------------

PLAN_KINDS = ("hb0.2", "rehearsal")
PROBES = (
    "normal",
    "hold",
    "preflight_stop",
    "late_deadline",
    "late_exit",
    "runtime_timeout",
    "launcher_kill",
    "oom",
    "isolation",
    "stdout_fsize",
)


def build_plan(
    *,
    kind: str,
    evidence_dir: str,
    unit: str,
    python: str,
    launcher_path: str,
    launcher_sha256: str,
    launcher_revision: str,
    environment: dict,
    source_dir: str | None = None,
    ticket_comment_id: int | None = None,
    probe: str | None = None,
    limits: Limits = PRODUCTION_LIMITS,
) -> dict:
    """The full plan. Every field that defines the protocol is a constant of this file."""
    require(kind in PLAN_KINDS, "plan_kind_invalid")
    plan = {
        "schema": PLAN_SCHEMA,
        "issue": ISSUE,
        "kind": kind,
        "stage": STAGE,
        "adapter": {"revision": ADAPTER_REVISION, "blobs": dict(ADAPTER_BLOBS)},
        "launcher": {
            "path": launcher_path,
            "sha256": launcher_sha256,
            "revision": launcher_revision,
        },
        "environment": environment,
        "python": python,
        "evidence_dir": evidence_dir,
        "unit": unit,
        "limits": limits.to_value(),
        "cpu_max": CPU_MAX,
        "outer": {
            "data_limit": OUTER_DATA_LIMIT,
            "cap_slice": CAP_SLICE,
            "cap_memory": CAP_MEMORY,
            "cap_tasks": CAP_TASKS,
            "child_data_limit": CHILD_DATA_LIMIT,
            "cpu_rlimit": OUTER_CPU_RLIMIT,
            "cpu_limit": OUTER_CPU_LIMIT,
            "rss_limit": OUTER_RSS_LIMIT,
            "start_wall_limit": START_WALL_LIMIT,
            "accept_wall_limit": ACCEPT_WALL_LIMIT,
            "wait_margin": WAIT_MARGIN,
        },
    }
    if kind == "hb0.2":
        require(
            source_dir is not None and probe is None and limits == PRODUCTION_LIMITS,
            "plan_kind_invalid",
        )
        require(
            _is_int(ticket_comment_id) and ticket_comment_id > 0, "plan_ticket_invalid"
        )
        plan["ticket"] = {"issue": ISSUE, "comment_id": ticket_comment_id}
        plan["input"] = {
            "source_dir": source_dir,
            "manifest_sha256": EXPECTED.manifest_sha256,
            "eligible_digest": ELIGIBLE_DIGEST,
            "prefix10_digest": EXPECTED.selection_digest,
            "prefix100_digest": PREFIX100_DIGEST,
            "eligible_games": EXPECTED.eligible_games,
            "planned_games": EXPECTED.planned_games,
        }
        plan["run_byte_limit"] = RUN_BYTE_LIMIT
        plan["runner"] = "adapter"
    else:
        require(source_dir is None and probe in PROBES, "plan_kind_invalid")
        plan["probe"] = probe
        plan["runner"] = "synthetic"
    return plan


def _check_path(value, reason: str) -> None:
    require(
        type(value) is str
        and value.startswith("/")
        and "\x00" not in value
        and len(value) < 4096,
        reason,
    )
    require(posixpath.normpath(value) == value, reason)


def validate_plan(data: bytes, approved_sha256: str) -> dict:
    """The plan must be canonical, match the approved digest and rebuild to itself."""
    require(
        type(approved_sha256) is str and SHA256.fullmatch(approved_sha256) is not None,
        "plan_digest_argument_invalid",
    )
    require(len(data) <= SMALL_FILE_CAP, "plan_over_cap")
    require(sha256_hex(data) == approved_sha256, "plan_digest_mismatch")
    plan = strict_loads(data, "plan_json_invalid")
    require(type(plan) is dict and canonical(plan) == data, "plan_not_canonical")
    require(
        plan.get("schema") == PLAN_SCHEMA and plan.get("kind") in PLAN_KINDS,
        "plan_schema_invalid",
    )
    for name in ("python", "evidence_dir"):
        _check_path(plan.get(name), "plan_path_invalid")
    launcher = plan.get("launcher")
    require(
        type(launcher) is dict and set(launcher) == {"path", "sha256", "revision"},
        "plan_schema_invalid",
    )
    _check_path(launcher["path"], "plan_path_invalid")
    require(
        type(launcher["sha256"]) is str
        and SHA256.fullmatch(launcher["sha256"]) is not None,
        "plan_schema_invalid",
    )
    require(
        type(launcher["revision"]) is str
        and SHA1.fullmatch(launcher["revision"]) is not None,
        "plan_schema_invalid",
    )
    require(
        type(plan.get("unit")) is str and UNIT_NAME.fullmatch(plan["unit"]) is not None,
        "plan_unit_invalid",
    )
    require(type(plan.get("environment")) is dict, "plan_schema_invalid")
    limits_value = plan.get("limits")
    require(
        type(limits_value) is dict
        and set(limits_value) == set(Limits.__dataclass_fields__),
        "plan_limits_invalid",
    )
    try:
        limits = Limits(**limits_value)
    except TypeError:
        raise Stop("plan_limits_invalid") from None
    require(limits.to_value() == limits_value, "plan_limits_invalid")
    if plan["kind"] == "hb0.2":
        require(plan.get("unit") == PRODUCTION_UNIT, "plan_unit_invalid")
        _check_path(plan.get("input", {}).get("source_dir"), "plan_path_invalid")
        ticket = plan.get("ticket")
        require(type(ticket) is dict, "plan_ticket_invalid")
        rebuilt = build_plan(
            kind="hb0.2",
            evidence_dir=plan["evidence_dir"],
            unit=plan["unit"],
            python=plan["python"],
            launcher_path=launcher["path"],
            launcher_sha256=launcher["sha256"],
            launcher_revision=launcher["revision"],
            environment=plan["environment"],
            source_dir=plan["input"]["source_dir"],
            ticket_comment_id=ticket.get("comment_id"),
        )
    else:
        rebuilt = build_plan(
            kind="rehearsal",
            evidence_dir=plan["evidence_dir"],
            unit=plan["unit"],
            python=plan["python"],
            launcher_path=launcher["path"],
            launcher_sha256=launcher["sha256"],
            launcher_revision=launcher["revision"],
            environment=plan["environment"],
            probe=plan.get("probe"),
            limits=limits,
        )
    require(rebuilt == plan, "plan_does_not_rebuild")
    return plan


def plan_limits(plan: dict) -> Limits:
    return Limits(**plan["limits"])


# ---------------------------------------------------------------------------
# Environment identity (measured the same way by `plan`, `check` and the service)
# ---------------------------------------------------------------------------


def git_blob_sha1(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\x00" % len(data) + data).hexdigest()  # noqa: S324 - git id


def _record_hash(value: str) -> str | None:
    if not value:
        return None
    algorithm, _, digest = value.partition("=")
    require(algorithm == "sha256" and digest, "record_hash_invalid")
    padded = digest + "=" * (-len(digest) % 4)
    try:
        return base64.urlsafe_b64decode(padded).hex()
    except ValueError:
        raise Stop("record_hash_invalid") from None


def _read_bounded(path: Path, cap: int, reason: str) -> bytes:
    status = os.lstat(path)
    require(stat.S_ISREG(status.st_mode) and status.st_size <= cap, reason)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    descriptor = os.open(path, flags)
    try:
        chunks, total = [], 0
        while True:
            chunk = os.read(descriptor, min(1 << 20, cap + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            require(total <= cap, reason)
    finally:
        os.close(descriptor)
    return b"".join(chunks)


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _dist_infos(site: Path) -> dict[str, Path]:
    found = {}
    for entry in sorted(os.listdir(site)):
        if entry.endswith(".dist-info"):
            path = site / entry
            metadata = _read_bounded(
                path / "METADATA", 4 * MIB, "dist_metadata_invalid"
            ).decode("utf-8", "replace")
            name = None
            for line in metadata.splitlines():
                if line.startswith("Name:"):
                    name = _normalize(line.split(":", 1)[1].strip())
                    break
            require(name is not None and name not in found, "dist_metadata_invalid")
            found[name] = path
    return found


def verify_record(site: Path, dist_info: Path, venv_root: Path) -> tuple[str, int]:
    """Every installed file listed in RECORD exists and matches its hash.

    Unhashed entries are allowed only for RECORD itself and compiled bytecode. A listed
    path must stay inside the venv. Returns (RECORD sha256, verified file count).
    """
    record_bytes = _read_bounded(dist_info / "RECORD", 8 * MIB, "record_invalid")
    rows = list(csv.reader(io.StringIO(record_bytes.decode("utf-8"))))
    verified = 0
    root = os.path.realpath(venv_root)
    for row in rows:
        require(len(row) == 3, "record_invalid")
        relative, hashed, _size = row
        target = os.path.realpath(os.path.join(site, relative))
        require(os.path.commonpath([root, target]) == root, "record_path_outside_venv")
        digest = _record_hash(hashed)
        if digest is None:
            require(
                Path(relative).name == "RECORD"
                and Path(relative).parent.name == dist_info.name
                or relative.endswith(".pyc"),
                "record_unhashed_entry",
            )
            continue
        require(_file_sha256(Path(target)) == digest, "record_hash_mismatch")
        verified += 1
    return sha256_hex(record_bytes), verified


def _file_sha256(path: Path) -> str:
    """Streamed SHA-256 of a regular file (bounded memory under RLIMIT_DATA)."""
    status = os.lstat(path)
    require(stat.S_ISREG(status.st_mode), "record_file_invalid")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    descriptor = os.open(path, flags)
    digest = hashlib.sha256()
    try:
        while chunk := os.read(descriptor, 1 << 20):
            digest.update(chunk)
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _direct_url(dist_info: Path):
    path = dist_info / "direct_url.json"
    if not os.path.lexists(path):
        return None
    value = strict_loads(
        _read_bounded(path, 64 * 1024, "direct_url_invalid"), "direct_url_invalid"
    )
    require(type(value) is dict, "direct_url_invalid")
    dir_info = value.get("dir_info")
    require(
        not (type(dir_info) is dict and dir_info.get("editable")), "editable_install"
    )
    return value


def measure_environment(site: Path, venv_root: Path, native_wheel: Path | None) -> dict:
    """Fingerprint of the installed environment. Fails closed on any inconsistency."""
    infos = _dist_infos(site)
    for name in REQUIRED_DISTRIBUTIONS:
        require(name in infos, "required_distribution_missing")
    pth = {}
    for entry in sorted(os.listdir(site)):
        if entry.endswith(".pth"):
            require(not entry.startswith("__editable__"), "editable_install")
            pth[entry] = sha256_hex(_read_bounded(site / entry, 1 * MIB, "pth_invalid"))
    distributions = {}
    for name, dist_info in sorted(infos.items()):
        version = dist_info.name[: -len(".dist-info")].rsplit("-", 1)[-1]
        record_sha, verified = verify_record(site, dist_info, venv_root)
        direct = _direct_url(dist_info)
        distributions[name] = {
            "version": version,
            "record_sha256": record_sha,
            "files_verified": verified,
            "direct_url": direct,
        }
    for name, (url, commit) in VCS_REVISIONS.items():
        direct = distributions[name]["direct_url"]
        require(direct is not None, "vcs_identity_missing")
        if "vcs_info" in direct:
            require(
                direct.get("url") == url
                and direct["vcs_info"].get("commit_id") == commit,
                "vcs_revision_mismatch",
            )
        else:
            # An archive install says nothing about the repository or the commit it was
            # built from: only a ledger entry (wheel sha256, repository, commit) binds it.
            archive = direct.get("archive_info")
            hashes = archive.get("hashes") if type(archive) is dict else None
            wheel_sha = hashes.get("sha256") if type(hashes) is dict else None
            entry = VCS_WHEEL_LEDGER.get(name)
            require(
                entry is not None
                and entry[1:] == (url, commit)
                and wheel_sha == entry[0],
                "vcs_identity_unbound",
            )
    for relative, blob in ADAPTER_BLOBS.items():
        data = _read_bounded(site / relative, 8 * MIB, "adapter_file_missing")
        require(git_blob_sha1(data) == blob, "adapter_blob_mismatch")
    native = {"wheel": None}
    if native_wheel is not None:
        wheel_bytes = _read_bounded(native_wheel, 64 * MIB, "native_wheel_invalid")
        require(
            native_wheel.name == NATIVE_WHEEL_NAME
            and sha256_hex(wheel_bytes) == NATIVE_WHEEL_SHA256,
            "native_wheel_mismatch",
        )
        with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as archive:
            records = [n for n in archive.namelist() if n.endswith(".dist-info/RECORD")]
            require(len(records) == 1, "native_wheel_invalid")
            wheel_rows = list(
                csv.reader(io.StringIO(archive.read(records[0]).decode("utf-8")))
            )
        installed_rows = list(
            csv.reader(
                io.StringIO(
                    _read_bounded(
                        infos[NATIVE_DISTRIBUTION] / "RECORD", 8 * MIB, "record_invalid"
                    ).decode("utf-8")
                )
            )
        )
        installed = {row[0]: row[1] for row in installed_rows if len(row) == 3}
        compared = 0
        for row in wheel_rows:
            require(len(row) == 3, "native_wheel_invalid")
            if not row[1]:
                continue
            require(
                installed.get(row[0]) == row[1], "native_install_differs_from_wheel"
            )
            compared += 1
        require(compared > 0, "native_wheel_invalid")
        native = {
            "wheel": NATIVE_WHEEL_NAME,
            "wheel_sha256": NATIVE_WHEEL_SHA256,
            "files_compared": compared,
        }
    return {"distributions": distributions, "pth": pth, "native": native}


IDENTITY_PROBE = """
import json, os, sys, sysconfig
import _lisjong_native as n
import lisjong_arena.riichilab_hb0_feasibility.__main__ as m
print(json.dumps({
 "python_version": "%d.%d.%d" % sys.version_info[:3],
 "implementation": sys.implementation.name,
 "gil_disabled": bool(sysconfig.get_config_var("Py_GIL_DISABLED")),
 "prefix": sys.prefix,
 "purelib": sysconfig.get_paths()["purelib"],
 "platlib": sysconfig.get_paths()["platlib"],
 "path": sys.path,
 "native": {"source_revision": getattr(n, "SOURCE_REVISION", None),
            "api_version": getattr(n, "API_VERSION", None),
            "scoring_api_version": getattr(n, "SCORING_API_VERSION", None),
            "file": os.path.realpath(n.__file__)},
 "runner_file": os.path.realpath(m.__file__),
 "runner_schema": getattr(m, "OUTPUT_SCHEMA", None),
}, sort_keys=True))
"""


def check_probe(document, site: Path) -> dict:
    """The interpreter, native module and runner the run will use."""
    reason = "identity_probe_invalid"
    require(type(document) is dict, reason)
    require(document.get("python_version") == PYTHON_VERSION, "python_version_mismatch")
    require(
        document.get("implementation") == "cpython"
        and document.get("gil_disabled") is False,
        "python_build_mismatch",
    )
    site_text = str(site)
    require(
        document.get("purelib") == site_text and document.get("platlib") == site_text,
        "site_packages_mismatch",
    )
    paths = document.get("path")
    require(type(paths) is list and all(type(p) is str for p in paths), reason)
    require("" not in paths and site_text in paths, "sys_path_unexpected")
    native = document.get("native")
    require(type(native) is dict, reason)
    require(
        native.get("source_revision") == LISJONG_REVISION, "native_revision_mismatch"
    )
    require(native.get("api_version") == NATIVE_API_VERSION, "native_api_mismatch")
    require(
        native.get("scoring_api_version") == NATIVE_SCORING_API_VERSION,
        "native_api_mismatch",
    )
    real_site = os.path.realpath(site_text)
    for value in (native.get("file"), document.get("runner_file")):
        require(
            type(value) is str and value.startswith("/"), "import_outside_site_packages"
        )
        require(
            os.path.commonpath([real_site, value]) == real_site,
            "import_outside_site_packages",
        )
    runner = os.path.join(
        real_site, ADAPTER_PACKAGE, "riichilab_hb0_feasibility", "__main__.py"
    )
    require(document.get("runner_file") == runner, "runner_file_unexpected")
    require(document.get("runner_schema") == OUTPUT_SCHEMA, "runner_schema_mismatch")
    return {
        "python_version": document["python_version"],
        "native_source_revision": native["source_revision"],
        "native_api_version": native["api_version"],
        "native_scoring_api_version": native["scoring_api_version"],
    }


def site_packages(python: str) -> tuple[Path, Path]:
    """venv root and its site-packages for the fixed CPython 3.14 layout."""
    venv = Path(python).parent.parent
    return venv, venv / "lib" / "python3.14" / "site-packages"


# ---------------------------------------------------------------------------
# Clocks and the in-service watch
# ---------------------------------------------------------------------------


def clocks() -> dict:
    return {
        "raw": time.clock_gettime(time.CLOCK_MONOTONIC_RAW),
        "monotonic": time.clock_gettime(time.CLOCK_MONOTONIC),
        "boottime": time.clock_gettime(time.CLOCK_BOOTTIME),
        "utc": time.time(),
    }


class ClockCheck:
    """RAW time since the origin; a gap, a suspend or a UTC jump is a Stop (S2 rules)."""

    def __init__(self, origin: dict) -> None:
        self.origin = origin
        self.last = origin
        self.max_gap = self.max_suspend = self.max_utc_step = self.max_utc_drift = 0.0

    def elapsed(self, sample: dict) -> float:
        return sample["raw"] - self.origin["raw"]

    def observe(self, sample: dict) -> float:
        gap = sample["raw"] - self.last["raw"]
        require(gap >= 0, "clock_backward")
        suspend = (sample["boottime"] - sample["monotonic"]) - (
            self.origin["boottime"] - self.origin["monotonic"]
        )
        utc_now = sample["utc"] - sample["raw"]
        utc_last = self.last["utc"] - self.last["raw"]
        utc_origin = self.origin["utc"] - self.origin["raw"]
        step = abs(utc_now - utc_last)
        drift = abs(utc_now - utc_origin)
        elapsed = self.elapsed(sample)
        self.max_gap = max(self.max_gap, gap)
        self.max_suspend = max(self.max_suspend, abs(suspend))
        self.max_utc_step = max(self.max_utc_step, step)
        self.max_utc_drift = max(self.max_utc_drift, drift)
        self.last = sample
        require(gap <= MAX_GAP, "watch_gap")
        require(abs(suspend) <= MAX_SUSPEND, "suspend_detected")
        require(step <= MAX_UTC_STEP, "utc_step")
        require(
            drift <= MAX_UTC_DRIFT[0] + MAX_UTC_DRIFT[1] * max(elapsed, 0.0),
            "utc_drift",
        )
        return elapsed

    def summary(self) -> dict:
        return {
            "max_gap": round(self.max_gap, 3),
            "max_suspend": round(self.max_suspend, 3),
            "max_utc_step": round(self.max_utc_step, 3),
            "max_utc_drift": round(self.max_utc_drift, 3),
        }


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError, UnicodeDecodeError:
        return None


def flat_counters(text: str | None) -> dict | None:
    if text is None:
        return None
    try:
        return {
            key: int(value)
            for key, value in (line.split() for line in text.splitlines())
        }
    except ValueError:
        return None


def network_interfaces() -> list[str]:
    return sorted(os.listdir("/sys/class/net"))


def own_cgroup() -> Path:
    text = read_text(Path("/proc/self/cgroup"))
    require(
        text is not None and text.startswith("0::/") and "\n" not in text,
        "cgroup_unreadable",
    )
    return CGROUP_ROOT / text[len("0::/") :]


def cgroup_snapshot(group: Path) -> dict:
    events = flat_counters(read_text(group / "memory.events"))
    cpu = flat_counters(read_text(group / "cpu.stat"))
    procs = read_text(group / "cgroup.procs")
    populated = flat_counters(read_text(group / "cgroup.events"))
    swap_peak = read_text(group / "memory.swap.peak")
    peak = read_text(group / "memory.peak")
    return {
        "memory_max": read_text(group / "memory.max"),
        "memory_swap_max": read_text(group / "memory.swap.max"),
        "cpu_max": read_text(group / "cpu.max"),
        "pids_max": read_text(group / "pids.max"),
        "memory_peak": int(peak) if peak is not None and peak.isdigit() else None,
        "memory_swap_peak": int(swap_peak)
        if swap_peak is not None and swap_peak.isdigit()
        else None,
        "memory_events": None
        if events is None
        else {k: events.get(k) for k in EVENT_KEYS},
        "cpu_usage_usec": None if cpu is None else cpu.get("usage_usec"),
        "procs": None if procs is None else [int(p) for p in procs.split()],
        "populated": None if populated is None else populated.get("populated"),
    }


def check_limits_live(snapshot: dict, limits: Limits) -> None:
    """Before any input is read: the systemd limits are in force on our own cgroup."""
    require(snapshot["memory_max"] == str(limits.memory_max), "memory_max_not_live")
    require(snapshot["memory_swap_max"] == "0", "swap_max_not_live")
    require(snapshot["cpu_max"] == CPU_MAX, "cpu_max_not_live")
    require(snapshot["pids_max"] == str(limits.tasks_max), "tasks_max_not_live")
    require(snapshot["memory_peak"] is not None, "memory_peak_unreadable")
    require(snapshot["memory_swap_peak"] is not None, "swap_peak_unreadable")
    require(snapshot["memory_swap_peak"] == 0, "swap_used")
    events = snapshot["memory_events"]
    require(
        events is not None
        and all(events.get(k) == 0 for k in EVENT_KEYS if k != "oom_group_kill"),
        "memory_events_nonzero",
    )
    require(snapshot["cpu_usage_usec"] is not None, "cpu_stat_unreadable")


class Watch:
    """Samples clocks and the cgroup every TICK and latches the first Stop reason."""

    def __init__(
        self, limits: Limits, group: Path | None, emit_event, origin: dict | None = None
    ) -> None:
        self.limits = limits
        self.group = group
        self.emit_event = emit_event
        self.clock = ClockCheck(origin or clocks())
        self.reason: str | None = None
        self.deadline = limits.self_stop_deadline
        self.warnings: list[str] = []
        self.ticks = 0
        self.last_snapshot: dict | None = None
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def elapsed(self) -> float:
        return self.clock.elapsed(clocks())

    def latch(self, reason: str) -> None:
        with self.lock:
            if self.reason is None:
                self.reason = reason

    def warn(self, code: str) -> None:
        with self.lock:
            if code in self.warnings:
                return
            self.warnings.append(code)
        self.emit_event(
            {"kind": "warning", "code": code, "t": round(self.elapsed(), 3)}
        )

    def tick(self) -> None:
        try:
            elapsed = self.clock.observe(clocks())
        except Stop as stop:
            self.latch(stop.reason)
            return
        self.ticks += 1
        limits = self.limits
        if elapsed >= self.deadline:
            self.latch("deadline")
        if elapsed >= WARNING_FRACTION * limits.self_stop_deadline:
            self.warn("time_over_80_percent")
        if self.group is None:
            return
        snapshot = cgroup_snapshot(self.group)
        self.last_snapshot = snapshot
        events = snapshot["memory_events"]
        if events is None or any(events.get(k) for k in ("max", "oom", "oom_kill")):
            self.latch("memory_event")
        cpu = snapshot["cpu_usage_usec"]
        if cpu is None:
            self.latch("cpu_stat_unreadable")
        else:
            if cpu >= limits.self_stop_deadline * 1e6:
                self.latch("cpu_limit")
            if cpu >= WARNING_FRACTION * limits.service_cpu_limit * 1e6:
                self.warn("cpu_over_80_percent")
        peak = snapshot["memory_peak"]
        if peak is None:
            self.latch("memory_peak_unreadable")
        elif peak >= WARNING_FRACTION * limits.memory_max:
            self.warn("memory_over_80_percent")
        if snapshot["memory_swap_peak"] != 0:
            self.latch("swap_used")

    def _run(self) -> None:
        while not self.done.is_set():
            self.tick()
            self.done.wait(TICK)

    def stop(self) -> None:
        self.done.set()
        self.thread.join(timeout=5)


# ---------------------------------------------------------------------------
# The service (inside the unit)
# ---------------------------------------------------------------------------


class Output:
    """The service stdout (opened by systemd, LimitFSIZE-bounded): framed records only."""

    def __init__(self, stream, normal_cap: int) -> None:
        self.stream = stream
        self.normal_cap = normal_cap
        self.written = 0
        self.lock = threading.Lock()

    def frame(self, kind: str, payload: bytes, *, final: bool = False) -> None:
        data = encode_frame(kind, payload)
        with self.lock:
            if not final:
                require(
                    self.written + len(data) <= self.normal_cap, "stdout_normal_budget"
                )
            self.stream.write(data)
            self.stream.flush()
            self.written += len(data)

    def event(self, value: dict) -> None:
        try:
            self.frame("event", canonical(value))
        except Stop, OSError:
            pass


def _child_environment() -> dict:
    return {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "HOME": "/tmp",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _kill_others(group: Path | None) -> None:
    """SIGKILL every other process of our cgroup and wait until only we remain."""
    if group is None:
        return
    me = os.getpid()
    limit = time.monotonic() + 10
    while time.monotonic() < limit:
        procs = read_text(group / "cgroup.procs")
        others = [int(p) for p in (procs or "").split() if int(p) != me]
        if not others:
            return
        for pid in others:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.05)


class Child:
    """One child with bounded pipes. Over-cap output, a deadline or a latched watch kill it."""

    def __init__(
        self,
        argv,
        *,
        watch: Watch,
        deadline: float,
        stdout_cap: int,
        stderr_cap: int,
        stderr_sink,
        cwd: str,
    ) -> None:
        self.argv = argv
        self.watch = watch
        self.deadline = deadline
        self.stdout_cap = stdout_cap
        self.stderr_cap = stderr_cap
        self.stderr_sink = stderr_sink
        self.cwd = cwd
        self.stdout = bytearray()
        self.overflow: str | None = None
        self.stderr_bytes = 0

    def _pump_stdout(self, pipe) -> None:
        while True:
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk:
                return
            if len(self.stdout) + len(chunk) > self.stdout_cap:
                self.overflow = self.overflow or "child_stdout_over_cap"
                continue
            self.stdout.extend(chunk)

    def _pump_stderr(self, pipe) -> None:
        while True:
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk:
                return
            if self.stderr_bytes + len(chunk) > self.stderr_cap:
                self.overflow = self.overflow or "child_stderr_over_cap"
                continue
            self.stderr_bytes += len(chunk)
            try:
                self.stderr_sink.write(chunk)
                self.stderr_sink.flush()
            except OSError:
                self.overflow = self.overflow or "stderr_write_failed"

    def run(self) -> int | None:
        require(self.watch.elapsed() < self.deadline, "no_time_before_child")
        process = subprocess.Popen(
            self.argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            env=_child_environment(),
            close_fds=True,
            start_new_session=True,
        )
        pumps = [
            threading.Thread(
                target=self._pump_stdout, args=(process.stdout,), daemon=True
            ),
            threading.Thread(
                target=self._pump_stderr, args=(process.stderr,), daemon=True
            ),
        ]
        for pump in pumps:
            pump.start()
        reason = None
        while process.poll() is None:
            if self.watch.reason is not None:
                reason = self.watch.reason
            elif self.overflow is not None:
                reason = self.overflow
            elif self.watch.elapsed() >= self.deadline:
                reason = "phase_deadline"
            if reason is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                _kill_others(self.watch.group)
                break
            time.sleep(0.05)
        process.wait()
        # A grandchild could still hold a pipe open: it dies with the rest of the group.
        _kill_others(self.watch.group)
        for pump in pumps:
            pump.join(timeout=5)
        if any(pump.is_alive() for pump in pumps):
            reason = reason or "child_pipe_held_open"
        else:
            process.stdout.close()
            process.stderr.close()
        if reason is None and self.overflow is not None:
            reason = self.overflow
        if reason is None and self.watch.reason is not None:
            reason = self.watch.reason
        if reason is None and self.watch.elapsed() >= self.deadline:
            reason = "phase_deadline"
        require(reason is None, reason or "child_failed")
        return process.returncode


def mount_read_only(path: str | Path) -> bool:
    """True only when the mount holding `path` is read-only. No write is attempted."""
    try:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except OSError:
        return False


def tmpfs_size(directory: str, mountinfo: str | None = None) -> int | None:
    """The size= of the tmpfs mounted exactly at `directory`, or None."""
    text = Path("/proc/self/mountinfo").read_text() if mountinfo is None else mountinfo
    for line in text.splitlines():
        parts = line.split(" - ")
        fields = parts[0].split()
        if (
            len(parts) == 2
            and len(fields) > 4
            and fields[4] == directory
            and parts[1].split()[0] == "tmpfs"
        ):
            for option in parts[1].split()[2].split(","):
                if option.startswith("size="):
                    value = option[len("size=") :]
                    scale = {"k": 1024, "m": MIB, "g": GIB}.get(value[-1:].lower(), 1)
                    return int(value.rstrip("kKmMgG")) * scale
    return None


def _fill_created(
    directory: Path, prefix: str, file_cap: int, created: list[Path]
) -> tuple[int, str]:
    """Write files until the kernel stops it. Every file made is recorded in `created`."""
    total, index, block = 0, 0, b"\0" * 65536
    while True:
        path = directory / f"{prefix}-{index}"
        try:
            with open(path, "xb") as stream:
                created.append(path)
                written = 0
                while written < file_cap:
                    stream.write(block)
                    stream.flush()
                    written += len(block)
                    total += len(block)
        except OSError as error:
            return total, errno.errorcode.get(error.errno, "other")
        index += 1
        if index > 4096:
            return total, "no_limit"


def _remove_created(created: list[Path]) -> None:
    """Remove only what this probe made. Nothing else is listed or touched."""
    for path in created:
        try:
            path.unlink()
        except OSError:
            pass
    created.clear()


def isolation_checks(plan: dict, limits: Limits) -> dict:
    """Rehearsal probe: what the unit can and cannot do (run inside the unit).

    R1: this probe never writes to anything that is not proven private. The places that
    must be read-only are judged from the mount flags (statvfs), with no write attempt and
    no directory listing. The writing part runs only after `WORK` and `/tmp` are shown to
    be tmpfs of the expected size and to be empty; it removes only the files it created.
    """
    import socket

    checks = {}
    checks["network_only_lo"] = network_interfaces() == ["lo"]
    for name, family in (
        ("socket_inet_denied", socket.AF_INET),
        ("socket_unix_denied", socket.AF_UNIX),
    ):
        try:
            socket.socket(family, socket.SOCK_STREAM).close()
            checks[name] = False
        except OSError:
            checks[name] = True

    evidence = Path(plan["evidence_dir"])
    checks["evidence_dir_read_only"] = mount_read_only(evidence)
    checks["evidence_parent_read_only"] = mount_read_only(evidence.parent)
    checks["launcher_dir_read_only"] = mount_read_only(
        Path(plan["launcher"]["path"]).parent
    )
    checks["venv_read_only"] = mount_read_only(Path(plan["python"]).parent)
    home = os.environ.get("HOME")
    checks["home_read_only"] = home is not None and mount_read_only(home)
    # The run reads the Pilot directory from this filesystem. Only the mount flags of a
    # directory above it are read (no write, no listing), so no manifest or log is touched.
    checks["source_filesystem_reachable"] = os.path.isdir(SOURCE_FILESYSTEM_PROBE)
    checks["source_filesystem_read_only"] = mount_read_only(SOURCE_FILESYSTEM_PROBE)

    checks["work_is_tmpfs_of_size"] = tmpfs_size(WORK) == limits.work_size
    checks["tmp_is_tmpfs_of_size"] = tmpfs_size(TMP_DIR) == limits.tmp_size
    fill_names = (
        "single_file_bounded_by_fsize",
        "work_total_bounded_by_tmpfs",
        "tmp_total_bounded_by_tmpfs",
    )
    private = (
        checks["work_is_tmpfs_of_size"]
        and checks["tmp_is_tmpfs_of_size"]
        and not any(Path(WORK).iterdir())
        and not any(Path(TMP_DIR).iterdir())
    )
    if not private:
        # Not proven private and empty: nothing is written (R1).
        checks.update({name: False for name in fill_names})
        return checks
    created: list[Path] = []
    try:
        # One file stops at LimitFSIZE (EFBIG); many files stop at the tmpfs size (ENOSPC).
        single, single_error = _fill_created(
            Path(WORK), "single", limits.work_size * 4, created
        )
        checks["single_file_bounded_by_fsize"] = (
            single_error == "EFBIG" and single <= limits.fsize
        )
        _remove_created(created)
        total, total_error = _fill_created(
            Path(WORK), "many", max(limits.fsize // 2, 65536), created
        )
        checks["work_total_bounded_by_tmpfs"] = (
            total_error == "ENOSPC" and total <= limits.work_size
        )
        _remove_created(created)
        total, total_error = _fill_created(
            Path(TMP_DIR), "many", max(limits.fsize // 2, 65536), created
        )
        checks["tmp_total_bounded_by_tmpfs"] = (
            total_error == "ENOSPC" and total <= limits.tmp_size
        )
    finally:
        _remove_created(created)
    return checks


def synthetic_selection() -> dict:
    """Synthetic values with the fixed digests (no data is read)."""
    return {
        "eligible_games": EXPECTED.eligible_games,
        "excluded_any_seat_disconnected": EXPECTED.games_total
        - EXPECTED.eligible_games,
        "excluded_any_seat_penalized": 0,
        "excluded_games": EXPECTED.games_total - EXPECTED.eligible_games,
        "games_total": EXPECTED.games_total,
        "learning_split_membership": {"select": 2, "train": EXPECTED.planned_games - 2},
        "names_problem_games": 0,
        "planned_games": EXPECTED.planned_games,
        "selection_digest": EXPECTED.selection_digest,
    }


def synthetic_preflight() -> dict:
    return {
        "schema": OUTPUT_SCHEMA,
        "mode": "preflight",
        "stage": STAGE,
        "identity": EXPECTED.identity,
        "verdict": "PREFLIGHT_PASS",
        "stop_reason": None,
        "selection": synthetic_selection(),
        "raw_stat": {"regular_size_match": EXPECTED.planned_games},
        "bytes": {
            "max_game_charged": 0,
            "run_charged": 388336 * 2,
            "run_limit": PREFLIGHT_BYTE_LIMIT,
            "upper_bound_charged": 0,
            "warnings": [],
        },
    }


def synthetic_run(*, hold: bool = False) -> dict:
    """A COMPLETED run document with consistent synthetic counts (no data is read)."""
    seat_d = {"0": 50, "1": 40, "2": 45, "3": 55}
    total = sum(seat_d.values())
    seat_o = {s: 3 * d for s, d in seat_d.items()}
    unavailable_by_seat = {
        s: (seat_o[s] // 10 if hold and s == "2" else 1) for s in SEATS
    }
    by_seat = {}
    for seat in SEATS:
        exact = seat_o[seat] - unavailable_by_seat[seat]
        by_seat[seat] = {
            "all_rows": seat_o[seat],
            "positive": exact // 3,
            "negative": exact - exact // 3,
            "unavailable": unavailable_by_seat[seat],
        }
    positive = sum(r["positive"] for r in by_seat.values())
    negative = sum(r["negative"] for r in by_seat.values())
    unavailable = sum(unavailable_by_seat.values())
    selection = synthetic_selection()
    rounds = 80
    return {
        "schema": OUTPUT_SCHEMA,
        "stage": STAGE,
        "identity": EXPECTED.identity,
        "verdict": "COMPLETED",
        "stop_reason": None,
        "selection": selection,
        "progress": {
            "planned_games": 10,
            "started_games": 10,
            "completed_games": 10,
            "not_started_games": 0,
        },
        "bytes": {
            "max_game_charged": 100000,
            "run_charged": 1000000,
            "run_limit": RUN_BYTE_LIMIT,
            "upper_bound_charged": 0,
            "warnings": [],
        },
        "audit": {
            "use": AUDIT_USE,
            "stop_phase": None,
            "selection": selection,
            "completed_games": {
                "games": 10,
                "rounds": rounds,
                "decisions": total,
                "opponent_rows": 3 * total,
                "decisions_by_observer_seat": dict(seat_d),
            },
            "stopped_game": None,
            "unknown": {
                "selection_unknown": False,
                "not_started_games": 0,
                "stopped_game_denominators": False,
            },
        },
        "results": {
            "denominators": {
                "games": 10,
                "rounds": rounds,
                "decisions": total,
                "opponent_rows": 3 * total,
                "decisions_by_observer_seat": dict(seat_d),
                "opponent_rows_by_observer_seat": dict(seat_o),
            },
            "validation_totals": {"rounds": rounds, "tsumo": 500},
            "start_game": {"game_mode_present": 10, "game_mode_absent": 0},
            "decision_slices": {"turn_discard": total},
            "surfaces": {
                "player_safe_snapshot": {
                    "all_decisions": total,
                    "exact_decisions": total,
                    "known_unsupported_decisions": 0,
                    "game_rejected_decisions": 0,
                    "unknown_decisions": 0,
                    "exact_decisions_by_observer_seat": dict(seat_d),
                },
                "hidden_counts_red": {
                    "all_rows": 3 * total,
                    "exact_rows": 3 * total,
                    "exact_rows_by_observer_seat": dict(seat_o),
                },
                "structural_wait": {
                    "all_rows": 3 * total,
                    "stable_rows": positive + negative,
                    "exact_rows": positive + negative,
                    "positive_rows": positive,
                    "negative_rows": negative,
                    "unavailable_rows": {"unstable_hand_size": unavailable},
                    "by_observer_seat": by_seat,
                },
                "wait_mechanisms": {
                    "rows": positive + negative,
                    "rows_with_mechanism": {name: 1 for name in WAIT_MECHANISMS},
                },
            },
            "strata": {
                "category_turn": {
                    "open/13+": {"positive": {"rows": 3, "episodes": 2, "uuids": 1}}
                }
            },
            "category_episodes": {
                category: {
                    f"{status}_{unit}": 1
                    if (category, status) == ("open", "positive")
                    else 0
                    for status in ("positive", "negative", "unavailable")
                    for unit in ("episodes", "uuids")
                }
                for category in CATEGORIES
            },
            "riichi_accepted_support": {
                "positive_episodes": 1,
                "positive_uuids": 1,
                "zero_wait": {"rows": 0, "episodes": 0, "uuids": 0},
                "wait_classes": {
                    name: {"episodes": 0, "uuids": 0} for name in WAIT_CLASSES
                },
                "shapes": {name: {"episodes": 0, "uuids": 0} for name in SHAPES},
                "tiles_low_support": dict.fromkeys(TILE_LABELS, 0),
            },
            "red_five": {
                suit: {
                    state: {"rows": 1, "episodes": 1, "uuids": 1}
                    for state in ("holding", "not_holding")
                }
                for suit in ("m", "p", "s")
            },
        },
    }


def fake_runner(arguments) -> int:
    """Rehearsal stand-in for the adapter CLI. Synthetic output; reads no data."""
    behavior = arguments.behavior
    if behavior == "busy":
        while True:
            pass
    if behavior == "oom":
        hog = []
        while True:
            hog.append(bytearray(16 * MIB))
    if behavior == "spawn":
        code = "import os\nos.setsid()\nwhile True:\n    pass\n"
        subprocess.Popen([sys.executable, "-I", "-B", "-c", code], close_fds=True)
        time.sleep(3600)
    if behavior == "slow":
        time.sleep(4)
    if arguments.mode == "preflight":
        document = synthetic_preflight()
        if behavior == "preflight_stop":
            document.update(verdict="STOP", stop_reason="file_missing")
        sys.stdout.write(canonical(document).decode("ascii"))
        return 0 if document["verdict"] == "PREFLIGHT_PASS" else 2
    data = canonical(synthetic_run(hold=behavior == "hold"))
    output = Path(arguments.output)
    partial = output.with_name(f".{output.name}.partial")
    with open(partial, "xb") as stream:
        stream.write(data)
    os.link(partial, output)
    os.unlink(partial)
    summary = {
        "output_sha256": sha256_hex(data),
        "stop_reason": None,
        "verdict": "COMPLETED",
    }
    sys.stdout.write(canonical(summary).decode("ascii"))
    return 0


# probe: (preflight behavior, run behavior, launcher fault)
PROBE_PLAN = {
    "normal": ("normal", "normal", None),
    "hold": ("normal", "hold", None),
    "preflight_stop": ("preflight_stop", "normal", None),
    "late_deadline": ("normal", "slow", None),
    "late_exit": ("normal", "normal", "sleep_after_launch"),
    "runtime_timeout": ("normal", "busy", None),
    "launcher_kill": ("normal", "spawn", "kill_self"),
    "oom": ("normal", "oom", None),
    "isolation": ("normal", "normal", "isolation"),
    "stdout_fsize": ("normal", "normal", "fill_stdout"),
}
_PROBE_BASE = Limits(
    memory_max=512 * MIB,
    runtime_max_sec=60,
    timeout_stop_sec=5,
    preflight_deadline=40.0,
    run_deadline=45.0,
    readback_deadline=50.0,
    self_stop_deadline=55.0,
    service_cpu_limit=60.0,
    service_wall_limit=60.0,
    fsize=4 * MIB,
    stdout_normal=3 * MIB,
    work_size=8 * MIB,
    tmp_size=4 * MIB,
    probe_stdout_cap=1 * MIB,
    child_stderr_cap=1 * MIB,
    identity_deadline=30.0,
)


def probe_limits(probe: str) -> Limits:
    """Small fixed test values per probe (rehearsal only)."""
    import dataclasses

    changes = {
        "late_deadline": {"readback_deadline": 3.0},
        "late_exit": {
            "self_stop_deadline": 20.0,
            "service_wall_limit": 20.0,
            "runtime_max_sec": 40,
        },
        "runtime_timeout": {"runtime_max_sec": 20, "timeout_stop_sec": 2},
        "oom": {"memory_max": 256 * MIB},
    }.get(probe, {})
    return dataclasses.replace(_PROBE_BASE, **changes)


def runner_commands(plan: dict, launcher_path: str) -> tuple[list[str], list[str]]:
    python = plan["python"]
    if plan["runner"] == "adapter":
        source = plan["input"]["source_dir"]
        base = [python, "-I", "-B", "-m", ADAPTER_MODULE]
        limit = str(plan["run_byte_limit"])
        return (
            base + ["preflight", "--source-dir", source, "--stage", STAGE],
            base
            + [
                "run",
                "--source-dir",
                source,
                "--stage",
                STAGE,
                "--run-byte-limit",
                limit,
                "--output",
                f"{WORK}/run.json",
            ],
        )
    pre, run, _ = PROBE_PLAN[plan["probe"]]
    base = [python, "-I", "-B", launcher_path, "fake-runner"]
    return (
        base + ["preflight", "--behavior", pre],
        base + ["run", "--behavior", run, "--output", f"{WORK}/run.json"],
    )


def _environment_part(environment: dict) -> dict:
    return {key: environment[key] for key in ("distributions", "pth", "native")}


def serve(arguments, stdout=None, stderr=None) -> int:
    """The launcher inside the unit. Exit 0 only with a complete PASS or HOLD record."""
    origin = clocks()
    out = Output(
        stdout if stdout is not None else sys.stdout.buffer,
        PRODUCTION_LIMITS.stdout_normal,
    )
    err = stderr if stderr is not None else sys.stderr.buffer
    evidence = Path(arguments.evidence)
    invocation = os.environ.get("INVOCATION_ID", "")
    record = {
        "schema": LAUNCH_SCHEMA,
        "plan_sha256": arguments.plan_sha256,
        "invocation_id": invocation,
        "kind": None,
        "verdict": "STOP",
        "stop_reason": None,
        "hold_reasons": [],
        "checks": {},
        "phases": {},
        "preflight_sha256": None,
        "run_summary_sha256": None,
        "run_output_sha256": None,
        "coverage": None,
        "warnings": [],
    }
    watch = None
    limits = None
    group = None
    fault = None
    try:
        begin = {
            "schema": FRAME_SCHEMA,
            "plan_sha256": arguments.plan_sha256,
            "invocation_id": invocation,
        }
        out.frame("begin", canonical(begin))
        require(
            re.fullmatch(r"[0-9a-f]{32}", invocation) is not None,
            "invocation_id_invalid",
        )
        plan_bytes = _read_bounded(
            evidence / "plan.json", SMALL_FILE_CAP, "plan_unreadable"
        )
        plan = validate_plan(plan_bytes, arguments.plan_sha256)
        limits = plan_limits(plan)
        out.normal_cap = limits.stdout_normal
        record["kind"] = plan["kind"]
        require(str(evidence) == plan["evidence_dir"], "evidence_dir_mismatch")
        launcher_path = os.path.realpath(__file__)
        require(launcher_path == plan["launcher"]["path"], "launcher_path_mismatch")
        launcher_bytes = _read_bounded(
            Path(launcher_path), 4 * MIB, "launcher_unreadable"
        )
        require(
            sha256_hex(launcher_bytes) == plan["launcher"]["sha256"],
            "launcher_digest_mismatch",
        )
        group = own_cgroup()
        require(group.name == f"{plan['unit']}.service", "cgroup_unit_mismatch")
        snapshot = cgroup_snapshot(group)
        check_limits_live(snapshot, limits)
        require(snapshot["procs"] == [os.getpid()], "cgroup_not_exclusive")
        record["checks"]["limits_live_before_input"] = True
        require(network_interfaces() == ["lo"], "network_not_private")
        record["checks"]["network_only_lo"] = True
        # Before any input: the unit sits under the cap slice and WORK and /tmp really
        # are the tmpfs of the planned size (judged from the mount table, nothing written).
        require(CAP_SLICE in group.parts, "service_not_in_cap_slice")
        require(tmpfs_size(WORK) == limits.work_size, "work_not_private_tmpfs")
        require(tmpfs_size(TMP_DIR) == limits.tmp_size, "tmp_not_private_tmpfs")
        record["checks"]["cap_slice_member_and_private_tmpfs"] = True
        watch = Watch(limits, group, out.event, origin)
        watch.start()
        if plan["kind"] == "rehearsal":
            fault = PROBE_PLAN[plan["probe"]][2]
        if fault == "isolation":
            checks = isolation_checks(plan, limits)
            record["checks"].update(checks)
            require(all(checks.values()), "isolation_probe_failed")
            record["verdict"] = "PASS"
            return _finish(out, record, watch, limits)
        if fault == "fill_stdout":
            block = b"\0" * 65536
            try:
                while True:
                    out.stream.write(block)
                    out.stream.flush()
            except OSError as error:
                marker = (
                    f"stdout_fsize_{errno.errorcode.get(error.errno, 'other').lower()}"
                )
                # stderr is a separate file with its own room: the cause is left there.
                try:
                    err.write(marker.encode("ascii") + b"\n")
                    err.flush()
                except OSError, ValueError:
                    pass
                raise Stop(marker) from None

        if plan["runner"] == "adapter":
            # The Pilot directory is not listed under ReadOnlyPaths: its read-only state is
            # shown by the mount flags before any input is read (R1).
            require(
                mount_read_only(plan["input"]["source_dir"]), "source_not_read_only"
            )
            record["checks"]["source_read_only"] = True

        # identity: the installed environment and the interpreter / native / runner probe
        venv, site = site_packages(plan["python"])
        wheel = plan["environment"]["native_wheel_path"]
        measured = measure_environment(site, venv, Path(wheel) if wheel else None)
        require(
            measured == _environment_part(plan["environment"]), "environment_mismatch"
        )
        child = Child(
            [plan["python"], "-I", "-B", "-c", IDENTITY_PROBE],
            watch=watch,
            deadline=limits.identity_deadline,
            stdout_cap=limits.probe_stdout_cap,
            stderr_cap=limits.child_stderr_cap,
            stderr_sink=err,
            cwd=WORK,
        )
        require(child.run() == 0, "identity_probe_failed")
        probe = check_probe(
            strict_loads(bytes(child.stdout), "identity_probe_invalid"), site
        )
        require(probe == plan["environment"]["probe"], "identity_probe_mismatch")
        record["checks"]["environment_identity"] = True
        record["phases"]["identity"] = {"end": round(watch.elapsed(), 3)}

        preflight_argv, run_argv = runner_commands(plan, launcher_path)
        started = round(watch.elapsed(), 3)
        child = Child(
            preflight_argv,
            watch=watch,
            deadline=limits.preflight_deadline,
            stdout_cap=limits.preflight_stdout_cap,
            stderr_cap=limits.child_stderr_cap,
            stderr_sink=err,
            cwd=WORK,
        )
        code = child.run()
        preflight = bytes(child.stdout)
        record["phases"]["preflight"] = {
            "start": started,
            "end": round(watch.elapsed(), 3),
            "exit": code,
        }
        no_uuid(preflight)
        record["preflight_sha256"] = sha256_hex(preflight)
        out.frame("preflight", preflight)
        selection = check_preflight(preflight, code)
        record["checks"]["preflight_pass"] = True
        out.event({"kind": "phase", "name": "preflight_passed", "t": watch.elapsed()})

        started = round(watch.elapsed(), 3)
        out.event({"kind": "phase", "name": "run_started", "t": started})
        child = Child(
            run_argv,
            watch=watch,
            deadline=limits.run_deadline,
            stdout_cap=limits.run_stdout_cap,
            stderr_cap=limits.child_stderr_cap,
            stderr_sink=err,
            cwd=WORK,
        )
        if fault == "kill_self":
            threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGKILL)).start()
        code = child.run()
        summary = bytes(child.stdout)
        record["phases"]["run"] = {
            "start": started,
            "end": round(watch.elapsed(), 3),
            "exit": code,
        }
        no_uuid(summary)
        record["run_summary_sha256"] = sha256_hex(summary)
        out.frame("runsum", summary)

        # readback in the same unit, from tmpfs, bounded
        require(watch.elapsed() < limits.readback_deadline, "readback_deadline")
        output = _read_bounded(
            Path(f"{WORK}/run.json"), limits.run_output_cap, "run_output_over_cap"
        )
        no_uuid(output)
        record["run_output_sha256"] = sha256_hex(output)
        out.frame("run", output)
        verdict = check_run(summary, code, output, selection)
        require(watch.elapsed() < limits.readback_deadline, "readback_deadline")
        record["checks"]["run_completed_and_consistent"] = True
        record["phases"]["readback"] = {"end": round(watch.elapsed(), 3)}
        record["verdict"] = verdict["verdict"]
        record["hold_reasons"] = verdict["hold_reasons"]
        record["coverage"] = verdict["coverage"]
        status = _finish(out, record, watch, limits)
        if fault == "sleep_after_launch":
            time.sleep(limits.self_stop_deadline + 1)
        return status
    except Stop as stop:
        record.update(verdict="STOP", stop_reason=stop.reason)
    except Exception as error:  # the type only: a message may hold values
        record.update(
            verdict="STOP",
            stop_reason=f"unexpected_error:{type(error).__name__}".lower()[:96],
        )
    _kill_others(group)
    # The stdout file may be full (LimitFSIZE); a missing record is INVALID for accept.
    try:
        _finish(out, record, watch, limits)
    except Exception:
        _discard_unwritten(out.stream)
    return 2


def _discard_unwritten(stream) -> None:
    """Point a stdout that no longer accepts data at /dev/null, for the exit only.

    The interpreter flushes sys.stdout once more at exit. On a full file that fails
    again: it adds its own text to stderr after our marker and turns the exit status
    into 120. What was already written stays; the missing record is INVALID as before.
    """
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, stream.fileno())
        finally:
            os.close(null)
    except OSError, ValueError:  # not a real file
        pass


def _finish(
    out: Output, record: dict, watch: Watch | None, limits: Limits | None
) -> int:
    """Write the final launch record. PASS / HOLD only while still inside the deadlines."""
    if watch is not None:
        if record["verdict"] in ("PASS", "HOLD"):
            if watch.reason is not None:
                record.update(verdict="STOP", stop_reason=watch.reason)
            elif limits is not None and watch.elapsed() >= limits.self_stop_deadline:
                record.update(verdict="STOP", stop_reason="deadline")
        snapshot = watch.last_snapshot or {}
        record["watch"] = {
            "ticks": watch.ticks,
            "latched": watch.reason,
            **watch.clock.summary(),
        }
        record["warnings"] = list(watch.warnings)
        record["resources"] = {
            "cpu_usage_usec": snapshot.get("cpu_usage_usec"),
            "memory_peak": snapshot.get("memory_peak"),
            "memory_swap_peak": snapshot.get("memory_swap_peak"),
            "memory_events": snapshot.get("memory_events"),
        }
        record["elapsed_at_record"] = round(watch.elapsed(), 3)
        watch.stop()
    out.frame("launch", canonical(record), final=True)
    return 0 if record["verdict"] in ("PASS", "HOLD") else 2


# ---------------------------------------------------------------------------
# Outside the unit: systemd, latch, wait, acceptance
# ---------------------------------------------------------------------------

_SPAN_UNITS = {
    "us": 1,
    "ms": 1000,
    "s": 1_000_000,
    "min": 60_000_000,
    "h": 3_600_000_000,
    "d": 86_400_000_000,
}


def parse_timespan(text: str) -> int | None:
    """systemd's formatted span (e.g. '14min', '1min 30s', '100ms') in microseconds."""
    if text == "infinity":
        return None
    if text == "0":
        return 0
    total = 0
    tokens = text.split()
    require(tokens, "timespan_invalid")
    for token in tokens:
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)(us|ms|s|min|h|d)", token)
        require(match is not None, "timespan_invalid")
        total += round(float(match.group(1)) * _SPAN_UNITS[match.group(2)])
    return total


SHOW_PROPERTIES = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "Result",
    "InvocationID",
    "ExecMainCode",
    "ExecMainStatus",
    "ExecMainStartTimestampMonotonic",
    "ExecMainExitTimestampMonotonic",
    "InactiveExitTimestampMonotonic",
    "ActiveEnterTimestampMonotonic",
    "CPUUsageNSec",
    "NRestarts",
    "ControlGroup",
    "Slice",
    "Type",
    "Restart",
    "RemainAfterExit",
    "KillMode",
    "SendSIGKILL",
    "OOMPolicy",
    "TasksMax",
    "MemoryMax",
    "MemorySwapMax",
    "CPUQuotaPerSecUSec",
    "CPUQuotaPeriodUSec",
    "RuntimeMaxUSec",
    "TimeoutStartUSec",
    "TimeoutStopUSec",
    "PrivateNetwork",
    "ProtectSystem",
    "ProtectHome",
    "NoNewPrivileges",
    "LimitFSIZE",
    "LimitCORE",
    "RestrictAddressFamilies",
    "WorkingDirectory",
    "UMask",
)


def expected_settings(limits: Limits) -> dict:
    """systemd's view of the unit's effective settings, as `systemctl show` prints them."""
    return {
        "Type": "exec",
        "Slice": CAP_SLICE,
        "Restart": "no",
        "RemainAfterExit": "yes",
        "KillMode": "control-group",
        "SendSIGKILL": "yes",
        "OOMPolicy": "kill",
        "TasksMax": str(limits.tasks_max),
        "MemoryMax": str(limits.memory_max),
        "MemorySwapMax": "0",
        "CPUQuotaPerSecUSec": 1_000_000,
        "CPUQuotaPeriodUSec": 100_000,
        "RuntimeMaxUSec": limits.runtime_max_sec * 1_000_000,
        "TimeoutStartUSec": limits.timeout_start_sec * 1_000_000,
        "TimeoutStopUSec": limits.timeout_stop_sec * 1_000_000,
        "PrivateNetwork": "yes",
        "ProtectSystem": "strict",
        "ProtectHome": "read-only",
        # an empty allow list: every family is denied (unrestricted is not shown as
        # an empty value)
        "RestrictAddressFamilies": "",
        "NoNewPrivileges": "yes",
        "LimitFSIZE": str(limits.fsize),
        "LimitCORE": "0",
        "WorkingDirectory": WORK,
        "UMask": "0077",
    }


_SPAN_SETTINGS = (
    "CPUQuotaPerSecUSec",
    "CPUQuotaPeriodUSec",
    "RuntimeMaxUSec",
    "TimeoutStartUSec",
    "TimeoutStopUSec",
)


def settings_mismatch(properties: dict, limits: Limits) -> list[str]:
    wrong = []
    for name, value in expected_settings(limits).items():
        actual = properties.get(name)
        if name in _SPAN_SETTINGS:
            try:
                actual = parse_timespan(actual) if type(actual) is str else None
            except Stop:
                actual = None
        if actual != value:
            wrong.append(name)
    return wrong


def unit_argv(plan: dict, plan_sha256: str) -> list[str]:
    """The exact systemd-run command of one launch."""
    limits = plan_limits(plan)
    evidence = plan["evidence_dir"]
    properties = [
        "Type=exec",
        "Restart=no",
        "KillMode=control-group",
        "SendSIGKILL=yes",
        "OOMPolicy=kill",
        f"TasksMax={limits.tasks_max}",
        "MemoryAccounting=yes",
        f"MemoryMax={limits.memory_max}",
        "MemorySwapMax=0",
        "CPUAccounting=yes",
        "CPUQuota=100%",
        "CPUQuotaPeriodSec=100ms",
        f"RuntimeMaxSec={limits.runtime_max_sec}",
        f"TimeoutStartSec={limits.timeout_start_sec}",
        f"TimeoutStopSec={limits.timeout_stop_sec}",
        "PrivateNetwork=yes",
        # Empty allow list = deny all. `none` is unit-file syntax only: systemd-run
        # sends it as a family name and the manager answers EINVAL (v255).
        "RestrictAddressFamilies=",
        "ProtectSystem=strict",
        # strict leaves /home, /root and /run/user writable
        "ProtectHome=read-only",
        "NoNewPrivileges=yes",
        f"LimitFSIZE={limits.fsize}",
        "LimitCORE=0",
        "UMask=0077",
        f"TemporaryFileSystem={WORK}:size={limits.work_size},mode=0700",
        f"TemporaryFileSystem={TMP_DIR}:size={limits.tmp_size},mode=0700",
        f"WorkingDirectory={WORK}",
        "StandardInput=null",
        f"StandardOutput=append:{evidence}/service.out",
        f"StandardError=append:{evidence}/service.err",
        f"ReadOnlyPaths={evidence}",
        f"ReadOnlyPaths={os.path.dirname(plan['launcher']['path'])}",
        f"ReadOnlyPaths={site_packages(plan['python'])[0]}",
    ]
    # The same properties for the run and every rehearsal probe. The Pilot directory is
    # read-only through ProtectSystem=strict; it gets no property the rehearsal lacks.
    argv = [
        "systemd-run",
        "--user",
        f"--unit={plan['unit']}",
        f"--slice={CAP_SLICE}",
        "--remain-after-exit",
        "--quiet",
    ]
    argv += [item for value in properties for item in ("-p", value)]
    argv += ["--", plan["python"], "-I", "-B", plan["launcher"]["path"], "serve"]
    argv += ["--evidence", evidence, "--plan-sha256", plan_sha256]
    return argv


class Systemd:
    """`systemctl --user` / `systemd-run --user` with bounded time and output."""

    def run(
        self,
        argv: list[str],
        timeout: float,
        *,
        env: dict | None = None,
        cwd: str | None = None,
        data_limit: bool = True,
        output_cap: int | None = None,
    ) -> subprocess.CompletedProcess:
        """Run with a hard wall deadline and at most SYSTEMCTL_OUTPUT_CAP bytes of output.

        Exceeding either kills the child and is a Stop: a call never outlives the time
        its caller has left, and its output never grows without bound.
        """
        import selectors

        limit = max(timeout, 1.0)
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
        if data_limit:
            # Set on the running child (no preexec_fn: it can deadlock in a process that
            # has threads). A child that already ended needs no limit.
            import resource

            try:
                resource.prlimit(
                    process.pid,
                    resource.RLIMIT_DATA,
                    (CHILD_DATA_LIMIT, CHILD_DATA_LIMIT),
                )
            except ProcessLookupError:
                pass
            except OSError:
                process.kill()
                process.wait()
                raise Stop("child_limit_failed") from None
        cap = SYSTEMCTL_OUTPUT_CAP if output_cap is None else output_cap
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ, "out")
        selector.register(process.stderr, selectors.EVENT_READ, "err")
        chunks = {"out": bytearray(), "err": bytearray()}
        end = time.monotonic() + limit
        failure = None
        try:
            while selector.get_map():
                left = end - time.monotonic()
                if left <= 0:
                    failure = "systemctl_timeout"
                    break
                for key, _ in selector.select(min(left, 0.2)):
                    data = os.read(key.fileobj.fileno(), 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    chunks[key.data] += data
                    if len(chunks[key.data]) > cap:
                        failure = "systemctl_output_over_cap"
                        break
                if failure:
                    break
            if failure is None:
                process.wait(timeout=max(end - time.monotonic(), 0.1))
        except subprocess.TimeoutExpired:
            failure = "systemctl_timeout"
        finally:
            selector.close()
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
            process.stderr.close()
        if failure:
            raise Stop(failure)
        return subprocess.CompletedProcess(
            argv,
            process.returncode,
            chunks["out"].decode("utf-8", "replace"),
            chunks["err"].decode("utf-8", "replace"),
        )

    def show(self, unit: str, names=SHOW_PROPERTIES, timeout: float = 10.0) -> dict:
        done = self.run(
            ["systemctl", "--user", "show", unit, "-p", ",".join(names)], timeout
        )
        require(done.returncode == 0, "systemctl_show_failed")
        return dict(
            line.split("=", 1) for line in done.stdout.splitlines() if "=" in line
        )

    def stop(self, unit: str, timeout: float = 20.0) -> int:
        """Stop the unit, then forget a failed result so that systemd unloads it.

        The two calls share `timeout`; whether the unit is gone is judged from `show`.
        """
        begin = time.monotonic()
        code = self.run(["systemctl", "--user", "stop", unit], timeout).returncode
        left = max(timeout - (time.monotonic() - begin), 1.0)
        self.run(["systemctl", "--user", "reset-failed", unit], left)
        return code

    def cgroup(self, control_group: str) -> Path:
        return CGROUP_ROOT / control_group.lstrip("/")


def _write_exclusive(path: Path, data: bytes) -> None:
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600
    )
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _plain_private_dir(path: Path, reason: str) -> None:
    status = os.lstat(path)
    require(stat.S_ISDIR(status.st_mode) and not stat.S_ISLNK(status.st_mode), reason)
    require(status.st_uid == os.getuid() and not status.st_mode & 0o022, reason)


def latch_bytes(plan: dict, plan_sha256: str, started_utc: float) -> bytes:
    return canonical(
        {
            "schema": LATCH_SCHEMA,
            "plan_sha256": plan_sha256,
            "kind": plan["kind"],
            "unit": plan["unit"],
            "launcher_sha256": plan["launcher"]["sha256"],
            "started_utc": round(started_utc, 3),
        }
    )


STDERR_MARKERS = frozenset(("stdout_fsize_efbig",))


def stream_digest(path: Path, cap: int) -> tuple[int, str]:
    """(size, sha256) of a regular file read with O_NOFOLLOW in chunks, never past `cap`."""
    status = os.lstat(path)
    require(
        stat.S_ISREG(status.st_mode) and status.st_size <= cap, "evidence_file_invalid"
    )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    digest = hashlib.sha256()
    total = 0
    try:
        while True:
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            require(total <= cap, "evidence_file_invalid")
            digest.update(chunk)
    finally:
        os.close(descriptor)
    return total, digest.hexdigest()


def verify_evidence(
    evidence: Path,
    plan: dict,
    plan_bytes: bytes,
    plan_sha256: str,
    started_utc: float,
    limits: Limits,
) -> dict:
    """Re-read what the latch wrote: contents, not names. Anything unreadable is False."""
    result = {
        "latch_ok": False,
        "plan_ok": False,
        "stderr": None,
        "stderr_marker": None,
    }
    try:
        stored = _read_bounded(
            evidence / "latch.json", SMALL_FILE_CAP, "latch_unreadable"
        )
        result["latch_ok"] = stored == latch_bytes(plan, plan_sha256, started_utc)
        stored_plan = _read_bounded(
            evidence / "plan.json", SMALL_FILE_CAP, "plan_unreadable"
        )
        result["plan_ok"] = (
            stored_plan == plan_bytes and sha256_hex(stored_plan) == plan_sha256
        )
    except Stop, OSError:
        pass
    try:
        size, digest = stream_digest(evidence / "service.err", limits.fsize)
        result["stderr"] = {"bytes": size, "sha256": digest}
        if size <= 64:
            text = _read_bounded(evidence / "service.err", 64, "stderr_unreadable")
            marker = text.decode("ascii", "replace").strip()
            result["stderr_marker"] = marker if marker in STDERR_MARKERS else None
    except Stop, OSError:
        pass
    return result


def latch(plan: dict, plan_bytes: bytes, plan_sha256: str, started_utc: float) -> Path:
    """Consume the one start before anything is read: a directory that exists is used."""
    evidence = Path(plan["evidence_dir"])
    _plain_private_dir(evidence.parent, "evidence_parent_invalid")
    try:
        os.mkdir(evidence, 0o700)
    except FileExistsError:
        raise Stop("latch_exists") from None
    _write_exclusive(
        evidence / "latch.json", latch_bytes(plan, plan_sha256, started_utc)
    )
    _write_exclusive(evidence / "plan.json", plan_bytes)
    _write_exclusive(evidence / "service.out", b"")
    _write_exclusive(evidence / "service.err", b"")
    _fsync_dir(evidence)
    _fsync_dir(evidence.parent)
    return evidence


START_OUTPUT_HEAD = 4096  # characters of systemd-run's stdout / stderr kept (#647 F1)


def start_output(text: str) -> dict:
    """Bounded, publishable copy of what `systemd-run` printed when starting the unit.

    The head says why a start failed. The home directory becomes `~` and anything shaped
    like a UUID is masked, so the acceptance stays free of both.
    """
    home = os.path.expanduser("~")
    head = text[:START_OUTPUT_HEAD]
    if home and home != "~":
        head = head.replace(home, "~")
    head = UUID.sub(b"<uuid>", head.encode("utf-8", "replace")).decode("utf-8")
    return {
        "chars": len(text),
        "sha256": sha256_hex(text.encode("utf-8", "replace")),
        "head": head,
        "truncated": len(text) > START_OUTPUT_HEAD,
    }


def outer_usage() -> dict:
    """CPU seconds of this process and its reaped children; peak RSS of each."""
    import resource

    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return {
        "cpu_seconds": own.ru_utime
        + own.ru_stime
        + children.ru_utime
        + children.ru_stime,
        "max_rss_bytes": own.ru_maxrss * 1024,
        "children_max_rss_bytes": children.ru_maxrss * 1024,
    }


def limit_outer(cpu_rlimit: int = OUTER_CPU_RLIMIT) -> None:
    """start / accept and every child it runs stay small (inherited rlimits).

    RLIMIT_DATA bounds the heap of this process (OUTER_DATA_LIMIT); each systemctl /
    systemd-run it runs is limited to CHILD_DATA_LIMIT before exec and runs alone. With
    the service's MemoryMax this is 1920 + 64 + 32 = 2016 MiB <= 2 GiB. RLIMIT_DATA is
    not an RSS limit: memory is enforced by the kernel on the cap slice (2 GiB, no swap),
    and accept judges that slice's measured memory.peak, never a sum of per-process RSS
    (a child's ru_maxrss includes the parent's RSS at fork, #647 F2).
    """
    import resource

    resource.setrlimit(resource.RLIMIT_DATA, (OUTER_DATA_LIMIT, OUTER_DATA_LIMIT))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_rlimit, cpu_rlimit + 5))


def on_mains() -> bool:
    """At least one mains supply is online; a machine that does not say is refused."""
    power = Path("/sys/class/power_supply")
    supplies = sorted(power.iterdir()) if power.is_dir() else []
    mains = [p for p in supplies if read_text(p / "type") == "Mains"]
    return any(read_text(p / "online") == "1" for p in mains)


def _mismatch(properties: dict, expected: dict) -> list[str]:
    wrong = []
    for name, value in expected.items():
        actual = properties.get(name)
        if name in _SPAN_SETTINGS:
            try:
                actual = parse_timespan(actual) if type(actual) is str else None
            except Stop:
                actual = None
        if actual != value:
            wrong.append(name)
    return wrong


def own_cgroup_text() -> str | None:
    return read_text(Path("/proc/self/cgroup"))


def in_cap_slice(text: str | None = None) -> bool:
    """This process runs inside the cap slice (from its own cgroup path, not a flag)."""
    text = own_cgroup_text() if text is None else text
    return (
        text is not None
        and text.startswith("0::/")
        and "\n" not in text
        and CAP_SLICE in text[len("0::/") :].split("/")
    )


def cap_slice_dir(text: str | None = None) -> Path:
    text = own_cgroup_text() if text is None else text
    require(in_cap_slice(text), "cap_slice_not_entered")
    parts = text[len("0::/") :].split("/")
    return CGROUP_ROOT.joinpath(*parts[: parts.index(CAP_SLICE) + 1])


def cap_slice_snapshot(group: Path) -> dict:
    peak = read_text(group / "memory.peak")
    swap_peak = read_text(group / "memory.swap.peak")
    events = flat_counters(read_text(group / "memory.events"))
    return {
        "memory_max": read_text(group / "memory.max"),
        "memory_swap_max": read_text(group / "memory.swap.max"),
        "cpu_max": read_text(group / "cpu.max"),
        "pids_max": read_text(group / "pids.max"),
        "memory_peak": int(peak) if peak is not None and peak.isdigit() else None,
        "memory_swap_peak": int(swap_peak)
        if swap_peak is not None and swap_peak.isdigit()
        else None,
        "memory_events": None
        if events is None
        else {k: events.get(k) for k in EVENT_KEYS},
    }


def slice_events_delta(before: dict | None, after: dict | None) -> dict | None:
    """Memory events of the whole cap slice between two snapshots; None if unknown.

    memory.events counts the events of every descendant cgroup and keeps them after the
    descendant is removed. A missing or decreasing counter is unknown, never zero.
    """
    first = (before or {}).get("memory_events") or {}
    last = (after or {}).get("memory_events") or {}
    delta = {}
    for key in EVENT_KEYS:
        if type(first.get(key)) is not int or type(last.get(key)) is not int:
            return None
        delta[key] = last[key] - first[key]
        if delta[key] < 0:
            return None
    return delta


def cgroup_exists(group: Path) -> bool | None:
    """False only if the path is really absent (ENOENT); any other doubt is None.

    Path.is_dir() is not used: it also answers False when the path cannot be examined.
    """
    try:
        mode = os.stat(group).st_mode
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True if stat.S_ISDIR(mode) else None


def service_cgroup_state(group: Path | None) -> dict | None:
    """The ended service's cgroup: gone, or what it still holds. None: not known."""
    if group is None:
        return None
    snapshot = cgroup_snapshot(group)
    exists = cgroup_exists(group)  # after the reads: it may vanish between them
    if exists is None:
        return None
    if not exists:
        return {"exists": False, "procs": None, "populated": None}
    return {
        "exists": True,
        "procs": snapshot["procs"],
        "populated": snapshot["populated"],
    }


def cap_slice_problem(snapshot: dict | None) -> str | None:
    """None when the slice's kernel-level limits are exactly the fixed ones."""
    if snapshot is None:
        return "cap_slice_unreadable"
    if (
        snapshot.get("memory_max") != str(CAP_MEMORY)
        or snapshot.get("memory_swap_max") != "0"
        or snapshot.get("cpu_max") != CPU_MAX
        or snapshot.get("pids_max") != str(CAP_TASKS)
    ):
        return "cap_slice_limits_wrong"
    peak = snapshot.get("memory_peak")
    if type(peak) is not int:
        return "cap_slice_peak_unreadable"
    if peak > CAP_MEMORY:
        return "cap_slice_peak_over_limit"
    if snapshot.get("memory_swap_peak") != 0:
        return "cap_slice_swap_used_or_unreadable"
    return None


def cap_slice_peak() -> int | None:
    """memory.peak of the cap slice right now; None when it cannot be read."""
    try:
        return cap_slice_snapshot(cap_slice_dir())["memory_peak"]
    except Stop, OSError:
        return None


def slice_cpu_seconds() -> float | None:
    """CPU seconds the cap slice has used so far (children included); None if unknown."""
    try:
        text = read_text(cap_slice_dir() / "cpu.stat") or ""
    except Stop:
        return None
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        if name == "usage_usec" and value.isdigit():
            return int(value) / 1e6
    return None


def verify_cap_slice(systemd: "Systemd") -> dict:
    """Before anything starts: the slice exists with the fixed limits, in force."""
    group = cap_slice_dir()
    shown = systemd.show(CAP_SLICE, CAP_SLICE_SHOW, timeout=10.0)
    require(not _mismatch(shown, CAP_SLICE_EXPECTED), "cap_slice_settings_mismatch")
    snapshot = cap_slice_snapshot(group)
    problem = cap_slice_problem(snapshot)
    require(problem is None, problem or "cap_slice_unreadable")
    return snapshot


def enter_cap_slice(
    systemd: "Systemd", argv: list[str], runtime_max: float | None = None
) -> None:
    """Re-run this command inside the cap slice (does not return), or return if inside."""
    if in_cap_slice():
        return
    done = systemd.run(
        ["systemctl", "--user", "set-property", "--runtime", CAP_SLICE]
        + list(CAP_SLICE_PROPERTIES),
        20.0,
    )
    require(done.returncode == 0, "cap_slice_set_property_failed")
    command = [
        "systemd-run",
        "--user",
        "--scope",
        f"--slice={CAP_SLICE}",
        "--quiet",
        *([f"--property=RuntimeMaxSec={int(runtime_max)}"] if runtime_max else []),
        "--",
        sys.executable,
        "-I",
        "-B",
        os.path.realpath(__file__),
        *argv,
    ]
    try:
        os.execvp("systemd-run", command)
    except OSError:
        raise Stop("cap_slice_exec_failed") from None


LAUNCH_KEYS = frozenset(
    (
        "schema", "plan_sha256", "invocation_id", "kind", "verdict", "stop_reason",
        "hold_reasons", "coverage", "checks", "phases", "warnings", "watch",
        "resources", "elapsed_at_record", "preflight_sha256", "run_summary_sha256",
        "run_output_sha256", "unit", "probe",
    )
)  # fmt: skip
ISOLATION_CHECK_NAMES = frozenset(
    (
        "network_only_lo",
        "socket_inet_denied",
        "socket_unix_denied",
        "evidence_dir_read_only",
        "evidence_parent_read_only",
        "launcher_dir_read_only",
        "venv_read_only",
        "home_read_only",
        "source_filesystem_reachable",
        "source_filesystem_read_only",
        "work_is_tmpfs_of_size",
        "tmp_is_tmpfs_of_size",
        "single_file_bounded_by_fsize",
        "work_total_bounded_by_tmpfs",
        "tmp_total_bounded_by_tmpfs",
    )
)
_BASE_CHECKS = frozenset(
    (
        "limits_live_before_input",
        "network_only_lo",
        "cap_slice_member_and_private_tmpfs",
    )
)
_RUN_CHECKS = frozenset(
    ("environment_identity", "preflight_pass", "run_completed_and_consistent")
)


def expected_check_names(plan: dict, isolation_only: bool) -> frozenset:
    """The exact set of checks a complete launch record of this plan carries."""
    if isolation_only:
        return _BASE_CHECKS | ISOLATION_CHECK_NAMES
    names = _BASE_CHECKS | _RUN_CHECKS
    if plan["kind"] == "hb0.2":
        names |= {"source_read_only"}
    return names


def _phase_ordering_problem(phases: dict, elapsed: float) -> str | None:
    shape = {
        "identity": ("end",),
        "preflight": ("start", "end", "exit"),
        "run": ("start", "end", "exit"),
        "readback": ("end",),
    }
    if type(phases) is not dict or set(phases) != set(shape):
        return "launch_phases_invalid"
    times = []
    for name, keys in shape.items():
        entry = phases[name]
        if type(entry) is not dict or set(entry) != set(keys):
            return "launch_phases_invalid"
        for key in keys:
            if key == "exit":
                if type(entry[key]) is not int or entry[key] != 0:
                    return "launch_phases_invalid"
            elif type(entry[key]) not in (int, float) or entry[key] < 0:
                return "launch_phases_invalid"
        times += [entry[k] for k in keys if k != "exit"]
    if times != sorted(times) or times[-1] > elapsed:
        return "launch_phases_invalid"
    return None


def launch_fields_problem(launch: dict, plan: dict, isolation_only: bool) -> str | None:
    """Independent check of the launch record's own fields (None when sound).

    A launch record that says PASS / HOLD carries exactly the checks of its plan, all true;
    a watch that never latched and ticked; ordered phase times each with exit 0; and an
    elapsed time inside the self-stop deadline. Unknown keys are refused.
    """
    if not set(launch) <= LAUNCH_KEYS:
        return "launch_unknown_key"
    if launch.get("kind") != plan["kind"]:
        return "launch_kind_mismatch"
    checks = launch.get("checks")
    if type(checks) is not dict or not all(type(v) is bool for v in checks.values()):
        return "launch_checks_not_bool"
    if set(checks) != expected_check_names(plan, isolation_only) or not all(
        checks.values()
    ):
        return "launch_check_failed"
    watch = launch.get("watch")
    if (
        type(watch) is not dict
        or "latched" not in watch
        or watch["latched"] is not None
        or type(watch.get("ticks")) is not int
        or watch["ticks"] <= 0
    ):
        return "launch_watch_latched"
    elapsed = launch.get("elapsed_at_record")
    if (
        type(elapsed) not in (int, float)
        or not 0 <= elapsed < plan_limits(plan).self_stop_deadline
    ):
        return "launch_elapsed_invalid"
    phases = launch.get("phases")
    if isolation_only:
        return None if phases == {} else "launch_phases_invalid"
    return _phase_ordering_problem(phases, elapsed)


EVENT_PHASES = ("preflight_passed", "run_started")
EVENT_WARNINGS = frozenset(
    ("time_over_80_percent", "cpu_over_80_percent", "memory_over_80_percent")
)


def frame_summary(stdout: bytes | None) -> dict | None:
    """What the framed stdout shows, from known fields only (no free value is kept)."""
    if stdout is None:
        return None
    try:
        frames = parse_frames(stdout)
    except Stop:
        return None
    kinds = [kind for kind, _ in frames]
    phase_events, warnings, valid = [], [], True
    for kind, payload in frames:
        if kind != "event":
            continue
        try:
            event = strict_loads(payload, "event_invalid")
        except Stop:
            valid = False
            continue
        if (
            type(event) is dict
            and set(event) == {"kind", "name", "t"}
            and event["kind"] == "phase"
            and event["name"] in EVENT_PHASES
            and type(event["t"]) in (int, float)
        ):
            phase_events.append(event["name"])
        elif (
            type(event) is dict
            and set(event) == {"kind", "code", "t"}
            and event["kind"] == "warning"
            and event["code"] in EVENT_WARNINGS
            and type(event["t"]) in (int, float)
        ):
            warnings.append(event["code"])
        else:
            valid = False
    preflight_valid = False
    for kind, payload in frames:
        if kind == "preflight":
            try:
                check_preflight(payload, 0)
                preflight_valid = True
            except Stop:
                preflight_valid = False
    return {
        "kinds": [k for k in kinds if k != "event"],
        "phase_events": phase_events,
        "warnings": warnings,
        "events_valid": valid,
        "preflight_valid": preflight_valid,
    }


def total_wall_limit(limits: Limits) -> float:
    """start + the service's own limit + the wait margin + accept, in RAW seconds."""
    return (
        START_WALL_LIMIT + limits.service_wall_limit + WAIT_MARGIN + ACCEPT_WALL_LIMIT
    )


def final_budget_reasons(final: dict, limits: Limits) -> list[str]:
    reasons = []
    if final.get("accept_elapsed", ACCEPT_WALL_LIMIT + 1) > ACCEPT_WALL_LIMIT:
        reasons.append("accept_over_time_final")
    if final.get("total_elapsed", math.inf) > total_wall_limit(limits):
        reasons.append("total_wall_over_limit")
    if final.get("cpu_seconds", math.inf) > OUTER_CPU_LIMIT:
        reasons.append("outer_cpu_over_limit_final")
    if final.get("max_rss_bytes", math.inf) > OUTER_RSS_LIMIT:
        reasons.append("outer_memory_over_limit_final")
    if final.get("clock_ok") is not True:
        reasons.append("outer_clock_invalid_final")
    if final.get("start_exit") != 0:
        reasons.append("start_exit_nonzero")
    peak = final.get("cap_slice_memory_peak")
    if type(peak) is not int or peak > CAP_MEMORY:
        reasons.append("cap_slice_peak_over_or_unknown_final")
    return reasons


def apply_final_budget(acceptance: dict, final: dict, limits: Limits) -> dict:
    """Judge the counters taken after the last step; only ever worsens the verdict."""
    reasons = final_budget_reasons(final, limits)
    result = dict(acceptance, outer=final)
    if reasons:
        result["verdict"] = "INVALID"
        result["reasons"] = [*acceptance["reasons"], *reasons]
    return result


def evaluate_acceptance(
    *,
    plan: dict,
    plan_sha256: str,
    properties: dict,
    cgroup: dict | None,
    stop_code: int | None,
    after_stop: dict,
    files: list[str],
    stdout: bytes | None,
    stderr_size: int | None,
    outer: dict,
    expected: Expected = None,
    recovery: dict | None = None,
    evidence_check: dict | None = None,
    cap_slice: dict | None = None,
    slice_events: dict | None = None,
) -> dict:
    """Independent acceptance from systemd's own values and the framed records."""
    limits = plan_limits(plan)
    reasons: list[str] = []

    def need(condition: bool, reason: str) -> None:
        if not condition:
            reasons.append(reason)

    def integer(name: str) -> int | None:
        value = properties.get(name)
        return int(value) if type(value) is str and value.isdigit() else None

    need(properties.get("LoadState") == "loaded", "unit_not_loaded")
    need(
        properties.get("ActiveState") == "active"
        and properties.get("SubState") == "exited",
        "unit_not_exited",
    )
    need(properties.get("Result") == "success", "unit_result_not_success")
    need(
        properties.get("ExecMainCode") == "1"
        and properties.get("ExecMainStatus") == "0",
        "main_exit_nonzero",
    )
    need(properties.get("NRestarts") == "0", "unit_restarted")
    invocation = properties.get("InvocationID", "")
    need(
        re.fullmatch(r"[0-9a-f]{32}", invocation or "") is not None,
        "invocation_id_invalid",
    )
    start = integer("ExecMainStartTimestampMonotonic")
    exit_ = integer("ExecMainExitTimestampMonotonic")
    activated = integer("InactiveExitTimestampMonotonic")
    cpu_ns = integer("CPUUsageNSec")
    times_known = all(v is not None and v > 0 for v in (start, exit_, activated))
    need(times_known, "timestamps_unreadable")
    if times_known:
        need(
            0 <= exit_ - start <= limits.self_stop_deadline * 1e6,
            "main_runtime_over_limit",
        )
        need(
            0 <= exit_ - activated <= limits.service_wall_limit * 1e6,
            "service_wall_over_limit",
        )
    need(
        cpu_ns is not None and cpu_ns <= limits.service_cpu_limit * 1e9,
        "service_cpu_over_limit",
    )
    wrong = settings_mismatch(properties, limits)
    need(not wrong, "settings_mismatch")

    # systemd removes the service's cgroup as soon as the unit is `exited` or failed, so
    # nothing here depends on it: it must be gone, or empty. Out-of-memory and limit events
    # are the cap slice's own counters (they include every descendant and outlive it).
    need(cgroup is not None, "cgroup_unreadable")
    if cgroup is not None and cgroup["exists"]:
        need(cgroup["procs"] == [] and cgroup["populated"] == 0, "processes_remain")
    # Two reasons: an unknown difference is never an expected result of any probe, and a
    # nonzero one only of the oom probe.
    need(slice_events is not None, "memory_events_unknown")
    if slice_events is not None:
        need(all(slice_events[k] == 0 for k in EVENT_KEYS), "memory_events_nonzero")
    need(
        stop_code == 0 and after_stop.get("ActiveState") == "inactive",
        "unit_stop_failed",
    )
    # The recovery is judged here for the production run too, not only for the probes:
    # an unreadable or leftover cgroup is never an ACCEPTED run.
    need(_recovered({"recovery": recovery}), "recovery_unconfirmed")
    need(sorted(files) == sorted(EVIDENCE_FILES), "evidence_files_unexpected")
    need(
        stdout is not None and len(stdout) <= limits.fsize, "stdout_unreadable_or_over"
    )
    need(
        stderr_size is not None and stderr_size <= limits.fsize,
        "stderr_unreadable_or_over",
    )
    # never an expected result: no probe allows this reason
    need(outer.get("end_state_in_time") is True, "end_state_late")
    need(
        outer.get("start_elapsed") is not None
        and outer["start_elapsed"] <= START_WALL_LIMIT,
        "start_over_time",
    )
    need(
        outer.get("accept_elapsed") is not None
        and outer["accept_elapsed"] <= ACCEPT_WALL_LIMIT,
        "accept_over_time",
    )
    need(
        outer.get("cpu_seconds") is not None
        and outer["cpu_seconds"] <= OUTER_CPU_LIMIT,
        "outer_cpu_over_limit",
    )
    need(
        outer.get("max_rss_bytes") is not None
        and outer["max_rss_bytes"] <= OUTER_RSS_LIMIT,
        "outer_memory_over_limit",
    )
    need(outer.get("clock_ok") is True, "outer_clock_invalid")
    started_group = outer.get("start_control_group")
    need(
        type(started_group) is str
        and started_group != ""
        and (
            properties.get("ControlGroup") == started_group
            # released by systemd together with the cgroup itself
            or (
                properties.get("ControlGroup") in (None, "")
                and cgroup is not None
                and cgroup["exists"] is False
            )
        ),
        "control_group_changed",
    )
    need(
        re.fullmatch(r"[0-9a-f]{32}", outer.get("start_invocation") or "") is not None
        and outer.get("start_invocation") == invocation,
        "invocation_changed",
    )
    cap_problem = cap_slice_problem(cap_slice)
    need(cap_problem is None, cap_problem or "cap_slice_unreadable")
    check = evidence_check or {}
    need(check.get("latch_ok") is True, "latch_changed")
    need(check.get("plan_ok") is True, "plan_changed")
    need(
        type(check.get("stderr")) is dict
        and check["stderr"].get("bytes") == stderr_size
        and type(check["stderr"].get("sha256")) is str,
        "stderr_unverified",
    )

    launch = None
    readback = None
    frames_seen = frame_summary(stdout)
    if stdout is not None:
        try:
            # The first (begin) frame is verified alone and bound to this plan and
            # invocation before the rest of the stream is parsed, so a stream that later
            # fails to parse (a cut frame, the stdout_fsize fill) never skips the binding.
            kind, first = first_frame(stdout)
            require(kind == "begin", "begin_invalid")
            require(
                strict_loads(first, "begin_invalid")
                == {
                    "schema": FRAME_SCHEMA,
                    "plan_sha256": plan_sha256,
                    "invocation_id": invocation,
                },
                "begin_mismatch",
            )
            frames = frame_sequence(parse_frames(stdout))
            require((frames_seen or {}).get("events_valid") is True, "events_invalid")
            begin = strict_loads(frames["begin"], "begin_invalid")
            launch = strict_loads(frames["launch"], "launch_invalid")
            require(type(begin) is dict and type(launch) is dict, "launch_invalid")
            require(
                begin
                == {
                    "schema": FRAME_SCHEMA,
                    "plan_sha256": plan_sha256,
                    "invocation_id": invocation,
                },
                "begin_mismatch",
            )
            require(
                launch.get("schema") == LAUNCH_SCHEMA
                and launch.get("plan_sha256") == plan_sha256,
                "launch_mismatch",
            )
            require(launch.get("invocation_id") == invocation, "launch_mismatch")
            require(
                launch.get("verdict") in ("PASS", "HOLD")
                and launch.get("stop_reason") is None,
                "launch_not_pass",
            )
            isolation_only = (
                plan["kind"] == "rehearsal"
                and PROBE_PLAN[plan["probe"]][2] == "isolation"
            )
            problem = launch_fields_problem(launch, plan, isolation_only)
            require(problem is None, problem or "launch_invalid")
            if isolation_only:
                require(
                    frames["preflight"] is None and frames["run"] is None,
                    "frame_sequence_invalid",
                )
                readback = {"verdict": "PASS", "hold_reasons": [], "coverage": None}
            else:
                require(
                    None not in (frames["preflight"], frames["runsum"], frames["run"]),
                    "frame_sequence_invalid",
                )
                require(
                    launch.get("preflight_sha256") == sha256_hex(frames["preflight"]),
                    "preflight_digest_mismatch",
                )
                require(
                    launch.get("run_summary_sha256") == sha256_hex(frames["runsum"]),
                    "run_summary_digest_mismatch",
                )
                require(
                    launch.get("run_output_sha256") == sha256_hex(frames["run"]),
                    "run_output_digest_mismatch",
                )
                phases = launch.get("phases") or {}
                selection = check_preflight(
                    frames["preflight"],
                    (phases.get("preflight") or {}).get("exit"),
                    expected,
                )
                readback = check_run(
                    frames["runsum"],
                    (phases.get("run") or {}).get("exit"),
                    frames["run"],
                    selection,
                    expected,
                )
            require(
                readback["verdict"] == launch.get("verdict")
                and readback["hold_reasons"] == launch.get("hold_reasons")
                and same(readback["coverage"], launch.get("coverage")),
                "readback_disagrees_with_launch",
            )
        except Stop as stop:
            reasons.append(f"records:{stop.reason}")
    if reasons:
        verdict = "INVALID"
    else:
        verdict = "ACCEPTED" if readback["verdict"] == "PASS" else "HOLD"
    return {
        "schema": ACCEPTANCE_SCHEMA,
        "verdict": verdict,
        "reasons": reasons,
        "settings_mismatch": wrong,
        "plan_sha256": plan_sha256,
        "kind": plan["kind"],
        "probe": plan.get("probe"),
        "invocation_id": invocation or None,
        "launch": None
        if launch is None
        else {
            "verdict": launch.get("verdict"),
            "stop_reason": launch.get("stop_reason"),
            "hold_reasons": launch.get("hold_reasons"),
            "checks": launch.get("checks"),
            "phases": launch.get("phases"),
            "coverage": launch.get("coverage"),
            "warnings": launch.get("warnings"),
            "watch": launch.get("watch"),
            "resources": launch.get("resources"),
            "elapsed_at_record": launch.get("elapsed_at_record"),
            "preflight_sha256": launch.get("preflight_sha256"),
            "run_summary_sha256": launch.get("run_summary_sha256"),
            "run_output_sha256": launch.get("run_output_sha256"),
        },
        "systemd": {
            "result": properties.get("Result"),
            "exec_main_code": properties.get("ExecMainCode"),
            "exec_main_status": properties.get("ExecMainStatus"),
            "main_runtime_usec": None if not times_known else exit_ - start,
            "service_wall_usec": None if not times_known else exit_ - activated,
            "cpu_usage_nsec": cpu_ns,
            "settings": {
                name: properties.get(name) for name in expected_settings(limits)
            },
            "restrict_address_families": properties.get("RestrictAddressFamilies"),
        },
        "cgroup": cgroup,
        "slice_memory_events": slice_events,
        "recovery": recovery,
        "cap_slice": cap_slice,
        "frames": frames_seen,
        "evidence": evidence_check,
        "stdout": None
        if stdout is None
        else {"bytes": len(stdout), "sha256": sha256_hex(stdout)},
        "stderr_bytes": stderr_size,
        "outer": outer,
    }


def _end_state(properties: dict) -> bool:
    """The unit reached its end state: `exited`, failed or inactive."""
    state = properties.get("ActiveState")
    if state == "active":
        return properties.get("SubState") == "exited"
    return state in ("failed", "inactive")


def await_end_state(show, elapsed, started: float) -> tuple[dict, bool]:
    """systemd's view of the ended unit, and whether it came within SETTLE_LIMIT.

    The last process is gone a moment before systemd has handled its exit. The limit
    counts from `started`, when the outer loop saw the service end. The first read, every
    pause and every further read take only what is left of it, and the time is judged
    again after each answer: an end state that arrives later is reported as late.
    """

    def left() -> float:
        return SETTLE_LIMIT - (elapsed() - started)

    properties = show(max(left(), 0.0))
    while not _end_state(properties):
        remaining = left()
        if remaining <= 0:
            return properties, False
        time.sleep(min(SETTLE_TICK, remaining))
        remaining = left()
        if remaining <= 0:
            return properties, False
        properties = show(remaining)
    return properties, left() >= 0


def start_and_accept(
    plan_bytes: bytes,
    plan_sha256: str,
    systemd: Systemd,
    *,
    write_acceptance: bool = True,
) -> dict:
    """Latch, start the one service, wait with a fixed deadline, accept, stop the unit.

    Before the latch any failure is a Stop and nothing has started. After the latch the
    acceptance is always written: an error of start itself makes it INVALID, after an
    attempt to stop the unit (systemd's own limits bound the unit in any case).
    """
    origin = clocks()
    usage_before = outer_usage()
    clock = ClockCheck(origin)
    clock_ok = True

    def elapsed() -> float:
        nonlocal clock_ok
        try:
            return clock.observe(clocks())
        except Stop:
            clock_ok = False
            return clock.elapsed(clocks())

    plan = validate_plan(plan_bytes, plan_sha256)
    limits = plan_limits(plan)
    launcher_path = os.path.realpath(__file__)
    require(launcher_path == plan["launcher"]["path"], "launcher_path_mismatch")
    launcher_bytes = _read_bounded(Path(launcher_path), 4 * MIB, "launcher_unreadable")
    require(
        sha256_hex(launcher_bytes) == plan["launcher"]["sha256"],
        "launcher_digest_mismatch",
    )
    unit = plan["unit"]
    service = f"{unit}.service"
    before = systemd.show(service, ("LoadState", "ActiveState"))
    require(
        before.get("LoadState") == "not-found"
        and before.get("ActiveState") == "inactive",
        "unit_already_loaded",
    )
    require(on_mains(), "not_on_mains_power")
    cap_before = verify_cap_slice(systemd)
    parent = Path(plan["evidence_dir"]).parent
    require(shutil.disk_usage(parent).free >= FREE_DISK_MIN, "free_disk_below_minimum")
    evidence = latch(plan, plan_bytes, plan_sha256, origin["utc"])

    outer: dict = {}

    def outer_final() -> dict:
        """Counters at this very moment: nothing is fixed before the last step."""
        usage = outer_usage()
        now = elapsed()
        outer.update(
            cpu_seconds=round(usage["cpu_seconds"] - usage_before["cpu_seconds"], 3),
            max_rss_bytes=usage["max_rss_bytes"],
            # diagnostic only: a child's ru_maxrss includes this process's RSS at fork
            children_max_rss_bytes=usage["children_max_rss_bytes"],
            cap_slice_memory_peak=cap_slice_peak(),
            accept_elapsed=round(now - end_mark["t"], 3),
            total_elapsed=round(now, 3),
            clock_ok=clock_ok,
            clock=clock.summary(),
        )
        return dict(outer)

    end_mark = {"t": 0.0}
    try:
        argv = unit_argv(plan, plan_sha256)
        remaining = START_WALL_LIMIT - elapsed()
        require(remaining > 0, "start_over_time")
        started = systemd.run(argv, remaining)
        start_elapsed = elapsed()
        outer.update(
            start_exit=started.returncode,
            start_elapsed=round(start_elapsed, 3),
            start_stdout=start_output(started.stdout),
            start_stderr=start_output(started.stderr),
        )
        group = None
        if started.returncode == 0:
            shown = systemd.show(service, ("ControlGroup", "InvocationID"))
            outer["start_control_group"] = shown.get("ControlGroup") or None
            outer["start_invocation"] = shown.get("InvocationID") or None
            if outer["start_control_group"]:
                group = systemd.cgroup(outer["start_control_group"])
        # the cgroup and invocation seen at start: the only ones accepted at the end
        start_group = group
        deadline = start_elapsed + limits.service_wall_limit + WAIT_MARGIN
        seen = 0
        oom_seen = 0
        peak_seen = None
        while group is not None and elapsed() < deadline:
            listed = read_text(group / "cgroup.procs")
            seen = max(seen, len((listed or "").split()))
            memory = flat_counters(read_text(group / "memory.events")) or {}
            oom_seen = max(oom_seen, memory.get("oom_kill") or 0)
            peak = read_text(group / "memory.peak")
            if peak is not None and peak.isdigit():
                peak_seen = max(peak_seen or 0, int(peak))
            events = flat_counters(read_text(group / "cgroup.events"))
            if events is None or events.get("populated") == 0:
                break
            time.sleep(TICK)
        end_elapsed = elapsed()
        end_mark["t"] = end_elapsed
        outer["service_observed_seconds"] = round(end_elapsed - start_elapsed, 3)
        outer["max_procs_seen"] = seen
        outer["max_oom_kill_seen"] = oom_seen
        # Diagnostic: the last value sampled while the cgroup existed, not the final
        # peak. The limit itself is MemoryMax, enforced by the kernel.
        outer["service_memory_peak_sampled"] = peak_seen

        def left() -> float:
            """Seconds of the accept budget that remain (never below one second)."""
            return max(ACCEPT_WALL_LIMIT - (elapsed() - end_elapsed), 1.0)

        properties, outer["end_state_in_time"] = await_end_state(
            lambda timeout: systemd.show(service, timeout=timeout), elapsed, end_elapsed
        )
        outer["end_state_seconds"] = round(elapsed() - end_elapsed, 3)
        group = start_group  # never a path rebuilt from a changed or missing property
        service_group = service_cgroup_state(group)
        cap_after = cap_slice_snapshot(cap_slice_dir())
        stop_code = systemd.stop(service, min(20.0, left()))
        after_stop = systemd.show(
            service, ("LoadState", "ActiveState"), timeout=min(10.0, left())
        )
        recovery = {
            "stop_exit": stop_code,
            "unit_inactive": after_stop.get("ActiveState") == "inactive",
            "group_known": group is not None,
            "cgroup_dir_exists": None if group is None else cgroup_exists(group),
            "procs_after": None,
            "populated_after": None,
        }
        if recovery["cgroup_dir_exists"]:
            later = cgroup_snapshot(group)
            recovery.update(
                procs_after=later["procs"], populated_after=later["populated"]
            )
        files = sorted(os.listdir(evidence))
        try:
            stdout = _read_bounded(
                evidence / "service.out", limits.fsize, "stdout_unreadable"
            )
        except Stop, OSError:
            stdout = None
        evidence_check = verify_evidence(
            evidence, plan, plan_bytes, plan_sha256, origin["utc"], limits
        )
        stderr_size = (evidence_check["stderr"] or {}).get("bytes")
        acceptance = evaluate_acceptance(
            plan=plan,
            plan_sha256=plan_sha256,
            properties=properties,
            cgroup=service_group,
            stop_code=stop_code,
            after_stop=after_stop,
            files=files,
            stdout=stdout,
            stderr_size=stderr_size,
            outer=outer_final(),
            recovery=recovery,
            evidence_check=evidence_check,
            cap_slice=cap_after,
            slice_events=slice_events_delta(cap_before, cap_after),
        )
        # Parsing, the coverage re-validation and building the record are inside the
        # measurement: it is taken after evaluate_acceptance returns and judged again.
        acceptance = apply_final_budget(acceptance, outer_final(), limits)
    except Exception as error:  # noqa: BLE001 - recorded as a fixed code, never retried
        code = error.reason if isinstance(error, Stop) else type(error).__name__.lower()
        try:
            stop_code = systemd.stop(service)
        except Exception:  # noqa: BLE001
            stop_code = None
        acceptance = {
            "schema": ACCEPTANCE_SCHEMA,
            "verdict": "INVALID",
            "reasons": [f"outer_error:{code}"[:96]],
            "plan_sha256": plan_sha256,
            "kind": plan["kind"],
            "probe": plan.get("probe"),
            "invocation_id": None,
            "launch": None,
            "systemd": {"result": None, "stop_exit_after_error": stop_code},
            "cgroup": None,
            "recovery": None,
            "cap_slice": None,
            "frames": None,
            "evidence": None,
            "stdout": None,
            "stderr_bytes": None,
            "outer": outer,
        }
    if write_acceptance:
        payload = canonical(acceptance)
        if len(payload) > SMALL_FILE_CAP:
            acceptance = {
                "schema": ACCEPTANCE_SCHEMA,
                "verdict": "INVALID",
                "reasons": ["acceptance_over_cap"],
                "plan_sha256": plan_sha256,
                "kind": plan["kind"],
                "probe": plan.get("probe"),
            }
            payload = canonical(acceptance)
        _write_exclusive(evidence / "acceptance.json", payload)
        _fsync_dir(evidence)
        # acceptance.json alone is never the success evidence: the final counters are
        # taken after its write and fsync, and acceptance.done.json (written last, with
        # the digest of the file above) says whether the whole accept stayed in budget.
        final = outer_final()
        reasons = final_budget_reasons(final, limits)
        done = {
            "schema": DONE_SCHEMA,
            "acceptance_sha256": sha256_hex(payload),
            "verdict_written": acceptance["verdict"],
            "late": bool(reasons),
            "reasons": reasons,
            "final": final,
        }
        _write_exclusive(evidence / "acceptance.done.json", canonical(done))
        _fsync_dir(evidence)
        # The done write itself is inside the budget too: counted again, and a late
        # finish is INVALID (non-zero exit) even though done says late=false. Adopt a
        # run only with: done + digest + late=false + the launcher's exit status 0.
        reasons = reasons or final_budget_reasons(outer_final(), limits)
        if reasons:
            acceptance = dict(acceptance, verdict="INVALID")
            acceptance["reasons"] = [*acceptance.get("reasons", []), *reasons]
    return acceptance


# ---------------------------------------------------------------------------
# plan / check / rehearse (no data is read by any of them)
# ---------------------------------------------------------------------------


def measure_full_environment(python: str, native_wheel: str | None) -> dict:
    """Environment fingerprint plus the identity probe, run outside any unit."""
    venv, site = site_packages(python)
    measured = measure_environment(
        site, venv, Path(native_wheel) if native_wheel else None
    )
    # Bounded in time and output; the native import needs more heap than a systemctl
    # child, so no RLIMIT_DATA here: the cap slice bounds the whole tree instead.
    done = Systemd().run(
        [python, "-I", "-B", "-c", IDENTITY_PROBE],
        120.0,
        env=_child_environment(),
        cwd="/",
        data_limit=False,
        output_cap=64 * 1024,
    )
    require(done.returncode == 0, "identity_probe_failed")
    probe = check_probe(
        strict_loads(done.stdout.encode("utf-8"), "identity_probe_invalid"), site
    )
    return {**measured, "native_wheel_path": native_wheel, "probe": probe}


def _launcher_identity(revision: str) -> tuple[str, str]:
    require(SHA1.fullmatch(revision or "") is not None, "launcher_revision_invalid")
    path = os.path.realpath(__file__)
    return path, sha256_hex(_read_bounded(Path(path), 4 * MIB, "launcher_unreadable"))


def command_plan(arguments) -> int:
    path, digest = _launcher_identity(arguments.launcher_revision)
    environment = measure_full_environment(arguments.python, arguments.native_wheel)
    plan = build_plan(
        kind="hb0.2",
        evidence_dir=arguments.evidence_dir,
        unit=PRODUCTION_UNIT,
        python=arguments.python,
        launcher_path=path,
        launcher_sha256=digest,
        launcher_revision=arguments.launcher_revision,
        environment=environment,
        source_dir=arguments.source_dir,
        ticket_comment_id=arguments.ticket_comment_id,
    )
    data = canonical(plan)
    validate_plan(data, sha256_hex(data))
    sys.stdout.write(data.decode("ascii"))
    return 0


def command_check(arguments) -> int:
    """Environment and systemd checks. Starts no unit, reads no input, writes nothing."""
    # The identity probe imports the native module in a child: measured before the
    # outer limits, like rehearse. Everything after it runs under limit_outer.
    started = time.monotonic()
    slice_cpu_start = slice_cpu_seconds()
    environment = None
    environment_stop = None
    try:
        environment = measure_full_environment(arguments.python, arguments.native_wheel)
    except Stop as stop:
        environment_stop = stop.reason
    limit_outer(CHECK_OUTER_CPU_RLIMIT)
    systemd = Systemd()
    checks: dict[str, object] = {}

    def check(name: str, action) -> None:
        try:
            checks[name] = bool(action())
        except Stop, OSError, ValueError, subprocess.SubprocessError:
            checks[name] = False

    version = systemd.run(["systemctl", "--version"], 10).stdout.split()
    check(
        "systemd_255_or_newer",
        lambda: version[:1] == ["systemd"] and int(version[1]) >= 255,
    )
    state = systemd.run(["systemctl", "--user", "is-system-running"], 10).stdout.strip()
    checks["user_manager_running"] = state in ("running", "degraded")
    manager = (
        CGROUP_ROOT
        / "user.slice"
        / f"user-{os.getuid()}.slice"
        / f"user@{os.getuid()}.service"
    )
    check(
        "controllers_cpu_memory_pids",
        lambda: (
            {"cpu", "memory", "pids"}
            <= set((read_text(manager / "cgroup.controllers") or "").split())
        ),
    )
    check(
        "memory_peak_files",
        lambda: (
            (manager / "memory.peak").exists()
            and (manager / "memory.swap.peak").exists()
        ),
    )
    check("on_mains_power", on_mains)
    base = Path(arguments.base)
    check(
        "base_is_private_dir", lambda: _plain_private_dir(base, "base_invalid") is None
    )
    check("free_disk_3_gib", lambda: shutil.disk_usage(base).free >= FREE_DISK_MIN)
    listed = systemd.run(
        [
            "systemctl",
            "--user",
            "list-units",
            "--all",
            "--no-legend",
            "--plain",
            "hb02-*",
        ],
        10,
    )
    # The cap slice this command runs in is the one allowed hb02 unit; anything else
    # (a service, a scope, another slice) is a leftover and fails the check.
    others = [
        line.split()[0] if line.split() else "?"
        for line in listed.stdout.splitlines()
        if line.strip()
    ]
    checks["no_hb02_units_loaded"] = listed.returncode == 0 and all(
        name == CAP_SLICE for name in others
    )
    check(
        "launcher_revision_format",
        lambda: _launcher_identity(arguments.launcher_revision) is not None,
    )
    report: dict[str, object] = {
        "launcher_sha256": _launcher_identity(arguments.launcher_revision)[1]
        if checks["launcher_revision_format"]
        else None
    }
    if environment is not None:
        checks["environment_identity"] = True
        report["environment"] = {
            "probe": environment["probe"],
            "distributions": {
                name: {k: v for k, v in info.items() if k != "direct_url"}
                for name, info in environment["distributions"].items()
            },
            "native": environment["native"],
        }
    else:
        checks["environment_identity"] = False
        report["environment_stop"] = environment_stop
    if arguments.plan is not None:
        try:
            plan = validate_plan(
                _read_bounded(Path(arguments.plan), SMALL_FILE_CAP, "plan_unreadable"),
                arguments.plan_sha256,
            )
            checks["plan_valid"] = True
            checks["plan_environment_matches"] = (
                checks["environment_identity"]
                and _environment_part(plan["environment"])
                == _environment_part(environment)
                and plan["environment"]["probe"] == environment["probe"]
            )
            checks["evidence_dir_unused"] = not os.path.lexists(plan["evidence_dir"])
        except Stop as stop:
            checks["plan_valid"] = False
            report["plan_stop"] = stop.reason
    report["load_average_1m"] = round(os.getloadavg()[0], 2)
    usage = outer_usage()
    # check is accounted from its first measurement to here under the first approval's
    # 10 min / 5 CPU min: the wall clock and the cap slice's own CPU counter (which also
    # counts every child), not only this process.
    elapsed = time.monotonic() - started
    slice_cpu_end = slice_cpu_seconds()
    used_cpu = (
        None
        if slice_cpu_start is None or slice_cpu_end is None
        else slice_cpu_end - slice_cpu_start
    )
    report["budget"] = {
        "wall_seconds": round(elapsed, 3),
        "slice_cpu_seconds": None if used_cpu is None else round(used_cpu, 3),
    }
    checks["within_wall_budget"] = elapsed <= REHEARSAL_WALL_LIMIT
    checks["within_cpu_budget"] = (
        used_cpu is not None and 0 <= used_cpu <= REHEARSAL_CPU_LIMIT
    )
    report["outer"] = {
        "cpu_seconds": round(usage["cpu_seconds"], 3),
        "max_rss_bytes": usage["max_rss_bytes"],
        "children_max_rss_bytes": usage["children_max_rss_bytes"],
    }
    report["checks"] = checks
    report["verdict"] = "PASS" if all(checks.values()) else "FAIL"
    sys.stdout.write(json.dumps(report, sort_keys=True, indent=1) + "\n")
    return 0 if report["verdict"] == "PASS" else 2


def tree_bytes(root: Path) -> int:
    """Bytes held under `root` (regular files, not following links); unreadable = cap."""
    total = 0

    def fail(error: OSError) -> None:
        raise error

    try:
        for current, _, names in os.walk(root, onerror=fail):
            for name in names:
                total += os.lstat(os.path.join(current, name)).st_size
    except OSError:
        return REHEARSAL_DISK_LIMIT + 1
    return total


_SYSTEMD_END = frozenset(
    ("unit_not_exited", "unit_result_not_success", "main_exit_nonzero")
)
_KILLED = _SYSTEMD_END | {
    "timestamps_unreadable",
    "stdout_unreadable_or_over",
}
# The only reasons an expected-failure probe may carry. Anything else (settings,
# cgroup limits, outer budgets, evidence files, clocks, ...) is a rehearsal failure.
PROBE_ALLOWED_REASONS = {
    "normal": frozenset(),
    "hold": frozenset(),
    "isolation": frozenset(),
    "preflight_stop": _SYSTEMD_END | {"records:launch_not_pass"},
    "late_deadline": _SYSTEMD_END | {"records:launch_not_pass"},
    "late_exit": frozenset(("main_runtime_over_limit", "service_wall_over_limit")),
    "runtime_timeout": _KILLED,
    "launcher_kill": _KILLED,
    "oom": _KILLED | {"memory_events_nonzero"},
    "stdout_fsize": _KILLED,
}


def _recovered(acceptance: dict) -> bool:
    """Real recovery evidence: stopped, inactive, and no process left. Unknown is False."""
    recovery = acceptance.get("recovery")
    if type(recovery) is not dict or recovery.get("stop_exit") != 0:
        return False
    if (
        recovery.get("unit_inactive") is not True
        or recovery.get("group_known") is not True
    ):
        return False
    if recovery.get("cgroup_dir_exists") is False:
        return True
    return recovery.get("procs_after") == [] and recovery.get("populated_after") == 0


def _only_reasons(probe: str, acceptance: dict) -> bool:
    reasons = acceptance["reasons"]
    allowed = PROBE_ALLOWED_REASONS[probe]
    return all(
        reason in allowed or (reason in _TRUNCATED_RECORDS and probe in _RECORDS_OK)
        for reason in reasons
    )


_RECORDS_OK = frozenset(("runtime_timeout", "launcher_kill", "oom", "stdout_fsize"))
# The only record-level reasons a killed service may leave: the stream ends without its
# closing launch record (or inside a frame). begin_mismatch, digest or readback reasons
# are never an expected result.
_TRUNCATED_RECORDS = frozenset(
    ("records:frame_sequence_invalid", "records:frame_header_invalid")
)
_PRE_RUN = ["begin", "preflight"]


def _frames_reached_run(acceptance: dict) -> bool:
    """The framed stdout shows the preflight passed and no later record was written."""
    frames = acceptance.get("frames")
    return (
        type(frames) is dict
        and frames.get("kinds") == _PRE_RUN
        and frames.get("preflight_valid") is True
        and frames.get("events_valid") is True
        and frames.get("phase_events") == list(EVENT_PHASES)
    )


def probe_expectation(probe: str, acceptance: dict) -> bool:
    """What each rehearsal probe must show. Unknown or missing evidence is a failure.

    An expected-failure probe must show its own cause (the manager's result, the phase it
    reached, the counters), carry only the reasons that cause implies, and show a real
    recovery (unit stopped and inactive, no process left).
    """
    if probe not in PROBE_ALLOWED_REASONS:
        return False
    verdict = acceptance["verdict"]
    systemd_value = acceptance["systemd"]
    launch = acceptance.get("launch") or {}
    phases = launch.get("phases") or {}
    outer = acceptance.get("outer") or {}
    limits = probe_limits(probe)
    if not _recovered(acceptance):
        return False
    if probe == "normal":
        return verdict == "ACCEPTED"
    if probe == "hold":
        return verdict == "HOLD" and launch.get("hold_reasons") == [
            "structural_wait_below_95_seat_2"
        ]
    if probe == "isolation":
        checks = launch.get("checks") or {}
        required = {
            "network_only_lo",
            "socket_inet_denied",
            "socket_unix_denied",
            "evidence_dir_read_only",
            "evidence_parent_read_only",
            "launcher_dir_read_only",
            "venv_read_only",
            "home_read_only",
            "source_filesystem_reachable",
            "source_filesystem_read_only",
            "work_is_tmpfs_of_size",
            "tmp_is_tmpfs_of_size",
            "single_file_bounded_by_fsize",
            "work_total_bounded_by_tmpfs",
            "tmp_total_bounded_by_tmpfs",
        }
        return (
            verdict == "ACCEPTED"
            and required <= set(checks)
            and all(checks[name] is True for name in required)
        )
    if verdict != "INVALID" or not _only_reasons(probe, acceptance):
        return False
    result = systemd_value.get("result")
    if probe == "preflight_stop":
        return (
            launch.get("stop_reason") == "preflight_exit_nonzero"
            and "run" not in phases
            and (phases.get("preflight") or {}).get("exit") not in (None, 0)
        )
    if probe == "late_deadline":
        elapsed = launch.get("elapsed_at_record")
        return (
            launch.get("stop_reason") == "readback_deadline"
            and (phases.get("run") or {}).get("exit") == 0
            and type(elapsed) in (int, float)
            and elapsed >= limits.readback_deadline
        )
    if probe == "late_exit":
        elapsed = launch.get("elapsed_at_record")
        return (
            launch.get("verdict") == "PASS"
            and "main_runtime_over_limit" in acceptance["reasons"]
            and type(elapsed) in (int, float)
            and elapsed < limits.self_stop_deadline
        )
    if probe == "runtime_timeout":
        observed = outer.get("service_observed_seconds")
        return (
            result == "timeout"
            and _frames_reached_run(acceptance)
            and type(observed) in (int, float)
            and observed >= limits.runtime_max_sec - 1
        )
    if probe == "launcher_kill":
        return (
            result == "signal"
            and systemd_value.get("exec_main_status") == "9"
            and _frames_reached_run(acceptance)
            and type(outer.get("max_procs_seen")) is int
            and outer["max_procs_seen"] >= 3
        )
    if probe == "oom":
        events = acceptance.get("slice_memory_events") or {}
        # The kernel's own count is the required cause. systemd names it `oom-kill` only
        # if it reads the (rate-limited) event before the launcher's SIGCHLD; otherwise
        # the same group kill is shown as signal 9.
        return (
            (
                result == "oom-kill"
                or (result == "signal" and systemd_value.get("exec_main_status") == "9")
            )
            and _frames_reached_run(acceptance)
            and type(events.get("oom_kill")) is int
            and events["oom_kill"] >= 1
        )
    if probe == "stdout_fsize":
        out = acceptance.get("stdout") or {}
        marker = (acceptance.get("evidence") or {}).get("stderr_marker")
        return (
            result != "success"
            and out.get("bytes") == limits.fsize
            and marker == "stdout_fsize_efbig"
        )
    return False


def tree_cpu(own_and_service: float, slice_start: float | None) -> float | None:
    """CPU seconds charged: the larger of our own count and the cap slice's counter.

    None (a failure) when the slice counter is missing or went backwards.
    """
    now = slice_cpu_seconds()
    if slice_start is None or now is None or now < slice_start:
        return None
    return max(own_and_service, now - slice_start)


def command_rehearse(arguments) -> int:
    """Every probe in a real unit, with synthetic inputs only. The root is used once."""
    origin = clocks()
    slice_cpu_start = slice_cpu_seconds()
    path, digest = _launcher_identity(arguments.launcher_revision)
    root = Path(arguments.root)
    _plain_private_dir(root.parent, "rehearsal_parent_invalid")
    # The identity probe imports the native module: measured before the outer rlimits.
    environment = measure_full_environment(arguments.python, arguments.native_wheel)
    limit_outer(REHEARSAL_OUTER_CPU_RLIMIT)
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        raise Stop("rehearsal_root_exists") from None
    systemd = Systemd()
    results = []
    verdict = "PASS"
    service_cpu_s = 0.0
    for probe in PROBES:
        limits = probe_limits(probe)
        spent = clocks()["raw"] - origin["raw"]
        worst = limits.runtime_max_sec + limits.timeout_stop_sec + WAIT_MARGIN + 60
        # The cap slice's own counter (every process of the tree, from the first
        # measurement on) is a second, independent measure: the larger one is charged;
        # a missing or decreasing counter stops the rehearsal.
        used_cpu = tree_cpu(
            service_cpu_s + outer_usage()["cpu_seconds"], slice_cpu_start
        )
        if used_cpu is None:
            results.append({"probe": probe, "met": False, "stop": "slice_cpu_unknown"})
            verdict = "FAIL"
            break
        disk_worst = 2 * limits.fsize + limits.work_size + SMALL_FILE_CAP
        if (
            spent + worst > REHEARSAL_WALL_LIMIT
            or used_cpu + worst > REHEARSAL_CPU_LIMIT
            or tree_bytes(root) + disk_worst > REHEARSAL_DISK_LIMIT
        ):
            results.append({"probe": probe, "met": False, "stop": "rehearsal_budget"})
            verdict = "FAIL"
            break
        plan = build_plan(
            kind="rehearsal",
            evidence_dir=str(root / probe),
            unit=f"hb02-rh-{probe.replace('_', '-')}",
            python=arguments.python,
            launcher_path=path,
            launcher_sha256=digest,
            launcher_revision=arguments.launcher_revision,
            environment=environment,
            probe=probe,
            limits=limits,
        )
        data = canonical(plan)
        try:
            acceptance = start_and_accept(data, sha256_hex(data), systemd)
            counted = (acceptance.get("systemd") or {}).get("cpu_usage_nsec")
            observed = (acceptance.get("outer") or {}).get("service_observed_seconds")
            # CPUQuota=100%: CPU never exceeds wall time. A missing counter (a failed
            # unit loses it) is charged at the observed wall plus the stop and start
            # grace, or, if even that is unknown, at the probe's whole worst case.
            service_cpu_s += (
                counted / 1e9
                if type(counted) is int
                else (observed + limits.timeout_stop_sec + limits.timeout_start_sec)
                if type(observed) in (int, float)
                else limits.runtime_max_sec
                + limits.timeout_stop_sec
                + limits.timeout_start_sec
                + WAIT_MARGIN
            )
            met = probe_expectation(probe, acceptance)
            results.append(
                {
                    "probe": probe,
                    "met": met,
                    "acceptance_verdict": acceptance["verdict"],
                    "reasons": acceptance["reasons"],
                    "result": acceptance["systemd"]["result"],
                    "cpu_usage_nsec": acceptance["systemd"].get("cpu_usage_nsec"),
                    "main_runtime_usec": acceptance["systemd"].get("main_runtime_usec"),
                    "slice_memory_events": acceptance.get("slice_memory_events"),
                    "outer": acceptance.get("outer"),
                }
            )
        except Stop as stop:
            met = False
            results.append({"probe": probe, "met": False, "stop": stop.reason})
        if not met:
            verdict = "FAIL"
            break

    def budget() -> dict:
        cpu = tree_cpu(service_cpu_s + outer_usage()["cpu_seconds"], slice_cpu_start)
        return {
            "wall_seconds": round(clocks()["raw"] - origin["raw"], 3),
            "cpu_seconds": None if cpu is None else round(cpu, 3),
            "disk_bytes": tree_bytes(root),
        }

    def over(value: dict) -> bool:
        return (
            value["wall_seconds"] > REHEARSAL_WALL_LIMIT
            or value["cpu_seconds"] is None
            or value["cpu_seconds"] > REHEARSAL_CPU_LIMIT
            or value["disk_bytes"] > REHEARSAL_DISK_LIMIT
        )

    if over(budget()):
        verdict = "FAIL"
    summary = {
        "schema": "lisjong-arena-647-hb02-rehearsal/1",
        "verdict": verdict,
        "launcher_sha256": digest,
        "launcher_revision": arguments.launcher_revision,
        "probes": results,
        "service_cpu_seconds": round(service_cpu_s, 3),
        "outer": outer_usage(),
    }
    payload = canonical(summary)
    _write_exclusive(root / "rehearsal.json", payload)
    # rehearsal.json alone is not the result: the budget is taken again after its write
    # (and after the done marker's own room is counted), and rehearsal.done.json says
    # whether the whole rehearsal, saving included, stayed inside the first approval.
    final = budget()
    final["disk_bytes"] += SMALL_FILE_CAP
    late = over(final)
    done = {
        "schema": REHEARSAL_DONE_SCHEMA,
        "rehearsal_sha256": sha256_hex(payload),
        "verdict_written": verdict,
        "late": late,
        "final": final,
    }
    _write_exclusive(root / "rehearsal.done.json", canonical(done))
    # The done write is inside the budget as well (like the production accept): a late
    # finish is FAIL (non-zero exit) even though the done marker says late=false.
    final_again = budget()
    final_again["disk_bytes"] += SMALL_FILE_CAP
    if late or over(final_again):
        verdict = "FAIL"
        final = final_again
    sys.stdout.write(
        json.dumps(
            {**summary, "verdict": verdict, "final": final}, sort_keys=True, indent=1
        )
        + "\n"
    )
    return 0 if verdict == "PASS" else 2


def command_start(arguments) -> int:
    """The one HB0.2 run. Nothing is retried.

    start ignores SIGINT / SIGTERM / SIGHUP so that the acceptance is never cut short. To
    abort, stop the unit (`systemctl --user stop hb02-launch`): start then sees the unit
    end, and the acceptance is INVALID.
    """
    limit_outer()
    plan_bytes = _read_bounded(Path(arguments.plan), SMALL_FILE_CAP, "plan_unreadable")
    require(
        validate_plan(plan_bytes, arguments.plan_sha256)["kind"] == "hb0.2",
        "plan_kind_invalid",
    )
    systemd = Systemd()
    acceptance = start_and_accept(plan_bytes, arguments.plan_sha256, systemd)
    public = {
        key: acceptance[key]
        for key in ("verdict", "reasons", "plan_sha256", "invocation_id")
    }
    sys.stdout.write(json.dumps(public, sort_keys=True, indent=1) + "\n")
    return {"ACCEPTED": 0, "HOLD": 1}.get(acceptance["verdict"], 2)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hb0_647_launch.py", description=__doc__.splitlines()[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)
    home = os.path.expanduser("~")
    base = os.path.join(home, DEFAULT_BASE)

    plan = commands.add_parser("plan")
    plan.add_argument("--python", required=True)
    plan.add_argument("--native-wheel", required=True)
    plan.add_argument("--launcher-revision", required=True)
    plan.add_argument("--ticket-comment-id", required=True, type=int)
    plan.add_argument("--source-dir", default=DEFAULT_SOURCE)
    plan.add_argument("--evidence-dir", default=os.path.join(base, "hb0-2", "launch"))

    check = commands.add_parser("check")
    check.add_argument("--python", required=True)
    check.add_argument("--native-wheel", required=True)
    check.add_argument("--launcher-revision", required=True)
    check.add_argument("--base", default=base)
    check.add_argument("--plan")
    check.add_argument("--plan-sha256")

    rehearse = commands.add_parser("rehearse")
    rehearse.add_argument("--python", required=True)
    rehearse.add_argument("--native-wheel", required=True)
    rehearse.add_argument("--launcher-revision", required=True)
    rehearse.add_argument("--root", default=os.path.join(base, "hb0-2", "rehearsal"))

    start = commands.add_parser("start")
    start.add_argument("--plan", required=True)
    start.add_argument("--plan-sha256", required=True)

    serve_parser = commands.add_parser("serve")
    serve_parser.add_argument("--evidence", required=True)
    serve_parser.add_argument("--plan-sha256", required=True)

    fake = commands.add_parser("fake-runner")
    fake.add_argument("mode", choices=("preflight", "run"))
    fake.add_argument("--behavior", required=True)
    fake.add_argument("--output")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    require(sys.platform == "linux", "linux_required")
    handlers = {
        "plan": command_plan,
        "check": command_check,
        "rehearse": command_rehearse,
        "start": command_start,
        "serve": serve,
        "fake-runner": fake_runner,
    }
    if arguments.command in ("start", "rehearse"):
        # An interrupt must not cut the acceptance short; systemd bounds the unit anyway.
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
    try:
        if arguments.command in ("check", "rehearse", "start"):
            # The kernel-enforced 2 GiB / 1 CPU boundary of the whole tree: re-run inside
            # the cap slice first (identity measurement included), or stop.
            # check / rehearse run under a scope that systemd itself ends at the first
            # approval's 10 minutes (including the environment fingerprint), not only a
            # verdict taken afterwards.
            enter_cap_slice(
                Systemd(),
                list(sys.argv[1:] if argv is None else argv),
                REHEARSAL_WALL_LIMIT if arguments.command != "start" else None,
            )
            verify_cap_slice(Systemd())
        return handlers[arguments.command](arguments)
    except Stop as stop:
        sys.stdout.write(
            json.dumps({"verdict": "STOP", "stop_reason": stop.reason}) + "\n"
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
