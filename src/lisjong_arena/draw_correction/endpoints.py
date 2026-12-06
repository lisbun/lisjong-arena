"""通常ツモ補正の対象と入力契約。RR pointsは#591の対戦組合せに固定する。"""

from lisjong.draw_correction import v1_definition

from lisjong_arena.learning_candidate_engine_aabb.protocol import (
    PROTOCOL_ID as RANK_PROTOCOL_ID,
)

from .errors import DrawCorrectionPlanError
from .participants import KIND_CONSTRUCTOR, ParticipantSource, binding_from_source

RR_POINTS_PROTOCOL_ID = "arena-rr-champion-engine-aabb-draw-correction-points-v1"


def value_definition(protocol_id: str) -> dict:
    if protocol_id == RANK_PROTOCOL_ID:
        return v1_definition()
    if protocol_id == RR_POINTS_PROTOCOL_ID:
        return {
            "source": v1_definition(),
            "seat_unit": "negative_of_source_seat_correction",
            "contrast": "(candidate-incumbent)/12",
            "outcome": "engine_final_points_pt_per_seat",
        }
    raise DrawCorrectionPlanError(f"unknown draw-correction protocol: {protocol_id!r}")


def rr_points_participants() -> dict[str, dict]:
    from lisjong_arena.heuristic_candidate_engine_aabb.riichi_response_hanchan import (
        CANDIDATE_IDENTITY,
        INCUMBENT_IDENTITY,
    )
    from lisjong_arena.policy_catalog import POLICY_CATALOG

    return {
        role: binding_from_source(
            ParticipantSource(POLICY_CATALOG[identity].factory),
            policy_identity=identity,
            kind=KIND_CONSTRUCTOR,
        )
        for role, identity in (
            ("candidate", CANDIDATE_IDENTITY),
            ("incumbent", INCUMBENT_IDENTITY),
        )
    }


def require_endpoint_participants(protocol_id: str, bindings: dict) -> None:
    if protocol_id == RANK_PROTOCOL_ID:
        return
    if protocol_id != RR_POINTS_PROTOCOL_ID:
        raise DrawCorrectionPlanError(
            f"unknown draw-correction protocol: {protocol_id!r}"
        )
    if bindings != rr_points_participants():
        raise DrawCorrectionPlanError(
            "RR points requires the #591 participant bindings"
        )
