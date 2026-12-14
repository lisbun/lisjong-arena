"""Learning host v2・2モデル・worker・実行環境をexact identityで束縛する（#642）。

checkoutの検査とimportは#630 / #637と同じ関数で、固定allowlistの ``ONE_PLAYER_V2``
だけをimportする。

```text
m2_model / m2_result   S2（Learning #25）のM2とresult.json
m0_model / m0_result   #19のC2モデル（#637の「C2」腕）とresult.json
worker                 S2で使ったRust worker（#19のworkerとM0の応答一致を確認済み）
```

M2とM0はモデルの見出しが同じなので、取り違えはSHA-256でしか分からない。両者が同じfileでも
拒否する。HSの実体は導入済みのlisjongなので、環境のlisjong / engine / native / backendの
revisionも ``EXPECTED_REVISIONS`` と照合する。本番の期待値は引継ぎ記録から独立に固定した
定数で、観測値から作らない。
"""

import hashlib
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType

from lisjong_arena.learning_discard_development.binding import (
    ONE_PLAYER_V2,
    LearningBindingError,
    checkout_identity,
    import_interface,
)

ARMS = ("M2", "M0", "E", "HS")
MODEL_ARMS = ("M2", "M0")
LEARNING_COMMIT = "66675a8b48d971da8f9af4e5ac95be0b3e215ed6"
ADAPTERS_TREE = "46108991452c47866315e4d8d613ea5efda1db5c"
LISJONG_REVISION = "c0bf758d30696296839d67bad9ad4b95b4385651"
ENGINE_REVISION = "91af75e3aa11520c3b0543719dc74bb4c517ee06"
WORKER_SHA256 = "01afd4b628dc24996c130f6256334044c7f1380af536c30c56e3c242ff0b6180"
PRODUCTION_IDENTITY = {
    "adapters_tree": ADAPTERS_TREE,
    "commit": LEARNING_COMMIT,
    "interface": ONE_PLAYER_V2.version,
    "m0_model_sha256": "fcbd2492d79ed56d190db45332f195cad8723988ae525d3bb9baee819305d142",
    "m0_result_sha256": "1869636779f30e108a70862e8d1033d6d08ff492c3cbce378eb6a1fb52337c41",
    "m2_model_sha256": "50ed418acae01c81cf9eb035a91d88749ec1cc901f1dc528648307396d17b932",
    "m2_result_sha256": "35dbf87b4dbe2cf17cefe7596ff63e541edeecebff09fdbb49cbdb380c62ca4d",
    "summary_schema": ONE_PLAYER_V2.summary_schema,
    "worker_sha256": WORKER_SHA256,
}
"""Learning #29・#25と#637の記録にあるdigest、Learningのmerge commit。"""
EXPECTED_REVISIONS = {
    "lisjong_engine_revision": ENGINE_REVISION,
    "lisjong_revision": LISJONG_REVISION,
}

_REQUIRED = ("commit", "m0_model", "m2_model", "root", "worker")
_OPTIONAL = ("m0_result", "m2_result")
_HEX40 = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True, slots=True)
class OnePlayerSource:
    """operatorが指定する入力（pathとexact commit）。picklableなdocumentだけを持つ。"""

    root: str
    commit: str
    worker: str
    m2_model: str
    m0_model: str
    m2_result: str | None
    m0_result: str | None

    def to_document(self) -> dict[str, str | None]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BoundOnePlayer:
    """検査済みのinterface module、2モデルのbytes、identity document。"""

    host: ModuleType
    models: dict[str, bytes]
    identity: dict[str, str | None]
    source: OnePlayerSource


