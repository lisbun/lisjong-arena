"""第三者のbotを、systemdのuser serviceに閉じ込めて動かす（lisbun/lisjong-project#155 §4）。

```text
Arena（仲介役） --stdin/stdoutのpipe--> systemd-run --user --pipe が作る一時service
  空のtmpfsをrootにし、許可したファイルだけを読取り専用で見せる
  書込みは /tmp（専用のtmpfs）だけ。環境変数は LC_ALL だけ
  通信、外のprocessへの信号・観察・優先度の変更、特権操作は、system callごと拒否する
  service全体（子を含む）のメモリ・process数・CPU・時間に上限を付ける
```

- **設定したことではなく、効いていることを確かめてから使う。** systemdは、使えない隔離を警告だけで
  飛ばす場合がある（例：network namespaceを作れない時）。そこで、起動したprocessの ``/proc`` と
  cgroupの値を外側から読み、1つでも合わなければ、何も渡さずに止める。起動から検査までの短い
  間はbotが動いているので、新しい環境では、先に自作の偽botで試験を通しておく。
- 実行物・重み・ライブラリは、起動のたびにSHA-256を照合する。
- 異常時はserviceのcgroupを丸ごと終了し、processが残っていないことを確かめる。

Linux、systemd 255、cgroup v2を前提にする。rootでは動かさない。
"""

import hashlib
import os
import re
import secrets
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from .errors import TeacherStop

CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_ROOT = Path("/proc")
ENV_BINARY = "/usr/bin/env"
SERVICE_ENVIRONMENT = b"LC_ALL=C\0"
SCRATCH = "/tmp"
DEVICES = ("/dev/null", "/dev/urandom")
MASKED_SYSTEM = "/sys"
"""network namespaceと一緒にmountされる。空のdirectoryを重ねて隠す。"""

DENIED_SYSCALLS = (
    "@clock",
    "@cpu-emulation",
    "@debug",
    "@keyring",
    "@module",
    "@mount",
    "@obsolete",
    "@raw-io",
    "@reboot",
    "@resources",
    "@swap",
    "kcmp",
    "kill",
    "pidfd_getfd",
    "pidfd_open",
    "pidfd_send_signal",
    "prlimit64",
    "process_madvise",
    "process_mrelease",
    "process_vm_readv",
    "process_vm_writev",
    "rt_sigqueueinfo",
    "rt_tgsigqueueinfo",
    "setns",
    "tgkill",
    "tkill",
    "unshare",
)
"""PID namespaceは共有するので、同じuserのほかのprocessへ届く操作をここで止める。"""

_PATH = re.compile(r"/[A-Za-z0-9._/+@-]+")
_ARGUMENT = re.compile(r"[A-Za-z0-9._/+@=:,-]+")
"""``$`` と ``%`` はsystemdが展開するので受け付けない。"""
_POLL_SECONDS = 0.02


@dataclass(frozen=True, slots=True)
class BoundFile:
    """sandboxの中に読取り専用で見せる1つのファイル、またはdirectory。"""

    source: str
    target: str
    sha256: str

    @classmethod
    def measure(cls, source: str | Path, target: str | None = None) -> "BoundFile":
        real = os.path.realpath(source)
        return cls(
            real, str(source) if target is None else target, content_sha256(real)
        )


@dataclass(frozen=True, slots=True)
class SandboxLimits:
    """service全体と、1回の返答の上限。defaultを持たず、実行の計画が決める。"""

    memory_bytes: int
    tasks: int
    cpu_percent: int
    runtime_seconds: int
    scratch_bytes: int
    reply_seconds: float
    line_bytes: int
    output_bytes: int
    start_seconds: float
    stop_seconds: float


