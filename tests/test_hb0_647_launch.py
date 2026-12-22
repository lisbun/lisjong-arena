"""lisjong-arena#647 HB0.2 launcher: synthetic tests only (no data, no real systemd).

The real systemd behaviour (limits, namespaces, kills) is the rehearsal's job on the
user's machine; here the decisions are fixed with fake inputs, a fake systemd and fake
cgroup files. One test feeds the real adapter's output for the synthetic HB0 fixture
through the launcher's readback, so the two schemas cannot drift apart unnoticed.
"""

import base64
import copy
import dataclasses
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

# ruff: noqa: E402 -- scripts are standalone entries, outside the installed package.
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import hb0_647_launch as launch

ROOT = Path(__file__).resolve().parents[1]
POSIX = sys.platform != "win32"


def _temp(test: unittest.TestCase) -> Path:
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    return Path(directory.name)


def _stop(test: unittest.TestCase, function, *args, **kwargs) -> str:
    with test.assertRaises(launch.Stop) as caught:
        function(*args, **kwargs)
    return caught.exception.reason


def _bytes(document) -> bytes:
    return launch.canonical(document)


# ---------------------------------------------------------------------------
# frames and strict JSON
# ---------------------------------------------------------------------------


class FrameTests(unittest.TestCase):
    def _stream(self, *kinds) -> bytes:
        return b"".join(
            launch.encode_frame(kind, f"{kind}-payload".encode()) for kind in kinds
        )

    def test_round_trip_and_sequence(self) -> None:
        data = self._stream(
            "begin", "event", "preflight", "runsum", "event", "run", "launch"
        )
        frames = launch.parse_frames(data)
        self.assertEqual(
            [kind for kind, _ in frames],
            ["begin", "event", "preflight", "runsum", "event", "run", "launch"],
        )
        sequence = launch.frame_sequence(frames)
        self.assertEqual(sequence["run"], b"run-payload")
        self.assertEqual(len(sequence["events"]), 2)

    def test_truncation_digest_and_trailing_bytes_fail(self) -> None:
        data = self._stream("begin", "launch")
        self.assertEqual(_stop(self, launch.parse_frames, data[:-1]), "frame_truncated")
        self.assertEqual(
            _stop(self, launch.parse_frames, data + b"x"), "frame_header_invalid"
        )
        tampered = data.replace(b"launch-payload", b"launch-PAYLOAD")
        self.assertEqual(
            _stop(self, launch.parse_frames, tampered), "frame_digest_mismatch"
        )
        self.assertEqual(
            _stop(self, launch.parse_frames, b"HB02 other 0 " + b"0" * 64 + b"\n\n"),
            "frame_header_invalid",
        )

    def test_sequence_rules(self) -> None:
        bad = [
            ("launch",),
            ("begin",),
            ("begin", "launch", "launch"),
            ("begin", "launch", "event"),
            ("begin", "run", "launch"),
            ("begin", "preflight", "run", "launch"),
            ("begin", "runsum", "preflight", "launch"),
            ("begin", "preflight", "preflight", "launch"),
        ]
        for kinds in bad:
            with self.subTest(kinds=kinds):
                frames = launch.parse_frames(self._stream(*kinds))
                self.assertEqual(
                    _stop(self, launch.frame_sequence, frames), "frame_sequence_invalid"
                )
        launch.frame_sequence(
            launch.parse_frames(self._stream("begin", "preflight", "launch"))
        )

    def test_strict_json(self) -> None:
        self.assertEqual(
            _stop(self, launch.strict_loads, b'{"a":1,"a":2}'), "json_duplicate_key"
        )
        self.assertEqual(
            _stop(self, launch.strict_loads, b'{"a":NaN}'), "json_non_finite"
        )
        self.assertEqual(
            _stop(self, launch.strict_loads, b'{"a":1e999}'), "json_non_finite"
        )
        self.assertEqual(_stop(self, launch.strict_loads, b"\xff"), "json_invalid")
        self.assertEqual(_stop(self, launch.strict_loads, b"{} {}"), "json_invalid")


# ---------------------------------------------------------------------------
# readback of the preflight and run outputs
# ---------------------------------------------------------------------------


def _run_parts(document):
    output = _bytes(document)
    summary = _bytes(
        {
            "output_sha256": hashlib.sha256(output).hexdigest(),
            "stop_reason": None,
            "verdict": "COMPLETED",
        }
    )
    return summary, output


def _with_seat_wait(document, seat: str, exact: int) -> dict:
    """Move rows of one seat between exact and unavailable, keeping every sum consistent."""
    document = copy.deepcopy(document)
    wait = document["results"]["surfaces"]["structural_wait"]
    row = wait["by_observer_seat"][seat]
    old_exact = row["positive"] + row["negative"]
    delta = exact - old_exact
    row["negative"] += delta
    row["unavailable"] -= delta
    wait["negative_rows"] += delta
    wait["exact_rows"] += delta
    wait["stable_rows"] += delta
    wait["unavailable_rows"]["unstable_hand_size"] -= delta
    document["results"]["surfaces"]["wait_mechanisms"]["rows"] = wait["exact_rows"]
    return document


class ReadbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.selection = launch.synthetic_selection()
        self.document = launch.synthetic_run()

    def _check(self, document, *, summary=None, exit_code=0):
        default_summary, output = _run_parts(document)
        return launch.check_run(
            summary or default_summary, exit_code, output, self.selection
        )

    def test_synthetic_preflight_and_run_pass(self) -> None:
        selection = launch.check_preflight(_bytes(launch.synthetic_preflight()), 0)
        self.assertEqual(selection, self.selection)
        verdict = self._check(self.document)
        self.assertEqual(verdict["verdict"], "PASS")
        self.assertEqual(verdict["hold_reasons"], [])
        coverage = verdict["coverage"]
        self.assertEqual(coverage["player_safe"]["exact"], coverage["decisions"])
        self.assertEqual(
            coverage["hidden_counts_red"]["all"], 3 * coverage["decisions"]
        )

    def test_preflight_failures(self) -> None:
        good = launch.synthetic_preflight()
        self.assertEqual(
            _stop(self, launch.check_preflight, _bytes(good), 2),
            "preflight_exit_nonzero",
        )
        cases = {
            "preflight_schema_invalid": lambda d: d.update(extra=1),
            "preflight_not_pass": lambda d: d.update(
                verdict="STOP", stop_reason="file_missing"
            ),
            "selection_invalid": lambda d: d["selection"].update(
                selection_digest="0" * 64
            ),
            "preflight_raw_stat_invalid": lambda d: d.update(
                raw_stat={"regular_size_match": 9}
            ),
            "preflight_bytes_invalid": lambda d: d["bytes"].update(run_limit=1),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                document = copy.deepcopy(good)
                change(document)
                self.assertEqual(
                    _stop(self, launch.check_preflight, _bytes(document), 0), reason
                )
        identity = copy.deepcopy(good)
        identity["identity"]["order_salt"] = "other"
        self.assertEqual(
            _stop(self, launch.check_preflight, _bytes(identity), 0),
            "preflight_schema_invalid",
        )
        uuid = _bytes(good).replace(
            b'"mode"', b'"0123abcd-0000-4000-8000-00000000abcd":1,"mode"'
        )
        self.assertEqual(_stop(self, launch.check_preflight, uuid, 0), "uuid_in_output")

    def test_exactly_95_percent_passes_and_one_seat_below_holds(self) -> None:
        # integer comparison 20 * exact >= 19 * all: seat 0 has 150 rows, 20*143 >= 19*150
        at_95 = _with_seat_wait(self.document, "0", 143)
        self.assertEqual(self._check(at_95)["verdict"], "PASS")
        exact_boundary = _with_seat_wait(
            self.document, "1", 114
        )  # 120 rows: 20*114 == 19*120
        self.assertEqual(self._check(exact_boundary)["verdict"], "PASS")
        below = _with_seat_wait(self.document, "1", 113)
        verdict = self._check(below)
        self.assertEqual(verdict["verdict"], "HOLD")
        self.assertEqual(verdict["hold_reasons"], ["structural_wait_below_95_seat_1"])

    def test_hold_document_and_seat_without_decisions(self) -> None:
        verdict = self._check(launch.synthetic_run(hold=True))
        self.assertEqual(verdict["hold_reasons"], ["structural_wait_below_95_seat_2"])
        document = copy.deepcopy(self.document)
        results = document["results"]
        moved = results["denominators"]["decisions_by_observer_seat"]["3"]
        for mapping in (
            results["denominators"]["decisions_by_observer_seat"],
            results["surfaces"]["player_safe_snapshot"][
                "exact_decisions_by_observer_seat"
            ],
            document["audit"]["completed_games"]["decisions_by_observer_seat"],
        ):
            mapping["0"] += moved
            mapping["3"] = 0
        for mapping in (
            results["denominators"]["opponent_rows_by_observer_seat"],
            results["surfaces"]["hidden_counts_red"]["exact_rows_by_observer_seat"],
        ):
            mapping["0"] += 3 * moved
            mapping["3"] = 0
        wait = results["surfaces"]["structural_wait"]["by_observer_seat"]
        for key in ("all_rows", "positive", "negative", "unavailable"):
            wait["0"][key] += wait["3"][key]
            wait["3"][key] = 0
        verdict = self._check(document)
        self.assertEqual(verdict["verdict"], "HOLD")
        self.assertIn("seat_3_no_decisions", verdict["hold_reasons"])

    def test_inconsistencies_stop(self) -> None:
        def surface(name):
            return lambda d: d["results"]["surfaces"][name]

        cases = {
            "player_safe_mismatch": lambda d: surface("player_safe_snapshot")(d).update(
                unknown_decisions=1
            ),
            "hidden_counts_mismatch": lambda d: surface("hidden_counts_red")(d).update(
                exact_rows=1
            ),
            "structural_wait_unknown_reason": lambda d: surface("structural_wait")(d)[
                "unavailable_rows"
            ].update(other=0),
            "structural_wait_inconsistent": lambda d: surface("structural_wait")(
                d
            ).update(stable_rows=0),
            "wait_mechanisms_inconsistent": lambda d: surface("wait_mechanisms")(
                d
            ).update(rows=0),
            "denominators_invalid": lambda d: d["results"]["denominators"].update(
                opponent_rows=1
            ),
            "audit_denominator_mismatch": lambda d: d["audit"][
                "completed_games"
            ].update(rounds=1),
            "audit_invalid": lambda d: d["audit"].update(stop_phase="read"),
            "run_progress_invalid": lambda d: d["progress"].update(not_started_games=1),
            "run_schema_invalid": lambda d: d.update(mode="run"),
            "run_selection_mismatch": lambda d: d.update(
                selection={**d["selection"], "names_problem_games": 1}
            ),
            "run_bytes_invalid": lambda d: d["bytes"].update(
                run_limit=launch.RUN_BYTE_LIMIT + 1
            ),
            "strata_schema_invalid": lambda d: d["results"]["strata"].update(
                free="text"
            ),
            "strata_schema_invalid_key": lambda d: d["results"]["strata"].update(
                {"free text": {"positive": {"rows": 1}}}
            ),
            "run_not_completed": lambda d: d.update(verdict="STOP", stop_reason="x"),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                document = copy.deepcopy(self.document)
                change(document)
                self.assertEqual(
                    _stop(self, self._check, document),
                    reason.removesuffix("_key"),
                )

    def test_summary_output_and_exit(self) -> None:
        summary, output = _run_parts(self.document)
        self.assertEqual(
            _stop(self, launch.check_run, summary, 2, output, self.selection),
            "run_exit_nonzero",
        )
        other = _bytes(
            {"output_sha256": "0" * 64, "stop_reason": None, "verdict": "COMPLETED"}
        )
        self.assertEqual(
            _stop(self, launch.check_run, other, 0, output, self.selection),
            "run_output_digest_mismatch",
        )
        stopped = _bytes(
            {"output_sha256": "0" * 64, "stop_reason": "x", "verdict": "STOP"}
        )
        self.assertEqual(
            _stop(self, launch.check_run, stopped, 0, output, self.selection),
            "run_not_completed",
        )
        uuid = output.replace(
            b'"stage"', b'"note":"01234567-89ab-cdef-0123-456789abcdef","stage"'
        )
        uuid_summary = _bytes(
            {
                "output_sha256": hashlib.sha256(uuid).hexdigest(),
                "stop_reason": None,
                "verdict": "COMPLETED",
            }
        )
        self.assertEqual(
            _stop(self, launch.check_run, uuid_summary, 0, uuid, self.selection),
            "uuid_in_output",
        )
        big = b" " * (launch.PRODUCTION_LIMITS.run_output_cap + 1)
        big_summary = _bytes(
            {
                "output_sha256": hashlib.sha256(big).hexdigest(),
                "stop_reason": None,
                "verdict": "COMPLETED",
            }
        )
        self.assertEqual(
            _stop(self, launch.check_run, big_summary, 0, big, self.selection),
            "run_output_over_cap",
        )


class RealAdapterOutputTests(unittest.TestCase):
    """The adapter's own output for the synthetic fixture passes the launcher readback."""

    def test_adapter_preflight_and_run_pass_the_readback(self) -> None:
        try:
            import _riichilab_hb0_feasibility_fixtures as fx

            from lisjong_arena.riichilab_hb0_feasibility import __main__ as runner
            from lisjong_arena.riichilab_hb0_feasibility import manifest
            from lisjong_arena.riichilab_hb0_feasibility.manifest import Stage
        except ImportError as error:  # the adapter needs the native lisjong wheel
            self.skipTest(f"adapter unavailable: {error}")
        source = _temp(self) / "source"
        source.mkdir()
        identity, order, document = fx.build_source(source)
        with mock.patch.object(manifest, "EXPECTED", identity):
            preflight = runner.encode_document(
                runner.preflight_stage(source, Stage.HB0_2)
            )
            output = runner.encode_document(
                runner.run_stage(source, Stage.HB0_2, launch.RUN_BYTE_LIMIT)
            )
            expected_identity = runner._identity()
        expected = launch.Expected(
            manifest_sha256=identity.manifest_sha256,
            games_total=identity.game_count,
            eligible_games=identity.eligible_count,
            selection_digest=identity.prefix10_digest,
            planned_games=10,
            identity=expected_identity,
        )
        summary = _bytes(
            {
                "output_sha256": hashlib.sha256(output).hexdigest(),
                "stop_reason": None,
                "verdict": "COMPLETED",
            }
        )
        selection = launch.check_preflight(preflight, 0, expected)
        verdict = launch.check_run(summary, 0, output, selection, expected)
        self.assertIn(verdict["verdict"], ("PASS", "HOLD"))
        self.assertEqual(verdict["coverage"]["games"], 10)
        self.assertEqual(verdict["coverage"]["decisions"], 60)
        for game_id in order:
            self.assertNotIn(game_id.encode(), output)


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def _environment() -> dict:
    return {
        "distributions": {
            "lisjong": {
                "version": "0.1.0",
                "record_sha256": "a" * 64,
                "files_verified": 3,
                "direct_url": None,
            }
        },
        "pth": {},
        "native": {
            "wheel": launch.NATIVE_WHEEL_NAME,
            "wheel_sha256": launch.NATIVE_WHEEL_SHA256,
            "files_compared": 2,
        },
        "native_wheel_path": "/home/u/lisjong-runs/arena647/wheel/"
        + launch.NATIVE_WHEEL_NAME,
        "probe": {
            "python_version": "3.14.7",
            "native_source_revision": launch.LISJONG_REVISION,
            "native_api_version": 3,
            "native_scoring_api_version": 1,
        },
    }


def _production_plan(**overrides) -> dict:
    arguments = {
        "kind": "hb0.2",
        "evidence_dir": "/home/u/lisjong-runs/arena647/hb0-2/launch",
        "unit": launch.PRODUCTION_UNIT,
        "python": "/home/u/lisjong-runs/arena647/venv/bin/python",
        "launcher_path": "/home/u/lisjong-runs/arena647/launcher/scripts/hb0_647_launch.py",
        "launcher_sha256": "b" * 64,
        "launcher_revision": "c" * 40,
        "environment": _environment(),
        "source_dir": launch.DEFAULT_SOURCE,
        "ticket_comment_id": 1234,
    }
    arguments.update(overrides)
    return launch.build_plan(**arguments)


class ReadbackSchemaTests(unittest.TestCase):
    """R5: fixed shapes, strict types, decoded UUID check, byte consistency."""

    def setUp(self) -> None:
        self.selection = launch.synthetic_selection()
        self.document = launch.synthetic_run()

    def _reason(self, change) -> str:
        document = copy.deepcopy(self.document)
        change(document)
        summary, output = _run_parts(document)
        return _stop(self, launch.check_run, summary, 0, output, self.selection)

    def test_unknown_stratum_dimension_or_label_is_refused(self) -> None:
        def dimension(d):
            d["results"]["strata"]["surprise_dimension"] = {
                "x": {"positive": {"rows": 1, "episodes": 1, "uuids": 1}}
            }

        def label(d):
            d["results"]["strata"]["observer_seat"] = {
                "free text": {"positive": {"rows": 1, "episodes": 1, "uuids": 1}}
            }

        def status(d):
            d["results"]["strata"]["observer_seat"] = {
                "0": {"maybe": {"rows": 1, "episodes": 1, "uuids": 1}}
            }

        def leaf(d):
            d["results"]["strata"]["observer_seat"] = {
                "0": {"positive": {"rows": 1, "episodes": 1, "uuids": 1, "x": 1}}
            }

        def order(d):
            d["results"]["strata"]["observer_seat"] = {
                "0": {"positive": {"rows": 1, "episodes": 2, "uuids": 1}}
            }

        for name, change in {
            "dimension": dimension,
            "label": label,
            "status": status,
            "leaf": leaf,
            "order": order,
        }.items():
            with self.subTest(name=name):
                self.assertEqual(self._reason(change), "strata_schema_invalid")

    def test_loose_numeric_equality_is_refused(self) -> None:
        def unknown_false(d):
            d["results"]["surfaces"]["player_safe_snapshot"]["unknown_decisions"] = (
                False
            )

        def completed_float(d):
            d["audit"]["completed_games"]["games"] = float(
                d["audit"]["completed_games"]["games"]
            )

        def mech_float(d):
            mech = d["results"]["surfaces"]["wait_mechanisms"]
            mech["rows"] = float(mech["rows"])

        for name, change in {
            "unknown_false": unknown_false,
            "completed_float": completed_float,
            "mech_float": mech_float,
        }.items():
            with self.subTest(name=name):
                self.assertTrue(self._reason(change))

    def test_the_nine_kinds_slice_is_a_legal_decision_slice(self) -> None:
        self.assertEqual(len(launch.DECISION_SLICES), 14)
        document = copy.deepcopy(self.document)
        results = document["results"]
        total = results["decision_slices"]["turn_discard"]
        results["decision_slices"] = {
            "turn_discard": total - 1,
            "turn_ryukyoku": 1,
        }
        results["strata"] = {
            "decision_slice": {
                "turn_ryukyoku": {"positive": {"rows": 1, "episodes": 1, "uuids": 1}}
            }
        }
        summary, output = _run_parts(document)
        launch.check_run(summary, 0, output, self.selection)

    def test_a_sparse_stratum_is_legal(self) -> None:
        def sparse(d):
            d["results"]["strata"] = {
                "observer_seat": {
                    "3": {"negative": {"rows": 2, "episodes": 1, "uuids": 1}}
                }
            }

        document = copy.deepcopy(self.document)
        sparse(document)
        summary, output = _run_parts(document)
        launch.check_run(summary, 0, output, self.selection)

    def test_a_number_cannot_stand_in_for_a_required_map(self) -> None:
        for name in ("validation_totals", "start_game", "red_five"):
            with self.subTest(name=name):
                reason = self._reason(lambda d, n=name: d["results"].update({n: 5}))
                self.assertEqual(reason, "results_schema_invalid")

    def test_bool_and_float_cannot_pass_as_integers(self) -> None:
        self.assertEqual(
            self._reason(lambda d: d["progress"].update(not_started_games=False)),
            "run_progress_invalid",
        )
        self.assertEqual(
            self._reason(lambda d: d["progress"].update(planned_games=10.0)),
            "run_progress_invalid",
        )
        self.assertEqual(
            self._reason(lambda d: d["audit"]["unknown"].update(selection_unknown=0)),
            "audit_invalid",
        )
        self.assertFalse(launch.same(10.0, 10))
        self.assertFalse(launch.same(False, 0))
        self.assertTrue(launch.same({"a": [1, True]}, {"a": [1, True]}))

    def test_an_escaped_uuid_is_found_after_decoding(self) -> None:
        text = "123e4567-e89b-12d3-a456-426614174000"
        escaped = "".join(f"\\u{ord(c):04x}" for c in text)
        document = copy.deepcopy(self.document)
        summary, output = _run_parts(document)
        output = output.replace(
            b'"schema"', b'"x' + escaped.encode() + b'":0,"schema"', 1
        )
        head = json.loads(summary)
        head["output_sha256"] = hashlib.sha256(output).hexdigest()
        self.assertNotIn(text.encode(), output)
        self.assertEqual(
            _stop(self, launch.check_run, _bytes(head), 0, output, self.selection),
            "uuid_in_output",
        )
        with self.assertRaises(launch.Stop):
            launch.no_uuid_decoded({"k": ["a", text]})

    def test_regex_shaped_but_unknown_vocabulary_is_refused(self) -> None:
        leaf = {"positive": {"rows": 1, "episodes": 1, "uuids": 1}}
        for dimension, label in (
            ("observer_seat", "9"),
            ("observer_seat", "unexpected"),
            ("wait_class", "9_9"),
            ("target_dealer", "maybe"),
            ("observer_riichi", "ghost"),
            ("category_turn", "open/99+"),
            ("target_offset", "0"),
            ("target_bot", "bot-1"),
            ("target_bot", "999"),
            ("decision_slice", "unknown_slice"),
        ):
            with self.subTest(dimension=dimension, label=label):
                reason = self._reason(
                    lambda d, k=dimension, v=label: d["results"]["strata"].update(
                        {k: {v: leaf}}
                    )
                )
                self.assertEqual(reason, "strata_schema_invalid")

    def test_fixed_maps_need_their_keys_and_integer_counts(self) -> None:
        cases = {
            "tsumo missing": lambda d: d["results"]["validation_totals"].pop("tsumo"),
            "mode key missing": lambda d: d["results"]["start_game"].pop(
                "game_mode_absent"
            ),
            "category missing": lambda d: d["results"]["category_episodes"].pop("open"),
            "category float": lambda d: d["results"]["category_episodes"][
                "open"
            ].update(positive_episodes=1.0),
            "wait class missing": lambda d: d["results"]["riichi_accepted_support"][
                "wait_classes"
            ].pop("wind"),
            "tile bool": lambda d: d["results"]["riichi_accepted_support"][
                "tiles_low_support"
            ].update({"1m": True}),
            "red five suit missing": lambda d: d["results"]["red_five"].pop("s"),
            "slice sum": lambda d: d["results"]["decision_slices"].update(
                turn_discard=1
            ),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self._reason(change), "results_schema_invalid")

    def test_float_and_bool_are_refused_in_the_other_comparisons(self) -> None:
        self.assertEqual(
            self._reason(lambda d: d["selection"].update(planned_games=10.0)),
            "run_selection_mismatch",
        )
        self.assertEqual(
            self._reason(lambda d: d["audit"]["completed_games"].update(games=10.0)),
            "audit_denominator_mismatch",
        )
        summary, output = _run_parts(self.document)
        for code in (False, 0.0):
            with self.subTest(code=code):
                self.assertEqual(
                    _stop(
                        self, launch.check_run, summary, code, output, self.selection
                    ),
                    "run_exit_nonzero",
                )
        good = launch.synthetic_preflight()
        identity = copy.deepcopy(good)
        identity["selection"]["planned_games"] = 10.0
        self.assertEqual(
            _stop(self, launch.check_preflight, _bytes(identity), 0),
            "selection_invalid",
        )
        self.assertEqual(
            _stop(self, launch.check_preflight, _bytes(good), False),
            "preflight_exit_nonzero",
        )

    def test_byte_counts_must_agree_with_each_other(self) -> None:
        bytes_ = self.document["bytes"]
        self.assertLessEqual(bytes_["upper_bound_charged"], bytes_["run_charged"])
        self.assertEqual(
            self._reason(
                lambda d: d["bytes"].update(
                    run_charged=10, upper_bound_charged=11, max_game_charged=5
                )
            ),
            "run_bytes_invalid",
        )
        self.assertEqual(
            self._reason(
                lambda d: d["bytes"].update(
                    run_charged=10, upper_bound_charged=0, max_game_charged=11
                )
            ),
            "run_bytes_invalid",
        )


class PlanTests(unittest.TestCase):
    def test_canonical_plan_validates_and_binds_everything(self) -> None:
        plan = _production_plan()
        data = launch.canonical(plan)
        self.assertEqual(
            launch.validate_plan(data, hashlib.sha256(data).hexdigest()), plan
        )
        self.assertEqual(plan["adapter"]["revision"], launch.ADAPTER_REVISION)
        self.assertEqual(
            plan["input"]["prefix10_digest"], launch.EXPECTED.selection_digest
        )
        self.assertEqual(plan["limits"]["runtime_max_sec"], 840)
        self.assertEqual(
            plan["limits"]["memory_max"]
            + launch.OUTER_DATA_LIMIT
            + launch.CHILD_DATA_LIMIT,
            2016 * launch.MIB,
        )
        self.assertLessEqual(2016 * launch.MIB, launch.CAP_MEMORY)
        self.assertNotIn("child_rss_limit", plan["outer"])
        self.assertNotIn("memory_tree_limit", plan["outer"])
        self.assertEqual(plan["run_byte_limit"], 24 * launch.MIB)

    def test_digest_canonical_form_and_rebuild_are_enforced(self) -> None:
        plan = _production_plan()
        data = launch.canonical(plan)
        self.assertEqual(
            _stop(self, launch.validate_plan, data, "0" * 64), "plan_digest_mismatch"
        )
        pretty = json.dumps(plan, indent=1, sort_keys=True).encode()
        self.assertEqual(
            _stop(
                self, launch.validate_plan, pretty, hashlib.sha256(pretty).hexdigest()
            ),
            "plan_not_canonical",
        )
        for change in (
            lambda p: p["limits"].update(runtime_max_sec=900),
            lambda p: p["adapter"]["blobs"].update({"x.py": "0" * 40}),
            lambda p: p["input"].update(planned_games=11),
            lambda p: p.update(run_byte_limit=1),
            lambda p: p.update(runner="synthetic"),
            lambda p: p.update(unit="hb02-other"),
        ):
            tampered = copy.deepcopy(plan)
            change(tampered)
            data = launch.canonical(tampered)
            with self.subTest(change=change):
                with self.assertRaises(launch.Stop):
                    launch.validate_plan(data, hashlib.sha256(data).hexdigest())

    def test_production_plan_rejects_test_limits_and_rehearsal_takes_them(self) -> None:
        small = launch.probe_limits("oom")
        self.assertEqual(
            _stop(self, _production_plan, limits=small), "plan_kind_invalid"
        )
        plan = launch.build_plan(
            kind="rehearsal",
            evidence_dir="/home/u/r/oom",
            unit="hb02-rh-oom",
            python="/home/u/venv/bin/python",
            launcher_path="/home/u/l/scripts/hb0_647_launch.py",
            launcher_sha256="b" * 64,
            launcher_revision="c" * 40,
            environment=_environment(),
            probe="oom",
            limits=small,
        )
        data = launch.canonical(plan)
        self.assertEqual(
            launch.validate_plan(data, hashlib.sha256(data).hexdigest())["probe"], "oom"
        )
        self.assertNotIn("input", plan)

    def test_adapter_blobs_are_the_files_at_the_adapter_revision(self) -> None:
        for relative, blob in launch.ADAPTER_BLOBS.items():
            data = (ROOT / "src" / relative).read_bytes()
            with self.subTest(relative=relative):
                self.assertEqual(
                    launch.git_blob_sha1(data.replace(b"\r\n", b"\n")), blob
                )


# ---------------------------------------------------------------------------
# environment identity
# ---------------------------------------------------------------------------


def _record_hash(data: bytes) -> str:
    return (
        "sha256="
        + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    )


class FakeSite:
    """A fake venv with dist-infos whose RECORD hashes are real."""

    def __init__(self, base: Path) -> None:
        self.venv = base / "venv"
        self.site = self.venv / "lib" / "python3.14" / "site-packages"
        self.site.mkdir(parents=True)

    def dist(
        self, name: str, version: str, files: dict[str, bytes], direct_url=None
    ) -> Path:
        info = self.site / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_bytes(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n".encode()
        )
        rows = []
        for relative, data in files.items():
            path = self.site / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            rows.append(f"{relative},{_record_hash(data)},{len(data)}")
        metadata = (info / "METADATA").read_bytes()
        rows.append(f"{info.name}/METADATA,{_record_hash(metadata)},{len(metadata)}")
        if direct_url is not None:
            encoded = json.dumps(direct_url).encode()
            (info / "direct_url.json").write_bytes(encoded)
            rows.append(
                f"{info.name}/direct_url.json,{_record_hash(encoded)},{len(encoded)}"
            )
        rows.append(f"{info.name}/RECORD,,")
        (info / "RECORD").write_bytes(("\n".join(rows) + "\n").encode())
        return info


def _build_fake_environment(base: Path) -> FakeSite:
    site = FakeSite(base)
    adapter_files = {
        relative: (ROOT / "src" / relative).read_bytes().replace(b"\r\n", b"\n")
        for relative in launch.ADAPTER_BLOBS
    }
    for name, (url, commit) in launch.VCS_REVISIONS.items():
        files = (
            adapter_files
            if name == "lisjong-arena"
            else {f"{name.replace('-', '_')}/__init__.py": b"x = 1\n"}
        )
        site.dist(
            name,
            "0.1.0",
            files,
            {"url": url, "vcs_info": {"vcs": "git", "commit_id": commit}},
        )
    site.dist("lisjong-native", "0.1.0", {"_lisjong_native.so": b"\x7fELF"})
    site.dist("riichienv", "0.4.12", {"riichienv/__init__.py": b""})
    site.dist("websockets", "17.0.1", {"websockets/__init__.py": b""})
    return site


class EnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = _build_fake_environment(_temp(self))

    def test_measures_a_consistent_environment(self) -> None:
        measured = launch.measure_environment(self.fake.site, self.fake.venv, None)
        self.assertEqual(
            set(measured["distributions"]), set(launch.REQUIRED_DISTRIBUTIONS)
        )
        self.assertEqual(
            measured, launch.measure_environment(self.fake.site, self.fake.venv, None)
        )

    def test_tampering_and_editable_installs_stop(self) -> None:
        (self.fake.site / "riichienv" / "__init__.py").write_bytes(b"changed")
        self.assertEqual(
            _stop(
                self, launch.measure_environment, self.fake.site, self.fake.venv, None
            ),
            "record_hash_mismatch",
        )

    def test_editable_pth_stops(self) -> None:
        (self.fake.site / "__editable__.lisjong-0.1.0.pth").write_bytes(b"/elsewhere\n")
        self.assertEqual(
            _stop(
                self, launch.measure_environment, self.fake.site, self.fake.venv, None
            ),
            "editable_install",
        )

    def test_wrong_vcs_commit_and_adapter_blob_stop(self) -> None:
        info = next(self.fake.site.glob("lisjong_engine-*.dist-info"))
        encoded = json.dumps(
            {
                "url": launch.VCS_REVISIONS["lisjong-engine"][0],
                "vcs_info": {"vcs": "git", "commit_id": "0" * 40},
            }
        ).encode()
        (info / "direct_url.json").write_bytes(encoded)
        rows = [
            row
            for row in (info / "RECORD").read_text().splitlines()
            if "direct_url.json" not in row
        ]
        rows.insert(
            0, f"{info.name}/direct_url.json,{_record_hash(encoded)},{len(encoded)}"
        )
        (info / "RECORD").write_text("\n".join(rows) + "\n")
        self.assertEqual(
            _stop(
                self, launch.measure_environment, self.fake.site, self.fake.venv, None
            ),
            "vcs_revision_mismatch",
        )

    def test_an_archive_wheel_without_a_ledger_entry_is_refused(self) -> None:
        for name, (url, commit) in launch.VCS_REVISIONS.items():
            with self.subTest(name=name):
                base = _temp(self)
                fake = _build_fake_environment(base)
                prefix = name.replace("-", "_")
                info = next(fake.site.glob(f"{prefix}-*.dist-info"))
                encoded = json.dumps(
                    {
                        "url": "https://example.invalid/any.whl",
                        "archive_info": {"hashes": {"sha256": "a" * 64}},
                    }
                ).encode()
                (info / "direct_url.json").write_bytes(encoded)
                rows = [
                    row
                    for row in (info / "RECORD").read_text().splitlines()
                    if "direct_url.json" not in row
                ]
                rows.insert(
                    0,
                    f"{info.name}/direct_url.json,{_record_hash(encoded)},{len(encoded)}",
                )
                (info / "RECORD").write_text("\n".join(rows) + "\n")
                self.assertEqual(
                    _stop(self, launch.measure_environment, fake.site, fake.venv, None),
                    "vcs_identity_unbound",
                )
                ledger = {name: ("a" * 64, url, commit)}
                with mock.patch.object(launch, "VCS_WHEEL_LEDGER", ledger):
                    launch.measure_environment(fake.site, fake.venv, None)
                wrong = {name: ("a" * 64, url, "0" * 40)}
                with mock.patch.object(launch, "VCS_WHEEL_LEDGER", wrong):
                    self.assertEqual(
                        _stop(
                            self, launch.measure_environment, fake.site, fake.venv, None
                        ),
                        "vcs_identity_unbound",
                    )

    def test_native_wheel_must_be_the_fixed_file(self) -> None:
        wheel = _temp(self) / launch.NATIVE_WHEEL_NAME
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            data = b"\x7fELF"
            archive.writestr("_lisjong_native.so", data)
            archive.writestr(
                "lisjong_native-0.1.0.dist-info/RECORD",
                f"_lisjong_native.so,{_record_hash(data)},4\n",
            )
        wheel.write_bytes(buffer.getvalue())
        self.assertEqual(
            _stop(
                self, launch.measure_environment, self.fake.site, self.fake.venv, wheel
            ),
            "native_wheel_mismatch",
        )
        with mock.patch.object(
            launch, "NATIVE_WHEEL_SHA256", hashlib.sha256(buffer.getvalue()).hexdigest()
        ):
            measured = launch.measure_environment(self.fake.site, self.fake.venv, wheel)
        self.assertEqual(measured["native"]["files_compared"], 1)

    def test_identity_probe_document(self) -> None:
        site = Path("/v/lib/python3.14/site-packages")
        good = {
            "python_version": "3.14.7",
            "implementation": "cpython",
            "gil_disabled": False,
            "prefix": "/v",
            "purelib": str(site),
            "platlib": str(site),
            "path": ["/usr/lib/python314.zip", str(site)],
            "native": {
                "source_revision": launch.LISJONG_REVISION,
                "api_version": 3,
                "scoring_api_version": 1,
                "file": f"{site}/_lisjong_native.so",
            },
            "runner_file": f"{site}/lisjong_arena/riichilab_hb0_feasibility/__main__.py",
            "runner_schema": launch.OUTPUT_SCHEMA,
        }
        if not POSIX:
            self.skipTest("POSIX paths")
        with mock.patch.object(launch.os.path, "realpath", side_effect=lambda p: p):
            self.assertEqual(launch.check_probe(good, site)["native_api_version"], 3)
            for change, reason in (
                (
                    lambda d: d.update(python_version="3.14.6"),
                    "python_version_mismatch",
                ),
                (lambda d: d.update(gil_disabled=True), "python_build_mismatch"),
                (lambda d: d["path"].insert(0, ""), "sys_path_unexpected"),
                (
                    lambda d: d["native"].update(source_revision="0" * 40),
                    "native_revision_mismatch",
                ),
                (
                    lambda d: d.update(runner_file="/elsewhere/__main__.py"),
                    "import_outside_site_packages",
                ),
            ):
                document = copy.deepcopy(good)
                change(document)
                self.assertEqual(
                    _stop(self, launch.check_probe, document, site), reason
                )


# ---------------------------------------------------------------------------
# clocks
# ---------------------------------------------------------------------------


class ClockTests(unittest.TestCase):
    def _sample(self, raw, *, mono=None, boot=None, utc=None):
        mono = raw if mono is None else mono
        return {
            "raw": raw,
            "monotonic": mono,
            "boottime": boot if boot is not None else mono + 100,
            "utc": utc if utc is not None else 1000 + raw,
        }

    def test_gap_suspend_and_utc_jumps_stop(self) -> None:
        check = launch.ClockCheck(self._sample(0.0))
        self.assertEqual(check.observe(self._sample(4.0)), 4.0)
        self.assertEqual(
            _stop(
                self, launch.ClockCheck(self._sample(0.0)).observe, self._sample(5.5)
            ),
            "watch_gap",
        )
        self.assertEqual(
            _stop(
                self,
                launch.ClockCheck(self._sample(0.0)).observe,
                self._sample(1.0, boot=103.0),
            ),
            "suspend_detected",
        )
        self.assertEqual(
            _stop(
                self,
                launch.ClockCheck(self._sample(0.0)).observe,
                self._sample(1.0, utc=1100.0),
            ),
            "utc_step",
        )
        self.assertEqual(
            _stop(
                self, launch.ClockCheck(self._sample(5.0)).observe, self._sample(4.0)
            ),
            "clock_backward",
        )

    def test_past_suspend_before_the_origin_is_not_counted(self) -> None:
        origin = self._sample(0.0, boot=5000.0)
        check = launch.ClockCheck(origin)
        check.observe(self._sample(1.0, boot=5001.0))

    def test_timespans(self) -> None:
        self.assertEqual(launch.parse_timespan("14min"), 840_000_000)
        self.assertEqual(launch.parse_timespan("1min 30s"), 90_000_000)
        self.assertEqual(launch.parse_timespan("100ms"), 100_000)
        self.assertEqual(launch.parse_timespan("0"), 0)
        self.assertIsNone(launch.parse_timespan("infinity"))
        self.assertEqual(
            _stop(self, launch.parse_timespan, "14 minutes"), "timespan_invalid"
        )


# ---------------------------------------------------------------------------
# acceptance
# ---------------------------------------------------------------------------

INVOCATION = "0123456789abcdef0123456789abcdef"


def _service_stdout(plan_sha256: str, *, hold=False, tamper=None) -> bytes:
    """What `serve` writes for a completed synthetic run."""
    preflight = _bytes(launch.synthetic_preflight())
    summary, output = _run_parts(launch.synthetic_run(hold=hold))
    verdict = launch.check_run(summary, 0, output, launch.synthetic_selection())
    record = {
        "schema": launch.LAUNCH_SCHEMA,
        "plan_sha256": plan_sha256,
        "invocation_id": INVOCATION,
        "kind": "hb0.2",
        "verdict": verdict["verdict"],
        "stop_reason": None,
        "hold_reasons": verdict["hold_reasons"],
        "checks": {
            "limits_live_before_input": True,
            "cap_slice_member_and_private_tmpfs": True,
            "network_only_lo": True,
            "source_read_only": True,
            "environment_identity": True,
            "preflight_pass": True,
            "run_completed_and_consistent": True,
        },
        "watch": {"ticks": 100, "latched": None},
        "resources": {"cpu_usage_usec": 1, "memory_peak": 1, "memory_swap_peak": 0},
        "elapsed_at_record": 10.0,
        "phases": {
            "identity": {"end": 0.5},
            "preflight": {"start": 1.0, "end": 2.0, "exit": 0},
            "run": {"start": 2.0, "end": 9.0, "exit": 0},
            "readback": {"end": 9.5},
        },
        "preflight_sha256": hashlib.sha256(preflight).hexdigest(),
        "run_summary_sha256": hashlib.sha256(summary).hexdigest(),
        "run_output_sha256": hashlib.sha256(output).hexdigest(),
        "coverage": verdict["coverage"],
        "warnings": [],
    }
    if tamper:
        tamper(record)
    begin = {
        "schema": launch.FRAME_SCHEMA,
        "plan_sha256": plan_sha256,
        "invocation_id": INVOCATION,
    }
    return b"".join(
        [
            launch.encode_frame("begin", _bytes(begin)),
            launch.encode_frame("preflight", preflight),
            launch.encode_frame(
                "event",
                _bytes({"kind": "phase", "name": "preflight_passed", "t": 2.0}),
            ),
            launch.encode_frame(
                "event", _bytes({"kind": "phase", "name": "run_started", "t": 2.0})
            ),
            launch.encode_frame("runsum", summary),
            launch.encode_frame("run", output),
            launch.encode_frame("launch", _bytes(record)),
        ]
    )


GOOD_CAP = {
    "memory_max": str(launch.CAP_MEMORY),
    "memory_swap_max": "0",
    "cpu_max": launch.CPU_MAX,
    "pids_max": str(launch.CAP_TASKS),
    "memory_peak": 600 * launch.MIB,
    "memory_swap_peak": 0,
    "memory_events": dict.fromkeys(launch.EVENT_KEYS, 0),
}


def _properties(limits: launch.Limits) -> dict:
    span = {
        1_000_000: "1s",
        100_000: "100ms",
        840_000_000: "14min",
        30_000_000: "30s",
        10_000_000: "10s",
        2_000_000: "2s",
        5_000_000: "5s",
        20_000_000: "20s",
        40_000_000: "40s",
        60_000_000: "1min",
    }
    properties = {}
    for name, value in launch.expected_settings(limits).items():
        properties[name] = (
            span.get(value, str(value)) if name in launch._SPAN_SETTINGS else value
        )
    properties.update(
        LoadState="loaded",
        ActiveState="active",
        SubState="exited",
        Result="success",
        InvocationID=INVOCATION,
        ExecMainCode="1",
        ExecMainStatus="0",
        InactiveExitTimestampMonotonic="1000000",
        ExecMainStartTimestampMonotonic="1100000",
        ExecMainExitTimestampMonotonic="300000000",
        CPUUsageNSec="200000000000",
        NRestarts="0",
        ControlGroup="/user.slice/hb02-launch.service",
    )
    return properties


GONE_CGROUP = {"exists": False, "procs": None, "populated": None}
NO_EVENTS = dict.fromkeys(launch.EVENT_KEYS, 0)
UNKNOWN_EVENTS = "unknown"  # missing or decreasing: slice_events_delta -> None


def _ended(limits: launch.Limits, *, result="success", code="1", status="0", runtime=1):
    """What systemd shows once the unit ended: its cgroup is already released."""
    return _properties(limits) | {
        "ActiveState": "active" if result == "success" else "failed",
        "SubState": "exited" if result == "success" else "failed",
        "Result": result,
        "ExecMainCode": code,
        "ExecMainStatus": status,
        "ControlGroup": "",
        "InactiveExitTimestampMonotonic": "1000000",
        "ExecMainStartTimestampMonotonic": "1000000",
        "ExecMainExitTimestampMonotonic": str(1_000_000 + int(runtime * 1e6)),
        "CPUUsageNSec": "1000000000",
    }


GOOD_RECOVERY = {
    "stop_exit": 0,
    "unit_inactive": True,
    "group_known": True,
    "cgroup_dir_exists": False,
    "procs_after": None,
    "populated_after": None,
}


class AcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = _production_plan()
        data = launch.canonical(self.plan)
        self.sha = hashlib.sha256(data).hexdigest()
        self.limits = launch.PRODUCTION_LIMITS

    def _evaluate(
        self,
        *,
        properties=None,
        cgroup="default",
        stdout=None,
        outer=None,
        files=None,
        stop_code=0,
        evidence=None,
        cap=None,
        recovery="default",
        events="default",
    ):
        values = {
            "plan": self.plan,
            "plan_sha256": self.sha,
            "properties": properties or _properties(self.limits),
            "cgroup": GONE_CGROUP if cgroup == "default" else cgroup,
            "slice_events": NO_EVENTS if events == "default" else events,
            "stop_code": stop_code,
            "after_stop": {"LoadState": "not-found", "ActiveState": "inactive"},
            "files": files or list(launch.EVIDENCE_FILES),
            "stdout": _service_stdout(self.sha) if stdout is None else stdout,
            "stderr_size": 0,
            "outer": outer
            or {
                "start_elapsed": 1.0,
                "accept_elapsed": 2.0,
                "cpu_seconds": 1.0,
                "max_rss_bytes": 30 * launch.MIB,
                "children_max_rss_bytes": 20 * launch.MIB,
                "clock_ok": True,
                "start_control_group": "/user.slice/hb02-launch.service",
                "start_invocation": INVOCATION,
                "end_state_in_time": True,
            },
            "cap_slice": GOOD_CAP if cap is None else cap,
            "recovery": GOOD_RECOVERY if recovery == "default" else recovery,
            "evidence_check": evidence
            or {
                "latch_ok": True,
                "plan_ok": True,
                "stderr": {"bytes": 0, "sha256": "0" * 64},
                "stderr_marker": None,
            },
        }
        return launch.evaluate_acceptance(**values)

    def test_begin_is_bound_even_when_the_rest_of_the_stream_is_garbage(self) -> None:
        def stream(sha: str) -> bytes:
            begin = launch.canonical(
                {
                    "schema": launch.FRAME_SCHEMA,
                    "plan_sha256": sha,
                    "invocation_id": INVOCATION,
                }
            )
            return launch.encode_frame("begin", begin) + b"\0" * 4096

        own = self._evaluate(stdout=stream(self.sha))["reasons"]
        self.assertIn("records:frame_header_invalid", own)
        self.assertNotIn("records:begin_mismatch", own)
        other = self._evaluate(stdout=stream("f" * 64))["reasons"]
        self.assertIn("records:begin_mismatch", other)
        self.assertNotIn("records:frame_header_invalid", other)
        broken = self._evaluate(stdout=b"\0" * 4096)["reasons"]
        self.assertIn("records:begin_invalid", broken)

    def test_production_acceptance_needs_a_confirmed_recovery(self) -> None:
        self.assertEqual(self._evaluate()["verdict"], "ACCEPTED")
        for name, recovery in {
            "missing": None,
            "group_unknown": dict(GOOD_RECOVERY, group_known=False),
            "leftover_dir": dict(
                GOOD_RECOVERY,
                cgroup_dir_exists=True,
                procs_after=[123],
                populated_after=1,
            ),
            "stop_failed": dict(GOOD_RECOVERY, stop_exit=1),
        }.items():
            with self.subTest(name=name):
                result = self._evaluate(recovery=recovery)
                self.assertNotEqual(result["verdict"], "ACCEPTED")
                self.assertIn("recovery_unconfirmed", result["reasons"])

    def test_complete_run_is_accepted_and_hold_is_hold(self) -> None:
        acceptance = self._evaluate()
        self.assertEqual(acceptance["verdict"], "ACCEPTED", acceptance["reasons"])
        self.assertEqual(acceptance["systemd"]["main_runtime_usec"], 298_900_000)
        hold = self._evaluate(stdout=_service_stdout(self.sha, hold=True))
        self.assertEqual(hold["verdict"], "HOLD", hold["reasons"])

    def test_systemd_failures_are_invalid(self) -> None:
        cases = {
            "unit_result_not_success": {"Result": "timeout"},
            "main_exit_nonzero": {"ExecMainStatus": "2"},
            "unit_restarted": {"NRestarts": "1"},
            "main_runtime_over_limit": {
                "ExecMainExitTimestampMonotonic": str(1_100_000 + 820_000_001)
            },
            "service_wall_over_limit": {
                "InactiveExitTimestampMonotonic": "1",
                "ExecMainStartTimestampMonotonic": "60000000",
                "ExecMainExitTimestampMonotonic": "851000002",
            },
            "service_cpu_over_limit": {"CPUUsageNSec": str(850 * 10**9 + 1)},
            "timestamps_unreadable": {"ExecMainExitTimestampMonotonic": "0"},
            "settings_mismatch": {"RuntimeMaxUSec": "15min"},
            "unit_not_exited": {"SubState": "running"},
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                properties = _properties(self.limits) | change
                acceptance = self._evaluate(properties=properties)
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIn(reason, acceptance["reasons"])

    def test_cgroup_and_file_failures_are_invalid(self) -> None:
        left = {"exists": True, "procs": [42], "populated": 1}
        cases = [
            ({"cgroup": None}, "cgroup_unreadable"),
            ({"cgroup": left}, "processes_remain"),
            ({"cgroup": left | {"procs": None}}, "processes_remain"),
            ({"events": None}, "memory_events_unknown"),
            *(
                ({"events": NO_EVENTS | {k: 1}}, "memory_events_nonzero")
                for k in launch.EVENT_KEYS
            ),
            (
                {"cap": GOOD_CAP | {"memory_swap_peak": None}},
                "cap_slice_swap_used_or_unreadable",
            ),
            (
                {"cap": GOOD_CAP | {"memory_swap_peak": 4096}},
                "cap_slice_swap_used_or_unreadable",
            ),
            ({"files": [*launch.EVIDENCE_FILES, "extra"]}, "evidence_files_unexpected"),
            ({"stop_code": 1}, "unit_stop_failed"),
            (
                {
                    "outer": {
                        "start_elapsed": 31.0,
                        "accept_elapsed": 1.0,
                        "cpu_seconds": 1.0,
                        "max_rss_bytes": 1,
                        "clock_ok": True,
                    }
                },
                "start_over_time",
            ),
            (
                {
                    "outer": {
                        "start_elapsed": 1.0,
                        "accept_elapsed": 31.0,
                        "cpu_seconds": 1.0,
                        "max_rss_bytes": 1,
                        "clock_ok": True,
                    }
                },
                "accept_over_time",
            ),
            (
                {
                    "outer": {
                        "start_elapsed": 1.0,
                        "accept_elapsed": 1.0,
                        "cpu_seconds": 11.0,
                        "max_rss_bytes": 1,
                        "clock_ok": True,
                    }
                },
                "outer_cpu_over_limit",
            ),
            (
                {
                    "outer": {
                        "start_elapsed": 1.0,
                        "accept_elapsed": 1.0,
                        "cpu_seconds": 1.0,
                        "max_rss_bytes": 1,
                        "clock_ok": False,
                    }
                },
                "outer_clock_invalid",
            ),
        ]
        for change, reason in cases:
            with self.subTest(reason=reason):
                acceptance = self._evaluate(**change)
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIn(reason, acceptance["reasons"])

    def test_a_released_cgroup_is_accepted_only_when_it_is_really_gone(self) -> None:
        # #647 comment 7952018524: systemd v255 removes the empty cgroup at `exited`.
        released = _properties(self.limits) | {"ControlGroup": ""}
        empty = {"exists": True, "procs": [], "populated": 0}
        accepted = self._evaluate(properties=released)
        self.assertEqual(accepted["verdict"], "ACCEPTED", accepted["reasons"])
        self.assertEqual(self._evaluate(cgroup=empty)["verdict"], "ACCEPTED")
        for name, change in {
            "released_but_dir_exists": {"properties": released, "cgroup": empty},
            "released_and_path_unknown": {"properties": released, "cgroup": None},
            "other_group": {
                "properties": released | {"ControlGroup": "/elsewhere.service"}
            },
        }.items():
            with self.subTest(name=name):
                reasons = self._evaluate(**change)["reasons"]
                self.assertIn("control_group_changed", reasons)

    def test_slice_events_are_a_difference_and_unknown_is_not_zero(self) -> None:
        def snapshot(**events):
            return GOOD_CAP | {"memory_events": NO_EVENTS | events}

        # events of an earlier probe do not count, its own do
        self.assertEqual(
            launch.slice_events_delta(snapshot(oom_kill=3), snapshot(oom_kill=3)),
            NO_EVENTS,
        )
        self.assertEqual(
            launch.slice_events_delta(snapshot(max=1), snapshot(max=4, oom_kill=1)),
            NO_EVENTS | {"max": 3, "oom_kill": 1},
        )
        for before, after in (
            (None, snapshot()),
            (snapshot(), None),
            (snapshot(), GOOD_CAP | {"memory_events": None}),
            (snapshot(), snapshot(oom=None)),
            (snapshot(oom_kill=2), snapshot(oom_kill=1)),
        ):
            self.assertIsNone(launch.slice_events_delta(before, after))

    def test_records_must_agree_with_systemd_and_the_independent_readback(self) -> None:
        cases = {
            "records:frame_truncated": _service_stdout(self.sha)[:-3],
            "records:begin_mismatch": _service_stdout("f" * 64),
            "records:launch_not_pass": _service_stdout(
                self.sha,
                tamper=lambda r: r.update(verdict="STOP", stop_reason="deadline"),
            ),
            "records:readback_disagrees_with_launch": _service_stdout(
                self.sha, tamper=lambda r: r["coverage"].update(decisions=1)
            ),
            "records:run_output_digest_mismatch": _service_stdout(
                self.sha, tamper=lambda r: r.update(run_output_sha256="0" * 64)
            ),
            "records:launch_phases_invalid": _service_stdout(
                self.sha, tamper=lambda r: r["phases"]["run"].update(exit=2)
            ),
        }
        for reason, stdout in cases.items():
            with self.subTest(reason=reason):
                acceptance = self._evaluate(stdout=stdout)
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIn(reason, acceptance["reasons"])
        hold_claimed_pass = _service_stdout(
            self.sha,
            hold=True,
            tamper=lambda r: r.update(verdict="PASS", hold_reasons=[]),
        )
        self.assertIn(
            "records:readback_disagrees_with_launch",
            self._evaluate(stdout=hold_claimed_pass)["reasons"],
        )
        other = _properties(self.limits) | {"InvocationID": "f" * 32}
        self.assertIn(
            "records:begin_mismatch", self._evaluate(properties=other)["reasons"]
        )

    def test_acceptance_is_publishable(self) -> None:
        encoded = launch.canonical(self._evaluate())
        self.assertIsNone(launch.UUID.search(encoded))
        self.assertNotIn(b"/home/", encoded)


# ---------------------------------------------------------------------------
# unit command
# ---------------------------------------------------------------------------


class UnitCommandTests(unittest.TestCase):
    def test_systemd_run_carries_every_fixed_property(self) -> None:
        plan = _production_plan()
        argv = launch.unit_argv(plan, "d" * 64)
        properties = [argv[i + 1] for i, word in enumerate(argv) if word == "-p"]
        for required in (
            "Type=exec",
            "Restart=no",
            "KillMode=control-group",
            "OOMPolicy=kill",
            "MemoryMax=2013265920",
            "MemorySwapMax=0",
            "CPUQuota=100%",
            "RuntimeMaxSec=840",
            "TimeoutStopSec=10",
            "PrivateNetwork=yes",
            "ProtectSystem=strict",
            "ProtectHome=read-only",
            "RestrictAddressFamilies=",
            "LimitFSIZE=50331648",
            "TemporaryFileSystem=/srv:size=41943040,mode=0700",
            "WorkingDirectory=/srv",
            "TemporaryFileSystem=/tmp:size=16777216,mode=0700",
            "TasksMax=32",
        ):
            self.assertIn(required, properties)
        self.assertIn("--remain-after-exit", argv)
        self.assertNotIn("--collect", argv)
        self.assertFalse(any(p.startswith("ReadWritePaths") for p in properties))
        self.assertFalse(any(launch.DEFAULT_SOURCE in p for p in properties))
        self.assertEqual(
            argv[-5:],
            ["serve", "--evidence", plan["evidence_dir"], "--plan-sha256", "d" * 64],
        )

    def test_isolation_settings_are_read_back(self) -> None:
        # #647 comment 7951207988: `none` is refused by systemd-run, and strict alone
        # leaves /home writable. What systemd reports must be the full restriction.
        limits = launch.PRODUCTION_LIMITS
        good = _properties(limits)
        self.assertEqual(launch.settings_mismatch(good, limits), [])
        for name, value in (
            ("RestrictAddressFamilies", None),  # unrestricted: not printed
            ("RestrictAddressFamilies", "~"),
            ("RestrictAddressFamilies", "AF_UNIX"),
            ("ProtectHome", "no"),
            ("WorkingDirectory", "/work"),
        ):
            with self.subTest(name=name, value=value):
                changed = {k: v for k, v in good.items() if k != name}
                if value is not None:
                    changed[name] = value
                self.assertEqual(launch.settings_mismatch(changed, limits), [name])
        for name in launch.expected_settings(limits):
            self.assertIn(name, launch.SHOW_PROPERTIES)

    def test_rehearsal_units_have_the_same_property_names(self) -> None:
        rehearsal = launch.build_plan(
            kind="rehearsal",
            evidence_dir="/home/u/lisjong-runs/arena647/hb0-2/rehearsal/normal",
            unit="hb02-rh-normal",
            python="/home/u/lisjong-runs/arena647/venv/bin/python",
            launcher_path="/home/u/lisjong-runs/arena647/launcher/scripts/hb0_647_launch.py",
            launcher_sha256="b" * 64,
            launcher_revision="c" * 40,
            environment=_environment(),
            probe="normal",
            limits=launch.probe_limits("normal"),
        )

        def names(plan):
            argv = launch.unit_argv(plan, "d" * 64)
            return [
                argv[i + 1].split("=", 1)[0]
                for i, word in enumerate(argv)
                if word == "-p"
            ]

        self.assertEqual(names(rehearsal), names(_production_plan()))

    def test_every_probe_has_limits_and_an_expectation(self) -> None:
        self.assertEqual(set(launch.PROBES), set(launch.PROBE_PLAN))
        for probe in launch.PROBES:
            limits = launch.probe_limits(probe)
            if probe == "runtime_timeout":  # systemd's runtime limit must strike first
                self.assertLess(limits.runtime_max_sec, limits.self_stop_deadline)
            else:  # the launcher stops itself before systemd's last line
                self.assertLess(limits.self_stop_deadline, limits.runtime_max_sec)
            self.assertLessEqual(limits.memory_max, launch.PRODUCTION_LIMITS.memory_max)
        production = launch.PRODUCTION_LIMITS
        self.assertLess(production.self_stop_deadline, production.runtime_max_sec)
        self.assertEqual(production.runtime_max_sec + production.timeout_stop_sec, 850)
        self.assertLessEqual(production.service_cpu_limit + launch.OUTER_CPU_LIMIT, 900)


# ---------------------------------------------------------------------------
# POSIX: latch, child supervision, start and accept against a fake systemd
# ---------------------------------------------------------------------------


@unittest.skipUnless(POSIX, "POSIX process and permission semantics")
class LatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = _temp(self)
        os.chmod(self.base, 0o700)
        self.plan = _production_plan(evidence_dir=str(self.base / "launch"))
        self.data = launch.canonical(self.plan)
        self.sha = hashlib.sha256(self.data).hexdigest()

    def test_latch_is_used_once(self) -> None:
        evidence = launch.latch(self.plan, self.data, self.sha, 1.0)
        self.assertEqual(sorted(os.listdir(evidence)), sorted(launch.EVIDENCE_FILES))
        self.assertEqual((evidence / "plan.json").read_bytes(), self.data)
        self.assertEqual(
            json.loads((evidence / "latch.json").read_bytes())["plan_sha256"], self.sha
        )
        self.assertEqual(
            _stop(self, launch.latch, self.plan, self.data, self.sha, 2.0),
            "latch_exists",
        )

    def test_partial_latch_counts_as_used(self) -> None:
        (self.base / "launch").mkdir()
        self.assertEqual(
            _stop(self, launch.latch, self.plan, self.data, self.sha, 1.0),
            "latch_exists",
        )

    def test_group_writable_parent_is_refused(self) -> None:
        os.chmod(self.base, 0o770)
        self.assertEqual(
            _stop(self, launch.latch, self.plan, self.data, self.sha, 1.0),
            "evidence_parent_invalid",
        )
        self.assertFalse((self.base / "launch").exists())


@unittest.skipUnless(POSIX, "POSIX process groups")
class ChildTests(unittest.TestCase):
    def _watch(self, deadline=60.0):
        limits = dataclasses.replace(
            launch.PRODUCTION_LIMITS, self_stop_deadline=deadline
        )
        watch = launch.Watch(limits, None, lambda value: None)
        watch.start()
        self.addCleanup(watch.stop)
        return watch

    def _child(self, code, **kwargs):
        values = {
            "watch": self._watch(),
            "deadline": 30.0,
            "stdout_cap": 1024,
            "stderr_cap": 1024,
            "stderr_sink": io.BytesIO(),
            "cwd": "/",
        }
        values.update(kwargs)
        return launch.Child([sys.executable, "-I", "-B", "-c", code], **values)

    def test_normal_child_returns_its_stdout(self) -> None:
        child = self._child("print('ok')")
        self.assertEqual(child.run(), 0)
        self.assertEqual(bytes(child.stdout), b"ok\n")

    def test_deadline_and_overflow_kill_the_child(self) -> None:
        began = time.monotonic()
        child = self._child("import time\ntime.sleep(60)", deadline=1.0)
        self.assertEqual(_stop(self, child.run), "phase_deadline")
        self.assertLess(time.monotonic() - began, 20)
        child = self._child(
            "import sys, time\nsys.stdout.write('x' * 5000)\nsys.stdout.flush()\ntime.sleep(60)"
        )
        self.assertEqual(_stop(self, child.run), "child_stdout_over_cap")

    def test_latched_watch_kills_the_child(self) -> None:
        watch = self._watch()
        watch.latch("memory_event")
        child = self._child("import time\ntime.sleep(60)", watch=watch)
        self.assertEqual(_stop(self, child.run), "memory_event")


class FakeSystemd(launch.Systemd):
    """Runs the 'service' synchronously in-process and answers show / stop."""

    def __init__(
        self, test, *, cgroup_root: Path, stdout_for, result="success", status="0"
    ) -> None:
        self.test = test
        self.cgroup_root = cgroup_root
        self.stdout_for = stdout_for
        self.result = result
        self.status = status
        self.started = 0
        self.stopped = 0
        self.plan = None
        self.shows = 0
        self.running_shows = 0  # final reads that still say `running`

    def run(self, argv, timeout):
        if argv[0] == "systemd-run":
            self.started += 1
            evidence = Path(argv[argv.index("--evidence") + 1])
            sha = argv[argv.index("--plan-sha256") + 1]
            self.plan = json.loads((evidence / "plan.json").read_bytes())
            with open(evidence / "service.out", "ab") as stream:
                stream.write(self.stdout_for(sha))
            group = self.cgroup_root / "hb02-launch.service"
            group.mkdir(parents=True)
            limits = launch.plan_limits(self.plan)
            self.shows = 0
            files = {
                "cgroup.events": "populated 0\nfrozen 0\n",
                "cgroup.procs": "",
                "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n",
                "cpu.stat": "usage_usec 200000000\nuser_usec 1\nsystem_usec 1\n",
                "memory.peak": str(300 * launch.MIB),
                "memory.swap.peak": "0",
                "memory.max": str(limits.memory_max),
                "memory.swap.max": "0",
                "cpu.max": launch.CPU_MAX,
                "pids.max": str(limits.tasks_max),
            }
            for name, text in files.items():
                (group / name).write_text(text)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["systemctl", "--user", "stop"]:
            self.stopped += 1
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def show(self, unit, names=launch.SHOW_PROPERTIES, timeout=10.0):
        if not self.started or self.stopped:
            return {"LoadState": "not-found", "ActiveState": "inactive"}
        limits = launch.plan_limits(self.plan)
        properties = _properties(limits) | {
            "Result": self.result,
            "ExecMainStatus": self.status,
            "ControlGroup": "/hb02-launch.service",
        }
        self.shows += 1
        if self.shows > 1:  # after the start readback
            if self.shows <= 1 + self.running_shows:
                properties["SubState"] = "running"
            else:
                shutil.rmtree(
                    self.cgroup_root / "hb02-launch.service", ignore_errors=True
                )
                properties["ControlGroup"] = ""
        return {name: properties.get(name, "") for name in names}

    def cgroup(self, control_group):
        return self.cgroup_root / control_group.lstrip("/")


@unittest.skipUnless(POSIX, "POSIX permissions and resource usage")
class StartAndAcceptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = _temp(self)
        os.chmod(self.base, 0o700)
        launcher = os.path.realpath(launch.__file__)
        self.plan = _production_plan(
            evidence_dir=str(self.base / "launch"),
            launcher_path=launcher,
            launcher_sha256=hashlib.sha256(Path(launcher).read_bytes()).hexdigest(),
        )
        self.data = launch.canonical(self.plan)
        self.sha = hashlib.sha256(self.data).hexdigest()
        patches = [
            mock.patch.object(launch, "on_mains", return_value=True),
            mock.patch.object(launch, "verify_cap_slice", return_value=GOOD_CAP),
            mock.patch.object(launch, "cap_slice_dir", return_value=self.base),
            mock.patch.object(launch, "cap_slice_snapshot", return_value=GOOD_CAP),
            mock.patch.object(launch, "TICK", 0.01),
            # The unittest process is far larger than the launcher; its own peak
            # RSS says nothing about start / accept, so the outer usage is fixed.
            mock.patch.object(
                launch,
                "outer_usage",
                return_value={
                    "cpu_seconds": 0.0,
                    "max_rss_bytes": 30 * launch.MIB,
                    "children_max_rss_bytes": 0,
                },
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _systemd(self, **kwargs):
        return FakeSystemd(
            self,
            cgroup_root=self.base / "cgroup",
            stdout_for=lambda sha: _service_stdout(sha),
            **kwargs,
        )

    def test_one_start_is_accepted_and_the_second_does_nothing(self) -> None:
        systemd = self._systemd()
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "ACCEPTED", acceptance["reasons"])
        evidence = self.base / "launch"
        stored = json.loads((evidence / "acceptance.json").read_bytes())
        self.assertEqual(stored["verdict"], "ACCEPTED")
        self.assertEqual(systemd.stopped, 1)
        again = self._systemd()
        self.assertEqual(
            _stop(self, launch.start_and_accept, self.data, self.sha, again),
            "latch_exists",
        )
        self.assertEqual(again.started, 0)

    def test_cpu_spent_after_the_service_ended_makes_the_acceptance_invalid(
        self,
    ) -> None:
        calls = {"n": 0}

        def usage():
            calls["n"] += 1
            # the first reading is the baseline; later ones include parsing and writing
            cpu = 0.0 if calls["n"] == 1 else 25.0
            return {
                "cpu_seconds": cpu,
                "max_rss_bytes": 30 * launch.MIB,
                "children_max_rss_bytes": 0,
            }

        with mock.patch.object(launch, "outer_usage", side_effect=usage):
            acceptance = launch.start_and_accept(self.data, self.sha, self._systemd())
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("outer_cpu_over_limit_final", acceptance["reasons"])
        evidence = self.base / "launch"
        done = json.loads((evidence / "acceptance.done.json").read_bytes())
        self.assertTrue(done["late"])
        stored = (evidence / "acceptance.json").read_bytes()
        self.assertEqual(done["acceptance_sha256"], hashlib.sha256(stored).hexdigest())

    def test_a_success_is_only_complete_with_the_done_marker(self) -> None:
        acceptance = launch.start_and_accept(self.data, self.sha, self._systemd())
        evidence = self.base / "launch"
        done = json.loads((evidence / "acceptance.done.json").read_bytes())
        stored = (evidence / "acceptance.json").read_bytes()
        self.assertEqual(acceptance["verdict"], "ACCEPTED", acceptance["reasons"])
        self.assertFalse(done["late"])
        self.assertEqual(done["acceptance_sha256"], hashlib.sha256(stored).hexdigest())
        self.assertEqual(done["verdict_written"], "ACCEPTED")

    def test_the_released_cgroup_of_a_finished_service_is_accepted(self) -> None:
        systemd = self._systemd()
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "ACCEPTED", acceptance["reasons"])
        self.assertEqual(acceptance["cgroup"], GONE_CGROUP)
        self.assertEqual(acceptance["slice_memory_events"], NO_EVENTS)
        self.assertEqual(
            acceptance["outer"]["service_memory_peak_sampled"], 300 * launch.MIB
        )

    def test_the_end_state_is_awaited_for_a_bounded_time(self) -> None:
        systemd = self._systemd()
        systemd.running_shows = 2
        with mock.patch.object(launch, "SETTLE_TICK", 0.01):
            acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "ACCEPTED", acceptance["reasons"])

    def test_a_unit_that_never_ends_is_invalid(self) -> None:
        systemd = self._systemd()
        systemd.running_shows = 10**6
        with (
            mock.patch.object(launch, "SETTLE_TICK", 0.01),
            mock.patch.object(launch, "SETTLE_LIMIT", 0.05),
        ):
            acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("unit_not_exited", acceptance["reasons"])
        self.assertIn("end_state_late", acceptance["reasons"])

    def test_an_end_state_after_the_limit_is_never_used(self) -> None:
        running = {"ActiveState": "active", "SubState": "running"}
        exited = {"ActiveState": "active", "SubState": "exited"}
        failed = {"ActiveState": "failed", "SubState": "failed"}

        def wait(answers):
            # answers: (seconds the read takes, what it says); time moves only here
            now, timeouts, queue = [100.0], [], list(answers)

            def show(timeout):
                timeouts.append(timeout)
                took, shown = queue.pop(0)
                now[0] += took
                return shown

            def sleep(seconds):
                self.assertLessEqual(now[0] + seconds, 100.0 + launch.SETTLE_LIMIT)
                now[0] += seconds

            with mock.patch.object(launch.time, "sleep", sleep):
                shown, in_time = launch.await_end_state(show, lambda: now[0], 100.0)
            return shown, in_time, timeouts

        self.assertEqual(wait([(0.1, exited)])[:2], (exited, True))
        self.assertEqual(wait([(0.1, running), (0.1, failed)])[:2], (failed, True))
        # the review's case: the loop is entered at 4.8 s, the answer comes at 6 s
        for late in (exited, failed):
            shown, in_time, timeouts = wait([(4.8, running), (1.1, late)])
            self.assertEqual((shown, in_time), (late, False))
            self.assertAlmostEqual(timeouts[0], launch.SETTLE_LIMIT)
            self.assertAlmostEqual(timeouts[1], 0.1)
        self.assertFalse(wait([(6.0, exited)])[1])  # the first read counts too
        # no time for another read after the pause: none is started
        self.assertEqual(len(wait([(4.95, running)])[2]), 1)
        for unknown in ({}, {"ActiveState": "deactivating"}):
            self.assertFalse(wait([(5.0, unknown)])[1])

    def test_a_late_end_state_makes_the_run_invalid(self) -> None:
        with mock.patch.object(
            launch,
            "await_end_state",
            side_effect=lambda show, elapsed, started: (show(1.0), False),
        ):
            acceptance = launch.start_and_accept(self.data, self.sha, self._systemd())
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertEqual(acceptance["reasons"], ["end_state_late"])

    def test_only_enoent_means_the_cgroup_is_gone(self) -> None:
        directory = self.base / "group"
        directory.mkdir()
        self.assertIs(launch.cgroup_exists(directory), True)
        self.assertIs(launch.cgroup_exists(self.base / "absent"), False)
        plain = self.base / "plain"
        plain.write_text("")
        self.assertIsNone(launch.cgroup_exists(plain))
        self.assertIsNone(launch.cgroup_exists(plain / "below"))  # ENOTDIR
        self.assertIsNone(launch.service_cgroup_state(plain))
        real = os.stat
        for code in (errno.EACCES, errno.EIO):
            with self.subTest(code=errno.errorcode[code]):

                def stat(path, *args, code=code, **kwargs):
                    if str(path).endswith("hb02-launch.service"):
                        raise OSError(code, "denied")
                    return real(path, *args, **kwargs)

                base = self.base / errno.errorcode[code]
                base.mkdir(mode=0o700)
                plan = self.plan | {"evidence_dir": str(base / "launch")}
                data = launch.canonical(plan)
                with mock.patch.object(launch.os, "stat", stat):
                    acceptance = launch.start_and_accept(
                        data, hashlib.sha256(data).hexdigest(), self._systemd()
                    )
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIsNone(acceptance["cgroup"])
                self.assertIsNone(acceptance["recovery"]["cgroup_dir_exists"])
                for reason in (
                    "cgroup_unreadable",
                    "control_group_changed",
                    "recovery_unconfirmed",
                ):
                    self.assertIn(reason, acceptance["reasons"])

    def test_an_oom_kill_missed_by_the_sampler_is_still_invalid(self) -> None:
        after = GOOD_CAP | {"memory_events": NO_EVENTS | {"oom": 1, "oom_kill": 1}}
        with mock.patch.object(launch, "cap_slice_snapshot", return_value=after):
            acceptance = launch.start_and_accept(self.data, self.sha, self._systemd())
        self.assertEqual(acceptance["outer"]["max_oom_kill_seen"], 0)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("memory_events_nonzero", acceptance["reasons"])

    def test_an_unknown_control_group_at_start_is_never_an_acceptance(self) -> None:
        systemd = self._systemd()
        original = systemd.show

        def show(unit, names=launch.SHOW_PROPERTIES, timeout=10.0):
            result = original(unit, names, timeout)
            if "ControlGroup" in result:
                result["ControlGroup"] = ""
            return result

        systemd.show = show
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("control_group_changed", acceptance["reasons"])
        self.assertFalse(acceptance["recovery"]["group_known"])
        self.assertIsNone(acceptance["recovery"]["cgroup_dir_exists"])

    def test_a_changed_invocation_after_start_is_invalid(self) -> None:
        systemd = self._systemd()
        original = systemd.show
        calls = {"n": 0}

        def show(unit, names=launch.SHOW_PROPERTIES, timeout=10.0):
            result = original(unit, names, timeout)
            if "InvocationID" in result:
                calls["n"] += 1
                # the first call (start) sees one id, the final read another
                result["InvocationID"] = ("a" if calls["n"] == 1 else "b") * 32
            return result

        systemd.show = show
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("invocation_changed", acceptance["reasons"])

    def test_a_changed_plan_file_after_start_is_invalid(self) -> None:
        systemd = self._systemd()
        original = systemd.run

        def run(argv, timeout):
            done = original(argv, timeout)
            if argv[0] == "systemd-run":
                evidence = Path(argv[argv.index("--evidence") + 1])
                (evidence / "plan.json").write_bytes(b"{}")
            return done

        systemd.run = run
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("plan_changed", acceptance["reasons"])

    def test_failed_unit_is_invalid(self) -> None:
        acceptance = launch.start_and_accept(
            self.data, self.sha, self._systemd(result="exit-code", status="2")
        )
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("unit_result_not_success", acceptance["reasons"])

    def test_an_error_after_the_latch_still_writes_an_invalid_acceptance(self) -> None:
        systemd = self._systemd()

        def broken(argv, timeout):
            if argv[0] == "systemd-run":
                raise subprocess.TimeoutExpired(argv, timeout)
            return FakeSystemd.run(systemd, argv, timeout)

        systemd.run = broken
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertEqual(acceptance["reasons"][0], "outer_error:timeoutexpired")
        self.assertIn("start_exit_nonzero", acceptance["reasons"])
        stored = json.loads((self.base / "launch" / "acceptance.json").read_bytes())
        self.assertEqual(stored["verdict"], "INVALID")
        self.assertEqual(systemd.stopped, 1)

    def test_child_rss_is_recorded_but_never_judged(self) -> None:
        # #647 F2: a child's ru_maxrss includes this process's RSS at fork (about
        # 37 MB in the synthetic rehearsal), so it is a diagnostic value only.
        inherited = {
            "cpu_seconds": 0.0,
            "max_rss_bytes": 37 * launch.MIB,
            "children_max_rss_bytes": 37 * launch.MIB,
        }
        with mock.patch.object(launch, "outer_usage", return_value=inherited):
            acceptance = launch.start_and_accept(self.data, self.sha, self._systemd())
        self.assertEqual(acceptance["verdict"], "ACCEPTED", acceptance["reasons"])
        self.assertEqual(acceptance["outer"]["children_max_rss_bytes"], 37 * launch.MIB)
        self.assertEqual(
            acceptance["outer"]["cap_slice_memory_peak"], GOOD_CAP["memory_peak"]
        )
        done = json.loads((self.base / "launch" / "acceptance.done.json").read_bytes())
        self.assertFalse(done["late"])
        self.assertEqual(
            done["final"]["cap_slice_memory_peak"], GOOD_CAP["memory_peak"]
        )

    def test_the_cap_slice_peak_is_judged_again_after_the_last_step(self) -> None:
        for peak in (launch.CAP_MEMORY + 1, None):
            with self.subTest(peak=peak):
                base = _temp(self)
                os.chmod(base, 0o700)
                plan = self.plan | {"evidence_dir": str(base / "launch")}
                data = launch.canonical(plan)
                sha = hashlib.sha256(data).hexdigest()
                with mock.patch.object(launch, "cap_slice_peak", return_value=peak):
                    acceptance = launch.start_and_accept(data, sha, self._systemd())
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIn(
                    "cap_slice_peak_over_or_unknown_final", acceptance["reasons"]
                )

    def test_a_failed_start_keeps_what_systemd_run_said(self) -> None:
        # #647 F1: the cause of a failed start is in the acceptance, bounded and
        # without the home directory or anything shaped like a UUID.
        systemd = self._systemd()
        home = os.path.expanduser("~")
        uuid = "12345678-1234-1234-1234-123456789abc"
        message = (
            f"Failed to start transient service unit: bad setting in {home}/x {uuid}\n"
            + "y" * (2 * launch.START_OUTPUT_HEAD)
        )

        def run(argv, timeout):
            if argv[0] == "systemd-run":
                return subprocess.CompletedProcess(argv, 1, "", message)
            return FakeSystemd.run(systemd, argv, timeout)

        systemd.run = run
        acceptance = launch.start_and_accept(self.data, self.sha, systemd)
        self.assertEqual(acceptance["verdict"], "INVALID")
        self.assertIn("start_exit_nonzero", acceptance["reasons"])
        stderr = acceptance["outer"]["start_stderr"]
        self.assertTrue(stderr["head"].startswith("Failed to start transient"))
        self.assertIn("~/x <uuid>", stderr["head"])
        self.assertLessEqual(len(stderr["head"]), launch.START_OUTPUT_HEAD)
        self.assertTrue(stderr["truncated"])
        self.assertEqual(stderr["chars"], len(message))
        self.assertEqual(acceptance["outer"]["start_stdout"]["chars"], 0)
        stored = (self.base / "launch" / "acceptance.json").read_bytes()
        self.assertIsNone(launch.UUID.search(stored))
        self.assertNotIn(home.encode(), stored)
        self.assertIn(b"Failed to start transient", stored)

    def test_wrong_plan_digest_starts_nothing(self) -> None:
        systemd = self._systemd()
        self.assertEqual(
            _stop(self, launch.start_and_accept, self.data, "0" * 64, systemd),
            "plan_digest_mismatch",
        )
        self.assertEqual(systemd.started, 0)
        self.assertFalse((self.base / "launch").exists())


@unittest.skipUnless(sys.platform == "linux", "Linux clocks and process groups")
class ServeTests(unittest.TestCase):
    """`serve` end to end with a fake cgroup and the synthetic runner as real children."""

    def _serve(self, probe: str, measured=None, in_slice=True, sizes=True, real=False):
        base = _temp(self)
        evidence = base / "evidence"
        evidence.mkdir()
        work = base / "work"
        work.mkdir()
        launcher = os.path.realpath(launch.__file__)
        limits = launch.probe_limits(probe)
        unit = f"hb02-rh-{probe.replace('_', '-')}"
        plan = launch.build_plan(
            kind="rehearsal",
            evidence_dir=str(evidence),
            unit=unit,
            python=sys.executable,
            launcher_path=launcher,
            launcher_sha256=hashlib.sha256(Path(launcher).read_bytes()).hexdigest(),
            launcher_revision="c" * 40,
            environment=_environment(),
            probe=probe,
            limits=limits,
        )
        data = launch.canonical(plan)
        (evidence / "plan.json").write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        parent = base / "cgroup" / (launch.CAP_SLICE if in_slice else "other.slice")
        group = parent / f"{unit}.service"
        group.mkdir(parents=True)
        files = {
            "memory.max": str(limits.memory_max),
            "memory.swap.max": "0",
            "cpu.max": launch.CPU_MAX,
            "pids.max": str(limits.tasks_max),
            "memory.peak": str(10 * launch.MIB),
            "memory.swap.peak": "0",
            "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n",
            "cpu.stat": "usage_usec 1000\n",
            "cgroup.procs": f"{os.getpid()}\n",
            "cgroup.events": "populated 1\n",
        }
        for name, text in files.items():
            (group / name).write_text(text)
        patches = [
            mock.patch.object(launch, "own_cgroup", return_value=group),
            mock.patch.object(launch, "network_interfaces", return_value=["lo"]),
            mock.patch.object(
                launch,
                "measure_environment",
                return_value=measured or launch._environment_part(plan["environment"]),
            ),
            mock.patch.object(launch, "IDENTITY_PROBE", "print('{}')"),
            mock.patch.object(
                launch, "check_probe", return_value=plan["environment"]["probe"]
            ),
            mock.patch.object(launch, "WORK", str(work)),
            mock.patch.object(
                launch,
                "tmpfs_size",
                side_effect=lambda directory: (
                    (limits.work_size if directory == str(work) else limits.tmp_size)
                    if sizes
                    else 1
                ),
            ),
            mock.patch.dict(os.environ, {"INVOCATION_ID": INVOCATION}),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        arguments = launch._parser().parse_args(
            ["serve", "--evidence", str(evidence), "--plan-sha256", sha]
        )
        self.plan = plan
        if real:  # this process's own stdout and stderr, as in the unit
            return launch.serve(arguments)
        stdout, stderr = io.BytesIO(), io.BytesIO()
        code = launch.serve(arguments, stdout=stdout, stderr=stderr)
        self.raw = stdout.getvalue()
        frames = launch.frame_sequence(launch.parse_frames(stdout.getvalue()))
        return code, frames, json.loads(frames["launch"]), sha

    def test_normal_probe_passes_and_the_records_re_validate(self) -> None:
        code, frames, record, sha = self._serve("normal")
        self.assertEqual(
            (code, record["verdict"], record["stop_reason"]), (0, "PASS", None)
        )
        self.assertEqual(record["plan_sha256"], sha)
        self.assertEqual(json.loads(frames["begin"])["invocation_id"], INVOCATION)
        selection = launch.check_preflight(
            frames["preflight"], record["phases"]["preflight"]["exit"]
        )
        verdict = launch.check_run(
            frames["runsum"], record["phases"]["run"]["exit"], frames["run"], selection
        )
        self.assertEqual(verdict["coverage"], record["coverage"])
        self.assertEqual(
            record["run_output_sha256"], hashlib.sha256(frames["run"]).hexdigest()
        )

    def test_input_is_never_reached_outside_the_cap_slice_or_private_tmpfs(
        self,
    ) -> None:
        for options, reason in (
            ({"in_slice": False}, "service_not_in_cap_slice"),
            ({"sizes": False}, "work_not_private_tmpfs"),
        ):
            with self.subTest(reason=reason):
                code, frames, record, _ = self._serve("normal", **options)
                self.assertEqual((code, record["stop_reason"]), (2, reason))
                self.assertIsNone(frames["preflight"])

    def test_measured_environment_must_equal_the_plan(self) -> None:
        other = launch._environment_part(_environment())
        other["distributions"]["lisjong"]["record_sha256"] = "f" * 64
        code, frames, record, _ = self._serve("normal", measured=other)
        self.assertEqual((code, record["stop_reason"]), (2, "environment_mismatch"))
        self.assertIsNone(frames["preflight"])

    def test_hold_probe_is_hold(self) -> None:
        code, _, record, _ = self._serve("hold")
        self.assertEqual((code, record["verdict"]), (0, "HOLD"))
        self.assertEqual(record["hold_reasons"], ["structural_wait_below_95_seat_2"])

    def test_failed_preflight_never_starts_the_run(self) -> None:
        code, frames, record, _ = self._serve("preflight_stop")
        self.assertEqual(
            (code, record["verdict"], record["stop_reason"]),
            (2, "STOP", "preflight_exit_nonzero"),
        )
        self.assertNotIn("run", record["phases"])
        self.assertIsNone(frames["runsum"])
        self.assertIsNone(frames["run"])

    def test_late_readback_is_a_stop(self) -> None:
        code, _, record, _ = self._serve("late_deadline")
        self.assertEqual(
            (code, record["verdict"], record["stop_reason"]),
            (2, "STOP", "readback_deadline"),
        )

    def _judge(self, probe, stdout, *, marker=None, events=None, outer=None, **ended):
        """The real acceptance and expectation, with the cgroup released by systemd."""
        limits = launch.probe_limits(probe)
        acceptance = launch.evaluate_acceptance(
            plan=self.plan,
            plan_sha256=hashlib.sha256(launch.canonical(self.plan)).hexdigest(),
            properties=_ended(limits, **ended),
            cgroup=GONE_CGROUP,
            slice_events=(
                None if events is UNKNOWN_EVENTS else NO_EVENTS | (events or {})
            ),
            stop_code=0,
            after_stop={"LoadState": "not-found", "ActiveState": "inactive"},
            files=list(launch.EVIDENCE_FILES),
            stdout=stdout,
            stderr_size=0,
            outer={
                "start_elapsed": 0.1,
                "accept_elapsed": 0.1,
                "cpu_seconds": 0.1,
                "max_rss_bytes": 37 * launch.MIB,
                "clock_ok": True,
                "start_control_group": "/x/hb02-cap.slice/unit.service",
                "start_invocation": INVOCATION,
                "end_state_in_time": True,
            }
            | (outer or {}),
            recovery=GOOD_RECOVERY,
            evidence_check={
                "latch_ok": True,
                "plan_ok": True,
                "stderr": {"bytes": 0, "sha256": "0" * 64},
                "stderr_marker": marker,
            },
            cap_slice=GOOD_CAP,
        )
        return launch.probe_expectation(probe, acceptance), acceptance["reasons"]

    def _rejects_foreign_causes(self, probe, stdout, **options) -> None:
        """An unknown or foreign slice count, or a late end state, fails the probe."""
        injected = [UNKNOWN_EVENTS]
        if probe != "oom":  # its own cause raises these counters
            injected += [{key: 1} for key in launch.EVENT_KEYS]
        for events in injected:
            with self.subTest(probe=probe, events=events):
                changed = options | {"events": events}
                self.assertFalse(self._judge(probe, stdout, **changed)[0])
        with self.subTest(probe=probe, end_state="late"):
            outer = (options.get("outer") or {}) | {"end_state_in_time": False}
            changed = options | {"outer": outer}
            self.assertFalse(self._judge(probe, stdout, **changed)[0])

    def _until_run(self) -> bytes:
        """The stream of a service killed while the run child was working."""
        kept = b""
        for kind, payload in launch.parse_frames(self.raw):
            if kind == "runsum":
                break
            kept += launch.encode_frame(kind, payload)
        return kept

    def test_every_probe_meets_its_expectation_with_a_released_cgroup(self) -> None:
        # Desk check of all ten probes (#647): real records from serve() where the test
        # host can produce them, and systemd's view after the cgroup was removed.
        failed = {"result": "exit-code", "status": "2"}
        for probe, options in (
            ("normal", {}),
            ("hold", {}),
            ("preflight_stop", failed),
            ("late_deadline", failed | {"runtime": 5}),
            ("late_exit", {"runtime": 21.5}),
        ):
            with self.subTest(probe=probe):
                self._serve("normal" if probe == "late_exit" else probe)
                if probe == "late_exit":
                    self.plan = self.plan | {"probe": probe}
                    raw = self._rebind()
                else:
                    raw = self.raw
                met, reasons = self._judge(probe, raw, **options)
                self.assertTrue(met, reasons)
                self._rejects_foreign_causes(probe, raw, **options)
        names = dict.fromkeys(launch.ISOLATION_CHECK_NAMES, True)
        with (
            self.subTest(probe="isolation"),
            mock.patch.object(launch, "isolation_checks", return_value=names),
        ):
            self._serve("isolation")
            met, reasons = self._judge("isolation", self.raw)
            self.assertTrue(met, reasons)
            self._rejects_foreign_causes("isolation", self.raw)
        killed = {
            "runtime_timeout": {
                "result": "timeout",
                "code": "2",
                "status": "15",
                "runtime": 20,
                "outer": {"service_observed_seconds": 20.2},
            },
            "launcher_kill": {
                "result": "signal",
                "code": "2",
                "status": "9",
                "outer": {"max_procs_seen": 3},
            },
            "oom": {
                "result": "oom-kill",
                "code": "2",
                "status": "9",
                "events": {"max": 40, "oom": 1, "oom_kill": 3, "oom_group_kill": 1},
            },
        }
        for probe, options in killed.items():
            with self.subTest(probe=probe):
                self._serve("normal")
                self.plan = self.plan | {"probe": probe}
                self.raw = self._rebind()
                met, reasons = self._judge(probe, self._until_run(), **options)
                self.assertTrue(met, reasons)
                self._rejects_foreign_causes(probe, self._until_run(), **options)
                if probe == "oom":  # the slice counters are the required evidence
                    options = options | {"events": {}}
                    self.assertFalse(
                        self._judge(probe, self._until_run(), **options)[0]
                    )
        with self.subTest(probe="stdout_fsize"):
            limits = launch.probe_limits("stdout_fsize")
            self.plan = self.plan | {"probe": "stdout_fsize"}
            begin = self._rebind(only_begin=True)
            filled = begin + bytes(limits.fsize - len(begin))
            options = failed | {"marker": "stdout_fsize_efbig"}
            met, reasons = self._judge("stdout_fsize", filled, **options)
            self.assertTrue(met, reasons)
            self._rejects_foreign_causes("stdout_fsize", filled, **options)

    def test_a_full_stdout_leaves_only_the_marker_on_stderr(self) -> None:
        # Fourth rehearsal: the interpreter's flush at exit failed again, wrote its own
        # text after the marker and changed the exit status to 120. Only a real process
        # with a real file-size limit, up to its exit, shows that.
        base = _temp(self)
        limits = launch.probe_limits("stdout_fsize")
        child = """
import json, resource, sys
sys.path.insert(0, sys.argv[1])
import test_hb0_647_launch as t
case = t.ServeTests("test_a_full_stdout_leaves_only_the_marker_on_stderr")
size = int(sys.argv[3])
resource.setrlimit(resource.RLIMIT_FSIZE, (size, size))
code = case._serve("stdout_fsize", real=True)
with open(sys.argv[2], "w") as stream:
    json.dump(case.plan, stream)
case.doCleanups()
raise SystemExit(code)
"""
        with (
            open(base / "out", "ab") as out,
            open(base / "err", "ab") as err,
        ):
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    child,
                    str(Path(__file__).resolve().parent),
                    str(base / "plan.json"),
                    str(limits.fsize),
                ],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                timeout=60,
                check=False,
            )
        self.assertEqual((base / "err").read_bytes(), b"stdout_fsize_efbig\n")
        self.assertEqual(done.returncode, 2)
        written = (base / "out").read_bytes()
        self.assertEqual(len(written), limits.fsize)
        # what the acceptance makes of exactly these files
        self.plan = json.loads((base / "plan.json").read_bytes())
        options = {"result": "exit-code", "status": str(done.returncode)}
        met, reasons = self._judge(
            "stdout_fsize", written, marker="stdout_fsize_efbig", **options
        )
        self.assertTrue(met, reasons)

    def _rebind(self, *, only_begin: bool = False) -> bytes:
        """The recorded stream re-labelled for another probe's plan."""
        limits = launch.probe_limits(self.plan["probe"])
        self.plan = self.plan | {"limits": limits.to_value()}
        sha = hashlib.sha256(launch.canonical(self.plan)).hexdigest()
        stream = b""
        for kind, payload in launch.parse_frames(self.raw):
            if kind in ("begin", "launch"):
                document = json.loads(payload) | {"plan_sha256": sha}
                if "probe" in document:
                    document["probe"] = self.plan["probe"]
                payload = launch.canonical(document)
            stream += launch.encode_frame(kind, payload)
            if only_begin:
                break
        return stream


class FakeRunnerTests(unittest.TestCase):
    def test_fake_runner_output_passes_the_readback(self) -> None:
        directory = _temp(self)
        output = directory / "run.json"
        arguments = launch._parser().parse_args(
            ["fake-runner", "run", "--behavior", "normal", "--output", str(output)]
        )
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(launch.fake_runner(arguments), 0)
        verdict = launch.check_run(
            stdout.getvalue().encode(),
            0,
            output.read_bytes(),
            launch.synthetic_selection(),
        )
        self.assertEqual(verdict["verdict"], "PASS")


class AcceptanceBudgetTests(unittest.TestCase):
    """R2: the accept budget covers parsing, writing and the independent field checks."""

    setUp = AcceptanceTests.setUp
    _evaluate = AcceptanceTests._evaluate

    def test_evidence_and_identity_bound_at_start_must_still_hold(self) -> None:
        good = {
            "latch_ok": True,
            "plan_ok": True,
            "stderr": {"bytes": 0, "sha256": "0" * 64},
            "stderr_marker": None,
        }
        cases = {
            "latch_changed": good | {"latch_ok": False},
            "plan_changed": good | {"plan_ok": False},
            "stderr_unverified": good | {"stderr": None},
        }
        for reason, evidence in cases.items():
            with self.subTest(reason=reason):
                acceptance = self._evaluate(evidence=evidence)
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIn(reason, acceptance["reasons"])
        mismatch = self._evaluate(
            evidence=good | {"stderr": {"bytes": 5, "sha256": "0" * 64}}
        )
        self.assertIn("stderr_unverified", mismatch["reasons"])
        for change, reason in (
            ({"start_control_group": "/elsewhere.service"}, "control_group_changed"),
            ({"start_control_group": None}, "control_group_changed"),
            ({"start_invocation": "f" * 32}, "invocation_changed"),
            ({"start_invocation": None}, "invocation_changed"),
        ):
            with self.subTest(reason=reason, change=change):
                outer = {
                    "start_elapsed": 1.0,
                    "accept_elapsed": 2.0,
                    "cpu_seconds": 1.0,
                    "max_rss_bytes": 30 * launch.MIB,
                    "children_max_rss_bytes": 20 * launch.MIB,
                    "clock_ok": True,
                    "start_control_group": "/user.slice/hb02-launch.service",
                    "start_invocation": INVOCATION,
                    "end_state_in_time": True,
                } | change
                self.assertIn(reason, self._evaluate(outer=outer)["reasons"])

    def test_missing_or_contradicting_launch_fields_are_refused(self) -> None:
        def drop_latched(r):
            r["watch"] = {"ticks": 3}

        cases = {
            "launch_watch_latched": [
                drop_latched,
                lambda r: r.update(watch={}),
                lambda r: r["watch"].update(ticks=0),
            ],
            "launch_phases_invalid": [
                lambda r: r.update(phases={}),
                lambda r: r["phases"].pop("readback"),
                lambda r: r["phases"]["run"].update(start=1.0),
                lambda r: r["phases"]["preflight"].update(exit=True),
                lambda r: r["phases"].update(extra={"end": 1.0}),
                lambda r: r["phases"]["identity"].update(end=-1),
            ],
            "launch_check_failed": [
                lambda r: r["checks"].pop("source_read_only"),
                lambda r: r["checks"].update(unknown_check=True),
                lambda r: r.update(checks={"preflight_pass": True}),
            ],
        }
        for reason, changes in cases.items():
            for index, change in enumerate(changes):
                with self.subTest(reason=reason, case=index):
                    acceptance = self._evaluate(
                        stdout=_service_stdout(self.sha, tamper=change)
                    )
                    self.assertEqual(acceptance["verdict"], "INVALID")
                    self.assertIn(f"records:{reason}", acceptance["reasons"])

    def test_events_must_be_known_and_well_formed(self) -> None:
        good = _service_stdout(self.sha)
        frames = launch.parse_frames(good)
        free = launch.encode_frame("event", _bytes({"kind": "note", "text": "free"}))
        rebuilt = b"".join(
            [launch.encode_frame(k, p) for k, p in frames[:2]]
            + [free]
            + [launch.encode_frame(k, p) for k, p in frames[2:]]
        )
        acceptance = self._evaluate(stdout=rebuilt)
        self.assertIn("records:events_invalid", acceptance["reasons"])
        summary = launch.frame_summary(rebuilt)
        self.assertFalse(summary["events_valid"])
        self.assertEqual(summary["kinds"][0], "begin")

    def test_launch_record_fields_are_checked_independently(self) -> None:
        cases = {
            "launch_check_failed": lambda r: r["checks"].update(
                environment_identity=False
            ),
            "launch_watch_latched": lambda r: r["watch"].update(latched="deadline"),
            "launch_unknown_key": lambda r: r.update(free_text="x"),
            "launch_kind_mismatch": lambda r: r.update(kind="rehearsal"),
            "launch_checks_not_bool": lambda r: r["checks"].update(preflight_pass=1),
            "launch_elapsed_invalid": lambda r: r.update(elapsed_at_record=9999.0),
        }
        for reason, tamper in cases.items():
            with self.subTest(reason=reason):
                acceptance = self._evaluate(
                    stdout=_service_stdout(self.sha, tamper=tamper)
                )
                self.assertEqual(acceptance["verdict"], "INVALID")
                self.assertIn(f"records:{reason}", acceptance["reasons"])

    def test_final_counters_taken_after_the_last_step_can_only_worsen(self) -> None:
        good = self._evaluate()
        base = {
            "start_exit": 0,
            "accept_elapsed": 2.0,
            "total_elapsed": 400.0,
            "cpu_seconds": 1.0,
            "max_rss_bytes": 30 * launch.MIB,
            "children_max_rss_bytes": 20 * launch.MIB,
            "cap_slice_memory_peak": 600 * launch.MIB,
            "clock_ok": True,
        }
        self.assertEqual(
            launch.apply_final_budget(good, base, self.limits)["verdict"], "ACCEPTED"
        )
        # child RSS is a diagnostic value and never worsens the verdict (#647 F2)
        self.assertEqual(
            launch.apply_final_budget(
                good, base | {"children_max_rss_bytes": 64 * launch.MIB}, self.limits
            )["verdict"],
            "ACCEPTED",
        )
        worse = {
            "accept_elapsed": launch.ACCEPT_WALL_LIMIT + 0.1,
            "total_elapsed": launch.total_wall_limit(self.limits) + 0.1,
            "cpu_seconds": launch.OUTER_CPU_LIMIT + 0.1,
            "max_rss_bytes": launch.OUTER_RSS_LIMIT + 1,
            "cap_slice_memory_peak": launch.CAP_MEMORY + 1,
            "clock_ok": False,
            "start_exit": 1,
        }
        for name, value in worse.items():
            with self.subTest(name=name):
                result = launch.apply_final_budget(
                    good, base | {name: value}, self.limits
                )
                self.assertEqual(result["verdict"], "INVALID")
        self.assertEqual(
            launch.apply_final_budget(good, {}, self.limits)["verdict"], "INVALID"
        )

    def test_systemctl_calls_are_bounded_in_time_and_output(self) -> None:
        systemd = launch.Systemd()
        self.assertEqual(
            _stop(self, systemd.run, ["sleep", "10"], 1.0), "systemctl_timeout"
        )
        with mock.patch.object(launch, "SYSTEMCTL_OUTPUT_CAP", 1024):
            self.assertEqual(
                _stop(self, systemd.run, ["yes"], 10.0), "systemctl_output_over_cap"
            )
        done = systemd.run(["echo", "ok"], 5.0)
        self.assertEqual((done.returncode, done.stdout), (0, "ok\n"))


class ProbeExpectationTests(unittest.TestCase):
    """R4: an expected failure must show its own cause and a real recovery."""

    GONE = {
        "stop_exit": 0,
        "unit_inactive": True,
        "group_known": True,
        "cgroup_dir_exists": False,
        "procs_after": None,
        "populated_after": None,
    }

    def _acceptance(self, probe: str) -> dict:
        limits = launch.probe_limits(probe)
        base = {
            "verdict": "INVALID",
            "reasons": ["unit_result_not_success", "main_exit_nonzero"],
            "systemd": {"result": "exit-code", "exec_main_status": "2"},
            "launch": {},
            "outer": {},
            "cgroup": None,
            "recovery": dict(self.GONE),
            "frames": {
                "kinds": ["begin", "preflight"],
                "phase_events": ["preflight_passed", "run_started"],
                "events_valid": True,
                "preflight_valid": True,
            },
            "evidence": {"stderr_marker": None},
            "stdout": {"bytes": 100},
        }
        if probe == "normal":
            return base | {"verdict": "ACCEPTED", "reasons": []}
        if probe == "hold":
            return base | {
                "verdict": "HOLD",
                "reasons": [],
                "launch": {"hold_reasons": ["structural_wait_below_95_seat_2"]},
            }
        if probe == "isolation":
            names = (
                "network_only_lo socket_inet_denied socket_unix_denied "
                "evidence_dir_read_only evidence_parent_read_only "
                "launcher_dir_read_only venv_read_only home_read_only "
                "source_filesystem_reachable source_filesystem_read_only "
                "work_is_tmpfs_of_size tmp_is_tmpfs_of_size "
                "single_file_bounded_by_fsize work_total_bounded_by_tmpfs "
                "tmp_total_bounded_by_tmpfs"
            ).split()
            return base | {
                "verdict": "ACCEPTED",
                "reasons": [],
                "launch": {"checks": dict.fromkeys(names, True)},
            }
        if probe == "preflight_stop":
            return base | {
                "reasons": ["records:launch_not_pass", "unit_result_not_success"],
                "launch": {
                    "stop_reason": "preflight_exit_nonzero",
                    "phases": {"preflight": {"exit": 2}},
                },
            }
        if probe == "late_deadline":
            return base | {
                "reasons": ["records:launch_not_pass", "unit_result_not_success"],
                "launch": {
                    "stop_reason": "readback_deadline",
                    "phases": {"run": {"exit": 0}},
                    "elapsed_at_record": limits.readback_deadline + 0.5,
                },
            }
        if probe == "late_exit":
            return base | {
                "reasons": ["main_runtime_over_limit"],
                "launch": {"verdict": "PASS", "elapsed_at_record": 5.0},
            }
        if probe == "runtime_timeout":
            return base | {
                "systemd": {"result": "timeout"},
                "outer": {"service_observed_seconds": limits.runtime_max_sec + 1.0},
            }
        if probe == "launcher_kill":
            return base | {
                "systemd": {"result": "signal", "exec_main_status": "9"},
                "outer": {"max_procs_seen": 3},
            }
        if probe == "oom":
            return base | {
                "systemd": {"result": "oom-kill"},
                "slice_memory_events": NO_EVENTS | {"oom_kill": 1},
            }
        return base | {
            "stdout": {"bytes": limits.fsize},
            "evidence": {"stderr_marker": "stdout_fsize_efbig"},
        }

    def test_each_probe_passes_with_its_own_evidence(self) -> None:
        for probe in launch.PROBES:
            with self.subTest(probe=probe):
                self.assertTrue(
                    launch.probe_expectation(probe, self._acceptance(probe))
                )

    def test_missing_or_unrecovered_state_fails_every_failure_probe(self) -> None:
        failure_probes = [
            p for p in launch.PROBES if p not in ("normal", "hold", "isolation")
        ]
        recoveries = {
            "missing": None,
            "stop_failed": self.GONE | {"stop_exit": 5},
            "still_active": self.GONE | {"unit_inactive": False},
            "procs_left": self.GONE
            | {"cgroup_dir_exists": True, "procs_after": [7], "populated_after": 1},
            "procs_unknown": self.GONE | {"cgroup_dir_exists": True},
        }
        for probe in failure_probes:
            for name, recovery in recoveries.items():
                with self.subTest(probe=probe, recovery=name):
                    acceptance = self._acceptance(probe) | {"recovery": recovery}
                    self.assertFalse(launch.probe_expectation(probe, acceptance))

    def test_only_a_truncated_stream_is_an_expected_records_reason(self) -> None:
        for probe in ("runtime_timeout", "launcher_kill", "oom", "stdout_fsize"):
            with self.subTest(probe=probe):
                base = self._acceptance(probe)
                for reason, expected in (
                    ("records:frame_sequence_invalid", True),
                    ("records:frame_header_invalid", True),
                    ("records:begin_mismatch", False),
                    ("records:launch_not_pass", False),
                    ("records:readback_disagrees_with_launch", False),
                ):
                    acceptance = dict(base, reasons=[*base["reasons"], reason])
                    self.assertEqual(
                        launch.probe_expectation(probe, acceptance), expected, reason
                    )

    def test_unrelated_invalid_reasons_do_not_satisfy_a_probe(self) -> None:
        for probe in launch.PROBES:
            if probe in ("normal", "hold", "isolation"):
                continue
            with self.subTest(probe=probe):
                acceptance = self._acceptance(probe)
                acceptance["reasons"] = [*acceptance["reasons"], "settings_mismatch"]
                self.assertFalse(launch.probe_expectation(probe, acceptance))

    def test_probe_specific_evidence_is_required(self) -> None:
        def broken(probe, **change):
            acceptance = self._acceptance(probe)
            for key, value in change.items():
                acceptance[key] = value
            return launch.probe_expectation(probe, acceptance)

        self.assertFalse(broken("stdout_fsize", stdout={"bytes": 0}))
        self.assertFalse(broken("stdout_fsize", stdout=None))
        self.assertFalse(broken("launcher_kill", outer={"max_procs_seen": 2}))
        self.assertFalse(broken("launcher_kill", outer={}))
        self.assertFalse(
            broken(
                "launcher_kill", systemd={"result": "signal", "exec_main_status": "15"}
            )
        )
        self.assertFalse(
            broken(
                "launcher_kill",
                frames={
                    "kinds": ["begin", "preflight"],
                    "phase_events": ["preflight_passed"],
                    "events_valid": True,
                    "preflight_valid": True,
                },
            )
        )
        self.assertFalse(
            broken(
                "oom",
                frames={
                    "kinds": ["begin", "preflight"],
                    "phase_events": ["preflight_passed", "run_started"],
                    "events_valid": True,
                    "preflight_valid": False,
                },
            )
        )
        self.assertFalse(broken("oom", slice_memory_events=None))
        # the same kill, seen by systemd as the launcher's signal first
        killed = {"result": "signal", "exec_main_status": "9"}
        self.assertTrue(broken("oom", systemd=killed))
        self.assertFalse(broken("oom", systemd=killed, slice_memory_events=NO_EVENTS))
        self.assertFalse(broken("oom", systemd=killed | {"exec_main_status": "15"}))
        self.assertFalse(broken("stdout_fsize", evidence={"stderr_marker": None}))
        self.assertFalse(
            broken(
                "normal",
                recovery=dict(self.GONE, group_known=False, cgroup_dir_exists=None),
            )
        )
        self.assertFalse(broken("hold", recovery=None))
        self.assertFalse(
            broken("runtime_timeout", outer={"service_observed_seconds": 2.0})
        )
        self.assertFalse(broken("runtime_timeout", systemd={"result": "exit-code"}))
        self.assertFalse(broken("oom", systemd={"result": "exit-code"}))
        self.assertFalse(
            broken(
                "oom",
                slice_memory_events=NO_EVENTS,
                outer={"max_oom_kill_seen": 1},
            )
        )
        self.assertFalse(broken("late_deadline", launch={"stop_reason": "deadline"}))
        self.assertFalse(
            broken("late_exit", launch={"verdict": "PASS", "elapsed_at_record": 99.0})
        )
        self.assertFalse(broken("preflight_stop", launch={"stop_reason": "x"}))
        self.assertFalse(
            broken("isolation", launch={"checks": {}}),
        )
        self.assertFalse(
            launch.probe_expectation("unknown_probe", self._acceptance("oom"))
        )

    def test_an_empty_isolation_check_set_is_not_a_pass(self) -> None:
        acceptance = self._acceptance("isolation")
        acceptance["launch"]["checks"]["tmp_total_bounded_by_tmpfs"] = False
        self.assertFalse(launch.probe_expectation("isolation", acceptance))

    def test_runtime_timeout_has_its_own_fixture_limits(self) -> None:
        limits = launch.probe_limits("runtime_timeout")
        self.assertEqual(limits.runtime_max_sec, 20)
        self.assertLess(limits.runtime_max_sec, limits.self_stop_deadline)


class EvidenceVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = _temp(self)
        os.chmod(self.base, 0o700)
        self.plan = _production_plan(evidence_dir=str(self.base / "launch"))
        self.data = launch.canonical(self.plan)
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.limits = launch.PRODUCTION_LIMITS
        self.evidence = launch.latch(self.plan, self.data, self.sha, 1000.0)

    def _verify(self) -> dict:
        return launch.verify_evidence(
            self.evidence, self.plan, self.data, self.sha, 1000.0, self.limits
        )

    def test_unchanged_evidence_verifies_and_stderr_is_hashed(self) -> None:
        (self.evidence / "service.err").write_bytes(b"stdout_fsize_efbig\n")
        result = self._verify()
        self.assertTrue(result["latch_ok"] and result["plan_ok"])
        self.assertEqual(result["stderr"]["bytes"], 19)
        self.assertEqual(
            result["stderr"]["sha256"],
            hashlib.sha256(b"stdout_fsize_efbig\n").hexdigest(),
        )
        self.assertEqual(result["stderr_marker"], "stdout_fsize_efbig")

    def test_changed_latch_plan_or_stderr_do_not_verify(self) -> None:
        for name, key in (("latch.json", "latch_ok"), ("plan.json", "plan_ok")):
            with self.subTest(name=name):
                path = self.evidence / name
                original = path.read_bytes()
                path.write_bytes(original + b" ")
                self.assertFalse(self._verify()[key])
                path.write_bytes(original)
                self.assertTrue(self._verify()[key])
        self.assertFalse(
            launch.verify_evidence(
                self.evidence, self.plan, self.data, self.sha, 2000.0, self.limits
            )["latch_ok"]
        )

    def test_stderr_must_be_a_regular_file_within_the_cap(self) -> None:
        err = self.evidence / "service.err"
        err.unlink()
        os.symlink(self.base / "elsewhere", err)
        self.assertIsNone(self._verify()["stderr"])
        err.unlink()
        err.write_bytes(b"x" * 100)
        tight = dataclasses.replace(self.limits, fsize=50)
        result = launch.verify_evidence(
            self.evidence, self.plan, self.data, self.sha, 1000.0, tight
        )
        self.assertIsNone(result["stderr"])
        self.assertIsNone(result["stderr_marker"])
        err.unlink()
        self.assertIsNone(self._verify()["stderr"])


class CapSliceTests(unittest.TestCase):
    """R3: the whole tree (outer, children, service) sits under one kernel-enforced cap."""

    INSIDE = (
        "0::/user.slice/user-1000.slice/user@1000.service/hb02-cap.slice/run-r1.scope"
    )

    def test_membership_is_read_from_the_cgroup_path(self) -> None:
        self.assertTrue(launch.in_cap_slice(self.INSIDE))
        self.assertFalse(launch.in_cap_slice("0::/user.slice/app.slice/x.scope"))
        self.assertFalse(launch.in_cap_slice("0::/x/hb02-cap.slice.evil/y"))
        self.assertFalse(launch.in_cap_slice(None))
        self.assertFalse(launch.in_cap_slice("1:name=x:/hb02-cap.slice"))
        self.assertEqual(
            launch.cap_slice_dir(self.INSIDE),
            launch.CGROUP_ROOT
            / "user.slice/user-1000.slice/user@1000.service/hb02-cap.slice",
        )
        self.assertEqual(
            _stop(self, launch.cap_slice_dir, "0::/user.slice/x"),
            "cap_slice_not_entered",
        )

    def test_the_slice_limits_must_be_exactly_the_fixed_ones(self) -> None:
        self.assertIsNone(launch.cap_slice_problem(GOOD_CAP))
        self.assertEqual(launch.cap_slice_problem(None), "cap_slice_unreadable")
        for change, reason in (
            ({"memory_max": "max"}, "cap_slice_limits_wrong"),
            ({"memory_max": str(launch.CAP_MEMORY + 1)}, "cap_slice_limits_wrong"),
            ({"memory_swap_max": "max"}, "cap_slice_limits_wrong"),
            ({"cpu_max": "max 100000"}, "cap_slice_limits_wrong"),
            ({"pids_max": "max"}, "cap_slice_limits_wrong"),
            ({"memory_peak": None}, "cap_slice_peak_unreadable"),
            ({"memory_peak": launch.CAP_MEMORY + 1}, "cap_slice_peak_over_limit"),
        ):
            with self.subTest(change=change):
                self.assertEqual(launch.cap_slice_problem(GOOD_CAP | change), reason)

    def test_acceptance_needs_a_sound_slice(self) -> None:
        case = AcceptanceTests()
        case.setUp()
        case._evaluate = types.MethodType(AcceptanceTests._evaluate, case)
        self.assertEqual(case._evaluate()["verdict"], "ACCEPTED")
        for cap, reason in (
            ({}, "cap_slice_limits_wrong"),
            (GOOD_CAP | {"memory_max": "max"}, "cap_slice_limits_wrong"),
            (GOOD_CAP | {"memory_peak": None}, "cap_slice_peak_unreadable"),
            (
                GOOD_CAP | {"memory_peak": launch.CAP_MEMORY + 5},
                "cap_slice_peak_over_limit",
            ),
        ):
            with self.subTest(reason=reason):
                result = case._evaluate(cap=cap)
                self.assertEqual(result["verdict"], "INVALID")
                self.assertIn(reason, result["reasons"])

    def test_the_unit_joins_the_slice_and_systemd_must_say_so(self) -> None:
        plan = _production_plan()
        argv = launch.unit_argv(plan, "d" * 64)
        self.assertIn(f"--slice={launch.CAP_SLICE}", argv)
        self.assertEqual(
            launch.expected_settings(launch.PRODUCTION_LIMITS)["Slice"],
            launch.CAP_SLICE,
        )
        self.assertIn(
            "Slice",
            launch.settings_mismatch(
                _properties(launch.PRODUCTION_LIMITS) | {"Slice": "app.slice"},
                launch.PRODUCTION_LIMITS,
            ),
        )
        self.assertEqual(plan["outer"]["cap_slice"], launch.CAP_SLICE)
        self.assertEqual(plan["outer"]["cap_memory"], launch.CAP_MEMORY)

    def _systemd(self, shown, returncode=0):
        calls = []

        class Fake(launch.Systemd):
            def run(self, argv, timeout):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, returncode, "", "")

            def show(self, unit, names=launch.SHOW_PROPERTIES, timeout=10.0):
                return shown

        return Fake(), calls

    def test_verify_reads_systemd_and_the_kernel_files(self) -> None:
        base = _temp(self)
        for name, text in {
            "memory.max": str(launch.CAP_MEMORY),
            "memory.swap.max": "0",
            "cpu.max": launch.CPU_MAX,
            "pids.max": str(launch.CAP_TASKS),
            "memory.peak": "1000",
            "memory.swap.peak": "0",
            "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 2\noom_group_kill 0\n",
        }.items():
            (base / name).write_text(text)
        shown = {
            "MemoryMax": str(launch.CAP_MEMORY),
            "MemorySwapMax": "0",
            "CPUQuotaPerSecUSec": "1s",
            "CPUQuotaPeriodUSec": "100ms",
            "TasksMax": str(launch.CAP_TASKS),
        }
        systemd, _ = self._systemd(shown)
        with (
            mock.patch.object(launch, "cap_slice_dir", return_value=base),
        ):
            snapshot = launch.verify_cap_slice(systemd)
            self.assertEqual(snapshot["memory_peak"], 1000)
            self.assertEqual(snapshot["memory_events"]["oom_kill"], 2)
            (base / "memory.max").write_text("max")
            self.assertEqual(
                _stop(self, launch.verify_cap_slice, systemd), "cap_slice_limits_wrong"
            )
            (base / "memory.max").write_text(str(launch.CAP_MEMORY))
            wrong, _ = self._systemd(shown | {"MemoryMax": "infinity"})
            self.assertEqual(
                _stop(self, launch.verify_cap_slice, wrong),
                "cap_slice_settings_mismatch",
            )

    def test_outside_the_slice_the_command_sets_it_and_re_executes_inside(self) -> None:
        systemd, calls = self._systemd({})
        with (
            mock.patch.object(
                launch, "own_cgroup_text", return_value="0::/user.slice/x"
            ),
            mock.patch.object(launch.os, "execvp") as execvp,
        ):
            launch.enter_cap_slice(systemd, ["rehearse", "--python", "p"])
        self.assertEqual(
            calls[0][:5],
            ["systemctl", "--user", "set-property", "--runtime", launch.CAP_SLICE],
        )
        self.assertIn(f"MemoryMax={launch.CAP_MEMORY}", calls[0])
        self.assertIn("MemorySwapMax=0", calls[0])
        self.assertIn("CPUQuota=100%", calls[0])
        name, command = execvp.call_args.args
        self.assertEqual(name, "systemd-run")
        self.assertEqual(
            command[:5],
            [
                "systemd-run",
                "--user",
                "--scope",
                f"--slice={launch.CAP_SLICE}",
                "--quiet",
            ],
        )
        self.assertEqual(command[-3:], ["rehearse", "--python", "p"])
        self.assertIn("-I", command)

    def test_check_and_rehearse_run_under_a_scope_that_systemd_ends_at_ten_minutes(
        self,
    ) -> None:
        systemd, _ = self._systemd({})
        with (
            mock.patch.object(
                launch, "own_cgroup_text", return_value="0::/user.slice/x"
            ),
            mock.patch.object(launch.os, "execvp") as execvp,
        ):
            launch.enter_cap_slice(systemd, ["check"], launch.REHEARSAL_WALL_LIMIT)
            bounded = execvp.call_args.args[1]
            launch.enter_cap_slice(systemd, ["start"])
            unbounded = execvp.call_args.args[1]
        self.assertIn("--property=RuntimeMaxSec=600", bounded)
        self.assertFalse(any("RuntimeMaxSec" in item for item in unbounded))

    def test_already_inside_does_nothing_and_failures_stop(self) -> None:
        systemd, calls = self._systemd({})
        with (
            mock.patch.object(launch, "own_cgroup_text", return_value=self.INSIDE),
            mock.patch.object(launch.os, "execvp") as execvp,
        ):
            launch.enter_cap_slice(systemd, ["check"])
        self.assertEqual((calls, execvp.called), ([], False))
        failing, _ = self._systemd({}, returncode=1)
        with mock.patch.object(launch, "own_cgroup_text", return_value="0::/x"):
            self.assertEqual(
                _stop(self, launch.enter_cap_slice, failing, ["check"]),
                "cap_slice_set_property_failed",
            )
        with (
            mock.patch.object(launch, "own_cgroup_text", return_value="0::/x"),
            mock.patch.object(launch.os, "execvp", side_effect=OSError),
        ):
            self.assertEqual(
                _stop(self, launch.enter_cap_slice, systemd, ["check"]),
                "cap_slice_exec_failed",
            )

    def test_only_check_rehearse_and_start_enter_the_slice(self) -> None:
        for command, expected in (
            ("plan", 0),
            ("check", 1),
            ("rehearse", 1),
            ("start", 1),
        ):
            with self.subTest(command=command):
                handlers = {
                    name: (lambda arguments: 0)
                    for name in ("plan", "check", "rehearse", "start")
                }
                with (
                    mock.patch.object(launch, "enter_cap_slice") as enter,
                    mock.patch.object(launch, "verify_cap_slice"),
                    # main() ignores SIGINT/SIGTERM/SIGHUP for start/rehearse; never let
                    # that leak into the test process (workers of later tests inherit it)
                    mock.patch.object(launch.signal, "signal"),
                    mock.patch.object(launch, "_parser") as parser,
                    mock.patch.object(launch, "command_plan", handlers["plan"]),
                    mock.patch.object(launch, "command_check", handlers["check"]),
                    mock.patch.object(launch, "command_rehearse", handlers["rehearse"]),
                    mock.patch.object(launch, "command_start", handlers["start"]),
                ):
                    parser.return_value.parse_args.return_value = types.SimpleNamespace(
                        command=command
                    )
                    launch.main([command])
                self.assertEqual(enter.call_count, expected)


