"""Opt-in #645 observations. Only the engine applies the candidate's action."""

import os
import platform
import sys
from dataclasses import dataclass
from pathlib import Path

from lisjong.policy_contract import execute_policy, execute_policy_with_trace
from lisjong.policy_contract.action import (
    ChiAction,
    DiscardAction,
    PassAction,
    PonAction,
)
from lisjong_engine.round_evidence import (
    DiscardEvidence,
    MeldCalledEvidence,
    RoundEndedEvidence,
)
from lisjong_engine.round_result import AbortiveDrawReason
from lisjong_engine.win_context import WinMethod

from lisjong_arena.lisjong_engine.domain_conversion import (
    seat_from_engine_seat,
    tile_from_public_tile,
)
from lisjong_arena.policy_catalog import (
    create_placement_aware_speed_call_riichi_response_push1_wall24_fold1,
)
from lisjong_arena.single_round_artifact import (
    collect_execution_provenance,
    execution_provenance_to_dict,
)

from .call_value_shadow_worker import (
    CANCELLED_RON,
    CANCELLED_ROUND_END,
    ESTABLISHED,
    context_round_identity,
    encode_action,
    resolve_call,
    round_identity,
)
from .executor import HanchanTask, PlayedHanchan, _capture_task, current_peak_rss_kib
from .kyoku_record import ROLE_CANDIDATE

LISJONG_REVISION = "3c1acf9b3c41cd26028af59ea0d4fa3ff2f92067"
PARENT_REVISION = "35d51986f051a2c8481d9bba4ecf94fd9672ac0c"
ENGINE_REVISION = "91af75e3aa11520c3b0543719dc74bb4c517ee06"
WHEEL_FILE = "lisjong_native-0.1.0-cp314-cp314-manylinux_2_28_x86_64.whl"
WHEEL_SHA256 = "5e44a66bb46713ed11b9da37a2ce0fa5945352ca48a2cfe9bed6a3c31675a0c2"
WHEEL_BYTES = 301_067
POLICY_IDENTITIES = {
    "rr": "placement-aware-speed-call-riichi-response-v1.push-dora-1.push-wall-24.fold-dora-1",
    "402": "rr-yaku-tenpai-call-402",
    "403": "rr-isolated-yakuhai-403",
}
CALL_TYPES = (ChiAction, PonAction)


def create_rr_policy(selection: str):
    """These experimental choices are local to #645."""
    if selection == "rr":
        return create_placement_aware_speed_call_riichi_response_push1_wall24_fold1()
    if selection == "402":
        from lisjong.policies.yaku_tenpai_call_rr import YakuTenpaiCallRRPolicy

        return YakuTenpaiCallRRPolicy()
    if selection == "403":
        from lisjong.policies.isolated_yakuhai_rr import IsolatedYakuhaiRRPolicy

        return IsolatedYakuhaiRRPolicy()
    raise ValueError(f"unknown #645 policy selection: {selection!r}")


def environment_document(wheel: Path) -> dict:
    from lisjong.hand_evaluation.scoring import require_scoring_backend

    from lisjong_arena.shanten_backend_verification.backend import (
        compare_installed_native,
        file_sha256,
        probe_r5_native,
        require_shanten_backend,
    )

    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        raise ValueError("#645 requires local Linux x86_64")
    provenance = execution_provenance_to_dict(collect_execution_provenance())
    provenance["execution_environment"] = "lisjong-engine"
    if (
        provenance["lisjong_revision"] != LISJONG_REVISION
        or provenance["lisjong_engine_revision"] != ENGINE_REVISION
        or provenance["riichienv_version"] != "0.4.12"
    ):
        raise ValueError("#645 dependency revision mismatch")
    if (
        wheel.name != WHEEL_FILE
        or wheel.stat().st_size != WHEEL_BYTES
        or file_sha256(wheel) != WHEEL_SHA256
    ):
        raise ValueError("#645 requires the wheel from the fixed lisjong main CI run")
    backend = require_shanten_backend("rust", expected_revision=LISJONG_REVISION)
    compare_installed_native(wheel)
    require_scoring_backend()
    native = sys.modules["_lisjong_native"]
    if native.SCORING_API_VERSION != 1:
        raise ValueError("#645 scoring API mismatch")
    probe_r5_native()
    return {
        "provenance": provenance,
        "backend": "rust",
        "native_api": backend["native"]["api_version"],
        "scoring_api": native.SCORING_API_VERSION,
        "wheel": {"name": wheel.name, "sha256": WHEEL_SHA256, "bytes": WHEEL_BYTES},
    }


