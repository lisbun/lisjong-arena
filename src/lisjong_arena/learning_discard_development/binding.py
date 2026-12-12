"""lisjong-learningの公開interfaceをexact identityで束縛する（#630）。

```text
LearningSource
  root    lisjong-learningのclean checkout（top-level）。HEAD == commit、未追跡fileなし
  import  ``adapters.host`` の1 moduleだけ。INTERFACE_VERSIONとsummary schemaを照合する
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
_HEX40 = re.compile(r"[0-9a-f]{40}")
_GIT_TIMEOUT_SECONDS = 30
_SOURCE_FIELDS = frozenset({"commit", "model", "root", "worker"})


class LearningBindingError(ValueError):
    """Learning checkout・worker・モデルのidentityを確かめられない。"""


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
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            check=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise LearningBindingError(
            f"cannot inspect the learning checkout: {error}"
        ) from None
    return completed.stdout.strip()


def _checkout_identity(source: LearningSource) -> dict[str, str]:
    root = Path(source.root)
    if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise LearningBindingError("learning root must be the checkout top level")
    head = _git(root, "rev-parse", "HEAD")
    if head != source.commit:
        raise LearningBindingError(
            f"learning checkout is at {head}, not the bound {source.commit}"
        )
    if _git(root, "status", "--porcelain", "--untracked-files=all"):
        raise LearningBindingError(
            "learning checkout has uncommitted or untracked files"
        )
    return {"adapters_tree": _git(root, "rev-parse", "HEAD:adapters"), "commit": head}


def _import_interface(source: LearningSource) -> ModuleType:
    package = (Path(source.root) / _PACKAGE).resolve()
    existing = sys.modules.get(_PACKAGE)
    if existing is None:
        spec = importlib.machinery.ModuleSpec(_PACKAGE, None, is_package=True)
        spec.submodule_search_locations = [str(package)]
        sys.modules[_PACKAGE] = importlib.util.module_from_spec(spec)
    elif [str(Path(p).resolve()) for p in getattr(existing, "__path__", ())] != [
        str(package)
    ]:
        raise LearningBindingError("another 'adapters' package is already imported")
    try:
        host = importlib.import_module(INTERFACE_MODULE)
    except ImportError as error:
        raise LearningBindingError(
            f"cannot import {INTERFACE_MODULE}: {error}"
        ) from None
    if Path(host.__file__).resolve().parent != package:
        raise LearningBindingError(f"{INTERFACE_MODULE} is not from the bound checkout")
    if (
        getattr(host, "INTERFACE_VERSION", None) != INTERFACE_VERSION
        or getattr(host, "SUMMARY_SCHEMA", None) != SUMMARY_SCHEMA
    ):
        raise LearningBindingError("learning host interface version is not supported")
    return host


def bind_learning(source: LearningSource) -> BoundLearning:
    """checkoutを検査してから ``adapters.host`` をimportし、worker・モデルを束縛する。"""
    if not isinstance(source, LearningSource):
        raise TypeError("source must be a LearningSource")
    checkout = _checkout_identity(source)
    host = _import_interface(source)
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
    "INTERFACE_MODULE",
    "INTERFACE_VERSION",
    "PARENT_POLICY",
    "POLICY_PREFIX",
    "SUMMARY_SCHEMA",
    "BoundLearning",
    "LearningBindingError",
    "LearningSource",
    "bind_learning",
    "parse_source",
    "policy_identity",
]
