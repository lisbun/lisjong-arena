"""段階Cの2種類の対局（``own_games``・``stable_games``）で共通の、条件の固定と記録の読込。"""

import re
from collections.abc import Callable

from lisjong.policy_contract import Policy

from lisjong_arena._artifact_io import parse_json_text
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import canonical_line
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import require_hex

from .errors import TeacherStop

_RUN_ID = re.compile(r"[0-9a-f]{32}")


def same_value(one: object, other: object) -> bool:
    """入れ子の中の型まで同じか。``==`` では、0 と ``False`` と 0.0 が同じになる。"""
    return canonical_line(one) == canonical_line(other)


def parse_fixed(text: object, name: str) -> dict:
    """``canonical_line`` の文字列で固定した条件。"""
    if type(text) is not str or canonical_line(parse_json_text(text)) != text:
        raise ValueError(f"{name} must be the text of canonical_line")
    return parse_json_text(text)


def require_conditions(spec, engine_revision: str, other_identity: str) -> dict:
    """両方のspecに共通の項目を確かめ、環境の版の一覧を返す。"""
    if type(spec.seed) is not int or spec.seed < 0:
        raise ValueError("the seed must be a whole number")
    own = parse_fixed(spec.own, "own")
    if set(own) != {"configuration", "identity"} or not (
        type(own["identity"]) is str and own["identity"]
    ):
        raise ValueError("the own seat needs an identity and a configuration")
    if own["identity"] == other_identity:
        raise ValueError("both sides need different identities")
    require_hex(spec.arena_revision, 40, "arena_revision")
    require_hex(spec.plan_digest, 64, "plan_digest")
    environment = parse_fixed(spec.environment, "environment")
    provenance = environment["arena"]["provenance"]
    if provenance["lisjong_engine_revision"] != engine_revision:
        raise ValueError("the environment has another lisjong-engine revision")
    if provenance["lisjong_arena_revision"] != spec.arena_revision:
        raise ValueError("the environment has another Arena revision")
    return provenance


def require_run_id(run_id: str) -> None:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must be 32-hex")


class NewPolicies:
    """席ごと・半荘ごとの新しいPolicy。どれも、実行前に固定した ``own`` と同じ ``participant`` を持つ。"""

    def __init__(self, policy: Callable[[int], Policy], own: str) -> None:
        self._policy, self._own = policy, own
        self._given: list[Policy] = []
        self._playing: list[Policy] = []

    def start(self) -> None:
        """次の半荘を始める。"""
        self._playing = []

    def new(self, index: int) -> Policy:
        policy = self._policy(index)
        self._require_same(policy)
        if any(policy is other for other in self._given):
            raise TeacherStop("participant_mismatch", "a policy is used again")
        self._given.append(policy)
        self._playing.append(policy)
        return policy

    def require_unchanged(self) -> None:
        """この半荘のPolicyが、対局の間も変わっていないこと。"""
        for policy in self._playing:
            self._require_same(policy)

    def _require_same(self, policy: Policy) -> None:
        if canonical_line(policy.participant) != self._own:
            raise TeacherStop("participant_mismatch", "another own seat than the spec")


def read_document(
    data: bytes, schema: str, fields: frozenset, run_fields: frozenset
) -> dict:
    """形の合う記録。合わなければ ``ValueError``。"""
    text = data.decode("utf-8")
    document = parse_json_text(text)
    if type(document) is not dict or set(document) != fields:
        raise ValueError("not a record of a hanchan")
    if document["schema"] != schema or canonical_line(document) != text:
        raise ValueError("an unknown schema or another form")
    run = document["run"]
    if type(run) is not dict or set(run) != run_fields:
        raise ValueError("unknown values of the run")
    return document


__all__ = [
    "NewPolicies",
    "parse_fixed",
    "read_document",
    "require_conditions",
    "require_run_id",
    "same_value",
]