class CheckWiringTests(unittest.TestCase):
    """The whole check command runs inside the cap slice it needs, and is accounted."""

    def _check(self, listing: str, cpu=(0.0, 1.0), wall=1.0) -> dict:
        base = _temp(self)
        os.chmod(base, 0o700)

        class FakeSystemd:
            def run(self, argv, timeout, **kwargs):
                if argv[:2] == ["systemctl", "--version"]:
                    out = "systemd 255 (255)\n"
                elif "is-system-running" in argv:
                    out = "running\n"
                elif "list-units" in argv:
                    out = listing
                else:
                    out = ""
                return subprocess.CompletedProcess(argv, 0, out, "")

        clock = iter([100.0, 100.0 + wall])
        arguments = types.SimpleNamespace(
            python=sys.executable,
            native_wheel=None,
            base=str(base),
            launcher_revision="c" * 40,
            plan=None,
            plan_sha256=None,
        )
        out = io.StringIO()
        with (
            mock.patch.object(launch, "Systemd", FakeSystemd),
            mock.patch.object(
                launch,
                "measure_full_environment",
                return_value=_environment() | {"probe": {}},
            ),
            mock.patch.object(launch, "limit_outer"),
            mock.patch.object(launch, "on_mains", return_value=True),
            mock.patch.object(launch, "slice_cpu_seconds", side_effect=list(cpu)),
            mock.patch.object(
                launch.time, "monotonic", side_effect=lambda: next(clock)
            ),
            mock.patch.object(sys, "stdout", out),
        ):
            launch.command_check(arguments)
        return json.loads(out.getvalue())["checks"]

    def test_the_cap_slice_itself_is_the_only_allowed_hb02_unit(self) -> None:
        own = f"{launch.CAP_SLICE} loaded active active HB0.2 cap\n"
        self.assertTrue(self._check(own)["no_hb02_units_loaded"])
        self.assertTrue(self._check("")["no_hb02_units_loaded"])
        for leftover in (
            "hb02-launch.service loaded failed failed x\n",
            own + "hb02-rh-normal.service loaded active running x\n",
            "hb02-cap.scope loaded active running x\n",
        ):
            with self.subTest(listing=leftover):
                self.assertFalse(self._check(leftover)["no_hb02_units_loaded"])

    def test_check_is_held_to_the_wall_and_cpu_budget(self) -> None:
        good = self._check("")
        self.assertTrue(good["within_wall_budget"] and good["within_cpu_budget"])
        self.assertFalse(
            self._check("", wall=launch.REHEARSAL_WALL_LIMIT + 1)["within_wall_budget"]
        )
        over = (0.0, launch.REHEARSAL_CPU_LIMIT + 1)
        self.assertFalse(self._check("", cpu=over)["within_cpu_budget"])
        self.assertFalse(self._check("", cpu=(None, 1.0))["within_cpu_budget"])


