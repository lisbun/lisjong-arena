"""Assign every test module to exactly one CI shard (#602).

Modules are balanced by measured seconds (``.github/ci-test-module-seconds.json``)
with a deterministic greedy rule: heaviest first (ties by path), each to the
currently lightest shard (ties by lowest index). A module missing from the table
weighs ``default_seconds``, so a new module never needs a table edit to run.

Prints the selected test files of one shard, one per line, sorted by path.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
WEIGHTS = REPOSITORY / ".github" / "ci-test-module-seconds.json"


class ShardError(ValueError):
    pass


def test_files(tests_dir: Path) -> list[str]:
    files = sorted(
        path.relative_to(tests_dir.parent).as_posix()
        for path in tests_dir.rglob("test*.py")
        if path.is_file()
    )
    if not files:
        raise ShardError(f"no test modules under {tests_dir}")
    seen: dict[str, str] = {}
    for file in files:
        name = Path(file).name
        if name in seen:
            raise ShardError(
                f"duplicate test filename cannot be selected safely: {seen[name]} and {file}"
            )
        seen[name] = file
    return files


def load_weights(path: Path, files: list[str]) -> tuple[dict[str, float], float]:
    document = json.loads(path.read_text(encoding="utf-8"))
    default = document["default_seconds"]
    seconds = document["seconds"]
    if not isinstance(default, (int, float)) or default <= 0:
        raise ShardError("default_seconds must be a positive number")
    names = {Path(file).name for file in files}
    stale = sorted(set(seconds) - names)
    if stale:
        raise ShardError(
            f"weights for test modules that do not exist (remove them from {path.name}): {stale}"
        )
    for name, value in seconds.items():
        if not isinstance(value, (int, float)) or value <= 0:
            raise ShardError(f"weight of {name} must be a positive number")
    return dict(seconds), float(default)


def assign(
    files: list[str], seconds: dict[str, float], default: float, count: int
) -> list[list[str]]:
    if count < 1:
        raise ShardError("shard count must be at least 1")
    loads = [0.0] * count
    shards: list[list[str]] = [[] for _ in range(count)]
    ordered = sorted(
        files, key=lambda file: (-seconds.get(Path(file).name, default), file)
    )
    for file in ordered:
        target = min(range(count), key=lambda index: (loads[index], index))
        shards[target].append(file)
        loads[target] += seconds.get(Path(file).name, default)
    return [sorted(shard) for shard in shards]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--tests", type=Path, default=REPOSITORY / "tests")
    parser.add_argument("--weights", type=Path, default=WEIGHTS)
    arguments = parser.parse_args(argv)
    try:
        files = test_files(arguments.tests)
        seconds, default = load_weights(arguments.weights, files)
        shards = assign(files, seconds, default, arguments.count)
        if not 0 <= arguments.shard < arguments.count:
            raise ShardError(f"shard must be in 0..{arguments.count - 1}")
    except ShardError as error:
        print(error, file=sys.stderr)
        return 1
    selected = shards[arguments.shard]
    if not selected:
        print(f"shard {arguments.shard} has no test modules", file=sys.stderr)
        return 1
    load = sum(seconds.get(Path(file).name, default) for file in selected)
    print(
        f"shard {arguments.shard}/{arguments.count}: {len(selected)} of {len(files)} modules, "
        f"{load:.0f} weighted seconds",
        file=sys.stderr,
    )
    for file in selected:
        print(file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
