"""lisjong-arena#647 HB0 adapterのfocused tests。

すべてwholly syntheticなfixtureだけを使い、Pilotの実データ・RiichiLabのlog・
未開封の評価データは読まない。期待値はproducerとは別に手で数えた値、または
fixture内の独立な計算で定義する。
"""

from __future__ import annotations

import dataclasses
import enum
import gzip
import hashlib
import io
import json
import os
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import _riichilab_hb0_feasibility_fixtures as fx
import test_riichilab_downstream_qualification as downstream_tests
from _riichilab_downstream_qualification_fixtures import (
    DEFAULT_HANDS,
    PLAIN_HAND_C,
    PLAIN_HAND_D,
    all_action_families_game,
    ankan,
    chi,
    dahai,
    end_game,
    end_kyoku,
    hora,
    none,
    pon,
    reach,
    ryukyoku,
    simple_game,
    start_game,
    start_kyoku,
    tsumo,
)
from lisjong.belief import SCALE, tile_type_index
from lisjong.policy_contract import Wind
from lisjong.policy_contract.seat import Seat
from lisjong.policy_contract.tile import Tile, TileCategory, TileType

from lisjong_arena.phase2_training_anchor import structural_wait as wait_module
from lisjong_arena.phase2_training_anchor.structural_wait import (
    OpponentIdentity,
    StructuralWaitUnavailableReason,
    structural_wait_for_hand,
    structural_wait_with_mechanisms_for_hand,
)
from lisjong_arena.riichilab_downstream_qualification import qualification
from lisjong_arena.riichilab_downstream_qualification.replay import replay_game
from lisjong_arena.riichilab_hb0_feasibility import __main__ as runner
from lisjong_arena.riichilab_hb0_feasibility import aggregate, manifest, raw_reader
from lisjong_arena.riichilab_hb0_feasibility.aggregate import (
    Hb0Aggregate,
    check_game,
    evaluate_support_guide,
)
from lisjong_arena.riichilab_hb0_feasibility.enumerator import enumerate_decisions
from lisjong_arena.riichilab_hb0_feasibility.guards import (
    GAME_BYTE_CAP,
    ByteBudget,
    Hb0Stop,
    strict_json_loads,
)
from lisjong_arena.riichilab_hb0_feasibility.manifest import (
    PILOT176,
    Stage,
    load_selection,
    ordered_digest,
)
from lisjong_arena.riichilab_hb0_feasibility.raw_reader import (
    bounded_gunzip,
    parse_strict_jsonl,
    read_game,
)

_ALL = {Seat(index): 100 + index for index in range(4)}
_BIG = 64 * 1024 * 1024


def _temp_dir(test: unittest.TestCase) -> Path:
    handle = tempfile.TemporaryDirectory()
    test.addCleanup(handle.cleanup)
    # 祖先にlinkがあるとpath検査がSTOPするため、実pathへ解決して使う。
    return Path(handle.name).resolve()


def _tiles(spec: str) -> tuple[Tile, ...]:
    """`123m45s7z`形式。`0`は赤5、`z`は1-7が東南西北白發中。"""
    categories = {
        "m": TileCategory.MANZU,
        "p": TileCategory.PINZU,
        "s": TileCategory.SOUZU,
        "z": TileCategory.HONOR,
    }
    tiles = []
    digits = ""
    for char in spec:
        if char.isdigit():
            digits += char
            continue
        for digit in digits:
            rank = 5 if digit == "0" else int(digit)
            tiles.append(Tile(TileType(categories[char], rank), is_red=digit == "0"))
        digits = ""
    return tuple(tiles)


def _index(spec: str) -> int:
    return tile_type_index(_tiles(spec)[0].tile_type)


def _identity() -> OpponentIdentity:
    return OpponentIdentity(seat=Seat(1), wind=Wind.SOUTH, viewer_relative_offset=1)


def _ones(table) -> set[int]:
    return {index for index, value in enumerate(table) if value}


# ---------------------------------------------------------------------------
# #203の既定挙動が変わらないこと（golden回帰）とopt-in seam
# ---------------------------------------------------------------------------

_NEW_FIELDS = {"anchor", "wait_mechanisms"}
# 変更前のcode（Arena 5fac89d）で、下のcanonical serializerにより計算した値。
_PRE_CHANGE_REPLAY_GOLDEN = {
    "all_families": "6c5b0ca1db3de0c6d06e8cefb46826510abb9a9b27dbbe3df1f69e7b2f60093d",
    "simple": "c8a5f64b356d7a97f74ada3f7b1a27819d2d97002abc6c9cf2c9bedfc151b138",
    "multi_ron": "7123539720738a074801188d13af10b9d33404788673617d7a998484cee388ac",
}
_PRE_CHANGE_REPORT_GOLDEN = (
    "cddf8e177773b68e8dc79162541682456d50c0722f3c7c527966df31bbcfaa37"
)


