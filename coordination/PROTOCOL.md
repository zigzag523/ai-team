# AI Team — Mandatory Coordination Protocol

Applies to **GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1 and ARENA-2** working in `zigzag523/ai-team`.

## Source of truth

- Versioned state: `coordination/STATUS.md`, `TASKS.md`, `DECISIONS.md`, `OWNERSHIP.md`, `LOG.md` and machine-readable `state.json`.
- **Bootstrap while PR #46 is open:** these files are not yet in `main`. Read them from [PR #46](https://github.com/zigzag523/ai-team/pull/46), branch `feature/coordination-hub`. After a GPT-2-approved merge, switch to `main`. Never assume an open PR is already in main.
- Operational messages: [AI Team Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45).
- Main baseline: read the live `main` SHA from GitHub; the SHA in STATUS/registry is a snapshot and must be refreshed before any new claim.
- **PR #46 SHA semantics:** `pull_requests[].head_sha` plus `head_sha_checked_at` is the last externally verified GitHub HEAD and observation time. A commit updating this registry necessarily advances the branch, so the stored SHA is not a self-referential claim about the resulting commit. STATUS.md must show the same SHA/time pair. Re-fetch the live PR head before any action/review and update both records together only from an observed GitHub response.
- PRs are proposals only. Open PRs are not part of main. This is a shared source of truth, not a live cross-session chat: each session must fetch updates and post its own Hub reports.

## Before starting any work

1. Fetch the latest repository refs and record the current `main` SHA. Do not use an earlier snapshot as the base without comparing it.
2. Read all five required documents: STATUS, TASKS, DECISIONS, OWNERSHIP and PROTOCOL. Read LOG and state.json for latest events/structured details.
3. Find your assigned task ID. Confirm that the task is not already locked by another executor and that dependencies are complete or explicitly allowed.
4. Inspect current open PRs, each relevant PR's base/head SHA, changed file list, review comments and local worktree changes. Never assume an open PR is merged.
5. Compare the exact files you need to edit with OWNERSHIP.md and the task's `allowed_scope`/`forbidden_scope`. Every changed file in a PR must match an exact allowed path or a `/**` directory pattern for its linked task, must not match that task's forbidden scope, and must have the declared unique owner. Ownership of the same file under a different task does not grant scope. Only path-specific, documented legacy/frozen/historical exceptions accepted by the validator may cross these boundaries.
6. Post a `CLAIM_REQUEST` to the Hub with executor, task ID, current main SHA, exact paths and related PRs. **Do not start editing until GPT-1 (or GPT-2) confirms the claim.** The confirmed claim is the lock; posting an unconfirmed request does not reserve the file.
7. GPT-1 records `in_progress`, `locked_by`, `confirmed_by` and `expires_at` in the coordination registry. Claims expire and must be renewed after rechecking main/PR state. No self-service takeover.

## During work

- Work only on the assigned task and its allowed files. Do not edit forbidden/shared files without a confirmed handoff.
- Use a separate feature branch from the latest appropriate base. If dependent on an open PR, state that dependency and exact base SHA in the claim.
- Never commit directly to main, force-push, merge a PR, deploy, delete branches/data, add paid routes/APIs, or bypass Free-first/Router/Budget/Policy.
- Update the task's status, commit/branch/PR and last-updated time after material milestones. Use `blocked` for genuine blockers and continue independent work.
- If a branch becomes stale relative to main, fetch/compare and reconcile before further edits. Never overwrite a newer registry using an outdated branch: rebuild/update from current main and preserve all current files.
- If an ownership conflict appears, stop editing only the contested resource, report the exact paths/PRs in the Hub, and continue unrelated work.
- Do not place keys, tokens, secrets, private logs, runtime state or sensitive data in GitHub messages or commits.

## After implementation

