"""#642 Learning #29（S3）の一人麻雀比較（M2・M0・E・HS）の束縛・判定・実行。

局の進行・採点・記録そのものは#637の試験が覆う。ここではv2だけが持つ値と経路を確かめる。
CIでは合成牌山と偽の腕だけを使う（実Learning・実worker・実モデル・HSの実体は合成リハーサル）。
"""

import itertools
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from statistics import NormalDist
from unittest import mock

import _learning_discard_development_fixtures as discard_fx
import _learning_one_player_fixtures as v1
import _learning_one_player_v2_fixtures as fx

from lisjong_arena import seed_registry
from lisjong_arena.learning_discard_development.binding import (
    INTERFACES,
    ONE_PLAYER_V1,
    ONE_PLAYER_V2,
    LearningBindingError,
)
from lisjong_arena.learning_one_player_development import runner as v1_runner
from lisjong_arena.learning_one_player_development.environment import OnePlayerStop
from lisjong_arena.learning_one_player_v2 import (
    __main__,
    allocation,
    binding,
    metrics,
    runner,
)
from lisjong_arena.measurement_allocation_guard import AllocationGuardError


class JudgementTests(unittest.TestCase):
    def test_the_interval_is_two_sided_97_5_percent(self):
        self.assertAlmostEqual(
            metrics.JUDGED_Z, NormalDist().inv_cdf(1 - 0.05 / 4), places=12
        )
        low, high = metrics.judged_interval({"mean_delta": 10.0, "standard_error": 2.0})
        self.assertAlmostEqual(low, 10 - 2 * metrics.JUDGED_Z)
        self.assertAlmostEqual(high, 10 + 2 * metrics.JUDGED_Z)

    def test_every_row_and_equality_of_the_judgement_table(self):
        # (収入の区間, R10の区間) -> 順1・順2・順3・順4
        cases = [
            (((0.1, 500.0), (-0.0299, 0.1)), "better"),  # 価値経路
            (((-249.9, 500.0), (0.0001, 0.1)), "better"),  # 速度経路
            (((0.1, 500.0), (-0.03, 0.1)), "inconclusive"),
            (((0.0, 500.0), (-0.0299, 0.1)), "no_gain"),
            (((-250.0, 500.0), (0.0001, 0.1)), "inconclusive"),
            (((-249.9, 500.0), (0.0, 0.1)), "no_gain"),
            (((-900.0, -250.1), (-0.0299, 0.1)), "worse"),
            (((-900.0, -250.0), (-0.0299, 0.1)), "inconclusive"),
            (((-249.9, 10.0), (-0.2, -0.0301)), "worse"),
            (((-249.9, 10.0), (-0.2, -0.03)), "inconclusive"),
            (((0.1, 500.0), (-0.2, -0.0301)), "worse"),  # 収入が上でも速度が大きく劣る
            (((-249.9, -0.1), (-0.0299, -0.001)), "no_gain"),  # 余裕の内側の劣後
        ]
        names = {
            "M2-M0": {"better": "m2_gain", "worse": "m2_worse"},
            "M2-HS": {"better": "exceeds_parent", "worse": "below_parent"},
        }
        for pair, (args, expected) in itertools.product(names, cases):
            label = {
                **names[pair],
                "no_gain": "no_demonstrated_gain",
                "inconclusive": "inconclusive",
            }[expected]
            with self.subTest(pair=pair, args=args):
                self.assertEqual(metrics.classify(pair, *args), label)

    def test_reversal_needs_no_gain_and_an_upper_bound_below_zero(self):
        wide = (-1.0, 1.0)
        self.assertTrue(metrics.is_reversal("inconclusive", (-9.0, -0.1), wide))
        self.assertTrue(metrics.is_reversal("m2_worse", wide, (-0.2, -0.001)))
        self.assertFalse(metrics.is_reversal("inconclusive", (-9.0, 0.0), (-0.2, 0.0)))
        # 速度経路の改善と収入のわずかな劣後：m2_gainなら逆転に数えない
        self.assertFalse(metrics.is_reversal("m2_gain", (-200.0, -1.0), (0.01, 0.1)))

    def test_the_selection_table(self):
        parents = (
            "exceeds_parent",
            "below_parent",
            "no_demonstrated_gain",
            "inconclusive",
        )
        mains = (
            ("m2_gain", False),
            ("m2_worse", True),
            ("no_demonstrated_gain", False),
            ("no_demonstrated_gain", True),
            ("inconclusive", False),
            ("inconclusive", True),
        )
        seen = set()
        for parent, (main, reversal) in itertools.product(parents, mains):
            if parent == "exceeds_parent":
                expected = (
                    "select_m2"
                    if main == "m2_gain"
                    else "user_decision_m0_reversal"
                    if reversal
                    else "select_m2_without_claim_over_m0"
                )
            elif parent == "below_parent":
                expected = "not_selected_below_parent"
            elif main == "m2_gain":
                expected = "not_confirmed_m2_research_candidate"
            else:
                expected = "not_confirmed"
            with self.subTest(parent=parent, main=main, reversal=reversal):
                self.assertEqual(metrics.selection(parent, main, reversal), expected)
            seen.add(expected)
        self.assertEqual(seen, set(metrics.SELECTIONS))
        for impossible in (
            ("exceeds_parent", "m2_gain", True),
            ("exceeds_parent", "m2_worse", False),
            ("m2_gain", "m2_gain", False),
            ("exceeds_parent", "below_parent", True),
        ):
            with self.assertRaises(metrics.MetricsError):
                metrics.selection(*impossible)

    def test_the_637_reference_branch_never_uses_c2_minus_c0(self):
        cases = {
            ("value_superior", "speed_noninferior"): "value_without_speed_loss",
            ("value_noninferior", "speed_noninferior"): "comparable_to_reference",
            (
                "value_deficit_within_margin",
                "speed_noninferior",
            ): "small_value_deficit",
            ("value_deficit_beyond_margin", "speed_noninferior"): "below_reference",
            ("value_superior", "speed_deficit_beyond_margin"): "below_reference",
            ("value_superior", "speed_inconclusive"): "inconclusive",
            ("value_inconclusive", "speed_noninferior"): "inconclusive",
        }
        for args, expected in cases.items():
            self.assertEqual(metrics.reference_branch(*args), expected, args)


