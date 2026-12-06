"""#615 focused tests for the paired-block KPI noise script (synthetic fixtures only)."""

import copy
import hashlib
import importlib.util
import json
import math
import random
import tempfile
import time
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze_kpi_noise_249.py"
_SPEC = importlib.util.spec_from_file_location("analyze_kpi_noise_249", _SCRIPT)
tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tool)

FIRST = 931400
SCRIPT_SHA = hashlib.sha256(_SCRIPT.read_bytes()).hexdigest()
BONUS = (50, 10, -10, -30)


def _final(points):
    ordered = sorted(points, reverse=True)
    rows = []
    for value in points:
        rank = ordered.index(value) + 1
        rows.append(
            {
                "points": value,
                "rank": rank,
                "units": value - 30_000 + BONUS[rank - 1] * 1000,
            }
        )
    return rows


def _round(index, outcomes):
    return {
        "round": f"EAST-{index}-0",
        "outcomes": list(outcomes),
        "deltas": [0, 0, 0, 0],
    }


def _record(seed, arm, focal, points, rounds):
    seats = {str(k): {} for k in range(4)} if focal is None else {str(focal): {}}
    return {
        "seed": seed,
        "phase": "main",
        "arm": arm,
        "focal": focal,
        "elapsed_seconds": 1.0,
        "final": _final(points),
        "rounds": [_round(i + 1, row) for i, row in enumerate(rounds)],
        "seats": seats,
    }


CONTROL_ROUNDS = (
    ("WIN", "OTHER_RON", "DEAL_IN", "OTHER_RON"),
    ("DRAW_TENPAI", "DRAW_NOTEN", "DRAW_NOTEN", "DRAW_TENPAI"),
    ("ABORTIVE_DRAW",) * 4,
)
# double ron: seats 0 and 1 win, seat 2 deals in
CANDIDATE_ROUNDS = (
    ("WIN", "WIN", "DEAL_IN", "OTHER_RON"),
    ("DRAW_TENPAI", "DRAW_NOTEN", "DRAW_NOTEN", "DRAW_TENPAI"),
)
CONTROL_POINTS = (40_000, 30_000, 20_000, 10_000)
SWAPPED_POINTS = (30_000, 40_000, 20_000, 10_000)


def dataset(seed_count=5):
    records = []
    for index in range(seed_count):
        seed = FIRST + index
        records.append(_record(seed, "control", None, CONTROL_POINTS, CONTROL_ROUNDS))
        for arm in tool.COMPARISONS:
            for focal in range(4):
                swap = focal == 1 and index % 2 == 0
                points = SWAPPED_POINTS if swap else CONTROL_POINTS
                records.append(_record(seed, arm, focal, points, CANDIDATE_ROUNDS))
    return records


def write(directory, records, name="main.jsonl"):
    path = Path(directory) / name
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
    )
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def indexed(records, seed_count=5):
    return tool.index_records(records, FIRST, seed_count)


