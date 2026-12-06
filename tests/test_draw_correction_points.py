"""RR points診断の契約。Policy対局をせず、手で定めた盤面と精算scriptを使用する。"""

import json
import tempfile
import unittest
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from _engine_aabb_record_fixtures import SCRIPT_X, SCRIPT_Y, play
from lisjong_engine.rules import RuleSet

from lisjong_arena.draw_correction import join as correction_join
from lisjong_arena.draw_correction import paired_run, participants
from lisjong_arena.draw_correction.analysis import analyze_correction, summarize_blocks
from lisjong_arena.draw_correction.endpoints import (
    RANK_PROTOCOL_ID,
    RR_POINTS_PROTOCOL_ID,
    rr_points_participants,
)
from lisjong_arena.draw_correction.join import DrawCorrectionJoinError, join_paired
from lisjong_arena.draw_correction.kappa import DrawCorrectionKappaError, freeze_kappa
from lisjong_arena.draw_correction.paired_run import (
    PairedRunError,
    produce_paired_split,
    read_paired_split,
    verify_paired_split,
)
from lisjong_arena.draw_correction.participants import (
    ParticipantBindingError,
    ParticipantSource,
)
from lisjong_arena.draw_correction.plan import (
    EVAL,
    TRAIN,
    DrawCorrectionPlanError,
    read_plan,
    write_plan,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    EngineAabbProtocolError,
    locked_rules,
)
from lisjong_arena.heuristic_candidate_engine_aabb.statistics import block_totals
from lisjong_arena.lisjong_engine.live_draw_capture import (
    ROW_SCHEMA,
    CapturedHanchan,
    CapturedRound,
)
from lisjong_arena.policy_catalog import (
    create_placement_aware_speed_call,
    create_placement_aware_speed_call_riichi_response_push1_wall24_fold1,
)

_REVISIONS = {"arena": "a" * 40, "engine": "b" * 40, "lisjong": "c" * 40}
_SOURCES = {
    "candidate": ParticipantSource(
        create_placement_aware_speed_call_riichi_response_push1_wall24_fold1
    ),
    "incumbent": ParticipantSource(create_placement_aware_speed_call),
}
_PLAN = dict(
    revisions=_REVISIONS,
    minimum_blocks=2,
    train_seeds=(1, 2),
    evaluation_seeds=(3, 4, 5, 6),
)


