"""lisjong-learningの公開interfaceをexact identityで束縛する（#630）。

```text
LearningSource
  root    lisjong-learningのclean checkout（top-level）。HEAD == commit、未追跡・変更なし。
          ``adapters/`` はHEADのtreeで通常fileだけ（symlink・submodule・``__init__.py``
          なし）。disk上の全fileがHEADのblobとbyte単位で一致（gitのstatusに頼らない。
          ``__pycache__`` 等の余分なfileも拒否）
  import  allowlist ``INTERFACES`` の1 moduleだけ（#630は ``adapters.host``、#637は
          ``adapters.host_one_player``、#642は ``adapters.host_one_player_v2``）。
          INTERFACE_VERSIONとsummary schemaを照合する。
          bytecodeを書かず外部のpycache prefixも使わず、読み込んだ ``adapters.*`` がすべて
          束縛したsource fileであることを確かめる
  worker  Rust worker binaryのSHA-256
  model   モデルbytesのSHA-256（形式の検査はLearning側の ``WorkerPolicy`` が行う）
```

Arenaの依存定義は変えない。任意のmodule・path・factoryは受け付けない。identityは
計画作成時とspawn workerの各半荘で同じ関数から作り、完全一致を要求する（呼び出し側）。
Learningのanalysis・特徴量・行動の意味はLearning側が所有し、ここでは再定義しない。
"""

import hashlib
import importlib
import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

INTERFACE_MODULE = "adapters.host"
INTERFACE_VERSION = "lisjong-learning-host-v1"
SUMMARY_SCHEMA = "lisjong-learning-discard-decision-summary-v1"
PARENT_POLICY = "placement-aware-speed-call"
"""Aの親とBに使う ``policy_catalog`` のHeuristic（判断をまたいで状態を持たない）。"""
POLICY_PREFIX = "lisjong-learning-discard-v1."

