# AI Team — Current Status

**Snapshot updated:** 2026-12-22T03:35:00Z (UTC)
**Repository:** [zigzag523/ai-team](https://github.com/zigzag523/ai-team)
**Current main:** [`9487f082a985894e6ca5d4a548ecb81f657e64c5`](https://github.com/zigzag523/ai-team/commit/9487f082a985894e6ca5d4a548ecb81f657e64c5)
**Coordination Hub:** [Issue #45](https://github.com/zigzag523/ai-team/issues/45)

> This snapshot distinguishes the merged main branch from open pull requests. An open PR is not part of main until it is merged.

## Coordination bootstrap

The coordination documents in this PR are not yet in `main`. Until PR #46 is merged by an explicit GPT-2 decision, participants must read them from [the coordination branch](https://github.com/zigzag523/ai-team/tree/feature/coordination-hub) and use [Hub Issue #45](https://github.com/zigzag523/ai-team/issues/45) for assignments, claims, reports and handoffs. Do not assume the files exist on main yet.

## Main baseline

The current `main` ref was fetched from GitHub and points to `9487f082a985894e6ca5d4a548ecb81f657e64c5`. The repository tree on this SHA did not contain a `coordination/` directory before this change.

## PR #46 SHA snapshot rule

The stored PR #46 SHA is a **last-verified snapshot**, not a self-referential claim about the commit that writes this snapshot. GitHub reported branch HEAD `ca6ba55166ccb9ce50f78ef5c8982032051869cd` at `2026-12-21T17:17:03Z` (UTC). The coordination update itself advances the branch; therefore this SHA/time pair intentionally records the last externally observed HEAD immediately before this update. Always fetch the live PR head before a new action or review; update `state.json` and this row together on the next refresh.

## Merged baseline

- **PR #37** — merged. Integrated AUTONOMY 3.0 Supervisor/Dispatcher, Telegram Supervisor UI and Router reliability changes. Merge commit: `14084fc962f162ef47014b75949553f475543003`.
- **PR #38** — merged. Added Termux setup/startup and further recovery/readiness changes. Merge commit: `4d97b894c4c37ef7031fcc014b9fc2d07c9061cf`.

These changes are already represented in main; A-01–A-06 must be checked against them before any new patch is proposed. A merge does not prove physical Android reboot, live provider API, or Telegram integration tests were performed.

## Open pull requests — not in main

| PR | State | Branch / HEAD | Base | Current disposition |
|---|---|---|---|---|
| [#25](https://github.com/zigzag523/ai-team/pull/25) | open | `fix/provider-transport-billing-safety` / `24324e5e7568` | `integration/validate-pr23-pr24` | Provider Platform hardening; diverged from main, 147 commits behind. Carry forward only missing behavior. |
| [#26](https://github.com/zigzag523/ai-team/pull/26) | open | `fix/router-policy-budget-safety` / `7b8eed8c5c48` | `integration/validate-pr23-pr24` | Router policy/budget/cooldown; diverged from main, 147 commits behind. Do not merge/cherry-pick wholesale. |
| [#42](https://github.com/zigzag523/ai-team/pull/42) | open | `arena/e92cdc42-ai-team` / `8227fa8fb7b6` | `main` | Arena-1 submitted for review; Orchestrator released to Arena-2 only for SKILLS-TESTER-001. Arena-1 retains Dispatcher and three PR #42 test files. |
| [#43](https://github.com/zigzag523/ai-team/pull/43) | open | `arena/f0f0314a-ai-team` / `8ab01c5132d9` | `main` | Arena-2 Skills submitted for review; role allow-list is implemented in `8ab01c5`; existing Orchestrator hunk stays frozen. |
| [#44](https://github.com/zigzag523/ai-team/pull/44) | open | `gpt1/provider-billing-race-regression` / `88688e514b25` | `main` | GPT-1 isolated provider billing race test; py_compile passed, full pytest not locally run. |
| [#46](https://github.com/zigzag523/ai-team/pull/46) | open | `feature/coordination-hub` / last-verified `ca6ba55166ccb9ce50f78ef5c8982032051869cd` at `2026-12-21T17:17:03Z` (pre-snapshot commit) | `main` | Coordination docs, state registry, scoped PR-file validator and regressions; awaiting independent GPT-2 review. SHA is timestamped last-verified state, not resulting branch HEAD. |

## Implemented / known-good baseline

- AUTONOMY 3.0, Supervisor/Dispatcher and Telegram Supervisor integration are included through merged #37/#38.
- Termux one-command setup and offline validation tooling were introduced in #38; actual Android reboot and live integration validation remain separate physical checks.
- Current main has role validation in Router configuration: `ModelRouter.generate` checks `role in ROLES`, and config loading validates `paid_roles`. RTR-03 is currently treated as verified/no defect reproduced, not an open implementation defect.
- PR #43 already has a real Skills role allow-list `planner/coder/reviewer/tester`, with regression tests rejecting `admin` and `system`; do not duplicate it.

## Current stage and blockers

- **Coordination-system implementation:** PR #46 is open and awaits independent GPT-2 review. Hub Issue #45 is live; the task registry and file-scope validator are maintained on this branch.
- **PR #42 / RECOVERY-042:** Arena-1 has submitted its completed work for review. GPT-2 accepted the Orchestrator handoff. Arena-1 retains `ai_team/dispatcher.py` and `tests/test_ai_team_orchestrator.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py`.
- **PR #43 / SKILLS-043:** Arena-2's Skills implementation is in review. The explicit `planner/coder/reviewer/tester` allow-list is already implemented in commit `8ab01c5132d98630a30819da6728242cc9658217`. Its pre-existing Orchestrator hunk remains frozen.
- **SKILLS-TESTER-001:** Ready for a new confirmed Arena-2 claim. The post-handoff Orchestrator edit scope is restricted to this task and `tests/test_skills.py`; no active lock is assumed.
- Router work is queued: confirmed RTR-02, RTR-05 and RTR-07. GPT-4 owns corresponding tests. RTR-03 is verification-only unless a bypass is reproduced.
- GPT-6 must first compare A-01–A-06 with merged #37/#38, then fix only demonstrated gaps.
- GPT-5 starts the Agent Result Contract vertical slice in new files; Orchestrator integration requires a separate explicit handoff.
- GitHub Actions on this repository has produced runs/jobs that fail before execution due account billing/spending-limit annotations. Treat this as an infrastructure blocker, not a code-test result. Repository-local checks for this PR were not run in the current session because no checkout is mounted.

## Next priorities

- Stage 1: independently review PR #42 and #43; Arena-2 may begin SKILLS-TESTER-001 only after a fresh confirmed claim/lock.
- Stage 2: implement Router RTR-02/RTR-05/RTR-07 with GPT-4 regression coverage; carry over only missing pieces of #25/#26.
- Stage 3: Termux A-01–A-06 and Agent Result Contract.
- Stage 4: integrate compatible PRs, run the full local suite, verify user scenarios and provide GPT-2 a merge decision package.

See [TASKS.md](TASKS.md), [OWNERSHIP.md](OWNERSHIP.md), [DECISIONS.md](DECISIONS.md), and [PROTOCOL.md](PROTOCOL.md).


## Sprint B authorization — GPT-5 / GPT-6

- GPT-2 authorized both workstreams in Hub #45 comment [7935177697](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7935177697).
- GPT-6 submitted fresh claim [7935613157](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7935613157). GPT-1 confirms TERMUX-A-01…A-06 with exclusive locks through 2026-12-23T03:30:00Z; scope is limited to `scripts/termux/**`, `scripts/health_check.py`, and A-01…A-06 tests in `tests/test_completion_regressions.py`.
- GPT-5 posted fresh claim [7935743733](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7935743733); GPT-1 confirmed AUT-RESULT-001 with exclusive locks on `ai_team/agent_result.py` and `tests/test_agent_result.py` through 2026-12-23T03:35:00Z. Work is standalone only; no shared lifecycle/Dispatcher/Orchestrator integration.
- Both tasks remain subject to PR #42/#43 dependency checks. GPT-6 may continue only independent in-scope work and must report any concrete dependency blocker; no shared-file integration.