@dataclass
class _Intent:
    actor: int
    decision: int
    identity: dict
    order: int
    offer: object
    following: tuple | None = None


class YakuCallObserver:
    """Track sparse policy analysis and join it to public engine evidence."""

    def __init__(self) -> None:
        self.rounds: list[list[dict]] = []
        self.pending: list[_Intent] = []
        self.windows = [0] * 4
        self.parent_passes = [0] * 4
        self.decisions = [0] * 4

    def observe(self, context, trace, parent) -> None:
        from lisjong.policies.yaku_tenpai_call_rr import YakuTenpaiAnalysis

        actor = int(context.input.self_seat)
        self.decisions[actor] += 1
        selected = trace.selected_action
        analysis = (
            trace.analysis if isinstance(trace.analysis, YakuTenpaiAnalysis) else None
        )
        waiting = next(
            (
                intent
                for intent in reversed(self.pending)
                if intent.actor == actor and intent.following is None
            ),
            None,
        )
        if waiting is not None:
            waiting.following = (
                context,
                selected,
                analysis if isinstance(selected, DiscardAction) else None,
            )
        if any(isinstance(action, CALL_TYPES) for action in context.legal_actions):
            self.windows[actor] += 1
            reference = execute_policy(parent, context)
            self.parent_passes[actor] += isinstance(reference, PassAction)
            if analysis is None:
                if selected != reference:
                    raise ValueError("#402 differs from RR without a call analysis")
                return
            if not isinstance(reference, PassAction) or not isinstance(
                selected, CALL_TYPES
            ):
                raise ValueError("#402 call analysis did not change RR Pass to Chi/Pon")
            if analysis.call != selected or analysis.selected_action != selected:
                raise ValueError("#402 call analysis differs from its legal selection")
            river = context.input.players[selected.target].discards
            if (
                not river
                or river[-1].tile != selected.called_tile
                or river[-1].called_by is not None
            ):
                raise ValueError(
                    "#402 proposal does not identify an available source discard"
                )
            self.pending.append(
                _Intent(
                    actor,
                    self.decisions[actor],
                    context_round_identity(context.input),
                    river[-1].order,
                    analysis,
                )
            )
        elif analysis is not None and (
            waiting is None or not isinstance(selected, DiscardAction)
        ):
            raise ValueError("#402 post-call analysis has no corresponding proposal")

    def complete(self, completion) -> None:
        projections = {
            int(seat_from_engine_seat(item.viewer_seat)): item.evidence
            for item in completion.projections
        }
        identity = round_identity(completion)
        rows = []
        for intent in self.pending:
            if intent.identity != identity:
                raise ValueError("#402 proposal was carried across rounds")
            evidence = projections[intent.actor]
            offer = intent.offer
            status, meld = resolve_call(offer.call, intent.order, evidence)
            if status in (CANCELLED_RON, CANCELLED_ROUND_END):
                self._require_terminal_reason(intent, status, evidence)
            post = None
            if status == ESTABLISHED:
                post = self._applied_discard(intent, meld, evidence)
            elif intent.following is not None and intent.following[2] is not None:
                raise ValueError(
                    "#402 post-call analysis followed an unestablished proposal"
                )
            rows.append(
                {
                    "actor": intent.actor,
                    "source_order": intent.order,
                    "decision": intent.decision,
                    "call": encode_action(offer.call),
                    "planned_discard": encode_action(offer.discard),
                    "proposal_analysis": {
                        "unseen": offer.unseen,
                        "minimum_ron": offer.minimum_ron,
                    },
                    "resolution": status,
                    "post": post,
                }
            )
        self.pending.clear()
        self.rounds.append(rows)

    @staticmethod
    def _require_terminal_reason(intent: _Intent, status: str, evidence) -> None:
        terminal = evidence[-1]
        if not isinstance(terminal, RoundEndedEvidence) or any(
            isinstance(item, DiscardEvidence) and item.order > intent.order
            for item in evidence
        ):
            raise ValueError("#402 terminal cancellation lacks the matching round end")
        if terminal.win_method is WinMethod.RON and (
            seat_from_engine_seat(terminal.source_seat) != intent.offer.call.target
        ):
            raise ValueError("#402 ron cancellation has a different source")
        ron = (
            terminal.win_method is WinMethod.RON
            or terminal.abortive_reason is AbortiveDrawReason.TRIPLE_RON
        )
        if ron != (status == CANCELLED_RON) or terminal.win_method is WinMethod.TSUMO:
            raise ValueError("#402 cancellation reason conflicts with the round end")

    @staticmethod
    def _applied_discard(intent: _Intent, meld, evidence) -> dict:
        if intent.following is None:
            raise ValueError("#402 established call has no following decision")
        context, selected, analysis = intent.following
        state = context.input
        if (
            context_round_identity(state) != intent.identity
            or state.own_hand.drawn_tile is not None
            or state.players[intent.actor].melds != (meld,)
            or not isinstance(selected, DiscardAction)
            or selected.tsumogiri
            or selected not in context.legal_actions
            or analysis is None
            or analysis.call != intent.offer.call
            or analysis.selected_action != selected
            or analysis.discard != selected
        ):
            raise ValueError(
                "#402 established call has no matching legal yaku-tenpai discard"
            )
        positions = [
            index
            for index, item in enumerate(evidence)
            if isinstance(item, MeldCalledEvidence)
            and item.called_discard_order == intent.order
        ]
        if len(positions) != 1:
            raise ValueError(
                "#402 established call is ambiguous in the public evidence"
            )
        applied = next(
            (
                item
                for item in evidence[positions[0] + 1 :]
                if isinstance(item, DiscardEvidence)
            ),
            None,
        )
        if (
            applied is None
            or int(seat_from_engine_seat(applied.seat)) != intent.actor
            or tile_from_public_tile(applied.tile) != selected.tile
            or applied.is_tsumogiri != selected.tsumogiri
            or applied.is_riichi_declaration
            or applied.order != intent.order + 1
        ):
            raise ValueError(
                "#402 direct discard selection differs from engine application"
            )
        if selected == intent.offer.discard and (
            analysis.unseen != intent.offer.unseen
            or analysis.minimum_ron != intent.offer.minimum_ron
        ):
            raise ValueError("#402 analysis changed for the same call/discard")
        return {
            "discard": encode_action(selected),
            "discard_order": applied.order,
            "unseen": analysis.unseen,
            "minimum_ron": analysis.minimum_ron,
        }