def parse_source(value: object) -> OnePlayerSource:
    if type(value) is not dict or set(value) != {*_REQUIRED, *_OPTIONAL}:
        raise LearningBindingError("one-player source fields do not match the schema")
    for name in _REQUIRED:
        if type(value[name]) is not str:
            raise LearningBindingError(f"one-player {name} must be a string")
    for name in _OPTIONAL:
        if value[name] is not None and type(value[name]) is not str:
            raise LearningBindingError(f"one-player {name} must be a string or null")
    if not _HEX40.fullmatch(value["commit"]):
        raise LearningBindingError("learning commit must be a full 40-hex commit")
    for name in set(value) - {"commit"}:
        if value[name] is not None and not Path(value[name]).is_absolute():
            raise LearningBindingError(f"one-player {name} must be an absolute path")
    return OnePlayerSource(**value)


def rehearsal_identity(worker_sha256: str, models: dict[str, bytes]) -> dict:
    """合成リハーサルの期待値（Learningの版は本番と同じ、モデルは合成、結果fileなし）。"""
    return {
        **PRODUCTION_IDENTITY,
        "m0_model_sha256": hashlib.sha256(models["M0"]).hexdigest(),
        "m0_result_sha256": None,
        "m2_model_sha256": hashlib.sha256(models["M2"]).hexdigest(),
        "m2_result_sha256": None,
        "worker_sha256": worker_sha256,
    }


def _read(path: str | None) -> tuple[bytes | None, str | None]:
    if path is None:
        return None, None
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise LearningBindingError(f"cannot read {path}: {error}") from None
    return data, hashlib.sha256(data).hexdigest()


def bind_one_player(source: OnePlayerSource, expected: dict) -> BoundOnePlayer:
    """checkoutを検査してからhost v2をimportし、全identityを照合する。"""
    if not isinstance(source, OnePlayerSource):
        raise TypeError("source must be a OnePlayerSource")
    checkout = checkout_identity(source.root, source.commit)
    host = import_interface(source.root, ONE_PLAYER_V2)
    m2, m2_sha = _read(source.m2_model)
    m0, m0_sha = _read(source.m0_model)
    identity = {
        **checkout,
        "interface": host.INTERFACE_VERSION,
        "m0_model_sha256": m0_sha,
        "m0_result_sha256": _read(source.m0_result)[1],
        "m2_model_sha256": m2_sha,
        "m2_result_sha256": _read(source.m2_result)[1],
        "summary_schema": host.SUMMARY_SCHEMA,
        "worker_sha256": _read(source.worker)[1],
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
    if m2_sha == m0_sha:
        raise LearningBindingError("M2 and M0 are the same model file")
    if tuple(host.ARMS) != ARMS:
        raise LearningBindingError("the one-player host offers different arms")
    return BoundOnePlayer(host, {"M2": m2, "M0": m0}, identity, source)


def require_revisions(environment: dict) -> None:
    """HS・規則・採点の実体になるlisjong / engineと、native・backendの版を照合する。"""
    provenance = environment["provenance"]
    observed = {name: provenance.get(name) for name in EXPECTED_REVISIONS}
    if (
        observed != EXPECTED_REVISIONS
        or environment["native"].get("source_revision") != LISJONG_REVISION
        or environment["shanten_backend"]
        != {"backend": "rust", "lisjong_revision": LISJONG_REVISION}
    ):
        raise LearningBindingError(
            "the installed lisjong, engine or native differs from the protocol"
        )


def create_arm(bound: BoundOnePlayer, arm: str, timeout: float):
    """1開始・1腕の新しいarm（context manager）。モデルの検査はLearning側が行う。"""
    if arm not in MODEL_ARMS:
        return bound.host.create_arm(arm)
    return bound.host.create_arm(
        arm,
        worker=(bound.source.worker,),
        model=bound.models[arm],
        expected_sha256=bound.identity[f"{arm.lower()}_model_sha256"],
        timeout=timeout,
    )


__all__ = [
    "ADAPTERS_TREE",
    "ARMS",
    "ENGINE_REVISION",
    "EXPECTED_REVISIONS",
    "LEARNING_COMMIT",
    "LISJONG_REVISION",
    "MODEL_ARMS",
    "PRODUCTION_IDENTITY",
    "BoundOnePlayer",
    "OnePlayerSource",
    "bind_one_player",
    "create_arm",
    "parse_source",
    "rehearsal_identity",
    "require_revisions",
]
