"""段階Aの計画・判定・実行・検査（lisbun/lisjong-project#155 T1）。

対局は合成した半荘で、botもsystemdも使わない。``StageProcessTest`` だけは、ブロックごとの
processを本当に作る。棋力の確認ではない。
"""

import contextlib
import copy
import dataclasses
import io
import json
import math
import shutil
import statistics
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import _miai_teacher_stage_fixtures as fakes
from _engine_aabb_protocol_fixtures import WHEEL_PATH
from _miai_teacher_fixtures import BOT, MEASURED
from _miai_teacher_stage_fixtures import (
    EVIDENCE,
    LEDGER,
    MEASURED_PLAN,
    OWNER,
    RECORD,
    SEEDS,
    allocation,
    ledger_of,
    match_plan,
    os_limits,
    outside,
)

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import canonical_json_text, sha256_bytes
from lisjong_arena.heuristic_candidate_engine_aabb.executor import RunStopped
from lisjong_arena.heuristic_candidate_engine_aabb.lock import EngineAabbLockError
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    EngineAabbProtocolError,
)
from lisjong_arena.miai_teacher import __main__ as command
from lisjong_arena.miai_teacher import stage_a, stage_a_plan, stage_a_verdict
from lisjong_arena.miai_teacher.block import BlockArtifactError, run_block
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.stage_a import (
    measurement_evidence,
    read_stage,
    run_stage,
)
from lisjong_arena.miai_teacher.stage_a_plan import (
    plan_from_document,
    start_problems,
    workers_for,
)
from lisjong_arena.miai_teacher.stage_a_verdict import judge

MIB = 1024**2
GIB = 1024**3
STOPPED = {"plan.json", "started.json", "blocks", "outcome"}


def points(*values: float) -> list[int]:
    """D（pt）を、内部単位の差に直す。"""
    return [round(value * 120) for value in values]


class VerdictTest(unittest.TestCase):
    def test_the_quantile_is_that_of_39_degrees_of_freedom(self):
        degrees = stage_a_verdict.BLOCKS - 1
        scale = math.exp(
            math.lgamma((degrees + 1) / 2) - math.lgamma(degrees / 2)
        ) / math.sqrt(degrees * math.pi)

        def density(x):
            return scale * (1 + x * x / degrees) ** (-(degrees + 1) / 2)

        # Simpson則。0からtまでの面積が0.475になる
        n, t = 2_000, stage_a_verdict.T_QUANTILE
        area = density(0) + density(t)
        area += sum((4 if i % 2 else 2) * density(i * t / n) for i in range(1, n))
        self.assertAlmostEqual(area * t / n / 3, 0.475, places=12)

    def test_the_interval_uses_the_blocks_as_the_only_sample(self):
        values = points(*(x - 10 for x in range(40)))
        result = judge(values)
        numbers = [value / 120 for value in values]
        half = 2.0226909200368 * statistics.stdev(numbers) / math.sqrt(40)
        self.assertAlmostEqual(result["mean_d"], 9.5)
        self.assertAlmostEqual(result["sd"], statistics.stdev(numbers))
        self.assertAlmostEqual(result["lower"], 9.5 - half)
        self.assertAlmostEqual(result["upper"], 9.5 + half)

    def test_the_rules_are_applied_from_the_top(self):
        for name, differences, label in (
            ("equal", points(0) * 40, "NO-GO"),
            # 差はあるが、最小効果に届かない。GOの条件も満たすが、NO-GOが先
            ("small but certain", points(2.5) * 40, "NO-GO"),
            ("just below the effect", [359] * 40, "NO-GO"),
            ("exactly the effect", [360] * 40, "GO"),
            ("strong", points(20, 4) * 20, "GO"),
            ("weak", points(-20, -4) * 20, "NO-GO"),
            ("unclear", points(30, -28) * 20, "INCONCLUSIVE"),
        ):
            with self.subTest(name=name):
                self.assertEqual(judge(differences)["label"], label)

    def test_only_the_planned_number_of_blocks_is_judged(self):
        for values in ([360] * 39, [360] * 41, [3.0] * 40, [True] * 40):
            with self.subTest(count=len(values)), self.assertRaises(ValueError):
                judge(values)