class _ObservedPolicy:
    def __init__(self, policy, observer: YakuCallObserver) -> None:
        self.policy = policy
        self.parent = create_rr_policy("rr")
        self.observer = observer
        self.trace = None

    def on_decision(self, trace) -> None:
        self.trace = trace

    def choose_action(self, context):
        action = execute_policy_with_trace(self.policy, context, self)
        self.observer.observe(context, self.trace, self.parent)
        self.trace = None
        return action


def play_402(task: HanchanTask) -> PlayedHanchan:
    environment = environment_document(Path(task.wheel_path))
    if (task.candidate, task.incumbent) != ({"selection": "402"}, {"selection": "rr"}):
        raise ValueError("#645 only runs the #402 versus RR contrast")
    observer = YakuCallObserver()

    def wrap(_seat, role, policy):
        return _ObservedPolicy(policy, observer) if role == ROLE_CANDIDATE else policy

    capture = _capture_task(
        task,
        (
            (POLICY_IDENTITIES["402"], lambda: create_rr_policy("402")),
            (POLICY_IDENTITIES["rr"], lambda: create_rr_policy("rr")),
        ),
        wrap_policy=wrap,
        on_round_complete=observer.complete,
    )
    if observer.pending or len(observer.rounds) != len(capture.match.history):
        raise ValueError("#402 observation did not cover every completed round")
    return PlayedHanchan(
        capture,
        environment,
        os.getpid(),
        current_peak_rss_kib(),
        policy_analysis={
            "seed": task.seed,
            "placement": task.placement,
            "windows": observer.windows,
            "parent_passes": observer.parent_passes,
            "decisions": observer.decisions,
            "rounds": observer.rounds,
        },
    )
