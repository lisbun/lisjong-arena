"""Learning #22のone-player interfaceと#19の成果物をexact identityで束縛する（#637）。

```text
OnePlayerSource
  root       lisjong-learningのclean checkout（#630と同じ検査：HEAD == commit、未追跡・
             変更なし、adapters/の全fileがHEADのblobとbyte一致）
  commit     束縛するLearning commit
  worker     Rust worker binary
  c0_model   #19のC0モデル（discard-batch-local-v1）
  c2_model   #19のC2モデル（discard-batch-semantic-v1）
  reference  #19のresult.json
```

importは固定allowlistの ``ONE_PLAYER_V1``（``adapters.host_one_player``）だけ。identityは
各fileのSHA-256とcommit・adapters treeで、``expected`` と完全一致しなければ止める。
本番の期待値 ``PRODUCTION_IDENTITY`` はLearningの引継ぎ記録から独立に固定した定数で、
観測値から作らない。合成リハーサルだけは仮モデル・localのworkerを使うので、
commitとadapters treeだけを固定した ``rehearsal_identity`` で照合し、出力にmodeを残す。
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from lisjong_arena.learning_discard_development.binding import (
    ONE_PLAYER_V1,
    LearningBindingError,
    checkout_identity,
    import_interface,
)

LEARNING_COMMIT = "ba9189acfbe5dd7cc9a02214a7e883347959dc63"
ADAPTERS_TREE = "b01a1eb34e79ba47b486676d7415c414f561d943"
PRODUCTION_IDENTITY = {
    "adapters_tree": ADAPTERS_TREE,
    "c0_model_sha256": "68cf1869f07e96cf2ac28cfdd3432d7532e9cebaae3e106e7195e4caf7c9dbbd",
    "c2_model_sha256": "fcbd2492d79ed56d190db45332f195cad8723988ae525d3bb9baee819305d142",
    "commit": LEARNING_COMMIT,
    "interface": ONE_PLAYER_V1.version,
    "reference_sha256": "1869636779f30e108a70862e8d1033d6d08ff492c3cbce378eb6a1fb52337c41",
    "summary_schema": ONE_PLAYER_V1.summary_schema,
    "worker_sha256": "18c483332b925a7e76a714ab293321d73804f9df9acb43e717be834fa44dbeaf",
}
"""Learning #22の引継ぎ記録（#19の成果物とLearning merge commit）。"""

_SOURCE_FIELDS = frozenset(
    {"c0_model", "c2_model", "commit", "reference", "root", "worker"}
)
_HEX40 = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True, slots=True)
class OnePlayerSource:
    """operatorが指定する入力（pathとexact commit）。picklableなdocumentだけを持つ。"""

    root: str
    commit: str
    worker: str
    c0_model: str
    c2_model: str
    reference: str | None

    def to_document(self) -> dict[str, str | None]:
        return {
            "c0_model": self.c0_model,
            "c2_model": self.c2_model,
            "commit": self.commit,
            "reference": self.reference,
            "root": self.root,
            "worker": self.worker,
        }


@dataclass(frozen=True, slots=True)
class BoundOnePlayer:
    """検査済みのinterface module、2モデルのbytes、identity document。"""

    host: ModuleType
    models: dict[str, bytes]
    identity: dict[str, str | None]
    source: OnePlayerSource


def parse_source(value: object) -> OnePlayerSource:
    if type(value) is not dict or set(value) != _SOURCE_FIELDS:
        raise LearningBindingError("one-player source fields do not match the schema")
    for name in ("c0_model", "c2_model", "commit", "root", "worker"):
        if type(value[name]) is not str:
            raise LearningBindingError(f"one-player {name} must be a string")
    if value["reference"] is not None and type(value["reference"]) is not str:
        raise LearningBindingError("one-player reference must be a string or null")
    if not _HEX40.fullmatch(value["commit"]):
        raise LearningBindingError("learning commit must be a full 40-hex commit")
    for name in ("root", "worker", "c0_model", "c2_model", "reference"):
        if value[name] is not None and not Path(value[name]).is_absolute():
            raise LearningBindingError(f"one-player {name} must be an absolute path")
    return OnePlayerSource(**value)


def rehearsal_identity(worker_sha256: str, c0: bytes, c2: bytes) -> dict:
    """合成リハーサルの期待値（commit・adapters treeは本番と同じ、成果物は合成）。"""
    return {
        **PRODUCTION_IDENTITY,
        "c0_model_sha256": hashlib.sha256(c0).hexdigest(),
        "c2_model_sha256": hashlib.sha256(c2).hexdigest(),
        "reference_sha256": None,
        "worker_sha256": worker_sha256,
    }


def _sha256(path: str | None) -> tuple[bytes | None, str | None]:
    if path is None:
        return None, None
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise LearningBindingError(f"cannot read {path}: {error}") from None
    return data, hashlib.sha256(data).hexdigest()


def bind_one_player(source: OnePlayerSource, expected: dict) -> BoundOnePlayer:
    """checkoutを検査してからone-player interfaceをimportし、全identityを照合する。"""
    if not isinstance(source, OnePlayerSource):
        raise TypeError("source must be a OnePlayerSource")
    checkout = checkout_identity(source.root, source.commit)
    host = import_interface(source.root, ONE_PLAYER_V1)
    _, worker = _sha256(source.worker)
    c0, c0_sha = _sha256(source.c0_model)
    c2, c2_sha = _sha256(source.c2_model)
    _, reference = _sha256(source.reference)
    identity = {
        **checkout,
        "c0_model_sha256": c0_sha,
        "c2_model_sha256": c2_sha,
        "interface": host.INTERFACE_VERSION,
        "reference_sha256": reference,
        "summary_schema": host.SUMMARY_SCHEMA,
        "worker_sha256": worker,
    }
    if identity != expected:
        drifted = sorted(
            k
            for k in identity.keys() | expected.keys()
            if identity.get(k) != expected.get(k)
        )
        raise LearningBindingError(
            f"one-player identity differs from the expected: {drifted}"
        )
    if tuple(host.ARMS) != ("C2", "C0", "E"):
        raise LearningBindingError("the one-player host offers different arms")
    return BoundOnePlayer(host, {"C0": c0, "C2": c2}, identity, source)


def create_arm(bound: BoundOnePlayer, arm: str, timeout: float):
    """1開始・1腕の新しいarm（context manager）。モデルの検査はLearning側が行う。"""
    if arm == "E":
        return bound.host.create_arm("E")
    return bound.host.create_arm(
        arm,
        worker=(bound.source.worker,),
        model=bound.models[arm],
        expected_sha256=bound.identity[f"{arm.lower()}_model_sha256"],
        timeout=timeout,
    )


__all__ = [
    "ADAPTERS_TREE",
    "LEARNING_COMMIT",
    "PRODUCTION_IDENTITY",
    "BoundOnePlayer",
    "OnePlayerSource",
    "bind_one_player",
    "create_arm",
    "parse_source",
    "rehearsal_identity",
]