def _slice_counter(step: float = 0.01, jump_at: int | None = None, jump: float = 0.0):
    """A cap-slice CPU counter that grows by `step` per read (and once by `jump`)."""
    state = {"n": 0}

    def read():
        state["n"] += 1
        return state["n"] * step + (jump if jump_at and state["n"] >= jump_at else 0.0)

    return read


class BudgetTests(unittest.TestCase):
    """R3: memory of the whole tree and the cumulative rehearsal budget."""

    setUp = AcceptanceTests.setUp
    _evaluate = AcceptanceTests._evaluate

    def _outer(self, **change) -> dict:
        outer = {
            "start_elapsed": 1.0,
            "accept_elapsed": 2.0,
            "cpu_seconds": 1.0,
            "max_rss_bytes": 30 * launch.MIB,
            "children_max_rss_bytes": 20 * launch.MIB,
            "clock_ok": True,
            "start_control_group": "/user.slice/hb02-launch.service",
            "start_invocation": INVOCATION,
            "end_state_in_time": True,
        }
        return outer | change

    def test_memory_is_judged_on_the_cap_slice_not_on_summed_rss(self) -> None:
        # #647 F2: child RSS is a diagnostic value; the shared slice's measured peak
        # (kernel-enforced 2 GiB, no swap) and the outer RSS are what is judged.
        for children in (37 * launch.MIB, 64 * launch.MIB, None):
            with self.subTest(children=children):
                result = self._evaluate(
                    outer=self._outer(children_max_rss_bytes=children)
                )
                self.assertEqual(result["verdict"], "ACCEPTED", result["reasons"])
        for peak, reason in (
            (launch.CAP_MEMORY + 1, "cap_slice_peak_over_limit"),
            (None, "cap_slice_peak_unreadable"),
        ):
            with self.subTest(peak=peak):
                result = self._evaluate(cap=GOOD_CAP | {"memory_peak": peak})
                self.assertEqual(result["verdict"], "INVALID")
                self.assertIn(reason, result["reasons"])
        result = self._evaluate(
            outer=self._outer(max_rss_bytes=launch.OUTER_RSS_LIMIT + 1)
        )
        self.assertIn("outer_memory_over_limit", result["reasons"])

    def test_the_outer_tree_fits_beside_the_service_cap(self) -> None:
        total = (
            launch.PRODUCTION_LIMITS.memory_max
            + launch.OUTER_DATA_LIMIT
            + launch.CHILD_DATA_LIMIT
        )
        self.assertLessEqual(total, launch.CAP_MEMORY)

    def test_systemctl_children_carry_their_own_heap_limit(self) -> None:
        done = launch.Systemd().run(
            [
                sys.executable,
                "-c",
                "import resource,time;time.sleep(0.5);"
                "print(resource.getrlimit(resource.RLIMIT_DATA)[0])",
            ],
            10.0,
        )
        self.assertEqual(done.stdout.strip(), str(launch.CHILD_DATA_LIMIT))

    def _rehearse(self, cpu_nsec, slice_counter=None) -> dict:
        base = _temp(self)
        os.chmod(base, 0o700)
        root = base / "rh"
        calls = []

        def accepted(data, sha, systemd, **kwargs):
            calls.append(1)
            return {
                "verdict": "ACCEPTED",
                "reasons": [],
                "systemd": {"result": "success", "cpu_usage_nsec": cpu_nsec},
                "cgroup": None,
                "outer": {},
            }

        arguments = types.SimpleNamespace(
            python="/x/python",
            native_wheel=None,
            launcher_revision="a" * 40,
            root=str(root),
        )
        with (
            mock.patch.object(launch, "measure_full_environment", return_value={}),
            mock.patch.object(launch, "limit_outer"),
            mock.patch.object(
                launch,
                "slice_cpu_seconds",
                side_effect=slice_counter or _slice_counter(),
            ),
            # the unittest process's own CPU says nothing about the launcher
            mock.patch.object(
                launch,
                "outer_usage",
                return_value={
                    "cpu_seconds": 1.0,
                    "max_rss_bytes": 30 * launch.MIB,
                    "children_max_rss_bytes": 0,
                },
            ),
            mock.patch.object(launch, "build_plan", return_value={}),
            mock.patch.object(launch, "start_and_accept", side_effect=accepted),
            mock.patch.object(launch, "probe_expectation", return_value=True),
            redirect_stdout(io.StringIO()),
        ):
            code = launch.command_rehearse(arguments)
        stored = (root / "rehearsal.json").read_bytes()
        summary = json.loads(stored)
        done = json.loads((root / "rehearsal.done.json").read_bytes())
        self.assertEqual(done["rehearsal_sha256"], hashlib.sha256(stored).hexdigest())
        return {"code": code, "summary": summary, "calls": len(calls), "done": done}

    def test_cumulative_service_cpu_stops_the_rehearsal(self) -> None:
        result = self._rehearse(200 * 10**9)
        self.assertEqual(result["code"], 2)
        self.assertEqual(result["summary"]["verdict"], "FAIL")
        self.assertLess(result["calls"], len(launch.PROBES))
        self.assertEqual(result["summary"]["probes"][-1]["stop"], "rehearsal_budget")

    def test_a_missing_cpu_counter_is_charged_at_the_limit(self) -> None:
        result = self._rehearse(None)
        self.assertGreater(result["summary"]["service_cpu_seconds"], 0)
        self.assertIn("final", result["done"])

    def test_a_cheap_rehearsal_passes_and_records_its_budget(self) -> None:
        result = self._rehearse(1 * 10**9)
        self.assertEqual(result["summary"]["verdict"], "PASS", result["summary"])
        self.assertFalse(result["done"]["late"])
        budget = result["done"]["final"]
        self.assertLessEqual(budget["wall_seconds"], launch.REHEARSAL_WALL_LIMIT)
        self.assertLessEqual(budget["cpu_seconds"], launch.REHEARSAL_CPU_LIMIT)
        self.assertLessEqual(budget["disk_bytes"], launch.REHEARSAL_DISK_LIMIT)

    def test_a_budget_that_only_the_final_save_exceeds_is_late_and_fails(self) -> None:
        # the disk limit is just above what the probes held: the done marker's own room
        # (counted before it is written) is what tips it over
        with mock.patch.object(
            launch, "REHEARSAL_DISK_LIMIT", launch.SMALL_FILE_CAP - 1
        ):
            result = self._rehearse(1 * 10**9)
        self.assertTrue(result["done"]["late"])
        self.assertEqual(result["code"], 2)

    def test_the_identity_probe_child_is_bounded_in_time_and_output(self) -> None:
        systemd = launch.Systemd()
        self.assertEqual(
            _stop(self, systemd.run, ["sleep", "5"], 1.0, data_limit=False),
            "systemctl_timeout",
        )
        self.assertEqual(
            _stop(
                self,
                systemd.run,
                ["yes"],
                10.0,
                data_limit=False,
                output_cap=2048,
            ),
            "systemctl_output_over_cap",
        )
        done = systemd.run(
            [sys.executable, "-c", "print('ok')"], 10.0, data_limit=False, cwd="/"
        )
        self.assertEqual(done.stdout.strip(), "ok")

    def test_the_slice_counter_is_charged_to_the_final_budget_too(self) -> None:
        # a cheap first read, then the slice alone jumps over 300 CPU seconds: only the
        # final measurement (after the last probe and the done write) can see it
        probes = len(launch.PROBES)
        # reads: start, one per probe, then the three final budget() takes
        for name, at in {
            "after_last_probe": probes + 2,
            "after_the_done_write": probes + 4,
        }.items():
            with self.subTest(name=name):
                late = _slice_counter(jump_at=at, jump=launch.REHEARSAL_CPU_LIMIT + 1)
                result = self._rehearse(1 * 10**9, slice_counter=late)
                self.assertEqual(result["code"], 2)

    def test_a_missing_or_backwards_slice_counter_fails_the_rehearsal(self) -> None:
        for name, counter in {
            "missing": lambda: None,
            "backwards": iter([5.0, 1.0] + [0.5] * 200).__next__,
        }.items():
            with self.subTest(name=name):
                result = self._rehearse(1 * 10**9, slice_counter=counter)
                self.assertEqual(result["code"], 2)

    def test_a_missing_counter_with_a_known_wall_is_charged_by_that_wall(self) -> None:
        limits = launch.probe_limits("normal")
        base = _temp(self)
        os.chmod(base, 0o700)
        root = base / "rh"

        def accepted(data, sha, systemd, **kwargs):
            return {
                "verdict": "ACCEPTED",
                "reasons": [],
                "systemd": {"result": "success", "cpu_usage_nsec": None},
                "cgroup": None,
                "outer": {"service_observed_seconds": 10.0},
            }

        arguments = types.SimpleNamespace(
            python="/x/python",
            native_wheel=None,
            launcher_revision="a" * 40,
            root=str(root),
        )
        with (
            mock.patch.object(launch, "measure_full_environment", return_value={}),
            mock.patch.object(launch, "limit_outer"),
            mock.patch.object(
                launch, "slice_cpu_seconds", side_effect=_slice_counter()
            ),
            mock.patch.object(
                launch,
                "outer_usage",
                return_value={
                    "cpu_seconds": 1.0,
                    "max_rss_bytes": 1,
                    "children_max_rss_bytes": 0,
                },
            ),
            mock.patch.object(launch, "build_plan", return_value={}),
            mock.patch.object(launch, "start_and_accept", side_effect=accepted),
            mock.patch.object(launch, "probe_expectation", return_value=True),
            mock.patch.object(launch, "PROBES", ("normal",)),
            redirect_stdout(io.StringIO()),
        ):
            launch.command_rehearse(arguments)
        summary = json.loads((root / "rehearsal.json").read_bytes())
        self.assertEqual(
            summary["service_cpu_seconds"],
            10.0 + limits.timeout_stop_sec + limits.timeout_start_sec,
        )

    def test_disk_is_counted_under_the_root(self) -> None:
        base = _temp(self)
        (base / "a").write_bytes(b"x" * 10)
        (base / "d").mkdir()
        (base / "d" / "b").write_bytes(b"y" * 5)
        self.assertEqual(launch.tree_bytes(base), 15)
        self.assertGreater(
            launch.tree_bytes(base / "missing"), launch.REHEARSAL_DISK_LIMIT
        )


