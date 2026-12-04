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
        self.assertLess(guard, text.index("Check out the dispatched Arena main commit"))
        self.assertIn('"${GITHUB_WORKFLOW_SHA}" != "${GITHUB_SHA}"', text)
        self.assertIn('"${GITHUB_REF}" != "refs/heads/main"', text)
        self.assertIn('"${GITHUB_WORKFLOW_REF}" != *"@refs/heads/main"', text)

    def test_every_authority_commit_is_verified_as_an_append_only_step(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        history = text.index('registry_commits="$(git rev-list --reverse --topo-order')
        self.assertLess(history, text.index("Apply registry operation"))
        self.assertIn('"${AUTHORITY_CHECKPOINT}..${authority_commit}"', text)
        self.assertIn("is not a single-parent commit", text)
        self.assertIn("changes files other than the ledger", text)
        self.assertIn(
            'python -m lisjong_arena.seed_registry --ledger "${current}" validate-step',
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

    def test_history_starts_at_a_trusted_checkpoint_without_bootstrap_fallback(self):
        # lisbun/lisjong-project#138 T1: the established authority never falls
        # back to the main bootstrap, and must contain the reviewed checkpoint.
        text = _WORKFLOW.read_text(encoding="utf-8")
        self.assertRegex(text, r"AUTHORITY_CHECKPOINT: [0-9a-f]{40}\n")
        self.assertIn(
            'git merge-base --is-ancestor "${AUTHORITY_CHECKPOINT}" "${authority_commit}"',
            text,
        )
        self.assertIn("cannot fetch the established authority branch", text)
        self.assertNotIn("BOOTSTRAP_FROM_MAIN", text)
        self.assertNotIn("git ls-remote", text)
        self.assertNotIn('git switch -C "${REGISTRY_BRANCH}" main', text)

    def test_only_the_publish_job_can_write(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        top = text[: text.index("\njobs:\n")]
        registry = text[text.index("  registry:\n") : text.index("  publish:\n")]
        publish = text[text.index("  publish:\n") :]
        self.assertIn("permissions:\n  contents: read\n", top)
        self.assertNotIn("contents: write", top + registry)
        self.assertIn("contents: write", publish)
        self.assertIn("if: needs.registry.outputs.changed == 'true'", publish)
        self.assertIn("git push", publish)
        self.assertNotIn("git push", registry)

    def test_publish_rechecks_the_verified_authority_before_pushing(self):
        text = _WORKFLOW.read_text(encoding="utf-8")
        publish = text[text.index("  publish:\n") :]
        moved = publish.index("the authority moved after it was verified")
        step = publish.index(
            'python -m lisjong_arena.seed_registry --ledger "${proposed}" validate-step'
        )
        merged = publish.index("the proposed allocation is not bound to Arena main")
        push = publish.index('git push origin "HEAD:refs/heads/${REGISTRY_BRANCH}"')
        self.assertLess(moved, step)
        self.assertLess(step, merged)
        self.assertLess(merged, push)
        self.assertIn(
            'git switch -C "${REGISTRY_BRANCH}" "${EXPECTED_AUTHORITY}"', publish
        )

    def test_both_jobs_are_pinned_to_the_dispatched_main_commit(self):
        # lisbun/lisjong-project#138 T1: verification and publication use the
        # same main revision; if main moves, no job writes.
        text = _WORKFLOW.read_text(encoding="utf-8")
        registry = text[text.index("  registry:\n") : text.index("  publish:\n")]
        publish = text[text.index("  publish:\n") :]
        for job in (registry, publish):
            with self.subTest(job=job[:12]):
                self.assertIn("ref: ${{ github.sha }}", job)
                self.assertNotIn("ref: main", job)
                self.assertIn("Arena main moved after this run was dispatched", job)
                self.assertLess(
                    job.index("Pin Arena main to the dispatched commit"),
                    job.index("Install Arena runtime dependencies"),
                )
        self.assertIn("main_sha: ${{ github.sha }}", registry)
        self.assertIn("EXPECTED_MAIN: ${{ needs.registry.outputs.main_sha }}", publish)
        self.assertLess(
            publish.index('"${EXPECTED_MAIN}" != "${GITHUB_SHA}"'),
            publish.index("git push"),
        )
        self.assertLess(
            publish.index(
                'validate-branch \\\n            --base-ledger "${LEDGER_PATH}"'
            ),
            publish.index("git push"),
        )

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
