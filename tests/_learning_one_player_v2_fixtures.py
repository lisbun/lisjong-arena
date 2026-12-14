"""#642の試験用fixture。実Learning・実Rust worker・実モデル・engineのseedは使わない。

牌山・偽の腕は#637の ``_learning_one_player_fixtures`` を使い、v2の腕・identity・環境だけを持つ。
"""

import hashlib
from types import SimpleNamespace

import _learning_one_player_fixtures as v1

from lisjong_arena.learning_one_player_v2 import binding, runner

FAKE_MODELS = {"M2": b"m2\n", "M0": b"m0\n"}
FAKE_IDENTITY = binding.rehearsal_identity("3" * 64, FAKE_MODELS)
FAKE_ENVIRONMENT = {
    "learning": FAKE_IDENTITY,
    "native": {
        "source_revision": binding.LISJONG_REVISION,
        "wheel_sha256": "0" * 64,
    },
    "provenance": {**binding.EXPECTED_REVISIONS, "python_version": "3.14"},
    "shanten_backend": {
        "backend": "rust",
        "lisjong_revision": binding.LISJONG_REVISION,
    },
}
FAKE_SOURCE = {
    "commit": binding.LEARNING_COMMIT,
    "m0_model": "/fake/M0.model",
    "m0_result": None,
    "m2_model": "/fake/M2.model",
    "m2_result": None,
    "root": "/fake/learning",
    "worker": "/fake/worker",
}


class StubSummary(v1.StubSummary):
    def document(self):
        return {
            **super().document(),
            "schema": binding.PRODUCTION_IDENTITY["summary_schema"],
        }


def _create_arm(arm, **kwargs):
    # M2 never declares riichi, the other arms do: the arms differ on the same walls
    return v1.StubArm(riichi=arm != "M2")


def bound(create_arm=_create_arm):
    return SimpleNamespace(
        host=SimpleNamespace(GateSummary=StubSummary, create_arm=create_arm),
        models=FAKE_MODELS,
        identity=FAKE_IDENTITY,
        source=SimpleNamespace(worker="/fake/worker"),
    )


def rehearsal_plan(count=4, workers=2, label="fixture", **overrides):
    return runner.build_plan(
        **{
            "mode": "rehearsal",
            "source": FAKE_SOURCE,
            "expected_identity": FAKE_IDENTITY,
            "environment": FAKE_ENVIRONMENT,
            "arena_revision": "a" * 40,
            "wheel_path": "/fake/wheel.whl",
            "workers": workers,
            "starts": {"count": count, "label": label},
            **overrides,
        }
    )


def production_plan(**overrides):
    """本評価のplanの形（偽の環境・偽のallocation。実行には使えない）。"""
    allocation = runner.allocation
    return rehearsal_plan(
        **{
            "mode": "production",
            "source": {**FAKE_SOURCE, "m0_result": "/fake/r0", "m2_result": "/fake/r2"},
            "expected_identity": binding.PRODUCTION_IDENTITY,
            "environment": {
                **FAKE_ENVIRONMENT,
                "learning": binding.PRODUCTION_IDENTITY,
            },
            "workers": runner.MAX_WORKERS,
            "starts": {
                "allocation_identity": "0" * 64,
                "arena_revision": "a" * 40,
                "protocol_revision": "a" * 40,
                "seed_domain": allocation.SEED_DOMAIN,
                "seeds": list(allocation.SEEDS),
            },
            **overrides,
        }
    )


def fake_play(task):
    return runner.play_bound_start(task, bound(), FAKE_ENVIRONMENT)


def fake_play_failure(task):
    if task.index == 2:
        raise RuntimeError("synthetic start failure")
    return fake_play(task)


def fake_play_drifted(task):
    item = fake_play(task)
    if task.index == 1:
        native = {**FAKE_ENVIRONMENT["native"], "wheel_sha256": "f" * 64}
        item["environment"] = {**FAKE_ENVIRONMENT, "native": native}
    return item


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