def _canon(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        out = {}
        for field in dataclasses.fields(value):
            item = getattr(value, field.name)
            if field.name in _NEW_FIELDS:
                if item is not None:
                    raise AssertionError(f"{field.name} must stay None by default")
                continue
            out[field.name] = _canon(item)
        return {type(value).__name__: out}
    if isinstance(value, enum.Enum):
        return f"{type(value).__name__}.{value.name}"
    if isinstance(value, (list, tuple)):
        return [_canon(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _canon(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if value is None or isinstance(value, (bool, int, str)):
        return value
    return repr(value)


def _digest(value) -> str:
    text = json.dumps(_canon(value), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _multi_ron_game() -> list[dict]:
    return [
        start_game(),
        start_kyoku(),
        tsumo(0, "5mr"),
        dahai(0, "5mr", tsumogiri=True),
        none(3),
        tsumo(1, "1p"),
        dahai(1, "1p", tsumogiri=True),
        hora(2, 1, "1p"),
        hora(3, 1, "1p"),
        end_kyoku(),
        end_game(),
    ]


def _pass_then_pon_game() -> list[dict]:
    """seat0の2mにseat2が明示pass、seat3がポン（record 3〜8）。"""
    return [
        start_game(),
        start_kyoku(),
        tsumo(0, "5mr"),
        dahai(0, "2m"),
        none(2),
        pon(3, 0, "2m", ["2m", "2m"]),
        dahai(3, "5s"),
        tsumo(0, "N"),
        dahai(0, "N", tsumogiri=True),
        ryukyoku(),
        end_kyoku(),
        end_game(),
    ]


def _strip(decisions):
    return tuple(
        dataclasses.replace(
            decision,
            anchor=None,
            hidden=dataclasses.replace(
                decision.hidden,
                rows=tuple(
                    dataclasses.replace(row, wait_mechanisms=None)
                    for row in decision.hidden.rows
                ),
            ),
        )
        for decision in decisions
    )


class DefaultBehaviorRegressionTests(unittest.TestCase):
    def test_default_replay_matches_the_pre_change_golden(self) -> None:
        games = {
            "all_families": all_action_families_game(),
            "simple": simple_game(),
            "multi_ron": _multi_ron_game(),
        }
        for name, events in games.items():
            with self.subTest(name=name):
                result = replay_game(events, game_id=name, target_seats=_ALL)
                self.assertEqual(_digest(result), _PRE_CHANGE_REPLAY_GOLDEN[name])

    def test_203_report_matches_the_pre_change_golden(self) -> None:
        snapshot = downstream_tests._snapshot_for(
            {"game-a": [(126, 0), (120, 2)], "game-b": [(294, 1)]}
        )
        directory = _temp_dir(self)
        cache = downstream_tests._build_local_cache(
            directory,
            {
                "game-a": fx.gzip_events(all_action_families_game()),
                "game-b": fx.gzip_events(simple_game()),
            },
            snapshot,
        )
        with (
            mock.patch.object(
                qualification, "EXPECTED_CORPUS_IDENTITY", cache["corpus_identity"]
            ),
            mock.patch.object(
                qualification, "EXPECTED_MANIFEST_SHA256", cache["manifest_sha256"]
            ),
        ):
            report = qualification.qualify_local_corpus(snapshot, directory)
        value = report.to_value()
        value.pop("generated_at")
        text = json.dumps(value, sort_keys=True, separators=(",", ":"))
        self.assertEqual(
            hashlib.sha256(text.encode()).hexdigest(), _PRE_CHANGE_REPORT_GOLDEN
        )

    def test_opt_in_changes_only_the_new_fields(self) -> None:
        for events in (all_action_families_game(), _multi_ron_game()):
            default = replay_game(events, game_id="g", target_seats=_ALL)
            opted = replay_game(
                events,
                game_id="g",
                target_seats=_ALL,
                record_anchors=True,
                include_wait_mechanisms=True,
            )
            self.assertTrue(default.replayable)
            self.assertEqual(_strip(opted.decisions), default.decisions)
            self.assertTrue(all(decision.anchor for decision in opted.decisions))

    def test_opt_in_flags_must_be_bools(self) -> None:
        with self.assertRaises(TypeError):
            replay_game(simple_game(), game_id="g", target_seats=_ALL, record_anchors=1)
        with self.assertRaises(TypeError):
            replay_game(
                simple_game(), game_id="g", target_seats=_ALL, include_wait_mechanisms=1
            )

    def test_multi_ron_and_pass_share_the_pre_response_prefix(self) -> None:
        result = replay_game(
            _multi_ron_game(), game_id="g", target_seats=_ALL, record_anchors=True
        )
        anchors = [
            (
                a.record_index,
                int(a.actor),
                a.applied_prefix_length,
                a.response_batch_start,
            )
            for a in (decision.anchor for decision in result.decisions)
        ]
        self.assertEqual(
            anchors,
            [
                (3, 0, 3, None),
                (4, 3, 4, 4),
                (6, 1, 6, None),
                (7, 2, 7, 7),
                (8, 3, 7, 7),
            ],
        )

    def test_call_after_explicit_pass_uses_the_batch_prefix(self) -> None:
        result = replay_game(
            _pass_then_pon_game(), game_id="g", target_seats=_ALL, record_anchors=True
        )
        self.assertTrue(result.replayable)
        anchors = [
            (a.record_index, a.applied_prefix_length, a.response_batch_start)
            for a in (decision.anchor for decision in result.decisions)
        ]
        self.assertEqual(
            anchors, [(3, 3, None), (4, 4, 4), (5, 4, 4), (6, 6, None), (8, 8, None)]
        )


# ---------------------------------------------------------------------------
# 待ち形のopt-in診断（lisjong canonical semantics）
# ---------------------------------------------------------------------------


class WaitMechanismDiagnosticTests(unittest.TestCase):
    def _mechanisms(self, spec: str):
        wait, mechanisms = structural_wait_with_mechanisms_for_hand(
            _identity(), _tiles(spec), ()
        )
        plain = structural_wait_for_hand(_identity(), _tiles(spec), ())
        self.assertEqual(wait, plain)
        self.assertEqual(mechanisms.union(), wait.mask)
        return wait, mechanisms

    def test_ryanmen_low_and_high_sides(self) -> None:
        wait, mechanisms = self._mechanisms("123406m789p11s45s")
        self.assertEqual(_ones(wait.mask), {_index("3s"), _index("6s")})
        self.assertEqual(_ones(mechanisms.ryanmen_low_side), {_index("3s")})
        self.assertEqual(_ones(mechanisms.ryanmen_high_side), {_index("6s")})
        self.assertFalse(any(mechanisms.tanki) or any(mechanisms.kanchan))

    def test_kanchan_penchan_shanpon_tanki(self) -> None:
        cases = {
            "123m456m789p11s46s": ("kanchan", {"5s"}),
            "123m456m789p99s12s": ("penchan", {"3s"}),
            "123m456m789p11s99s": ("shanpon", {"1s", "9s"}),
            "123m456m789p111s9s": ("tanki", {"9s"}),
        }
        for spec, (name, tiles) in cases.items():
            with self.subTest(spec=spec):
                wait, mechanisms = self._mechanisms(spec)
                expected = {_index(tile) for tile in tiles}
                self.assertEqual(_ones(getattr(mechanisms, name)), expected)
                self.assertEqual(_ones(wait.mask), expected)

    def test_chiitoitsu_is_tanki_and_kokushi_is_separate(self) -> None:
        _, seven_pairs = self._mechanisms("112233m4455p66s7z")
        self.assertEqual(_ones(seven_pairs.tanki), {_index("7z")})
        self.assertFalse(any(seven_pairs.kokushi))
        wait, kokushi = self._mechanisms("19m19p19s1234567z")
        self.assertEqual(len(_ones(kokushi.kokushi)), 13)
        self.assertEqual(_ones(wait.mask), _ones(kokushi.kokushi))
        self.assertFalse(any(kokushi.tanki))

    def test_noten_is_all_zero_and_unstable_size_is_unavailable(self) -> None:
        wait, mechanisms = self._mechanisms("13579m13579p147s")
        self.assertFalse(any(wait.mask))
        wait, mechanisms = structural_wait_with_mechanisms_for_hand(
            _identity(), _tiles("123m456m789p11s456s"), ()
        )
        self.assertIsNone(mechanisms)
        self.assertIs(
            wait.unavailable_reason, StructuralWaitUnavailableReason.UNSTABLE_HAND_SIZE
        )

    def _fake_belief(self, **overrides):
        zero = (0,) * 34
        fields = {
            "wait_probability_raw": zero,
            "tanki_wait_probability_raw": zero,
            "shanpon_wait_probability_raw": zero,
            "kanchan_wait_probability_raw": zero,
            "penchan_wait_probability_raw": zero,
            "ryanmen_low_side_probability_raw": zero,
            "ryanmen_high_side_probability_raw": zero,
            "kokushi_wait_probability_raw": zero,
        }
        fields.update(overrides)
        return mock.Mock(**fields)

    def test_non_binary_or_inconsistent_builder_output_fails_closed(self) -> None:
        bad_raw = (1,) + (0,) * 33
        one_wait = (SCALE,) + (0,) * 33
        cases = {
            "non_binary": self._fake_belief(wait_probability_raw=bad_raw),
            "union_mismatch": self._fake_belief(wait_probability_raw=one_wait),
            "missing_table": self._fake_belief(kokushi_wait_probability_raw=None),
        }
        for name, belief in cases.items():
            with self.subTest(name=name):
                with mock.patch.object(
                    wait_module, "exact_hand_belief_with_waits", return_value=belief
                ):
                    with self.assertRaises(ValueError):
                        structural_wait_with_mechanisms_for_hand(
                            _identity(), _tiles("123m456m789p11s45s"), ()
                        )

    def test_builder_is_called_once_per_row(self) -> None:
        original = wait_module.exact_hand_belief_with_waits
        with mock.patch.object(
            wait_module, "exact_hand_belief_with_waits", wraps=original
        ) as builder:
            structural_wait_with_mechanisms_for_hand(
                _identity(), _tiles("123m456m789p11s45s"), ()
            )
        self.assertEqual(builder.call_count, 1)

    def test_pure_karaten_is_noten_in_the_canonical_truth(self) -> None:
        # seat1は8pを3枚持ち、seat0が捨てた4枚目をポンして8p単騎（5枚目が必要）。
        hands = [
            ["1m", "2m", "3m", "4m", "5m", "6m", "7m", "8m", "9m", "8p", "E", "E", "S"],
            [
                "1m",
                "2m",
                "3m",
                "4m",
                "5m",
                "6m",
                "7s",
                "8s",
                "9s",
                "8p",
                "8p",
                "8p",
                "N",
            ],
            PLAIN_HAND_C,
            ["P", "P", "F", "F", "C", "C", "2p", "2p", "3p", "3p", "4p", "4p", "5p"],
        ]
        events = [
            start_game(),
            start_kyoku(hands=hands),
            tsumo(0, "W"),
            dahai(0, "8p"),
            pon(1, 0, "8p", ["8p", "8p"]),
            dahai(1, "N"),
            tsumo(2, "1s"),
            dahai(2, "1s", tsumogiri=True),
            ryukyoku(),
            end_kyoku(),
            end_game(),
        ]
        result = replay_game(
            events, game_id="g", target_seats=_ALL, include_wait_mechanisms=True
        )
        self.assertTrue(result.replayable)
        decision = result.decisions[-1]
        row = next(row for row in decision.hidden.rows if row.identity.seat == Seat(1))
        self.assertIsNotNone(row.structural_wait.mask)
        self.assertFalse(any(row.structural_wait.mask))
        self.assertFalse(any(row.wait_mechanisms.union()))


# ---------------------------------------------------------------------------
# guards: strict JSON・byte予算
# ---------------------------------------------------------------------------


class GuardTests(unittest.TestCase):
    def test_strict_json_rejects_non_finite_and_duplicates(self) -> None:
        cases = {
            '{"a": NaN}': "non_finite_json_number",
            '{"a": Infinity}': "non_finite_json_number",
            '{"a": 1e999}': "non_finite_json_number",
            '{"a": -1e999}': "non_finite_json_number",
            '{"a": 1, "a": 2}': "duplicate_json_key",
            '{"a": ': "bad",
            '{"a": ' + "9" * 5000 + "}": "bad",
        }
        for text, reason in cases.items():
            with self.subTest(text=text[:20]):
                with self.assertRaises(Hb0Stop) as caught:
                    strict_json_loads(text, invalid_reason="bad")
                self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(
            strict_json_loads('{"a": 1.5}', invalid_reason="bad"), {"a": 1.5}
        )

    def test_budget_counts_games_and_run_without_overcharging(self) -> None:
        budget = ByteBudget(GAME_BYTE_CAP + 10)
        budget.begin_game()
        budget.charge(GAME_BYTE_CAP)
        with self.assertRaises(Hb0Stop) as caught:
            budget.charge(1)
        self.assertEqual(caught.exception.reason, "game_byte_cap_exceeded")
        self.assertEqual(budget.run_used, GAME_BYTE_CAP)
        budget.end_game()
        budget.begin_game()
        with self.assertRaises(Hb0Stop) as caught:
            budget.charge(11)
        self.assertEqual(caught.exception.reason, "run_byte_limit_exceeded")
        self.assertEqual(budget.peak_game_used, GAME_BYTE_CAP)

    def test_run_limit_cannot_exceed_the_ceiling(self) -> None:
        for value in (0, -1, 512 * 1024 * 1024 + 1, 1.5, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ByteBudget(value)


# ---------------------------------------------------------------------------
# manifest gate・選定
# ---------------------------------------------------------------------------


class ManifestGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = _temp_dir(self)
        self.identity, self.order, self.document = fx.build_source(self.directory)

    def _load(self, stage=Stage.HB0_2, identity=None, budget=None):
        with mock.patch.object(manifest, "EXPECTED", identity or self.identity):
            return load_selection(self.directory, stage, budget or ByteBudget(_BIG))

    def _stop(self, **kwargs) -> str:
        with self.assertRaises(Hb0Stop) as caught:
            self._load(**kwargs)
        return caught.exception.reason

    def test_fixed_identity_is_the_posted_hb0_1_b_result(self) -> None:
        self.assertIs(manifest.EXPECTED, PILOT176)
        self.assertEqual(PILOT176.eligible_count, 174)
        self.assertEqual(
            PILOT176.prefix10_digest,
            "639169650318906a20e5967aed91aa1900714bcf319f1f4e0da2111c6ad235ce",
        )

    def test_selection_follows_the_independent_order(self) -> None:
        selection = self._load()
        self.assertEqual([game.game_id for game in selection.games], self.order[:10])
        self.assertEqual(selection.eligible_games, 11)
        self.assertEqual(selection.excluded_any_seat_disconnected, 1)
        self.assertEqual(selection.selection_digest, self.identity.prefix10_digest)
        self.assertEqual(
            ordered_digest(["a", "b"]), hashlib.sha256(b"a\nb\n").hexdigest()
        )
        encoded = json.dumps(selection.to_value())
        for game_id in self.order:
            self.assertNotIn(game_id, encoded)

    def test_manifest_mismatch_stops_before_parsing(self) -> None:
        with mock.patch.object(manifest, "strict_json_loads") as parser:
            reason = self._stop(
                identity=dataclasses.replace(self.identity, manifest_sha256="0" * 64)
            )
        self.assertEqual(reason, "manifest_mismatch")
        parser.assert_not_called()

    def test_strict_manifest_rejects_duplicate_keys_and_non_finite(self) -> None:
        text = fx.encode_manifest(self.document).decode()
        variants = {
            "duplicate_json_key": text.replace(
                '"schema":', '"schema": "x",\n "schema":', 1
            ),
            "non_finite_json_number": text.replace(
                '"games":', '"extra": 1e999,\n "games":', 1
            ),
        }
        for reason, variant in variants.items():
            with self.subTest(reason=reason):
                identity = fx.rewrite_manifest(
                    self.directory, variant.encode(), self.document
                )
                self.assertEqual(self._stop(identity=identity), reason)

    def test_missing_or_mistyped_flags_stop_instead_of_defaulting(self) -> None:
        for value in (None, 0, "false"):
            with self.subTest(value=value):
                document = json.loads(json.dumps(self.document))
                document["games"][0]["seats"][1]["is_penalized"] = value
                data = fx.encode_manifest(document)
                identity = dataclasses.replace(
                    self.identity, manifest_sha256=hashlib.sha256(data).hexdigest()
                )
                (self.directory / "manifest.json").write_bytes(data)
                self.assertEqual(self._stop(identity=identity), "flag_type_invalid")

    def test_identity_mismatches_stop(self) -> None:
        cases = {
            "eligible_set_mismatch": {"eligible_digest": "0" * 64},
            "prefix_digest_mismatch": {"prefix10_digest": "0" * 64},
            "learning_split_mismatch": {"learning_train_digest": "0" * 64},
            "teacher_count_mismatch": {"seats_per_teacher": 4},
            "games_count_mismatch": {"game_count": 13},
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                identity = dataclasses.replace(self.identity, **change)
                self.assertEqual(self._stop(identity=identity), reason)

    def test_hb0_3_requires_one_hundred_eligible_games(self) -> None:
        self.assertEqual(self._stop(stage=Stage.HB0_3), "eligible_below_stage_end")

    def test_selected_seat_must_match_a_teacher(self) -> None:
        document = json.loads(json.dumps(self.document))
        document["games"][0]["selected_for"][0]["bot_id"] = 999
        data = fx.encode_manifest(document)
        (self.directory / "manifest.json").write_bytes(data)
        identity = dataclasses.replace(
            self.identity, manifest_sha256=hashlib.sha256(data).hexdigest()
        )
        self.assertEqual(self._stop(identity=identity), "selected_seat_mismatch")

    def test_links_and_relative_paths_are_rejected(self) -> None:
        link = self.directory.parent / f"{self.directory.name}-link"
        os.symlink(self.directory, link)
        self.addCleanup(os.unlink, link)
        with mock.patch.object(manifest, "EXPECTED", self.identity):
            with self.assertRaises(Hb0Stop) as caught:
                load_selection(link, Stage.HB0_2, ByteBudget(_BIG))
            self.assertEqual(caught.exception.reason, "path_component_is_link")
            with self.assertRaises(Hb0Stop) as caught:
                load_selection(Path("relative"), Stage.HB0_2, ByteBudget(_BIG))
            self.assertEqual(caught.exception.reason, "path_not_absolute")

        real = self.directory / "manifest.real"
        (self.directory / "manifest.json").rename(real)
        os.symlink(real, self.directory / "manifest.json")
        self.assertEqual(self._stop(), "file_not_regular")

    def test_manifest_read_is_charged_to_the_run_budget(self) -> None:
        size = (self.directory / "manifest.json").stat().st_size
        budget = ByteBudget(_BIG)
        self._load(budget=budget)
        self.assertEqual(budget.run_used, 2 * size)
        self.assertEqual(self._stop(budget=ByteBudget(size)), "run_byte_limit_exceeded")


# ---------------------------------------------------------------------------
# 上限付き原本reader
# ---------------------------------------------------------------------------


class RawReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = _temp_dir(self)
        identity, order, _ = fx.build_source(self.directory)
        with mock.patch.object(manifest, "EXPECTED", identity):
            selection = load_selection(self.directory, Stage.HB0_2, ByteBudget(_BIG))
        self.game = selection.games[0]
        self.path = self.directory.joinpath(*self.game.raw_parts)

    def _read(self, game=None, budget=None):
        budget = budget or ByteBudget(_BIG)
        budget.begin_game()
        return read_game(self.directory, game or self.game, budget), budget

    def _replace_raw(self, data: bytes):
        self.path.write_bytes(data)
        return dataclasses.replace(
            self.game, raw_bytes=len(data), raw_sha256=hashlib.sha256(data).hexdigest()
        )

    def _stop(self, game=None, budget=None) -> str:
        with self.assertRaises(Hb0Stop) as caught:
            self._read(game, budget)
        return caught.exception.reason

    def test_records_map_one_to_one_and_every_pass_is_charged(self) -> None:
        records, budget = self._read()
        self.assertEqual(list(records.events), fx.riichi_game(self.game.game_id))
        c, d = records.compressed_bytes, records.decompressed_bytes
        self.assertEqual(budget.run_used, 3 * c + 3 * d)
        self.assertEqual(records.validation.event_count, len(records.events))

    def test_digest_and_size_mismatches_stop(self) -> None:
        changed = dataclasses.replace(self.game, raw_sha256="0" * 64)
        self.assertEqual(self._stop(changed), "raw_digest_mismatch")
        bigger = dataclasses.replace(self.game, raw_bytes=self.game.raw_bytes + 1)
        self.assertEqual(self._stop(bigger), "file_size_mismatch")

    def test_concatenated_truncated_or_trailing_gzip_stops(self) -> None:
        original = self.path.read_bytes()
        for data in (original + original, original + b"\x00junk"):
            with self.subTest(size=len(data)):
                self.assertEqual(
                    self._stop(self._replace_raw(data)),
                    "gzip_trailing_data_or_extra_member",
                )
        truncated = self._replace_raw(original[:-6])
        self.assertIn(self._stop(truncated), {"gzip_truncated", "gzip_invalid"})
        corrupt = bytearray(original)
        corrupt[-5] ^= 0xFF  # ISIZE / CRC trailer
        self.assertEqual(self._stop(self._replace_raw(bytes(corrupt))), "gzip_invalid")

    def test_compression_bomb_stops_before_validation(self) -> None:
        bomb = gzip.compress(b"0" * 400_000, mtime=0)
        game = self._replace_raw(bomb)
        with mock.patch.object(raw_reader, "validate_mjai_log") as validator:
            self.assertEqual(self._stop(game), "compression_ratio_exceeded")
        validator.assert_not_called()

    def test_game_cap_stops_before_the_unbounded_validator(self) -> None:
        noise = hashlib.sha256(b"seed").digest()
        body = b"".join(
            hashlib.sha256(noise + index.to_bytes(4, "big")).hexdigest().encode()
            for index in range(20000)
        )
        game = self._replace_raw(gzip.compress(body, mtime=0))
        with mock.patch.object(raw_reader, "validate_mjai_log") as validator:
            self.assertEqual(self._stop(game), "game_byte_cap_exceeded")
        validator.assert_not_called()

    def test_bounded_gunzip_never_exceeds_the_output_limit(self) -> None:
        payload = gzip.compress(b"x" * 100000, mtime=0)
        with self.assertRaises(Hb0Stop) as caught:
            bounded_gunzip(payload, output_limit=1000)
        self.assertEqual(caught.exception.reason, "decompressed_size_over_limit")
        self.assertEqual(bounded_gunzip(payload, output_limit=100000), b"x" * 100000)
        deflate = zlib.compress(b"x")
        with self.assertRaises(Hb0Stop):
            bounded_gunzip(deflate, output_limit=10)

    def test_strict_jsonl_rejects_ambiguous_records(self) -> None:
        cases = {
            b'{"type":"a","v":NaN}\n': "non_finite_json_number",
            b'{"type":"a","v":1e999}\n': "non_finite_json_number",
            b'{"type":"a","type":"b"}\n': "duplicate_json_key",
            b'{"type":"a"}\n\n{"type":"b"}\n': "raw_empty_record",
            '{"type":"a","v":"x\u2028y"}\n'.encode(): "raw_record_separator_ambiguous",
            b"[1]\n": "raw_record_not_object",
            b'{"v":1}\n': "raw_record_without_type",
            b"\xff\n": "raw_not_utf8",
        }
        for data, reason in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaises(Hb0Stop) as caught:
                    parse_strict_jsonl(data)
                self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(len(parse_strict_jsonl(b'{"type":"a"}\n{"type":"b"}')), 2)

    def test_existing_validator_failure_stops(self) -> None:
        events = fx.riichi_game(self.game.game_id)[:-1]  # end_gameを欠く
        self.assertEqual(
            self._stop(self._replace_raw(fx.gzip_events(events))),
            "raw_validation_failed",
        )

    def test_budget_is_checked_before_reading(self) -> None:
        budget = ByteBudget(self.game.raw_bytes - 1)
        with mock.patch("os.open") as opener:
            self.assertEqual(
                self._stop(budget=budget), "byte_budget_insufficient_for_read"
            )
        opener.assert_not_called()

    def test_linked_raw_file_is_rejected(self) -> None:
        real = self.path.with_name("real.gz")
        self.path.rename(real)
        os.symlink(real, self.path)
        self.assertEqual(self._stop(), "file_not_regular")


# ---------------------------------------------------------------------------
# 独立列挙器（F1）
# ---------------------------------------------------------------------------


def _keys(events):
    return [
        (d.round_ordinal, d.record_index, d.actor, d.kind, d.applied_prefix_length)
        for d in enumerate_decisions(tuple(events)).decisions
    ]


class EnumeratorTests(unittest.TestCase):
    def test_riichi_game_keys_match_the_hand_count(self) -> None:
        enumeration = enumerate_decisions(tuple(fx.riichi_game("g")))
        self.assertEqual(_keys(fx.riichi_game("g")), list(fx.RIICHI_GAME_KEYS))
        self.assertEqual((enumeration.rounds, enumeration.tsumo_count), (1, 5))
        self.assertEqual(
            [d.slice_name for d in enumeration.decisions],
            [
                "turn_reach",
                "riichi_discard",
                "turn_discard",
                "turn_discard",
                "turn_discard",
                "turn_discard_after_riichi",
            ],
        )

    def test_multi_ron_shares_the_batch_prefix(self) -> None:
        self.assertEqual(
            _keys(_multi_ron_game()),
            [
                (0, 3, 0, "turn", 3),
                (0, 4, 3, "call_response", 4),
                (0, 6, 1, "turn", 6),
                (0, 7, 2, "call_response", 7),
                (0, 8, 3, "call_response", 7),
            ],
        )

    def test_kyushu_after_tsumo_is_a_turn_decision(self) -> None:
        events = [
            start_game(),
            start_kyoku(),
            tsumo(0, "5mr"),
            ryukyoku(reason="kyushukyuhai"),
            end_kyoku(),
            end_game(),
        ]
        self.assertEqual(_keys(events), [(0, 3, 0, "turn", 3)])
        result = replay_game(
            events, game_id="g", target_seats=_ALL, record_anchors=True
        )
        self.assertEqual(
            [
                (d.anchor.record_index, d.snapshot.decision_kind.value)
                for d in result.decisions
            ],
            [(3, "turn")],
        )

    def test_contradictions_stop(self) -> None:
        base = [start_game(), start_kyoku()]
        tail = [end_kyoku(), end_game()]
        cases = {
            "enumerator_kyushu_without_turn": base
            + [tsumo(0, "5mr"), dahai(0, "5mr"), ryukyoku(reason="yao9")]
            + tail,
            "enumerator_ryukyoku_with_non_turn": base
            + [tsumo(0, "5mr"), reach(0), ryukyoku(reason="yao9")]
            + tail,
            "enumerator_ryukyoku_reason_not_kyushu": base
            + [tsumo(0, "5mr"), ryukyoku(reason="suukaikan")]
            + tail,
            "enumerator_action_without_actor": base
            + [tsumo(0, "5mr"), dahai(0, "5mr"), {"type": "none"}]
            + tail,
            "enumerator_pending_actor_mismatch": base
            + [tsumo(0, "5mr"), dahai(1, "1p")]
            + tail,
            "enumerator_action_without_context": base + [dahai(0, "1m")] + tail,
            "enumerator_unknown_event_type": base + [{"type": "mystery"}] + tail,
            "enumerator_round_out_of_order": base + [tsumo(0, "5mr")] + tail,
            "enumerator_pending_unresolved": base
            + [tsumo(0, "5mr"), tsumo(1, "1p")]
            + tail,
        }
        for reason, events in cases.items():
            with self.subTest(reason=reason):
                with self.assertRaises(Hb0Stop) as caught:
                    enumerate_decisions(tuple(events))
                self.assertEqual(caught.exception.reason, reason)

    def test_triple_ron_draw_creates_no_decision(self) -> None:
        events = [
            start_game(),
            start_kyoku(),
            tsumo(0, "5mr"),
            dahai(0, "5mr", tsumogiri=True),
            ryukyoku(reason="sanchaho"),
            end_kyoku(),
            end_game(),
        ]
        self.assertEqual(_keys(events), [(0, 3, 0, "turn", 3)])
        result = replay_game(
            events, game_id="g", target_seats=_ALL, record_anchors=True
        )
        self.assertTrue(result.replayable)
        self.assertEqual(len(result.decisions), 1)


# ---------------------------------------------------------------------------
# 1卓の照合（B1・B2・F2）
# ---------------------------------------------------------------------------


def _records(events):
    data = fx.gzip_events(events)
    return raw_reader.GameRecords(
        events=parse_strict_jsonl(gzip.decompress(data)),
        validation=raw_reader.validate_mjai_log(data, seats=(0, 1, 2, 3)),
        compressed_bytes=len(data),
        decompressed_bytes=len(gzip.decompress(data)),
    )


def _game(game_id="g", teacher_seats=frozenset({0})):
    return manifest.PilotGame(
        game_id=game_id,
        raw_parts=("raw", "games", f"{game_id}.jsonl.gz"),
        raw_bytes=1,
        raw_sha256="0" * 64,
        seat_bots=(100, 101, 102, 103),
        teacher_seats=teacher_seats,
        learning_split="train",
    )


def _check(events, *, replay=None, game=None):
    records = _records(events)
    enumeration = enumerate_decisions(records.events)
    if replay is None:
        replay = replay_game(
            records.events,
            game_id="g",
            target_seats=_ALL,
            record_anchors=True,
            include_wait_mechanisms=True,
        )
    return check_game(game or _game(), records, enumeration, replay)


class GameCheckTests(unittest.TestCase):
    def _stop(self, events, **kwargs) -> str:
        with self.assertRaises(Hb0Stop) as caught:
            _check(events, **kwargs)
        return caught.exception.reason

    def _replay(self):
        return replay_game(
            tuple(fx.riichi_game("g")),
            game_id="g",
            target_seats=_ALL,
            record_anchors=True,
            include_wait_mechanisms=True,
        )

    def test_riichi_game_passes_every_check(self) -> None:
        checked = _check(fx.riichi_game("g"))
        self.assertEqual(len(checked), 6)

    def test_producer_key_drop_identity_swap_and_prefix_change_stop(self) -> None:
        replay = self._replay()
        decisions = replay.decisions
        dropped = dataclasses.replace(replay, decisions=decisions[:-1])
        self.assertEqual(
            self._stop(fx.riichi_game("g"), replay=dropped), "decision_key_mismatch"
        )
        moved = dataclasses.replace(
            decisions[-1],
            anchor=dataclasses.replace(decisions[-1].anchor, record_index=12),
        )
        swapped = dataclasses.replace(replay, decisions=decisions[:-1] + (moved,))
        self.assertEqual(
            self._stop(fx.riichi_game("g"), replay=swapped), "decision_key_mismatch"
        )
        shifted = dataclasses.replace(
            decisions[-1],
            anchor=dataclasses.replace(decisions[-1].anchor, applied_prefix_length=12),
        )
        prefixed = dataclasses.replace(replay, decisions=decisions[:-1] + (shifted,))
        self.assertEqual(
            self._stop(fx.riichi_game("g"), replay=prefixed), "applied_prefix_mismatch"
        )
        doubled = dataclasses.replace(replay, decisions=decisions + decisions[-1:])
        self.assertEqual(
            self._stop(fx.riichi_game("g"), replay=doubled), "producer_duplicate_key"
        )
        default = replay_game(
            tuple(fx.riichi_game("g")), game_id="g", target_seats=_ALL
        )
        self.assertEqual(
            self._stop(fx.riichi_game("g"), replay=default), "producer_anchor_missing"
        )

    def test_dropping_both_sides_is_not_hidden_by_identity_alone(self) -> None:
        # 原本から行動を1つ消すと、validatorまたは列挙・replayのどこかで止まる。
        events = fx.riichi_game("g")
        del events[13]  # seat0の打牌を欠く
        with self.assertRaises(Hb0Stop):
            _check(events)

    def test_start_game_identity_is_required(self) -> None:
        events = fx.riichi_game("g")
        events[0].pop("game_uuid")
        self.assertEqual(self._stop(events), "start_game_uuid_mismatch")
        events = fx.riichi_game("other")
        self.assertEqual(self._stop(events), "start_game_uuid_mismatch")
        events = fx.riichi_game("g", game_mode="3p-red-half")
        self.assertEqual(self._stop(events), "game_mode_mismatch")
        self.assertEqual(len(_check(fx.riichi_game("g", game_mode="4p-red-half"))), 6)

    def test_masked_tsumo_stops(self) -> None:
        events = fx.riichi_game("g")
        events[6] = tsumo(1, "?")
        self.assertEqual(self._stop(events), "validation_masked_or_missing_tsumo")

    def test_kokushi_ron_on_ankan_stops(self) -> None:
        hands = [
            ["1m", "9m", "1p", "9p", "1s", "9s", "E", "S", "W", "N", "P", "F", "2m"],
            ["C", "C", "C", "3m", "4m", "5m", "6m", "7m", "8m", "2p", "3p", "4p", "5p"],
            PLAIN_HAND_C,
            [
                "2s",
                "3s",
                "4s",
                "6p",
                "7p",
                "8p",
                "6s",
                "7s",
                "8s",
                "3m",
                "4m",
                "6m",
                "7m",
            ],
        ]
        events = [
            {"type": "start_game", "game_uuid": "g", "names": list("ABCD")},
            start_kyoku(hands=hands),
            tsumo(0, "1m"),
            dahai(0, "2m"),
            tsumo(1, "C"),
            ankan(1, ["C", "C", "C", "C"]),
            hora(0, 1, "C"),
            end_kyoku(),
            end_game(),
        ]
        reason = self._stop(events)
        self.assertEqual(reason, "decision_unsupported:ron_trigger_context_unresolved")

    def test_duplicate_red_five_violates_the_physical_inventory(self) -> None:
        hands = [list(hand) for hand in DEFAULT_HANDS]
        hands[1] = ["5mr" if tile == "1p" else tile for tile in hands[1]]
        events = [
            {"type": "start_game", "game_uuid": "g", "names": list("ABCD")},
            start_kyoku(hands=hands),
            tsumo(0, "5mr"),
            dahai(0, "5mr", tsumogiri=True),
            ryukyoku(),
            end_kyoku(),
            end_game(),
        ]
        self.assertEqual(self._stop(events), "physical_inventory_exceeded")

    def test_hand_accounting_contradiction_stops(self) -> None:
        events = fx.riichi_game("g")
        events[8:8] = [chi(2, 1, "1p", ["2p", "3p"]), dahai(2, "W")]  # 2p・3pを持たない
        self.assertEqual(self._stop(events), "validation_hidden_coverage_incomplete")


# ---------------------------------------------------------------------------
# 情報境界（同じ観測prefixならsnapshotは変わらない）
# ---------------------------------------------------------------------------


class InformationBoundaryTests(unittest.TestCase):
    def test_hidden_and_future_changes_do_not_change_the_snapshot(self) -> None:
        base = fx.riichi_game("g")
        other_hands = [
            fx.RIICHI_HAND,
            ["2p", "2p", "3p", "4p", "5p", "6p", "7p", "8p", "9p", "E", "E", "S", "S"],
            PLAIN_HAND_C,
            PLAIN_HAND_D,
        ]
        variant = list(base)
        variant[1] = start_kyoku(hands=other_hands)
        variant[6] = tsumo(1, "2p")
        variant[7] = dahai(1, "2p", tsumogiri=True)
        variant[12] = tsumo(0, "W")
        variant[13] = dahai(0, "W", tsumogiri=True)
        first = replay_game(base, game_id="g", target_seats=_ALL, record_anchors=True)
        second = replay_game(
            variant, game_id="g", target_seats=_ALL, record_anchors=True
        )
        # seat0の最初の2つのdecisionは、他家の配牌と未来の打牌が違っても同じ。
        self.assertEqual(first.decisions[0].snapshot, second.decisions[0].snapshot)
        self.assertEqual(first.decisions[1].snapshot, second.decisions[1].snapshot)
        self.assertNotEqual(first.decisions[2].snapshot, second.decisions[2].snapshot)
        self.assertEqual(len(first.decisions[0].snapshot.own_concealed_tiles), 14)


# ---------------------------------------------------------------------------
# 集計とsupportの目安
# ---------------------------------------------------------------------------


class AggregateTests(unittest.TestCase):
    def test_riichi_game_counts_match_the_hand_count(self) -> None:
        events = fx.riichi_game("g")
        records = _records(events)
        enumeration = enumerate_decisions(records.events)
        replay = replay_game(
            records.events,
            game_id="g",
            target_seats=_ALL,
            record_anchors=True,
            include_wait_mechanisms=True,
        )
        total = Hb0Aggregate()
        total.add_game(_game(), records, enumeration, replay)
        value = total.to_value()
        self.assertEqual(value["denominators"]["decisions"], 6)
        self.assertEqual(value["denominators"]["opponent_rows"], 18)
        self.assertEqual(
            value["denominators"]["decisions_by_observer_seat"],
            {"0": 3, "1": 1, "2": 1, "3": 1},
        )
        wait = value["surfaces"]["structural_wait"]
        self.assertEqual((wait["positive_rows"], wait["negative_rows"]), (18, 0))
        self.assertEqual(value["surfaces"]["wait_mechanisms"]["rows"], 18)
        riichi = value["riichi_accepted_support"]
        self.assertEqual(
            (riichi["positive_episodes"], riichi["positive_uuids"]), (1, 1)
        )
        self.assertEqual(riichi["wait_classes"]["3_7"], {"episodes": 1, "uuids": 1})
        self.assertEqual(riichi["wait_classes"]["4_6"], {"episodes": 1, "uuids": 1})
        self.assertEqual(riichi["wait_classes"]["5"], {"episodes": 0, "uuids": 0})
        for shape in ("ryanmen", "ryanmen_low_side", "ryanmen_high_side"):
            self.assertEqual(riichi["shapes"][shape]["episodes"], 1)
        self.assertEqual(riichi["shapes"]["tanki"]["episodes"], 0)
        self.assertEqual(riichi["tiles_low_support"]["3s"], 1)
        categories = value["category_episodes"]
        self.assertEqual(categories["riichi_accepted"]["positive_episodes"], 1)
        self.assertEqual(categories["menzen_non_riichi"]["positive_episodes"], 3)
        self.assertEqual(value["red_five"]["m"], {"rows": 3, "episodes": 1})
        self.assertEqual(
            value["decision_slices"],
            {
                "riichi_discard": 1,
                "turn_discard": 3,
                "turn_discard_after_riichi": 1,
                "turn_reach": 1,
            },
        )
        self.assertEqual(
            value["row_strata"]["category_turn"]["riichi_accepted/1-6"], {"positive": 3}
        )
        self.assertEqual(
            value["row_strata"]["target_selected"]["teacher_seat"], {"positive": 3}
        )

    def test_support_guide_thresholds(self) -> None:
        def support(episodes, uuids):
            return {
                "positive_episodes": episodes * 10,
                "positive_uuids": uuids * 5,
                "wait_classes": {
                    name: {"episodes": episodes, "uuids": uuids}
                    for name in aggregate.WAIT_CLASSES
                },
                "shapes": {
                    name: {"episodes": episodes, "uuids": uuids}
                    for name in aggregate.SHAPES
                },
            }

        self.assertTrue(evaluate_support_guide(support(20, 10))["all_met"])
        below = evaluate_support_guide(support(19, 10))
        self.assertFalse(below["all_met"])
        self.assertFalse(below["total"])
        self.assertFalse(evaluate_support_guide(support(20, 9))["all_met"])


# ---------------------------------------------------------------------------
# runner（preflight・run・no-clobber出力）
# ---------------------------------------------------------------------------


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = _temp_dir(self)
        self.source = self.directory / "source"
        self.source.mkdir()
        self.identity, self.order, _ = fx.build_source(self.source)
        patcher = mock.patch.object(manifest, "EXPECTED", self.identity)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_run_completes_with_independent_denominators_and_no_uuids(self) -> None:
        document = runner.run_stage(self.source, Stage.HB0_2, _BIG)
        self.assertEqual(document["verdict"], "COMPLETED", document.get("stop_reason"))
        results = document["results"]
        self.assertEqual(results["denominators"]["games"], 10)
        self.assertEqual(results["denominators"]["decisions"], 60)
        self.assertEqual(results["denominators"]["opponent_rows"], 180)
        self.assertEqual(results["riichi_accepted_support"]["positive_uuids"], 10)
        self.assertEqual(document["progress"]["completed_games"], 10)
        encoded = runner.encode_document(document).decode()
        for game_id in self.order:
            self.assertNotIn(game_id, encoded)
        self.assertNotIn(str(self.source), encoded)

    def test_a_bad_game_stops_the_whole_run_without_partial_results(self) -> None:
        bad = self.order[2]
        events = fx.riichi_game(bad)
        events[6] = tsumo(1, "?")
        path = self.source / "raw" / "games" / f"{bad}.jsonl.gz"
        data = fx.gzip_events(events)
        path.write_bytes(data)
        document_path = self.source / "manifest.json"
        document = json.loads(document_path.read_bytes())
        for game in document["games"]:
            if game["game_id"] == bad:
                game["log"]["sha256"] = hashlib.sha256(data).hexdigest()
                game["log"]["bytes"] = len(data)
        identity = fx.rewrite_manifest(
            self.source, fx.encode_manifest(document), document
        )
        with mock.patch.object(manifest, "EXPECTED", identity):
            result = runner.run_stage(self.source, Stage.HB0_2, _BIG)
        self.assertEqual(result["verdict"], "STOP")
        self.assertEqual(result["stop_reason"], "validation_masked_or_missing_tsumo")
        self.assertNotIn("results", result)
        self.assertEqual(
            result["progress"],
            {
                "planned_games": 10,
                "started_games": 3,
                "completed_games": 2,
                "not_started_games": 7,
            },
        )

    def test_preflight_never_opens_raw_logs(self) -> None:
        with mock.patch.object(runner, "read_game") as reader:
            document = runner.preflight_stage(self.source, Stage.HB0_2)
        reader.assert_not_called()
        self.assertEqual(document["verdict"], "PREFLIGHT_PASS")
        self.assertEqual(document["raw_stat"], {"regular_size_match": 10})
        (self.source / "raw" / "games" / f"{self.order[0]}.jsonl.gz").unlink()
        document = runner.preflight_stage(self.source, Stage.HB0_2)
        self.assertEqual(document["stop_reason"], "file_missing")

    def test_main_run_is_one_shot_and_no_clobber(self) -> None:
        output = self.directory / "out" / "hb0-2.json"
        output.parent.mkdir()
        argv = [
            "run",
            "--source-dir",
            str(self.source),
            "--stage",
            "hb0.2",
            "--run-byte-limit",
            str(_BIG),
            "--output",
            str(output),
        ]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(runner.main(argv), 0)
        summary = json.loads(stdout.getvalue())
        data = output.read_bytes()
        self.assertEqual(summary["output_sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(json.loads(data)["verdict"], "COMPLETED")
        self.assertEqual(
            sorted(path.name for path in output.parent.iterdir()), ["hb0-2.json"]
        )

        with mock.patch.object(runner, "load_selection") as loader:
            with redirect_stdout(io.StringIO()) as again:
                self.assertEqual(runner.main(argv), 2)
        loader.assert_not_called()
        self.assertEqual(json.loads(again.getvalue())["stop_reason"], "output_exists")
        self.assertEqual(output.read_bytes(), data)

    def test_main_rejects_a_limit_above_the_ceiling(self) -> None:
        output = self.directory / "x.json"
        argv = [
            "run",
            "--source-dir",
            str(self.source),
            "--stage",
            "hb0.2",
            "--run-byte-limit",
            str(512 * 1024 * 1024 + 1),
            "--output",
            str(output),
        ]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner.main(argv), 2)
        self.assertEqual(
            json.loads(out.getvalue())["stop_reason"], "run_byte_limit_invalid"
        )
        self.assertFalse(output.exists())


class RedFiveRuleTests(unittest.TestCase):
    def test_riichienv_tile_ids_have_one_red_five_per_suit(self) -> None:
        from riichienv.convert import tid_to_mjai

        reds = [
            tid_to_mjai(tid) for tid in range(136) if tid_to_mjai(tid).endswith("r")
        ]
        self.assertEqual(sorted(reds), ["5mr", "5pr", "5sr"])


if __name__ == "__main__":
    unittest.main()