class BlockValuesTest(unittest.TestCase):
    def test_hand_computed_block(self):
        by_key, seeds = indexed(dataset())
        values, zeros = tool.block_values(by_key, seeds[0], "classical")
        self.assertEqual(zeros, [])
        # focal seat 1 takes rank 1 (units 60000) against the control's 10000
        self.assertAlmostEqual(values["D"], 50_000 / 4 / 1000)
        self.assertAlmostEqual(values["mean_rank"], -0.25)
        # candidate: 2 WIN seat-rounds of 8 (the double ron gives two WIN seats and one
        # DEAL_IN); control: 1 of 12.  Ratio of sums per side, then the difference.
        self.assertAlmostEqual(values["win_rate"], (2 / 8 - 1 / 12) * 100)
        self.assertAlmostEqual(values["deal_in_rate"], (1 / 8 - 1 / 12) * 100)
        # tenpai at exhaustive draws is 2/4 on both sides; abortive draws are not in it
        self.assertAlmostEqual(values["tenpai_at_draw"], 0.0)

    def test_unswapped_block_has_zero_d_and_rank_difference(self):
        by_key, seeds = indexed(dataset())
        values, _ = tool.block_values(by_key, seeds[1], "wait")
        self.assertAlmostEqual(values["D"], 0.0)
        self.assertAlmostEqual(values["mean_rank"], 0.0)

    def test_only_the_focal_seat_of_each_candidate_hanchan_is_used(self):
        records = dataset()
        by_key, seeds = indexed(records)
        before, _ = tool.block_values(by_key, seeds[0], "classical")
        changed = copy.deepcopy(records)
        for record in changed:
            if record["arm"] == "classical" and record["seed"] == seeds[0]:
                focal = record["focal"]
                first, second = [k for k in range(4) if k != focal][:2]
                points = [seat["points"] for seat in record["final"]]
                points[first], points[second] = points[second], points[first]
                record["final"] = _final(points)
                draw = record["rounds"][1]["outcomes"]
                for seat in range(4):
                    if seat != focal:
                        draw[seat] = "DRAW_TENPAI"
        after, _ = tool.block_values(indexed(changed)[0], seeds[0], "classical")
        self.assertEqual(before, after)

    def test_shared_control_moves_both_comparisons(self):
        records = dataset()
        for record in records:
            if record["arm"] == "control" and record["seed"] == FIRST:
                record["final"] = _final((40_000, 25_000, 20_000, 10_000))
        by_key, seeds = indexed(records)
        classical, _ = tool.block_values(by_key, seeds[0], "classical")
        wait, _ = tool.block_values(by_key, seeds[0], "wait")
        self.assertAlmostEqual(classical["D"], 55_000 / 4 / 1000)
        self.assertEqual(classical["D"], wait["D"])

    def test_zero_denominator_excludes_only_the_tenpai_kpi(self):
        records = dataset()
        for record in records:
            if record["arm"] == "wait" and record["seed"] == FIRST:
                record["rounds"] = [record["rounds"][0]]
        by_key, seeds = indexed(records)
        values, zeros = tool.block_values(by_key, seeds[0], "wait")
        self.assertIsNone(values["tenpai_at_draw"])
        self.assertEqual(zeros, ["A"])
        self.assertIsNotNone(values["win_rate"])
        self.assertIsNotNone(values["D"])
        classical, zeros = tool.block_values(by_key, seeds[0], "classical")
        self.assertEqual(zeros, [])
        self.assertIsNotNone(classical["tenpai_at_draw"])

    def test_zero_denominator_on_the_control_side(self):
        records = dataset()
        for record in records:
            if record["arm"] == "control" and record["seed"] == FIRST:
                record["rounds"] = [record["rounds"][0], record["rounds"][2]]
        by_key, seeds = indexed(records)
        values, zeros = tool.block_values(by_key, seeds[0], "classical")
        self.assertIsNone(values["tenpai_at_draw"])
        self.assertEqual(zeros, ["B"])
        self.assertEqual(tool.block_values(by_key, seeds[0], "wait")[1], ["B"])