@dataclass(frozen=True, slots=True)
class ExternalBot:
    """固定した版の外部bot。``argv`` の ``{seat}`` は席番号（0〜3）に置き換える。"""

    identity: str
    argv: tuple[str, ...]
    files: tuple[BoundFile, ...]
    limits: SandboxLimits

    def __post_init__(self) -> None:
        targets = [item.target for item in self.files]
        paths = targets + [item.source for item in self.files]
        if any(not _PATH.fullmatch(p) or os.path.normpath(p) != p for p in paths):
            raise ValueError("sandbox paths must be plain, absolute and normalized")
        if len(set(targets)) != len(targets):
            raise ValueError("sandbox targets must be unique")
        if not self.argv or not any(
            self.argv[0] == t or self.argv[0].startswith(f"{t}/") for t in targets
        ):
            raise ValueError("the executable must be one of the bound files")
        if not all(_ARGUMENT.fullmatch(x.replace("{seat}", "0")) for x in self.argv):
            raise ValueError("bot arguments must be plain text")
        reserved = (SCRATCH, MASKED_SYSTEM, ENV_BINARY, "/proc", "/dev")
        if any(t == r or t.startswith(f"{r}/") for t in targets for r in reserved):
            raise ValueError("a bound file covers a reserved sandbox path")
        if any(value <= 0 for value in asdict(self.limits).values()):
            raise ValueError("every sandbox limit must be positive")

    def to_document(self) -> dict[str, object]:
        """botの同一性。置き場所（source）ではなく、見せた位置と中身で決める。"""
        return {
            "argv": list(self.argv),
            "files": [
                {"sha256": item.sha256, "target": item.target}
                for item in sorted(self.files, key=lambda item: item.target)
            ],
            "identity": self.identity,
            "limits": asdict(self.limits),
        }


def content_sha256(path: str | Path) -> str:
    """ファイルはbytes、directoryは相対path・種類・中身を並べたもののSHA-256。"""
    path = Path(path)
    if stat.S_ISREG(path.lstat().st_mode):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise TeacherStop("bundle_mismatch", f"{path} is not a file or a directory")
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*"), key=lambda p: p.relative_to(path).as_posix()):
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode):
            kind, content = "link", os.readlink(item)
        elif stat.S_ISDIR(mode):
            kind, content = "dir", ""
        else:
            kind, content = "file", content_sha256(item)
        name = item.relative_to(path).as_posix()
        digest.update(f"{kind}\0{name}\0{content}\0".encode())
    return digest.hexdigest()


def verify_files(bot: ExternalBot) -> None:
    for item in bot.files:
        if os.path.realpath(item.source) != item.source:
            raise TeacherStop("bundle_mismatch", f"{item.target} moved behind a link")
        if content_sha256(item.source) != item.sha256:
            raise TeacherStop("bundle_mismatch", f"{item.target} has another SHA-256")


def service_argv(bot: ExternalBot, seat: int, unit: str, empty: str) -> list[str]:
    """``systemd-run`` のcommand line。``empty`` は空のdirectory（/sysを隠すため）。"""
    limits = bot.limits
    binds = [
        ENV_BINARY,
        *DEVICES,
        f"{empty}:{MASKED_SYSTEM}",
        *(f"{item.source}:{item.target}" for item in bot.files),
    ]
    properties = [
        "Type=exec",
        "Restart=no",
        "KillMode=control-group",
        "SendSIGKILL=yes",
        "OOMPolicy=kill",
        f"MemoryMax={limits.memory_bytes}",
        "MemorySwapMax=0",
        f"TasksMax={limits.tasks}",
        f"CPUQuota={limits.cpu_percent}%",
        f"RuntimeMaxSec={limits.runtime_seconds}",
        f"TimeoutStopSec={max(1, int(limits.stop_seconds))}",
        "LimitCORE=0",
        f"LimitFSIZE={limits.scratch_bytes}",
        "UMask=0077",
        "TemporaryFileSystem=/:ro,mode=0755,size=64k",
        f"TemporaryFileSystem={SCRATCH}:mode=0700,size={limits.scratch_bytes},"
        "noexec,nosuid,nodev",
        f"BindReadOnlyPaths={' '.join(binds)}",
        f"WorkingDirectory={SCRATCH}",
        "PrivateNetwork=yes",
        "PrivateIPC=yes",
        "RestrictAddressFamilies=",
        "RestrictNamespaces=yes",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "SystemCallArchitectures=native",
        f"SystemCallFilter=~{' '.join(DENIED_SYSCALLS)}",
        "SystemCallErrorNumber=EPERM",
    ]
    command = ["systemd-run", "--user", "--pipe", "--wait", "--quiet"]
    command += [f"--unit={unit}"]
    command += [f"--property={item}" for item in properties]
    arguments = [part.replace("{seat}", str(seat)) for part in bot.argv]
    environment = SERVICE_ENVIRONMENT.rstrip(b"\0").decode()
    return [*command, "--", ENV_BINARY, "-i", environment, *arguments]


