"""#630の試験用fixture。実Learning・実Rust worker・実artifactは使わない。

- ``make_checkout``: ``adapters/host.py`` だけを持つ偽のlisjong-learning checkout（git）。
  偽 ``WorkerPolicy`` は親へ委譲し、生成・終了をmoduleの ``CREATED`` に残す
- ``fake_play*``: spawn worker内で#513のscript半荘（実対局ではない）と合成analysisを返す
"""

import dataclasses
import hashlib
import os
import subprocess
from pathlib import Path

from _engine_aabb_protocol_fixtures import ENVIRONMENT as BASE_ENVIRONMENT
from _engine_aabb_record_fixtures import SCRIPT_Y, completions_for, play

from lisjong_arena import seed_registry
from lisjong_arena.heuristic_candidate_engine_aabb.executor import PlayedHanchan
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    SeatAssignment,
    placement_roles,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import HanchanCapture
from lisjong_arena.learning_discard_development import binding

FAKE_HOST = """
from lisjong.policy_contract import PolicyDecision, execute_policy

INTERFACE_VERSION = {version!r}
SUMMARY_SCHEMA = "lisjong-learning-discard-decision-summary-v1"
CREATED = []
FAIL_AFTER = None


class WorkerError(RuntimeError):
    pass


class WorkerPolicy:
    def __init__(self, parent, model, expected_sha256, worker, *, timeout, compare_parent=False):
        self.parent, self.model, self.sha256 = parent, model, expected_sha256
        self.worker, self.timeout, self.compare_parent = worker, timeout, compare_parent
        self.calls, self.exit, self.usage = 0, None, None
        CREATED.append(self)

    def choose_action_with_analysis(self, decision):
        self.calls += 1
        if FAIL_AFTER is not None and self.calls > FAIL_AFTER:
            raise WorkerError("synthetic worker failure")
        return PolicyDecision(execute_policy(self.parent, decision), None)

    def choose_action(self, decision):
        return self.choose_action_with_analysis(decision).action

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        self.exit = "clean" if kind is None else "aborted"
        self.usage = {{"cpu_seconds": 0.0, "peak_rss_bytes": 1}}


class DecisionSummary:
    def __init__(self):
        self.decisions = 0

    def on_decision(self, trace):
        self.decisions += 1

    def document(self):
        return {{
            "schema": SUMMARY_SCHEMA,
            "decisions": self.decisions,
            "model_decisions": 0,
            "parent_compared": 0,
            "parent_disagreements": 0,
            "routes": {{"fake": self.decisions}},
        }}
"""

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(root, *arguments):
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    ).stdout.strip()


def make_checkout(parent: Path, *, name="learning", version=binding.INTERFACE_VERSION):
    """偽checkoutとworker・モデルのfileを作り、``LearningSource`` を返す。"""
    root = parent / name
    (root / "adapters").mkdir(parents=True)
    (root / "adapters" / "host.py").write_text(FAKE_HOST.format(version=version))
    (root / ".gitignore").write_text("**/__pycache__/\n*.pyc\n")  # 実repoと同じ
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "fake learning")
    worker = parent / f"{name}-worker"
    worker.write_bytes(b"fake worker")
    model = parent / f"{name}-model.txt"
    model.write_bytes(MODEL)
    return binding.LearningSource(
        root=str(root.resolve()),
        commit=git(root, "rev-parse", "HEAD"),
        worker=str(worker.resolve()),
        model=str(model.resolve()),
    )


MODEL = b"discard-linear-v1 0 0 0 0 0 0 0 0\n"
LEARNING_IDENTITY = {
    "adapters_tree": "1" * 40,
    "commit": "2" * 40,
    "interface": binding.INTERFACE_VERSION,
    "model_sha256": hashlib.sha256(MODEL).hexdigest(),
    "parent_policy": binding.PARENT_POLICY,
    "worker_sha256": "3" * 64,
}
ENVIRONMENT = {**BASE_ENVIRONMENT, "learning": LEARNING_IDENTITY}
SOURCE = binding.LearningSource(
    root="/fake/learning", commit="2" * 40, worker="/fake/worker", model="/fake/model"
)
SEEDS = (472_004, 472_005, 472_006)
COUNTS = (40, 41, 42, 43)
IDENTITIES = {
    "A": binding.policy_identity(LEARNING_IDENTITY),
    "B": binding.PARENT_POLICY,
}


