"""第三者のbotを、systemdのuser serviceに閉じ込めて動かす（lisbun/lisjong-project#155 §4）。

```text
Arena（仲介役） --stdin/stdoutのpipe--> systemd-run --user --pipe が作る一時service
  空のtmpfsをrootにし、許可したファイルだけを読取り専用で見せる
  書込みは /tmp（専用のtmpfs）だけ。環境変数は LC_ALL だけ
  通信、外のprocessへの信号・観察・優先度の変更、特権操作は、system callごと拒否する
  service全体（子を含む）のメモリ・process数・CPU・時間に上限を付ける

serviceの中：  門番（OSのsh）が1行を待つ --Arenaが検査してから許可--> 同じprocessがbotに切り替わる
```

- botのファイルは ``/bot`` の中だけに見せる。その外に見せるのは、rootだけが書けるOSのファイル
  だけなので、門番の起動にbotのファイルが混ざることはない。
- **botのコードは、隔離を確かめるまで1つも動かない。** serviceが最初に動かすのはOSのshだけで、
  Arenaはその ``/proc`` とcgroupの値、見えているファイルのSHA-256を外側から読む。1つでも
  合わなければ許可を送らずに止める。systemdは、使えない隔離を警告だけで飛ばす場合がある
  （例：network namespaceを作れない時）ので、設定したことではなく効いていることを見る。
- 門番からbotへは ``exec`` で切り替わるので、検査した隔離・上限・ファイルはそのまま引き継がれる。
- 終わる時は、unitが止まりcgroupにprocessが残っていないことを確かめる。**確かめられない時も、
  残っている時と同じく止める。**

Linux x86_64、systemd 255、cgroup v2を前提にする。rootでは動かさない。
"""

import hashlib
import itertools
import os
import re
import secrets
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .errors import TeacherStop
from .line_channel import LineChannel

CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_ROOT = Path("/proc")
ENV_BINARY = "/usr/bin/env"
GATE_SHELL = "/usr/bin/sh"
SYSTEM_FILES = (
    ENV_BINARY,
    GATE_SHELL,
    "/lib64/ld-linux-x86-64.so.2",
    "/lib/x86_64-linux-gnu/libc.so.6",
)
"""門番が使うOSのファイル。botの実行より前に動くので、rootだけが書けることを求める。"""

GATE_WAITING = b"waiting"
GATE_OPEN = b"open"
GATE_SCRIPT = (
    "if kill -0 $$ 2>&-; then echo unfiltered; read -r line; exit 1; fi; "
    'echo waiting; IFS= read -r line && [ "$line" = open ] && '
    f'exec {ENV_BINARY} -i LC_ALL=C "$@"'
)
"""門番。拒否するはずのsystem call（自分自身へのkill）を1つ試し、拒否された時だけ待つ。

``/proc`` のSeccompは、systemdのほかの設定だけでも ``2`` になる。拒否の一覧が効いていることは、
外からは分からないので、中で試す。
"""
SERVICE_ENVIRONMENT = b"LC_ALL=C\0"
SCRATCH = "/tmp"
DEVICES = ("/dev/null", "/dev/urandom")
UNIT_PREFIX = "lisjong-teacher-"
BOT_AREA = "/bot"
"""botのファイルを見せる唯一の場所。門番と、OSのloaderは、ここを参照しない。"""
SYSTEM_LIBRARY_AREAS = ("/lib/", "/lib64/", "/usr/lib/")
LOADER_VARIABLES = (
    "GCONV_PATH",
    "GLIBC_TUNABLES",
    "LD_AUDIT",
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "LOCPATH",
)
"""user managerの環境から、門番の最初のprocessにも渡さない変数。"""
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
    """botの1つのファイル、またはdirectory。``/bot`` の中に読取り専用で見せる。"""

    source: str
    target: str
    sha256: str

    @classmethod
    def measure(cls, source: str | Path, target: str) -> "BoundFile":
        real = os.path.realpath(source)
        return cls(real, target, content_sha256(real))