class StopTest(unittest.TestCase):
    def assert_stops(self, records, count=5):
        with self.assertRaises(tool.Stop):
            indexed(records, count)

    def test_missing_hanchan(self):
        self.assert_stops(dataset()[:-1])

    def test_duplicate_hanchan(self):
        records = dataset()
        self.assert_stops(records + [copy.deepcopy(records[0])])

    def test_unexpected_hanchan(self):
        extra = _record(FIRST + 9, "control", None, CONTROL_POINTS, CONTROL_ROUNDS)
        self.assert_stops(dataset() + [extra])

    def test_unknown_outcome(self):
        records = dataset()
        records[0]["rounds"][0]["outcomes"][0] = "SOMETHING_ELSE"
        self.assert_stops(records)

    def test_extra_record_key(self):
        records = dataset()
        records[0]["extra"] = 1
        self.assert_stops(records)

    def test_missing_field(self):
        records = dataset()
        del records[0]["final"]
        self.assert_stops(records)

    def test_wrong_type(self):
        records = dataset()
        records[0]["rounds"][0]["deltas"][0] = "0"
        self.assert_stops(records)

    def test_bool_is_not_an_int(self):
        records = dataset()
        records[0]["seed"] = True
        self.assert_stops(records)

    def test_units_identity(self):
        records = dataset()
        records[0]["final"][0]["units"] += 1
        self.assert_stops(records)

    def test_rank_permutation(self):
        records = dataset()
        records[0]["final"][1]["rank"] = records[0]["final"][0]["rank"]
        self.assert_stops(records)

    def test_duplicate_round_key(self):
        records = dataset()
        records[0]["rounds"][1]["round"] = records[0]["rounds"][0]["round"]
        self.assert_stops(records)

    def test_round_consistency(self):
        for outcomes in (
            ("DRAW_TENPAI", "WIN", "DRAW_NOTEN", "DRAW_NOTEN"),
            ("ABORTIVE_DRAW", "ABORTIVE_DRAW", "WIN", "OTHER_RON"),
            ("OTHER_RON",) * 4,
            ("WIN", "DEAL_IN", "DEAL_IN", "OTHER_RON"),
            ("WIN", "DEAL_IN", "TSUMO_BY_OTHER", "OTHER_RON"),
            ("WIN",) * 4,
            ("WIN", "OTHER_RON", "OTHER_RON", "OTHER_RON"),
            ("WIN", "WIN", "TSUMO_BY_OTHER", "TSUMO_BY_OTHER"),
            ("WIN", "TSUMO_BY_OTHER", "TSUMO_BY_OTHER", "OTHER_RON"),
            ("DEAL_IN", "DEAL_IN", "OTHER_RON", "OTHER_RON"),
        ):
            records = dataset()
            records[0]["rounds"][0]["outcomes"] = list(outcomes)
            with self.subTest(outcomes=outcomes):
                self.assert_stops(records)

    def test_control_with_a_focal_seat(self):
        records = dataset()
        records[0]["focal"] = 0
        self.assert_stops(records)

    def test_non_finite_json_constants(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.jsonl"
            line = json.dumps(dataset()[0]).replace(
                '"elapsed_seconds": 1.0', '"elapsed_seconds": NaN'
            )
            path.write_text(line + "\n", encoding="utf-8")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            with self.assertRaises(tool.Stop):
                tool.load_records(path, digest)

    def test_non_finite_value_in_a_record(self):
        records = dataset()
        records[0]["elapsed_seconds"] = float("inf")
        self.assert_stops(records)

    def test_digest_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path, digest = write(directory, dataset())
            with self.assertRaises(tool.Stop):
                tool.load_records(path, "0" * 64)
            tool.load_records(path, digest)

    def test_oversized_input(self):
        with tempfile.TemporaryDirectory() as directory:
            path, digest = write(directory, dataset())
            original = tool.MAX_INPUT_BYTES
            tool.MAX_INPUT_BYTES = 10
            try:
                with self.assertRaises(tool.Stop):
                    tool.load_records(path, digest)
            finally:
                tool.MAX_INPUT_BYTES = original


class StatisticsTest(unittest.TestCase):
    def test_chi2_quantiles(self):
        self.assertAlmostEqual(tool.chi2_quantile(0.975, 99), 128.4219, places=3)
        self.assertAlmostEqual(tool.chi2_quantile(0.025, 99), 73.3611, places=3)
        self.assertAlmostEqual(tool.chi2_quantile(0.95, 1), 3.8415, places=3)
        self.assertAlmostEqual(tool.chi2_quantile(0.5, 2), 2 * math.log(2), places=6)

    def test_required_blocks(self):
        self.assertEqual(tool.required_blocks(1.0, 0.5), 32)
        self.assertEqual(tool.required_blocks(2.0, 1.0), 32)
        self.assertEqual(tool.required_blocks(0.5, 3.0), 1)
        self.assertIsNone(tool.required_blocks(0.0, 1.0))
        self.assertIsNone(tool.required_blocks(None, 1.0))
        self.assertIsNone(tool.required_blocks(1.0, 0.0))

    def test_pearson(self):
        self.assertAlmostEqual(tool._pearson([1, 2, 3, 4], [2, 4, 6, 8]), 1.0)
        self.assertAlmostEqual(tool._pearson([1, 2, 3, 4], [8, 6, 4, 2]), -1.0)
        self.assertIsNone(tool._pearson([1, 1, 1], [1, 2, 3]))
        self.assertIsNone(tool._pearson([1, 2], [1, 2]))

    def test_summary_with_too_few_blocks(self):
        deadline = time.monotonic() + 60
        result = tool.summarize_kpi(
            "D", [(0, 1.0), (1, None)], 2, deadline, random.Random(1)
        )
        self.assertTrue(result["status"].startswith("NOT-ESTABLISHED"))
        self.assertEqual(result["blocks_excluded"], 1)
        self.assertNotIn("required_blocks", result)

    def test_summary_with_zero_sd_has_no_required_blocks(self):
        deadline = time.monotonic() + 60
        result = tool.summarize_kpi(
            "D", [(i, 2.0) for i in range(5)], 5, deadline, random.Random(1)
        )
        self.assertEqual(result["status"], "NOT-ESTABLISHED: zero SD")
        self.assertEqual(result["required_blocks"], {})
        self.assertIsNone(result["sd_interval_95"])

    def test_deadline_stops(self):
        with self.assertRaises(tool.Stop):
            tool.summarize_kpi(
                "D",
                [(i, float(i)) for i in range(5)],
                5,
                time.monotonic() - 1,
                random.Random(1),
            )


class PublishTest(unittest.TestCase):
    def _run(self, directory, out, **overrides):
        path, digest = write(directory, dataset())
        return tool.run(
            path, digest, FIRST, 5, out, overrides.get("script", SCRIPT_SHA)
        )

    def test_write_failure_leaves_no_output_or_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            original = tool.os.fsync

            def fail(_):
                raise OSError("disk full")

            tool.os.fsync = fail
            try:
                with self.assertRaises(tool.Stop):
                    self._run(directory, out)
            finally:
                tool.os.fsync = original
            self.assertEqual(
                [p.name for p in Path(directory).iterdir()], ["main.jsonl"]
            )

    def test_link_failure_leaves_no_output_or_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            original = tool.os.link

            def fail(*_):
                raise OSError("cannot link")

            tool.os.link = fail
            try:
                with self.assertRaises(tool.Stop):
                    self._run(directory, out)
            finally:
                tool.os.link = original
            self.assertEqual(
                [p.name for p in Path(directory).iterdir()], ["main.jsonl"]
            )

    def test_output_created_between_check_and_publish_is_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            out.write_text("keep", encoding="utf-8")
            with self.assertRaises(tool.Stop):
                tool.publish(out, "{}", time.monotonic() + 60)
            self.assertEqual(out.read_text(encoding="utf-8"), "keep")
            self.assertEqual(
                sorted(p.name for p in Path(directory).iterdir()), ["out.json"]
            )

    def test_deadline_before_publish_leaves_no_output(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            with self.assertRaises(tool.Stop):
                tool.publish(out, "{}", time.monotonic() - 1)
            self.assertEqual(list(Path(directory).iterdir()), [])
            original = tool.WALL_LIMIT_SECONDS
            tool.WALL_LIMIT_SECONDS = -1
            try:
                with self.assertRaises(tool.Stop):
                    self._run(directory, out)
            finally:
                tool.WALL_LIMIT_SECONDS = original
            self.assertFalse(out.exists())

    def test_script_hash_mismatch_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            with self.assertRaises(tool.Stop):
                self._run(directory, out, script="0" * 64)
            self.assertFalse(out.exists())

    def test_output_records_the_script_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            self._run(directory, out)
            document = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(document["script"]["sha256"], SCRIPT_SHA)
            self.assertIn("Descriptive only", document["protocol"]["interpretation"])


class PublishOwnershipTest(unittest.TestCase):
    def _names(self, directory):
        return sorted(p.name for p in Path(directory).iterdir())

    def test_existing_partial_file_is_never_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            partial = Path(directory) / f"out.json.partial-{tool.os.getpid()}"
            partial.write_text("someone else", encoding="utf-8")
            with self.assertRaises(tool.Stop):
                tool.publish(out, "{}", time.monotonic() + 60)
            self.assertEqual(partial.read_text(encoding="utf-8"), "someone else")
            self.assertFalse(out.exists())

    def test_existing_partial_and_existing_output_are_both_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            out.write_text("keep", encoding="utf-8")
            partial = Path(directory) / f"out.json.partial-{tool.os.getpid()}"
            partial.write_text("other", encoding="utf-8")
            with self.assertRaises(tool.Stop):
                tool.publish(out, "{}", time.monotonic() + 60)
            self.assertEqual(out.read_text(encoding="utf-8"), "keep")
            self.assertEqual(partial.read_text(encoding="utf-8"), "other")

    def test_real_write_failure_removes_only_our_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            with self.assertRaises(tool.Stop):
                # a lone surrogate cannot be encoded as UTF-8: a genuine write failure
                tool.publish(out, "\ud800", time.monotonic() + 60)
            self.assertEqual(self._names(directory), [])

    def test_close_failure_removes_only_our_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            original = Path.open

            class FailingClose:
                def __init__(self, handle):
                    self._handle = handle

                def __enter__(self):
                    return self._handle

                def __exit__(self, *_):
                    self._handle.close()
                    raise OSError("close failed")

                def __getattr__(self, name):
                    return getattr(self._handle, name)

            def opened(path, *args, **kwargs):
                handle = original(path, *args, **kwargs)
                return FailingClose(handle) if ".partial-" in path.name else handle

            Path.open = opened
            try:
                with self.assertRaises(tool.Stop):
                    tool.publish(out, "{}", time.monotonic() + 60)
            finally:
                Path.open = original
            self.assertEqual(self._names(directory), [])

    def test_cleanup_failure_after_publish_is_a_stop_and_output_is_not_adoptable(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out.json"
            original = Path.unlink

            def failing(path, *args, **kwargs):
                if ".partial-" in path.name:
                    raise OSError("cannot unlink")
                return original(path, *args, **kwargs)

            Path.unlink = failing
            try:
                with self.assertRaises(tool.Stop) as caught:
                    tool.publish(out, "{}", time.monotonic() + 60)
            finally:
                Path.unlink = original
            self.assertIn("do not adopt", str(caught.exception))
            self.assertTrue(
                out.exists()
            )  # published; the non-zero exit marks it unusable


class CostTableTest(unittest.TestCase):
    def _arms(self, classical, wait, valid=(100, 100)):
        def kpis(required, blocks_valid):
            return {
                kpi: {
                    "status": "ESTABLISHED" if required else "NOT-ESTABLISHED: zero SD",
                    "blocks_valid": blocks_valid,
                    "blocks_total": 100,
                    "required_blocks": (
                        {str(d): required for d in tool.EFFECT_GRID[kpi]}
                        if required
                        else {}
                    ),
                }
                for kpi in tool.KPIS
            }

        return {
            "classical": {"kpis": kpis(classical, valid[0])},
            "wait": {"kpis": kpis(wait, valid[1])},
        }

    def test_one_side_not_established_keeps_the_other(self):
        table = tool.cost_table(self._arms(100, None))
        entry = table["D"]["1.0"]
        self.assertEqual(entry["comparisons"]["classical"]["hanchan_if_all_valid"], 500)
        self.assertIsNone(entry["comparisons"]["wait"]["required_valid_blocks"])
        self.assertIn("NOT-ESTABLISHED", entry["both_comparisons"]["note"])

    def test_both_valid_uses_the_max_times_nine(self):
        table = tool.cost_table(self._arms(100, 40))
        entry = table["D"]["1.0"]["both_comparisons"]
        self.assertEqual(entry["required_valid_blocks"], 100)
        self.assertEqual(entry["hanchan_if_all_valid"], 900)

    def test_valid_fraction_gives_a_separate_total_estimate(self):
        table = tool.cost_table(self._arms(100, 100, valid=(80, 50)))
        entry = table["tenpai_at_draw"]["0.5"]
        self.assertEqual(entry["comparisons"]["classical"]["hanchan_if_all_valid"], 500)
        self.assertEqual(
            entry["comparisons"]["classical"][
                "estimated_total_blocks_at_valid_fraction"
            ],
            125,
        )
        self.assertEqual(
            entry["comparisons"]["wait"]["estimated_total_blocks_at_valid_fraction"],
            200,
        )
        self.assertEqual(
            entry["both_comparisons"]["estimated_hanchan_at_valid_fraction"], 1800
        )
        self.assertEqual(entry["both_comparisons"]["hanchan_if_all_valid"], 900)

    def test_equal_values_give_exactly_zero_sd(self):
        deadline = time.monotonic() + 60
        values = [(i, 0.1 + 0.2) for i in range(7)]
        result = tool.summarize_kpi("D", values, 7, deadline, random.Random(1))
        self.assertEqual(result["sd"], 0.0)
        self.assertEqual(result["status"], "NOT-ESTABLISHED: zero SD")


class RunTest(unittest.TestCase):
    def test_end_to_end_and_determinism(self):
        with tempfile.TemporaryDirectory() as directory:
            path, digest = write(directory, dataset())
            outputs = []
            for name in ("a.json", "b.json"):
                out = Path(directory) / name
                summary = tool.run(path, digest, FIRST, 5, out, SCRIPT_SHA)
                outputs.append(json.loads(out.read_text(encoding="utf-8")))
            for document in outputs:
                document.pop("wall_seconds")
            self.assertEqual(outputs[0], outputs[1])
            document = outputs[0]
            self.assertEqual(document["source"]["records"], 45)
            self.assertEqual(document["source"]["sha256"], digest)
            self.assertEqual(set(document["comparisons"]), set(tool.COMPARISONS))
            alternating = (12.5, 0, 12.5, 0, 12.5)
            sd = math.sqrt(sum((v - 7.5) ** 2 for v in alternating) / 4)
            for arm in tool.COMPARISONS:
                kpis = document["comparisons"][arm]["kpis"]
                self.assertEqual(set(kpis), set(tool.KPIS))
                d = kpis["D"]
                self.assertAlmostEqual(d["mean"], 7.5)
                self.assertEqual(d["blocks_valid"], 5)
                self.assertEqual(d["status"], "ESTABLISHED")
                self.assertAlmostEqual(d["sd"], sd)
                self.assertEqual(
                    d["required_blocks"]["1.0"], tool.required_blocks(sd, 1.0)
                )
                zero = kpis["tenpai_at_draw"]["zero_denominator_blocks"]
                self.assertEqual(zero["either"], 0)
            entry = document["cost"]["D"]["1.0"]
            expected = max(
                arm["required_valid_blocks"] for arm in entry["comparisons"].values()
            )
            self.assertEqual(
                entry["both_comparisons"]["required_valid_blocks"], expected
            )
            self.assertEqual(
                entry["both_comparisons"]["hanchan_if_all_valid"], expected * 9
            )
            self.assertEqual(summary["source"]["blocks_per_comparison"], 5)

    def test_existing_output_stops_without_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            path, digest = write(directory, dataset())
            out = Path(directory) / "out.json"
            out.write_text("keep", encoding="utf-8")
            with self.assertRaises(tool.Stop):
                tool.run(path, digest, FIRST, 5, out, SCRIPT_SHA)
            self.assertEqual(out.read_text(encoding="utf-8"), "keep")

    def test_stop_leaves_no_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path, digest = write(directory, dataset()[:-1])
            out = Path(directory) / "out.json"
            with self.assertRaises(tool.Stop):
                tool.run(path, digest, FIRST, 5, out, SCRIPT_SHA)
            self.assertFalse(out.exists())
            path, _ = write(directory, dataset(), name="other.jsonl")
            with self.assertRaises(tool.Stop):
                tool.run(path, "0" * 64, FIRST, 5, out, SCRIPT_SHA)
            self.assertFalse(out.exists())

    def test_main_returns_nonzero_on_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            path, _ = write(directory, dataset())
            out = Path(directory) / "out.json"
            code = tool.main(
                [
                    "--input",
                    str(path),
                    "--expected-sha256",
                    "0" * 64,
                    "--expected-script-sha256",
                    SCRIPT_SHA,
                    "--first-seed",
                    str(FIRST),
                    "--seeds",
                    "5",
                    "--output",
                    str(out),
                ]
            )
            self.assertEqual(code, 2)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
