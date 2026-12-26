"""外部botの隔離起動（lisbun/lisjong-project#155 T1 段階A）。

``RealSandboxTest`` は本物のsystemd user serviceで自作の偽botを動かす。user managerや
非特権のuser namespaceを使えない環境（CIなど）ではskipするので、実行の有無を結果で確かめる。
"""

import contextlib
import dataclasses
import functools
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_miai_teacher_connection_check as connection
from _miai_teacher_block_fixtures import synthetic
from _miai_teacher_fake_analysis import recorded
from _miai_teacher_fake_bot import STARTED
from _miai_teacher_fixtures import (
    MEASURED,
    SPEC,
    PassivePolicy,
    needs_stage_a_engine,
)
from _miai_teacher_log_fixtures import recorded_table, riichi_log, script_of
from _miai_teacher_stage_fixtures import MEASURED_PLAN, outside

from lisjong_arena.miai_teacher import block, sandbox
from lisjong_arena.miai_teacher.__main__ import read_bot
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.log_answers import analyzing, ask_seat
from lisjong_arena.miai_teacher.sandbox import (
    UNIT_PREFIX,
    BoundFile,
    ExternalBot,
    SandboxedBot,
    SandboxLimits,
    SystemFile,
    content_sha256,
    own_scope,
    remove_units,
    service_argv,
    teacher_units,
    verify_files,
)
from lisjong_arena.miai_teacher.seat import require_same_replies
from lisjong_arena.miai_teacher.stage_a import read_stage, run_stage
from lisjong_arena.miai_teacher.stage_a_plan import MEASUREMENT_SEEDS

FAKE_BOT = Path(__file__).with_name("_miai_teacher_fake_bot.py")
LIMITS = SandboxLimits(
    memory_bytes=256 * 1024 * 1024,
    tasks=8,
    cpu_percent=100,
    runtime_seconds=60,
    scratch_bytes=1024 * 1024,
    reply_seconds=5.0,
    line_bytes=64 * 1024,
    output_bytes=1024 * 1024,
    start_seconds=15.0,
    stop_seconds=5.0,
)
START = b'{"type":"start_game","id":0}'
OWN_DRAW = b'{"type":"tsumo","actor":0,"pai":"5m"}'
OWN_DISCARD = b'{"type":"dahai","actor":0,"pai":"5m","tsumogiri":true}'
NONE = b'{"type":"none"}'
CONTROLLERS = {"cpu", "memory", "pids"}