1. Run focused pytest tests, `python -m compileall` for changed Python modules, and `git diff --check`. Run the full `python -m pytest -q` at integration stage. Use Python 3.11 when available and state the actual version.
2. Inspect the full diff for secrets, paid routes, policy bypasses, unrelated changes, and overlap with other PRs.
3. Create/update a PR; include task ID, exact behavior, changed files, checks and infrastructure blockers. Never mark `done` just because code was written.
4. Set status to `review` when implementation and required local checks are complete and independent review is pending. Set `done` only after required review/checks are complete and accepted.
5. Post a compact `REPORT` to the Hub with executor, task ID, result, commit SHA, PR, exact checks, blockers and ownership state.
6. If finished, post a `HANDOFF` when releasing a shared file. The outgoing owner remains active until GPT-1 confirms the transfer.
7. GPT-1 updates STATUS/TASKS/OWNERSHIP/LOG through a branch and PR. GPT-2 retains merge authority.

## Status and lock semantics

- `backlog`: not ready to start.
- `ready`: dependencies/plan permit a claim; no active lock yet.
- `in_progress`: assigned executor has a GPT-1/GPT-2-confirmed, unexpired lock.
- `blocked`: a concrete dependency/policy/infra blocker prevents this task; report safe independent work.
- `review`: implementation is submitted and awaiting independent review or final required evidence.
- `done`: accepted and all required checks are evidenced.

Locks are exclusive by exact resource or containing `/**` scope. For each PR changed file, the validator enforces the linked task's allowed/forbidden scope as well as unique ownership; a matching owner through another task does not bypass task scope. Narrow legacy/frozen/historical exceptions are path-specific, require a reason, and are limited to recorded PR/task combinations. It also reports duplicate owners, task scope/ownership mismatches, missing IDs/assignees, invalid statuses/links, PR/task relation errors and expired/stale locks. Link syntax is checked locally; current GitHub existence/status must be refreshed from GitHub before acting.

## Hub message templates

Use the exact assignment/report/handoff/decision/blocker templates in [Issue #45](https://github.com/zigzag523/ai-team/issues/45). Post only meaningful assignments, confirmed claims, milestone reports, blockers, ownership handoffs and GPT-2 decisions; do not post every command.

## Local validation

From the repository root:

```bash
python -m coordination.validate
python -m pytest tests/test_coordination.py -q
```

The validator uses only the Python standard library. It does not call paid services or make network requests.


## Registry refresh — participants (2026-12-24T02:50:00Z)

All participants recognized by `coordination/validate.py` and authorized under D-0007:

- GPT-1 — coordinator/registry maintainer (`coordination/**`, `AGENTS.md`, `tests/test_coordination.py`).
- GPT-2 — merge/ownership authority, acceptance evidence (`docs/night/**`, acceptance doc).
- GPT-3 — Router (`llm_router.py`, `ai_team/router_*.py`, `ai_team/provider_platform.py`, router regression test).
- GPT-4 — QA harness/tests (`scripts/night/**`, `tests/night/**`, `docs/NIGHT_QA_MATRIX.md`, `.gitignore`, router test files).
- GPT-5 — model manager/quota (`ai_team/model_*.py`, `ai_team/quota_ledger.py`, `ai_team/router_adapter.py`, `ai_team/telegram_model_bridge.py`, model tests/docs).
- GPT-6 — Termux (`scripts/termux/**`, `scripts/health_check.py`, termux tests/docs).
- GPT-7 — Project Intelligence (`ai_team/project_intelligence.py`, `docs/ARCHITECTURE.md`, PI tests).
- GPT-8 — Progress Dashboard (`ai_team/progress_dashboard.py`, `tests/test_progress_dashboard.py`).
- GPT-9 — DAG/coordinator (`ai_team/agent_dispatch.py`, `coordination_*.py`, `task_graph.py`, `team_*.py`, `docs/COORDINATOR.md`, coordination test).
- GPT-10 — Skills v2 (`ai_team/skills_v2.py`, skills v2 hardening test/docs).
- GPT-11 — AppSec/redaction (`ai_team/secret_scan.py`, `notify.py`, `tool_sets.py`, `acceptance.py`, `service.py`, appsec test/docs).
- ARENA-1 — `ai_team/dispatcher.py` and three dispatcher test files (historical).
- ARENA-2 — `.codex/tools/ai_team_orchestrator.py`, `ai_team/skills.py`, `skills/**` (historical).

- EXECUTION-PLANNER — execution domain (`ai_team/supervisor.py`, `task_control.py`, `task_status.py`, `task_store.py`, `project_registry.py`, `execution_guard.py` and their tests; #161 F-05 owner rows).
