# AI Team — Current Status

**Current main verified for this documentation PR:** `41af1785f75047152a3470befac28b4cea07f2c1`.

**Snapshot updated:** 2026-12-25T09:50:00Z (UTC+06)
**Repository:** [zigzag523/ai-team](https://github.com/zigzag523/ai-team)
**Current main:** [`595f2bbf62432545a3ba5d1be302131f61b2b3c0`](https://github.com/zigzag523/ai-team/commit/595f2bbf62432545a3ba5d1be302131f61b2b3c0)
**Coordination Hub:** [Issue #45](https://github.com/zigzag523/ai-team/issues/45)

> This snapshot distinguishes the merged main branch from open pull requests. An open PR is not part of main until it is merged.

## Live reconciliation — 2026-12-25T09:50:00Z (UTC+06)

- `main` = `595f2bbf62432545a3ba5d1be302131f61b2b3c0` (#94), unchanged since 02:09:23Z. Working tree clean except pre-existing untracked `docs/audit/`.
- **PR #171 split (merge-gate disposition 2026-12-25T03:36:43Z):** #171 (+3291/−759/11f, coordination-only) is NEEDS SPLIT + current-base reconciliation; no merge approval. This minimal F-05 slice records `TASK-CONTROL-S1-131`, owner rows for `ai_team/task_control.py`/`tests/test_task_control.py`, and live-head PR records for #99/#108/#148/#149, and closes the expired `NIGHT-COORD-001` lock. The broader registry/docs refresh is the follow-up PR. #108/#99/#148 remain recorded as open/superseded; no competing PR closed.
- **Open PRs recorded:** #99 (83b11d19, superseded by #108), #108 (faa16724, cumulative/superseded by #161), #148 (9f994a7c, duplicate/superseded), #149 (67cd0991, canonical #131 S1; size >800 pending disposition). #149/#148 are the dependent reviews this slice unblocks for scope-check.
- Registry counts after the minimal slice: 36 tasks, 24 PR records, 69 ownership entries, 5 decisions (16 open-PR inventory IDs). Validator: 0 errors (warnings: legacy/handoff exceptions only). `pytest tests/test_coordination.py -q`: 35 passed.
- **PR #183** (minimal F-05 slice for #161) opened 2026-12-25T03:50Z at commit `b576c35` (+417/−34, 10 files), head `executor-1/e1-2026-12-25-161-f05-minimal`; CI pending (not green). Its registry record is added by a follow-up commit (self-record lag); NIGHT prs `[46, 99, 108, 183]`. NIGHT-COORD-001 status `review` (not done) pending PR #183 review. No merge.
- F-05 for #172 (`config_health.py`/`tests/test_config_health.py`) and #165 (`runtime_monitor.py`/`project_memory.py`/`router_patch.py`) remains open: #171 (and this minimal slice) still lacks those owner rows; they need a merge-gate exception or the follow-up/full refresh.

## Coordination bootstrap

The coordination documents in this PR are not yet in `main`. Until PR #46 is merged by an explicit merge-gate decision, participants must read them from [the coordination branch](https://github.com/zigzag523/ai-team/tree/feature/coordination-hub) and use [Hub Issue #45](https://github.com/zigzag523/ai-team/issues/45) for assignments, claims, reports and handoffs. Do not assume the files exist on main yet.

## Main baseline

The current `main` ref was fetched from GitHub and points to `7c800d5afee45994a76056e124e344e317f78a57` (2026-12-23T05:48:49Z, after merges of #55/#56). The repository tree on this SHA did not contain a `coordination/` directory before this change.

## PR #46 SHA snapshot rule

The stored PR #46 SHA is a **last-verified snapshot**, not a self-referential claim about the commit that writes this snapshot. GitHub reported branch HEAD `ddb1cfad20486a336b414d8136ce9b18af3149d9` at `2026-12-23T16:50:00Z` (UTC). The coordination update itself advances the branch; therefore this SHA/time pair intentionally records the last externally observed HEAD immediately before that update. This row was later refreshed to `8f743528c1e992b8bf74e0cbe3f62641211fa894` at `2026-12-23T17:04:00Z`; the final registry commit is the next update. Always fetch the live PR head before a new action or review; update `state.json` and this row together on the next refresh.

## Merged baseline

- **PR #37** — merged. Integrated AUTONOMY 3.0 Supervisor/Dispatcher, Telegram Supervisor UI and Router reliability changes. Merge commit: `14084fc962f162ef47014b75949553f475543003`.
- **PR #38** — merged. Added Termux setup/startup and further recovery/readiness changes. Merge commit: `4d97b894c4c37ef7031fcc014b9fc2d07c9061cf`.

These changes are already represented in main; A-01–A-06 must be checked against them before any new patch is proposed. A merge does not prove physical Android reboot, live provider API, or Telegram integration tests were performed.

## Open pull requests — not in main

| PR | State | Branch / HEAD | Base | Current disposition |
|---|---|---|---|---|
| [#25](https://github.com/zigzag523/ai-team/pull/25) | open | `fix/provider-transport-billing-safety` / `24324e5e7568` | `integration/validate-pr23-pr24` | Provider Platform hardening; diverged from main, 147 commits behind. Carry forward only missing behavior. |
| [#26](https://github.com/zigzag523/ai-team/pull/26) | open | `fix/router-policy-budget-safety` / `7b8eed8c5c48` | `integration/validate-pr23-pr24` | Router policy/budget/cooldown; diverged from main, 147 commits behind. Do not merge/cherry-pick wholesale. |
| [#42](https://github.com/zigzag523/ai-team/pull/42) | open | `arena/e92cdc42-ai-team` / `8227fa8fb7b6` | `main` | executor-1 submitted for review; Orchestrator released to executor-2 only for SKILLS-TESTER-001. executor-1 retains Dispatcher and three PR #42 test files. |
| [#43](https://github.com/zigzag523/ai-team/pull/43) | open | `arena/f0f0314a-ai-team` / `8ab01c5132d9` | `main` | executor-2 Skills submitted for review; role allow-list is implemented in `8ab01c5`; existing Orchestrator hunk stays frozen. |
| [#44](https://github.com/zigzag523/ai-team/pull/44) | open | `gpt1/provider-billing-race-regression` / `88688e514b25` | `main` | chief-planner isolated provider billing race test; py_compile passed, full pytest not locally run. |
| [#46](https://github.com/zigzag523/ai-team/pull/46) | open | `feature/coordination-hub` / last-verified `00bf5c20bd23e8fa294fc38db16cb18baea171a2` at `2026-12-22T04:00:00Z` (pre-snapshot commit) | `main` | Coordination docs, state registry, scoped PR-file validator and regressions; awaiting independent merge-gate review. SHA is timestamped last-verified state, not resulting branch HEAD. |

## Implemented / known-good baseline

- AUTONOMY 3.0, Supervisor/Dispatcher and Telegram Supervisor integration are included through merged #37/#38.
- Termux one-command setup and offline validation tooling were introduced in #38; actual Android reboot and live integration validation remain separate physical checks.
- Current main has role validation in Router configuration: `ModelRouter.generate` checks `role in ROLES`, and config loading validates `paid_roles`. RTR-03 is currently treated as verified/no defect reproduced, not an open implementation defect.
- PR #43 already has a real Skills role allow-list `planner/coder/reviewer/tester`, with regression tests rejecting `admin` and `system`; do not duplicate it.

## Current stage and blockers

- **Coordination-system implementation:** PR #46 is open and awaits independent merge-gate review. Hub Issue #45 is live; the task registry and file-scope validator are maintained on this branch.
- **PR #42 / RECOVERY-042:** executor-1 has submitted its completed work for review. merge-gate accepted the Orchestrator handoff. executor-1 retains `ai_team/dispatcher.py` and `tests/test_ai_team_orchestrator.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py`.
- **PR #43 / SKILLS-043:** executor-2's Skills implementation is in review. The explicit `planner/coder/reviewer/tester` allow-list is already implemented in commit `8ab01c5132d98630a30819da6728242cc9658217`. Its pre-existing Orchestrator hunk remains frozen.
- **SKILLS-TESTER-001:** Ready for a new confirmed executor-2 claim. The post-handoff Orchestrator edit scope is restricted to this task and `tests/test_skills.py`; no active lock is assumed.
- Router work is queued: confirmed RTR-02, RTR-05 and RTR-07. bug-hunter owns corresponding tests. RTR-03 is verification-only unless a bypass is reproduced.
- executor-2 must first compare A-01–A-06 with merged #37/#38, then fix only demonstrated gaps.
- executor-1 starts the Agent Result Contract vertical slice in new files; Orchestrator integration requires a separate explicit handoff.
- GitHub Actions on this repository has produced runs/jobs that fail before execution due account billing/spending-limit annotations. Treat this as an infrastructure blocker, not a code-test result. Repository-local checks for this PR were not run in the current session because no checkout is mounted.

## Next priorities

- Stage 1: independently review PR #42 and #43; executor-2 may begin SKILLS-TESTER-001 only after a fresh confirmed claim/lock.
- Stage 2: implement Router RTR-02/RTR-05/RTR-07 with bug-hunter regression coverage; carry over only missing pieces of #25/#26.
- Stage 3: Termux A-01–A-06 and Agent Result Contract.
- Stage 4: integrate compatible PRs, run the full local suite, verify user scenarios and provide merge-gate a merge decision package.

See [TASKS.md](TASKS.md), [OWNERSHIP.md](OWNERSHIP.md), [DECISIONS.md](DECISIONS.md), and [PROTOCOL.md](PROTOCOL.md).


## Sprint B authorization — executor-1 / executor-2

- merge-gate authorized both workstreams in Hub #45 comment [7935177697](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7935177697).
- executor-2 submitted fresh claim [7935613157](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7935613157). chief-planner confirms TERMUX-A-01…A-06 with exclusive locks through 2026-12-23T03:30:00Z; scope is limited to `scripts/termux/**`, `scripts/health_check.py`, and A-01…A-06 tests in `tests/test_completion_regressions.py`.
- executor-1 posted fresh claim [7935743733](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7935743733); chief-planner confirmed AUT-RESULT-001 with exclusive locks on `ai_team/agent_result.py` and `tests/test_agent_result.py` through 2026-12-23T03:35:00Z. Work is standalone only; no shared lifecycle/Dispatcher/Orchestrator integration.
- Both tasks remain subject to PR #42/#43 dependency checks. executor-2 may continue only independent in-scope work and must report any concrete dependency blocker; no shared-file integration.


## Live reconciliation — 2026-12-22T04:00:00Z

This section supersedes stale PR/task snapshots above where they conflict. Main remains `9487f082a985894e6ca5d4a548ecb81f657e64c5`; PR #46 was observed OPEN at `00bf5c20bd23e8fa294fc38db16cb18baea171a2` immediately before this registry refresh. The SHA recorded here is a last-verified pre-update snapshot; this commit advances the branch.

| PR | Live HEAD | State / disposition |
|---|---|---|
| #42 | `27331360aeab4fc5c2d31e454ee304e57541f4d4` | OPEN; executor-1 recovery commit incorporated by fast-forward; merge-gate review pending |
| #43 | `8ab01c5132d98630a30819da6728242cc9658217` | OPEN; Skills review pending |
| #44 | `88688e514b250e6d164cdb44d6141c2330eb41f0` | OPEN; chief-planner provider race test |
| #46 | `00bf5c20bd23e8fa294fc38db16cb18baea171a2` | OPEN; this registry refresh is being committed here |
| #47 | `474bad00308a7d0d7c8f876c05536eff982bfcdd` | OPEN; bug-hunter not-sent regression submitted; local tests NOT RUN |
| #48 | `7a3cfcd1b9f532f6a5e2d6ca7b3bbca3d65061a3` | OPEN, stacked on #43; freeze pending merge-gate review; lock protocol deviation recorded |
| #49 | `ed1017c35f26c06f15e1511782a757ac96beb8fa` | OPEN; router-planner explicit not_sent fix submitted; local tests NOT RUN |
| #50 | `be84fff2f0061cb4284a18e1610297e34742b8a2` | OPEN DRAFT; local validation NOT RUN |
| #51 | `2531653b83ab19b42b342a151d30cd41a9ef1b6c` | OPEN DRAFT; local validation NOT RUN |

### Execution and review state

- **router-planner / RTR-NOTSENT-001:** exclusive lock confirmed by Hub #45 comment 7936325828 through 2026-12-23T03:45:00Z. chief-planner released its legacy read-only reservation on `ai_team/provider_platform.py`; router-planner owns that file plus `llm_router.py` for this task only. PR #49 adds `AdapterError.not_sent=False` and requires explicit positive proof before reservation release. router-planner report: #7936395975.
- **bug-hunter / RTR-NOTSENT-QA-001:** exclusive lock on `tests/test_universal_router.py` confirmed in #7936325828 through 2026-12-23T03:45:00Z. PR #47 contains the custom-adapter-after-opener regression. The reported PR diff also includes `tests/test_llm_router_usage.py`, which is existing RTR-QA-001 scope and is not newly authorized by this narrow lock. Report #7936403005.
- **executor-1 / AUT-RESULT-001:** submitted in OPEN DRAFT PR #51; exact two-file scope. Report #7936360584. Standalone only; local checks NOT RUN; lock expires 2026-12-23T03:35:00Z.
- **executor-2 / TERMUX-A-01..A-06:** submitted in OPEN DRAFT PR #50; exact three-file scope. Report #7935808818. Local pytest, shell syntax, health check, compileall and diff-check NOT RUN; physical Android reboot NOT RUN. Prior lock expires 2026-12-23T03:30:00Z; no further edits under it.
- **executor-1 / RECOVERY-HARDEN-001:** commit `27331360...` is verified as current PR #42 HEAD, parent is former PR #42 HEAD `8227fa8...`; exactly `ai_team/dispatcher.py` and `tests/test_autonomy3_dispatcher.py` changed. Reported local checks: full pytest 995 passed/175 subtests, compileall and diff-check clean. Awaiting merge-gate review.
- **executor-2 / SKILLS-TESTER-001:** PR #48 is OPEN and stacked on #43. The requested final report is pending. No matching chief-planner lock confirmation was found before the implementation report; this protocol deviation is recorded. Freeze edits pending merge-gate review.

### Validation blockers

GitHub Actions are billing-blocked; workflows that failed before runner startup executed zero test steps. Do not rerun while the restriction persists or claim CI passed. The four repository-local COORD-001 checks remain **NOT RUN** because no repository checkout is mounted in this execution environment: `python -m coordination.validate`, `python -m pytest tests/test_coordination.py -q`, `python -m compileall coordination tests/test_coordination.py`, and `git diff --check`. COORD-001 remains in review/incomplete pending those checks and merge-gate's independent review. No merge is authorized.


## merge-gate merge/validation reconciliation — 2026-12-22T04:21:29Z

This section supersedes earlier status snapshots above where they conflict. **Current main:** `d26dc0bb1291773f2de5a3c51cd649e0c773d460`. **PR #46:** OPEN, not merged; its pre-update live HEAD was `eca2898e839e2f2ff7bfe71d8e22c2c6c96bfdcb`; its base SHA is still `9487f082a985894e6ca5d4a548ecb81f657e64c5`. GitHub reported mergeable=true at 04:21Z; this update changes only the existing coordination branch and does not rebase or merge it.

### Merged by merge-gate

| PR | Merge commit | Task disposition |
|---|---|---|
| #42 | `dd482ff8c82b1dbff72ba33f69e58cb6a4a7f5da` | RECOVERY-042 done; executor-1 complete |
| #43 | `ad40bf2b2a533258bc469ba00a88d340edbc42fd` | SKILLS-043 done; executor-2 complete |
| #48 | `07ccb9a8bc7ba019bf4e2dcfe42dfd79ea31e92a` | SKILLS-TESTER-001 done; retargeted to main before merge |
| #51 | `d26dc0bb1291773f2de5a3c51cd649e0c773d460` | AUT-RESULT-001 done; standalone AgentResult only |

merge-gate accepted the one-time retrospective SKILLS-TESTER-001 claim/lock recording deviation in #7936674801. No historical lock is fabricated. PR #51's exact two files were blob-verified in an isolated workspace; merge-gate reports targeted tests 6 passed / 21 subtests, compileall and `git diff --cached --check` passed. No Dispatcher/Orchestrator integration was merged.

### Still open / frozen

- **PR #47 / bug-hunter:** OPEN at `474bad00308a7d0d7c8f876c05536eff982bfcdd`. Static review accepted the custom-adapter-after-opener regression. Runtime pytest/compileall/diff-check NOT RUN.
- **PR #49 / router-planner:** OPEN at `ed1017c35f26c06f15e1511782a757ac96beb8fa`. Static review accepted explicit `AdapterError.not_sent` semantics. Runtime pytest/compileall/diff-check NOT RUN.
- merge-gate requires one real offline focused run against the exact #47/#49 heads before merge approval. Both remain frozen; no edits unless a test exposes a defect and chief-planner confirms a fresh lock. No live provider calls.
- **PR #50 / executor-2:** OPEN DRAFT at `be84fff2f0061cb4284a18e1610297e34742b8a2`; frozen. Local pytest, shell syntax, health check, compileall, diff-check and physical Termux reboot NOT RUN. Prior lock expired; fresh lock required for fixes.

### COORD-001 validation gate — historical (superseded by the NIGHT SHIFT section below)

The following commands were **NOT RUN** in the earlier no-checkout environment:
1. `python -m coordination.validate`
2. `python -m pytest tests/test_coordination.py -q`
3. `python -m compileall coordination tests/test_coordination.py`
4. `git diff --check`

This paragraph is retained only as history. On 2026-12-23 a real worktree was mounted; the four checks were run and passed, and the registry was repaired. See the **NIGHT SHIFT — 2026-12-23** section below for exact results. Keep COORD-001 in `review` / incomplete pending merge-gate independent re-review; do not claim approval or merge. merge-gate retains all merge authority.

## NIGHT SHIFT — 2026-12-23 (chief-planner coordination)

**Snapshot:** 2026-12-23T17:04:00Z. **Live main:** `7c800d5afee45994a76056e124e344e317f78a57`. **PR #46 last-verified head:** `8f743528c1e992b8bf74e0cbe3f62641211fa894` at `2026-12-23T17:04:00Z` — a last-verified pre-update snapshot; the final registry commit advances PR #46. **Hub:** #45.

- `NIGHT-COORD-001` is in progress under a chief-planner-confirmed lock (Hub #45 claim `8000478553`). Six NIGHT task IDs and three PR-tracking/history tasks are registered in `state.json`/`TASKS.md`.
- PRs #55 and #56 are merged (05:16:06Z and 05:48:49Z) and recorded as `HISTORY-055`/`HISTORY-056`; current main includes them.
- PR #70 (router-planner), #71 (bug-hunter) and #72 (executor-1) are OPEN/unmerged and tracked as `TRACK-PR-070`/`071`/`072` with status blocked/frozen. PR #73 is OPEN/unmerged and is the implementation vehicle for `NIGHT-MODELS-001`. None is part of main.
- PR #69 is an integration branch of the P0/P1/P2 component PRs #57–68 (29 commits, 34 files). It is not a duplicate implementation and must not be merged as a substitute for reconciling the component PRs. Full ledger: `PR_INVENTORY.md`; safe order: `INTEGRATION_ORDER.md`.
- Validator repairs: merged PRs no longer require active scope exceptions; expired locks are errors; empty/duplicate scope entries and allowed/forbidden overlaps are errors; open PRs require live-head metadata; PR #46 SHA must be marked `last_verified_snapshot`.
- Local checks after the docs refresh: `python -m coordination.validate`, `pytest tests/test_coordination.py -q`, `compileall` and `git diff --check`. GitHub Actions remains BLOCKED/UNAVAILABLE (billing).
- COORD-001 remains `review`/incomplete pending merge-gate independent re-review; no merge.
