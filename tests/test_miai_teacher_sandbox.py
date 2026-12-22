"""外部botの隔離起動（lisbun/lisjong-project#155 T1 段階A）。

``RealSandboxTest`` は本物のsystemd user serviceで自作の偽botを動かす。user managerや
非特権のuser namespaceを使えない環境（CIなど）ではskipするので、実行の有無を結果で確かめる。
"""

import dataclasses
import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from _miai_teacher_fixtures import SPEC, PassivePolicy

from lisjong_arena.miai_teacher import block, sandbox
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.sandbox import (
    BoundFile,
    ExternalBot,
    SandboxedBot,
    SandboxLimits,
    content_sha256,
    service_argv,
    verify_files,
)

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


@functools.cache
def python_files(directory: str) -> tuple[BoundFile, ...]:
    """偽botを動かすための、小さなPython一式（標準ライブラリと、必要な共有ライブラリ）。"""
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
    return (
        BoundFile.measure(directory, "/bot"),
        *(BoundFile.measure(library) for library in dict.fromkeys(libraries)),
    )


def fake_bot(directory: str, *mode: str, **limits) -> ExternalBot:
    return ExternalBot(
        identity=f"fake-{mode[0]}",
        argv=(
            "/bot/bin/python3",
            "-I",
            "-S",
            "-B",
            "/bot/fake_bot.py",
            "{seat}",
            *mode,
        ),
        files=python_files(directory),
        limits=dataclasses.replace(LIMITS, **limits),
    )