def _systemctl(*arguments: str) -> str:
    completed = subprocess.run(
        ["systemctl", "--user", *arguments],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )
    return completed.stdout


def _properties(unit: str, *names: str) -> dict[str, str]:
    text = _systemctl("show", unit, f"--property={','.join(names)}")
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _status_fields(text: str) -> dict[str, str]:
    return {
        name: value.strip()
        for name, _, value in (line.partition(":") for line in text.splitlines())
    }


def _mounts(text: str) -> dict[str, frozenset[str]]:
    """mount pointごとの、そのmount自身のoption（同じ場所なら後のmountが見える）。"""
    mounts = {}
    for line in text.splitlines():
        fields = line.split()
        mounts[fields[4]] = frozenset(fields[5].split(","))
    return mounts


def isolation_problems(process: Path, bot: ExternalBot) -> list[str]:
    """起動したprocessの隔離を外側から読む。効いていない項目の名前を返す。"""
    problems = []
    status = _status_fields(_read(process / "status") or "")
    if set(status.get("Uid", "0").split()) != {str(os.geteuid())}:
        problems.append("uid")
    if any(int(status.get(name, "1"), 16) for name in ("CapEff", "CapBnd", "CapPrm")):
        problems.append("capabilities")
    if status.get("NoNewPrivs") != "1":
        problems.append("no_new_privileges")
    if status.get("Seccomp") != "2":
        problems.append("syscall_filter")
    for name in ("ipc", "mnt", "net", "user"):
        inside = os.stat(process / "ns" / name).st_ino
        if inside == os.stat(PROC_ROOT / "self" / "ns" / name).st_ino:
            problems.append(f"{name}_namespace")
    devices = (_read(process / "net" / "dev") or "").splitlines()[2:]
    if [line.split(":")[0].strip() for line in devices] != ["lo"]:
        problems.append("network_devices")
    if (process / "environ").read_bytes() != SERVICE_ENVIRONMENT:
        problems.append("environment")
    mounts = _mounts(_read(process / "mountinfo") or "")
    writable = {SCRATCH, "/dev/mqueue"}
    expected = {"/", ENV_BINARY, MASKED_SYSTEM, *DEVICES, *writable}
    expected |= {item.target for item in bot.files}
    if set(mounts) != expected:
        difference = ", ".join(sorted(set(mounts) ^ expected))
        problems.append(f"mounts ({difference})")
    if any("ro" not in mounts[p] for p in expected - writable if p in mounts):
        problems.append("writable_mounts")
    return problems


