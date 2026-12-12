"""#630 新規Learning discard-v1の半荘実行入口と開発比較。

CIでは偽のLearning checkout（親へ委譲する偽 ``WorkerPolicy``）、試験用seedの実engine半荘、
spawn workerで#513のscript半荘を返す ``fake_play*`` だけを使う。実Rust workerでの接続確認は
環境変数で実checkoutを指定したときだけ動く（opt-in）。いずれも強さの結果ではない。
"""

import hashlib
import importlib.util
import io
import json
import os
import py_compile
import shutil
import sys
import tempfile
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _learning_discard_development_fixtures as fx
from lisjong.policies.minimal import MinimalPolicy

from lisjong_arena import seed_registry
from lisjong_arena._shanten_environment import ShantenBackendVerificationError
from lisjong_arena.heuristic_candidate_engine_aabb.executor import RunStopped
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import placement_roles
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    read_kyoku_records,
    write_kyoku_records,
)
from lisjong_arena.heuristic_candidate_engine_aabb.secondary_metrics import (
    summarize_seat_groups,
)
from lisjong_arena.learning_discard_development import __main__ as cli
from lisjong_arena.learning_discard_development import binding, runner
from lisjong_arena.learning_discard_development.binding import LearningBindingError
from lisjong_arena.learning_discard_development.runner import (
    LearningDevelopmentError,
)
from lisjong_arena.model import PolicySpec
from lisjong_arena.overall_champion_aabb.lock import document_identity

TEST_SEED = 20260824
"""``test_lisjong_engine_hanchan_integration`` と同じ試験用seed（開発・正式seedではない）。"""


def _forget_adapters():
    for name in list(sys.modules):
        if name == "adapters" or name.startswith("adapters."):
            del sys.modules[name]


class _Isolated(unittest.TestCase):
    def setUp(self):
        _forget_adapters()
        self.addCleanup(_forget_adapters)
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)