def small_bot(directory: Path, **changes) -> ExternalBot:
    program = directory / "bot"
    program.write_bytes(b"program")
    values = {
        "identity": "small",
        "argv": ("/bot/program", "--seat", "{seat}"),
        "files": (BoundFile.measure(program, "/bot/program"),),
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
                "BindReadOnlyPaths=/usr/bin/env /dev/null /dev/urandom /empty:/sys "
                f"{source}:/bot/program"
            ],
        )
        for required in (
            "TemporaryFileSystem=/:ro,mode=0755,size=64k",
            "PrivateNetwork=yes",
            "RestrictAddressFamilies=",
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
            ["/usr/bin/env", "-i", "LC_ALL=C", "/bot/program", "--seat", "2"],
        )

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

    def test_changed_or_relocated_files_are_rejected_before_launch(self):
        bot = small_bot(self.directory)
        source = Path(bot.files[0].source)
        verify_files(bot)
        source.write_bytes(b"replaced")
        with self.assertRaisesRegex(TeacherStop, "bundle_mismatch"):
            verify_files(bot)
        source.unlink()
        moved = self.directory / "moved"
        moved.write_bytes(b"program")
        source.symlink_to(moved)
        with self.assertRaisesRegex(TeacherStop, "bundle_mismatch"):
            verify_files(bot)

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

    def test_unsafe_descriptions_are_rejected(self):
        good = small_bot(self.directory).files[0]
        for files in (
            (dataclasses.replace(good, source="/a b"),),
            (dataclasses.replace(good, source="/a:/b"),),
            (dataclasses.replace(good, source="/a/../b"),),
            (dataclasses.replace(good, target="relative"),),
            (dataclasses.replace(good, target="/bot/other"),),
            (good, good),
            (good, dataclasses.replace(good, target="/tmp/x")),
            (good, dataclasses.replace(good, target="/sys")),
            (good, dataclasses.replace(good, target="/proc/x")),
            (good, dataclasses.replace(good, target="/dev/kvm")),
            (good, dataclasses.replace(good, target="/usr/bin/env")),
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
        if not controllers_available():
            # 上限の検査は、controllerのない環境では必ず失敗する（それが正しい動作）。
            # ほかの隔離を試すために、この環境に限って外す。
            usage = {"cpu_microseconds": 1, "memory_peak_bytes": 1}
            for patcher in (
                mock.patch.object(sandbox, "limit_problems", return_value=[]),
                mock.patch.object(SandboxedBot, "usage", return_value=usage),
            ):
                patcher.start()
                self.addCleanup(patcher.stop)

    def _units(self) -> str:
        return subprocess.run(
            ["systemctl", "--user", "list-units", "--all", "--no-legend"]
            + ["lisjong-teacher-*"],
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()

    def _run_until_stop(self, bot: ExternalBot, seconds: float = 5.0) -> TeacherStop:
        with self.assertRaises(TeacherStop) as caught:
            with SandboxedBot(bot, 0) as running:
                self.assertEqual(running.exchange(START, seconds), NONE)
                self.assertEqual(running.exchange(OWN_DRAW, seconds), OWN_DISCARD)
                running.finish()
        self.assertFalse(running._populated())
        self.assertEqual(self._units(), "")
        return caught.exception

    def test_normal_exchange_and_exit(self):
        with SandboxedBot(fake_bot(self.directory, "normal"), 0) as running:
            self.assertEqual(running.exchange(START, 5.0), NONE)
            self.assertEqual(running.exchange(OWN_DRAW, 5.0), OWN_DISCARD)
            if controllers_available():
                self.assertGreater(running.usage()["cpu_microseconds"], 0)
                self.assertGreater(running.usage()["memory_peak_bytes"], 0)
            running.finish()
        self.assertFalse(running._populated())
        self.assertEqual(self._units(), "")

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
            report = json.loads(running.exchange(START, 10.0))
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
                running.exchange(OWN_DRAW, 5.0)
                time.sleep(0.5)
                running.exchange(START, 5.0)

    def test_children_are_killed_with_the_bot(self):
        with SandboxedBot(fake_bot(self.directory, "child"), 0) as running:
            self.assertEqual(running.exchange(START, 5.0), NONE)
            group = running._group
            pids = (group / "cgroup.procs").read_text(encoding="ascii").split()
            self.assertEqual(len(pids), 2)
        self.assertFalse(running._populated())
        for pid in pids:
            self.assertFalse(Path("/proc", pid).exists())

    def test_one_hanchan_with_two_isolated_bots(self):
        """実engineの1半荘を、隔離した偽bot 2席とtest用Policy 2席で最後まで進める。"""
        spec = dataclasses.replace(
            SPEC,
            teacher=fake_bot(self.directory, "normal", runtime_seconds=600),
            replay_placements=(3,),
        )
        with mock.patch.object(block, "resolve_factory", return_value=PassivePolicy):
            played = block.play_hanchan(spec, 3)
        self.assertEqual([row["seat"] for row in played.teacher_seats], [1, 2])
        for row in played.teacher_seats:
            self.assertGreater(row["usage"]["cpu_microseconds"], 0)
            self.assertGreater(len(row["decision_lines"]), 100)
        self.assertEqual(self._units(), "")

    def test_memory_limit_covers_the_service(self):
        if not controllers_available():
            self.skipTest("the memory controller is not available")
        stop = self._run_until_stop(fake_bot(self.directory, "memory"))
        self.assertEqual(stop.reason, "bot_exited")

    def test_a_service_that_never_becomes_the_bot_is_removed(self):
        """起動の途中で止まっても、作ったserviceとprocessを残さない。"""
        bot = fake_bot(self.directory, "normal", start_seconds=2.0)
        running = SandboxedBot(bot, 0)
        with mock.patch.object(sandbox, "SERVICE_ENVIRONMENT", b"LC_ALL=other\0"):
            original = service_argv

            def other(*arguments):
                command = original(*arguments)
                return [x.replace("LC_ALL=other", "LC_ALL=C") for x in command]

            with mock.patch.object(sandbox, "service_argv", other):
                with self.assertRaisesRegex(TeacherStop, "sandbox_unavailable"):
                    running.__enter__()
        self.assertIsNotNone(running._group)
        self.assertFalse(running._populated())
        self.assertEqual(self._units(), "")

    def test_isolation_that_is_not_effective_stops_before_any_input(self):
        bot = fake_bot(self.directory, "normal")
        original = service_argv

        def weaker(*arguments):
            return [x for x in original(*arguments) if "PrivateNetwork" not in x]

        with mock.patch.object(sandbox, "service_argv", weaker):
            with self.assertRaisesRegex(TeacherStop, "isolation_not_effective.*net_"):
                with SandboxedBot(bot, 0):
                    self.fail("the bot must not be used")
        self.assertEqual(self._units(), "")


if __name__ == "__main__":
    unittest.main()
