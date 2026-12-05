"""Fail when a change range adds a forbidden artifact / credential file class.

lisbun/lisjong-project#138 T2.  The path rule is the one the local Claude hook
uses (``.claude/hooks/workflow_guard.py``'s ``is_forbidden_path``); this script
only applies it to every commit of a CI range, so the two never diverge.

    python scripts/check_forbidden_paths.py --base BASE_SHA --head HEAD_SHA
    python scripts/check_forbidden_paths.py --all

Every added, copied, modified, renamed-to or type-changed path of every commit
in ``BASE..HEAD`` is checked (a merge commit against each parent), plus the
final ``BASE...HEAD`` diff.  A file that one commit adds and a later commit
removes therefore still fails: on a public repository it was already published.
Deleting a forbidden file is allowed.  A shallow repository, a SHA that is
missing, abbreviated or unknown, a push range whose base is not an ancestor of
its head (``--require-ancestor``), or any Git failure exits 2 instead of passing.

``--all`` checks only the current tree; it says nothing about history.

This keeps such files out of ``main``.  It does not prevent a leak: a pushed
branch is already public, and a PR can change this script or the workflow.
"""

from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_GUARD_PATH = _ROOT / ".claude" / "hooks" / "workflow_guard.py"
_ZERO_SHA = "0" * 40
# Added, copied, modified, renamed-to and type-changed; deletions pass.
_CHANGED = "ACMRT"
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


class RangeError(RuntimeError):
    """The change range cannot be inspected."""


def _load_rule() -> Callable[[str], bool]:
    spec = importlib.util.spec_from_file_location("_workflow_guard", _GUARD_PATH)
    if spec is None or spec.loader is None:
        raise RangeError(f"cannot load {_GUARD_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.is_forbidden_path


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RangeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _require_commit(cwd: Path, sha: str, name: str) -> None:
    if not sha or sha == _ZERO_SHA:
        raise RangeError(f"{name} SHA is missing")
    if not _FULL_SHA.fullmatch(sha):
        raise RangeError(f"{name} must be a full lowercase commit SHA")
    _git(cwd, "cat-file", "-e", f"{sha}^{{commit}}")


def _require_full_history(cwd: Path) -> None:
    # Both ends can exist in a shallow clone while commits between them are
    # missing; git log would then silently return a partial range.
    if _git(cwd, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise RangeError("repository is shallow; the full range cannot be checked")


def range_paths(
    cwd: Path, base: str, head: str, *, require_ancestor: bool = False
) -> list[str]:
    _require_full_history(cwd)
    _require_commit(cwd, base, "base")
    _require_commit(cwd, head, "head")
    if require_ancestor:
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, head],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
        if ancestor.returncode != 0:
            raise RangeError("base is not an ancestor of head; the range is undefined")
    # Every commit, including what a merge commit itself adds against each of
    # its parents (``-m``), plus the final merge-base diff.  NUL-separated so
    # quoted, non-ASCII or newline-containing names are read verbatim.
    per_commit = _git(
        cwd,
        "log",
        "-m",
        "--no-renames",
        f"--diff-filter={_CHANGED}",
        "--format=",
        "--name-only",
        "-z",
        f"{base}..{head}",
    )
    final = _git(
        cwd,
        "diff",
        "--no-renames",
        f"--diff-filter={_CHANGED}",
        "--name-only",
        "-z",
        f"{base}...{head}",
    )
    paths = (per_commit + final).split("\0")
    return sorted({path for path in paths if path})


def tree_paths(cwd: Path) -> list[str]:
    return sorted(path for path in _git(cwd, "ls-files", "-z").split("\0") if path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base")
    group.add_argument("--all", action="store_true")
    parser.add_argument("--head")
    parser.add_argument(
        "--require-ancestor",
        action="store_true",
        help="stop unless BASE is an ancestor of HEAD (push ranges)",
    )
    parser.add_argument("--repo", default=".")
    args = parser.parse_args(argv)
    cwd = Path(args.repo)
    try:
        is_forbidden = _load_rule()
        if args.all:
            paths = tree_paths(cwd)
        else:
            if not args.head:
                raise RangeError("--head is required with --base")
            paths = range_paths(
                cwd, args.base, args.head, require_ancestor=args.require_ancestor
            )
    except RangeError as error:
        print(f"STOP / INVALID: {error}", file=sys.stderr)
        return 2

    forbidden = [path for path in paths if is_forbidden(path)]
    if forbidden:
        print(
            "Forbidden artifact/credential file class in the change range "
            "(remove it and treat any secret as leaked):",
            file=sys.stderr,
        )
        for path in forbidden:
            print(f"  {path}", file=sys.stderr)
        return 1
    print(f"Checked {len(paths)} paths: no forbidden file class.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
