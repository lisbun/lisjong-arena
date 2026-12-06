"""#623 preparation tests: scripted settlement, tiny synthetic rows, no policy games."""

import functools
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from _engine_aabb_record_fixtures import SCRIPT_X, completions_for, play

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import calibration_623_fixture as fixture
    import calibration_623_stages as stages
    import measure_points_cost_623 as driver
finally:
    sys.path.pop(0)

from lisjong_arena.draw_correction import participants
from lisjong_arena.heuristic_candidate_engine_aabb import executor
from lisjong_arena.lisjong_engine import live_draw_capture

REV = dict(arena="a" * 40, engine=stages.ENGINE, lisjong=stages.LISJONG)


class CalibrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(
            patch.object(participants, "measure_environment", return_value=REV)
        )

    def test_fixed_order_and_caps(self):
        schedule = list(driver.schedule())
        self.assertEqual(
            [x[1:] for x in schedule if x[0] == "real"],
            [
                (591000, "normal"),
                (591000, "capture"),
                (591001, "capture"),
                (591001, "normal"),
            ],
        )
        self.assertEqual(schedule[-1], ("recover", 0, ""))
        self.assertEqual(sum(s[0] == "verify-real" for s in schedule), 4)
        base = dict(
            cpu=0,
            wall=0,
            memory=0,
            swap=0,
            disk=0,
            events=dict(max=0, oom=0, oom_kill=0),
        )
        driver.guard(base, 420)
        for key, value in (
            ("cpu", 10800),
            ("wall", 14400),
            ("swap", 1),
            ("memory", 6 * driver.GIB),
            ("disk", 4 * driver.GIB),
        ):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                driver.guard(dict(base, **{key: value}))
        with self.assertRaises(driver.Budget):
            driver.guard(dict(base, cpu=10400), 420)

    def test_real_plan_tamper_stops_before_callback(self):
        seed = stages.SEEDS[0]
        plan = stages.plan_at(
            self.root / "real.json", REV, [seed + 1000], [seed + 1001]
        )
        stages.put(self.root / "environment.json", {})
        expected = dict(
            plan=plan.sha256,
            environment=stages.file_digest(self.root / "environment.json"),
        )
        with (
            patch.object(stages, "produce") as run,
            self.assertRaisesRegex(ValueError, "plan"),
        ):
            stages.real_block(
                self.root, seed, "capture", Path("wheel"), stages.Timings(), expected
            )
        run.assert_not_called()

    def test_real_paths_use_same_two_layers_and_verified_schedule_on_stub(self):
        seed = stages.SEEDS[0]
        plan = stages.plan_at(self.root / "real.json", REV, [seed], [stages.SEEDS[1]])
        stages.put(self.root / "environment.json", {})
        expected = dict(
            plan=plan.sha256,
            environment=stages.file_digest(self.root / "environment.json"),
        )
        match = play(seed, SCRIPT_X)
        evidence = completions_for(match, script_x=True)

        def normal(policies, *, on_round_evidence_complete, **kwargs):
            for item in evidence:
                on_round_evidence_complete(item)
            return match

        def capture(policies, *, seed, placement, on_round_evidence_complete, **kwargs):
            normal(policies, on_round_evidence_complete=on_round_evidence_complete)
            return match, fixture.CapturedHanchan(
                seed,
                placement,
                (),
                tuple(
                    fixture.CapturedRound(i + 1, 0, 0)
                    for i in range(len(match.history))
                ),
            )

        with (
            patch.object(executor, "run_policy_hanchan", side_effect=normal) as c0,
            patch.object(
                live_draw_capture, "capture_live_draw_hanchan", side_effect=capture
            ) as c1,
        ):
            receipts = []
            for arm in ("normal", "capture"):
                receipt = stages.real_block(
                    self.root, seed, arm, Path("unused"), stages.Timings(), expected
                )
                self.assertEqual(
                    stages.verify_real(self.root, seed, arm, receipt), {"verified": 6}
                )
                receipts.append(receipt)
            self.assertEqual((c0.call_count, c1.call_count), (6, 6))
        self.assertEqual(stages.compare_real(*receipts), {"matched": 6})
        with self.assertRaises(ValueError):
            stages.compare_real(receipts[0], dict(receipts[1], witness=[]))

    def test_tiny_synthetic_artifact_and_reanalysis(self):
        n = 24
        setup = stages.synth_setup(self.root, n, REV)
        receipts = {"setup-24-": setup}
        with (
            patch.object(
                stages,
                "synthetic_capture",
                functools.partial(fixture.synthetic_capture, rows=3),
            ),
            patch.object(
                executor,
                "run_policy_hanchan",
                side_effect=AssertionError("game forbidden"),
            ),
        ):
            for op in (
                "make-train",
                "freeze",
                "make-eval",
                "shape",
                "analyze",
                "verify",
            ):
                stage = (op, n, "")
                result, _, _ = stages.execute(
                    self.root, stage, REV["arena"], Path("unused"), receipts
                )
                receipts[driver.stage_key(stage)] = result
        self.assertEqual(receipts["shape-24-"]["rows"], 72)
        self.assertGreater(receipts["shape-24-"]["distinct_drawer_hands"], 10)
        self.assertEqual(receipts["analyze-24-"]["blocks"], 4)
        self.assertEqual(receipts["analyze-24-"], receipts["verify-24-"])
        with self.assertRaises(ValueError):
            stages.synthetic_capture(
                {}, seed=591000, placement=0, rules=None, on_selector_call=None, rows=0
            )
        receipts["make-eval-24-"]["manifest"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "receipt mismatch"):
            stages.execute(
                self.root, ("verify", 24, ""), REV["arena"], Path("unused"), receipts
            )

    def test_boards_vary_without_a_game(self):
        from lisjong_arena.lisjong_engine.live_draw_capture import validate_row

        shape = stages.Shape()
        for i in range(20):
            row = fixture.board(fixture.BASE, 1, i, 1, i, 0, "east")
            shape.add(validate_row(row)["pre_draw"])
        self.assertEqual(set(shape.summary()["concealed_tiles"]), {10, 13})
        self.assertGreater(len(shape.support), 1)

    def test_integer_cost_bound_and_train_allocation(self):
        from calibration_623_costs import max_blocks, project

        bound = max_blocks(57.4, 0.125, 15)
        self.assertEqual(bound["both"]["maximum_blocks"], 247)
        self.assertIsNone(max_blocks(5, 1, 61)["both"]["minimum_reduction"])
        rows = []
        for seed in stages.SEEDS:
            for arm in ("normal", "capture"):
                rows.append(
                    dict(
                        stage=("real", seed, arm),
                        cpu=360,
                        exclusive={"shape_profile": {"cpu": 12}},
                    )
                )
                rows.append(
                    dict(stage=("verify-real", seed, arm), cpu=24, exclusive={})
                )
        for op in ("analyze", "verify", "freeze"):
            rows.append(
                dict(
                    stage=(op, 240, ""),
                    cpu=150,
                    exclusive={"read": {"cpu": 20}, "join_v1": {"cpu": 80}},
                )
            )
        result = project(rows)["scenarios"]
        self.assertEqual(len(result), 9)
        self.assertEqual(result[0]["training_hours"], result[2]["training_hours"])
        self.assertAlmostEqual(result[2]["initial_share_hours"], 2.4)
        self.assertLessEqual(
            result[-1]["bounds"]["both"]["maximum_blocks"],
            result[5]["bounds"]["both"]["maximum_blocks"],
        )

    def test_incomplete_full_bootstrap_fails_closed(self):
        stages.synth_setup(self.root, 240, REV)
        result = {"bootstrap": {"status": "CI-NOT-ESTABLISHED"}}
        with (
            patch.object(stages, "analyze_correction", return_value=result) as analyze,
            self.assertRaisesRegex(ValueError, "bootstrap"),
        ):
            stages.synth_stage(
                self.root, 240, "analyze", stages.Timings(), {"frozen": "0" * 64}
            )
        self.assertEqual(analyze.call_args.kwargs["bootstrap_resamples"], 10000)
        self.assertEqual(analyze.call_args.kwargs["bootstrap_seed"], 13401)

    def test_external_disk_and_time_checks(self):
        from shutil import _ntuple_diskusage as Usage

        for fs, total, free, ok in (
            ("ext4", 4, 2, True),
            ("tmpfs", 4, 2, False),
            ("ext4", 6, 4, False),
            ("ext4", 4, 1, False),
        ):
            with (
                patch.object(driver.subprocess, "check_output", return_value=fs),
                patch.object(
                    driver.shutil,
                    "disk_usage",
                    return_value=Usage(total * driver.GIB, 0, free * driver.GIB),
                ),
            ):
                if ok:
                    driver.require_disk(self.root)
                else:
                    with self.assertRaises(driver.Budget):
                        driver.require_disk(self.root)
        hist = [dict(stage=("analyze", 24, ""), cpu=12, wall=16)]
        self.assertGreaterEqual(driver.estimate(("analyze", 240, ""), hist), 1100)

    def test_completion_is_only_published_after_final_accounting(self):
        import json
        import os

        def exercise(fail):
            dest = self.root / str(fail)
            publications = []
            save = driver.save

            def observe(path, report):
                publications.append(report["status"])
                save(path, report)

            final = dict(
                cpu=10,
                wall=10,
                memory=0,
                swap=0,
                disk=0,
                events=dict(max=0, oom=0, oom_kill=0),
            )
            env = {
                key: "1"
                for key in (
                    "OMP_NUM_THREADS",
                    "MKL_NUM_THREADS",
                    "OPENBLAS_NUM_THREADS",
                    "RAYON_NUM_THREADS",
                )
            }
            env.update(LISJONG_SHANTEN_BACKEND="rust", PYTHONHASHSEED="0")
            with (
                patch.dict(os.environ, env),
                patch.object(driver, "schedule", return_value=[]),
                patch.object(driver, "cgroup", return_value=self.root),
                patch.object(driver, "require_disk"),
                patch.object(
                    driver.subprocess, "check_output", side_effect=["a" * 40, b""]
                ),
                patch.object(
                    driver,
                    "snapshot",
                    side_effect=[OSError("monitor") if fail else final],
                ),
                patch.object(driver, "project", return_value={"scenario": 1}),
                patch.object(driver, "save", side_effect=observe),
            ):
                previous = os.umask(0o077)
                try:
                    ok = driver.run(dest, "a" * 40, Path("unused"), "unit fixture")
                finally:
                    os.umask(previous)
            record = json.loads((dest / "report.json").read_bytes())
            self.assertNotIn("COMPLETED", publications[:-1])
            self.assertEqual(ok, not fail)
            self.assertEqual("conditional_costs" in record, not fail)

        exercise(True)
        exercise(False)