@dataclass(frozen=True, slots=True)
class SystemFile:
    """botが使うOSの共有ライブラリ。OSと同じ場所に見せ、rootだけが書けることを求める。

    門番からも見える場所に置くので、botのファイルとは分ける。中身は必ずOSのその場所のもので、
    別の置き場所は指定できない。
    """

    path: str
    sha256: str

    @classmethod
    def measure(cls, path: str) -> "SystemFile":
        return cls(path, content_sha256(os.path.realpath(path)))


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
    system_files: tuple[SystemFile, ...]
    limits: SandboxLimits

    def __post_init__(self) -> None:
        targets = [item.target for item in self.files]
        system = [item.path for item in self.system_files]
        paths = [*targets, *system, *(item.source for item in self.files)]
        # 実行ファイルも同じ検査をする。``=`` を含む名前は、門番のenvが変数の指定と読む
        paths += self.argv[:1]
        if any(not _PATH.fullmatch(p) or os.path.normpath(p) != p for p in paths):
            raise ValueError("sandbox paths must be plain, absolute and normalized")
        if not all(_inside(target, BOT_AREA) for target in targets):
            raise ValueError(f"the files of a bot are shown only inside {BOT_AREA}")
        if not all(path.startswith(SYSTEM_LIBRARY_AREAS) for path in system):
            raise ValueError("system files must be libraries of the system")
        shown = [*targets, *system, *SYSTEM_FILES]
        if any(_inside(a, b) for a, b in itertools.permutations(shown, 2)):
            raise ValueError("sandbox targets must not repeat or cover each other")
        if not self.argv or not any(_inside(self.argv[0], t) for t in targets):
            raise ValueError("the executable must be one of the files of the bot")
        if not all(_ARGUMENT.fullmatch(x.replace("{seat}", "0")) for x in self.argv):
            raise ValueError("bot arguments must be plain text")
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
            "system_files": [
                asdict(item)
                for item in sorted(self.system_files, key=lambda item: item.path)
            ],
        }


def _inside(path: str, area: str) -> bool:
    return path == area or path.startswith(f"{area}/")


def _stays_inside(link: str, depth: int) -> bool:
    """深さ ``depth`` のdirectoryに置いたリンクが、必ず同じ木の中を指すこと。

    ``..`` は先頭だけに、木の一番上までの数だけ認める。名前の後の ``..`` は、その名前が別の
    リンクだと木の外へ出られるので認めない。
    """
    parts = link.split("/")
    ups = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
    return ups <= depth and not {"", ".."} & set(parts[ups:])


def content_sha256(path: str | Path) -> str:
    """ファイルはbytes、directoryは相対path・種類・中身を並べたもののSHA-256。

    directoryの外へ出られるリンクがあれば止める。中身を確かめたものだけが動くようにするため。
    """
    path = Path(path)
    if stat.S_ISREG(path.lstat().st_mode):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise TeacherStop("bundle_mismatch", f"{path} is not a file or a directory")
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*"), key=lambda p: p.relative_to(path).as_posix()):
        mode = item.lstat().st_mode
        parts = item.relative_to(path).parts
        if stat.S_ISLNK(mode):
            kind, content = "link", os.readlink(item)
            if not _stays_inside(content, len(parts) - 1):
                raise TeacherStop("bundle_mismatch", f"{parts} links outside")
        elif stat.S_ISDIR(mode):
            kind, content = "dir", ""
        else:
            kind, content = "file", content_sha256(item)
        digest.update(f"{kind}\0{'/'.join(parts)}\0{content}\0".encode())
    return digest.hexdigest()


def verify_files(bot: ExternalBot, root: Path) -> None:
    """``root`` から見えるファイルの中身が、計画の値と同じこと。

    ``root`` は門番の ``/proc/<pid>/root``。元の置き場所ではなく、実際にbindされ、botから
    見えるものを読む。
    """
    expected = [(item.target, item.sha256) for item in bot.files]
    expected += [(item.path, item.sha256) for item in bot.system_files]
    for target, sha256 in expected:
        if content_sha256(f"{root}{target}") != sha256:
            raise TeacherStop("bundle_mismatch", f"{target} has another SHA-256")