def summary(decisions, *, model=10, compared=10, disagreements=4):
    return {
        "schema": binding.SUMMARY_SCHEMA,
        "decisions": decisions,
        "model_decisions": model,
        "parent_compared": compared,
        "parent_disagreements": disagreements,
        "routes": {"model": model, "parent_forced": decisions - model},
    }


def _played(task, *, summaries=None):
    match = play(task.seed, SCRIPT_Y)
    roles = placement_roles(task.placement)
    capture = HanchanCapture(
        match=match,
        seed=task.seed,
        placement=task.placement,
        seats=tuple(SeatAssignment(role, IDENTITIES[role]) for role in roles),
        selector_call_counts=COUNTS,
        policy_call_counts=COUNTS,
        round_evidence=completions_for(match, script_x=False),
    )
    summaries = summaries or [summary(count) for count in COUNTS]
    analysis = {
        "placement": task.placement,
        "seats": [
            {"role": role, "summary": item if role == "A" else None}
            for role, item in zip(roles, summaries, strict=True)
        ],
        "seed": task.seed,
    }
    observed = [
        {
            "decision_seconds_max": 0.5,
            "decision_seconds_total": 1.0,
            "decisions": count,
            "role": role,
            "worker_usage": {"cpu_seconds": 0.1, "peak_rss_bytes": 1}
            if role == "A"
            else None,
        }
        for role, count in zip(roles, COUNTS, strict=True)
    ]
    return PlayedHanchan(
        capture,
        ENVIRONMENT,
        os.getpid(),
        2048,
        policy_analysis={"analysis": analysis, "observed": observed},
    )


def fake_play(task):
    return _played(task)


def fake_play_failure(task):
    if (task.seed, task.placement) == (SEEDS[1], 2):
        raise RuntimeError("synthetic Policy failure")
    return _played(task)


def fake_play_inconsistent(task):
    # Learning summary disagrees with the recorded Policy call count of one A seat.
    return _played(task, summaries=[summary(count + 1) for count in COUNTS])


def fake_play_drifted(task):
    # The second hanchan reports another worker binary than the plan bound.
    played = _played(task)
    if (task.seed, task.placement) != (SEEDS[0], 1):
        return played
    learning = {**ENVIRONMENT["learning"], "worker_sha256": "f" * 64}
    return PlayedHanchan(
        played.capture,
        {**ENVIRONMENT, "learning": learning},
        played.worker_pid,
        played.peak_rss_kib,
        policy_analysis=played.policy_analysis,
    )


NATIVE = {"native": {"wheel_sha256": "0" * 64}}
"""``local_environment_document`` の差し替え値（親processのpatchとspawn workerで同じ）。"""


def fake_play_bound(task):
    # Reports the environment the real spawn entry would: NATIVE + the rebound identity.
    played = _played(task)
    learning = binding.bind_learning(binding.parse_source(task.source)).identity
    return dataclasses.replace(played, environment={**NATIVE, "learning": learning})


def ledger_with(seeds):
    document = seed_registry.new_ledger()
    document["allocations"] = [
        seed_registry.build_allocation_record(
            owner_issue="lisbun/lisjong-arena#9999",
            protocol="test-protocol",
            seed_domain="lisjong-engine-project-standard-v1-hanchan-v1",
            purpose="test",
            population="test-population",
            split="FORMAL-EVAL",
            seeds=seeds,
            arena_revision="e" * 40,
            protocol_revision="test",
            provenance_reference="test",
            allocation_timestamp="2026-11-06T00:00:00Z",
        )
    ]
    return seed_registry.validate_ledger(document)