def record(points=0, r10_draw=None):
    win = None
    if points:
        win = {
            "double_riichi": False,
            "draw": 5,
            "ippatsu": False,
            "points": points,
            "riichi": False,
            "tenhou": False,
            "ura": 0,
        }
    return {
        "accepted": False,
        "actions": ["d0"],
        "declaration": None,
        "decisions": 1,
        "draws": 5 if points else 18,
        "first_riichi_legal": r10_draw,
        "first_tenpai_after_discard": None,
        "first_tenpai_discard": r10_draw,
        "first_tsumo_legal": None,
        "riichi_legal_tsumo_chosen": 0,
        "win": win,
    }


def summarize(values, count=40):
    starts = [
        {
            "arms": {arm: record(*values[arm][i % 2]) for arm in binding.ARMS},
            "dealt_engine_tenpai": False,
            "dealt_shanten": i % 7,
            "index": i,
            "repeated": False,
            "seed": None,
        }
        for i in range(count)
    ]
    analyses = []
    for _ in starts:
        row = {}
        for arm in binding.ARMS:
            summary = fx.StubSummary(arm)
            summary.on_decision(None)
            row[arm] = summary.document()
        analyses.append(row)
    return metrics.summarize(starts, analyses)


class SummaryTests(unittest.TestCase):
    def test_all_six_pairs_and_both_judgements_from_the_records(self):
        result = summarize(
            {
                "M2": [(8000, 3), (4000, 5)],
                "M0": [(4000, 3), (4000, 5)],
                "E": [(0, 3), (0, 5)],
                "HS": [(0, 12), (0, 5)],
            }
        )
        self.assertEqual(
            set(result["pairs"]), {"M2-M0", "M2-HS", "M2-E", "M0-HS", "M0-E", "HS-E"}
        )
        self.assertEqual(result["pairs"]["M2-M0"]["income"]["mean_delta"], 2000.0)
        self.assertEqual(
            result["pairs"]["M2-HS"]["r10_discordant"],
            {"left_only": 20, "right_only": 0},
        )
        judged = result["judgement"]["comparisons"]
        self.assertEqual(judged["M2-M0"]["classification"], "m2_gain")
        self.assertEqual(
            judged["M2-M0"]["positive_paths"], {"speed": False, "value": True}
        )
        self.assertEqual(judged["M2-HS"]["classification"], "exceeds_parent")
        self.assertEqual(result["judgement"]["selection"], "select_m2")
        # 判定は97.5%、pairsは95%の区間
        pair = result["pairs"]["M2-M0"]["income"]
        self.assertLess(
            judged["M2-M0"]["income_interval"][0],
            pair["interval_lower"],
        )
        self.assertEqual(result["reference_637"]["branch"], "value_without_speed_loss")

    def test_a_m0_reversal_is_left_to_the_user(self):
        result = summarize(
            {
                "M2": [(4000, 3), (4000, 5)],
                "M0": [(4100, 3), (4100, 5)],
                "E": [(0, 3), (0, 5)],
                "HS": [(0, 3), (0, 5)],
            }
        )["judgement"]
        self.assertEqual(
            result["comparisons"]["M2-M0"]["classification"], "no_demonstrated_gain"
        )
        self.assertTrue(result["m0_reversal"])
        self.assertEqual(result["selection"], "user_decision_m0_reversal")

    def test_identical_arms_claim_nothing(self):
        same = [(0, 3), (0, None)]
        result = summarize(dict.fromkeys(binding.ARMS, same))
        judged = result["judgement"]
        self.assertEqual(
            {c["classification"] for c in judged["comparisons"].values()},
            {"no_demonstrated_gain"},
        )
        self.assertFalse(judged["m0_reversal"])
        self.assertEqual(judged["selection"], "not_confirmed")
        with self.assertRaises(metrics.MetricsError):
            metrics.summarize([], [])


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.forget()
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.forget)

    def forget(self):
        for name in [n for n in sys.modules if n.split(".")[0] == "adapters"]:
            del sys.modules[name]

    def checkout(self, *, version=ONE_PLAYER_V2.version, arms=binding.ARMS, m0=b"m0"):
        root = self.tmp / "learning"
        (root / "adapters").mkdir(parents=True)
        (root / "adapters" / "host_one_player_v2.py").write_text(
            f"INTERFACE_VERSION = {version!r}\n"
            f"SUMMARY_SCHEMA = {ONE_PLAYER_V2.summary_schema!r}\n"
            f"ARMS = {arms!r}\n"
        )
        (root / ".gitignore").write_text("**/__pycache__/\n*.pyc\n")
        discard_fx.git(root, "init", "-q")
        discard_fx.git(root, "add", "-A")
        discard_fx.git(root, "commit", "-q", "-m", "fake learning")
        files = {"worker": b"worker", "m2_model": b"m2", "m0_model": m0}
        files |= {"m2_result": b"r2", "m0_result": b"r0"}
        for name, data in files.items():
            (self.tmp / name).write_bytes(data)
        source = binding.OnePlayerSource(
            root=str(root),
            commit=discard_fx.git(root, "rev-parse", "HEAD"),
            **{name: str(self.tmp / name) for name in files},
        )
        expected = {
            "adapters_tree": discard_fx.git(root, "rev-parse", "HEAD:adapters"),
            "commit": source.commit,
            "interface": ONE_PLAYER_V2.version,
            "summary_schema": ONE_PLAYER_V2.summary_schema,
            **{f"{name}_sha256": fx.sha256(data) for name, data in files.items()},
        }
        return source, expected

    def test_binds_the_exact_identity_through_the_allowlist(self):
        self.assertEqual(INTERFACES[1:], (ONE_PLAYER_V1, ONE_PLAYER_V2))
        source, expected = self.checkout()
        self.assertEqual(set(expected), set(binding.PRODUCTION_IDENTITY))
        bound = binding.bind_one_player(source, expected)
        self.assertEqual(bound.models, {"M2": b"m2", "M0": b"m0"})
        self.assertEqual(bound.host.__name__, "adapters.host_one_player_v2")

    def test_any_identity_drift_is_rejected(self):
        source, expected = self.checkout()
        for key in expected:
            with self.subTest(key=key):
                self.forget()
                with self.assertRaisesRegex(LearningBindingError, key):
                    binding.bind_one_player(source, {**expected, key: "0" * 40})

    def test_swapped_or_identical_models_are_rejected(self):
        source, expected = self.checkout()
        swapped = binding.parse_source(
            {
                **source.to_document(),
                "m2_model": source.m0_model,
                "m0_model": source.m2_model,
            }
        )
        with self.assertRaisesRegex(LearningBindingError, "m0_model.*m2_model"):
            binding.bind_one_player(swapped, expected)
        shutil.rmtree(self.tmp / "learning", ignore_errors=True)

    def test_the_same_model_file_for_both_arms_is_rejected(self):
        source, expected = self.checkout(m0=b"m2")
        with self.assertRaisesRegex(LearningBindingError, "same model"):
            binding.bind_one_player(source, expected)

    def test_other_interfaces_or_arms_are_rejected(self):
        source, expected = self.checkout(arms=("M2", "M0", "HS", "E"))
        with self.assertRaisesRegex(LearningBindingError, "different arms"):
            binding.bind_one_player(source, expected)

    def test_the_v1_interface_version_is_rejected(self):
        source, expected = self.checkout(version=ONE_PLAYER_V1.version)
        with self.assertRaisesRegex(LearningBindingError, "version"):
            binding.bind_one_player(source, expected)

    def test_installed_revisions_must_match_the_protocol(self):
        good = fx.FAKE_ENVIRONMENT
        binding.require_revisions(good)
        for broken in (
            {"provenance": {**good["provenance"], "lisjong_revision": "0" * 40}},
            {"provenance": {**good["provenance"], "lisjong_engine_revision": "0" * 40}},
            {"native": {"source_revision": "0" * 40}},
            {"shanten_backend": {**good["shanten_backend"], "backend": "python"}},
        ):
            with self.subTest(broken=broken):
                with self.assertRaisesRegex(LearningBindingError, "differs"):
                    binding.require_revisions({**good, **broken})

    def test_only_model_arms_receive_their_own_model(self):
        calls = {}
        bound = fx.bound(create_arm=lambda arm, **kwargs: calls.update({arm: kwargs}))
        for arm in binding.ARMS:
            binding.create_arm(bound, arm, 5.0)
        self.assertEqual((calls["E"], calls["HS"]), ({}, {}))
        for arm in binding.MODEL_ARMS:
            self.assertEqual(calls[arm]["model"], fx.FAKE_MODELS[arm])
            self.assertEqual(
                calls[arm]["expected_sha256"], fx.sha256(fx.FAKE_MODELS[arm])
            )

    def test_source_documents_fail_closed(self):
        good = fx.FAKE_SOURCE
        self.assertEqual(binding.parse_source(good).to_document(), good)
        for broken in (
            {**good, "root": "relative"},
            {**good, "commit": "abc"},
            {**good, "extra": 1},
            {**good, "m2_result": 3},
            {k: v for k, v in good.items() if k != "m0_model"},
        ):
            with self.assertRaises(LearningBindingError):
                binding.parse_source(broken)