def require_system_files(bot: ExternalBot) -> None:
    """``/bot`` の外に見せるものが、rootだけが書ける普通のファイルであること。"""
    for name in (*SYSTEM_FILES, *(item.path for item in bot.system_files)):
        found = os.stat(name)
        if (
            not stat.S_ISREG(found.st_mode)
            or found.st_uid != 0
            or found.st_mode & 0o022
        ):
            raise TeacherStop("sandbox_unavailable", f"{name} is not system-owned")


def service_argv(
    bot: ExternalBot, seat: int, unit: str, empty: str, owner: str | None = None
) -> list[str]:
    """``systemd-run`` のcommand line。``empty`` は空のdirectory（/sysを隠すため）。"""
    limits = bot.limits
    system = (*SYSTEM_FILES, *(item.path for item in bot.system_files))
    binds = [
        *(f"{os.path.realpath(name)}:{name}" for name in system),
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
        f"UnsetEnvironment={' '.join(LOADER_VARIABLES)}",
        "PrivateNetwork=yes",
        "PrivateIPC=yes",
        "RestrictAddressFamilies=",
        "RestrictNamespaces=yes",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "SystemCallArchitectures=native",
        f"SystemCallFilter=~{' '.join(DENIED_SYSCALLS)}",
        "SystemCallErrorNumber=EPERM",
        # 止まったserviceは、失敗でもsystemdの一覧に残さない
        "CollectMode=inactive-or-failed",
    ]
    if owner is not None:
        properties += [f"BindsTo={owner}", f"After={owner}"]
    command = ["systemd-run", "--user", "--pipe", "--wait", "--quiet"]
    command += ["--expand-environment=no", f"--unit={unit}"]
    command += [f"--property={item}" for item in properties]
    arguments = [part.replace("{seat}", str(seat)) for part in bot.argv]
    environment = SERVICE_ENVIRONMENT.rstrip(b"\0").decode()
    gate = [ENV_BINARY, "-i", environment, GATE_SHELL, "-c", GATE_SCRIPT, "sh"]
    return [*command, "--", *gate, *arguments]


