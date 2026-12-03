import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "seed-registry.yml"


class SeedRegistryWorkflowTest(unittest.TestCase):
    def test_live_authority_is_serialized_and_never_force_pushed(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("contents: write", text)
        self.assertIn("group: arena-seed-registry-authority", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("REGISTRY_BRANCH: seed-registry", text)
        self.assertIn(
            'git push origin "HEAD:refs/heads/${REGISTRY_BRANCH}"',
            text,
        )
        self.assertNotIn("--force", text)

    def test_runtime_dependencies_are_installed_before_registry_cli(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        install = "python -m pip install --disable-pip-version-check -e ."
        first_registry_call = "python -m lisjong_arena.seed_registry"
        self.assertIn(install, text)
        self.assertIn(first_registry_call, text)
        self.assertLess(text.index(install), text.index(first_registry_call))

    def test_reservation_requires_reviewed_main_revision_and_current_authority(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(
            'git merge-base --is-ancestor "${ARENA_REVISION}" origin/main',
            text,
        )
        self.assertIn(
            'git fetch --no-tags origin "+refs/heads/${REGISTRY_BRANCH}:refs/remotes/origin/${REGISTRY_BRANCH}"',
            text,
        )
        self.assertIn(
            'python -m lisjong_arena.seed_registry --ledger "${live_ledger}" validate-ledger',
            text,
        )
        self.assertIn("validate-bootstrap", text)
        self.assertIn(
            'python -m lisjong_arena.seed_registry --ledger "${live_ledger}" validate-branch',
            text,
        )
        self.assertIn('--base-ledger "${bootstrap_ledger}"', text)

    def test_only_the_main_workflow_definition_runs(self):
        # lisbun/lisjong-project#138 T1: workflow_dispatch runs the definition
        # of the dispatched ref, so the job refuses any ref other than main
        # before it checks out code or touches the authority.
        text = _WORKFLOW.read_text(encoding="utf-8")
        guard = text.index("Require the workflow definition from main")
        self.assertLess(guard, text.index("Check out current Arena main"))
        self.assertIn('"${GITHUB_REF}" != "refs/heads/main"', text)
        self.assertIn('"${GITHUB_WORKFLOW_REF}" != *"@refs/heads/main"', text)

    def test_every_authority_commit_is_verified_as_an_append_only_step(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        history = text.index('registry_commits="$(git rev-list --reverse --topo-order')
        self.assertLess(history, text.index("Apply registry operation"))
        self.assertIn('"origin/main..origin/${REGISTRY_BRANCH}"', text)
        self.assertIn("is not a single-parent commit", text)
        self.assertIn("changes files other than the ledger", text)
        self.assertIn(
            'python -m lisjong_arena.seed_registry --ledger "${current}" validate-branch',
            text,
        )
        self.assertIn('--base-ledger "${previous}"', text)
        self.assertIn("added-revisions", text)
        self.assertIn(
            'git merge-base --is-ancestor "${revision}" origin/main',
            text,
        )

    def test_mutation_is_checked_against_the_state_this_run_loaded(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        snapshot = 'cp "${live_ledger}" "${RUNNER_TEMP}/seed-ledger-before.json"'
        check = '--base-ledger "${RUNNER_TEMP}/seed-ledger-before.json"'
        self.assertIn(snapshot, text)
        self.assertIn(check, text)
        self.assertLess(text.index(snapshot), text.index(check))
        self.assertLess(text.index(check), text.index("Publish live authority state"))

    def test_workflow_exposes_read_and_mutating_operations(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        for operation in (
            "validate",
            "list",
            "show",
            "check",
            "reserve",
            "commit",
            "retire",
        ):
            with self.subTest(operation=operation):
                self.assertIn(f"          - {operation}\n", text)


if __name__ == "__main__":
    unittest.main()
