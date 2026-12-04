"""lisbun/lisjong-project#138 T2: the CI forbidden-path range check."""

from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_forbidden_paths.py"
SPEC = importlib.util.spec_from_file_location("check_forbidden_paths", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class ForbiddenPathRangeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "test")
        _git(self.repo, "config", "user.email", "test@example.invalid")
        self.base = self.commit({"README.md": "base\n"}, "base")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def commit(self, files: dict[str, str | None], message: str) -> str:
        for name, content in files.items():
            path = self.repo / name
            if content is None:
                _git(self.repo, "rm", "-q", name)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            _git(self.repo, "add", name)
        _git(self.repo, "commit", "-q", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def run_check(self, *args: str) -> tuple[int, str]:
        err = StringIO()
        if "--repo" not in args:
            args = (*args, "--repo", str(self.repo))
        with redirect_stdout(StringIO()), redirect_stderr(err):
            status = check.main(list(args))
        return status, err.getvalue()

    def run_range(self, head: str) -> tuple[int, str]:
        return self.run_check("--base", self.base, "--head", head)

    def test_ordinary_change_and_env_example_pass(self) -> None:
        head = self.commit({"src/a.py": "x = 1\n", ".env.example": "KEY=\n"}, "ok")
        self.assertEqual(self.run_range(head)[0], 0)

    def test_added_weight_and_env_fail(self) -> None:
        head = self.commit({"model.pt": "w", "conf/.env": "KEY=1\n"}, "bad")
        status, err = self.run_range(head)
        self.assertEqual(status, 1)
        self.assertIn("model.pt", err)
        self.assertIn("conf/.env", err)

    def test_rename_to_a_forbidden_class_fails(self) -> None:
        self.commit({"key.txt": "k"}, "plain")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "mv", "key.txt", "key.pem")
        _git(self.repo, "commit", "-q", "-m", "rename")
        status, err = self.run_range(_git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(status, 1)
        self.assertIn("key.pem", err)

    def test_file_added_then_removed_within_the_range_fails(self) -> None:
        self.commit({"a.ckpt": "w"}, "add")
        head = self.commit({"a.ckpt": None}, "remove")
        status, err = self.run_range(head)
        self.assertEqual(status, 1)
        self.assertIn("a.ckpt", err)

    def test_deleting_an_existing_forbidden_file_passes(self) -> None:
        self.base = self.commit({"old.onnx": "w"}, "legacy")
        head = self.commit({"old.onnx": None}, "cleanup")
        self.assertEqual(self.run_range(head)[0], 0)

    def test_file_added_by_the_merge_commit_itself_fails(self) -> None:
        _git(self.repo, "switch", "-q", "-c", "side")
        self.commit({"side.txt": "s"}, "side")
        _git(self.repo, "switch", "-q", "main")
        self.commit({"main.txt": "m"}, "main")
        _git(self.repo, "merge", "-q", "--no-ff", "--no-commit", "side")
        (self.repo / "evil.safetensors").write_text("w", encoding="utf-8")
        _git(self.repo, "add", "evil.safetensors")
        _git(self.repo, "commit", "-q", "-m", "merge")
        _git(self.repo, "rm", "-q", "evil.safetensors")
        _git(self.repo, "commit", "-q", "-m", "hide")
        status, err = self.run_range(_git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(status, 1)
        self.assertIn("evil.safetensors", err)

    def test_unusual_path_names_are_read_verbatim(self) -> None:
        names = ["モデル.pt", "dir with space/x.key", 'q"uote.pem', "new\nline.p12"]
        head = self.commit(dict.fromkeys(names, "w"), "odd")
        status, err = self.run_range(head)
        self.assertEqual(status, 1)
        for name in names:
            with self.subTest(name=name):
                self.assertIn(name, err)

    def test_type_change_of_a_forbidden_path_fails(self) -> None:
        self.base = self.commit({"cfg.pem": "k", "target.txt": "t"}, "legacy")
        (self.repo / "cfg.pem").unlink()
        (self.repo / "cfg.pem").symlink_to("target.txt")
        _git(self.repo, "add", "cfg.pem")
        _git(self.repo, "commit", "-q", "-m", "typechange")
        status, err = self.run_range(_git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(status, 1)
        self.assertIn("cfg.pem", err)

    def test_unknown_or_missing_base_fails_closed(self) -> None:
        head = self.commit({"src/a.py": "x = 1\n"}, "ok")
        self.assertEqual(self.run_check("--base", "f" * 40, "--head", head)[0], 2)
        self.assertEqual(self.run_check("--base", "0" * 40, "--head", head)[0], 2)
        self.assertEqual(self.run_check("--base", self.base)[0], 2)

    def test_abbreviated_sha_fails_closed(self) -> None:
        head = self.commit({"src/a.py": "x = 1\n"}, "ok")
        self.assertEqual(self.run_check("--base", self.base[:12], "--head", head)[0], 2)

    def test_shallow_clone_fails_closed_even_when_both_ends_exist(self) -> None:
        self.commit({"middle.pt": "w"}, "middle")
        self.commit({"middle.pt": None}, "remove")
        head = self.commit({"src/a.py": "x = 1\n"}, "tip")
        clone = Path(self._tmp.name) / "shallow"
        _git(
            self.repo,
            "clone",
            "-q",
            "--depth",
            "1",
            f"file://{self.repo}",
            str(clone),
        )
        _git(clone, "fetch", "-q", "--depth", "1", "origin", self.base)
        self.assertEqual(_git(clone, "rev-parse", "--is-shallow-repository"), "true")
        _git(clone, "cat-file", "-e", f"{self.base}^{{commit}}")
        _git(clone, "cat-file", "-e", f"{head}^{{commit}}")
        status, err = self.run_check(
            "--base", self.base, "--head", head, "--repo", str(clone)
        )
        self.assertEqual(status, 2)
        self.assertIn("shallow", err)

    def test_push_range_with_a_non_ancestor_base_fails_closed(self) -> None:
        _git(self.repo, "switch", "-q", "-c", "old")
        old = self.commit({"old.txt": "o"}, "old")
        _git(self.repo, "switch", "-q", "main")
        head = self.commit({"src/a.py": "x = 1\n"}, "rewritten")
        args = ("--base", old, "--head", head)
        self.assertEqual(self.run_check(*args, "--require-ancestor")[0], 2)
        self.assertEqual(self.run_check(*args)[0], 0)

    def test_whole_tree_mode(self) -> None:
        self.assertEqual(self.run_check("--all")[0], 0)
        self.commit({"id_rsa": "k"}, "bad")
        self.assertEqual(self.run_check("--all")[0], 1)

    def test_rule_is_the_hook_rule(self) -> None:
        guard_spec = importlib.util.spec_from_file_location(
            "guard", ROOT / ".claude" / "hooks" / "workflow_guard.py"
        )
        assert guard_spec is not None and guard_spec.loader is not None
        guard = importlib.util.module_from_spec(guard_spec)
        guard_spec.loader.exec_module(guard)
        rule = check._load_rule()
        for path in ("a.pt", ".env", ".env.example", "README.md", "x/id_rsa"):
            with self.subTest(path=path):
                self.assertEqual(rule(path), guard.is_forbidden_path(path))


class CiWiringTest(unittest.TestCase):
    def test_static_checks_runs_the_range_check_with_full_history(self) -> None:
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        job = text[text.index("  static-checks:") : text.index("  native-wheel:")]
        self.assertIn("fetch-depth: 0", job)
        self.assertIn("python scripts/check_forbidden_paths.py", job)
        self.assertIn("github.event.pull_request.base.sha", job)
        self.assertIn("github.event.before", job)
        self.assertIn("--require-ancestor", job)


if __name__ == "__main__":
    unittest.main()
