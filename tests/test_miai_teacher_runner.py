"""``scripts/run_miai_teacher_tests.py``：段階Aの試験を、飛ばさずに全部動かす入口。"""

import importlib
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lisjong_arena import single_round_artifact
from lisjong_arena.miai_teacher.rules import ENGINE_REVISION

REPOSITORY = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "run_miai_teacher_tests", REPOSITORY / "scripts" / "run_miai_teacher_tests.py"
)
runner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)

SANDBOX = "setUpClass (test_miai_teacher_sandbox.RealSandboxTest)"
OTHER = "test_miai_teacher_rules.KnownDifferenceTest.test_x"


class RunnerTest(unittest.TestCase):
    def test_only_the_systemd_tests_may_be_skipped_and_only_when_asked(self):
        skipped = [SANDBOX, OTHER]
        self.assertEqual(runner.refused_skips(skipped, without_systemd=False), skipped)
        self.assertEqual(runner.refused_skips(skipped, without_systemd=True), [OTHER])

    def test_the_exception_does_not_cover_similar_names(self):
        name = runner.NEEDS_SYSTEMD
        for test, allowed in (
            (f"setUpClass ({name})", True),
            (f"{name}.test_x", True),
            (f"{name}.test_x (case='1')", True),
            (f"setUpClass ({name}Extra)", False),
            (f"{name}Extra.test_x", False),
            (f"other_{name}.test_x", False),
            (f"setUpClass (other_{name})", False),
            (f"{OTHER} (case='{name}.test_x')", False),
        ):
            with self.subTest(test=test):
                refused = runner.refused_skips([test], without_systemd=True)
                self.assertEqual(refused, [] if allowed else [test])

    def test_the_exception_names_an_existing_test(self):
        """名前を変えると、CIの例外が効かなくなる。"""
        module, name = runner.NEEDS_SYSTEMD.split(".")
        self.assertTrue(hasattr(importlib.import_module(module), name))
        self.assertTrue((REPOSITORY / "tests" / f"{module}.py").match(runner.PATTERN))

    def _run(self, number: int, body: str, *arguments: str, engine=ENGINE_REVISION):
        """``body`` だけを入れたrepositoryで動かす。"""
        with tempfile.TemporaryDirectory() as directory:
            tests = Path(directory) / "tests"
            tests.mkdir()
            if body:
                file = tests / f"test_miai_teacher_example_{number}.py"
                file.write_text(f"import unittest\n{body}", encoding="utf-8")
            with (
                mock.patch.object(runner, "REPOSITORY", Path(directory)),
                mock.patch.object(
                    single_round_artifact, "_vcs_revision", return_value=engine
                ),
                mock.patch("sys.stderr"),
                mock.patch("sys.path", [*sys.path]),
            ):
                return runner.main(list(arguments))

    def test_the_result_follows_the_tests(self):
        case = "class T(unittest.TestCase):\n    def test_x(self):\n        {}\n"
        for number, (line, code) in enumerate(
            (("pass", 0), ("self.fail()", 1), ("self.skipTest('x')", 1))
        ):
            with self.subTest(line=line):
                body = case.format(line)
                self.assertEqual(self._run(number, body, "--without-systemd"), code)

    def test_nothing_runs_without_tests_or_with_another_engine(self):
        for number, body, engine, message in (
            (3, "", ENGINE_REVISION, "no test modules"),
            (4, "", None, "needs lisjong-engine"),
            (5, "X = 1\n", ENGINE_REVISION, "no tests in"),
            (6, "X = 1\n", "0" * 40, "needs lisjong-engine"),
        ):
            with (
                self.subTest(number=number),
                self.assertRaisesRegex(SystemExit, message),
            ):
                self._run(number, body, engine=engine)


if __name__ == "__main__":
    unittest.main()
