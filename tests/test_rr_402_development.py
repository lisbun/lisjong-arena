"""#645 synthetic adapter and artifact checks. No game driver is called."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import _engine_aabb_call_value_shadow_fixtures as call_fx
import _engine_aabb_record_fixtures as record_fx
import _lisjong_engine_fixtures as adapter_fx
from lisjong_engine.action_descriptor import (
    ChiActionDescriptor,
    DiscardActionDescriptor,
    PassActionDescriptor,
)
from lisjong_engine.observation import ObservationDecisionKind
from lisjong_engine.round_evidence import (
    DiscardEvidence,
    MeldCalledEvidence,
    ResponseOutcome,
    RoundEndedEvidence,
    RoundEndKind,
)
from lisjong_engine.round_result import AbortiveDrawReason
from lisjong_engine.seat import Seat
from lisjong_engine.win_context import WinMethod

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import canonical_json_text, read_json_document
from lisjong_arena._execution_safety import ExecutionSafetyError
from lisjong_arena.heuristic_candidate_engine_aabb import (
    rr_402_development as evaluation,
)
from lisjong_arena.heuristic_candidate_engine_aabb import rr_402_worker as worker
from lisjong_arena.heuristic_candidate_engine_aabb.errors import KyokuRecordError
from lisjong_arena.heuristic_candidate_engine_aabb.executor import ExecutedHanchan
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    SeatAssignment,
    placement_roles,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    PROTOCOL_ID,
    SEED_DOMAIN,
)
from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.lisjong_engine.errors import SeatIdentityError
from lisjong_arena.lisjong_engine.policy_selector import PolicySeatSelector

REVISION = "a" * 40
AUTHORITY_COMMIT = "b" * 40
APPROVAL = "https://github.com/lisbun/lisjong-arena/issues/645#issuecomment-1"
ENVIRONMENT = {
    "provenance": {
        "execution_environment": "lisjong-engine",
        "lisjong_arena_revision": REVISION,
        "lisjong_revision": worker.LISJONG_REVISION,
        "lisjong_engine_revision": worker.ENGINE_REVISION,
    },
    "backend": "rust",
    "native_api": 3,
    "scoring_api": 1,
    "wheel": {"name": worker.WHEEL_FILE, "sha256": worker.WHEEL_SHA256},
}


def _tiles(spec):
    symbols = {
        "m": adapter_fx.manzu,
        "p": adapter_fx.pinzu,
        "s": adapter_fx.souzu,
        "z": adapter_fx.honor,
    }
    tiles = []
    ranks = []
    for symbol in spec:
        if symbol.isdigit():
            ranks.append(int(symbol))
        else:
            make = symbols[symbol]
            tiles.extend(make(rank) if rank else make(5, is_red=True) for rank in ranks)
            ranks.clear()
    return tuple(tiles)


def _reaction(hand="069m22456p78s555z"):
    called = adapter_fx.manzu(4)
    consumed = _tiles("06m")
    chi = ChiActionDescriptor(called, consumed, Seat.NORTH)
    pre = adapter_fx.observation(
        decision_kind=ObservationDecisionKind.DISCARD_REACTION,
        hand_tiles=_tiles(hand),
        drawn_tile=None,
        discards=adapter_fx.seat_discards(north=(adapter_fx.discard(called, 0),)),
        dora_indicators=_tiles("3z"),
    )
    return pre, (PassActionDescriptor(called, Seat.NORTH), chi)


def _post(pre, call):
    hand = list(pre.hand_tiles)
    for tile in call.consumed_tiles:
        hand.remove(call_fx.engine_tile(tile))
    after = replace(
        pre,
        decision_kind=ObservationDecisionKind.TURN,
        hand_tiles=tuple(hand),
        melds=adapter_fx.seat_melds(east=(call_fx.engine_meld(call),)),
        discards=adapter_fx.seat_discards(
            north=(
                adapter_fx.discard(
                    call_fx.engine_tile(call.called_tile), 0, called_by=Seat.EAST
                ),
            )
        ),
    )
    # Supply only the engine's legal descriptors. 7m, when present, is
    # deliberately absent from the immediate discard options (suji kuikae).
    options = tuple(
        DiscardActionDescriptor(tile, False)
        for tile in dict.fromkeys(hand)
        if tile not in _tiles("47m")
    )
    return after, options


def _require_candidates():
    if importlib.util.find_spec("lisjong.policies.yaku_tenpai_call_rr") is None:
        if os.environ.get("ARENA645_REQUIRE_CANDIDATES") == "1":
            raise AssertionError(
                "the focused CI lane requires the isolated lisjong pin"
            )
        raise unittest.SkipTest("requires #645's isolated lisjong revision")


def _ron_end(winner=Seat.SOUTH):
    return RoundEndedEvidence(
        kind=RoundEndKind.WIN,
        win_method=WinMethod.RON,
        winner_seats=(winner,),
        source_seat=Seat.NORTH,
    )


class NativeAdapterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _require_candidates()

    def setUp(self):
        self.pre, self.options = _reaction()
        self.context = build_decision(self.pre, self.options).context
        self.call = self.context.legal_actions[-1]
        self.observer = worker.YakuCallObserver()
        self.policy = worker._ObservedPolicy(
            worker.create_rr_policy("402"), self.observer
        )
        self.selector = PolicySeatSelector(Seat.EAST, self.policy)

    def test_real_policies_bridge_red_call_and_verified_applied_discard(self):
        rr = PolicySeatSelector(Seat.EAST, worker.create_rr_policy("rr"))
        self.assertIs(rr(self.pre, self.options), self.options[0])
        self.assertIs(self.selector(self.pre, self.options), self.options[1])
        after, options = _post(self.pre, self.call)
        selected = self.selector(after, options)
        self.assertTrue(any(selected is option for option in options))
        self.assertEqual(selected.tile, adapter_fx.manzu(9))
        evidence = (
            *call_fx.established(self.call, 0),
            DiscardEvidence(Seat.EAST, selected.tile, False, 1, False),
        )
        self.observer.complete(call_fx.completion(self.context, evidence))
        report = self.observer.rounds[0][0]
        self.assertEqual(report["resolution"], "ESTABLISHED")
        self.assertEqual(report["planned_discard"], report["post"]["discard"])
        self.assertGreaterEqual(report["post"]["unseen"], 2)
        self.assertNotIn("policy_input", str(report))
        self.assertEqual(self.observer.parent_passes, [1, 0, 0, 0])

    def test_two_successive_proposals_with_first_cancelled(self):
        self.assertIs(self.selector(self.pre, self.options), self.options[1])
        second = replace(
            self.pre,
            discards=adapter_fx.seat_discards(
                north=(
                    adapter_fx.discard(adapter_fx.manzu(4), 0),
                    adapter_fx.discard(adapter_fx.manzu(4), 1),
                )
            ),
        )
        self.assertIs(self.selector(second, self.options), self.options[1])
        competing = adapter_fx.pon_meld(adapter_fx.manzu(4), Seat.NORTH)
        evidence = (
            *call_fx.epoch(
                self.call,
                0,
                ResponseOutcome.CALL,
                MeldCalledEvidence(Seat.SOUTH, competing, 0),
            ),
            *call_fx.epoch(self.call, 1, ResponseOutcome.RON, _ron_end()),
        )
        self.observer.complete(call_fx.completion(self.context, evidence))
        self.assertEqual(
            [r["resolution"] for r in self.observer.rounds[0]],
            ["CANCELLED-PRIORITY-CALL", "CANCELLED-RON"],
        )

    def test_wrong_viewer_and_mismatching_applied_discard_are_rejected(self):
        with self.assertRaises(SeatIdentityError):
            PolicySeatSelector(Seat.SOUTH, self.policy)(self.pre, self.options)
        self.assertIs(self.selector(self.pre, self.options), self.options[1])
        after, options = _post(self.pre, self.call)
        self.selector(after, options)
        for extra in (
            (),
            (DiscardEvidence(Seat.EAST, adapter_fx.souzu(7), False, 1, False),),
        ):
            with self.subTest(extra=extra):
                evidence = (*call_fx.established(self.call, 0), *extra)
                with self.assertRaisesRegex(
                    ValueError, "differs from engine application"
                ):
                    self.observer.complete(call_fx.completion(self.context, evidence))

    def test_terminal_cancellation_must_match_round_end(self):
        self.selector(self.pre, self.options)
        for outcome, end in (
            (ResponseOutcome.NO_PUBLIC_RESPONSE, _ron_end()),
            (
                ResponseOutcome.RON,
                RoundEndedEvidence(kind=RoundEndKind.EXHAUSTIVE_DRAW),
            ),
            (ResponseOutcome.RON, replace(_ron_end(), source_seat=Seat.WEST)),
        ):
            with self.subTest(outcome=outcome, end=end):
                evidence = call_fx.epoch(self.call, 0, outcome, end)
                with self.assertRaisesRegex(ValueError, "cancellation"):
                    self.observer.complete(call_fx.completion(self.context, evidence))
        triple = RoundEndedEvidence(
            kind=RoundEndKind.ABORTIVE_DRAW,
            abortive_reason=AbortiveDrawReason.TRIPLE_RON,
        )
        self.observer.complete(
            call_fx.completion(
                self.context,
                call_fx.epoch(self.call, 0, ResponseOutcome.RON, triple),
            )
        )
        self.assertEqual(self.observer.rounds[0][0]["resolution"], "CANCELLED-RON")

    def test_established_call_requires_eligible_actual_legal_discard(self):
        self.assertIs(self.selector(self.pre, self.options), self.options[1])
        after, options = _post(self.pre, self.call)
        seventh = next(
            action for action in options if action.tile == adapter_fx.souzu(7)
        )
        self.assertIs(self.selector(after, (seventh,)), seventh)
        evidence = (
            *call_fx.established(self.call, 0),
            DiscardEvidence(Seat.EAST, seventh.tile, False, 1, False),
        )
        with self.assertRaisesRegex(
            ValueError, "no matching legal yaku-tenpai discard"
        ):
            self.observer.complete(call_fx.completion(self.context, evidence))

    def test_out_of_scope_reaction_and_turn_do_not_change_rr(self):
        rr = PolicySeatSelector(Seat.EAST, worker.create_rr_policy("rr"))
        blocked, options = _reaction("067m22456p78s555z")
        self.assertIs(rr(blocked, options), self.selector(blocked, options))
        for spec in ("123m22456p3478s13z", "12345m249p78s1234z"):
            hand = _tiles(spec)
            turn = adapter_fx.observation(
                hand_tiles=hand, drawn_tile=hand[-1], dora_indicators=_tiles("7z")
            )
            discards = tuple(
                DiscardActionDescriptor(tile, tile == hand[-1])
                for tile in dict.fromkeys(hand)
            )
            self.assertIs(rr(turn, discards), self.selector(turn, discards))

    def test_independent_403_candidate_and_rr_parameters(self):
        hand = _tiles("123m22456p3478s13z")
        turn = adapter_fx.observation(
            hand_tiles=hand, drawn_tile=hand[-1], dora_indicators=_tiles("7z")
        )
        options = tuple(
            DiscardActionDescriptor(tile, tile == hand[-1])
            for tile in dict.fromkeys(hand)
        )
        rr = worker.create_rr_policy("rr")
        candidate = worker.create_rr_policy("403")
        self.assertIsNot(candidate, worker.create_rr_policy("403"))
        self.assertEqual(candidate.parameters, rr.parameters)
        self.assertEqual(self.policy.policy.parameters, rr.parameters)
        self.assertEqual(
            PolicySeatSelector(Seat.EAST, rr)(turn, options).tile, adapter_fx.honor(1)
        )
        selected = PolicySeatSelector(Seat.EAST, candidate)(turn, options)
        self.assertEqual(selected.tile, adapter_fx.honor(3))
        self.assertTrue(selected.is_tsumogiri)
        late = replace(
            turn,
            discards=adapter_fx.seat_discards(
                east=tuple(
                    adapter_fx.discard(tile, index)
                    for index, tile in enumerate(_tiles("555666z"))
                )
            ),
        )
        self.assertIs(
            PolicySeatSelector(Seat.EAST, rr)(late, options),
            PolicySeatSelector(Seat.EAST, candidate)(late, options),
        )


class ArtifactTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "run.pending"
        self.with_call = False
        self._rehearsal_plan()

    def _rehearsal_plan(self):
        self.plan = evaluation.assemble_plan(
            mode="rehearsal",
            seeds=evaluation.REHEARSAL,
            binding=None,
            approval=APPROVAL,
            arena_revision=REVISION,
            environment=ENVIRONMENT,
            wheel=self.root / worker.WHEEL_FILE,
            output=self.output,
        )

    def _play_fixture(self, tasks, *, on_executed, **_):
        for task in tasks:
            original = record_fx.capture(task.seed, task.placement, record_fx.SCRIPT_Y)
            roles = placement_roles(task.placement)
            policies = self.plan["policies"]
            capture = replace(
                original,
                seats=tuple(SeatAssignment(role, policies[role]) for role in roles),
            )
            evidence = [[] for _ in capture.match.history]
            observations = {
                "seed": task.seed,
                "placement": task.placement,
                "windows": [0] * 4,
                "parent_passes": [0] * 4,
                "decisions": [
                    count if role == "A" else 0
                    for count, role in zip(
                        capture.policy_call_counts, roles, strict=True
                    )
                ],
                "rounds": evidence,
            }
            if (
                self.with_call
                and task.seed == self.plan["seeds"][0]
                and task.placement == 0
            ):
                observer = worker.YakuCallObserver()
                selector = PolicySeatSelector(
                    Seat.EAST,
                    worker._ObservedPolicy(
                        worker.create_rr_policy("402"),
                        observer,
                    ),
                )
                pre, options = _reaction()
                call = build_decision(pre, options).context.legal_actions[-1]
                self.assertIs(selector(pre, options), options[-1])
                cut = selector(*_post(pre, call))
                completion = record_fx.completion(
                    capture.match.history[0],
                    (
                        *call_fx.established(call, 0),
                        DiscardEvidence(Seat.EAST, cut.tile, False, 1, False),
                        _ron_end(winner=Seat.EAST),
                    ),
                )
                observer.complete(completion)
                evidence[0] = observer.rounds[0]
                observations["windows"] = observer.windows
                observations["parent_passes"] = observer.parent_passes
                capture = replace(
                    capture,
                    round_evidence=(completion, *capture.round_evidence[1:]),
                )
            on_executed(
                ExecutedHanchan(capture, 0.1, 512, policy_analysis=observations)
            )

    def _run(self, execute=None, ledger=None, verify_stage=None):
        plan_path = self.root / "plan.json"
        plan_path.write_text(canonical_json_text(self.plan), encoding="utf-8")

        def check_stage(path, receipt):
            self.assertFalse(self.output.exists())
            return evaluation._verify_separately(
                plan_path, self.plan["digest"], path, receipt
            )

        with (
            patch.object(evaluation, "require_clean_arena_head", return_value=REVISION),
            patch.object(evaluation, "environment_document", return_value=ENVIRONMENT),
        ):
            return evaluation.run(
                self.plan,
                self.output,
                ledger,
                execute=execute or self._play_fixture,
                verify_stage=verify_stage or check_stage,
            )

    def test_capture_to_readback_and_mechanism_with_all_placements(self):
        _require_candidates()
        self.with_call = True
        receipt = self._run()
        self.assertEqual(evaluation.verify(self.plan, self.output, receipt), receipt)
        report = read_json_document(self.output / "summary.json")
        self.assertEqual(report["hanchans"], 12)
        self.assertEqual(
            report["mechanism"]["applied_blocks"], [evaluation.REHEARSAL[0]]
        )
        self.assertEqual(
            report["mechanism"]["worker_confirmed_yaku_tenpai_after_applied_discard"], 1
        )
        self.assertNotIn("mean_pt", report)
        with self.assertRaises(ExecutionSafetyError):
            self._run()
        with self.assertRaisesRegex(ValueError, "receipt"):
            evaluation.verify(self.plan, self.output, "e" * 64)

    def test_observation_from_another_run_rejected_even_with_same_seeds(self):
        receipt = self._run()
        path = self.output / "observations.json"
        observed = read_json_document(path)
        observed["raw_manifest"] = "b" * 64
        path.write_text(canonical_json_text(observed), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "bind"):
            evaluation.verify(self.plan, self.output, receipt)

    def test_verified_public_meld_disagrees_with_modified_red_consumption(self):
        _require_candidates()
        self.with_call = True
        receipt = self._run()
        path = self.output / "observations.json"
        observed = read_json_document(path)
        proposal = observed["hanchans"][0]["rounds"][0][0]
        call = evaluation.decode_action(proposal["call"])
        red, other = call.consumed_tiles
        proposal["call"] = worker.encode_action(
            replace(call, consumed_tiles=(replace(red, is_red=False), other))
        )
        path.write_text(canonical_json_text(observed), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "public called meld"):
            evaluation.verify(self.plan, self.output, receipt)

    def test_incomplete_or_reordered_schedule_never_publishes(self):
        with self.assertRaisesRegex(KyokuRecordError, "missing hanchan"):
            self._run(lambda tasks, **kwargs: self._play_fixture(tasks[:-1], **kwargs))
        self.assertFalse(self.output.exists())
        with self.assertRaises(FileExistsError):
            self._run()
        self.output = self.root / "other.pending"
        self._rehearsal_plan()
        with self.assertRaisesRegex(KyokuRecordError, "order"):
            self._run(lambda tasks, **kwargs: self._play_fixture(tasks[::-1], **kwargs))
        self.assertFalse(self.output.exists())
        self.assertEqual(
            {path.name for path in self.root.iterdir()},
            {".run.pending.attempt.json", ".other.pending.attempt.json", "plan.json"},
        )

    def test_external_verify_failure_and_kill_leave_no_published_output(self):
        cases = ["mismatch", "killed"] if os.name == "posix" else ["mismatch"]
        for label in cases:
            with self.subTest(label=label):
                self.output = self.root / f"{label}.pending"
                self._rehearsal_plan()

                def fail_verifier(path, receipt):
                    self.assertFalse(self.output.exists())
                    summary = path / "summary.json"
                    self.assertTrue(summary.exists())
                    if label == "mismatch":
                        summary.write_text("{}", encoding="utf-8")
                        evaluation._verify_separately(
                            self.root / "plan.json", self.plan["digest"], path, receipt
                        )
                    else:
                        subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
                            ],
                            check=True,
                        )

                with self.assertRaises(subprocess.CalledProcessError) as error:
                    self._run(verify_stage=fail_verifier)
                self.assertEqual(
                    error.exception.returncode, -9 if label == "killed" else 1
                )
                self.assertFalse(self.output.exists())
                self.assertFalse(list(self.root.glob(f".{label}.pending-staging-*")))
                with self.assertRaises(FileExistsError):
                    self._run()

    def _measurement_plan(self, arena_revision=REVISION, state="RESERVED"):
        seeds = tuple(range(20_000, 20_024))
        allocation = seed_registry.build_allocation_record(
            owner_issue=evaluation.OWNER,
            protocol=PROTOCOL_ID,
            seed_domain=SEED_DOMAIN,
            purpose="synthetic fixture",
            population=evaluation.POPULATION,
            split=evaluation.SPLIT,
            seeds=seeds,
            arena_revision=arena_revision,
            protocol_revision="test",
            provenance_reference="test",
            allocation_timestamp="2026-12-16T00:00:00Z",
        )
        ledger = seed_registry.new_ledger()
        ledger["allocations"] = [allocation]
        if state != "RESERVED":
            ledger = seed_registry.transition_allocation(
                ledger,
                allocation["allocation_identity"],
                state=state,
            )
        ledger_path = self.root / "fixture-ledger.json"
        ledger_path.write_text(canonical_json_text(ledger), encoding="utf-8")
        self.plan = evaluation.assemble_plan(
            mode="measurement",
            seeds=seeds,
            approval=APPROVAL,
            binding=seed_registry.allocation_binding(
                ledger, allocation["allocation_identity"]
            ),
            arena_revision=REVISION,
            environment=ENVIRONMENT,
            wheel=self.root / worker.WHEEL_FILE,
            output=self.output,
            authority_commit=AUTHORITY_COMMIT,
        )
        return seeds, ledger_path

    def _authority_refs(self, *, authority=AUTHORITY_COMMIT):
        return f"{REVISION}\t{evaluation.MAIN_REF}\n{authority}\t{evaluation.AUTHORITY_REF}\n"

    def test_measurement_uses_all_blocks_and_verified_secondary_metrics(self):
        seeds, ledger_path = self._measurement_plan()
        with self.assertRaisesRegex(ValueError, "registry authority"):
            self._run()
        self.assertFalse(self.output.exists())
        with (
            patch.object(
                evaluation,
                "_git_output",
                side_effect=[
                    self._authority_refs(),
                    ledger_path.read_text(encoding="utf-8"),
                ],
            ) as git,
            patch.object(evaluation, "require_merged_arena_revision") as merged,
        ):
            receipt = self._run(ledger=ledger_path)
        merged.assert_called_once_with(REVISION, branch=REVISION)
        self.assertEqual(
            git.call_args_list[0].args,
            (
                "ls-remote",
                "--exit-code",
                evaluation.ARENA_REMOTE,
                evaluation.MAIN_REF,
                evaluation.AUTHORITY_REF,
            ),
        )
        self.assertEqual(evaluation.verify(self.plan, self.output, receipt), receipt)
        summary = read_json_document(self.output / "summary.json")
        self.assertEqual(summary["hanchans"], 144)
        self.assertEqual([block["seed"] for block in summary["blocks"]], list(seeds))
        self.assertIn("secondary_metrics", summary)
        self.assertEqual(summary["follow_up"], "HOLD-STANDALONE")

    def test_start_rejects_committed_or_wrong_revision(self):
        for revision, state, message in (
            (REVISION, "COMMITTED", "RESERVED"),
            ("c" * 40, "RESERVED", "Arena revision"),
        ):
            with self.subTest(revision=revision, state=state):
                _, ledger = self._measurement_plan(revision, state)
                with (
                    patch.object(evaluation, "_git_output") as git,
                    self.assertRaisesRegex(ValueError, message),
                ):
                    self._run(ledger=ledger)
                git.assert_not_called()
                self.assertFalse(self.output.exists())

    def test_start_rejects_stale_snapshot_forged_snapshot_and_unmerged_revision(self):
        _, ledger = self._measurement_plan()
        for refs, blob, merge_error, message in (
            (self._authority_refs(authority="e" * 40), "", None, "live tip"),
            (
                self._authority_refs(),
                canonical_json_text(seed_registry.new_ledger()),
                None,
                "authority commit",
            ),
            (self._authority_refs(), "", ExecutionSafetyError("unmerged"), "unmerged"),
        ):
            with (
                self.subTest(message=message),
                patch.object(evaluation, "_git_output", side_effect=[refs, blob]),
                patch.object(
                    evaluation, "require_merged_arena_revision", side_effect=merge_error
                ),
                self.assertRaisesRegex(ValueError, message),
            ):
                self._run(ledger=ledger)
        self.assertFalse(self.output.exists())
        self.assertFalse((self.root / ".run.pending.attempt.json").exists())

    def test_budget_cli_requires_accepted_rehearsal_and_same_receipt(self):
        receipt = self._run()
        args = [
            "budget",
            "--plan",
            str(self.root / "plan.json"),
            "--digest",
            self.plan["digest"],
            "--summary-digest",
            receipt,
            "--rehearsal-wall",
            "100",
            "--rehearsal-cpu",
            "70",
            "--spent-wall",
            "110",
            "--spent-cpu",
            "80",
        ]
        with self.assertRaises(SystemExit):
            evaluation.main([*args, "--output", str(self.output)])
        accepted = self.output.with_suffix("")
        self.output.rename(accepted)
        with patch("builtins.print") as report:
            evaluation.main([*args, "--output", str(accepted)])
        self.assertIn("WITHIN-BUDGET", report.call_args.args[0])


class BudgetTest(unittest.TestCase):
    def test_forecast_counts_measured_overhead_and_both_total_budgets(self):
        def budget(**overrides):
            measurements = {
                "rehearsal_wall": 680,
                "rehearsal_cpu": 615,
                "spent_wall": 850,
                "spent_cpu": 700,
            }
            return evaluation.measurement_budget(
                (300, 320), **(measurements | overrides)
            )

        self.assertEqual(
            budget(),
            {
                "overhead_allowance_seconds": 900,
                "forecast_seconds": 10500,
                "available_seconds": 12400,
                "status": "WITHIN-BUDGET",
            },
        )
        for inputs in (
            {"spent_wall": 4000},
            {"spent_cpu": 4000},
            {"rehearsal_wall": 900, "spent_wall": 900},
        ):
            with self.subTest(inputs=inputs):
                self.assertEqual(budget(**inputs)["status"], "NOT-STARTED-BUDGET")
        for inputs in (
            {"rehearsal_wall": 619},
            {"spent_cpu": 614},
            {"spent_wall": float("nan")},
        ):
            with (
                self.subTest(inputs=inputs),
                self.assertRaisesRegex(ValueError, "accounting"),
            ):
                budget(**inputs)