_PACKAGE = "adapters"
_REGULAR_MODES = frozenset({"100644", "100755"})
_GIT_SAFETY = ("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_GIT_TIMEOUT_SECONDS = 30
_SOURCE_FIELDS = frozenset({"commit", "model", "root", "worker"})


class LearningBindingError(ValueError):
    """Learning checkout・worker・モデルのidentityを確かめられない。"""


@dataclass(frozen=True, slots=True)
class LearningInterface:
    """importを許すLearningの公開interface（固定allowlistの1件）。"""

    module: str
    version: str
    summary_schema: str


HOST_V1 = LearningInterface(INTERFACE_MODULE, INTERFACE_VERSION, SUMMARY_SCHEMA)
"""#630の ``adapters.host``。"""
ONE_PLAYER_V1 = LearningInterface(
    "adapters.host_one_player",
    "lisjong-learning-one-player-host-v1",
    "lisjong-learning-one-player-gate-summary-v1",
)
"""#637の ``adapters.host_one_player``（Learning #22）。"""
ONE_PLAYER_V2 = LearningInterface(
    "adapters.host_one_player_v2",
    "lisjong-learning-one-player-host-v2",
    "lisjong-learning-one-player-gate-summary-v2",
)
"""#642の ``adapters.host_one_player_v2``（Learning #29）。"""
INTERFACES = (HOST_V1, ONE_PLAYER_V1, ONE_PLAYER_V2)
"""固定allowlist。外部入力からmodule名・factoryを受け付けない。"""


@dataclass(frozen=True, slots=True)
class LearningSource:
    """operatorが指定する入力（pathとexact commit）。picklableなdocumentだけを持つ。"""

    root: str
    commit: str
    worker: str
    model: str

    def to_document(self) -> dict[str, str]:
        return {
            "commit": self.commit,
            "model": self.model,
            "root": self.root,
            "worker": self.worker,
        }


@dataclass(frozen=True, slots=True)
class BoundLearning:
    """検査済みのinterface module、モデルbytes、identity document。"""

    host: ModuleType
    model: bytes
    identity: dict[str, str]
    source: LearningSource


def parse_source(value: object) -> LearningSource:
    if type(value) is not dict or set(value) != _SOURCE_FIELDS:
        raise LearningBindingError("learning source fields do not match the schema")
    if any(type(item) is not str for item in value.values()):
        raise LearningBindingError("learning source values must be strings")
    if not _HEX40.fullmatch(value["commit"]):
        raise LearningBindingError("learning commit must be a full 40-hex commit")
    for name in ("root", "worker", "model"):
        if not Path(value[name]).is_absolute():
            raise LearningBindingError(f"learning {name} must be an absolute path")
    return LearningSource(**value)


def policy_identity(identity: dict[str, str]) -> str:
    """局recordのA席に書くidentity（モデルのSHA-256で一意）。"""
    return POLICY_PREFIX + identity["model_sha256"]


def _git(root: Path, *arguments: str) -> str:
    # 呼び出し元の GIT_DIR 等を引き継がず、checkout側の設定でcommandを走らせない
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        completed = subprocess.run(
            ["git", *_GIT_SAFETY, "-C", str(root), *arguments],
            capture_output=True,
            check=True,
            env=environment,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise LearningBindingError(
            f"cannot inspect the learning checkout: {error}"
        ) from None
    return completed.stdout.strip()


def checkout_identity(root: str, commit: str) -> dict[str, str]:
    """clean checkoutの ``adapters_tree`` と ``commit``（#630と#637で共通）。"""
    root = Path(root)
    if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise LearningBindingError("learning root must be the checkout top level")
    head = _git(root, "rev-parse", "HEAD")
    if head != commit:
        raise LearningBindingError(
            f"learning checkout is at {head}, not the bound {commit}"
        )
    if _git(root, "status", "--porcelain", "--untracked-files=all"):
        raise LearningBindingError(
            "learning checkout has uncommitted or untracked files"
        )
    if _git(root, "cat-file", "-t", "HEAD:" + _PACKAGE) != "tree":
        raise LearningBindingError("learning adapters must be a directory at HEAD")
    _require_adapters_bytes(root)
    return {"adapters_tree": _git(root, "rev-parse", "HEAD:adapters"), "commit": head}


def _git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _require_adapters_bytes(root: Path) -> None:
    """``adapters/`` のdisk上の全fileが、HEADのtreeの通常fileとbyte単位で一致すること。

    gitの ``status`` に頼らない（checkout側のfilter・index flagで隠せないように）。
    余分なfile（``__pycache__`` 等）・symlink・``__init__.py`` を拒否する。
    """
    tree = {}
    for record in _git(root, "ls-tree", "-r", "-z", "HEAD", "--", _PACKAGE).split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, kind, blob = meta.split(" ")
        if (
            mode not in _REGULAR_MODES
            or kind != "blob"
            or not _HEX40.fullmatch(blob)
            or path == _PACKAGE + "/__init__.py"
        ):
            raise LearningBindingError(
                "learning adapters must hold regular files only and no __init__.py"
            )
        tree[path] = blob
    package = root / _PACKAGE
    if not tree or package.is_symlink() or not package.is_dir():
        raise LearningBindingError("learning adapters must be a directory of files")
    found = {}
    for directory, names, files in os.walk(package):
        for name in [*names, *files]:
            path = Path(directory) / name
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise LearningBindingError(
                    f"learning adapters has a non-regular {name}"
                )
        for name in files:
            path = Path(directory) / name
            found[path.relative_to(root).as_posix()] = _git_blob_id(path.read_bytes())
    if found != tree:
        raise LearningBindingError(
            "learning adapters files on disk differ from the commit "
            "(edited, extra or missing files such as __pycache__)"
        )


def _loaded_submodules() -> dict[str, ModuleType]:
    return {
        name: module
        for name, module in list(sys.modules.items())
        if name.startswith(_PACKAGE + ".")
    }


def _require_bound_sources(package: Path) -> None:
    """読み込んだ ``adapters.*`` がすべて束縛した ``adapters/<name>.py`` から来たこと。"""
    for name, module in _loaded_submodules().items():
        expected = package / (name.removeprefix(_PACKAGE + ".") + ".py")
        loader = getattr(getattr(module, "__spec__", None), "loader", None)
        path = getattr(module, "__file__", None)
        if (
            type(loader) is not importlib.machinery.SourceFileLoader
            or path is None
            or Path(path) != expected
        ):
            raise LearningBindingError(f"{name} is not loaded from the bound source")


def import_interface(root: str, interface: LearningInterface) -> ModuleType:
    """allowlistの ``interface`` だけを、検査済みcheckout ``root`` からimportする。"""
    if not any(interface is allowed for allowed in INTERFACES):
        raise LearningBindingError("learning interface is not in the fixed allowlist")
    package = Path(root) / _PACKAGE
    existing = sys.modules.get(_PACKAGE)
    if existing is None:
        if _loaded_submodules():
            raise LearningBindingError(
                "stale 'adapters' submodules are already imported"
            )
        spec = importlib.machinery.ModuleSpec(_PACKAGE, None, is_package=True)
        spec.submodule_search_locations = [str(package)]
        sys.modules[_PACKAGE] = importlib.util.module_from_spec(spec)
    elif list(getattr(existing, "__path__", ())) != [str(package)]:
        raise LearningBindingError("another 'adapters' package is already imported")
    previous = sys.dont_write_bytecode, sys.pycache_prefix
    # 束縛したcheckoutへ __pycache__ を書かず、外部のpycache prefixからも読まない
    sys.dont_write_bytecode, sys.pycache_prefix = True, None
    try:
        host = importlib.import_module(interface.module)
    except ImportError as error:
        raise LearningBindingError(
            f"cannot import {interface.module}: {error}"
        ) from None
    finally:
        sys.dont_write_bytecode, sys.pycache_prefix = previous
    _require_bound_sources(package)
    if (
        getattr(host, "INTERFACE_VERSION", None) != interface.version
        or getattr(host, "SUMMARY_SCHEMA", None) != interface.summary_schema
    ):
        raise LearningBindingError("learning host interface version is not supported")
    return host


def bind_learning(source: LearningSource) -> BoundLearning:
    """checkoutを検査してから ``adapters.host`` をimportし、worker・モデルを束縛する。"""
    if not isinstance(source, LearningSource):
        raise TypeError("source must be a LearningSource")
    checkout = checkout_identity(source.root, source.commit)
    host = import_interface(source.root, HOST_V1)
    try:
        worker = Path(source.worker).read_bytes()
        model = Path(source.model).read_bytes()
    except OSError as error:
        raise LearningBindingError(
            f"cannot read the worker or model: {error}"
        ) from None
    identity = {
        **checkout,
        "interface": INTERFACE_VERSION,
        "model_sha256": hashlib.sha256(model).hexdigest(),
        "parent_policy": PARENT_POLICY,
        "worker_sha256": hashlib.sha256(worker).hexdigest(),
    }
    return BoundLearning(host, model, identity, source)


__all__ = [
    "HOST_V1",
    "INTERFACES",
    "INTERFACE_MODULE",
    "INTERFACE_VERSION",
    "PARENT_POLICY",
    "POLICY_PREFIX",
    "SUMMARY_SCHEMA",
    "BoundLearning",
    "ONE_PLAYER_V1",
    "ONE_PLAYER_V2",
    "LearningBindingError",
    "LearningInterface",
    "LearningSource",
    "bind_learning",
    "checkout_identity",
    "import_interface",
    "parse_source",
    "policy_identity",
]