class PlanTest(unittest.TestCase):
    def _rejects(self, message, make):
        kinds = (ValueError, EngineAabbProtocolError, seed_registry.SeedRegistryError)
        with self.assertRaisesRegex(kinds, message):
            make()

    def test_parallelism_follows_from_the_memory_limits(self):
        for teacher, process, workers in (
            (1 * GIB, GIB // 2, 4),
            (2 * GIB, GIB // 2, 2),
            (4 * GIB, 1 * GIB, 1),
            # ちょうど12 GiBは収まる。親のprocessも数える
            (4 * GIB, 2 * GIB, 1),
            (1 * GIB, 819 * MIB, 4),
            (1 * GIB, 820 * MIB, 3),
        ):
            with self.subTest(teacher=teacher, process=process):
                self.assertEqual(workers_for(teacher, process), workers)
        self._rejects("does not fit", lambda: workers_for(4 * GIB, 2 * GIB + MIB))

    def test_a_measurement_uses_each_development_seed_twice(self):
        plan = MEASURED_PLAN
        self.assertEqual(plan.seeds, (472_005, 472_006) * 2)
        self.assertEqual((plan.workers, plan.arena_bytes), (4, 5 * GIB // 2))
        self.assertEqual((plan.wall_seconds, plan.play_seconds), (7_200, 6_900))
        late = dataclasses.replace(plan, spent_seconds=28_000)
        self.assertEqual(late.wall_seconds, 800)
        for changes, message in (
            ({"seeds": SEEDS[:4]}, "development seeds"),
            ({"seeds": plan.seeds[:2]}, "development seeds"),
            ({"allocation": {}}, "no allocation"),
            ({"evidence": EVIDENCE}, "no evidence"),
            ({"run_kind": "other"}, "run kind"),
            ({"owner_issue": "lisbun/lisjong#1"}, "owner_issue"),
            ({"process_bytes": GIB // 2 + 1}, "mebibytes"),
            ({"process_bytes": 0}, "mebibytes"),
            ({"process_bytes": 0.5}, "integers"),
            ({"spent_seconds": -1}, "integers"),
            ({"spent_seconds": 28_500}, "no time"),
        ):
            with self.subTest(changes=changes):
                self._rejects(message, lambda: dataclasses.replace(plan, **changes))

    def test_the_limits_of_the_bot_leave_time_to_stop(self):
        for changes, message in (
            ({"reply_seconds": 29.0}, "reply limit"),
            ({"start_seconds": 131.0}, "stop in time"),
        ):
            limits = dataclasses.replace(BOT.limits, **changes)
            teacher = dataclasses.replace(BOT, limits=limits)
            with self.subTest(changes=changes):
                self._rejects(
                    message, lambda: dataclasses.replace(MEASURED_PLAN, teacher=teacher)
                )

    def test_the_opponent_is_the_stable_policy_of_the_environment(self):
        policy = MEASURED_PLAN.policy
        self.assertEqual(policy.policy_identity, "placement-aware-speed-call")
        self.assertEqual(policy.behavior_configuration, {})
        provenance = MEASURED["arena"]["provenance"]
        self.assertEqual(policy.lisjong_revision, provenance["lisjong_revision"])

    def test_a_match_starts_only_when_everything_fits(self):
        def problems(**changes):
            spent = {"spent_seconds": 0, "spent_bytes": 0, "workers": 4}
            spent.update({x: changes.pop(x) for x in spent if x in changes})
            return start_problems({**EVIDENCE, **changes}, **spent)

        self.assertEqual(problems(), [])
        # 速さ：4並列で1判断0.3秒ちょうどまで。3並列なら0.225秒まで
        for workers, limit in ((4, 300_000_000), (3, 225_000_000), (1, 75_000_000)):
            with self.subTest(workers=workers):
                quick = {"longest_block_milliseconds": 1, "workers": workers}
                self.assertEqual(problems(cpu_microseconds=limit, **quick), [])
                self.assertEqual(
                    problems(cpu_microseconds=limit + 1, **quick),
                    ["the teacher is too slow"],
                )
        # 時間：使った時間 + 見込み × 1.2 が、8時間ちょうどまで
        # 見込みは 10回 × 最も遅いブロック + 20 × 読み直し
        time_only = {"collect_milliseconds": 0, "spent_seconds": 4_800}
        self.assertEqual(
            problems(longest_block_milliseconds=2_000_000, **time_only), []
        )
        self.assertEqual(
            problems(longest_block_milliseconds=2_000_001, **time_only),
            ["the estimate does not fit in the time limit"],
        )
        self.assertEqual(
            problems(
                longest_block_milliseconds=2_000_000,
                collect_milliseconds=1,
                spent_seconds=4_800,
            ),
            ["the estimate does not fit in the time limit"],
        )
        # 保存量：使った分 + 見込み × 1.2 が、20 GBちょうどまで
        self.assertEqual(problems(bytes=10**9, spent_bytes=8 * 10**9), [])
        self.assertEqual(
            problems(bytes=10**9, spent_bytes=8 * 10**9 + 1),
            ["the estimate does not fit in the storage limit"],
        )

    def test_fewer_parallel_blocks_need_more_rounds(self):
        for workers, rounds in ((4, 10), (3, 14), (2, 20), (1, 40)):
            expected = stage_a_plan.estimate(EVIDENCE, workers)
            self.assertEqual(expected["milliseconds"], rounds * 600_000 + 20 * 1_000)

    def test_a_match_is_bound_to_its_measurement_and_its_seeds(self):
        plan = match_plan()
        self.assertEqual(plan.wall_seconds, 28_800 - 700)
        binding = plan.allocation
        other = dataclasses.replace(BOT.limits, tasks=9)
        for changes, message in (
            ({"evidence": None}, "evidence"),
            ({"evidence": {**EVIDENCE, "more": 1}}, "evidence"),
            ({"teacher": dataclasses.replace(BOT, limits=other)}, "other conditions"),
            ({"process_bytes": GIB // 4}, "other conditions"),
            ({"spent_seconds": 699}, "do not include"),
            ({"spent_bytes": 999_999}, "do not include"),
            ({"evidence": {**EVIDENCE, "cpu_microseconds": 10**9}}, "too slow"),
            ({"seeds": SEEDS[:39]}, "exactly 40"),
            ({"seeds": (*SEEDS[:39], 472_005)}, "outside the registry"),
            ({"seeds": (*SEEDS[:39], SEEDS[0])}, "repeat"),
            ({"seeds": (*SEEDS[:39], 1)}, "membership"),
            ({"allocation": None}, "binding"),
            ({"allocation": {**binding, "seed_domain": "other-v1"}}, "another seed"),
        ):
            with self.subTest(changes=list(changes), message=message):
                self._rejects(message, lambda: match_plan(**changes))

    def test_every_block_is_bound_to_the_plan(self):
        plan = match_plan()
        specs = [plan.block_spec(index) for index in range(40)]
        self.assertEqual([spec.seed for spec in specs], list(SEEDS))
        self.assertEqual({spec.plan_digest for spec in specs}, {plan.digest})
        # 聞き直す配置は順に変わり、全部の席の組を確かめる
        self.assertEqual(
            [spec.replay_placements for spec in specs[:7]],
            [(0,), (1,), (2,), (3,), (4,), (5,), (0,)],
        )
        # 計画に束ねたブロックは、単独では実行できない
        with self.assertRaisesRegex(ValueError, "part of its plan"):
            run_block("/nowhere", specs[0], wheel_path=WHEEL_PATH)
        with self.assertRaisesRegex(ValueError, "development seeds"):
            dataclasses.replace(specs[0], plan_digest=None)

    def test_a_saved_plan_is_read_only_with_the_same_bot_and_rules(self):
        for plan in (MEASURED_PLAN, match_plan()):
            document = json.loads(canonical_json_text(plan.to_document()))
            self.assertEqual(plan_from_document(document, BOT).digest, plan.digest)
            other = dataclasses.replace(BOT, identity="another")
            for value, teacher in (
                (document, other),
                ({**document, "schema": "v0"}, BOT),
                ({**document, "criteria": {}}, BOT),
                ({**document, "limits": {**document["limits"], "workers": 3}}, BOT),
                ({**document, "more": 1}, BOT),
                ({x: v for x, v in document.items() if x != "limits"}, BOT),
            ):
                with self.assertRaises(ValueError):
                    plan_from_document(value, teacher)


class StageCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.destination = self.parent / "stage"

    def _names(self, directory=None):
        return {item.name for item in (directory or self.destination).iterdir()}

    def _stops(self, *, names=STOPPED):
        """停止した保存先には、結果が無いこと。停止の理由を返す。"""
        self.assertEqual(self._names(), names)
        outcome = self.destination / "outcome"
        self.assertEqual(self._names(outcome), {"stopped.json"})
        document = json.loads((outcome / "stopped.json").read_text(encoding="utf-8"))
        self.assertEqual(self._names(self.parent), {"stage"})
        return document["stops"]


class StageProcessTest(StageCase):
    """ブロックごとに、本当のprocessを作る。"""

    def _run(self, player, plan=MEASURED_PLAN, **changes):
        with outside(plan, player, **changes) as owners:
            return run_stage(self.destination, plan, wheel_path=WHEEL_PATH), owners

    def _fails(self, player, reason, **changes):
        with self.assertRaises(TeacherStop) as caught:
            self._run(player, **changes)
        self.assertEqual(caught.exception.reason, reason)
        return self._stops()

    def test_a_measurement_reports_costs_and_never_the_points(self):
        stage, owners = self._run(fakes.synthetic_block)
        self.assertEqual(len(set(owners)), 4)
        self.assertEqual(
            set(stage.summary),
            {"fast_enough", "plan_digest", "run_id", "run_kind", "schema", "teacher"},
        )
        self.assertTrue(stage.summary["fast_enough"])
        self.assertEqual(
            self._names(self.destination / "blocks"), {"00", "01", "02", "03"}
        )
        self.assertEqual(
            read_stage(
                self.destination, MEASURED_PLAN, receipt_sha256=stage.receipt_sha256
            ),
            stage,
        )
        evidence = measurement_evidence(MEASURED_PLAN, stage)
        self.assertEqual(
            evidence["longest_block_milliseconds"],
            max(stage.timing["blocks_milliseconds"]),
        )
        self.assertGreater(evidence["bytes"], 10_000)
        seconds = -(-evidence["wall_milliseconds"] // 1_000)
        plan = match_plan(
            evidence=evidence, spent_seconds=seconds, spent_bytes=evidence["bytes"]
        )
        self.assertEqual(plan.evidence["receipt_sha256"], stage.receipt_sha256)
        with self.assertRaisesRegex(ValueError, "measurement of this plan"):
            measurement_evidence(plan, stage)

    def test_one_stopped_block_stops_the_others_and_starts_no_more(self):
        plan = match_plan()
        with (
            outside(plan, fakes.one_stops) as owners,
            self.assertRaises(TeacherStop) as caught,
        ):
            run_stage(self.destination, plan, wheel_path=WHEEL_PATH, ledger=LEDGER)
        self.assertEqual(caught.exception.reason, "illegal_action")
        self.assertEqual(len(owners), 4)
        # 動いていたほかの3つは合図を受け取り、残りの36ブロックは始まらない
        self.assertEqual(self._names(self.destination / "blocks"), {"00", "02", "03"})
        stops = self._stops()
        self.assertEqual([item["reason"] for item in stops], ["illegal_action"])
        self.assertEqual(stops[0]["context"]["block"], 1)

    def test_a_dead_block_process_is_a_stop(self):
        stops = self._fails(fakes.one_dies, "block_process_died")
        self.assertEqual(stops[0]["detail"], "exit code 7")

    def test_a_block_that_does_not_listen_is_killed(self):
        begun = time.monotonic()
        self._fails(fakes.one_never_listens, "illegal_action", STOP_SECONDS=1)
        self.assertLess(time.monotonic() - begun, 30)

    def test_bots_that_cannot_be_removed_are_reported_with_the_first_error(self):
        def remains(_owner, _seconds):
            raise TeacherStop("recovery_unconfirmed", "still there")

        stops = self._fails(
            fakes.one_stops, "recovery_unconfirmed", remove_units=remains
        )
        self.assertEqual(
            [item["reason"] for item in stops],
            ["illegal_action", "recovery_unconfirmed"],
        )

    def test_two_runs_of_a_seed_must_be_the_same_game(self):
        stops = self._fails(fakes.one_differs, "nondeterministic_reply")
        self.assertIn("seed 472005", stops[0]["detail"])


def in_process(root, plan, budget, _started, wheel_path):
    """``_play_blocks`` の代わり。processを作らずに、合成したブロックを順に保存する。"""
    answers = []
    for index in range(len(plan.seeds)):
        block = fakes.synthetic_block(
            root / stage_a.block_name(index),
            plan.block_spec(index),
            wheel_path=wheel_path,
            check=lambda: None,
        )
        answers.append((block.receipt_sha256, 1_000 + index, 2_048))
    return answers


class MatchTest(StageCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.plan = match_plan()
        cls.saved = Path(temporary.name, "saved")
        with outside(cls.plan, None, _play_blocks=in_process):
            cls.stage = run_stage(
                cls.saved, cls.plan, wheel_path=WHEEL_PATH, ledger=LEDGER
            )

    def _copy(self) -> Path:
        shutil.copytree(self.saved, self.destination)
        return self.destination

    def _read(self, path, *, plan=None, receipt=None):
        return read_stage(
            path,
            plan or self.plan,
            receipt_sha256=receipt or self.stage.receipt_sha256,
        )

    def _rejects(self, path, message, **options):
        with self.assertRaisesRegex(BlockArtifactError, message):
            self._read(path, **options)

    def _run(self, plan=None, *, ledger=LEDGER, player=in_process, **changes):
        plan = plan or self.plan
        with outside(plan, None, **{"_play_blocks": player, **changes}):
            return run_stage(
                self.destination, plan, wheel_path=WHEEL_PATH, ledger=ledger
            )

    def test_forty_blocks_are_judged_and_can_be_checked_again(self):
        self.assertEqual(self._read(self.saved), self.stage)
        summary = self.stage.summary
        self.assertEqual([item["seed"] for item in summary["blocks"]], list(SEEDS))
        # 合成した半荘は、seedが3の倍数の時だけ教師が1,000点相当（1,000 / 120 pt）負ける
        expected = [-1_000 if seed % 3 == 0 else 0 for seed in SEEDS]
        self.assertEqual(
            [item["difference_internal"] for item in summary["blocks"]], expected
        )
        self.assertEqual(summary["verdict"], judge(expected))
        self.assertEqual(summary["verdict"]["label"], "NO-GO")
        self.assertTrue(summary["fast_enough"])
        # 副指標の母数は、全240半荘の両者の席
        metrics = summary["metrics"]
        self.assertEqual(metrics["blocks"], 40)
        ranks = metrics["rank_distribution"]
        self.assertEqual([sum(ranks[role].values()) for role in "AB"], [480, 480])
        for name in ("win_rate", "deal_in_rate", "mean_rank"):
            self.assertEqual(
                len(metrics["kyoku_metrics"]["paired"][name]["per_seed"]), 40
            )
        for name in ("win_hand_points_per_win", "deal_in_hand_points_per_deal_in"):
            self.assertIn(name, metrics["kyoku_metrics"]["conditional"])

    def test_missing_extra_and_swapped_blocks_are_rejected(self):
        blocks = self._copy() / "blocks"
        (blocks / "39").rename(self.parent / "39")
        self._rejects(self.destination, "missing or unexpected blocks")
        (self.parent / "39").rename(blocks / "40")
        self._rejects(self.destination, "missing or unexpected blocks")
        (blocks / "40").rename(blocks / "39")
        self._read(self.destination)
        (blocks / "extra").mkdir()
        self._rejects(self.destination, "missing or unexpected blocks")
        (blocks / "extra").rmdir()
        for source, target in (("00", "x"), ("01", "00"), ("x", "01")):
            (blocks / source).rename(blocks / target)
        self._rejects(self.destination, "another run started here")

    def test_a_block_of_another_run_of_the_same_plan_is_rejected(self):
        blocks = self._copy() / "blocks"
        shutil.rmtree(blocks / "05")
        fakes.synthetic_block(
            blocks / "05",
            self.plan.block_spec(5),
            wheel_path=WHEEL_PATH,
            check=lambda: None,
        )
        self._rejects(self.destination, "the receipt is different")

    def test_changed_results_are_rejected(self):
        outcome = self._copy() / "outcome"
        originals = {item.name: item.read_bytes() for item in outcome.iterdir()}

        def restore():
            for name, data in originals.items():
                (outcome / name).write_bytes(data)

        for name in originals:
            with self.subTest(name=name):
                (outcome / name).write_bytes(originals[name] + b" ")
                self._rejects(self.destination, "receipt")
                restore()

        # 判定と受領記録をそろえて書き換えても、別に残した受領記録か、集計のやり直しで見つかる
        summary = json.loads(originals["summary.json"])
        summary["verdict"]["label"] = "GO"
        text = canonical_json_text(summary)
        receipt = json.loads(originals["receipt.json"])
        receipt["summary_sha256"] = sha256_bytes(text.encode())
        (outcome / "summary.json").write_text(text, encoding="utf-8")
        forged = canonical_json_text(receipt)
        (outcome / "receipt.json").write_text(forged, encoding="utf-8")
        self._rejects(self.destination, "the receipt is different")
        self._rejects(
            self.destination,
            "the summary differs",
            receipt=sha256_bytes(forged.encode()),
        )
        restore()

        self._rejects(self.destination, "receipt is different", receipt="0" * 64)
        later = match_plan(spent_seconds=701)
        self._rejects(self.destination, "the plan is different", plan=later)
        (self.destination / "more").write_text("x", encoding="utf-8")
        self._rejects(self.destination, "unexpected artifact files")

    def test_a_destination_is_used_only_once(self):
        self._copy()
        with self.assertRaises(FileExistsError):
            self._run()
        self._read(self.destination)

    def test_nothing_is_played_when_a_start_condition_is_missing(self):
        used = ledger_of(allocation(state=seed_registry.COMMITTED))
        retired = ledger_of(allocation(state=seed_registry.RETIRED))
        another = allocation(owner_issue="lisbun/lisjong-arena#901")
        overlap = allocation(
            population="another", seed_domain="riichienv-4p-red-single-v1"
        )
        wrong = os_limits(self.plan)
        for name, changes, message in (
            ("used", {"ledger": used}, "used_seeds"),
            ("retired", {"ledger": retired}, "not active"),
            ("another owner", {"ledger": ledger_of(another)}, "not uniquely present"),
            ("overlap", {"ledger": ledger_of(RECORD, overlap)}, "collide"),
            ("no ledger", {"ledger": None}, "seed allocation authority invalid"),
            ("revision", {"_live_head": lambda: "a" * 40}, "another Arena revision"),
            (
                "environment",
                {"measure_environment": lambda _: {**MEASURED, "host": {}}},
                "environment_mismatch",
            ),
            ("bots", {"teacher_units": lambda: ["x.service"]}, "leftover_bots"),
            (
                "memory",
                {"probe_os_limits": lambda: {**wrong, "memory_max_bytes": None}},
                "memory.max",
            ),
            (
                "time",
                {"probe_os_limits": lambda: {**wrong, "runtime_max_seconds": None}},
                "RuntimeMaxSec",
            ),
            (
                "space",
                {"shutil": mock.Mock(disk_usage=lambda _: mock.Mock(free=1))},
                "not enough free space",
            ),
        ):
            player = mock.Mock(side_effect=AssertionError("played"))
            kinds = (TeacherStop, EngineAabbLockError, RunStopped)
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(kinds, message),
            ):
                self._run(player=player, **changes)
            player.assert_not_called()
            self._stops(names=STOPPED - {"blocks"})
            shutil.rmtree(self.destination)

    def test_a_change_during_the_run_publishes_nothing(self):
        heads = iter([self.plan.arena_revision, "a" * 40])
        with self.assertRaisesRegex(TeacherStop, "another Arena revision"):
            self._run(_live_head=lambda: next(heads))
        self._stops()

    def test_a_result_that_is_late_is_not_published(self):
        def late(root, plan, budget, started, wheel_path):
            answers = in_process(root, plan, budget, started, wheel_path)
            budget._wall = 0
            return answers

        with self.assertRaisesRegex(TeacherStop, "time_limit"):
            self._run(player=late)
        self._stops()


class BudgetTest(StageCase):
    def _play(self, plan, budget):
        root = self.destination / "blocks"
        root.mkdir(parents=True)
        started = (time.monotonic(), time.time())
        with outside(plan, fakes.one_stops):
            return stage_a._play_blocks(root, plan, budget, started, WHEEL_PATH)

    def test_no_block_starts_after_the_time_limit(self):
        budget = mock.Mock(remaining=mock.Mock(return_value=0))
        context = mock.Mock(side_effect=AssertionError("started"))
        with (
            mock.patch.object(
                stage_a.multiprocessing.context.SpawnContext, "Process", context
            ),
            self.assertRaisesRegex(TeacherStop, "time_limit"),
        ):
            self._play(MEASURED_PLAN, budget)

    def test_the_storage_limit_covers_what_was_used_before(self):
        plan = match_plan(spent_bytes=stage_a_plan.STORAGE_BYTES - 20_000_000)
        budget = mock.Mock(remaining=mock.Mock(return_value=100))
        with (
            mock.patch.object(stage_a, "stored_bytes", return_value=20_000_001),
            mock.patch.object(stage_a, "wait", return_value=[]),
            self.assertRaisesRegex(TeacherStop, "storage_limit"),
        ):
            self._play(plan, budget)

    def test_every_reason_to_stop_reaches_the_block(self):
        signalled, stop = stage_a.multiprocessing.Pipe(duplex=False)
        self.addCleanup(signalled.close)
        budget = mock.Mock(remaining=mock.Mock(return_value=1))
        check = stage_a._stop_check(signalled, budget)
        check()
        budget.remaining.return_value = 0
        with self.assertRaisesRegex(TeacherStop, "time_limit"):
            check()
        # 合図も、親の終了も、書込み側が閉じることで伝わる。何度でも読める
        stop.close()
        for _ in range(2):
            with self.assertRaisesRegex(TeacherStop, "another block or the parent"):
                check()


class CommandTest(StageCase):
    def _main(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(command.main([str(item) for item in arguments]), 0)
        return json.loads(output.getvalue())

    def test_the_commands_go_from_the_measurement_to_the_plan_of_the_match(self):
        bot = {
            "identity": BOT.identity,
            "argv": list(BOT.argv),
            "files": [dataclasses.asdict(item) for item in BOT.files],
            "system_files": [dataclasses.asdict(item) for item in BOT.system_files],
            "limits": dataclasses.asdict(BOT.limits),
        }
        paths = {
            name: self.parent / f"{name}.json"
            for name in ("bot", "measurement", "match", "ledger", "broken")
        }
        paths["bot"].write_text(json.dumps(bot), encoding="utf-8")
        seed_registry.write_ledger(paths["ledger"], LEDGER)
        self.assertEqual(command.read_bot(str(paths["bot"])), BOT)
        broken = copy.deepcopy(bot)
        broken["limits"].pop("tasks")
        paths["broken"].write_text(json.dumps(broken), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "description of the bot"):
            command.read_bot(str(paths["broken"]))

        with mock.patch.object(command, "measure_environment", return_value=MEASURED):
            made = self._main(
                *("plan-measurement", "--bot", paths["bot"], "--wheel", WHEEL_PATH),
                *("--owner-issue", OWNER, "--output", paths["measurement"]),
                *("--process-mebibytes", 512, "--spent-seconds", 0),
                *("--spent-bytes", 0),
            )
        self.assertEqual(made["plan_digest"], MEASURED_PLAN.digest)
        self.assertEqual(
            made["scope"],
            "systemd-run --user --scope -p MemoryMax=2621440K -p MemorySwapMax=0 "
            "-p OOMPolicy=kill -p RuntimeMaxSec=7200",
        )
        common = ("--bot", paths["bot"], "--plan", paths["measurement"])
        with (
            outside(MEASURED_PLAN, None, _play_blocks=in_process),
            mock.patch.object(command.signal, "signal") as handler,
        ):
            done = self._main(
                *("run", *common, "--wheel", WHEEL_PATH, "--output", self.destination)
            )
        # 停止の依頼は、片付けのための終了に変わり、2度目からは無視する
        handler.assert_called_once()
        with (
            mock.patch.object(command.signal, "signal") as again,
            self.assertRaises(SystemExit),
        ):
            handler.call_args.args[1]()
        again.assert_called_once_with(command.signal.SIGTERM, command.signal.SIG_IGN)
        self.assertTrue(done["fast_enough"])
        receipt = done["receipt_sha256"]
        self.assertEqual(
            self._main(
                *("verify", *common, "--receipt", receipt),
                *("--stage", self.destination),
            ),
            done,
        )
        made = self._main(
            *("plan-match", "--bot", paths["bot"], "--owner-issue", OWNER),
            *("--measurement-plan", paths["measurement"]),
            *("--measurement", self.destination, "--measurement-receipt", receipt),
            *("--ledger", paths["ledger"]),
            *("--allocation", RECORD["allocation_identity"]),
            *("--spent-seconds", 60, "--spent-bytes", 10**8),
            *("--output", paths["match"]),
        )
        self.assertEqual((made["workers"], made["wall_seconds"]), (4, 28_740))
        document = json.loads(paths["match"].read_text(encoding="utf-8"))
        plan = plan_from_document(document, BOT)
        self.assertEqual(plan.seeds, SEEDS)
        self.assertEqual(plan.evidence["receipt_sha256"], receipt)


if __name__ == "__main__":
    unittest.main()