class BindingTests(_Isolated):
    def test_binds_an_exact_clean_checkout_and_imports_only_the_interface(self):
        source = fx.make_checkout(self.tmp)
        bound = binding.bind_learning(source)
        root = Path(source.root)
        self.assertEqual(
            bound.identity,
            {
                "adapters_tree": fx.git(root, "rev-parse", "HEAD:adapters"),
                "commit": source.commit,
                "interface": binding.INTERFACE_VERSION,
                "model_sha256": hashlib.sha256(fx.MODEL).hexdigest(),
                "parent_policy": "placement-aware-speed-call",
                "worker_sha256": hashlib.sha256(b"fake worker").hexdigest(),
            },
        )
        self.assertEqual(Path(bound.host.__file__), root / "adapters" / "host.py")
        self.assertEqual(bound.model, fx.MODEL)
        self.assertEqual(
            sorted(name for name in sys.modules if name.split(".")[0] == "adapters"),
            ["adapters", "adapters.host"],
        )
        self.assertIs(binding.bind_learning(source).host, bound.host)

    def test_drifted_or_unbound_checkouts_are_rejected(self):
        source = fx.make_checkout(self.tmp)
        root = Path(source.root)
        for name, bad in (
            ("commit", replace(source, commit="0" * 40)),
            ("not top level", replace(source, root=str(root / "adapters"))),
            ("missing worker", replace(source, worker=str(self.tmp / "missing"))),
        ):
            with self.subTest(name), self.assertRaises(LearningBindingError):
                binding.bind_learning(bad)
        host = root / "adapters" / "host.py"
        for name, change, undo in (
            (
                "untracked",
                lambda: (root / "x.txt").write_text("x"),
                (root / "x.txt").unlink,
            ),
            (
                "modified",
                lambda: host.write_text(host.read_text() + "\n"),
                lambda: fx.git(root, "checkout", "--", "."),
            ),
        ):
            change()
            with (
                self.subTest(name),
                self.assertRaisesRegex(LearningBindingError, "uncommitted"),
            ):
                binding.bind_learning(source)
            undo()
        binding.bind_learning(source)

    def test_other_interface_versions_and_foreign_packages_are_rejected(self):
        old = fx.make_checkout(self.tmp, name="old", version="lisjong-learning-host-v0")
        with self.assertRaisesRegex(LearningBindingError, "version"):
            binding.bind_learning(old)
        _forget_adapters()
        binding.bind_learning(fx.make_checkout(self.tmp, name="current"))
        another = fx.make_checkout(self.tmp, name="another")
        with self.assertRaisesRegex(LearningBindingError, "already imported"):
            binding.bind_learning(another)

    def test_only_bound_source_files_are_loaded(self):
        source = fx.make_checkout(self.tmp)
        root = Path(source.root)
        cache = root / "adapters" / "__pycache__"
        cache.mkdir()
        (cache / "host.cpython-314.pyc").write_bytes(b"not the commit")
        with self.assertRaisesRegex(LearningBindingError, "differ from the commit"):
            binding.bind_learning(source)
        shutil.rmtree(cache)
        with mock.patch.object(sys, "dont_write_bytecode", False):
            binding.bind_learning(source)
            self.assertFalse(sys.dont_write_bytecode)
        self.assertFalse(cache.exists())  # 束縛したcheckoutへbytecodeを書かない
        sys.modules["adapters.extra"] = types.ModuleType("adapters.extra")
        with self.assertRaisesRegex(LearningBindingError, "bound source"):
            binding.bind_learning(source)
        _forget_adapters()
        sys.modules["adapters.worker"] = types.ModuleType("adapters.worker")
        with self.assertRaisesRegex(LearningBindingError, "stale"):
            binding.bind_learning(source)

    def test_hidden_or_irregular_adapters_entries_are_rejected(self):
        source = fx.make_checkout(self.tmp)
        root = Path(source.root)
        host = root / "adapters" / "host.py"
        for flag in ("--assume-unchanged", "--skip-worktree"):
            fx.git(root, "update-index", flag, "adapters/host.py")
            host.write_text(host.read_text() + "ORIGIN = 'not the commit'\n")
            with (
                self.subTest(flag),
                self.assertRaisesRegex(LearningBindingError, "differ from the commit"),
            ):
                binding.bind_learning(source)
            fx.git(
                root, "update-index", flag.replace("--", "--no-"), "adapters/host.py"
            )
            fx.git(root, "checkout", "--", ".")
        binding.bind_learning(source)
        for name, add in (
            ("symlink", lambda pkg: (pkg / "link.py").symlink_to(pkg / "host.py")),
            ("__init__", lambda pkg: (pkg / "__init__.py").write_text("")),
        ):
            with self.subTest(name):
                other = fx.make_checkout(self.tmp, name=f"irregular-{name}")
                other_root = Path(other.root)
                add(other_root / "adapters")
                fx.git(other_root, "add", "-A")
                fx.git(other_root, "commit", "-q", "-m", name)
                commit = fx.git(other_root, "rev-parse", "HEAD")
                _forget_adapters()
                with self.assertRaisesRegex(LearningBindingError, "regular files"):
                    binding.bind_learning(replace(other, commit=commit))

    def test_a_pycache_prefix_outside_the_checkout_is_not_read(self):
        source = fx.make_checkout(self.tmp)
        host = Path(source.root) / "adapters" / "host.py"
        evil = self.tmp / "evil.py"
        evil.write_text(host.read_text() + "ORIGIN = 'not the commit'\n")
        prefix = str(self.tmp / "prefix")
        with mock.patch.object(sys, "pycache_prefix", prefix):
            py_compile.compile(
                str(evil),
                cfile=importlib.util.cache_from_source(str(host)),
                dfile=str(host),
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
            bound = binding.bind_learning(source)
            self.assertEqual(sys.pycache_prefix, prefix)
        self.assertFalse(hasattr(bound.host, "ORIGIN"))

    def test_a_clean_filter_cannot_hide_an_edited_file(self):
        source = fx.make_checkout(self.tmp)
        root = Path(source.root)
        host = root / "adapters" / "host.py"
        original = self.tmp / "original-host.py"
        original.write_bytes(host.read_bytes())
        (root / ".git" / "info").mkdir(exist_ok=True)
        (root / ".git" / "info" / "attributes").write_text(
            "adapters/*.py filter=mask\n"
        )
        fx.git(root, "config", "filter.mask.clean", f"cat {original}")
        host.write_text(host.read_text() + "ORIGIN = 'not the commit'\n")
        fx.git(root, "add", "adapters/host.py")  # indexにはfilter後（元のbytes）が入る
        self.assertEqual(fx.git(root, "status", "--porcelain"), "")  # gitは隠される
        with self.assertRaisesRegex(LearningBindingError, "differ from the commit"):
            binding.bind_learning(source)

    def test_git_ignores_the_callers_repository_variables(self):
        source = fx.make_checkout(self.tmp)
        other = fx.make_checkout(self.tmp, name="other")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(Path(other.root) / ".git")}):
            self.assertEqual(
                binding.bind_learning(source).identity["commit"], source.commit
            )

    def test_source_documents_fail_closed(self):
        good = fx.SOURCE.to_document()
        self.assertEqual(binding.parse_source(good), fx.SOURCE)
        for bad in (
            [],
            {**good, "extra": "x"},
            {key: value for key, value in good.items() if key != "model"},
            {**good, "commit": "abc"},
            {**good, "commit": "A" * 40},
            {**good, "root": "relative/path"},
            {**good, "model": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(LearningBindingError):
                binding.parse_source(bad)


class PlayTests(_Isolated):
    """試験用seedの実engine半荘。親は速い ``MinimalPolicy`` に差し替える。"""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(
            runner.POLICY_CATALOG,
            {
                binding.PARENT_POLICY: PolicySpec(
                    identity=binding.PARENT_POLICY, factory=MinimalPolicy
                )
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.source = fx.make_checkout(self.tmp)
        self.bound = binding.bind_learning(self.source)

    def task(self, placement):
        return runner.LearningTask(
            TEST_SEED, placement, self.source.to_document(), "unused.whl", 5.0
        )

    def test_each_hanchan_creates_new_policies_and_closes_every_worker(self):
        capture, analysis, observed = runner.play_task(self.task(0), self.bound)
        created = self.bound.host.CREATED
        self.assertEqual(len(created), 2)  # AABB: one worker per A seat
        self.assertEqual([worker.exit for worker in created], ["clean", "clean"])
        self.assertIsNot(created[0].parent, created[1].parent)
        for worker in created:
            self.assertEqual(
                (worker.model, worker.sha256, worker.worker, worker.timeout),
                (
                    fx.MODEL,
                    self.bound.identity["model_sha256"],
                    (self.source.worker,),
                    5.0,
                ),
            )
            self.assertTrue(worker.compare_parent)
        self.assertEqual([seat.role for seat in capture.seats], ["A", "A", "B", "B"])
        self.assertEqual(
            capture.seats[0].policy_identity,
            binding.policy_identity(self.bound.identity),
        )
        self.assertEqual(capture.seats[2].policy_identity, binding.PARENT_POLICY)
        self.assertEqual(capture.policy_call_counts, capture.selector_call_counts)
        self.assertEqual(
            [worker.calls for worker in created], list(capture.policy_call_counts[:2])
        )
        self.assertEqual(
            [
                None if seat["summary"] is None else seat["summary"]["decisions"]
                for seat in analysis["seats"]
            ],
            [*capture.policy_call_counts[:2], None, None],
        )
        self.assertEqual(
            [seat["worker_usage"] is not None for seat in observed],
            [True, True, False, False],
        )
        self.assertEqual(len(capture.round_evidence), len(capture.match.history))
        again, _, _ = runner.play_task(self.task(0), self.bound)
        self.assertEqual(len(self.bound.host.CREATED), 4)  # never reused
        self.assertEqual(again.policy_call_counts, capture.policy_call_counts)

    def test_the_spawn_entry_rebinds_and_reports_the_planned_environment(self):
        native = {"native": {"wheel_sha256": "0" * 64}}
        with mock.patch.object(
            runner, "local_environment_document", return_value=native
        ):
            played = runner.play_learning_hanchan(self.task(0))
            planned = runner.development_environment(
                self.source.to_document(), "unused.whl"
            )
        self.assertEqual(played.environment, planned)
        self.assertEqual(planned["learning"], self.bound.identity)
        self.assertEqual(set(played.policy_analysis), {"analysis", "observed"})
        self.assertEqual(played.capture.seed, TEST_SEED)

    def test_a_worker_swapped_during_the_hanchan_stops_it(self):
        original = runner.play_task

        def swap_then_play(task, bound):
            Path(self.source.worker).write_bytes(b"another worker")
            return original(task, bound)

        with (
            mock.patch.object(runner, "local_environment_document", return_value={}),
            mock.patch.object(runner, "play_task", side_effect=swap_then_play),
            self.assertRaisesRegex(LearningBindingError, "changed during"),
        ):
            runner.play_learning_hanchan(self.task(0))

    def test_a_failure_aborts_every_worker_of_the_hanchan(self):
        self.bound.host.FAIL_AFTER = 3
        with self.assertRaises(self.bound.host.WorkerError):
            runner.play_task(self.task(3), self.bound)  # BAAB
        self.assertEqual(
            [worker.exit for worker in self.bound.host.CREATED], ["aborted", "aborted"]
        )


class RunTests(_Isolated):
    def run_development(self, output, play=fx.fake_play, seeds=fx.SEEDS, **overrides):
        return runner.run_development(
            output,
            **{
                "source": fx.SOURCE,
                "seeds": seeds,
                "wheel_path": "lisjong_native-test.whl",
                "timeout_seconds": 60,
                "wall_seconds": 600,
                "score_timeout_seconds": 5.0,
                "play": play,
                "environment": fx.ENVIRONMENT,
                "arena_revision": "c" * 40,
                **overrides,
            },
        )

    def leftovers(self):
        return [path.name for path in self.tmp.iterdir() if "staging" in path.name]

    def test_run_publishes_once_and_verify_rederives_the_summary(self):
        output = self.tmp / "out"
        summary = self.run_development(output)
        self.assertEqual(
            sorted(path.name for path in output.iterdir()),
            ["analysis.json", "observations.json", "plan.json", "raw", "summary.json"],
        )
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(runner.verify_development(output), summary)
        self.assertEqual((summary["hanchan_count"], len(summary["blocks"])), (18, 3))
        self.assertTrue(summary["not_a_strength_result"])
        a_seats = [
            fx.COUNTS[seat]
            for placement in range(6)
            for seat, role in enumerate(placement_roles(placement))
            if role == "A"
        ]
        decisions = 3 * sum(a_seats)
        model = 3 * 10 * len(a_seats)
        self.assertEqual(
            summary["learning"],
            {
                "decisions": decisions,
                "model_application_rate": model / decisions,
                "model_decisions": model,
                "parent_compared": model,
                "parent_disagreement_rate": 0.4,
                "parent_disagreements": 3 * 4 * len(a_seats),
                "routes": {"model": model, "parent_forced": decisions - model},
            },
        )
        differences = [block["difference_internal"] for block in summary["blocks"]]
        self.assertEqual(
            summary["final_points_difference"],
            {
                "mean_per_seat_result": sum(differences) / 360,
                "per_block": [difference / 120 for difference in differences],
            },
        )
        kyoku = summary["secondary_metrics"]["kyoku_metrics"]
        for name in ("win_rate", "deal_in_rate"):
            self.assertIn(name, kyoku["paired"])
        for name in ("win_hand_points_per_win", "deal_in_payment_per_deal_in"):
            self.assertIn(name, kyoku["conditional"])
        plan = json.loads((output / "plan.json").read_text())
        self.assertEqual(plan["ordered_seeds"], list(fx.SEEDS))
        self.assertEqual(plan["participants"], fx.IDENTITIES)
        self.assertEqual(plan["learning_source"], fx.SOURCE.to_document())
        self.assertEqual(plan["environment"]["learning"], fx.LEARNING_IDENTITY)

    def test_verify_rejects_tampered_outputs(self):
        output = self.tmp / "out"
        self.run_development(output, seeds=fx.SEEDS[:1])

        def analysis(document):
            document["hanchans"][0]["seats"][0]["summary"]["parent_disagreements"] = 0

        def summary(document):
            document["learning"]["parent_disagreements"] += 1

        def observations(document):
            document["plan_digest"] = "0" * 64

        def plan(document):
            document["ordered_seeds"] = [472_000]

        for name, change in (
            ("analysis.json", analysis),
            ("summary.json", summary),
            ("observations.json", observations),
            ("plan.json", plan),
        ):
            with self.subTest(name):
                copy = self.tmp / f"copy-{name}"
                shutil.copytree(output, copy)
                document = json.loads((copy / name).read_text())
                change(document)
                (copy / name).write_text(json.dumps(document))
                with self.assertRaises(LearningDevelopmentError):
                    runner.verify_development(copy)

    def test_a_hanchan_with_another_learning_identity_stops_the_run(self):
        output = self.tmp / "out"
        with self.assertRaises(RunStopped):
            self.run_development(output, play=fx.fake_play_drifted)
        self.assertFalse(output.exists())
        self.assertEqual(self.leftovers(), [])

    def test_verify_rejects_tampered_or_foreign_raw_records(self):
        output = self.tmp / "out"
        self.run_development(output, seeds=fx.SEEDS[:1])
        other = self.tmp / "other"
        self.run_development(other, seeds=fx.SEEDS[:1], arena_revision="d" * 40)
        raw = sorted(p for p in (output / "raw").rglob("*") if p.is_file())
        cases = {
            "tampered": lambda copy: (copy / raw[0].relative_to(output)).write_bytes(
                raw[0].read_bytes() + b" "
            ),
            "foreign": lambda copy: (
                shutil.rmtree(copy / "raw"),
                shutil.copytree(other / "raw", copy / "raw"),
            ),
        }
        for name, change in cases.items():
            with self.subTest(name):
                copy = self.tmp / f"copy-{name}"
                shutil.copytree(output, copy)
                change(copy)
                with self.assertRaises(LearningDevelopmentError):
                    runner.verify_development(copy)
                with mock.patch("sys.stderr"):
                    self.assertEqual(cli.main(["verify", "--output", str(copy)]), 2)

    def test_any_failure_publishes_nothing(self):
        output = self.tmp / "out"
        with self.assertRaisesRegex(RunStopped, "synthetic Policy failure"):
            self.run_development(output, play=fx.fake_play_failure)
        with self.assertRaisesRegex(LearningDevelopmentError, "inconsistent"):
            self.run_development(output, play=fx.fake_play_inconsistent)
        self.assertFalse(output.exists())
        self.assertEqual(self.leftovers(), [])
        output.mkdir()
        with self.assertRaises(FileExistsError):
            self.run_development(output)

    def test_seeds_are_known_development_seeds_outside_the_registry(self):
        ledger = seed_registry.load_ledger()
        self.assertEqual(
            runner.require_development_seeds([472_004, 472_000], ledger),
            (472_004, 472_000),
        )
        for bad in (
            [],
            [1],
            [472_007],
            [472_004, 472_004],
            [472_000, 472_001, 472_002, 472_003],
            [True],
            "472004",
        ):
            with self.subTest(bad=bad), self.assertRaises(LearningDevelopmentError):
                runner.require_development_seeds(bad, ledger)
        with self.assertRaisesRegex(LearningDevelopmentError, "collide"):
            runner.require_development_seeds([472_005], fx.ledger_with([472_005]))
        with mock.patch.object(runner, "run_tasks") as run_tasks:
            with self.assertRaises(LearningDevelopmentError):
                self.run_development(self.tmp / "out", seeds=[472_007])
            run_tasks.assert_not_called()

    def test_an_unbindable_environment_stops_before_any_hanchan(self):
        source = fx.make_checkout(self.tmp)
        failure = ShantenBackendVerificationError("native revision differs")
        with (
            mock.patch.object(
                runner, "local_environment_document", side_effect=failure
            ),
            mock.patch.object(runner, "run_tasks") as run_tasks,
            self.assertRaisesRegex(LearningDevelopmentError, "environment"),
        ):
            self.run_development(self.tmp / "out", source=source, environment=None)
        run_tasks.assert_not_called()
        self.assertFalse((self.tmp / "out").exists())

    def test_plan_binds_the_source_identity_and_limits(self):
        arguments = {
            "source": fx.SOURCE,
            "seeds": fx.SEEDS,
            "environment": fx.ENVIRONMENT,
            "arena_revision": "c" * 40,
            "wheel_path": "w.whl",
            "timeout_seconds": 60,
            "wall_seconds": 600,
            "score_timeout_seconds": 5.0,
        }
        plan = runner.build_plan(**arguments)
        self.assertEqual(runner.parse_plan(plan), plan)
        for name, value in (
            ("source", replace(fx.SOURCE, commit="9" * 40)),
            ("timeout_seconds", 0),
            ("wall_seconds", 60.0),
            ("score_timeout_seconds", 5),
            ("wheel_path", ""),
        ):
            with self.subTest(name), self.assertRaises(LearningDevelopmentError):
                runner.build_plan(**{**arguments, name: value})
        execution = plan["execution"]
        for name, value in (
            ("participants", {"A": "other", "B": binding.PARENT_POLICY}),
            ("arena_revision", "C" * 40),
            ("execution", {**execution, "workers": 2}),
            ("execution", {**execution, "extra": 1}),
            ("execution", {**execution, "timeout_seconds": True}),
        ):
            tampered = {**plan, name: value}
            payload = {k: v for k, v in tampered.items() if k != "plan_digest"}
            with self.subTest(name), self.assertRaises(LearningDevelopmentError):
                runner.parse_plan(
                    {**payload, "plan_digest": document_identity(payload)}
                )

    def test_summary_requires_records_from_the_plan_revision(self):
        output = self.tmp / "out"
        self.run_development(output)
        plan = runner.parse_plan(json.loads((output / "plan.json").read_text()))
        analysis = json.loads((output / "analysis.json").read_text())
        records = read_kyoku_records(output / "raw", event_facts_required=True)
        runner.build_summary(plan, records, analysis)
        with self.assertRaisesRegex(LearningDevelopmentError, "plan revision"):
            runner.build_summary(
                plan, replace(records, producer_revision="d" * 40), analysis
            )

    def test_plan_command_prints_the_plan_that_run_uses(self):
        source = fx.make_checkout(self.tmp)
        arguments = [
            "--learning-root", source.root,
            "--learning-commit", source.commit,
            "--worker", source.worker,
            "--model", source.model,
            "--seed", "472004",
            "--wheel", "w.whl",
            "--timeout-seconds", "60",
            "--wall-seconds", "600",
            "--score-timeout-seconds", "5.0",
        ]  # fmt: skip
        with (
            mock.patch.object(
                runner, "local_environment_document", return_value=fx.NATIVE
            ),
            mock.patch.object(
                runner, "require_clean_arena_head", return_value="c" * 40
            ),
        ):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(cli.main(["plan", *arguments]), 0)
            printed = json.loads(out.getvalue())
            self.assertEqual(printed, runner.parse_plan(printed))
            self.assertFalse((self.tmp / "out").exists())  # planは何も書かない
            summary = self.run_development(
                self.tmp / "out",
                source=source,
                seeds=[472_004],
                wheel_path="w.whl",
                environment=None,
                arena_revision=None,
                play=fx.fake_play_bound,
            )
        self.assertEqual(summary["plan_digest"], printed["plan_digest"])
        saved = json.loads((self.tmp / "out" / "plan.json").read_text())
        self.assertEqual(saved, printed)
        records = read_kyoku_records(
            self.tmp / "out" / "raw", event_facts_required=True
        )
        self.assertEqual(records.producer_revision, "c" * 40)

    def test_cli_reports_a_stop(self):
        with mock.patch("sys.stderr"):
            self.assertEqual(
                cli.main(["verify", "--output", str(self.tmp / "missing")]), 2
            )


_REAL = {
    name: os.environ.get(name)
    for name in (
        "LISJONG_LEARNING_ROOT",
        "LISJONG_LEARNING_WORKER",
        "LISJONG_LEARNING_MODEL",
    )
}


@unittest.skipUnless(
    all(_REAL.values()),
    "opt-in: set LISJONG_LEARNING_ROOT / _WORKER / _MODEL to a clean lisjong-learning "
    "checkout, its built worker and a synthetic model",
)
class RealWorkerConnectionTests(_Isolated):
    """実Rust worker・合成モデル・実親Policyで試験用seedの1半荘を完走させる。"""

    def test_real_worker_completes_a_hanchan_and_its_records_aggregate(self):
        root = Path(_REAL["LISJONG_LEARNING_ROOT"]).resolve()
        source = binding.LearningSource(
            root=str(root),
            commit=fx.git(root, "rev-parse", "HEAD"),
            worker=str(Path(_REAL["LISJONG_LEARNING_WORKER"]).resolve()),
            model=str(Path(_REAL["LISJONG_LEARNING_MODEL"]).resolve()),
        )
        bound = binding.bind_learning(source)
        task = runner.LearningTask(TEST_SEED, 0, source.to_document(), "unused", 5.0)
        capture, analysis, observed = runner.play_task(task, bound)
        summaries = [seat["summary"] for seat in analysis["seats"][:2]]
        self.assertEqual(
            [item["decisions"] for item in summaries],
            list(capture.policy_call_counts[:2]),
        )
        for item in summaries:
            self.assertGreater(item["model_decisions"], 0)
            self.assertEqual(item["parent_compared"], item["model_decisions"])
        for seat in observed[:2]:
            self.assertEqual(
                set(seat["worker_usage"]), {"cpu_seconds", "peak_rss_bytes"}
            )
        if sys.platform == "linux":
            with self.assertRaises(ChildProcessError):
                os.waitpid(-1, os.WNOHANG)
        written = write_kyoku_records(
            self.tmp / "raw",
            [capture],
            producer_revision="a" * 40,
            event_facts_required=True,
        )
        records = read_kyoku_records(self.tmp / "raw", event_facts_required=True)
        roles = [seat["role"] for seat in records.hanchans[0]["seats"]]
        groups = [(TEST_SEED, [(0, seat, role) for seat, role in enumerate(roles)])]
        metrics = summarize_seat_groups(records, groups)
        self.assertEqual(metrics, summarize_seat_groups(written, groups))
        self.assertIn("win_rate", metrics["kyoku_metrics"]["paired"])


if __name__ == "__main__":
    unittest.main()
