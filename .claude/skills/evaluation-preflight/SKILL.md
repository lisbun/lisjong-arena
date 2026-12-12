---
name: evaluation-preflight
description: Validate an Arena evaluation protocol before any costly or result-producing run.
argument-hint: "[issue-number-or-protocol]"
disable-model-invocation: true
---

Perform a read-only preflight for Arena evaluation $0. Do not start the evaluation.

Use AGENTS.md and the governing Issue/protocol. For Policy strength or change-effect games, verify #439 same-run round records and the full development-input recovery check. For applicable artifact changes check C1 evidence. Verify independent populations, budget, STOP conditions and authorization separately. A PASS grants no execution rights.

Check as applicable:
- execution target and required merged revision
- clean-worktree requirement
- candidate and baseline identity
- seed set, game count, duplicate layout, and worker constraints
- artifact/output location and overwrite policy
- pre-execution lock or receipt requirements
- one-shot, rerun, or result-publication restrictions
- dependency/pin identity
- estimated runtime/cost when the protocol makes it decision-relevant

Treat application/protocol-level validation as authoritative. Claude Hooks are only operator-error guards and must not be treated as the research-integrity boundary.

Report `PASS`, `BLOCKED`, or `NOT APPLICABLE` for each relevant item with evidence, gaps and the next authorized step. Do not execute the result-producing command.
