"""No-game CLI regression. All matches come from deterministic settlement fixtures."""

import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from _engine_aabb_record_fixtures import completions_for

# ruff: noqa: E402 -- scripts are standalone entries, outside the installed package.
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import calibration_623_fixture as fixture
import calibration_623_stages as calibration
import pilot_625 as cli
import pilot_625_guard as guard
import pilot_625_science as science

from lisjong_arena import seed_registry
from lisjong_arena.draw_correction import paired_run, participants
from lisjong_arena.draw_correction.plan import write_plan


def fixture_capture(policies, *, seed, placement, on_round_evidence_complete, **kwargs):
    match, captured = fixture.synthetic_capture(
        policies, seed=seed, placement=placement, rows=16, **kwargs
    )
    for item in completions_for(match, script_x=placement != (0 if seed % 2 else 5)):
        on_round_evidence_complete(item)
    return match, captured


class PilotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        for name in ("raw", "evidence"):
            (self.base / name).mkdir(mode=0o700)
        self.lock = {
            key: str(self.base / key)
            for key in ("raw", "evidence", "ledger", "plan", "wheel")
        }
        self.lock.update(
            kind="pilot-625-v1",
            excluded_seeds=[],
            origin=guard.stamp(),
            prior_cpu_seconds=0,
            stage_estimates=dict.fromkeys(cli.STAGES, [1, 1]),
            execution_approval="https://github.com/lisbun/lisjong-arena/issues/625#issuecomment-1",
        )
        ledger = seed_registry.new_ledger()
        for i, (role, size) in enumerate(science.SIZES.items()):
            start = fixture.BASE + i * 100
            seeds = list(range(start, start + size))
            ledger, row = seed_registry.reserve_allocation(
                ledger,
                owner_issue="lisbun/lisjong-arena#625",
                protocol=science.PROTOCOL,
                seed_domain=science.DOMAIN,
                purpose="synthetic test",
                population="pilot-625-" + role.lower(),
                split=role,
                seeds=seeds,
                arena_revision=science.ARENA,
                protocol_revision="v1",
                provenance_reference="fixture",
                allocation_timestamp="2026-01-01T00:00:00Z",
            )
            self.lock[role] = {
                "seeds": seeds,
                "binding": seed_registry.allocation_binding(
                    ledger, row["allocation_identity"]
                ),
            }
        seed_registry.write_ledger(self.lock["ledger"], ledger)
        self.lock["ledger_sha256"] = guard.digest(self.lock["ledger"])
        fields = science.plan_fields(self.lock)
        self.lock["plan_sha256"] = write_plan(Path(self.lock["plan"]), **fields).sha256
        self.enterContext(
            patch.object(
                participants, "measure_environment", return_value=fields["revisions"]
            )
        )
        self.enterContext(
            patch.object(
                calibration,
                "runtime",
                return_value=(fields["revisions"], {"fixture": True}),
            )
        )
        self.enterContext(
            patch.object(paired_run, "capture_live_draw_hanchan", fixture_capture)
        )

    def test_cli_all_science_stages_and_verified_binding(self):
        # Substitute host meters only. Parent/worker boundaries, #625 entry and
        # artifact readback are real; there is no fixture switch in run.
        lock_path = self.base / "lock"
        guard.put(lock_path, self.lock)
        evidence = Path(self.lock["evidence"])
        with (
            patch.object(
                sys,
                "argv",
                ["pilot_625", "run", str(lock_path), guard.digest(lock_path)],
            ),
            patch.object(cli, "group_for"),
            patch.object(cli, "require_disk"),
            patch.object(cli, "check_heartbeat"),
            patch.object(cli, "sample", return_value={"cpu": 0, "wall": 0}),
        ):
            cli.main()
        receipts = {
            s: guard.read(evidence / (s + ".json"))["receipt"] for s in cli.STAGES
        }
        self.assertEqual(receipts["verify"], receipts["analyze"])
        self.assertGreater(Fraction(receipts["refit"]["kappa"]), 0)
        self.assertEqual(receipts["verify"]["summary"]["k"], 40)
        self.assertEqual(receipts["verify"]["summary"]["bootstrap"]["seed"], 13401)
        self.assertEqual(len(receipts["check-EVAL"]["secondary"]), 40)
        receipts["TRAIN"]["paired"]["manifest_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "frozen TRAIN"):
            science.stage("refit", self.lock, receipts)
        receipts["refit"]["kappa"] = "0"
        with self.assertRaisesRegex(ValueError, "not released"):
            science.stage("EVAL", self.lock, receipts)

    def test_wrong_plan_or_registry(self):
        invalid = dict(self.lock, plan_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "plan/authority"):
            science.load_plan(invalid)
        invalid = dict(self.lock, excluded_seeds=self.lock["TRAIN"]["seeds"][:1])
        with self.assertRaisesRegex(ValueError, "excluded"):
            science.check_allocations(invalid)
        with self.assertRaisesRegex(ValueError, "membership"):
            science.check_allocations(
                dict(
                    self.lock,
                    EVAL=dict(self.lock["EVAL"], binding=self.lock["TRAIN"]["binding"]),
                )
            )
        with self.assertRaisesRegex(ValueError, "approval"):
            cli.authorize(dict(self.lock, execution_approval=""))

    def test_releases_no_eval_on_zero(self):
        def zero(stage, lock, receipts):
            return {"kappa": "0"}

        evidence = Path(self.lock["evidence"])
        self.assertEqual(
            cli.execute(self.lock, evidence, lambda: None, lambda _: None, zero),
            "NO-GO-KAPPA-ZERO",
        )
        self.assertFalse((evidence / "EVAL.json").exists())

    def test_incomplete_train_stops_whole_attempt(self):
        evidence = Path(self.lock["evidence"])

        def incomplete(name, *_):
            if name == "TRAIN":
                raise ValueError("incomplete synthetic split")
            return {}

        with self.assertRaisesRegex(ValueError, "TRAIN failed"):
            cli.execute(self.lock, evidence, lambda: None, lambda _: None, incomplete)
        self.assertFalse((evidence / "freeze.json").exists())
        self.assertFalse((evidence / "EVAL.json").exists())

    def test_boundaries_and_degenerate(self):
        for low, high, var, cmp, expected in (
            (0.1, 201 / 574, "1", True, "INCONCLUSIVE"),
            (303 / 574, 0.9, "1", True, "INCONCLUSIVE"),
            (0.1, 0.34, "1", True, "GO"),
            (0.54, 0.8, "1", True, "NO-GO"),
            (None, None, "1", True, "INCONCLUSIVE"),
            (0, 0, "0", True, "INCONCLUSIVE"),
            (0.1, 0.34, "1", False, "INCONCLUSIVE"),
        ):
            self.assertEqual(
                science.economic_signal(
                    {"bootstrap": {"lower": low, "upper": high}},
                    {"var_adjusted": var},
                    cmp,
                ),
                expected,
            )

    def test_full_hanchan_clock_covers_caller_and_failure(self):
        plan = science.load_plan(self.lock)
        clock = Path(self.lock["evidence"]) / "game-clock"

        def fail_before_capture(*args):
            self.assertIsInstance(guard.read(clock), float)
            raise ValueError("pre-capture fixture failure")

        with (
            patch.object(paired_run, "_run_hanchan", fail_before_capture),
            self.assertRaisesRegex(ValueError, "pre-capture"),
        ):
            science.produce(self.lock, plan, "TRAIN", "a" * 64)
        self.assertFalse((Path(self.lock["raw"]) / "TRAIN").exists())

    def test_concurrent_heartbeat_read(self):
        sampled = []

        def latest(_):
            sampled.append(100.0)
            return sampled[-1]

        with (
            patch.object(guard, "read", latest),
            patch.object(guard, "boot", lambda: sampled[-1]),
        ):
            guard.check_heartbeat(self.base / "pulse", 5)
            guard.check_game(self.base / "clock")

    def test_external_native_timeout_cli(self):
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / "pilot_625.py"), "probe"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("PASS native-hang", done.stdout)

    def test_monitor_loss_and_ledger_limits(self):
        p = self.base / "pulse"
        with self.assertRaises(FileNotFoundError):
            guard.check_game(p)
        guard.put(p, guard.boot() - 21)
        with self.assertRaisesRegex(ValueError, "heartbeat"):
            guard.check_heartbeat(p, 5)
        group = self.base / "meters"
        group.mkdir()
        for key, value in {
            "cpu.max": "100000 100000",
            "memory.max": str(8 * guard.GIB),
            "memory.swap.max": "0",
            "memory.peak": "100",
            "memory.swap.current": "0",
            "memory.events": "max 0\noom 0\noom_kill 0",
            "cpu.stat": "usage_usec 1000",
        }.items():
            (group / key).write_text(value)
        with patch.object(
            guard.shutil,
            "disk_usage",
            return_value=guard.shutil._ntuple_diskusage(
                4 * guard.GIB, guard.GIB, 3 * guard.GIB
            ),
        ):
            guard.sample(group, self.base, self.lock["origin"], 0)
            with self.assertRaisesRegex(ValueError, "recovery"):
                guard.sample(group, self.base, self.lock["origin"], 40716)
            (group / "memory.events").unlink()
            with self.assertRaises(FileNotFoundError):
                guard.sample(group, self.base, self.lock["origin"], 0)