@functools.cache
def sandbox_unavailable() -> str | None:
    """この環境で隔離を試せない理由。試せるなら ``None``。"""
    if sys.platform != "linux" or shutil.which("systemd-run") is None:
        return "systemd-run is not available"
    if os.geteuid() == 0:
        return "a bot never runs as root"
    probe = ["systemd-run", "--user", "--pipe", "--wait", "--quiet", "--collect"]
    probe += ["-p", "TemporaryFileSystem=/:ro", "-p", "PrivateNetwork=yes"]
    probe += ["-p", "BindReadOnlyPaths=/usr /lib /lib64", "/usr/bin/true"]
    try:
        done = subprocess.run(probe, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "the systemd user manager does not answer"
    if done.returncode:
        return f"the user manager cannot isolate a service: {done.stderr.strip()}"
    return None


def controllers_available() -> bool:
    text = (sandbox.CGROUP_ROOT / "cgroup.controllers").read_text(encoding="ascii")
    return set(text.split()) >= CONTROLLERS


@contextlib.contextmanager
def without_controllers():
    """上限の検査は、controllerのない環境では必ず失敗する（それが正しい動作）。

    ほかの隔離を試すために、その環境に限って外す。
    """
    if controllers_available():
        yield
        return
    usage = {"cpu_microseconds": 1, "memory_peak_bytes": 1}
    with (
        mock.patch.object(sandbox, "limit_problems", return_value=[]),
        mock.patch.object(SandboxedBot, "usage", return_value=usage),
    ):
        yield


def isolated_block(destination, spec, *, wheel_path, check):
    """段階Aのブロックのprocessで動く。隔離・聞き直し・保存は本物で、相手はtest用Policy。

    時間を短くするため、seedごとに1つの配置だけを対局し、ほかは合成した半荘にする。最初の
    2ブロックは、その配置の聞き直しもする。
    """
    real = block.play_hanchan

    def played(spec, placement, run_id, check):
        if placement == MEASUREMENT_SEEDS.index(spec.seed):
            return real(spec, placement, run_id, check)
        return synthetic(spec, placement, run_id=run_id)

    with (
        without_controllers(),
        mock.patch.object(block, "play_hanchan", played),
        mock.patch.object(block, "resolve_factory", return_value=PassivePolicy),
        mock.patch.object(block, "measure_environment", lambda _wheel: MEASURED),
    ):
        return block.run_planned_block(
            destination, spec, wheel_path=wheel_path, check=check
        )


def deaf_block(destination, spec, *, wheel_path, check):
    """1つのブロックが止まった時、ほかは対局の途中で、止める合図を見ない。"""
    ready = destination.with_name("ready")
    if destination.name == "00":
        while not ready.exists():
            time.sleep(0.05)
        raise TeacherStop("illegal_action")
    owner = own_scope()
    with without_controllers(), SandboxedBot(spec.teacher, 0, owner) as running:
        running.exchange(START, time.monotonic() + 60)
        if destination.name == "01":
            ready.touch()
        time.sleep(120)


def deaf_forever_block(destination, spec, *, wheel_path, check):
    """``waiting_block`` と同じbotを動かし、止める合図も見ない。"""
    waiting_block(destination, spec, wheel_path=wheel_path, check=lambda: None)


def waiting_block(destination, spec, *, wheel_path, check):
    """入力の終わりにも停止の依頼にも応じないbotを動かしたまま、止める合図を待つ。"""
    with without_controllers(), SandboxedBot(spec.teacher, 0, own_scope()):
        destination.with_name(f"{destination.name}.ready").touch()
        while True:
            check()
            time.sleep(0.05)


def scope_main(description: str, destination: str, player: str, stop: str) -> None:
    """scopeの中で動くprogram。隔離した偽botで計測を実行し、結果か理由を1行で返す。"""
    plan = dataclasses.replace(MEASURED_PLAN, teacher=read_bot(description))
    real = {"remove_units": remove_units, "teacher_units": teacher_units}
    with outside(plan, globals()[player], STOP_SECONDS=float(stop), **real):
        try:
            stage = run_stage(
                destination, plan, plan_digest=plan.digest, wheel_path="unused"
            )
        except TeacherStop as error:
            print(json.dumps({"reason": error.reason}))
        else:
            print(json.dumps({"receipt": stage.receipt_sha256}))


@functools.cache
def python_files(directory: str) -> dict[str, tuple]:
    """偽botを動かすための、小さなPython一式（標準ライブラリと、OSの共有ライブラリ）。"""
    executable = os.path.realpath(sys.executable)
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    ignored = ("site-packages", "test", "__pycache__", "idlelib", "tkinter")
    shutil.copytree(
        Path(os.__file__).parent,
        Path(directory, "lib", version),
        ignore=shutil.ignore_patterns(*ignored, "ensurepip", "config-*", "lib2to3"),
        symlinks=True,
    )
    Path(directory, "bin").mkdir()
    shutil.copy2(executable, Path(directory, "bin", "python3"))
    shutil.copy2(FAKE_BOT, Path(directory, "fake_bot.py"))
    listing = subprocess.run(
        ["ldd", executable], capture_output=True, check=True, text=True
    ).stdout
    libraries = [
        part for line in listing.splitlines() for part in line.split() if part[0] == "/"
    ]
    libraries = [name for name in libraries if name not in sandbox.SYSTEM_FILES]
    return {
        "files": (BoundFile.measure(directory, "/bot/python"),),
        "system_files": tuple(SystemFile.measure(x) for x in dict.fromkeys(libraries)),
    }


def fake_bot(directory: str, *mode: str, **limits) -> ExternalBot:
    return ExternalBot(
        identity=f"fake-{mode[0]}",
        argv=(
            "/bot/python/bin/python3",
            "-I",
            "-S",
            "-B",
            "/bot/python/fake_bot.py",
            "{seat}",
            *mode,
        ),
        **python_files(directory),
        limits=dataclasses.replace(LIMITS, **limits),
    )


def small_bot(directory: Path, **changes) -> ExternalBot:
    program = directory / "bot"
    program.write_bytes(b"program")
    values = {
        "identity": "small",
        "argv": ("/bot/program", "--seat", "{seat}"),
        "files": (BoundFile.measure(program, "/bot/program"),),
        "system_files": (),
        "limits": LIMITS,
    }
    return ExternalBot(**{**values, **changes})


class DescriptionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()

    def test_command_shows_only_the_listed_files(self):
        bot = small_bot(self.directory)
        command = service_argv(bot, 2, "unit.service", "/empty")
        properties = [
            item.removeprefix("--property=")
            for item in command
            if item.startswith("--property=")
        ]
        binds = [item for item in properties if item.startswith("Bind")]
        source = bot.files[0].source
        self.assertEqual(
            binds,
            [
                "BindReadOnlyPaths="
                + " ".join(f"{os.path.realpath(x)}:{x}" for x in sandbox.SYSTEM_FILES)
                + f" /dev/null /dev/urandom /empty:/sys {source}:/bot/program"
            ],
        )
        for required in (
            "TemporaryFileSystem=/:ro,mode=0755,size=64k",
            "PrivateNetwork=yes",
            "RestrictAddressFamilies=",
            "UnsetEnvironment=GCONV_PATH GLIBC_TUNABLES LD_AUDIT LD_LIBRARY_PATH "
            "LD_PRELOAD LOCPATH",
            "NoNewPrivileges=yes",
            "CapabilityBoundingSet=",
            "KillMode=control-group",
            "MemorySwapMax=0",
            f"MemoryMax={LIMITS.memory_bytes}",
            f"TasksMax={LIMITS.tasks}",
            f"RuntimeMaxSec={LIMITS.runtime_seconds}",
        ):
            self.assertIn(required, properties)
        tail = command[command.index("--") + 1 :]
        self.assertEqual(
            tail,
            ["/usr/bin/env", "-i", "LC_ALL=C", "/usr/bin/sh", "-c"]
            + [sandbox.GATE_SCRIPT, "sh", "/bot/program", "--seat", "2"],
        )
        self.assertIn("--expand-environment=no", command)
        self.assertFalse(any("BindsTo" in item for item in command))
        bound = service_argv(bot, 2, "unit.service", "/empty", "run-1.scope")
        added = {"--property=BindsTo=run-1.scope", "--property=After=run-1.scope"}
        self.assertEqual(set(bound) - set(command), added)

    def test_only_an_active_scope_of_the_user_is_the_owner(self):
        process = self.directory / "self"
        process.mkdir()
        group = "/user.slice/app.slice/run-1.scope"
        active = {"ActiveState": "active", "ControlGroup": group}
        for text, state, accepted in (
            (f"0::{group}\n", active, True),
            (f"1:cpu:/\n0::{group}\n", active, True),
            # 同じ名前の、別のmanagerのscope
            (f"0::{group}\n", {**active, "ControlGroup": "/run-1.scope"}, False),
            (f"0::{group}\n", {**active, "ActiveState": "inactive"}, False),
            (f"0::{group}\n", None, False),
            ("0::/user.slice/run-1.service\n", active, False),
            ("0::/\n", active, False),
            ("", active, False),
        ):
            (process / "cgroup").write_text(text, encoding="utf-8")
            with (
                self.subTest(text=text, state=state),
                mock.patch.object(sandbox, "PROC_ROOT", self.directory),
                mock.patch.object(sandbox, "_properties", return_value=state),
            ):
                if accepted:
                    self.assertEqual(sandbox.own_scope(), "run-1.scope")
                    continue
                with self.assertRaisesRegex(TeacherStop, "not in an active scope"):
                    sandbox.own_scope()

    def test_the_gate_starts_the_program_only_after_the_permission(self):
        """門番のscriptだけを、隔離なしで試す。"""
        marker = self.directory / "marker"

        def gate(script, line):
            command = ["/usr/bin/sh", "-c", script, "sh"]
            command += ["/usr/bin/touch", str(marker)]
            return subprocess.run(command, input=line, capture_output=True, timeout=10)

        # system callを拒否していなければ、許可が来ても起動しない
        done = gate(sandbox.GATE_SCRIPT, b"open\n")
        self.assertEqual((done.returncode, done.stdout), (1, b"unfiltered\n"))
        self.assertFalse(marker.exists())
        filtered = sandbox.GATE_SCRIPT.replace("kill -0 $$", "false", 1)
        self.assertNotEqual(filtered, sandbox.GATE_SCRIPT)
        for line in (b"", b"\n", b"closed\n", b"open", b"open x\n", b"$(open)\n"):
            with self.subTest(line=line):
                done = gate(filtered, line)
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse(marker.exists())
        done = gate(filtered, b"open\n")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, sandbox.GATE_WAITING + b"\n")
        self.assertTrue(marker.exists())

    def test_syscalls_reaching_other_processes_are_denied(self):
        denied = set(sandbox.DENIED_SYSCALLS)
        self.assertLessEqual(
            {"kill", "tgkill", "tkill", "pidfd_send_signal", "process_vm_readv"}, denied
        )
        self.assertLessEqual({"@debug", "@mount", "@resources", "unshare"}, denied)

    def test_identity_follows_the_content_and_not_the_location(self):
        first = small_bot(self.directory)
        other = self.directory / "elsewhere"
        other.mkdir()
        self.assertEqual(first.to_document(), small_bot(other).to_document())
        Path(first.files[0].source).write_bytes(b"another program")
        self.assertNotEqual(
            first.to_document(),
            dataclasses.replace(
                first, files=(BoundFile.measure(first.files[0].source, "/bot/program"),)
            ).to_document(),
        )

    def test_files_are_compared_where_the_bot_sees_them(self):
        bot = small_bot(self.directory)
        root = self.directory / "root"
        seen = root / "bot" / "program"
        seen.parent.mkdir(parents=True)
        seen.write_bytes(b"program")
        verify_files(bot, root)
        seen.write_bytes(b"replaced")
        with self.assertRaisesRegex(TeacherStop, "bundle_mismatch"):
            verify_files(bot, root)
        seen.unlink()
        seen.symlink_to(bot.files[0].source)
        with self.assertRaisesRegex(TeacherStop, "bundle_mismatch"):
            verify_files(bot, root)

    def test_files_outside_the_bot_area_must_belong_to_the_system(self):
        bot = small_bot(self.directory)
        sandbox.require_system_files(bot)
        own = self.directory / "sh"
        own.write_bytes(b"")
        own.chmod(0o777)
        with mock.patch.object(sandbox, "SYSTEM_FILES", (str(own),)):
            with self.assertRaisesRegex(TeacherStop, "sandbox_unavailable"):
                sandbox.require_system_files(bot)
        name = sandbox.SYSTEM_FILES[-1]
        library = SystemFile("/lib/x86_64-linux-gnu/libm.so.6", "0" * 64)
        bot = dataclasses.replace(bot, system_files=(library,))
        for found in (
            {"st_uid": 1000, "st_mode": 0o100755},
            {"st_uid": 0, "st_mode": 0o100775},
            {"st_uid": 0, "st_mode": 0o100757},
            {"st_uid": 0, "st_mode": 0o040755},
        ):
            real = os.stat(name)

            def fake(path, real=real, found=found):
                return mock.Mock(**found) if path == library.path else real

            with (
                self.subTest(found=found),
                mock.patch.object(sandbox.os, "stat", fake),
                self.assertRaisesRegex(TeacherStop, "libm.so.6 is not system-owned"),
            ):
                sandbox.require_system_files(bot)

    def test_nothing_of_the_bot_is_shown_where_the_gate_looks(self):
        """門番の起動に関わる場所・その親・重なるmountは、起動の前に拒否する。"""
        good = small_bot(self.directory).files[0]
        targets = ["/", "/etc", "/etc/ld.so.preload", "/etc/ld.so.cache", "/usr"]
        targets += ["/usr/bin", "/usr/lib", "/lib", "/lib64", "/lib/x86_64-linux-gnu"]
        targets += ["/lib/x86_64-linux-gnu/glibc-hwcaps", "/lib/x86_64-linux-gnu/x.so"]
        targets += ["/opt/bot", "/botx", "/tmp", "/tmp/x", "/sys", "/proc/x"]
        targets += ["/dev", "/dev/kvm", *sandbox.SYSTEM_FILES]
        targets += ["/bot", "/bot/program", "/bot/program/inner"]
        launched = mock.patch.object(sandbox.subprocess, "Popen")
        with launched as popen:
            for target in targets:
                extra = dataclasses.replace(good, target=target)
                with self.subTest(target=target), self.assertRaises(ValueError):
                    small_bot(self.directory, files=(good, extra))
            for path in (
                "/etc/ld.so.preload",
                "/bot/x.so",
                "/lib",
                "/lib/../etc/ld.so.preload",
                "/home/user/x.so",
                "/lib/x86_64-linux-gnu",
                *sandbox.SYSTEM_FILES,
            ):
                library = SystemFile(path, "0" * 64)
                with self.subTest(path=path), self.assertRaises(ValueError):
                    small_bot(self.directory, system_files=(library,))
            library = SystemFile("/lib/x86_64-linux-gnu/libm.so.6", "0" * 64)
            with self.assertRaises(ValueError):
                small_bot(self.directory, system_files=(library, library))
        popen.assert_not_called()

    def test_system_files_are_part_of_the_identity(self):
        library = SystemFile("/lib/x86_64-linux-gnu/libm.so.6", "0" * 64)
        documents = [
            small_bot(self.directory, system_files=files).to_document()
            for files in (
                (),
                (library,),
                (dataclasses.replace(library, sha256="1" * 64),),
            )
        ]
        self.assertEqual(len({json.dumps(x, sort_keys=True) for x in documents}), 3)

    def test_directory_digest_covers_names_kinds_links_and_content(self):
        tree = self.directory / "tree"
        (tree / "inner").mkdir(parents=True)
        (tree / "inner" / "a").write_bytes(b"1")
        digests = {content_sha256(tree)}
        (tree / "inner" / "a").write_bytes(b"2")
        digests.add(content_sha256(tree))
        (tree / "inner" / "a").rename(tree / "inner" / "b")
        digests.add(content_sha256(tree))
        (tree / "link").symlink_to("inner/b")
        digests.add(content_sha256(tree))
        (tree / "link").unlink()
        (tree / "link").symlink_to("inner/c")
        digests.add(content_sha256(tree))
        self.assertEqual(len(digests), 5)

    def test_links_that_can_leave_the_directory_are_rejected(self):
        for link in (
            "/usr/bin/sh",
            "../../outside",
            "a/../../../outside",
            "a/../b",
            "a//b",
            "",
        ):
            with self.subTest(link=link):
                self.assertFalse(sandbox._stays_inside(link, 1))
        for link in ("a", "a/b", "../a", ".."):
            with self.subTest(link=link):
                self.assertTrue(sandbox._stays_inside(link, 1))
        tree = self.directory / "tree"
        (tree / "inner").mkdir(parents=True)
        (tree / "inner" / "up").symlink_to("../program")
        content_sha256(tree)
        for link in ("../../program", "/usr/bin/sh"):
            (tree / "inner" / "up").unlink()
            (tree / "inner" / "up").symlink_to(link)
            with self.subTest(link=link):
                with self.assertRaisesRegex(TeacherStop, "links outside"):
                    content_sha256(tree)

    def test_the_executable_is_checked_like_every_other_path(self):
        directory = self.directory / "app"
        directory.mkdir()
        files = (BoundFile.measure(directory, "/bot/app"),)
        small_bot(self.directory, files=files, argv=("/bot/app/bin/program",))
        for name in (
            "/bot/app/../../usr/bin/sh",
            "/bot/app/./program",
            "/bot/app//program",
            "/bot/app/A=1",
            "/bot/app/{seat}",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                small_bot(self.directory, files=files, argv=(name,))

    def test_units_of_a_killed_process_are_removed_or_reported(self):
        left = ["lisjong-teacher-7-a.service", "lisjong-teacher-7-b.service"]
        calls = []

        def systemctl(*arguments):
            calls.append(arguments)
            if arguments[0] == "list-units":
                self.assertEqual(arguments[-1], "lisjong-teacher-7-*")
                return "".join(f"{unit} loaded active running x\n" for unit in left)
            if arguments[0] == "reset-failed":
                left.remove(arguments[1])
            return ""

        with mock.patch.object(sandbox, "_systemctl", systemctl):
            sandbox.remove_units(7, 1.0)
        self.assertEqual(left, [])
        self.assertIn(
            (
                "kill",
                "--kill-whom=all",
                "--signal=SIGKILL",
                f"{UNIT_PREFIX}7-a.service",
            ),
            calls,
        )
        for answer in ("lisjong-teacher-7-a.service loaded active\n", None):
            with (
                self.subTest(answer=answer),
                mock.patch.object(sandbox, "_systemctl", return_value=answer),
                self.assertRaisesRegex(TeacherStop, "recovery_unconfirmed"),
            ):
                sandbox.remove_units(7, 0.0)

    def test_unsafe_descriptions_are_rejected(self):
        good = small_bot(self.directory).files[0]
        for files in (
            (dataclasses.replace(good, source="/a b"),),
            (dataclasses.replace(good, source="/a:/b"),),
            (dataclasses.replace(good, source="/a/../b"),),
            (dataclasses.replace(good, target="relative"),),
            (dataclasses.replace(good, target="/bot/other"),),
            (good, good),
        ):
            with self.subTest(files=files), self.assertRaises(ValueError):
                small_bot(self.directory, files=files)
        for argument in ("$HOME", "%h", "a b", "", "x\ny"):
            with self.subTest(argument=argument), self.assertRaises(ValueError):
                small_bot(self.directory, argv=("/bot/program", argument))
        with self.assertRaises(ValueError):
            small_bot(self.directory, argv=("/usr/bin/python3",))
        with self.assertRaises(ValueError):
            small_bot(self.directory, limits=dataclasses.replace(LIMITS, tasks=0))

    def test_root_never_runs_a_bot(self):
        with mock.patch.object(sandbox.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(TeacherStop, "sandbox_unavailable"):
                SandboxedBot(small_bot(self.directory), 0)

    def test_limits_are_compared_with_the_values_in_the_kernel(self):
        group = self.directory / "group"
        group.mkdir()
        values = {
            "cpu.max": "100000 100000",
            "memory.max": str(LIMITS.memory_bytes),
            "memory.swap.max": "0",
            "pids.max": str(LIMITS.tasks),
        }
        for name, value in values.items():
            (group / name).write_text(f"{value}\n", encoding="ascii")
        self.assertEqual(sandbox.limit_problems(group, LIMITS), [])
        for name in values:
            with self.subTest(name=name):
                (group / name).write_text("max\n", encoding="ascii")
                self.assertEqual(sandbox.limit_problems(group, LIMITS), [name])
                (group / name).unlink()
                self.assertEqual(sandbox.limit_problems(group, LIMITS), [name])
                (group / name).write_text(f"{values[name]}\n", encoding="ascii")

    def test_only_an_empty_or_removed_cgroup_counts_as_recovered(self):
        group = self.directory / "group"
        self.assertIsNone(sandbox.group_doubt(group))
        group.mkdir()
        self.assertRegex(sandbox.group_doubt(group), "cannot be read")
        events = group / "cgroup.events"
        for content, doubt in (
            (b"populated 0\nfrozen 0\n", None),
            (b"populated 1\nfrozen 0\n", "processes remain"),
            (b"", "unknown"),
            (b"frozen 0\n", "unknown"),
            (b"populated 00\n", "unknown"),
            (b"\xff", "cannot be read"),
        ):
            with self.subTest(content=content):
                events.write_bytes(content)
                found = sandbox.group_doubt(group)
                if doubt is None:
                    self.assertIsNone(found)
                else:
                    self.assertRegex(found, doubt)
        events.unlink()
        events.mkdir()
        self.assertRegex(sandbox.group_doubt(group), "cannot be read")

    def _stopped(self, systemctl, *, group: Path | None, error=None):
        """起動した後の状態から止める。serviceの代わりに、ただのprocessを使う。"""
        limits = dataclasses.replace(LIMITS, stop_seconds=0.2)
        with mock.patch.object(sandbox.os, "geteuid", return_value=1000):
            running = SandboxedBot(small_bot(self.directory, limits=limits), 2)
        client = running._client = subprocess.Popen(["sleep", "60"])
        self.addCleanup(client.kill)
        running._group = group
        tree = self.directory / "tree"
        tree.mkdir(exist_ok=True)
        with (
            mock.patch.object(sandbox, "_systemctl", systemctl),
            mock.patch.object(sandbox, "CGROUP_ROOT", tree),
        ):
            try:
                running.__exit__(None, error, None)
            finally:
                self.assertIsNotNone(client.poll())

    def test_an_unconfirmed_recovery_is_a_stop_that_keeps_the_first_error(self):
        gone = "LoadState=not-found\nActiveState=inactive\nMainPID=0\n"
        active = "LoadState=loaded\nActiveState=active\nMainPID=7\n"
        unreadable = self.directory / "unreadable"
        unreadable.mkdir()
        absent = self.directory / "absent"
        self._stopped(lambda *_: gone, group=absent)
        self._stopped(lambda *_: gone, group=None)
        first = TeacherStop("reply_timeout")
        for name, answer, group in (
            ("both", None, unreadable),
            ("events", gone, unreadable),
            ("systemctl", None, absent),
            ("incomplete", "LoadState=not-found\n", absent),
            ("active", active, absent),
            ("no group", None, None),
        ):
            for error in (None, first):
                with self.subTest(name=name, error=error):
                    with self.assertRaises(TeacherStop) as caught:
                        self._stopped(lambda *_: answer, group=group, error=error)
                    self.assertEqual(caught.exception.reason, "recovery_unconfirmed")
                    self.assertIs(caught.exception.__cause__, error)
                    self.assertEqual(caught.exception.context, {"seat": 2})
        # cgroupの場所を控える前に失敗しても、残っていれば見つける
        (self.directory / "tree").mkdir(exist_ok=True)
        with mock.patch.object(sandbox.secrets, "token_hex", return_value="x"):
            left = self.directory / "tree" / "a.slice"
            left = left / f"lisjong-teacher-{os.getpid()}-x.service"
            left.mkdir(parents=True)
            (left / "cgroup.events").write_bytes(b"populated 1\n")
            with self.assertRaisesRegex(TeacherStop, "processes remain"):
                self._stopped(lambda *_: gone, group=None)

    def test_a_failed_systemctl_differs_from_an_empty_answer(self):
        failed = subprocess.CompletedProcess([], 1, stdout="LoadState=x\n")
        for result in (
            {"return_value": failed},
            {"side_effect": subprocess.TimeoutExpired("systemctl", 10)},
            {"side_effect": FileNotFoundError()},
        ):
            with mock.patch.object(sandbox.subprocess, "run", **result):
                self.assertIsNone(sandbox._systemctl("stop", "x"))
                self.assertIsNone(sandbox._properties("x", "LoadState"))

    def test_an_ordinary_process_is_not_accepted_as_isolated(self):
        problems = sandbox.isolation_problems(
            Path("/proc/self"), small_bot(self.directory)
        )
        for name in (
            "environment",
            "mnt_namespace",
            "net_namespace",
            "no_new_privileges",
            "syscall_filter",
            "user_namespace",
        ):
            self.assertIn(name, problems)
        self.assertTrue(any(item.startswith("mounts") for item in problems))


class RealSandboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reason = sandbox_unavailable()
        if reason is not None:
            raise unittest.SkipTest(reason)
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = os.path.realpath(temporary.name)

    def setUp(self):
        # 停止した時も、読取りthreadは例外なしに終わる
        hook = mock.patch.object(threading, "excepthook").start()
        self.addCleanup(hook.assert_not_called)
        self.addCleanup(mock.patch.stopall)
        self.enterContext(without_controllers())

    def _units(self) -> str:
        return subprocess.run(
            ["systemctl", "--user", "list-units", "--all", "--no-legend"]
            + ["lisjong-teacher-*"],
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()

    def _exchange(self, running: SandboxedBot, line: bytes, seconds=5.0) -> bytes:
        return running.exchange(line, time.monotonic() + seconds)

    def _assert_nothing_left(self, running: SandboxedBot) -> None:
        self.assertIsNone(running.doubt())
        self.assertEqual(self._units(), "")

    def _assert_never_started(
        self, bot: ExternalBot, message: str, owner: str | None = None
    ) -> SandboxedBot:
        """起動を許可する前に止まり、botのコードが1行も動いていないこと。"""
        running = SandboxedBot(bot, 0, owner)
        with self.assertRaisesRegex(TeacherStop, message):
            running.__enter__()
        self.assertNotIn(STARTED, running._channel.stderr_tail())
        self._assert_nothing_left(running)
        return running

    def _run_until_stop(self, bot: ExternalBot, seconds: float = 5.0) -> TeacherStop:
        with self.assertRaises(TeacherStop) as caught:
            with SandboxedBot(bot, 0) as running:
                self.assertEqual(self._exchange(running, START), NONE)
                reply = self._exchange(running, OWN_DRAW, seconds)
                self.assertEqual(reply, OWN_DISCARD)
                running.finish()
        self._assert_nothing_left(running)
        return caught.exception

    def test_normal_exchange_and_exit(self):
        with SandboxedBot(fake_bot(self.directory, "normal"), 0) as running:
            self.assertEqual(self._exchange(running, START), NONE)
            self.assertEqual(self._exchange(running, OWN_DRAW), OWN_DISCARD)
            if controllers_available():
                self.assertGreater(running.usage()["cpu_microseconds"], 0)
                self.assertGreater(running.usage()["memory_peak_bytes"], 0)
            running.finish()
        self.assertIn(STARTED, running._channel.stderr_tail())
        self._assert_nothing_left(running)

    def test_the_bot_cannot_reach_anything_outside(self):
        victim = subprocess.Popen(["sleep", "60"])
        self.addCleanup(victim.wait)
        self.addCleanup(victim.kill)
        secret = Path(self.directory).parent / f"secret-{os.getpid()}"
        secret.write_text("secret", encoding="ascii")
        self.addCleanup(secret.unlink)
        bot = fake_bot(self.directory, "escape", str(victim.pid), str(secret))
        with (
            mock.patch.dict(os.environ, {"LISJONG_TEST_SECRET": "x"}),
            SandboxedBot(bot, 0) as running,
        ):
            report = json.loads(self._exchange(running, START, 10.0))
        self.assertIsNone(victim.poll())
        self.assertEqual(report.pop("environment"), {"LC_ALL": "C"})
        self.assertEqual(report.pop("system"), [])
        self.assertEqual(report.pop("write_scratch"), "allowed")
        self.assertLessEqual(
            set(report.pop("root")),
            {"bot", "dev", "lib", "lib64", "opt", "sys", "tmp", "usr"},
        )
        for name, result in report.items():
            with self.subTest(name=name):
                self.assertRegex(result, "^denied:")

    def test_faults_stop_the_bot_and_leave_nothing_behind(self):
        for mode, reason in {
            "crash": "bot_exited",
            "exit-code": "bot_exited",
            "late": "unexpected_output",
            "partial": "unexpected_output",
        }.items():
            with self.subTest(mode=mode):
                stop = self._run_until_stop(fake_bot(self.directory, mode))
                self.assertEqual(stop.reason, reason)

    def test_no_reply_in_time(self):
        started = time.monotonic()
        stop = self._run_until_stop(fake_bot(self.directory, "silent"), 1.0)
        self.assertEqual(stop.reason, "reply_timeout")
        self.assertLess(time.monotonic() - started, 20)

    def test_endless_output_is_cut(self):
        stop = self._run_until_stop(fake_bot(self.directory, "flood"))
        self.assertIn(stop.reason, ("line_limit", "output_limit"))

    def test_an_extra_line_is_rejected(self):
        bot = fake_bot(self.directory, "extra")
        with self.assertRaisesRegex(TeacherStop, "unexpected_output"):
            with SandboxedBot(bot, 0) as running:
                self._exchange(running, OWN_DRAW)
                time.sleep(0.5)
                self._exchange(running, START)

    def test_children_are_killed_with_the_bot(self):
        with SandboxedBot(fake_bot(self.directory, "child"), 0) as running:
            self.assertEqual(self._exchange(running, START), NONE)
            group = running._group
            pids = (group / "cgroup.procs").read_text(encoding="ascii").split()
            self.assertEqual(len(pids), 2)
        self._assert_nothing_left(running)
        for pid in pids:
            self.assertFalse(Path("/proc", pid).exists())

    @needs_stage_a_engine
    def test_one_hanchan_with_two_isolated_bots(self):
        """実engineの1半荘を、隔離した偽bot 2席とtest用Policy 2席で最後まで進める。"""
        spec = dataclasses.replace(
            SPEC,
            teacher=fake_bot(self.directory, "normal", runtime_seconds=600),
            replay_placements=(3,),
        )
        with mock.patch.object(block, "resolve_factory", return_value=PassivePolicy):
            played = block.play_hanchan(spec, 3, "0" * 32)
        self.assertEqual([row["seat"] for row in played.teacher_seats], [1, 2])
        for row in played.teacher_seats:
            self.assertGreater(row["usage"]["cpu_microseconds"], 0)
            self.assertGreater(len(row["decision_lines"]), 100)
        self.assertEqual(self._units(), "")

    def _recorded_bot(self, table: dict) -> ExternalBot:
        """行の列ごとに、決めておいた答えを返す隔離したbot。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = Path(os.path.realpath(temporary.name), "answers.json")
        source.write_text(json.dumps(table), encoding="utf-8")
        shown = "/bot/answers.json"
        bot = fake_bot(self.directory, "recorded", shown)
        return dataclasses.replace(
            bot, files=(*bot.files, BoundFile.measure(source, shown))
        )

    def _check(self, table: dict):
        bot = self._recorded_bot(table)
        return connection.tool.Check(bot, None, time.monotonic())

    @needs_stage_a_engine
    def test_the_connection_check_with_isolated_bots(self):
        """手を並べるbotも、対局と同じbotも、隔離したまま最後まで比べる。"""
        scripts = [script for script in connection.fixed() if len(script.choices) > 3]
        table = {}
        for script in scripts[:4]:
            table |= recorded(script)
        used = self._check(table).run(scripts[:4])
        self.assertEqual(len(used), 4)
        self.assertEqual(self._units(), "")

        listing, _ = next(answers for answers in table.values() if answers[0]["top_k"])
        listing["top_k"].pop()
        wrong = self._check(table)
        with self.assertRaisesRegex(TeacherStop, "action_mismatch"):
            wrong.run(scripts[:4])
        self.assertEqual(self._units(), "")

    def test_answers_to_a_log_with_an_isolated_bot(self):
        """段階B：牌譜への答えを集め、新しいprocessへ聞き直す。"""
        script = script_of(riichi_log("5p", "5pr", ("4p", False, True)))
        bot = analyzing(self._recorded_bot(recorded_table(script)))
        limits = {"start_seconds": 5.0, "reply_seconds": 5.0}
        with SandboxedBot(bot, script.seat) as running:
            found = ask_seat(script, running, **limits)
            running.finish()
        self._assert_nothing_left(running)
        self.assertEqual(len(found.answers), 1)
        with SandboxedBot(bot, script.seat) as running:
            require_same_replies(running, found.transcript, **limits)
            running.finish()
        self._assert_nothing_left(running)

    def _start_stage(self, player: str, mode="normal", *, stop_seconds=180):
        """本物のscopeの中で、段階Aの計測を始める。上限はscopeに付けない。"""
        bot = fake_bot(
            self.directory,
            mode,
            runtime_seconds=600,
            reply_seconds=30.0,
            output_bytes=1 << 24,
        )
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        description = Path(temporary.name, "bot.json")
        description.write_text(json.dumps(dataclasses.asdict(bot)), encoding="utf-8")
        destination = Path(temporary.name, "stage")
        scope = f"lisjong-arena-test-{secrets.token_hex(6)}.scope"
        program = (
            "import sys, test_miai_teacher_sandbox as t; t.scope_main(*sys.argv[1:])"
        )
        process = subprocess.Popen(
            ["systemd-run", "--user", "--scope", "--quiet", f"--unit={scope}"]
            + [sys.executable, "-c", program, str(description), str(destination)]
            + [player.__name__, str(stop_seconds)],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        plan = dataclasses.replace(MEASURED_PLAN, teacher=bot)
        return process, scope, destination, plan

    @needs_stage_a_engine
    def test_a_whole_measurement_with_isolated_bots(self):
        process, _, destination, plan = self._start_stage(isolated_block)
        answer = json.loads(process.communicate()[0])
        stage = read_stage(destination, plan, receipt_sha256=answer["receipt"])
        self.assertGreater(stage.summary["teacher"]["decisions"], 1_000)
        self.assertEqual(self._units(), "")

    def test_bots_of_a_killed_block_process_are_removed(self):
        process, *_ = self._start_stage(deaf_block, stop_seconds=1)
        answer = json.loads(process.communicate()[0])
        self.assertEqual(answer, {"reason": "illegal_action"})
        self.assertEqual(self._units(), "")

    def _wait_until(self, condition, seconds=60):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)

    def test_no_bot_outlives_the_arena(self):
        """Arenaのprocessがまとめて、または親だけが強制終了しても、botは残らない。"""

        def kill_all(_process, scope):
            kill = ["systemctl", "--user", "kill", "--kill-whom=all"]
            subprocess.run([*kill, "--signal=SIGKILL", scope], check=True)

        def kill_parent(process, _scope):
            process.kill()

        for name, player, kill in (
            # ブロックは合図を見ないので、止められるのはsystemdだけ
            ("all", deaf_forever_block, kill_all),
            ("parent", waiting_block, kill_parent),
        ):
            with self.subTest(name=name):
                process, scope, destination, _ = self._start_stage(player, "deaf")
                blocks = destination / "blocks"
                self._wait_until(lambda: len(list(blocks.glob("*.ready"))) == 4)
                units = teacher_units()
                states = [sandbox._properties(unit, "MainPID") for unit in units]
                pids = [state["MainPID"] for state in states]
                self.assertEqual(len(pids), 4)
                self.assertTrue(all(Path("/proc", pid).exists() for pid in pids))
                kill(process, scope)
                process.wait()
                self._wait_until(lambda: not teacher_units())
                self.assertFalse(any(Path("/proc", pid).exists() for pid in pids))
                show = ["systemctl", "--user", "is-active", "--quiet", scope]
                self._wait_until(lambda: subprocess.run(show, check=False).returncode)
                self.assertFalse((destination / "outcome").exists())

    def test_no_bot_code_runs_when_its_lifetime_is_not_bound(self):
        """``init.scope`` は、user managerに必ずある、動いているscope。"""
        bot, owner = fake_bot(self.directory, "normal"), "init.scope"
        with SandboxedBot(bot, 0, owner) as running:
            self.assertEqual(self._exchange(running, START), NONE)
        self._assert_nothing_left(running)
        original = service_argv
        for name in ("BindsTo=", "After="):

            def weaker(*arguments, name=name):
                return [x for x in original(*arguments) if name not in x]

            with (
                self.subTest(name=name),
                mock.patch.object(sandbox, "service_argv", weaker),
            ):
                self._assert_never_started(
                    bot, "isolation_not_effective: lifetime", owner
                )

    def test_memory_limit_covers_the_service(self):
        if not controllers_available():
            self.skipTest("the memory controller is not available")
        stop = self._run_until_stop(fake_bot(self.directory, "memory"))
        self.assertEqual(stop.reason, "bot_exited")

    def test_a_service_that_never_shows_the_gate_is_removed(self):
        """起動の途中で止まっても、作ったserviceとprocessを残さない。"""
        bot = fake_bot(self.directory, "normal", start_seconds=2.0)
        original = service_argv

        def other(*arguments):
            return [x.replace("LC_ALL=C", "LC_ALL=other") for x in original(*arguments)]

        with mock.patch.object(sandbox, "service_argv", other):
            running = self._assert_never_started(bot, "sandbox_unavailable")
        self.assertIsNotNone(running._group)

    def test_no_bot_code_runs_when_isolation_is_not_effective(self):
        bot = fake_bot(self.directory, "normal")
        original = service_argv
        for name, problem in (
            ("PrivateNetwork", "net_"),
            ("PrivateIPC", "ipc_"),
            ("SystemCallFilter=", "syscall_filter"),
        ):

            def weaker(*arguments, name=name):
                return [x for x in original(*arguments) if name not in x]

            with self.subTest(name=name):
                with mock.patch.object(sandbox, "service_argv", weaker):
                    self._assert_never_started(
                        bot, f"isolation_not_effective.*{problem}"
                    )

    def test_no_bot_code_runs_when_limits_are_not_effective(self):
        bot = fake_bot(self.directory, "normal")
        with mock.patch.object(sandbox, "limit_problems", return_value=["pids.max"]):
            self._assert_never_started(bot, "isolation_not_effective: pids.max")

    def test_no_bot_code_runs_when_the_bound_files_are_different(self):
        bot = fake_bot(self.directory, "normal")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        source = Path(temporary.name, "weights")
        source.write_bytes(b"planned")
        bot = dataclasses.replace(
            bot, files=(*bot.files, BoundFile.measure(source, "/bot/weights"))
        )
        with SandboxedBot(bot, 0) as running:
            self.assertEqual(self._exchange(running, START), NONE)
        original = service_argv

        def swapped(*arguments):
            # 計画と照合した後、bindされる直前に差し替える
            source.write_bytes(b"swapped")
            return original(*arguments)

        with mock.patch.object(sandbox, "service_argv", swapped):
            self._assert_never_started(bot, "bundle_mismatch: /bot/weights")

    def test_an_unconfirmed_recovery_stops_even_after_a_normal_end(self):
        bot = fake_bot(self.directory, "normal", stop_seconds=2.0)
        with self.assertRaisesRegex(TeacherStop, "recovery_unconfirmed"):
            with SandboxedBot(bot, 0) as running:
                self.assertEqual(self._exchange(running, START), NONE)
                running.finish()
                broken = mock.patch.object(sandbox, "_systemctl", return_value=None)
                broken.start()
        broken.stop()
        self._assert_nothing_left(running)


if __name__ == "__main__":
    unittest.main()