class IsolationProbeTests(unittest.TestCase):
    """R1: a failed isolation never leads to a write outside the probe's own files."""

    def _plan(self, base: Path) -> dict:
        return {
            "evidence_dir": str(base / "evidence"),
            "launcher": {"path": str(base / "launcher" / "x.py")},
            "python": str(base / "venv" / "bin" / "python"),
        }

    def _setup(self, tmpfs_ok: bool):
        base = _temp(self)
        work, tmp = base / "work", base / "tmp"
        work.mkdir()
        tmp.mkdir()
        limits = launch.probe_limits("isolation")
        sizes = {str(work): limits.work_size, str(tmp): limits.tmp_size}
        patches = [
            mock.patch.object(launch, "WORK", str(work)),
            mock.patch.object(launch, "TMP_DIR", str(tmp)),
            mock.patch.object(launch, "network_interfaces", return_value=["lo"]),
            mock.patch.object(launch, "mount_read_only", return_value=True),
            mock.patch.object(
                launch,
                "tmpfs_size",
                side_effect=lambda directory, mountinfo=None: (
                    sizes.get(directory) if tmpfs_ok else None
                ),
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return base, work, tmp, limits

    def test_no_tmpfs_means_nothing_is_written_or_listed_for_removal(self) -> None:
        base, work, tmp, limits = self._setup(tmpfs_ok=False)
        sentinel = work / "existing"
        sentinel.write_text("keep")
        with mock.patch.object(launch, "_fill_created", side_effect=AssertionError):
            checks = launch.isolation_checks(self._plan(base), limits)
        self.assertFalse(checks["work_is_tmpfs_of_size"])
        for name in (
            "single_file_bounded_by_fsize",
            "work_total_bounded_by_tmpfs",
            "tmp_total_bounded_by_tmpfs",
        ):
            self.assertFalse(checks[name])
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertEqual([p.name for p in tmp.iterdir()], [])

    def test_a_non_empty_tmpfs_is_not_touched(self) -> None:
        base, work, tmp, limits = self._setup(tmpfs_ok=True)
        sentinel = tmp / "existing"
        sentinel.write_text("keep")
        with mock.patch.object(launch, "_fill_created", side_effect=AssertionError):
            checks = launch.isolation_checks(self._plan(base), limits)
        self.assertFalse(checks["tmp_total_bounded_by_tmpfs"])
        self.assertEqual(sentinel.read_text(), "keep")

    def test_only_the_probes_own_files_are_removed(self) -> None:
        base, work, tmp, limits = self._setup(tmpfs_ok=True)

        def fake_fill(directory, prefix, file_cap, created):
            path = Path(directory) / f"{prefix}-0"
            path.write_bytes(b"x")
            created.append(path)
            return 1, "ENOSPC"

        with mock.patch.object(launch, "_fill_created", side_effect=fake_fill):
            launch.isolation_checks(self._plan(base), limits)
        self.assertEqual(list(work.iterdir()), [])
        self.assertEqual(list(tmp.iterdir()), [])

    def test_the_probe_never_creates_a_file_in_a_read_only_place(self) -> None:
        base, _, _, limits = self._setup(tmpfs_ok=False)
        before = sorted(p.name for p in base.rglob("*"))
        launch.isolation_checks(self._plan(base), limits)
        self.assertEqual(sorted(p.name for p in base.rglob("*")), before)

    def test_mount_flags_are_read_not_written(self) -> None:
        stat_result = types.SimpleNamespace(f_flag=os.ST_RDONLY)
        with mock.patch.object(os, "statvfs", return_value=stat_result):
            self.assertTrue(launch.mount_read_only("/anywhere"))
        writable = types.SimpleNamespace(f_flag=0)
        with mock.patch.object(os, "statvfs", return_value=writable):
            self.assertFalse(launch.mount_read_only("/anywhere"))
        with mock.patch.object(os, "statvfs", side_effect=OSError):
            self.assertFalse(launch.mount_read_only("/anywhere"))

    def test_tmpfs_size_needs_a_tmpfs_mounted_exactly_there(self) -> None:
        line = "30 25 0:27 / /srv rw - tmpfs tmpfs rw,size=40960k,mode=755"
        self.assertEqual(launch.tmpfs_size("/srv", line), 40 * launch.MIB)
        self.assertIsNone(launch.tmpfs_size("/tmp", line))
        self.assertIsNone(
            launch.tmpfs_size("/srv", line.replace(" tmpfs tmpfs", " ext4 /dev/sda"))
        )


if __name__ == "__main__":
    unittest.main()