def _winning_draw(seed, placement):
    # 国士13面待ち。未見83枚のうち39枚で g=-1、他44枚はg=0。実現は1m。
    orphans = (0, 8, 9, 17, 18, 26, *range(27, 34))
    simples = [tile for tile in range(136) if tile // 4 not in orphans]
    hands = [
        [4 * category for category in orphans],
        simples[:13],
        simples[13:26],
        simples[26:39],
    ]
    seats = [
        dict(
            seat=i,
            seat_wind=wind,
            hand_tiles=hand,
            discards=[],
            melds=[],
            drawn_tile=None,
            drawn_tile_source=None,
            is_ippatsu=False,
            riichi_status="none",
            missed_ron_furiten=None,
        )
        for i, (wind, hand) in enumerate(
            zip(("east", "south", "west", "north"), hands, strict=True)
        )
    ]
    checkpoint = dict(
        seats=seats,
        dealer_seat=0,
        prevailing_wind="east",
        live_tiles_remaining=70,
        rinshan_tiles_remaining=4,
        revealed_dora_indicators=[simples[39]],
        riichi_finalizations=[],
    )
    return dict(
        schema=ROW_SCHEMA,
        identity=dict(
            seed=seed,
            placement=placement,
            round_ordinal=1,
            revision=2,
            draw_index=0,
            drawer_seat=0,
        ),
        pre_draw=dict(
            checkpoint=checkpoint, current_seat=0, phase="awaiting_draw", revision=1
        ),
        realized=dict(source="live_wall", tile=1, post_draw_checkpoint_sha256="0" * 64),
    )


def _scripted_capture(policies, *, seed, placement, on_selector_call, rules=None):
    # 配置0と5はA/B反転。全6配置が同じ精算Xなら各役の差は0。
    # 片方でのみ精算をYへ替え、1回の通常ツモを置く。対局本体は呼ばない。
    special = placement == (0 if seed % 2 else 5)
    script = SCRIPT_Y if special else SCRIPT_X
    match = play(seed, script)
    rows = (_winning_draw(seed, placement),) if special else ()
    rounds = tuple(
        CapturedRound(i + 1, len(rows) if i == 0 else 0, 0) for i in range(len(script))
    )
    return match, CapturedHanchan(seed, placement, rows, rounds)


class PointsCorrectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.plans = {}
        cls.frozen = {}
        for name, protocol in (
            ("points", RR_POINTS_PROTOCOL_ID),
            ("rank", RANK_PROTOCOL_ID),
        ):
            dest = cls.root / name
            dest.mkdir()
            plan = write_plan(
                dest / "plan.json",
                participants=rr_points_participants(),
                protocol_id=protocol,
                **_PLAN,
            )
            cls.plans[name] = plan
            with (
                patch.object(
                    participants, "measure_environment", return_value=_REVISIONS
                ),
                patch.object(
                    paired_run, "capture_live_draw_hanchan", _scripted_capture
                ),
            ):
                for split in (TRAIN, EVAL):
                    produce_paired_split(
                        dest / split,
                        plan,
                        split,
                        participants=_SOURCES,
                        access="fixture",
                        retention="temporary",
                    )
                    if split == TRAIN:
                        cls.frozen[name] = freeze_kappa(
                            dest / "kappa.json",
                            plan_path=dest / "plan.json",
                            train_path=dest / TRAIN,
                            protocol_id=protocol,
                        )

    def test_rank_artifacts_match_base_revision(self):
        # 同じ合成入力を#620変更前の4fa4976で生成して固定したSHA-256。
        root = self.root / "rank"
        plan = self.plans["rank"]
        self.assertEqual(
            plan.sha256,
            "fb7b7b98751804cfe9620ed7548fe63e5fa1a9593c8b0477e8e8d0204e7285e2",
        )
        for role, expected in (
            (TRAIN, "2fa3bc792fc6373c767e3d417d7c284da5748a21e34073df9ae62ac2777b59a6"),
            (EVAL, "bfd9b7974dc2eb68eae78bd230be52b354d7615c82723a053244487d7b78017f"),
        ):
            self.assertEqual(
                verify_paired_split(root / role, plan).manifest_sha256, expected
            )
        self.assertEqual(
            self.frozen["rank"].sha256,
            "3516cb2f45df110dc5fe172d57de87aeffbdfad9d6dd4931aa8785309753377e",
        )

    def test_hand_calculated_points_and_rank_contrasts(self):
        p = self.plans["points"]
        target = self.root / "points" / TRAIN
        split = read_paired_split(target, p)
        self.assertEqual(
            verify_paired_split(target, p).manifest_sha256, split.manifest_sha256
        )
        plus, minus = join_paired(split).blocks
        # XのE/S合計は−140+510=370、YのE/Sは820+50=870 (#513)。
        # A−Bの差は2×500内部単位。良いツモのdrawerは +44/83、
        # 他3席は −44/249 ずつ。A−Bの12席平均は +44/747。
        self.assertEqual((plus.d, minus.d), (Fraction(25, 3), Fraction(-25, 3)))
        self.assertEqual((plus.x, minus.x), (Fraction(44, 747), Fraction(-44, 747)))
        self.assertEqual(plus.drawer_corrections, (Fraction(44, 83),))
        self.assertEqual(
            [b["difference_internal"] for b in block_totals(split.rows)], [1000, -1000]
        )
        rank = join_paired(
            read_paired_split(self.root / "rank" / TRAIN, self.plans["rank"])
        ).blocks[0]
        self.assertEqual(
            (rank.d, rank.x, rank.drawer_corrections),
            (Fraction(1, 6), plus.x, (-Fraction(44, 83),)),
        )
        zero = summarize_blocks(0, [plus], bootstrap_resamples=4, bootstrap_seed=0)
        self.assertEqual(zero["mean_d_adjusted"], "25/3")
        self.assertEqual(zero["mean_d"], zero["mean_d_adjusted"])

    def test_four_seat_sum_and_zero_value(self):
        split = read_paired_split(self.root / "points" / TRAIN, self.plans["points"])
        with (
            patch.object(
                correction_join, "unit_draw_corrections", return_value=(1, 0, 0, 0)
            ),
            self.assertRaisesRegex(DrawCorrectionJoinError, "sum to zero"),
        ):
            join_paired(split)
        with patch.object(
            correction_join, "unit_draw_corrections", return_value=(0, 0, 0, 0)
        ):
            plus, minus = join_paired(split).blocks
        for block in (plus, minus):
            self.assertEqual(block.x, 0)
            result = summarize_blocks(
                7, [block], bootstrap_resamples=4, bootstrap_seed=0
            )
            self.assertEqual(result["mean_d_adjusted"], result["mean_d"])

    def _analyze(
        self,
        *,
        plan="points",
        frozen="points",
        evaluation="points",
        digest=None,
        bootstrap_seed=0,
    ):
        return analyze_correction(
            plan_path=self.root / plan / "plan.json",
            frozen_path=self.root / frozen / "kappa.json",
            frozen_sha256=digest or self.frozen[frozen].sha256,
            evaluation_path=self.root / evaluation / EVAL,
            protocol_id=RR_POINTS_PROTOCOL_ID,
            bootstrap_resamples=4,
            bootstrap_seed=bootstrap_seed,
        )

    def test_freeze_and_independent_eval(self):
        summary = self._analyze()
        self.assertEqual(
            self.frozen["points"].estimate.kappa, Fraction(25, 3) / Fraction(44, 747)
        )
        self.assertEqual(summary["ratio"]["r_exact"], "0/1")
        self.assertEqual(
            (summary["bootstrap"]["lower"], summary["bootstrap"]["upper"]), (0, 0)
        )
        self.assertEqual(summary["protocol_id"], RR_POINTS_PROTOCOL_ID)
        self.assertEqual(
            self._analyze(bootstrap_seed=1)["bootstrap"]["status"], "CI-NOT-ESTABLISHED"
        )

    def test_mixed_endpoint_and_digest_rejected(self):
        with self.assertRaises(DrawCorrectionPlanError):
            self._analyze(plan="rank")
        with self.assertRaises(DrawCorrectionKappaError):
            self._analyze(frozen="rank")
        with self.assertRaises(DrawCorrectionKappaError):
            self._analyze(digest="0" * 64)
        with self.assertRaises(PairedRunError):
            self._analyze(evaluation="rank")
        with self.assertRaises(DrawCorrectionPlanError):
            read_plan(
                self.root / "points" / "plan.json"
            )  # 既存rank入口へpointsを渡した
        with self.assertRaises(PairedRunError):
            freeze_kappa(
                self.root / "bad.json",
                plan_path=self.root / "points" / "plan.json",
                train_path=self.root / "rank" / TRAIN,
                protocol_id=RR_POINTS_PROTOCOL_ID,
            )
        self.assertFalse((self.root / "bad.json").exists())

    def test_points_capture_uses_checked_rules_and_stops_on_drift(self):
        plan = self.plans["points"]
        rules = locked_rules()

        def produce(dest):
            return produce_paired_split(
                dest,
                plan,
                TRAIN,
                participants=_SOURCES,
                access="fixture",
                retention="temporary",
            )

        with (
            patch.object(participants, "measure_environment", return_value=_REVISIONS),
            patch.object(paired_run, "locked_rules", return_value=rules),
            patch.object(
                paired_run, "capture_live_draw_hanchan", side_effect=_scripted_capture
            ) as run,
        ):
            produce(self.root / "checked-rules")
            self.assertEqual(run.call_count, 12)
            self.assertTrue(
                all(call.kwargs["rules"] is rules for call in run.call_args_list)
            )
        dest = self.root / "bad-rules"
        with (
            patch.object(participants, "measure_environment", return_value=_REVISIONS),
            patch.object(
                RuleSet, "default", return_value=replace(rules, starting_points=26000)
            ),
            patch.object(paired_run, "capture_live_draw_hanchan") as run,
            self.assertRaisesRegex(EngineAabbProtocolError, "values differ"),
        ):
            produce(dest)
        run.assert_not_called()
        self.assertFalse(dest.exists())

    def test_wrong_pair_or_split_rejected(self):
        target = self.root / "bad-plan.json"
        kwargs = dict(
            participants=rr_points_participants(),
            protocol_id=RR_POINTS_PROTOCOL_ID,
            **_PLAN,
        )
        for doc in (
            dict(kwargs, evaluation_seeds=(2,)),
            dict(
                kwargs,
                participants={
                    "candidate": kwargs["participants"]["incumbent"],
                    "incumbent": kwargs["participants"]["candidate"],
                },
            ),
        ):
            with self.assertRaises(DrawCorrectionPlanError):
                write_plan(target, **doc)
            self.assertFalse(target.exists())
        with (
            patch.object(paired_run, "capture_live_draw_hanchan") as run,
            self.assertRaises(ParticipantBindingError),
        ):
            produce_paired_split(
                self.root / "wrong-pair",
                self.plans["points"],
                TRAIN,
                participants={
                    "candidate": _SOURCES["incumbent"],
                    "incumbent": _SOURCES["candidate"],
                },
                access="fixture",
                retention="temporary",
            )
        run.assert_not_called()

    def test_missing_placement_and_tampered_plan(self):
        split = read_paired_split(self.root / "points" / TRAIN, self.plans["points"])

        with self.assertRaises(DrawCorrectionJoinError):
            join_paired(replace(split, rows=split.rows[:-1]))
        plan_doc = json.loads((self.root / "points" / "plan.json").read_bytes())
        plan_doc["value_definition"] = json.loads(
            (self.root / "rank" / "plan.json").read_bytes()
        )["value_definition"]
        target = self.root / "tampered.json"
        target.write_text(paired_run.canonical_json_text(plan_doc), encoding="utf-8")
        with self.assertRaisesRegex(DrawCorrectionPlanError, "value definition"):
            read_plan(target, protocol_id=RR_POINTS_PROTOCOL_ID)
