"""#637 Learning #22の簡易一人麻雀（C2・C0・E）の実行・観測・集計。

CIでは合成牌山（engineのseedではない）と、lisjongのPolicy契約だけを満たす偽の腕を使う。
実Learning・実Rust worker・#19のモデルは使わない（実接続は合成リハーサルで確かめる）。
seeded pathの照合だけは既存の試験用seed（``TEST_SEED``、開発・正式seedではない）を使う。
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _learning_discard_development_fixtures as discard_fx
import _learning_one_player_fixtures as fx
from lisjong_engine.legal_action import (
    AnkanLegalAction,
    DiscardLegalAction,
    KakanLegalAction,
    RiichiLegalAction,
    TsumoLegalAction,
)

from lisjong_arena import seed_registry
from lisjong_arena.learning_discard_development.binding import (
    HOST_V1,
    ONE_PLAYER_V1,
    LearningBindingError,
    LearningInterface,
    import_interface,
)
from lisjong_arena.learning_one_player_development import (
    allocation,
    binding,
    environment,
    metrics,
    runner,
)
from lisjong_arena.learning_one_player_development.environment import OnePlayerStop
from lisjong_arena.measurement_allocation_guard import AllocationGuardError

TEST_SEED = 20260824
"""``test_lisjong_engine_hanchan_integration`` と同じ試験用seed（開発・正式seedではない）。"""

RULES = environment.one_player_rules()
TENPAI_5P = [*fx.M, 9, 10, 11, 13]  # 123456789m 123p 5p（5p単騎）
SLOW = [
    *fx.M,
    9,
    10,
    fx.HAKU,
    fx.CHUN,
]  # 123456789m 12p 白 中（ツモ切りでは聴牌しない）
WINDS = [fx.EAST] * 4 + [fx.SOUTH] * 4 + [fx.WEST] * 4 + [fx.NORTH] * 4


def play(wall, arm=None, summary=None, **kwargs):
    arm = arm or fx.StubArm(**kwargs)
    summary = summary or fx.StubSummary()
    record = environment.play_start(arm, summary, wall, match_seed=None, rules=RULES)
    return record, arm, summary


class RulesAndWallTests(unittest.TestCase):
    def test_rules_drop_only_the_four_winds_abort(self):
        document = environment.rules_document(RULES)
        self.assertFalse(document["four_winds_abortive_draw_enabled"])
        self.assertEqual(
            {k for k, v in document.items() if environment.EXPECTED_RULES[k] != v},
            {"four_winds_abortive_draw_enabled"},
        )
        self.assertEqual(
            environment.document_identity(document),
            environment.ONE_PLAYER_RULES_DIGEST,
        )

    def test_synthetic_walls_are_deterministic_and_restore_the_engine(self):
        first = environment.synthetic_wall("t", 3)
        self.assertEqual(
            first.remaining_tiles, environment.synthetic_wall("t", 3).remaining_tiles
        )
        self.assertNotEqual(
            first.remaining_tiles, environment.synthetic_wall("t", 4).remaining_tiles
        )
        play(first)
        self.assertIs(
            environment._match_state.create_round_wall, environment.create_round_wall
        )

    def test_a_seeded_start_uses_and_checks_the_seed_wall(self):
        wall = environment.seed_wall(TEST_SEED)
        record = environment.play_start(
            fx.StubArm(), fx.StubSummary(), wall, match_seed=TEST_SEED, rules=RULES
        )
        self.assertGreaterEqual(record["draws"], 1)
        other = environment.synthetic_wall("t", 0)
        with self.assertRaisesRegex(OnePlayerStop, "bound wall"):
            environment.play_start(
                fx.StubArm(), fx.StubSummary(), other, match_seed=TEST_SEED, rules=RULES
            )
        with mock.patch.object(
            environment._match_state, "create_round_wall", lambda p: wall
        ):
            with self.assertRaisesRegex(OnePlayerStop, "replaced"):
                environment.play_start(
                    fx.StubArm(),
                    fx.StubSummary(),
                    wall,
                    match_seed=TEST_SEED,
                    rules=RULES,
                )


class RoundTests(unittest.TestCase):
    def test_tenhou_is_a_dealt_tenpai_tsumo_on_the_first_draw(self):
        record, _, summary = play(fx.crafted_wall(TENPAI_5P, [13]))
        self.assertTrue(record["dealt_engine_tenpai"])
        self.assertEqual(record["dealt_shanten"], 0)
        self.assertEqual(record["actions"], ["t"])
        self.assertEqual(record["first_riichi_legal"], 1)
        self.assertEqual(record["first_tsumo_legal"], 1)
        self.assertEqual(record["riichi_legal_tsumo_chosen"], 1)
        win = record["win"]
        self.assertEqual((win["draw"], win["tenhou"], win["riichi"]), (1, True, False))
        self.assertEqual(win["points"], 48000)
        self.assertEqual(summary.decisions, record["decisions"])
        self.assertEqual(metrics.r10(record), 1)

    def test_riichi_is_two_stage_pays_the_stick_and_scores_incidental_yaku(self):
        wall = fx.crafted_wall(TENPAI_5P, [fx.HAKU, 13], dora=fx.EAST, ura=12)
        record, arm, _ = play(wall)
        self.assertEqual(record["actions"], ["r", f"d{fx.HAKU}g", "t"])
        self.assertEqual(
            record["declaration"], {"draw": 1, "unseen": 3, "wait_kinds": [13]}
        )
        self.assertTrue(record["accepted"])
        win = record["win"]
        self.assertTrue(win["double_riichi"] and win["ippatsu"] and win["riichi"])
        self.assertEqual(win["ura"], 2)  # 裏ドラ表示牌4p -> 5p（手の5p 2枚）
        declaration, accepted = arm.contexts[1], arm.contexts[2]
        self.assertTrue(
            all(type(a).__name__ == "DiscardAction" for a in declaration.legal_actions)
        )
        self.assertEqual(accepted.input.players[0].score, 24000)
        self.assertEqual(accepted.input.round.riichi_sticks, 1)
        self.assertEqual(metrics.net_income(record), win["points"])

    def test_a_declared_riichi_without_a_win_loses_the_stick(self):
        draws = [*WINDS, 11, fx.S[8]]
        record, _, _ = play(fx.crafted_wall(SLOW, draws), plan={18: fx.HAKU})
        self.assertEqual(record["first_riichi_legal"], 17)
        self.assertEqual(record["declaration"]["draw"], 17)
        self.assertEqual(record["declaration"]["wait_kinds"], [fx.CHUN])
        self.assertTrue(record["accepted"])
        self.assertIsNone(record["win"])
        self.assertEqual(record["draws"], 18)
        self.assertEqual(metrics.net_income(record), -1000)
        self.assertEqual(metrics.r10(record), 0)

    def test_the_eighteenth_draw_allows_no_riichi_but_counts_a_tenpai_discard(self):
        draws = [*WINDS, fx.S[8], 11]
        record, _, _ = play(fx.crafted_wall(SLOW, draws), plan={18: fx.HAKU})
        self.assertIsNone(record["first_riichi_legal"])
        self.assertEqual(record["first_tenpai_discard"], 18)
        self.assertEqual(record["first_tenpai_after_discard"], 18)
        self.assertIsNone(record["declaration"])
        self.assertEqual(record["decisions"], 18)

    def test_all_waits_visible_and_four_held_copies_agree_with_lisjong(self):
        others = {(1, 1): fx.CHUN, (1, 2): fx.CHUN, (1, 3): fx.CHUN}
        record, _, _ = play(
            fx.crafted_wall(SLOW, [fx.EAST, 11], others=others),
            plan={2: fx.HAKU, 3: fx.HAKU},
        )
        self.assertEqual(
            record["declaration"], {"draw": 2, "unseen": 0, "wait_kinds": [fx.CHUN]}
        )
        # 1111m: the only wait of 111m + 1m would be a fifth 1m (neither side counts it)
        hand = [0, 0, 0, 0, *fx.P[3:9], 18, 19, 20]
        record, _, _ = play(fx.crafted_wall(hand, [22]), plan={2: 0})
        self.assertEqual(record["declaration"]["wait_kinds"], [22])

    def test_seven_pairs_and_thirteen_orphans_declarations(self):
        pairs = [0, 0, 1, 1, 11, 11, 12, 12, 22, 22, 23, 23, 24]
        record, _, _ = play(fx.crafted_wall(pairs, [fx.HAKU, 24], dora=fx.EAST))
        self.assertEqual(record["declaration"]["wait_kinds"], [24])
        self.assertIsNotNone(record["win"])
        orphans = [0, 8, 9, 17, 18, 26, *range(27, 34)]
        record, _, _ = play(fx.crafted_wall(orphans, [4, fx.CHUN], dora=13))
        self.assertEqual(
            record["declaration"]["wait_kinds"], [0, 8, 9, 17, 18, 26, *range(27, 34)]
        )
        self.assertEqual(record["declaration"]["unseen"], 52 - 13)
        self.assertGreaterEqual(record["win"]["points"], 48000)

    def test_discards_map_to_the_smallest_physical_tile_of_the_public_tile(self):
        hand = [(4, True), 4, 4, *fx.P[0:9], fx.HAKU]  # 赤5m 5m 5m 123456789p 白
        record, _, _ = play(
            fx.crafted_wall(hand, [4, *WINDS[:5]]), riichi=False, plan={1: 4, 2: 4}
        )
        self.assertEqual(record["actions"][:2], ["d4", "d4"])
        with self.assertRaisesRegex(OnePlayerStop, "canonical tile"):
            self._mapping_mismatch()

    def _mapping_mismatch(self):
        wall = fx.crafted_wall([(4, True), 4, 4, *fx.P[0:9], fx.HAKU], [4])
        match, round_state = environment._start_round(wall, None, RULES)
        round_state.draw(environment.ARM_SEAT)
        hand = sorted(
            t.id
            for t in round_state.hand_tiles(environment.ARM_SEAT)
            if t.tile_type.id == 4 and not t.is_red
        )
        drawn = round_state.drawn_tile_id
        largest = max(i for i in hand if i != drawn)
        tile = next(
            t for t in round_state.hand_tiles(environment.ARM_SEAT) if t.id == largest
        )
        descriptor = _descriptor(tile, tsumogiri=False)
        environment._require_mapping(
            DiscardLegalAction(largest), descriptor, round_state
        )

    def test_the_information_boundary_hides_the_future_wall(self):
        wall = environment.synthetic_wall("boundary", 0)
        live = list(wall.remaining_tiles)
        later = 52 + 4 * 6  # 親の第7自摸
        live[later], live[later + 4] = live[later + 4], live[later]
        swapped = environment.Wall(live, wall.dead_wall_tiles)
        _, first, _ = play(wall)
        _, second, _ = play(swapped)
        self.assertEqual(first.contexts[:6], second.contexts[:6])
        self.assertNotEqual(first.contexts, second.contexts)

    def test_the_same_wall_gives_the_same_record(self):
        wall = environment.synthetic_wall("determinism", 1)
        self.assertEqual(play(wall)[0], play(wall)[0])

    def test_arm_failures_propagate(self):
        with self.assertRaisesRegex(RuntimeError, "synthetic arm failure"):
            play(environment.synthetic_wall("t", 0), fail_at=3)


def _descriptor(tile, *, tsumogiri):
    from lisjong_engine.action_descriptor import DiscardActionDescriptor
    from lisjong_engine.public_state import PublicTile

    return DiscardActionDescriptor(PublicTile(tile.tile_type, tile.is_red), tsumogiri)


class CheckTests(unittest.TestCase):
    def round_state(self, drawn=7, melds=()):
        return SimpleNamespace(drawn_tile_id=drawn, melds=lambda seat: melds)

    def test_stage_sets_follow_the_learning_contract(self):
        state = self.round_state()
        discard, other = DiscardLegalAction(7), DiscardLegalAction(9)
        environment._require_stage_set(
            "turn", (discard, other, RiichiLegalAction(), TsumoLegalAction()), state
        )
        environment._require_stage_set("declaration", (discard, other), state)
        environment._require_stage_set("accepted", (discard, TsumoLegalAction()), state)
        stops = [
            ("declaration", (discard, RiichiLegalAction()), state),
            ("accepted", (discard, other), state),
            ("accepted", (other,), state),
            ("turn", (discard, KakanLegalAction(9)), state),
            ("turn", (RiichiLegalAction(),), state),
            ("turn", (discard,), self.round_state(drawn=None)),
            ("turn", (discard,), self.round_state(melds=("meld",))),
            (
                "accepted",
                (discard, AnkanLegalAction((0, 1, 2, 3)), RiichiLegalAction()),
                state,
            ),
        ]
        for stage, actions, round_state in stops:
            with self.subTest(stage=stage, actions=actions):
                with self.assertRaises(OnePlayerStop):
                    environment._require_stage_set(stage, actions, round_state)

    def test_declaration_mismatches_stop(self):
        wall = fx.crafted_wall(TENPAI_5P, [fx.HAKU, 13])
        for name, value in (("effective_tile_types", ()), ("ukeire_count", 99)):
            with self.subTest(name=name):
                with mock.patch.object(environment, name, lambda *a, v=value: v):
                    with self.assertRaisesRegex(OnePlayerStop, "declaration"):
                        play(wall)

    def test_the_riichi_stick_matches_the_declaration_both_ways(self):
        declaration = {"draw": 3}
        environment._require_riichi_stick(True, -1000, declaration)
        environment._require_riichi_stick(False, 0, None)
        for accepted, paid, declared in (
            (False, 0, declaration),
            (True, -1000, None),
            (True, 0, declaration),
            (False, -1000, None),
        ):
            with self.subTest(accepted=accepted, paid=paid, declared=declared):
                with self.assertRaisesRegex(OnePlayerStop, "riichi stick"):
                    environment._require_riichi_stick(accepted, paid, declared)

    def test_rounds_that_end_otherwise_stop(self):
        with self.assertRaisesRegex(OnePlayerStop, "tsumo"):
            environment._win_record(None, 1, False)


class MetricsTests(unittest.TestCase):
    def test_value_speed_and_semantic_classes_on_their_boundaries(self):
        cases = [
            ((0.1, 300.0), "value_superior"),
            ((0.0, 300.0), "value_noninferior"),
            ((-249.9, 0.0), "value_noninferior"),
            ((-249.9, -0.1), "value_deficit_within_margin"),
            ((-250.0, -0.1), "value_inconclusive"),
            ((-400.0, -250.1), "value_deficit_beyond_margin"),
            ((-400.0, -250.0), "value_inconclusive"),
        ]
        for ci, expected in cases:
            self.assertEqual(metrics.value_class(*ci), expected, ci)
        speed = [
            ((-0.0299, 0.1), "speed_noninferior"),
            ((-0.03, 0.1), "speed_inconclusive"),
            ((-0.2, -0.0301), "speed_deficit_beyond_margin"),
            ((-0.2, -0.03), "speed_inconclusive"),
        ]
        for ci, expected in speed:
            self.assertEqual(metrics.speed_class(*ci), expected, ci)
        semantic = [
            (((0.1, 9.0), (-0.0299, 0.1)), "semantic_gain"),
            (((0.0, 9.0), (-0.0299, 0.1)), "semantic_inconclusive"),
            (((0.1, 9.0), (-0.03, 0.1)), "semantic_inconclusive"),
            (((-9.0, -0.1), (-0.0299, 0.1)), "semantic_loss"),
            (((-9.0, 0.0), (-0.2, -0.0301)), "semantic_loss"),
            (((-9.0, 0.0), (-0.2, -0.03)), "semantic_inconclusive"),
        ]
        for (income, r10), expected in semantic:
            self.assertEqual(metrics.semantic_class(income, r10), expected)

    def test_every_recommendation_branch_in_table_order(self):
        cases = [
            (
                ("value_superior", "speed_noninferior", "semantic_loss"),
                "c2_value_without_speed_loss",
            ),
            (
                ("value_noninferior", "speed_noninferior", "semantic_gain"),
                "c2_matches_reference",
            ),
            (
                ("value_noninferior", "speed_noninferior", "semantic_inconclusive"),
                "c2_comparable_without_semantic_gain",
            ),
            (
                ("value_deficit_within_margin", "speed_noninferior", "semantic_gain"),
                "c2_small_value_deficit",
            ),
            (
                ("value_deficit_beyond_margin", "speed_noninferior", "semantic_gain"),
                "c2_below_reference",
            ),
            (
                ("value_superior", "speed_deficit_beyond_margin", "semantic_gain"),
                "c2_below_reference",
            ),
            (("value_superior", "speed_inconclusive", "semantic_gain"), "inconclusive"),
            (
                ("value_inconclusive", "speed_noninferior", "semantic_gain"),
                "inconclusive",
            ),
            (
                ("value_deficit_within_margin", "speed_inconclusive", "semantic_gain"),
                "inconclusive",
            ),
        ]
        for args, expected in cases:
            self.assertEqual(metrics.recommendation(*args), expected, args)
        self.assertEqual(
            {expected for _, expected in cases}, set(metrics.RECOMMENDATIONS)
        )

    def record(self, points=0, r10_draw=None, actions=("d0",), declaration=None):
        win = (
            None
            if not points
            else {
                "double_riichi": False,
                "draw": 5,
                "ippatsu": False,
                "points": points,
                "riichi": False,
                "tenhou": False,
                "ura": 0,
            }
        )
        return {
            "accepted": False,
            "actions": list(actions),
            "declaration": declaration,
            "decisions": len(actions),
            "draws": 18 if not points else 5,
            "first_riichi_legal": r10_draw,
            "first_tenpai_after_discard": None,
            "first_tenpai_discard": r10_draw,
            "first_tsumo_legal": None,
            "riichi_legal_tsumo_chosen": 0,
            "win": win,
        }

    def starts(self, values):
        return [
            {
                "arms": {arm: self.record(*values[arm][i]) for arm in metrics.ARMS},
                "dealt_engine_tenpai": False,
                "dealt_shanten": i % 7,
                "index": i,
                "repeated": False,
                "seed": None,
            }
            for i in range(len(values["E"]))
        ]

    def analyses(self, starts):
        return [
            {
                arm: fx.StubSummary(arm).document()
                | {
                    "decisions": s["arms"][arm]["decisions"],
                    "stages": {
                        "declaration": 0,
                        "riichi": 0,
                        "turn": s["arms"][arm]["decisions"],
                    },
                    "reasons": {
                        **fx.StubSummary().document()["reasons"],
                        "late_turn": s["arms"][arm]["decisions"],
                    },
                }
                for arm in metrics.ARMS
            }
            for s in starts
        ]

    def test_identical_arms_have_a_zero_width_interval_and_null_conditional_means(self):
        same = [(0, None), (0, 4), (0, 11)]
        starts = self.starts({arm: same for arm in metrics.ARMS})
        result = metrics.summarize(starts, self.analyses(starts))
        pair = result["pairs"]["C2-E"]
        self.assertEqual(
            (pair["income"]["interval_lower"], pair["income"]["interval_upper"]),
            (0.0, 0.0),
        )
        self.assertEqual(
            result["classification"],
            {
                "recommendation": "c2_comparable_without_semantic_gain",
                "semantic": "semantic_inconclusive",
                "speed": "speed_noninferior",
                "speed_slower_within_margin": False,
                "value": "value_noninferior",
            },
        )
        arm = result["arms"]["E"]
        self.assertIsNone(arm["win_points_mean"])
        self.assertIsNone(arm["declaration"]["unseen_mean"])
        self.assertEqual(arm["r10_count"], 1)
        self.assertEqual(arm["curves"]["riichi_legal"][3], 1)
        self.assertEqual(arm["curves"]["riichi_legal"][17], 2)
        self.assertEqual(pair["divergence"]["starts"], 0)

    def test_paired_values_discordance_and_divergence(self):
        values = {
            "C2": [(8000, 3), (0, 12), (1000, None)],
            "C0": [(0, 3), (0, 12), (0, None)],
            "E": [(0, 12), (0, 2), (0, None)],
        }
        starts = self.starts(values)
        starts[0]["arms"]["E"]["actions"] = ["d0", "d5"]
        starts[0]["arms"]["C2"]["actions"] = ["d0", "d6"]
        result = metrics.summarize(starts, self.analyses(starts))
        pair = result["pairs"]["C2-E"]
        self.assertAlmostEqual(pair["income"]["mean_delta"], 3000.0)
        self.assertEqual(pair["r10_discordant"], {"left_only": 1, "right_only": 1})
        self.assertEqual(pair["divergence"], {"first_decision": {"2": 1}, "starts": 1})
        self.assertEqual(result["arms"]["C2"]["win_points_mean"], 4500.0)
        with self.assertRaises(metrics.MetricsError):
            metrics.summarize(starts[:1], self.analyses(starts[:1]))


class BindingTests(unittest.TestCase):
    def setUp(self):
        for name in [
            n for n in sys.modules if n == "adapters" or n.startswith("adapters.")
        ]:
            del sys.modules[name]
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def checkout(self, version=ONE_PLAYER_V1.version):
        root = self.tmp / "learning"
        (root / "adapters").mkdir(parents=True)
        (root / "adapters" / "host_one_player.py").write_text(
            f"INTERFACE_VERSION = {version!r}\n"
            f"SUMMARY_SCHEMA = {ONE_PLAYER_V1.summary_schema!r}\n"
            "ARMS = ('C2', 'C0', 'E')\n"
        )
        (root / ".gitignore").write_text("**/__pycache__/\n*.pyc\n")
        discard_fx.git(root, "init", "-q")
        discard_fx.git(root, "add", "-A")
        discard_fx.git(root, "commit", "-q", "-m", "fake learning")
        files = {}
        for name in ("worker", "c0", "c2"):
            files[name] = self.tmp / name
            files[name].write_bytes(name.encode())
        return binding.OnePlayerSource(
            root=str(root),
            commit=discard_fx.git(root, "rev-parse", "HEAD"),
            worker=str(files["worker"]),
            c0_model=str(files["c0"]),
            c2_model=str(files["c2"]),
            reference=None,
        )

    def expected(self, source):
        return {
            **binding.rehearsal_identity(
                binding.hashlib.sha256(b"worker").hexdigest(), b"c0", b"c2"
            ),
            "adapters_tree": discard_fx.git(
                Path(source.root), "rev-parse", "HEAD:adapters"
            ),
            "commit": source.commit,
        }

    def test_binds_the_exact_identity_through_the_allowlist(self):
        source = self.checkout()
        bound = binding.bind_one_player(source, self.expected(source))
        self.assertEqual(bound.models, {"C0": b"c0", "C2": b"c2"})
        self.assertEqual(bound.host.__name__, "adapters.host_one_player")

    def test_any_identity_drift_is_rejected(self):
        source = self.checkout()
        expected = self.expected(source)
        for key in ("worker_sha256", "c2_model_sha256", "commit", "adapters_tree"):
            with self.subTest(key=key):
                for name in [n for n in sys.modules if n.startswith("adapters")]:
                    del sys.modules[name]
                with self.assertRaisesRegex(LearningBindingError, key):
                    binding.bind_one_player(source, {**expected, key: "0" * 40})

    def test_other_versions_and_non_allowlisted_interfaces_are_rejected(self):
        source = self.checkout(version="lisjong-learning-one-player-host-v2")
        with self.assertRaisesRegex(LearningBindingError, "version"):
            binding.bind_one_player(source, self.expected(source))
        lookalike = LearningInterface(
            *map(str, (HOST_V1.module, HOST_V1.version, HOST_V1.summary_schema))
        )
        with self.assertRaisesRegex(LearningBindingError, "allowlist"):
            import_interface(source.root, lookalike)

    def test_source_documents_fail_closed(self):
        good = fx.FAKE_SOURCE
        self.assertEqual(binding.parse_source(good).to_document(), good)
        for broken in (
            {**good, "root": "relative"},
            {**good, "commit": "abc"},
            {**good, "extra": 1},
            {**good, "reference": 3},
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
            "allocation_timestamp": "2026-12-13T00:00:00Z",
        }
        fields.update(overrides)
        document = seed_registry.new_ledger()
        document["allocations"] = [seed_registry.build_allocation_record(**fields)]
        path = Path(tmp) / f"ledger-{len(list(Path(tmp).iterdir()))}.json"
        seed_registry.write_ledger(path, seed_registry.validate_ledger(document))
        return path, document["allocations"][0]["allocation_identity"]

    def test_only_a_reserved_allocation_of_the_executing_revisions_authorizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, identity = self.ledger(tmp)
            binding_document = allocation.authorize(path, identity, "a" * 40)
            self.assertEqual(binding_document["state"], seed_registry.RESERVED)
            allocation.require_still_reserved(path, binding_document, "a" * 40)
            for overrides, revision in (
                ({"protocol_revision": "b" * 40}, "a" * 40),
                ({}, "b" * 40),
                ({"state": seed_registry.COMMITTED}, "a" * 40),
                ({"provenance_reference": "other"}, "a" * 40),
                ({"seeds": allocation.SEEDS[:-1] + (642_000,)}, "a" * 40),
            ):
                with self.subTest(overrides=overrides, revision=revision):
                    other, other_identity = self.ledger(tmp, **overrides)
                    with self.assertRaises(AllocationGuardError):
                        allocation.authorize(other, other_identity, revision)

    def test_the_proposed_range_is_ordered_and_free_of_known_used_seeds(self):
        self.assertEqual(len(allocation.SEEDS), 5000)
        self.assertEqual(list(allocation.SEEDS), sorted(allocation.SEEDS))
        allocation.guard.check_population(allocation.preset())
        self.assertEqual(allocation.collisions(seed_registry.DEFAULT_LEDGER_PATH), [])


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_run_publishes_once_and_verify_rederives(self):
        plan = fx.rehearsal_plan(count=4)
        result, reason = runner.run_plan(plan, self.tmp / "out", play=fx.fake_play)
        self.assertIsNone(reason)
        self.assertEqual(result["arm_starts"], 3 * 4 + 4)
        self.assertEqual(result["determinism"]["identical_repeats"], 4)
        self.assertEqual(runner.verify_output(self.tmp / "out"), result)
        starts = (self.tmp / "out" / "starts.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(s)["index"] for s in starts], [0, 1, 2, 3])
        observations = json.loads((self.tmp / "out" / "observations.json").read_text())
        self.assertEqual(observations["arm_starts"], 16)
        self.assertEqual(observations["extrapolation"]["arm_starts"], 15050)
        with self.assertRaises(FileExistsError):
            runner.run_plan(plan, self.tmp / "out", play=fx.fake_play)

    def test_verify_rejects_tampered_outputs(self):
        runner.run_plan(fx.rehearsal_plan(count=3), self.tmp / "out", play=fx.fake_play)
        for name, edit in (
            ("result.json", lambda s: s.replace('"starts": 3', '"starts": 4')),
            ("starts.jsonl", lambda s: s.replace('"draws":18', '"draws":17', 1)),
            ("analysis.jsonl", lambda s: s.replace('"late_turn":', '"in_g":0,"x":', 1)),
            ("starts.jsonl", lambda s: "\n".join(s.splitlines()[:2]) + "\n"),
            ("plan.json", lambda s: s.replace('"count": 3', '"count": 2')),
            (
                "observations.json",
                lambda s: s.replace('"arm_starts": 12', '"arm_starts": 13'),
            ),
            (
                "observations.json",
                lambda s: s.replace('"plan_digest": "', '"plan_digest": "0', 1),
            ),
        ):
            with self.subTest(name=name):
                copy = self.tmp / f"copy-{name}"
                shutil.copytree(self.tmp / "out", copy, dirs_exist_ok=False)
                path = copy / name
                path.write_text(edit(path.read_text()))
                with self.assertRaises((runner.OnePlayerRunError, ValueError)):
                    runner.verify_output(copy)
                shutil.rmtree(copy)

    def test_verify_rejects_missing_or_extra_files(self):
        runner.run_plan(fx.rehearsal_plan(count=3), self.tmp / "out", play=fx.fake_play)
        extra = self.tmp / "extra"
        shutil.copytree(self.tmp / "out", extra)
        (extra / "starts.jsonl.orig").write_text("")
        missing = self.tmp / "missing"
        shutil.copytree(self.tmp / "out", missing)
        (missing / "observations.json").unlink()
        for copy in (extra, missing):
            with self.subTest(copy=copy.name):
                with self.assertRaisesRegex(runner.OnePlayerRunError, "published set"):
                    runner.verify_output(copy)

    def test_a_direct_production_run_is_refused_before_any_start(self):
        plan = {
            **fx.rehearsal_plan(count=2),
            "mode": "production",
            "starts": {"allocation_identity": "0" * 64},
        }
        played = []

        def play(task):
            played.append(task)
            raise AssertionError("must not play")

        revision = plan["arena_revision"]
        for ledger, expected in (
            (None, "live ledger"),
            (seed_registry.DEFAULT_LEDGER_PATH, "allocation"),
        ):
            with self.subTest(expected=expected):
                output = self.tmp / expected.replace(" ", "-")
                with (
                    mock.patch.object(runner, "parse_plan", lambda value: value),
                    mock.patch.object(
                        runner, "require_clean_arena_head", return_value=revision
                    ),
                    mock.patch.object(
                        runner, "require_merged_arena_revision", side_effect=lambda r: r
                    ),
                    self.assertRaisesRegex(runner.OnePlayerRunError, expected),
                ):
                    runner.run_plan(plan, output, ledger_path=ledger, play=play)
                self.assertEqual(played, [])
                self.assertFalse(output.exists())
        with (
            mock.patch.object(runner, "parse_plan", lambda value: value),
            mock.patch.object(
                runner, "require_clean_arena_head", return_value="f" * 40
            ),
            mock.patch.object(
                runner, "require_merged_arena_revision", side_effect=lambda r: r
            ),
            self.assertRaisesRegex(runner.OnePlayerRunError, "planned revision"),
        ):
            runner.run_plan(
                plan,
                self.tmp / "moved",
                ledger_path=seed_registry.DEFAULT_LEDGER_PATH,
                play=play,
            )
        self.assertEqual(played, [])

    def test_records_over_the_size_limit_stop(self):
        with mock.patch.dict(runner.LIMITS, {"records_bytes": 1500}):
            plan = fx.rehearsal_plan(count=4)
            self.assertEqual(plan["execution"]["records_bytes"], 1500)
            output = self.tmp / "big"
            result, reason = runner.run_plan(plan, output, play=fx.fake_play)
        self.assertIsNone(result)
        self.assertEqual(reason, "the records exceeded the size limit")
        self.assertFalse((output / "result.json").exists())

    def test_a_failure_or_drift_stops_without_a_result(self):
        for play, expected in (
            (fx.fake_play_failure, "synthetic start failure"),
            (fx.fake_play_drifted, "environment differs"),
        ):
            with self.subTest(expected=expected):
                output = self.tmp / expected.replace(" ", "-")
                result, reason = runner.run_plan(
                    fx.rehearsal_plan(count=5), output, play=play
                )
                self.assertIsNone(result)
                self.assertIn(expected, reason)
                self.assertFalse((output / "result.json").exists())
                stopped = json.loads((output / "stopped.json").read_text())
                self.assertEqual(stopped["reason"], reason)
                with self.assertRaisesRegex(runner.OnePlayerRunError, "stopped"):
                    runner.verify_output(output)

    def test_a_non_deterministic_repeat_stops(self):
        calls = []

        class HandDiscards(fx.StubArm):
            def choose_action(self, decision):
                self.contexts.append(decision)
                return next(
                    a
                    for a in decision.legal_actions
                    if type(a).__name__ == "DiscardAction" and not a.tsumogiri
                )

        def create(arm, **kwargs):
            calls.append(arm)
            return HandDiscards() if len(calls) == 4 else fx.StubArm()

        bound = SimpleNamespace(
            **{
                **vars(fx.FAKE_BOUND),
                "host": SimpleNamespace(GateSummary=fx.StubSummary, create_arm=create),
            }
        )
        task = runner._tasks(fx.rehearsal_plan(count=2))[0]
        with self.assertRaisesRegex(OnePlayerStop, "repeated E run differs"):
            runner.play_bound_start(task, bound, fx.FAKE_ENVIRONMENT)

    def test_learning_analysis_relations_are_checked(self):
        document = fx.StubSummary("E").document() | {"decisions": 3}
        document["stages"] = {"declaration": 0, "riichi": 0, "turn": 3}
        document["reasons"] = {**document["reasons"], "late_turn": 3}
        runner._check_analysis(document, 3, "E")
        for broken in (
            {**document, "decisions": 2},
            {**document, "arm": "C2"},
            {**document, "reentries": 1},
            {**document, "stages": {"declaration": 0, "riichi": 0, "turn": 2}},
            {**document, "schema": "other"},
        ):
            with self.assertRaises(OnePlayerStop):
                runner._check_analysis(broken, 3, "E")

    def test_plans_fail_closed(self):
        plan = fx.rehearsal_plan()
        self.assertEqual(runner.parse_plan(plan), plan)
        with self.assertRaisesRegex(runner.OnePlayerRunError, "digest"):
            runner.parse_plan({**plan, "plan_digest": "0" * 64})
        for edit in (
            {"mode": "production"},
            {"protocol": {**plan["protocol"], "starts": 9}},
            {"execution": {**plan["execution"], "wall_seconds": 1}},
            {"starts": {"count": 4}},
        ):
            with self.subTest(edit=sorted(edit)):
                payload = {
                    k: v for k, v in {**plan, **edit}.items() if k != "plan_digest"
                }
                edited = {**payload, "plan_digest": runner.document_identity(payload)}
                with self.assertRaises(runner.OnePlayerRunError):
                    runner.parse_plan(edited)
        with self.assertRaises(runner.OnePlayerRunError):
            fx.rehearsal_plan(workers=0)
        with self.assertRaises(runner.OnePlayerRunError):
            fx.rehearsal_plan(count=1)

    def test_rehearsal_models_are_valid_learning_model_lines(self):
        models = runner.rehearsal_models()
        self.assertTrue(models["C0"].startswith(b"discard-batch-local-v1 "))
        self.assertTrue(models["C2"].startswith(b"discard-batch-semantic-v1 "))
        for model in models.values():
            self.assertLessEqual(len(model), 1024)
            self.assertEqual(model.count(b"\n"), 1)
        self.assertEqual(len(models["C0"].split()), 9)
        self.assertEqual(len(models["C2"].split()), 20)


if __name__ == "__main__":
    unittest.main()