def limit_problems(group: Path, limits: SandboxLimits) -> list[str]:
    """cgroup v2に書かれた実際の上限が、計画の値と一致すること。"""
    page = os.sysconf("SC_PAGE_SIZE")
    period = 100_000
    expected = {
        "cpu.max": f"{limits.cpu_percent * period // 100} {period}",
        "memory.max": str(limits.memory_bytes // page * page),
        "memory.swap.max": "0",
        "pids.max": str(limits.tasks),
    }
    return [
        name
        for name, value in expected.items()
        if (_read(group / name) or "").strip() != value
    ]


class SandboxedBot:
    """1席・1半荘分の、隔離したbot。``with`` で使い、出る時に必ずprocessを残さない。"""

    def __init__(self, bot: ExternalBot, seat: int) -> None:
        if os.geteuid() == 0:
            raise TeacherStop("sandbox_unavailable", "refusing to run a bot as root")
        self._bot = bot
        self._seat = seat
        self._unit = f"lisjong-teacher-{os.getpid()}-{secrets.token_hex(6)}.service"
        self._group: Path | None = None
        self._client: subprocess.Popen | None = None
        self._lines: deque[bytes] = deque()
        self._arrived = threading.Condition()
        self._eof = False
        self._fault: str | None = None
        self._stderr = bytearray()
        self._threads: list[threading.Thread] = []

    # -- 起動 --------------------------------------------------------------

    def __enter__(self) -> "SandboxedBot":
        try:
            self._start()
        except BaseException as error:
            self.kill()
            if isinstance(error, OSError | subprocess.SubprocessError):
                raise TeacherStop("sandbox_unavailable", str(error)) from None
            raise
        return self

    def _start(self) -> None:
        verify_files(self._bot)
        with tempfile.TemporaryDirectory(prefix="lisjong-teacher-") as empty:
            self._client = subprocess.Popen(
                service_argv(self._bot, self._seat, self._unit, empty),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            for target, stream in (
                (self._read_stdout, self._client.stdout),
                (self._read_stderr, self._client.stderr),
            ):
                thread = threading.Thread(target=target, args=(stream,), daemon=True)
                thread.start()
                self._threads.append(thread)
            process = self._wait_for_bot()
        if self._group is None or not self._contains(process):
            raise TeacherStop(
                "isolation_not_effective", "the bot is outside its cgroup"
            )
        problems = isolation_problems(process, self._bot)
        problems += limit_problems(self._group, self._bot.limits)
        if problems:
            raise TeacherStop("isolation_not_effective", "; ".join(problems))

    def _wait_for_bot(self) -> Path:
        """serviceの主processが ``env`` からbotへ切り替わるまで待つ。"""
        deadline = time.monotonic() + self._bot.limits.start_seconds
        while time.monotonic() < deadline:
            if self._client.poll() is not None:
                break
            state = _properties(self._unit, "MainPID", "ControlGroup")
            if state.get("ControlGroup"):
                # 起動の途中で失敗しても、残ったprocessを確かめられるように先に控える
                self._group = CGROUP_ROOT / state["ControlGroup"].lstrip("/")
            pid = state.get("MainPID", "0")
            process = PROC_ROOT / pid
            if pid != "0":
                try:
                    if (process / "environ").read_bytes() == SERVICE_ENVIRONMENT:
                        return process
                except OSError:
                    pass
            time.sleep(_POLL_SECONDS)
        raise TeacherStop(
            "sandbox_unavailable", f"no bot process: {self.stderr_tail()}"
        )

    def _contains(self, process: Path) -> bool:
        lines = (_read(process / "cgroup") or "").splitlines()
        return f"0::/{self._group.relative_to(CGROUP_ROOT)}" in lines

    # -- 出力 --------------------------------------------------------------

    def _read_stdout(self, stream) -> None:
        limits = self._bot.limits
        buffer = bytearray()
        total = 0
        while chunk := stream.read(65_536):
            total += len(chunk)
            buffer += chunk
            *complete, rest = buffer.split(b"\n")
            buffer = bytearray(rest)
            with self._arrived:
                self._lines.extend(bytes(line) for line in complete)
                if total > limits.output_bytes:
                    self._fault = "output_limit"
                elif any(len(x) > limits.line_bytes for x in (*complete, rest)):
                    self._fault = "line_limit"
                self._arrived.notify_all()
                if self._fault is not None:
                    return
        with self._arrived:
            self._eof = True
            self._arrived.notify_all()

    def _read_stderr(self, stream) -> None:
        total = 0
        while chunk := stream.read(65_536):
            total += len(chunk)
            self._stderr = bytearray((self._stderr + chunk)[-4_096:])
            if total > self._bot.limits.output_bytes:
                with self._arrived:
                    self._fault = "output_limit"
                    self._arrived.notify_all()
                return

    def stderr_tail(self) -> str:
        return self._stderr.decode("utf-8", errors="replace")[-1_000:]

    # -- やり取り ----------------------------------------------------------

    def exchange(self, line: bytes, seconds: float) -> bytes:
        """1行を渡し、1行を受け取る。余分な行、終了、期限切れは止める。"""
        deadline = time.monotonic() + seconds
        with self._arrived:
            if self._lines:
                raise TeacherStop("unexpected_output", "a line without a request")
        try:
            self._client.stdin.write(line + b"\n")
        except OSError:
            raise TeacherStop("bot_exited", self.stderr_tail()) from None
        with self._arrived:
            self._arrived.wait_for(
                lambda: self._lines or self._eof or self._fault,
                max(0.0, deadline - time.monotonic()),
            )
            if self._fault is not None:
                raise TeacherStop(self._fault)
            if len(self._lines) > 1:
                raise TeacherStop("unexpected_output", "more than one reply line")
            if self._lines:
                return self._lines.popleft()
            if self._eof:
                raise TeacherStop("bot_exited", self.stderr_tail())
        raise TeacherStop("reply_timeout", f"no reply within {seconds:.1f} s")

    def usage(self) -> dict[str, int]:
        """service全体（子を含む）の、これまでのCPU時間と最大メモリ。"""
        stat_text = _read(self._group / "cpu.stat") or ""
        cpu = dict(line.split() for line in stat_text.splitlines()).get("usage_usec")
        peak = _read(self._group / "memory.peak")
        if cpu is None or peak is None:
            raise TeacherStop("usage_unreadable")
        return {"cpu_microseconds": int(cpu), "memory_peak_bytes": int(peak)}

    def finish(self) -> None:
        """入力を閉じ、余分な出力なしに終了コード0で終わること。"""
        seconds = self._bot.limits.stop_seconds
        self._client.stdin.close()
        try:
            code = self._client.wait(seconds)
        except subprocess.TimeoutExpired:
            raise TeacherStop("exit_timeout", f"still running after {seconds} s")
        for thread in self._threads:
            thread.join(seconds)
        if self._lines or self._fault is not None:
            raise TeacherStop("unexpected_output", "output after the last request")
        if code != 0:
            raise TeacherStop("bot_exited", f"exit code {code}: {self.stderr_tail()}")

    # -- 停止 --------------------------------------------------------------

    def __exit__(self, *_exception) -> None:
        self.kill()

    def _populated(self) -> bool:
        if self._group is None:
            return False
        events = _read(self._group / "cgroup.events")
        return events is not None and "populated 1" in events.splitlines()

    def kill(self) -> None:
        """serviceのprocessをすべて終わらせ、残っていないことを確かめる。"""
        if self._client is None:
            return
        client, self._client = self._client, None
        # 起動の依頼を出すprocessを先に止める。以後、serviceが新しく始まることはない
        client.kill()
        client.wait()
        try:
            _systemctl("kill", "--kill-whom=all", "--signal=SIGKILL", self._unit)
            _systemctl("stop", self._unit)
            _systemctl("reset-failed", self._unit)
        except OSError, subprocess.SubprocessError:
            pass
        deadline = time.monotonic() + self._bot.limits.stop_seconds
        while self._populated() and time.monotonic() < deadline:
            try:
                (self._group / "cgroup.kill").write_text("1", encoding="ascii")
            except OSError:
                pass
            time.sleep(_POLL_SECONDS)
        for thread in self._threads:
            thread.join(self._bot.limits.stop_seconds)
        for stream in (client.stdin, client.stdout, client.stderr):
            stream.close()
        if self._populated():
            raise TeacherStop("residual_process", f"{self._unit} is still populated")


__all__ = [
    "BoundFile",
    "ExternalBot",
    "SandboxLimits",
    "SandboxedBot",
    "content_sha256",
    "isolation_problems",
    "limit_problems",
    "service_argv",
    "verify_files",
]