class AllocationTests(unittest.TestCase):
    def ledger(self, tmp, **overrides):
        fields = {
            "owner_issue": allocation.OWNER_ISSUE,
            "protocol": allocation.PROTOCOL,
            "seed_domain": allocation.SEED_DOMAIN,
            "purpose": "test",
            "population": allocation.POPULATION,
            "split": allocation.SPLIT,
            "seeds": allocation.SEEDS,
            "arena_revision": "a" * 40,
            "protocol_revision": "a" * 40,
            "provenance_reference": allocation.PROVENANCE_REFERENCE,
            "allocation_timestamp": "2026-12-14T00:00:00Z",
            **overrides,
        }
        document = seed_registry.new_ledger()
        document["allocations"] = [seed_registry.build_allocation_record(**fields)]
        path = Path(tmp) / f"ledger-{len(list(Path(tmp).iterdir()))}.json"
        seed_registry.write_ledger(path, seed_registry.validate_ledger(document))
        return path, document["allocations"][0]["allocation_identity"]

    def test_only_the_fixed_reserved_population_authorizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, identity = self.ledger(tmp)
            bound = allocation.authorize(path, identity, "a" * 40)
            self.assertEqual(bound["state"], seed_registry.RESERVED)
            allocation.require_still_reserved(path, bound, "a" * 40)
            with self.assertRaises(AllocationGuardError):
                allocation.require_still_reserved(
                    path, {**bound, "population": "other"}, "a" * 40
                )
            for overrides, revision in (
                ({"protocol_revision": "b" * 40}, "a" * 40),
                ({}, "b" * 40),
                ({"state": seed_registry.COMMITTED}, "a" * 40),
                ({"provenance_reference": "other"}, "a" * 40),
                ({"owner_issue": "lisbun/lisjong-arena#637"}, "a" * 40),
                ({"seeds": allocation.SEEDS[:-1] + (652_000,)}, "a" * 40),
            ):
                with self.subTest(overrides=sorted(overrides), revision=revision):
                    other, other_identity = self.ledger(tmp, **overrides)
                    with self.assertRaises(AllocationGuardError):
                        allocation.authorize(other, other_identity, revision)

    def test_the_proposed_range_is_new_and_ordered(self):
        self.assertEqual(len(allocation.SEEDS), 10_000)
        self.assertEqual(list(allocation.SEEDS), sorted(set(allocation.SEEDS)))
        self.assertIn(range(637_000, 642_000), allocation.USED_RANGES)
        allocation.guard.check_population(allocation.preset())
        self.assertEqual(allocation.collisions(seed_registry.DEFAULT_LEDGER_PATH), [])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_plan(self, name="out", count=3, play=fx.fake_play):
        return runner.run_plan(
            fx.rehearsal_plan(count=count), self.tmp / name, play=play
        )

    def test_run_publishes_once_and_verify_rederives(self):
        result, reason = self.run_plan(count=4)
        self.assertIsNone(reason)
        self.assertEqual(result["arm_starts"], 4 * 4 + 2 * 4)
        self.assertEqual(
            result["determinism"], {"arms": ["E", "HS"], "identical_repeats": 4}
        )
        self.assertEqual(runner.verify_output(self.tmp / "out"), result)
        starts = (self.tmp / "out" / "starts.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(s)["index"] for s in starts], [0, 1, 2, 3])
        self.assertEqual(set(json.loads(starts[0])["arms"]), set(binding.ARMS))
        with self.assertRaises(FileExistsError):
            self.run_plan(count=4)

    def test_the_extrapolation_covers_the_repeats_and_the_parallel_efficiency(self):
        self.run_plan(count=4)
        seen = json.loads((self.tmp / "out" / "observations.json").read_text())
        means = {arm: d["mean"] for arm, d in seen["arm_seconds"].items()}
        self.assertEqual(seen["arm_seconds"]["HS"]["count"], 8)
        self.assertEqual(seen["arm_seconds"]["M2"]["count"], 4)
        full = 10_000 * (means["M2"] + means["M0"]) + 10_050 * (
            means["E"] + means["HS"]
        )
        self.assertEqual(seen["extrapolation"]["arm_starts"], 40_100)
        self.assertAlmostEqual(seen["extrapolation"]["busy_seconds"], full, places=3)
        self.assertAlmostEqual(
            seen["extrapolation"]["wall_seconds_at_workers"],
            full * seen["run_wall_seconds"] / seen["start_seconds"]["total"],
            places=3,
        )

    def test_the_v1_verifier_and_plan_do_not_accept_v2_outputs(self):
        self.run_plan()
        with self.assertRaises(v1_runner.OnePlayerRunError):
            v1_runner.verify_output(self.tmp / "out")
        with self.assertRaisesRegex(runner.OnePlayerRunError, "schema"):
            runner.parse_plan(v1.rehearsal_plan())

    def test_verify_rejects_tampered_missing_or_extra_files(self):
        self.run_plan()
        self.run_plan("other", count=4)

        def replace(old, new):
            def edit(path):
                text = path.read_text()
                self.assertIn(old, text)
                path.write_text(text.replace(old, new, 1))

            return edit

        def reorder(path):
            lines = path.read_text().splitlines()
            path.write_text("\n".join([lines[1], lines[0], lines[2]]) + "\n")

        def from_another_run(path):
            shutil.copy(self.tmp / "other" / path.name, path)

        edits = (
            ("result.json", replace('"starts": 3', '"starts": 4')),
            ("result.json", replace('"not_confirmed', '"select_m2')),
            ("starts.jsonl", replace('"draws":18', '"draws":17')),
            ("starts.jsonl", replace('"HS":', '"XX":')),
            ("starts.jsonl", reorder),
            ("starts.jsonl", from_another_run),
            ("analysis.jsonl", replace('"late_turn":', '"x":0,"late_turn":1')),
            ("plan.json", replace('"count": 3', '"count": 2')),
            ("plan.json", from_another_run),
            ("observations.json", from_another_run),
            ("observations.json", lambda path: path.unlink()),
            ("extra.json", lambda path: path.write_text("{}")),
        )
        for number, (name, edit) in enumerate(edits):
            with self.subTest(number=number, name=name):
                copy = self.tmp / f"copy-{number}"
                shutil.copytree(self.tmp / "out", copy)
                edit(copy / name)
                with self.assertRaises((runner.OnePlayerRunError, ValueError)):
                    runner.verify_output(copy)

    def test_a_failure_or_drift_stops_without_a_result(self):
        for play, expected in (
            (fx.fake_play_failure, "synthetic start failure"),
            (fx.fake_play_drifted, "environment differs"),
        ):
            with self.subTest(expected=expected):
                name = expected.replace(" ", "-")
                result, reason = self.run_plan(name, count=5, play=play)
                self.assertIsNone(result)
                self.assertIn(expected, reason)
                files = {p.name for p in (self.tmp / name).iterdir()}
                self.assertNotIn("result.json", files)
                self.assertIn("stopped.json", files)
                with self.assertRaisesRegex(runner.OnePlayerRunError, "stopped"):
                    runner.verify_output(self.tmp / name)

    def test_limits_stop_without_a_result(self):
        for limits, expected in (
            ({"records_bytes": 1500}, "records exceeded"),
            ({"output_bytes": 4000}, "output exceeded"),
            ({"result_bytes": 100}, "result.json exceeded"),
            ({"rss_kib": 1}, "RSS"),
            ({"wall_seconds": 0}, "wall time"),
            ({"start_timeout_seconds": 0}, "start timeout"),
        ):
            with self.subTest(limits=limits), mock.patch.dict(runner.LIMITS, limits):
                name = next(iter(limits))
                if name == "rss_kib" and runner.current_peak_rss_kib() is None:
                    self.skipTest("no RSS reading on this platform")
                result, reason = self.run_plan(name)
                self.assertIsNone(result)
                self.assertIn(expected, reason)
                self.assertFalse((self.tmp / name / "result.json").exists())

    def test_a_non_deterministic_e_or_hs_repeat_stops(self):
        for target in runner.REPEAT_ARMS:
            calls = []

            def create(arm, calls=calls, target=target, **kwargs):
                calls.append(arm)
                # 2回目の対象armだけ立直しない
                return v1.StubArm(riichi=not (arm == target and calls.count(arm) == 2))

            wall = v1.crafted_wall([*v1.M, 9, 10, 11, 13], [v1.HAKU, v1.EAST])
            task = runner._tasks(fx.rehearsal_plan(count=2))[0]
            with (
                self.subTest(target=target),
                mock.patch.object(runner, "synthetic_wall", return_value=wall),
                self.assertRaisesRegex(OnePlayerStop, f"repeated {target} run"),
            ):
                runner.play_bound_start(
                    task, fx.bound(create_arm=create), fx.FAKE_ENVIRONMENT
                )

    def test_the_summed_estimate_is_an_observation_and_not_a_stop(self):
        plan = fx.rehearsal_plan()
        limit = plan["execution"]["rss_kib"]
        for peak, stopped in ((limit, False), (limit + 1, True)):
            seen = {
                "host_rss_estimate_kib": 4 * peak,
                "process_peak_rss_kib_max": peak,
            }
            reason = runner._after_run(plan, None, seen, [1, 1, 1, 1])
            self.assertEqual(reason is not None, stopped)

    def test_production_plans_are_fixed(self):
        plan = fx.production_plan()
        self.assertEqual(runner.parse_plan(plan), plan)
        self.assertEqual(plan["protocol"]["arm_starts"], 40_100)
        self.assertEqual(plan["protocol"]["starts"], 10_000)
        self.assertEqual(
            (
                plan["execution"]["wall_seconds"],
                plan["execution"]["rss_kib"],
                plan["execution"]["records_bytes"],
                plan["execution"]["output_bytes"],
            ),
            (12_600, 2 * 1024 * 1024, 64 * 1024 * 1024, 256 * 1024 * 1024),
        )
        for overrides in (
            {"workers": 3},
            {"workers": 5},
            {"expected_identity": fx.FAKE_IDENTITY},
        ):
            with self.subTest(overrides=sorted(overrides)):
                with self.assertRaises(runner.OnePlayerRunError):
                    fx.production_plan(**overrides)
        for starts in (
            {"seeds": plan["starts"]["seeds"][::-1]},
            {"seeds": plan["starts"]["seeds"][:-1]},
            {"protocol_revision": "b" * 40},
            {"seed_domain": "other"},
        ):
            with self.subTest(starts=sorted(starts)):
                edited = fx.production_plan(starts={**plan["starts"], **starts})
                with self.assertRaisesRegex(runner.OnePlayerRunError, "seed binding"):
                    runner.parse_plan(edited)

    def test_plans_fail_closed(self):
        plan = fx.rehearsal_plan()
        self.assertEqual(runner.parse_plan(plan), plan)
        with self.assertRaisesRegex(runner.OnePlayerRunError, "digest"):
            runner.parse_plan({**plan, "plan_digest": "0" * 64})
        environment = fx.FAKE_ENVIRONMENT
        drifted = {**environment, "native": {"source_revision": "0" * 40}}
        judgement = {**plan["protocol"]["judgement"], "judged_z": 1.96}
        for edit in (
            {"mode": "production"},
            {"protocol": {**plan["protocol"], "judgement": judgement}},
            {"protocol": {**plan["protocol"], "repeat_arms": ["E"]}},
            {"execution": {**plan["execution"], "wall_seconds": 1}},
            {"starts": {"count": 4}},
            {
                "environment": drifted,
                "environment_digest": runner.document_identity(drifted),
            },
        ):
            with self.subTest(edit=sorted(edit)):
                payload = {**plan, **edit}
                del payload["plan_digest"]
                edited = {**payload, "plan_digest": runner.document_identity(payload)}
                with self.assertRaises(runner.OnePlayerRunError):
                    runner.parse_plan(edited)
        for bad in ({"count": 1}, {"count": 1001}, {"workers": 0}, {"workers": 5}):
            with self.subTest(bad=bad), self.assertRaises(runner.OnePlayerRunError):
                fx.rehearsal_plan(**bad)

    def test_a_direct_production_run_is_refused_before_any_start(self):
        plan = fx.production_plan()
        played = []
        live = seed_registry.DEFAULT_LEDGER_PATH
        good = plan["plan_digest"]
        for number, (ledger, head, approved, expected) in enumerate(
            (
                (live, "a" * 40, None, "approved plan digest"),
                (live, "a" * 40, "0" * 64, "not the approved plan"),
                (None, "a" * 40, good, "live ledger"),
                (live, "f" * 40, good, "planned revision"),
                (live, "a" * 40, good, "allocation"),
            )
        ):
            output = self.tmp / str(number)
            with (
                self.subTest(expected=expected),
                mock.patch.object(
                    runner, "require_clean_arena_head", return_value=head
                ),
                mock.patch.object(
                    runner, "require_merged_arena_revision", side_effect=lambda r: r
                ),
                self.assertRaisesRegex(runner.OnePlayerRunError, expected),
            ):
                runner.run_plan(
                    plan,
                    output,
                    ledger_path=ledger,
                    approved_digest=approved,
                    play=played.append,
                )
            self.assertFalse(output.exists())
        self.assertEqual(played, [])

    def test_the_run_command_plays_only_the_approved_plan(self):
        # 承認の後にledgerが進むと、同じallocationでもplanのdigestが変わる
        approved = fx.production_plan()
        moved = fx.production_plan(
            starts={**approved["starts"], "ledger_revision": "another"}
        )
        self.assertNotEqual(approved["plan_digest"], moved["plan_digest"])
        words = ["run", "--learning-root", "/l", "--worker", "/w", "--wheel", "/x"]
        words += ["--workers", "4", "--allocation-identity", "0" * 64]
        for name in ("m2-model", "m2-result", "m0-model", "m0-result"):
            words += [f"--{name}", f"/{name}"]
        output = self.tmp / "out"
        words += ["--output", str(output)]
        with (
            mock.patch.object(__main__, "prepare_production_plan", return_value=moved),
            mock.patch.object(runner.shared, "execute") as execute,
            mock.patch("sys.stderr"),
        ):
            with self.assertRaises(SystemExit):
                __main__.main(words)
            digest = ["--plan-digest", approved["plan_digest"]]
            self.assertEqual(__main__.main([*words, *digest]), 2)
            execute.assert_not_called()
        self.assertFalse(output.exists())

    def test_verify_names_every_file_it_checked(self):
        result, _ = self.run_plan()
        document = runner.verify_document(self.tmp / "out")
        files = {p.name: p.read_bytes() for p in (self.tmp / "out").iterdir()}
        self.assertEqual(len(files), 5)
        self.assertEqual(
            document["files"],
            {n: {"bytes": len(d), "sha256": fx.sha256(d)} for n, d in files.items()},
        )
        for name in ("plan_digest", "result_digest"):
            self.assertEqual(document[name], result[name])
        self.assertEqual(document["judgement"], result["metrics"]["judgement"])

        def changed(output):
            with open(output / "observations.json", "a") as handle:
                handle.write(" ")
            return result

        with (
            mock.patch.object(runner, "verify_output", changed),
            self.assertRaisesRegex(runner.OnePlayerRunError, "changed during"),
        ):
            runner.verify_document(self.tmp / "out")

    def test_a_production_run_rechecks_the_checkout_and_allocation_at_the_end(self):
        plan = fx.production_plan()
        seen = {"process_peak_rss_kib_max": 0}
        with mock.patch.object(
            runner, "require_clean_arena_head", return_value="f" * 40
        ):
            reason = runner._after_run(plan, None, seen, [1, 1, 1, 1])
        self.assertIn("moved", reason)
        with (
            mock.patch.object(
                runner, "require_clean_arena_head", return_value="a" * 40
            ),
            mock.patch.object(
                allocation,
                "require_still_reserved",
                side_effect=AllocationGuardError("not reserved"),
            ),
        ):
            reason = runner._after_run(plan, None, seen, [1, 1, 1, 1])
        self.assertEqual(reason, "not reserved")

    def test_rehearsals_accept_only_the_synthetic_models(self):
        models = runner.rehearsal_models()
        self.assertEqual(set(models), {"M2", "M0"})
        self.assertNotEqual(models["M2"], models["M0"])
        production = set(binding.PRODUCTION_IDENTITY.values())
        for arm, data in models.items():
            self.assertEqual(len(data.split()), 20)
            self.assertEqual(data.count(b"\n"), 1)
            self.assertNotIn(fx.sha256(data), production)
            (self.tmp / f"{arm}.model").write_bytes(data)
        (self.tmp / "worker").write_bytes(b"worker")
        source = {
            **fx.FAKE_SOURCE,
            "worker": str(self.tmp / "worker"),
            "m2_model": str(self.tmp / "M2.model"),
            "m0_model": str(self.tmp / "M0.model"),
        }
        arguments = {"wheel_path": "/w", "workers": 1, "label": "t", "count": 2}
        with self.assertRaisesRegex(runner.OnePlayerRunError, "training result"):
            runner.prepare_rehearsal_plan(
                source={**source, "m2_result": "/fake"}, **arguments
            )
        (self.tmp / "M2.model").write_bytes(b"discard-batch-semantic-v1 1\n")
        with self.assertRaisesRegex(runner.OnePlayerRunError, "synthetic models"):
            runner.prepare_rehearsal_plan(source=source, **arguments)

    def test_the_cli_reports_a_stop_with_exit_code_2(self):
        self.assertEqual(
            __main__.main(["write-models", "--directory", str(self.tmp / "m")]), 0
        )
        self.assertEqual(
            (self.tmp / "m" / "M2.model").read_bytes(), runner.rehearsal_models()["M2"]
        )
        self.assertEqual(
            __main__.main(["write-models", "--directory", str(self.tmp / "m")]), 2
        )
        self.assertEqual(
            __main__.main(["verify", "--output", str(self.tmp / "none")]), 2
        )


if __name__ == "__main__":
    unittest.main()
