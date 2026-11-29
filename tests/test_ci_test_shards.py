import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "ci_test_shards", REPOSITORY / "scripts" / "ci_test_shards.py"
)
shards = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(shards)


class RepositoryAssignmentTest(unittest.TestCase):
    """The committed table and the CI shard count (5) cover every module exactly once."""

    def test_every_module_is_in_exactly_one_shard(self):
        files = shards.test_files(REPOSITORY / "tests")
        seconds, default = shards.load_weights(shards.WEIGHTS, files)
        assigned = shards.assign(files, seconds, default, 5)
        flat = [file for shard in assigned for file in shard]
        self.assertEqual(sorted(flat), files)
        self.assertEqual(len(flat), len(set(flat)))
        self.assertTrue(all(assigned))

    def test_cli_output_matches_the_assignment(self):
        files = shards.test_files(REPOSITORY / "tests")
        selected = []
        for index in range(5):
            out = io.StringIO()
            with (
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(
                    shards.main(["--shard", str(index), "--count", "5"]), 0
                )
            selected.extend(out.getvalue().split())
        self.assertEqual(sorted(selected), files)


class AssignmentRuleTest(unittest.TestCase):
    def test_heaviest_first_to_the_lightest_shard(self):
        files = [f"tests/test_{name}.py" for name in "abcde"]
        seconds = {"test_a.py": 10, "test_b.py": 6, "test_c.py": 5}
        self.assertEqual(
            shards.assign(files, seconds, 1, 2),
            # a(10)->0, b(6)->1, c(5)->1 (11), d(1)->0 (11), e(1)->0 (tie: lowest index)
            [
                ["tests/test_a.py", "tests/test_d.py", "tests/test_e.py"],
                ["tests/test_b.py", "tests/test_c.py"],
            ],
        )

    def test_assignment_is_deterministic_and_order_independent(self):
        files = [f"tests/test_{index:03}.py" for index in range(40)]
        first = shards.assign(files, {}, 1, 3)
        self.assertEqual(first, shards.assign(list(reversed(files)), {}, 1, 3))


class FailClosedTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        (self.root / "tests" / "sub").mkdir(parents=True)
        (self.root / "tests" / "test_a.py").write_text("")
        self.weights = self.root / "weights.json"

    def run_main(self, document, shard=0, count=2):
        self.weights.write_text(json.dumps(document))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = shards.main(
                [
                    "--shard",
                    str(shard),
                    "--count",
                    str(count),
                    "--tests",
                    str(self.root / "tests"),
                    "--weights",
                    str(self.weights),
                ]
            )
        return code, err.getvalue()

    def test_duplicate_basename_fails(self):
        (self.root / "tests" / "sub" / "test_a.py").write_text("")
        code, err = self.run_main({"default_seconds": 1, "seconds": {}})
        self.assertEqual(code, 1)
        self.assertIn("duplicate", err)

    def test_stale_weight_fails(self):
        code, err = self.run_main(
            {"default_seconds": 1, "seconds": {"test_gone.py": 3}}
        )
        self.assertEqual(code, 1)
        self.assertIn("test_gone.py", err)

    def test_empty_shard_fails(self):
        code, err = self.run_main({"default_seconds": 1, "seconds": {}}, shard=1)
        self.assertEqual(code, 1)
        self.assertIn("no test modules", err)

    def test_shard_out_of_range_fails(self):
        code, _ = self.run_main({"default_seconds": 1, "seconds": {}}, shard=2)
        self.assertEqual(code, 1)

    def test_non_positive_weight_fails(self):
        code, _ = self.run_main({"default_seconds": 1, "seconds": {"test_a.py": 0}})
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