def _systemctl(*arguments: str) -> str | None:
    """標準出力を返す。失敗・時間切れは ``None``（空の結果と区別する）。"""
    try:
        completed = subprocess.run(
            ["systemctl", "--user", *arguments],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
    except OSError, subprocess.SubprocessError:
        return None
    return completed.stdout if completed.returncode == 0 else None


def _properties(unit: str, *names: str) -> dict[str, str] | None:
    """unitの値。1つでも得られなければ ``None``。"""
    text = _systemctl("show", unit, f"--property={','.join(names)}")
    lines = (text or "").splitlines()
    values = dict(line.split("=", 1) for line in lines if "=" in line)
    return values if set(values) == set(names) else None


def own_scope() -> str:
    """このprocessが入っている、user managerのscope。無ければ止める。

    botのserviceをこれに連動させると、Arenaのprocessがまとめて強制終了しても、systemdがbotを
    止める。
    """
    lines = (_read(PROC_ROOT / "self" / "cgroup") or "").splitlines()
    groups = [line.removeprefix("0::") for line in lines if line.startswith("0::")]
    name = groups[0].rpartition("/")[2] if len(groups) == 1 else ""
    if name.endswith(".scope"):
        state = _properties(name, "ActiveState", "ControlGroup")
        if state == {"ActiveState": "active", "ControlGroup": groups[0]}:
            return name
    raise TeacherStop("sandbox_unavailable", "not in an active scope of the user")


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
    """門番の隔離を外側から読む。効いていない項目の名前を返す。"""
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
    expected = {"/", MASKED_SYSTEM, *SYSTEM_FILES, *DEVICES, *writable}
    expected |= {item.target for item in bot.files}
    expected |= {item.path for item in bot.system_files}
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


def group_doubt(group: Path) -> str | None:
    """cgroupにprocessが残っていないと言い切れない理由。言い切れるなら ``None``。"""
    try:
        lines = (group / "cgroup.events").read_text(encoding="ascii").splitlines()
    except FileNotFoundError:
        try:
            group.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            pass
        return "the cgroup cannot be read"
    except OSError, UnicodeError:
        return "the cgroup cannot be read"
    if "populated 0" in lines:
        return None
    if "populated 1" in lines:
        return "processes remain in the cgroup"
    return "the cgroup state is unknown"


def teacher_units(owner: int | None = None) -> list[str]:
    """systemdに残っているservice。``owner`` は、作ったprocessの番号で絞る時に渡す。"""
    pattern = f"{UNIT_PREFIX}*" if owner is None else f"{UNIT_PREFIX}{owner}-*"
    options = ("--all", "--full", "--plain", "--no-legend")
    listing = _systemctl("list-units", *options, pattern)
    if listing is None:
        raise TeacherStop("recovery_unconfirmed", "systemd does not list the units")
    return [line.split()[0] for line in listing.splitlines() if line.strip()]


def remove_units(owner: int, seconds: float) -> None:
    """``owner`` が作ったserviceをすべて止め、残っていないことを確かめる。

    普段は ``SandboxedBot`` が止める。作ったprocessごと強制終了した時のためのもの。
    """
    deadline = time.monotonic() + seconds
    while units := teacher_units(owner):
        if time.monotonic() >= deadline:
            raise TeacherStop("recovery_unconfirmed", f"still there: {units}")
        for unit in units:
            _systemctl("kill", "--kill-whom=all", "--signal=SIGKILL", unit)
            _systemctl("stop", unit)
            _systemctl("reset-failed", unit)
        time.sleep(_POLL_SECONDS)


class SandboxedBot:
    """1席・1半荘分の、隔離したbot。``with`` で使い、出る時に必ずprocessを残さない。"""

    def __init__(self, bot: ExternalBot, seat: int, owner: str | None = None) -> None:
        """``owner`` は、止まったらbotも止めるscope（``own_scope``）。"""
        if os.geteuid() == 0:
            raise TeacherStop("sandbox_unavailable", "refusing to run a bot as root")
        self._bot = bot
        self._seat = seat
        self._owner = owner
        self._unit = f"{UNIT_PREFIX}{os.getpid()}-{secrets.token_hex(6)}.service"
        self._group: Path | None = None
        self._client: subprocess.Popen | None = None
        self._channel: LineChannel | None = None

    # -- 起動 --------------------------------------------------------------

    def __enter__(self) -> "SandboxedBot":
        try:
            self._start()
        except (OSError, subprocess.SubprocessError) as error:
            stop = TeacherStop("sandbox_unavailable", str(error))
            self._stop_after(stop)
            raise stop from None
        except BaseException as error:
            self._stop_after(error)
            raise
        return self

    def _start(self) -> None:
        limits = self._bot.limits
        deadline = time.monotonic() + limits.start_seconds
        require_system_files(self._bot)
        with tempfile.TemporaryDirectory(prefix="lisjong-teacher-") as empty:
            self._client = subprocess.Popen(
                service_argv(self._bot, self._seat, self._unit, empty, self._owner),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            self._channel = LineChannel(
                self._client,
                line_bytes=limits.line_bytes,
                output_bytes=limits.output_bytes,
            )
            gate = self._wait_for_gate(deadline)
        if self._channel.receive(deadline) != GATE_WAITING:
            raise TeacherStop("isolation_not_effective", "syscall_filter")
        problems = isolation_problems(gate, self._bot)
        problems += limit_problems(self._group, limits)
        if self._owner is not None and not self._follows_owner():
            problems.append("lifetime")
        if problems:
            raise TeacherStop("isolation_not_effective", "; ".join(problems))
        verify_files(self._bot, gate / "root")
        self._channel.require_silence()
        self._channel.send(GATE_OPEN, deadline)

    def _wait_for_gate(self, deadline: float) -> Path:
        """serviceの主processが門番になり、許可を待つ状態になるまで待つ。"""
        shell = os.stat(GATE_SHELL)
        while time.monotonic() < deadline and self._client.poll() is None:
            state = _properties(self._unit, "MainPID", "ControlGroup") or {}
            if state.get("ControlGroup"):
                # 起動の途中で失敗しても残ったprocessを確かめられるように、先に控える
                self._group = CGROUP_ROOT / state["ControlGroup"].lstrip("/")
            process = PROC_ROOT / state.get("MainPID", "0")
            try:
                if (
                    self._group is not None
                    and os.path.samestat(os.stat(process / "exe"), shell)
                    and (process / "environ").read_bytes() == SERVICE_ENVIRONMENT
                ):
                    if not self._contains(process):
                        raise TeacherStop(
                            "isolation_not_effective", "the bot is outside its cgroup"
                        )
                    return process
            except OSError:
                pass
            time.sleep(_POLL_SECONDS)
        raise TeacherStop(
            "sandbox_unavailable", f"no waiting gate: {self._channel.stderr_tail()}"
        )

    def _follows_owner(self) -> bool:
        state = _properties(self._unit, "BindsTo", "After") or {}
        names = [state.get(name, "").split() for name in ("BindsTo", "After")]
        return all(self._owner in item for item in names)

    def _contains(self, process: Path) -> bool:
        lines = (_read(process / "cgroup") or "").splitlines()
        return f"0::/{self._group.relative_to(CGROUP_ROOT)}" in lines

    # -- やり取り ----------------------------------------------------------

    def exchange(self, line: bytes, deadline: float) -> bytes:
        """1行を渡し、絶対時刻 ``deadline`` までに届いた1行を受け取る。"""
        return self._channel.exchange(line, deadline)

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
        self._channel.finish(time.monotonic() + self._bot.limits.stop_seconds)

    # -- 停止 --------------------------------------------------------------

    def __exit__(self, _type, error: BaseException | None, _traceback) -> None:
        self._stop_after(error)

    def _stop_after(self, error: BaseException | None) -> None:
        """止める。回収を確かめられなければ、元の異常とつなげて両方を残す。"""
        try:
            self.kill()
        except TeacherStop as failure:
            raise failure from error

    def kill(self) -> None:
        """serviceのprocessをすべて終わらせ、残っていないことを確かめる。"""
        if self._client is None:
            return
        client, self._client = self._client, None
        # 起動の依頼を出すprocessを先に止める。依頼だけが残っていても、渡した標準出力が
        # 開いたままになるので、下のcloseで分かる
        client.kill()
        client.wait()
        # 既に終わったunitではどれも失敗し得る。成否ではなく、下の状態で確かめる
        _systemctl("kill", "--kill-whom=all", "--signal=SIGKILL", self._unit)
        _systemctl("stop", self._unit)
        _systemctl("reset-failed", self._unit)
        deadline = time.monotonic() + self._bot.limits.stop_seconds
        while (doubt := self.doubt()) and time.monotonic() < deadline:
            if self._group is not None:
                try:
                    (self._group / "cgroup.kill").write_text("1", encoding="ascii")
                except OSError:
                    pass
            time.sleep(_POLL_SECONDS)
        closed = self._channel is None or self._channel.close(
            time.monotonic() + self._bot.limits.stop_seconds
        )
        if doubt or not closed:
            reason = doubt or "the output is still open"
            raise TeacherStop(
                "recovery_unconfirmed", f"{self._unit}: {reason}", seat=self._seat
            )

    def doubt(self) -> str | None:
        """終わったと言い切れない理由。unitとcgroupの両方で確かめる。"""
        state = _properties(self._unit, "LoadState", "ActiveState", "MainPID")
        if state is None:
            return "systemd does not report the unit"
        if state["LoadState"] != "not-found" and (
            state["ActiveState"] not in ("inactive", "failed")
            or state["MainPID"] != "0"
        ):
            return "the unit is still active"
        try:
            group = self._group or self._find_group()
        except OSError:
            return "the cgroup tree cannot be read"
        return None if group is None else group_doubt(group)

    def _find_group(self) -> Path | None:
        """起動の途中で失敗し、cgroupの場所を控えられなかった時に探す。"""

        def failed(error: OSError) -> None:
            if not isinstance(error, FileNotFoundError):
                raise error

        for directory, names, _ in os.walk(CGROUP_ROOT, onerror=failed):
            if self._unit in names:
                return Path(directory, self._unit)
        return None


__all__ = [
    "BoundFile",
    "ExternalBot",
    "SandboxLimits",
    "SandboxedBot",
    "SystemFile",
    "SYSTEM_FILES",
    "UNIT_PREFIX",
    "content_sha256",
    "group_doubt",
    "isolation_problems",
    "limit_problems",
    "own_scope",
    "remove_units",
    "require_system_files",
    "service_argv",
    "teacher_units",
    "verify_files",
]
