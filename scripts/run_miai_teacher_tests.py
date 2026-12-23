"""Run every stage A test (#654) in its own environment and refuse to skip any.

Stage A needs a newer lisjong-engine than the project pin, so the usual test
shards skip the tests that play with its rules. This runner is the place where
they must run: it checks the installed engine revision first, and it fails if a
module has no test or if anything is skipped.

``--without-systemd`` allows one exception, for CI: ``RealSandboxTest`` needs a
systemd user manager. On the machine that will run the real bot, leave it out.
"""

from __future__ import annotations

import argparse
import re
import sys
import unittest
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
PATTERN = "test_miai_teacher_*.py"
NEEDS_SYSTEMD = "test_miai_teacher_sandbox.RealSandboxTest"
_CLASS = re.escape(NEEDS_SYSTEMD)
_ALLOWED = re.compile(rf"setUpClass \({_CLASS}\)|{_CLASS}\..+")
"""The whole class, or a test in it. A similar name does not match."""


def refused_skips(skipped: list[str], *, without_systemd: bool) -> list[str]:
    """The skipped test ids that make the run fail."""
    return [
        name for name in skipped if not (without_systemd and _ALLOWED.fullmatch(name))
    ]


def load(tests: Path) -> unittest.TestSuite:
    suite = unittest.TestSuite()
    files = sorted(tests.glob(PATTERN))
    if not files:
        raise SystemExit(f"no test modules match {PATTERN}")
    for file in files:
        found = unittest.TestLoader().discover(str(tests), pattern=file.name)
        if found.countTestCases() == 0:
            raise SystemExit(f"no tests in {file.name}")
        suite.addTests(found)
    return suite


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--without-systemd", action="store_true")
    arguments = parser.parse_args(argv)

    from lisjong_arena.miai_teacher.rules import ENGINE_REVISION
    from lisjong_arena.single_round_artifact import _vcs_revision

    installed = _vcs_revision("lisjong-engine")
    if installed != ENGINE_REVISION:
        raise SystemExit(f"stage A needs lisjong-engine {ENGINE_REVISION}: {installed}")
    result = unittest.TextTestRunner(verbosity=2, durations=10).run(
        load(REPOSITORY / "tests")
    )
    refused = refused_skips(
        [test.id() for test, _ in result.skipped],
        without_systemd=arguments.without_systemd,
    )
    for name in refused:
        print(f"skipped, which is not allowed here: {name}", file=sys.stderr)
    return 0 if result.wasSuccessful() and not refused else 1


if __name__ == "__main__":
    raise SystemExit(main())
