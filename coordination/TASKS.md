# AI Team — Task Board

Canonical machine-readable records: [state.json](state.json). This page is the human-readable board; the validator checks that every task ID appears here.

Statuses: `backlog`, `ready`, `in_progress`, `blocked`, `review`, `done`. A lock is valid only when confirmed by GPT-1 or GPT-2 and recorded with an expiry. A task in `review` is not complete until the required independent checks/review finish.

Coordination channel: [AI Team Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45).

### COORD-001 — Implement GitHub coordination hub, records and validator

- **Priority / assignee / status:** P1 / GPT-1 / `review`
- **Expected result:** Maintain the shared coordination source of truth, validated task scope/ownership/PR links and mandatory exchange protocol; submitted for independent GPT-2 review.
- **Allowed scope:** `coordination/**`, `tests/test_coordination.py`, `AGENTS.md`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `llm_router.py`, `ai_team/dispatcher.py`
- **Dependencies:** —
- **Branch / last verified commit / PR:** [`feature/coordination-hub`](https://github.com/zigzag523/ai-team/tree/feature/coordination-hub) / [`8f743528c1e992b8bf74e0cbe3f62641211fa894`](https://github.com/zigzag523/ai-team/commit/8f743528c1e992b8bf74e0cbe3f62641211fa894) / [#46](https://github.com/zigzag523/ai-team/pull/46)
- **Last verified:** 2026-12-23T17:04:00Z; COORD-001 remains `review`. `NIGHT-GPT1-COORD-001` was closed as `done` on 2026-12-25T03:20Z (registry refresh executed; superseded by COORD-REGISTRY-REFRESH #161/PR #171); its expired lock was closed.

> PR #46 SHA `8f743528c1e992b8bf74e0cbe3f62641211fa894` was observed on GitHub at `2026-12-23T17:04:00Z` UTC. This final registry commit advances PR #46, so this is a last-verified pre-update snapshot, not a self-referential promise. The earlier `ddb1cfad` observation at 16:50:00Z was the previous refresh. The worktree is available; the local checks were run and passed (see STATUS.md). No merge.

### RECOVERY-042 — Finish execute-stage Router recovery PR #42

- **Priority / assignee / status:** P1 / ARENA-1 / `review`
- **Expected result:** Submit the completed execute-stage snapshot/resume and watch/cooldown changes in PR #42 for independent review. Orchestrator ownership is released; Arena-1 retains Dispatcher and the three PR #42 test files.
- **Allowed scope:** `ai_team/dispatcher.py`, `tests/test_ai_team_orchestrator.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/skills.py`, `tests/test_skills.py`, `skills/**`
- **Dependencies:** —
- **Branch / commit / PR:** `arena/e92cdc42-ai-team` / [`8227fa8fb7b6`](https://github.com/zigzag523/ai-team/commit/8227fa8fb7b66492d49d0bb427379555eea15b37) / [#42](https://github.com/zigzag523/ai-team/pull/42)
- **Last updated:** 2026-12-21T17:07:03Z; lock released (review pending).

> Arena-1's PR #42 report records Python 3.11, pytest 985 passed / 161 subtests, health check and `git diff --check` successful. GitHub Actions did not execute jobs because of account billing/spending-limit annotations. No repository-local checks were rerun in this session.

### SKILLS-043 — Complete Skills PR #43 within owned files

- **Priority / assignee / status:** P1 / ARENA-2 / `review`
- **Expected result:** Submit the data-only Skills implementation and regression tests in PR #43 for independent review; the role allow-list is already implemented. The pre-existing Orchestrator hunk remains frozen.
- **Allowed scope:** `ai_team/skills.py`, `tests/test_skills.py`, `skills/**`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`
- **Branch / commit / PR:** `arena/f0f0314a-ai-team` / [`8ab01c5132d9`](https://github.com/zigzag523/ai-team/commit/8ab01c5132d98630a30819da6728242cc9658217) / [#43](https://github.com/zigzag523/ai-team/pull/43)
- **Last updated:** 2026-12-21T17:07:03Z; lock released (review pending).

> Allow-list confirmed in commit [`8ab01c5132d98630a30819da6728242cc9658217`](https://github.com/zigzag523/ai-team/commit/8ab01c5132d98630a30819da6728242cc9658217). GPT-2's D-0004 grants a separate scoped change to Arena-2 only under SKILLS-TESTER-001; it does not unfreeze the PR #43 Orchestrator hunk.

### PROVIDER-25-PORT — Triage Provider Platform PR #25 against current main

- **Priority / assignee / status:** P1 / GPT-1 / `blocked`
- **Expected result:** Select only missing, still-valid Provider Platform changes from PR #25; do not count its old-base implementation as main or create duplicate work.
- **Allowed scope:** `coordination/TASKS.md`
- **Forbidden scope:** `llm_router.py`, `ai_team/dispatcher.py`, `.codex/tools/ai_team_orchestrator.py`, `ai_team/provider_platform.py`, `tests/test_provider_platform_security.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** `fix/provider-transport-billing-safety` / [`24324e5e7568`](https://github.com/zigzag523/ai-team/commit/24324e5e7568f71e3dac863055dd2993e0a4f14b) / [#25](https://github.com/zigzag523/ai-team/pull/25)
- **Last updated:** 2026-12-21T16:44:00Z; not claimed

> Open PR based on integration/validate-pr23-pr24; compare shows diverged from main and 147 commits behind. Review/integration only; no source ownership transfer yet. GPT-1's assigned work is read-only triage; editing the Provider Platform/Router source and test files remains prohibited by ownership.

### ROUTER-26-PORT — Triage Router PR #26 against current main

- **Priority / assignee / status:** P1 / GPT-1 / `blocked`
- **Expected result:** Compare existing Router changes with current main, preserve already-present behavior, and define a safe non-duplicating carry-forward plan.
- **Allowed scope:** `coordination/TASKS.md`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`, `ai_team/router_cooldowns.py`, `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `tests/test_router_reliability.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** `fix/router-policy-budget-safety` / [`7b8eed8c5c48`](https://github.com/zigzag523/ai-team/commit/7b8eed8c5c48414a32ed5d2ced26addd99a7490c) / [#26](https://github.com/zigzag523/ai-team/pull/26)
- **Last updated:** 2026-12-21T16:44:00Z; not claimed

> Open PR based on integration/validate-pr23-pr24; diverged from main and 147 commits behind. No blind merge or wholesale cherry-pick. GPT-1's assigned work is read-only triage; editing the Provider Platform/Router source and test files remains prohibited by ownership.

### RTR-02 — Reject dynamic routes with connection_state=unavailable

- **Priority / assignee / status:** P1 / GPT-3 / `ready`
- **Expected result:** Fail closed during route eligibility and dispatch revalidation; prove that unavailable provider/model state never reaches the transport opener.
- **Allowed scope:** `llm_router.py`
- **Forbidden scope:** `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `ai_team/dispatcher.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Confirmed gap in current main: connection_state is represented in ModelSpec but ModelRouter.generate does not currently reject unavailable state.

### RTR-03 — Verify role allow-list enforcement and close only a reproducible gap

- **Priority / assignee / status:** P2 / GPT-3 / `done`
- **Expected result:** Verify role values fail closed at ModelRouter.generate and config load; add code only if a reproducible bypass is found.
- **Allowed scope:** `llm_router.py`
- **Forbidden scope:** `tests/test_universal_router.py`
- **Dependencies:** —
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Current-main inspection found role in ROLES checks and strict paid_roles validation. No bypass reproduced; no source change is authorized by this task.

### RTR-05 — Apply finite USD validation to every settlement path

- **Priority / assignee / status:** P1 / GPT-3 / `ready`
- **Expected result:** Use the shared bounded non-negative USD validator for actual_cost_usd in BudgetLedger.settle; reject bool, negative, NaN, infinity and values above MAX_USD_VALUE.
- **Allowed scope:** `llm_router.py`
- **Forbidden scope:** `tests/test_llm_router_usage.py`, `tests/test_universal_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Confirmed narrow gap: settle checks type/finite but currently does not reject negative or above-limit actual_cost_usd.

### RTR-07 — Release budget reservations only for provably not-sent requests

- **Priority / assignee / status:** P1 / GPT-3 / `ready`
- **Expected result:** Wire BudgetLedger.release into the correct not-sent path; never release on uncertain/sent errors; ensure tokens, money and request count are restored exactly once.
- **Allowed scope:** `llm_router.py`
- **Forbidden scope:** `tests/test_llm_router_usage.py`, `tests/test_universal_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Confirmed gap: release() exists but ModelRouter.generate currently does not call it. The implementation must use an explicit reliable not-sent signal, not infer from uncertain_result=False.

### RTR-QA-001 — Add Router regression tests for RTR-02/03/05/07

- **Priority / assignee / status:** P1 / GPT-4 / `ready`
- **Expected result:** Add boundary/regression tests including unavailable/no transport, allowed and denied roles, financial settlement boundaries, idempotent not-sent release, and preservation for uncertain requests.
- **Allowed scope:** `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `tests/test_router_reliability.py`
- **Forbidden scope:** `llm_router.py`, `ai_team/dispatcher.py`, `.codex/tools/ai_team_orchestrator.py`
- **Dependencies:** `RTR-02`, `RTR-03`, `RTR-05`, `RTR-07`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Test-only ownership. Any required production-code change must be handed to GPT-3.

### TERMUX-A-01 — Require validated configuration before start

- **Priority / assignee / status:** P1 / GPT-6 / `in_progress`
- **Expected result:** Recheck the merged PR #37/#38 implementation for this specific behavior; implement only a reproducible remaining defect and add an offline regression test.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:30:00Z; lock GPT-6, confirmed by GPT-1, expires 2026-12-23T03:30:00Z.

> Historical Termux setup/doctor work exists in merged #37/#38. This task is verify-and-fix, not a claim that the earlier work is broken.

### TERMUX-A-02 — Report setup/installation failures accurately

- **Priority / assignee / status:** P1 / GPT-6 / `in_progress`
- **Expected result:** Recheck the merged PR #37/#38 implementation for this specific behavior; implement only a reproducible remaining defect and add an offline regression test.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:30:00Z; lock GPT-6, confirmed by GPT-1, expires 2026-12-23T03:30:00Z.

> Historical Termux setup/doctor work exists in merged #37/#38. This task is verify-and-fix, not a claim that the earlier work is broken.

### TERMUX-A-03 — Detect and report a hung/stale process

- **Priority / assignee / status:** P1 / GPT-6 / `in_progress`
- **Expected result:** Recheck the merged PR #37/#38 implementation for this specific behavior; implement only a reproducible remaining defect and add an offline regression test.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:30:00Z; lock GPT-6, confirmed by GPT-1, expires 2026-12-23T03:30:00Z.

> Historical Termux setup/doctor work exists in merged #37/#38. This task is verify-and-fix, not a claim that the earlier work is broken.

### TERMUX-A-04 — Make doctor checks match actual readiness

- **Priority / assignee / status:** P1 / GPT-6 / `in_progress`
- **Expected result:** Recheck the merged PR #37/#38 implementation for this specific behavior; implement only a reproducible remaining defect and add an offline regression test.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:30:00Z; lock GPT-6, confirmed by GPT-1, expires 2026-12-23T03:30:00Z.

> Historical Termux setup/doctor work exists in merged #37/#38. This task is verify-and-fix, not a claim that the earlier work is broken.

### TERMUX-A-05 — Return correct Boot hook exit status

- **Priority / assignee / status:** P1 / GPT-6 / `in_progress`
- **Expected result:** Recheck the merged PR #37/#38 implementation for this specific behavior; implement only a reproducible remaining defect and add an offline regression test.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:30:00Z; lock GPT-6, confirmed by GPT-1, expires 2026-12-23T03:30:00Z.

> Historical Termux setup/doctor work exists in merged #37/#38. This task is verify-and-fix, not a claim that the earlier work is broken.

### TERMUX-A-06 — Wait for and verify application readiness

- **Priority / assignee / status:** P1 / GPT-6 / `in_progress`
- **Expected result:** Recheck the merged PR #37/#38 implementation for this specific behavior; implement only a reproducible remaining defect and add an offline regression test.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:30:00Z; lock GPT-6, confirmed by GPT-1, expires 2026-12-23T03:30:00Z.

> Historical Termux setup/doctor work exists in merged #37/#38. This task is verify-and-fix, not a claim that the earlier work is broken.

### AUT-RESULT-001 — Implement standalone Agent Result Contract

- **Priority / assignee / status:** P1 / GPT-5 / `in_progress`
- **Expected result:** Define a standalone typed, versioned, strictly validated result contract for success/partial/error/retry/wait/blocked/needs_approval, with safe serialization and bounded transitions; no shared lifecycle integration.
- **Allowed scope:** `ai_team/agent_result.py`, `tests/test_agent_result.py`
- **Forbidden scope:** `ai_team/dispatcher.py`, `ai_team/supervisor.py`, `.codex/tools/ai_team_orchestrator.py`, shared lifecycle/TaskStore files, Router/Budget/Policy files, `coordination/**`, all other paths.
- **Dependencies:** `RECOVERY-042` (PR #42 remains in review; stop any dependent change if blocked).
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-22T03:35:00Z; lock GPT-5, confirmed by GPT-1, expires 2026-12-23T03:35:00Z; claim #45 comment 7935743733.

> Standalone vertical slice only. Coordinate the proposed interface with ARENA-1; Dispatcher/Orchestrator integration requires a separate task and explicit ownership handoff.

### SKILLS-TESTER-001 — Integrate selected Skills into Tester prompts

- **Priority / assignee / status:** P2 / ARENA-2 / `ready`
- **Expected result:** Pass applicable Tester Skills to the tester prompt path and add a prompt-construction regression test without changing allow-list rules.
- **Allowed scope:** `.codex/tools/ai_team_orchestrator.py`, `tests/test_skills.py`
- **Forbidden scope:** `ai_team/skills.py`, `tests/test_ai_team_orchestrator.py`, `ai_team/dispatcher.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py`, `llm_router.py`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043` (GPT-2 D-0004 explicitly permits this scoped task while the related PRs are in review)
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T17:07:03Z; ready for a confirmed claim/lock, not yet in progress.

> GPT-2 accepted the limited transfer in [Hub #45 comment 7919865470](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7919865470). Arena-2 may edit the Orchestrator only for this task after a separate confirmed claim/lock; the existing PR #43 Orchestrator hunk remains frozen.

### INTEGRATION-001 — Cross-PR integration and critical-scenario regression

- **Priority / assignee / status:** P1 / GPT-1 / `blocked`
- **Expected result:** Check compatible bases, conflicts and integrated user scenarios after #42/#43 and Router/Termux/Agent Result PRs are review-ready; prepare a factual GPT-2 handoff.
- **Allowed scope:** `coordination/**`
- **Forbidden scope:** `.codex/tools/ai_team_orchestrator.py`, `llm_router.py`, `ai_team/dispatcher.py`, `tests/**`
- **Dependencies:** `RECOVERY-042`, `SKILLS-043`, `RTR-02`, `RTR-05`, `RTR-07`, `RTR-QA-001`, `AUT-RESULT-001`
- **Branch / commit / PR:** — / — / —
- **Last updated:** 2026-12-21T16:45:00Z; not claimed

> GPT-1 coordinates and records integration only; implementation source/test files remain with their exclusive task owners. No merge authority.

### PROVIDER-RACE-044 — Review provider billing mutation race regression test PR #44

- **Priority / assignee / status:** P1 / GPT-1 / `review`
- **Expected result:** Independently review the isolated test that rejects paid→free/unknown billing changes during secret resolution and confirm it never invokes a real transport.
- **Allowed scope:** `tests/test_provider_platform_dispatch_races.py`
- **Forbidden scope:** `ai_team/provider_platform.py`, `llm_router.py`
- **Dependencies:** —
- **Branch / commit / PR:** `gpt1/provider-billing-race-regression` / [`88688e514b25`](https://github.com/zigzag523/ai-team/commit/88688e514b250e6d164cdb44d6141c2330eb41f0) / [#44](https://github.com/zigzag523/ai-team/pull/44)
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> py_compile succeeded. GitHub Actions jobs had zero steps and failed before execution; full pytest was not run in this session.

### HISTORY-037 — Track merged AUTONOMY/Telegram/Router integration PR #37

- **Priority / assignee / status:** P3 / GPT-1 / `done`
- **Expected result:** Historical baseline: PR #37 integrated AUTONOMY 3.0, Telegram Supervisor UI and Router hardening into main.
- **Allowed scope:** `ai_team/**`, `scripts/termux/**`, `tests/**`
- **Forbidden scope:** not separately restricted
- **Dependencies:** —
- **Branch / commit / PR:** `integration/termux-validation` / [`d00fc09bae98`](https://github.com/zigzag523/ai-team/commit/d00fc09bae9817e07898cac99fdbce267b83f53f) / [#37](https://github.com/zigzag523/ai-team/pull/37)
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Merged; merge commit 14084fc962f162ef47014b75949553f475543003.

### HISTORY-038 — Track merged Termux setup/readiness PR #38

- **Priority / assignee / status:** P3 / GPT-1 / `done`
- **Expected result:** Historical baseline: PR #38 added one-command Termux setup and additional recovery/readiness checks on top of #37.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py`
- **Forbidden scope:** not separately restricted
- **Dependencies:** —
- **Branch / commit / PR:** `feat/complete-ai-team` / [`03482628f1ac`](https://github.com/zigzag523/ai-team/commit/03482628f1acbaf4ebb569de00c14522d91decaa) / [#38](https://github.com/zigzag523/ai-team/pull/38)
- **Last updated:** 2026-12-21T16:30:48Z; not claimed

> Merged; merge commit 4d97b894c4c37ef7031fcc014b9fc2d07c9061cf. Physical Android reboot and live provider/Telegram checks are not implied.



## Live reconciliation — 2026-12-22T04:00:00Z

The following current states supersede earlier task blocks where they differ:

- **RECOVERY-042:** `review`; PR #42 HEAD `27331360aeab4fc5c2d31e454ee304e57541f4d4`; Arena-1 fast-forward is verified. Reported local full suite 995 passed/175 subtests, compileall and diff-check clean; GPT-2 review pending.
- **RTR-02 / RTR-05 / RTR-07:** `review`; PR #49 HEAD `ed1017c35f26c06f15e1511782a757ac96beb8fa`. GPT-3's explicit not-sent correction is tracked separately as RTR-NOTSENT-001.
- **RTR-QA-001:** `review`; PR #47 HEAD `474bad00308a7d0d7c8f876c05536eff982bfcdd`; local tests NOT RUN.
- **TERMUX-A-01..A-06:** `review`; PR #50 OPEN DRAFT, HEAD `be84fff2f0061cb4284a18e1610297e34742b8a2`. Local checks NOT RUN; no further edits under the submitted lock.
- **AUT-RESULT-001:** `review`; PR #51 OPEN DRAFT, HEAD `2531653b83ab19b42b342a151d30cd41a9ef1b6c`. Local checks NOT RUN; standalone only.
- **SKILLS-TESTER-001:** `review`; PR #48 OPEN, stacked on #43. Freeze edits. A matching GPT-1 task lock was not found before implementation; protocol deviation recorded, GPT-2 review pending.

### RTR-NOTSENT-001 — Explicit not-sent proof for reservation release

- **Priority / assignee / status:** P0 / GPT-3 / `review`
- **Allowed scope:** `ai_team/provider_platform.py`, `llm_router.py`
- **Forbidden scope:** Router test files, Dispatcher, `coordination/**`
- **Branch / commit / PR:** `gpt3/router-rtr-02-05-07` / `ed1017c35f26c06f15e1511782a757ac96beb8fa` / [#49](https://github.com/zigzag523/ai-team/pull/49)
- **Lock:** GPT-3, confirmed by GPT-1, expires 2026-12-23T03:45:00Z; Hub #45 comment 7936325828.
- **Report:** #7936395975. Local pytest/compileall/diff-check NOT RUN. GPT-2 review pending.

### RTR-NOTSENT-QA-001 — Custom adapter after opener regression

- **Priority / assignee / status:** P0 / GPT-4 / `review`
- **Allowed scope:** `tests/test_universal_router.py` only for this task.
- **Branch / commit / PR:** `gpt4/router-regression-tests` / `474bad00308a7d0d7c8f876c05536eff982bfcdd` / [#47](https://github.com/zigzag523/ai-team/pull/47)
- **Lock:** GPT-4, confirmed by GPT-1, expires 2026-12-23T03:45:00Z; Hub #45 comment 7936325828.
- **Report:** #7936403005. The PR's full diff also lists `tests/test_llm_router_usage.py` from the earlier RTR-QA-001 workstream; this does not expand the new narrow lock. Local checks NOT RUN.


## GPT-2 merge/validation reconciliation — 2026-12-22T04:21:29Z

This section supersedes earlier task entries above where they conflict. Current main is `d26dc0bb1291773f2de5a3c51cd649e0c773d460`.

- **RECOVERY-042 — DONE:** PR #42 merged by GPT-2 as `dd482ff8c82b1dbff72ba33f69e58cb6a4a7f5da`. Arena-1 complete. Residual risks explicitly remain: non-atomic `leases.acquire_lease` and orphaned-stage interruption during Router POST; not claimed fixed.
- **SKILLS-043 — DONE:** PR #43 merged as `ad40bf2b2a533258bc469ba00a88d340edbc42fd`.
- **SKILLS-TESTER-001 — DONE:** PR #48 retargeted to main and merged as `07ccb9a8bc7ba019bf4e2dcfe42dfd79ea31e92a`. GPT-2 accepted the one-time retrospective lock-recording deviation (#7936674801); no historical lock is fabricated.
- **AUT-RESULT-001 — DONE:** PR #51 merged as `d26dc0bb1291773f2de5a3c51cd649e0c773d460`. Exact two-file blob verification; GPT-2 isolated targeted tests 6 passed / 21 subtests, compileall and cached diff-check passed. Standalone only, no shared lifecycle integration.
- **RTR-02 / RTR-05 / RTR-07 / RTR-NOTSENT-001 — REVIEW/FROZEN:** PR #49 remains OPEN. GPT-2 statically accepted explicit `not_sent` contract; real offline focused runtime tests still required.
- **RTR-QA-001 / RTR-NOTSENT-QA-001 — REVIEW/FROZEN:** PR #47 remains OPEN. GPT-2 statically accepted custom-adapter-after-opener regression; real offline focused runtime tests still required.
- **TERMUX-A-01..A-06 — REVIEW/FROZEN:** PR #50 remains OPEN DRAFT. Local checks and physical reboot NOT RUN; prior lock expired, fresh lock required for fixes.
- **COORD-001 — REVIEW/INCOMPLETE:** PR #46 remains OPEN. Four required commands are NOT RUN because there is no mounted Git checkout; GPT-2 reports clone blocked by GitHub DNS failure. Do not mark done.

GPT-2 review/merge disposition is recorded in Hub #45 comments #7936674801 and #7936909399. No further edits to frozen PRs without a fresh GPT-1 lock.
## NIGHT SHIFT — 2026-12-23 task registry (registered by GPT-1)

These records are canonical in `state.json`; this page is the human-readable board. PR #46 is canonically linked to `NIGHT-GPT1-COORD-001`; `COORD-001` is the umbrella record. PR #70/#71/#72 are separate frozen/unmerged changes tracked by `TRACK-PR-070/071/072`; PR #73 is the implementation vehicle for `NIGHT-GPT5-MODELS-001`. PR #69 is the integration branch of component PRs #57–68 and is documented in `PR_INVENTORY.md`; it is not a duplicate implementation and is not a merge substitute.

### NIGHT-GPT1-COORD-001 — Coordination Hub — restore unified Task Registry and ownership for PR #46–73

- **Priority / assignee / status:** P0 / GPT-1 / `in_progress`
- **Expected result:** Refresh live main/PR #46–#73 metadata; repair state.json/TASKS.md/STATUS/OWNERSHIP/LOG/DECISIONS; register all six NIGHT task IDs; add validator rules and deterministic regression tests; update PR #46 without merging; provide a dependency map and safe integration order for GPT-2.
- **Allowed scope:** `coordination/**`, `AGENTS.md`, `tests/test_coordination.py`
- **Forbidden scope:** `llm_router.py`, `ai_team/provider_platform.py`, `ai_team/dispatcher.py`, `.codex/tools/ai_team_orchestrator.py`, `tests/test_ai_team_orchestrator.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py`, `tests/test_skills.py`, `skills/**`, `scripts/termux/**`, `scripts/health_check.py`, `ai_team/agent_result.py`
- **Dependencies:** none
- **Branch:** `fix/coordination-hub-registry`
- **PRs:** [#46](https://github.com/zigzag523/ai-team/pull/46)
- **Lock / claim:** GPT-1, confirmed by GPT-1, expires 2026-12-24T04:45:00Z (Hub #45 claim 8000478553).
- **Acceptance criteria:** All six Issue/Task IDs match TASKS.md and state.json; ownership is unambiguous; the validator detects the new invalid cases and still accepts previous valid records; `python -m coordination.validate`, `pytest tests/test_coordination.py -q`, `python -m compileall coordination tests/test_coordination.py` and `git diff --check` pass; PR #46 is updated without merge.
- **Notes:** Claim request 8000478553 in Hub #45 matches live main 7c800d5a and PR #46 head ddb1cfa. GPT-1 confirms the exclusive coordination scope. Actual model: Solar Mini 4.5 FREE (upstage/solar-mini-4-5:free); no DeepSeek/paid fallback. GitHub Actions BLOCKED/UNAVAILABLE (billing).

### NIGHT-GPT2-ARCH-001 — Cross-PR integration acceptance for PR #69–73

- **Priority / assignee / status:** P0 / GPT-2 / `ready`
- **Expected result:** Produce docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md (and docs/night/ if needed): live SHA/diff matrix for PR #69–73, interface/dependency map, conflict analysis, safe integration order, per-PR ACCEPT FOR NEXT REVIEW / NEEDS FIX / BLOCKED disposition, and explicit NOT VERIFIED items. No merge/deploy.
- **Allowed scope:** `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md`, `docs/night/**`
- **Forbidden scope:** `coordination/**`, `AGENTS.md`, `ai_team/**`, `tests/**`, `scripts/**`, `.github/**`
- **Dependencies:** none
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** A matrix for PR #69–73 with live SHAs, base/head, changed paths, dependency graph, interface comparison, conflict/risk findings, a safe integration order, and a per-PR ACCEPT FOR NEXT REVIEW / NEEDS FIX / BLOCKED disposition; every claim tied to a diff/test; no merge/deploy.
- **Notes:** Assigned by issue #76 to GPT-2 (DeepSeek V4.1 Flash 1214). Depends on live PR #69–#73 heads, not on another night task. Actual runtime model/usage to be reported by GPT-2; NOT VERIFIED until its report.

### NIGHT-GPT3-ROUTER-001 — Router security and Smart Model Manager boundary — FREE_FIRST, billing, quota, uncertain-result

- **Priority / assignee / status:** P0 / GPT-3 / `ready`
- **Expected result:** Audit llm_router.py, router_policy/budget/cooldowns/errors and PR #49/#73 boundaries; fix only reproducible Router defects in the allowed source files; add no GPT-4 tests; produce docs/NIGHT_ROUTER_COMPATIBILITY.md with exact contracts and a precise handoff to GPT-5/GPT-2. No live provider calls.
- **Allowed scope:** `llm_router.py`, `ai_team/router_policy.py`, `ai_team/router_budget.py`, `ai_team/router_cooldowns.py`, `ai_team/router_errors.py`, `docs/NIGHT_ROUTER_COMPATIBILITY.md`
- **Forbidden scope:** `tests/**`, `ai_team/dispatcher.py`, `ai_team/router_adapter.py`, `ai_team/smart_model_manager.py`, `ai_team/quota_ledger.py`
- **Dependencies:** none
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** Every security invariant is confirmed by an offline test or an exact existing-test reference; changes are limited to the allowed source/docs; GPT-5/GPT-2 receive an interface contract and a precise problem list without conflicting edits; no live provider calls.
- **Notes:** Assigned by issue #77 to GPT-3 (DeepSeek V4.1 Flash 1214). Builds on RTR-02/RTR-05/RTR-07 and PR #49 but does not edit those frozen PR branches. Actual runtime model/usage to be reported by GPT-3; NOT VERIFIED until its report.

### NIGHT-GPT4-QA-001 — Offline QA harness — local matrix and regression suite for PR #69–73

- **Priority / assignee / status:** P0 / GPT-4 / `ready`
- **Expected result:** Implement scripts/night/offline_acceptance.py, tests/night/**, docs/NIGHT_QA_MATRIX.md (and only a minimal optional .gitignore report-folder entry); run the offline matrix for all available PR #69–73 profiles or record the exact missing ref; preserve SHA/result evidence; clean up without touching other data/worktrees. No production edits.
- **Allowed scope:** `scripts/night/offline_acceptance.py`, `tests/night/**`, `docs/NIGHT_QA_MATRIX.md`, `.gitignore`
- **Forbidden scope:** `ai_team/**`, `coordination/**`, `AGENTS.md`, `scripts/termux/**`, `scripts/health_check.py`, `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `tests/test_router_reliability.py`
- **Dependencies:** none
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** The offline runner is deterministic and its tests pass; all five profiles run or the exact missing ref is recorded; SHA/result evidence is preserved; cleanup does not touch other data/worktrees; no production edits.
- **Notes:** Assigned by issue #78 to GPT-4 (Solar Mini 4.5 FREE). Test-only/harness scope; production Router/Dashboard/Coordinator/Model Manager/Termux files remain forbidden. Actual runtime model/usage to be reported by GPT-4; NOT VERIFIED until its report.

### NIGHT-GPT5-MODELS-001 — Smart Model Manager — harden PR #73 offline-first catalog and quota engine

- **Priority / assignee / status:** P0 / GPT-5 / `ready`
- **Expected result:** Harden model_catalog/quota_ledger/smart_model_manager/router_adapter/model_events/model_report/model_cli/telegram_model_bridge and the PR #73 tests/docs; prove atomic quota reservation, lease/crash recovery, uncertain-result safety, FREE_FIRST boundaries, deterministic scoring and safe adapter behavior with fake transports; update PR #73 and hand off an exact integration contract to GPT-3/GPT-2. No live provider calls.
- **Allowed scope:** `ai_team/model_catalog.py`, `ai_team/quota_ledger.py`, `ai_team/smart_model_manager.py`, `ai_team/router_adapter.py`, `ai_team/model_events.py`, `ai_team/model_report.py`, `ai_team/model_cli.py`, `ai_team/telegram_model_bridge.py`, `tests/test_discovery_registry.py`, `tests/test_model_catalog.py`, `tests/test_model_cli.py`, `tests/test_quota_ledger.py`, `tests/test_router_adapter.py`, `tests/test_smart_model_manager.py`, `docs/GPT2_INTEGRATION_PLAN.md`, `docs/MODEL_CATALOG_SMART_MANAGER.md`
- **Forbidden scope:** `llm_router.py`, `ai_team/router_policy.py`, `ai_team/router_budget.py`, `ai_team/router_cooldowns.py`, `ai_team/router_errors.py`, `ai_team/dispatcher.py`, `.codex/tools/ai_team_orchestrator.py`, `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `tests/test_router_reliability.py`, `tests/test_provider_platform_dispatch_races.py`
- **Dependencies:** none
- **Branch:** `GPT-5`
- **Commit:** `ab6bb28f18c80a6c8767c9c471054dd74c1dc171`
- **PRs:** [#73](https://github.com/zigzag523/ai-team/pull/73)
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** The existing 45 target tests plus new regressions pass locally; process/race quota safety and uncertainty safety are proven; tests use fake registry/runners/clock and make no network calls; catalog data is validated and secret-free; PR #73 does not claim live availability.
- **Notes:** Assigned by issue #79 to GPT-5 (DeepSeek V4.1 Flash 1214). PR #73 remains OPEN/unmerged and is the implementation vehicle; this task owns its allowed files. Actual runtime model/usage to be reported by GPT-5; NOT VERIFIED until its report.

### NIGHT-GPT6-TERMUX-001 — Termux runtime reliability — offline startup, health, recovery and diagnostics

- **Priority / assignee / status:** P0 / GPT-6 / `ready`
- **Expected result:** Audit PR #68/#50 and Termux/health/readiness paths; add offline fault-injection regressions (missing executable, permissions, readonly path, disk-full, corrupt/partial state, stale lock, dead PID/PID reuse, stale heartbeat, clock skew) and fix only reproducible Termux/health defects; produce docs/NIGHT_TERMUX_READINESS.md. No real reboot/production/Telegram calls; PR #68/#50 not merged automatically.
- **Allowed scope:** `scripts/termux/**`, `scripts/health_check.py`, `tests/test_termux_health.py`, `tests/test_completion_regressions.py`, `docs/NIGHT_TERMUX_READINESS.md`
- **Forbidden scope:** `llm_router.py`, `ai_team/**`, `.codex/tools/ai_team_orchestrator.py`, `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `tests/test_router_reliability.py`, `tests/test_project_intelligence_v2.py`, `tests/test_progress_dashboard.py`, `tests/test_coordination_layer.py`
- **Dependencies:** none
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** All offline fault-injection tests pass; health/doctor are read-only; startup/boot exit codes are proven locally; Android reboot and 24/7 uptime are explicitly NOT VERIFIED; PR #68/#50 are not automatically merged.
- **Notes:** Assigned by issue #80 to GPT-6 (Solar Mini 4.5 FREE). Reads PR #68/#50; fixes require a fresh GPT-1-confirmed lock/handoff because PR #50 is frozen. TERMUX-A-01…A-06 remain review records; this night task is the active audit scope. Actual runtime model/usage to be reported by GPT-6; NOT VERIFIED until its report.

### TRACK-PR-070 — Track frozen open PR #70 — Project Intelligence v2 (GPT-3)

- **Priority / assignee / status:** P2 / GPT-3 / `blocked`
- **Expected result:** Record PR #70 as a separate unmerged change: live SHA, base/head, changed files, author GPT-3, ownership and review status. No edits, no claim that it is part of main.
- **Allowed scope:** `ai_team/project_intelligence.py`, `docs/ARCHITECTURE.md`, `tests/test_project_intelligence_v2.py`
- **Forbidden scope:** `coordination/**`, `AGENTS.md`, `tests/test_coordination.py`
- **Dependencies:** none
- **Branch:** `feat/project-intelligence-v2`
- **Commit:** `14f8391a47a9278a1ebfd20d54084badbd8d5d61`
- **PRs:** [#70](https://github.com/zigzag523/ai-team/pull/70)
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** PR #70 is recorded with live SHA/base/head/changed files/author/ownership and remains frozen/unmerged; no edits.
- **Notes:** PR #70 is OPEN/unmerged, base main 7c800d5a, one commit by GPT-3. Separate from NIGHT-GPT3-ROUTER-001 (Router scope). Frozen for GPT-2 review; no merge.

### TRACK-PR-071 — Track frozen open PR #71 — Telegram live progress dashboard (GPT-4)

- **Priority / assignee / status:** P2 / GPT-4 / `blocked`
- **Expected result:** Record PR #71 as a separate unmerged change: live SHA, base/head, changed files, author GPT-4, ownership and review status. No edits, no claim that it is part of main.
- **Allowed scope:** `ai_team/progress_dashboard.py`, `ai_team/telegram_controller.py`, `tests/test_progress_dashboard.py`
- **Forbidden scope:** `coordination/**`, `AGENTS.md`, `tests/test_coordination.py`
- **Dependencies:** none
- **Branch:** `feat/telegram-progress-dashboard-v2`
- **Commit:** `ceed9bd644c87066a8c844f43ea492d64967b5ff`
- **PRs:** [#71](https://github.com/zigzag523/ai-team/pull/71)
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** PR #71 is recorded with live SHA/base/head/changed files/author/ownership and remains frozen/unmerged; no edits.
- **Notes:** PR #71 is OPEN/unmerged, base main 7c800d5a, one commit by GPT-4. Separate from NIGHT-GPT4-QA-001 (offline QA harness). Frozen for GPT-2 review; no merge.

### TRACK-PR-072 — Track frozen open PR #72 — autonomous task DAG coordinator (GPT-5)

- **Priority / assignee / status:** P2 / GPT-5 / `blocked`
- **Expected result:** Record PR #72 as a separate unmerged change: live SHA, base/head, changed files, author GPT-5, ownership and review status. No edits, no claim that it is part of main.
- **Allowed scope:** `ai_team/agent_dispatch.py`, `ai_team/coordination_adapter.py`, `ai_team/coordination_contracts.py`, `ai_team/coordination_events.py`, `ai_team/task_graph.py`, `ai_team/team_coordinator.py`, `ai_team/team_supervisor.py`, `docs/COORDINATOR.md`, `tests/test_coordination_layer.py`
- **Forbidden scope:** `coordination/**`, `AGENTS.md`, `tests/test_coordination.py`
- **Dependencies:** none
- **Branch:** `feat/autonomous-team-coordinator`
- **Commit:** `214f4ac13475d30483c1886dbb8c6a66517c255b`
- **PRs:** [#72](https://github.com/zigzag523/ai-team/pull/72)
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** PR #72 is recorded with live SHA/base/head/changed files/author/ownership and remains frozen/unmerged; no edits.
- **Notes:** PR #72 is OPEN/unmerged, base main 7c800d5a, one commit by GPT-5. Separate from NIGHT-GPT5-MODELS-001 (model manager). Frozen for GPT-2 review; no merge.

### HISTORY-055 — Track merged PR #55 — unified Router provider diagnostics

- **Priority / assignee / status:** P3 / GPT-1 / `done`
- **Expected result:** Historical baseline: PR #55 merged into main; record its live head and changed-file scope.
- **Allowed scope:** `coordination/**`
- **Forbidden scope:** `llm_router.py`, `ai_team/dispatcher.py`, `.codex/tools/ai_team_orchestrator.py`
- **Dependencies:** none
- **Branch:** `gpt1/universal-router-diagnostics-001`
- **Commit:** `e9a5e9fa6cd62b658e27e10b0ac43540138f2653`
- **PRs:** [#55](https://github.com/zigzag523/ai-team/pull/55)
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** Merged PR #55 is recorded with its live head and changed-file scope; historical only.
- **Notes:** MERGED 2026-12-23T05:16:06Z; historical record only. No active work.

### HISTORY-056 — Track merged PR #56 — explicit analysis-only planning mode

- **Priority / assignee / status:** P3 / GPT-1 / `done`
- **Expected result:** Historical baseline: PR #56 merged into main; record its live head and changed-file scope.
- **Allowed scope:** `coordination/**`
- **Forbidden scope:** `llm_router.py`, `ai_team/dispatcher.py`, `.codex/tools/ai_team_orchestrator.py`
- **Dependencies:** none
- **Branch:** `fix/analytics-readonly-001`
- **Commit:** `0b24396fec0e9461371b9b24eddbf8e829e44ea3`
- **PRs:** [#56](https://github.com/zigzag523/ai-team/pull/56)
- **Lock / claim:** no active lock; claim/confirmation required before work starts.
- **Acceptance criteria:** Merged PR #56 is recorded with its live head and changed-file scope; historical only.
- **Notes:** MERGED 2026-12-23T05:48:49Z; historical record only. No active work.

### Integration note — PR #69 and PRs #70–73

- PR #69 (`integration/audit-fixes`, head `6546ff5aaf2680968b70c2756e62e88644e63e05`) has 29 commits and 34 files; it aggregates the P0/P1/P2 component PRs #57–68 and is an integration snapshot, not a second implementation of them.
- PRs #70–73 are separate one-commit branches from main `7c800d5a...`; none is merged and none is part of main. They are frozen for GPT-2 review; TRACK-PR-070/071/072 and NIGHT-GPT5-MODELS-001 record their ownership/status.
- Safe order and dependency map: `INTEGRATION_ORDER.md`.


## Registry refresh — full task index (2026-12-24T02:50:00Z)

| ID | Assignee | Status | Priority | Allowed scope (first) | PRs | Branch / commit |
|---|---|---|---|---|---|---|
| COORD-001 | GPT-1 | review | P1 | `coordination/**` | — | feature/coordination-hub / `8f743528` |
| RECOVERY-042 | ARENA-1 | done | P1 | `ai_team/dispatcher.py` | #42 | arena/e92cdc42-ai-team / `27331360` |
| SKILLS-043 | ARENA-2 | done | P1 | `ai_team/skills.py` | #43 | arena/f0f0314a-ai-team / `8ab01c51` |
| PROVIDER-25-PORT | GPT-1 | blocked | P1 | `coordination/TASKS.md` | #25 | fix/provider-transport-billing-safety / `24324e5e` |
| ROUTER-26-PORT | GPT-1 | blocked | P1 | `coordination/TASKS.md` | #26 | fix/router-policy-budget-safety / `7b8eed8c` |
| RTR-02 | GPT-3 | review | P1 | `llm_router.py` | — | gpt3/router-rtr-02-05-07 / `ed1017c3` |
| RTR-03 | GPT-3 | done | P2 | `llm_router.py` | — | — |
| RTR-05 | GPT-3 | review | P1 | `llm_router.py` | — | gpt3/router-rtr-02-05-07 / `ed1017c3` |
| RTR-07 | GPT-3 | review | P1 | `llm_router.py` | — | gpt3/router-rtr-02-05-07 / `ed1017c3` |
| RTR-QA-001 | GPT-4 | review | P1 | `tests/test_universal_router.py` | #47 | gpt4/router-regression-tests / `474bad00` |
| TERMUX-A-01 | GPT-6 | review | P1 | `scripts/termux/**` | #50 | gpt6/termux-readiness-hardening / `be84fff2` |
| TERMUX-A-02 | GPT-6 | review | P1 | `scripts/termux/**` | — | gpt6/termux-readiness-hardening / `be84fff2` |
| TERMUX-A-03 | GPT-6 | review | P1 | `scripts/termux/**` | — | gpt6/termux-readiness-hardening / `be84fff2` |
| TERMUX-A-04 | GPT-6 | review | P1 | `scripts/termux/**` | — | gpt6/termux-readiness-hardening / `be84fff2` |
| TERMUX-A-05 | GPT-6 | review | P1 | `scripts/termux/**` | — | gpt6/termux-readiness-hardening / `be84fff2` |
| TERMUX-A-06 | GPT-6 | review | P1 | `scripts/termux/**` | — | gpt6/termux-readiness-hardening / `be84fff2` |
| AUT-RESULT-001 | GPT-5 | done | P1 | `ai_team/agent_result.py` | #51 | feature/aut-result-001 / `2531653b` |
| SKILLS-TESTER-001 | ARENA-2 | done | P2 | `.codex/tools/ai_team_orchestrator.py` | #48 | arena/8bbd95b6-ai-team / `7a3cfcd1` |
| INTEGRATION-001 | GPT-1 | blocked | P1 | `coordination/**` | — | — |
| PROVIDER-RACE-044 | GPT-1 | review | P1 | `tests/test_provider_platform_dispatch_races.py` | #44 | gpt1/provider-billing-race-regression / `88688e51` |
| HISTORY-037 | GPT-1 | done | P3 | `ai_team/**` | #37 | integration/termux-validation / `d00fc09b` |
| HISTORY-038 | GPT-1 | done | P3 | `scripts/termux/**` | #38 | feat/complete-ai-team / `03482628` |
| RTR-NOTSENT-001 | GPT-3 | review | P0 | `ai_team/provider_platform.py` | #49 | gpt3/router-rtr-02-05-07 / `ed1017c3` |
| RTR-NOTSENT-QA-001 | GPT-4 | review | P0 | `tests/test_universal_router.py` | — | gpt4/router-regression-tests / `474bad00` |
| NIGHT-GPT1-COORD-001 | GPT-1 | done | P0 | `coordination/**` | #46 | fix/coordination-hub-registry-2026-12-24 |
| NIGHT-GPT2-ARCH-001 | GPT-2 | ready | P0 | `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` | #86 | — |
| NIGHT-GPT3-ROUTER-001 | GPT-3 | blocked | P0 | `llm_router.py` | #91 | gpt3/night-router-successor |
| NIGHT-GPT4-QA-001 | GPT-4 | blocked | P0 | `scripts/night/**` | #93 | gpt4/night-qa-successor |
| NIGHT-GPT5-MODELS-001 | GPT-5 | blocked | P0 | `ai_team/model_catalog.py` | #73 | gpt5/models-successor |
| NIGHT-GPT6-TERMUX-001 | GPT-6 | blocked | P0 | `scripts/termux/setup.sh` | #92 | gpt6/termux-successor |
| TRACK-PR-070 | GPT-7 | blocked | P2 | `ai_team/project_intelligence.py` | — | feat/project-intelligence-v2 / `14f8391a` |
| TRACK-PR-071 | GPT-8 | blocked | P2 | `ai_team/progress_dashboard.py` | — | feat/telegram-progress-dashboard-v2 / `ceed9bd6` |
| TRACK-PR-072 | GPT-9 | blocked | P2 | `ai_team/agent_dispatch.py` | — | feat/autonomous-team-coordinator / `214f4ac1` |
| HISTORY-055 | GPT-1 | done | P3 | `coordination/**` | #55 | gpt1/universal-router-diagnostics-001 / `e9a5e9fa` |
| HISTORY-056 | GPT-1 | done | P3 | `coordination/**` | #56 | fix/analytics-readonly-001 / `0b24396f` |
| NIGHT-GPT7-PROJECT-INTEL-001 | GPT-7 | blocked | P0 | `ai_team/project_intelligence.py` | #70 | gpt7/project-intelligence-successor |
| NIGHT-GPT8-TELEGRAM-PROGRESS-001 | GPT-8 | blocked | P0 | `ai_team/progress_dashboard.py` | #71 | gpt8/progress-dashboard-successor |
| NIGHT-GPT9-DAG-DELEGATION-001 | GPT-9 | blocked | P0 | `ai_team/agent_dispatch.py` | #72 | gpt9/dag-successor |
| NIGHT-GPT10-SKILLS-001 | GPT-10 | blocked | P0 | `ai_team/skills_v2.py` | — | gpt10/skills-v2-hardening |
| NIGHT-GPT11-APPSEC-001 | GPT-11 | blocked | P0 | `ai_team/secret_scan.py` | — | gpt11/appsec-redaction |
| QA-73-01-RESIDUAL | GPT-5 | ready | P1 | `ai_team/quota_ledger.py` | — | gpt5/qa-73-01-terminal-replay |
| QA-71-01-RESIDUAL | GPT-8 | ready | P2 | `ai_team/progress_dashboard.py` | — | gpt8/qa-71-01-non-dict-journal |

> STATUS SNAPSHOT 2026-12-25T03:20Z: `NIGHT-GPT1-COORD-001` → `done`; `NIGHT-GPT3–11` → `blocked` (night session lapsed; locks expired 2026-12-25T02:50Z; successor PRs frozen/unmerged; re-plan by GPT-2 if still required). Canonical machine state: `state.json`.

### QA-73-01-RESIDUAL — QA-73-01 residual: terminal replay must reborrow quota (issue #98)

- **Priority / assignee / status:** P1 / GPT-5 / `ready` (sequential continuation of NIGHT-GPT5-MODELS-001; same files and lock, not a parallel edit)
- **Expected result:** Implement `QuotaLedger.reserve` semantics: a replay for an active/uncertain/successful reservation returns the existing reservation; a `released`/`expired` reservation after a definite failure creates a NEW reservation with matching parameters while keeping terminal rows for audit. Add regressions for stable `task_id` 429→fallback success, replay after definite failure creating a new reservation, replay after success staying idempotent, and concurrent duplicate while active returning the same reservation. Verify with a fake catalog (429 then OK); no live providers or paid routes.
- **Allowed scope:** `ai_team/quota_ledger.py`, `ai_team/smart_model_manager.py`, `tests/test_quota_ledger.py`, `tests/test_smart_model_manager.py`
- **Forbidden scope:** `llm_router.py`, `ai_team/router_policy.py`, `ai_team/router_budget.py`, `ai_team/router_cooldowns.py`, `ai_team/router_errors.py`, `ai_team/provider_platform.py`, `tests/test_universal_router.py`, `tests/test_llm_router_usage.py`, `coordination/**`
- **Dependencies:** `NIGHT-GPT5-MODELS-001`
- **Branch:** `gpt5/qa-73-01-terminal-replay` (not created yet)
- **Evidence / notes:** Bug Hunter BH-2026-12-24-02 / issue #98 (opened 2026-12-24T02:43:52Z). Root cause: `QuotaLedger.reserve` returns a terminal `released`/`expired` reservation for the same `request_id`; `SmartModelManager` reuses `request.task_id` per route attempt, so `mark_active` raises `QuotaError` and the manager aborts instead of falling back. Repro: fake catalog `free-a/m-a1` 429 then `free-a/m-a2` ok, `max_fallbacks=2`, `request.task_id="task-1"` → expected success on m-a2, actual `RouteUnavailable(reason="quota_ledger_error")` after one call. Not fixed on main or on #73 head `2ae2f4cb`.
- **Acceptance:** the four regressions above pass on Python 3.11–3.13; the existing fallback test (without `task_id`) still passes; no live providers/paid routes; independent review before any merge.
- **UPDATE 2026-12-24T1142Z:** still P1 / issue #98 / BH-2026-12-24-02, no claim/lock, no branch/commits. Files exist only on unmerged PR #73 (`2ae2f4cb`) / PR #95 (`438149a`); not on main 9594b4e. No executor assignment is published because the owner directive requires the outgoing owner (GPT-5) to report a handoff before a recipient takes the exact paths; this is the top P1 residual and needs a GPT-5 handoff or an owner-authorized new executor. Bug Hunter 11:15Z confirms no new repro (07:52Z evidence stands). No merge of #73/#95 per D-0008.

### QA-71-01-RESIDUAL — QA-71-01 residual: non-dict journal entries must be skipped (Bug Hunter BH-03)

- **Priority / assignee / status:** P2 / GPT-8 / `ready` (sequential continuation of NIGHT-GPT8-TELEGRAM-PROGRESS-001; same files and lock, not a parallel edit)
- **Expected result:** Harden `collect_task_progress` and `ProgressBoard` ingestion to skip non-dict JSONL/JSON entries (`null`, number, string, list) instead of raising `AttributeError`; add regressions with `[123]`, `[None]`, `["x"]`, `[[]]` for event/usage/tool events; verify `/progress` renders the task and the existing malformed-id stable-key ordering fix still passes. Do not edit `ai_team/telegram_controller.py`.
- **Allowed scope:** `ai_team/progress_dashboard.py`, `tests/test_progress_dashboard.py`
- **Forbidden scope:** `ai_team/telegram_controller.py`, `llm_router.py`, `ai_team/router_policy.py`, `ai_team/quota_ledger.py`, `ai_team/smart_model_manager.py`, `ai_team/agent_dispatch.py`, `ai_team/skills_v2.py`, `ai_team/secret_scan.py`, `coordination/**`
- **Dependencies:** `NIGHT-GPT8-TELEGRAM-PROGRESS-001`
- **Branch:** `gpt8/qa-71-01-non-dict-journal` (not created yet)
- **Evidence / notes:** Bug Hunter BH-2026-12-24-03 (ownership was contested GPT-4/GPT-8). Per GPT-2 comment 8016153672 §5, `progress_dashboard.py` and its test are GPT-8-owned; `telegram_controller.py` remains GPT-4-owned. Repro: `collect_task_progress(..., [123])` → `AttributeError: 'int' object has no attribute 'get'`; same for `[None]`, `["x"]`, `[[]]`. Not fixed on main or on #71 head `ceed9bd6`.
- **Acceptance:** malformed entries are skipped, the task renders, the malformed-id ordering fix still passes, no controller edits, and the focused suite passes on 3.11–3.13.
- **UPDATE 2026-12-24T1120Z:** fixed on PR #107 head ec8335e2589b3f785b9a32706f16482fce63276d by EXECUTOR-2 (commit ec8335e, 2 files +120/−5 vs 890cb81); 47/47 focused on 3.11/3.12/3.13; 16/16 negative controls fail on unpatched ceed9bd6 and pass on 890cb81; full 3.13 1103/236 patched / 1078/236 control; PR #107 CI 6/6 real pass. NOT merged: base is unmerged PR #71 ceed9bd6, 0 reviews. BH-12 residual (non-integral float id 3.5 truncated) remains open P4; EXECUTOR-2 owns the PR #107 branch. Owner transition GPT-8 → EXECUTOR-2 is documented in OWNERSHIP.md but state.json still lists GPT-8; no claim/lock in this snapshot.
- **UPDATE 2026-12-24T1142Z:** EXECUTOR-2 completed E2-2026-12-24-03 with commit 142378e2a43f5b24111e0946ada136a7f3cd46a0 on `executor-2/qa-71-01-non-dict-journal` (PR #107 head; 2 files, +76/−13 vs ec8335e). 6 new BH-12/boundary tests pass on the fix and 5/6 fail on the pre-fix ec8335e control; focused `tests/test_progress_dashboard.py` 53/53 on Python 3.11.18/3.12.16/3.13.18; full suite 1109 passed / 236 subtests on each of 3.11, 3.12 and 3.13 with private TMPDIR; compileall, ruff E9,F821 on changed files and `git diff --check` clean. PR #107 is still OPEN, base `feat/telegram-progress-dashboard-v2` @ ceed9bd6 (unmerged #71), 0 reviews, own CI 6/6 real pass; it is not a main merge candidate until #71 lands or a main-based port exists. BH-12 is fixed on the branch; E2-2026-12-24-04 adds parametrized 0.5/−1.5/NaN/inf cases and a merge-readiness package. No formal claim/lock in state.json because EXECUTOR-2 is not a registered participant; the Hub claim/assignment is the record. No merge.

### COMMANDER-2026-12-24-03 — Registry refresh 2026-12-24T1120Z with claims/locks and merge-readiness notes

- **Priority / assignee / status:** P1 / GPT-1 (coordination owner) / `review` (registry refresh PR #108 open and validated; sequential continuation of NIGHT-GPT1-COORD-001; coordination/** only, not a parallel source edit). The new PLANNER/EXECUTOR-1/EXECUTOR-2/TESTER roles are not registered participants/owners yet, so their task claims cannot be recorded without a GPT-2 ownership/participant decision; the assignments remain PUBLISHED in #45/#96 and are not accepted.
- **Expected result:** Refresh coordination/state.json/TASKS.md/STATUS.md/LOG.md with the current run: updated_at and main.checked_at now; COMMANDER-2026-12-24-03 recorded; QA-71-01-RESIDUAL notes record the PR #107 ec8335e BH-10 fix and open BH-12; QA-73-01-RESIDUAL notes record the P1 #98 residual in unmerged #73/#95; NIGHT-GPT1-COORD-001 notes record PR #108 as the current registry refresh. Validate with `python coordination/validate.py` (0 errors) and `pytest tests/test_coordination.py -q`. No source edits outside coordination/**; no merge.
- **Allowed scope:** `coordination/**`
- **Forbidden scope:** `ai_team/**`, `tests/**` (except `tests/test_coordination.py` if a validator regression is required), `llm_router.py`, `.codex/**`
- **Dependencies:** `NIGHT-GPT1-COORD-001`
- **Branch:** `planner/registry-refresh-20261224` (PR #108, based on PR #99 head 83b11d1, cumulative with it)
- **Evidence / notes:** Report comment 8030902563 in #45, board #96 comment 8030908679. Current main 9594b4ee3d703aa985d88e29113932154a413682 (unchanged); PR #99 head 83b11d193ce78627626171f815979f31cf5527b3 (open/unmerged). PR #108 supersedes #99 for the registry when both are reviewed. GOVERNANCE GAP: participants/ownership contain only GPT-1..GPT-11 and ARENA-1/2; PLANNER, EXECUTOR-1, EXECUTOR-2 and TESTER are not registered, so claims/locks for E1-2026-12-24-03, E2-2026-12-24-03 and T-2026-12-24-03 cannot be recorded without a GPT-2 decision. Those assignments are NEW/PUBLISHED, not accepted. No merge, no main commit, no force-push.
- **Acceptance:** `python coordination/validate.py` → 0 errors / 8 documented warnings; `pytest tests/test_coordination.py -q` green; diff limited to `coordination/**`; no merge.
- **UPDATE 2026-12-24T1142Z:** PR #108 is OPEN, base main 9594b4e, head 201ffbb74812b6f80da5c13560fa369447341aba, MERGEABLE, 0 reviews; its own CI matrix 3.11/3.12/3.13 passed on 11:12Z (plus Netlify), so this refresh has real CI green on its head, not BLOCKED_BILLING. This run advanced the registry with updated_at/main.checked_at = 2026-12-24T11:42:00Z and recorded PR #107 head 142378e (E2 BH-12 fix; 1109/236 on 3.11/3.12/3.13) and issue #109 (confirmed main lease/agent-registry races fixed on PR #100/#101). E1-2026-12-24-03 (PR #104 matrix) and T-2026-12-24-03 (read-only #100/#101 review + BH-12 spec) are PUBLISHED without claims/locks; E2-2026-12-24-03 is COMPLETED (commit 142378e, full-suite evidence); E2-2026-12-24-04 (BH-12 edge cases + #107 merge-readiness package) was published to EXECUTOR-2. docs/routines-model branch 18f61cb is committed/pushed; no PR existed at 11:40Z, so this run opens it. GOVERNANCE GAP: the new roles are not registered participants/owners; Hub claims are the record until GPT-2/owner registration. No merge, no main commit, no force-push, no deploy/release.

### COMMANDER-2026-12-24-09 — Registry refresh 2026-12-24T1320Z with run results and governance-gap record

- **Priority / assignee / status:** P1 / GPT-1 (coordination owner) / `review` (registry refresh PR #108 open and validated; sequential continuation of COMMANDER-2026-12-24-03; coordination/** only, not a parallel source edit). The new PLANNER/EXECUTOR-1/EXECUTOR-2/TESTER roles are not registered participants/owners yet, so their task claims cannot be recorded without a GPT-2 ownership/participant decision; the assignments remain PUBLISHED in #45/#96 and are not accepted.
- **Expected result:** Refresh coordination/state.json/TASKS.md/STATUS.md/LOG.md with the 20261224T1320Z run: updated_at/main.checked_at = 2026-12-24T13:30:00Z; COMMANDER-2026-12-24-09 recorded; E1-2026-12-24-05 (PR #119/BH-17) and E2-2026-12-24-05 (PR #121/#111 slice 1) recorded as completed with evidence; T-2026-12-24-05 and the new assignments recorded as PUBLISHED, not accepted; #119/#121/#107/#102/#106 PR facts recorded in the notes. Validate with `python coordination/validate.py` (0 errors / 8 warnings) and `pytest tests/test_coordination.py -q`. No source edits outside coordination/**; no main commit; no merge.
- **Allowed scope:** `coordination/**`
- **Forbidden scope:** `ai_team/**`, `tests/**`, `llm_router.py`, `.codex/**`
- **Dependencies:** `NIGHT-GPT1-COORD-001`, `COMMANDER-2026-12-24-03`
- **Branch:** `planner/registry-refresh-20261224` (PR #108, based on main 9594b4e, cumulative with #99)
- **Evidence / notes:** Report comment 8034338005 in #45, board comment 8034343662 in #96. E1-2026-12-24-05: PR #119 @ bfd74646aaf6, 5/5 repro, focused 110/22, full 1087/235 on 3.11/3.12/3.13, CI green, no defect; not merged/0 reviews/unregistered. E2-2026-12-24-05: PR #121 @ ada92347e1, 19/19 new tests, 78/19 router subtests, CI green, 883 > 800 size-blocked, 0 reviews/unregistered; not merged. T-2026-12-24-05: no claim/lock/report — not accepted; queued after this update. PR #108 @ a6c1cd7 is the open refresh (0/8, CI green, 0 reviews, owner approval required). PR #107 @ 66f35a6 is base #71, CI 5/6, not a main merge candidate; E2-2026-12-24-06 ports it. PR #102 @ 84ad942 / #106 @ ab5b350 add tests/test_execution_guard.py (add/add), CI early red, 0 reviews; E1-2026-12-24-06 resolves #102-first order. PR #104/#100/#101 CI early red (not billing), local green per Bug Hunter; E1-2026-12-24-07 classifies/fixes only reproducible defects. GOVERNANCE GAP: the four roles are not registered; published tasks are not formally accepted. QA-71-01 fixed only on unmerged PR #107; QA-73-01 (#98, P1) residual only in unmerged #73/#95 with no claim/lock; QA-70-01/QA-72-01 historical unmerged #70/#72; QA-73-02 unverified. #120/BH-18 (P1) confirmed 12:34Z in .codex/tools/ai_team_orchestrator.py, not fixed, owner Arena-1/GPT-2 (inactive) — blocker. No merge/main commit/force-push/deploy; no paid/live API calls; no secrets.
- **Acceptance:** `python coordination/validate.py` → 0 errors / 8 documented warnings; `pytest tests/test_coordination.py -q` green; diff limited to `coordination/**`; no merge.


### COORD-REGISTRY-REFRESH-161 — Batch registry refresh for the merge-candidate PRs (executor-1 self-claim, 2026-12-25T00:55Z)

- **Priority / assignee / status:** P1 / GPT-1 (canonical coordination owner) / `review` (PR #171 open, head 077ac69... (registry record) / cf3a74cfbcc4f5df54b2a2141b47eba931391770 (current head, docs/state refresh), reconciliation commit 2026-12-25T02:25Z; self-claim lock released at review) — executor-1 self-claim per OWNER DIRECTIVE 2026-12-24 (Hub CLAIM/START 8051484658); the lock was released when the task moved to review (validator rule: only in_progress tasks hold an active lock). Branch `executor-1/e1-2026-12-25-161-coord-registry` (cumulative with PR #108; #108 and #99 superseded; +3307/−735, 11 files vs merge base 2b8222c). The nine gate PRs #170/#156/#151/#150/#142/#102/#104/#119/#118 merged 2026-12-25T01:46:30–02:06:32Z; this follow-up reconciles them in the registry. Scope `coordination/**`, `AGENTS.md`, `tests/test_coordination.py` only; no source outside it. No merge.
- **Expected result:** Refresh state.json/TASKS.md/OWNERSHIP.md/STATUS.md/LOG.md/DECISIONS.md for live PRs #147–#151, #155, #156, #170, #102/#104/#118/#119 and merged #100/#101; add exclusive owner rows for the supervisor/task-control/route-readiness/task-status/execution-guard components and their tests; extend the validator with an open-PR inventory and unowned-file failures; add a synthetic fixture; record the #148/#149 duplicate and #108/#99 supersession. Validate: 0 errors, documented warnings only; `pytest tests/test_coordination.py -q` green.
- **Allowed scope:** `coordination/**`, `AGENTS.md`, `tests/test_coordination.py`
- **Forbidden scope:** `ai_team/**`, `llm_router.py`, `.codex/**`, all other `tests/**`
- **Dependencies:** none
- **Evidence / notes:** Registry now 58 tasks / 39 PRs / 98 ownership entries / 12 decisions / open_pr_inventory 28. New owner rows: EXECUTION-PLANNER (execution_guard, task_store, project_registry, task_status, task_control, supervisor + tests) and GPT-3 (route_readiness + tests, route_dispatch_safety, router_policy_free_failclosed), GPT-2 (GLOSSARY, docs/adr/**). PR records added: #102, #104, #118, #119, #142, #148 (superseded), #149 (canonical), #150, #151, #155, #156, #170 (with GPT-4 exception for test_universal_router.py), #99/#108 (coordination refresh, GPT-1), merged #100/#101. Validator additions: self-claim locks (`confirmed_by: OWNER_DIRECTIVE`, `self_claim: true`) and `open_pr_inventory` set equality (missing record/non-open/untracked). New tasks: EXEC-GUARD-S1-125, TASK-STORE-104, PROJECT-REGISTRY-117, DOCS-MODEL-CLEAN-118, TASK-STATUS-S1-128, TASK-CONTROL-S1-131, SUPERVISOR-HUNG-147, ROUTE-READINESS-139, SECRET-SCAN-145, PREDISPATCH-SAFETY-144, FREE-FAILCLOSED-168, HISTORY-100, HISTORY-101, COORD-REGISTRY-REFRESH. PR #171 opened 2026-12-25T01:03Z @ 89357bc (+3284/−746, 11 files); its vehicle record + open_pr_inventory entry (now 29) and task record `prs: [171]` / `branch` / `commit` were added in this follow-up commit. Re-validated: 0 errors / 9 documented warnings (8 legacy/handoff + 1 #170 GPT-4 exception); 35 passed. Awaiting GPT-1/GPT-2 reconciliation and ADR-0002 size disposition; merge order #171 before #170. **Post-nine-merges reconciliation 02:25Z:** nine task records `review`→`done` (with squash SHAs/times), `open_pr_inventory` 29→20, metadata main 595f2bb, PR #171 record head 077ac69 / merge base 2b8222c / `behind_main` 1; PR_INVENTORY/LOG/TASKS/STATUS/VALIDATION_REPORT updated; validator OK 0/9; 35 passed; full 1177/433. Remaining: GPT-2 explicit ADR-0002 size disposition for +3307/−735 (>800, cumulative with unmerged #108) or split decision, then merge-gate/GPT-2 merge. No merge.
- **Acceptance:** `python coordination/validate.py` → 0 errors / 9 documented warnings (8 legacy/handoff + 1 #170 GPT-4 exception; self-claim lock released at review); `pytest tests/test_coordination.py -q` green (35 tests); synthetic fixtures fail on a missing PR record and an unowned open-PR file; diff limited to coordination/** + tests/test_coordination.py; no merge. PR #171 is open (not merged); this follow-up re-validated 0 errors / 9 documented warnings and 35 passed.

### EXEC-GUARD-S1-125 — Execution Guard S1: strict single full-digest verdict (P1, EXECUTION-PLANNER, done)

- **Expected result:** `ai_team/execution_guard.py` accepts exactly one binding VERDICT line for the exact task and requires full 64-hex snapshot equality; contradictory/duplicate/short/prefix inputs fail closed. Regression tests in `tests/test_execution_guard.py`.
- **Allowed scope:** `ai_team/execution_guard.py`, `tests/test_execution_guard.py` · **Forbidden:** none · **Dependencies:** none
- **Branch / PR:** `fix/verdict-binding` / [#102](https://github.com/zigzag523/ai-team/pull/102) @ `083754ad` (+97/−5, 2 files). Independently verified 8/8 focused, 1097/235 full on head. **MERGED 2026-12-25T02:02:43Z as 30cfee8f (squash, closes #125).**

### TASK-STORE-104 — Task store baseline immutability (P1, EXECUTION-PLANNER, done)

- **Expected result:** `ai_team/task_store.py` baseline immutability fix with regressions in `tests/test_task_store.py`.
- **Allowed scope:** `ai_team/task_store.py`, `tests/test_task_store.py` · **Dependencies:** none
- **Branch / PR:** `fix/task-store-baseline-immutability` / [#104](https://github.com/zigzag523/ai-team/pull/104) @ `04e0d8ea` (+44/−10, 2 files). Merge-safe on main per three-way/squash simulation; concurrency tests preserved. **MERGED 2026-12-25T02:03:51Z as fe4cb8af (squash, closes #104).**

### PROJECT-REGISTRY-117 — Project registry lost updates under concurrent writers (P1, EXECUTION-PLANNER, done)

- **Expected result:** Fix `ai_team/project_registry.py` lost updates with regressions in `tests/test_project_registry.py`.
- **Allowed scope:** `ai_team/project_registry.py`, `tests/test_project_registry.py` · **Dependencies:** none
- **Branch / PR:** `fix/project-registry-lock-20261224` / [#119](https://github.com/zigzag523/ai-team/pull/119) @ `bfd74646` (+149/−66, 2 files). Merge-safe; concurrency tests preserved. **MERGED 2026-12-25T02:06:23Z as 6a5edc44 (squash, closes #117).**

### DOCS-MODEL-CLEAN-118 — Routines model documentation cleanup (P2, GPT-2, done)

- **Expected result:** Bring `GLOSSARY.md` and ADR-0002/0003/0004 in line with the current routines/model documentation.
- **Allowed scope:** `GLOSSARY.md`, `docs/adr/0002-merge-gate-policy.md`, `docs/adr/0003-routine-consolidation.md`, `docs/adr/0004-throughput-metrics.md` · **Dependencies:** none
- **Branch / PR:** `docs/routines-model-clean` / [#118](https://github.com/zigzag523/ai-team/pull/118) @ `f17bf2d3` (+90/−0, 4 docs files). Docs-only; no source/ownership impact. **MERGED 2026-12-25T02:06:32Z as 2b8222c4 (squash, closes #118).**

### TASK-STATUS-S1-128 — Task Recovery S1: single additive task-status dictionary (P1, EXECUTION-PLANNER, done)

- **Expected result:** Additive `ai_team/task_status.py` dictionary and `tests/test_task_status.py` regressions; no rename/removal of existing statuses.
- **Allowed scope:** `ai_team/task_status.py`, `tests/test_task_status.py` · **Dependencies:** none
- **Branch / PR:** `executor-1/e1-2026-12-25-128-task-status` / [#142](https://github.com/zigzag523/ai-team/pull/142) @ `f735c821` (+446/−0, 2 files). Independently verified; **MERGED 2026-12-25T01:59:07Z as 2aa8b779 (squash, closes #128).**

### TASK-CONTROL-S1-131 — Task Control S1: task_control.py with injectable runner (P1, EXECUTION-PLANNER, review)

- **Expected result:** `ai_team/task_control.py` with injectable runner, stale-revision regressions, and task actions behind a seam; canonical PR #149.
- **Allowed scope:** `ai_team/task_control.py`, `tests/test_task_control.py` · **Dependencies:** none
- **Branch / PR:** canonical [#149](https://github.com/zigzag523/ai-team/pull/149) @ `67cd0991` (+1549/−0, 2 files); duplicate/superseded [#148](https://github.com/zigzag523/ai-team/pull/148) @ `9f994a7` (+976/−0) must not be merged. **Size >800 lines requires explicit ADR-0002 disposition or split before merge.**

### SUPERVISOR-HUNG-147 — Supervisor hung-teardown orphan fix (P1, EXECUTION-PLANNER, done)

- **Expected result:** Scoped group teardown for hung supervisor children with `tests/test_supervisor_hung_orphan.py`; crash/SIGKILL residual remains #158.
- **Allowed scope:** `ai_team/supervisor.py`, `tests/test_supervisor_hung_orphan.py` · **Dependencies:** #158 (separate, blocked)
- **Branch / PR:** `executor-1/e1-2026-12-25-147-supervisor-hung-orphan` / [#150](https://github.com/zigzag523/ai-team/pull/150) @ `b36da0c` (+282/−18, 2 files). Hang-only fix; not #158. **MERGED 2026-12-25T01:58:57Z as a06b4537 (squash, closes #147).**

### ROUTE-READINESS-139 — Capability readiness must reject connection_state=unavailable (P1, GPT-3, done)

- **Expected result:** Fail-closed readiness/probe handling for `connection_state=unavailable` in `ai_team/route_readiness.py` with `tests/test_route_readiness.py`.
- **Allowed scope:** `ai_team/route_readiness.py`, `tests/test_route_readiness.py` · **Dependencies:** none
- **Branch / PR:** `executor-2/e2-2026-12-25-139-capability-readiness` / [#151](https://github.com/zigzag523/ai-team/pull/151) @ `f03dce99` (+434/−4, 2 files). Full 1101/235 clean on exact head. **MERGED 2026-12-25T01:50:34Z as 567d1925 (squash, closes #139).**

### SECRET-SCAN-145 — secret_scan residual false negatives (BH-21 delta) (P1, GPT-11, review)

- **Expected result:** Cover whitespace/quoted passphrases, JSON-quoted keys and nested key/value payloads in `ai_team/secret_scan.py` with `tests/test_appsec_redaction.py`.
- **Allowed scope:** `ai_team/secret_scan.py`, `tests/test_appsec_redaction.py` · **Dependencies:** none
- **Branch / PR:** `security/145-secret-scan-residual` / [#155](https://github.com/zigzag523/ai-team/pull/155) @ `6a66412` (+157/−6, 2 files). Focused 15 passed, full 1099/242 clean. Residual #164 separate.

### PREDISPATCH-SAFETY-144 — Pre-dispatch safety: unavailable before selection; positive not_sent release (P1, GPT-3, done)

- **Expected result:** Fail-closed pre-dispatch `connection_state` handling in `llm_router.py`/`provider_platform.py`/`router_budget.py` and positive-only `not_sent` release with `tests/test_route_dispatch_safety.py`.
- **Allowed scope:** `ai_team/provider_platform.py`, `ai_team/router_budget.py`, `llm_router.py`, `tests/test_route_dispatch_safety.py` · **Dependencies:** #151 (compatible)
- **Branch / PR:** `executor-1/e1-2026-12-25-144-route-dispatch-safety` / [#156](https://github.com/zigzag523/ai-team/pull/156) @ `a4eb86c` (+423/−16, 4 files). Focused 13 passed, full 1100/232 with known #90 flakes deselected. **MERGED 2026-12-25T01:48:42Z as c4817b6a (squash, closes #144).**

### FREE-FAILCLOSED-168 — approved_routes_for_role fail-closed on invalid free policy (P1, GPT-3, done)

- **Expected result:** Reject invalid/missing/corrupt free policy with `RouterPolicyError`; keep valid empty policy + explicitly approved paid combination; regression tests in `tests/test_router_policy_free_failclosed.py`.
- **Allowed scope:** `ai_team/router_policy.py`, `tests/test_router_policy_free_failclosed.py` · **Forbidden:** none · **Dependencies:** none
- **Branch / PR:** `executor-2/e2-2026-12-25-168-router-policy` / [#170](https://github.com/zigzag523/ai-team/pull/170) @ `84982b3` (+226/−10, 3 files). Includes GPT-4-owned `tests/test_universal_router.py` via `integration_scope_deferred` exception (owner unchanged, deferred_by GPT-4). TOCTOU fix verified. **MERGED 2026-12-25T01:46:30Z as c59d7d53 (squash, closes #168).**

### HISTORY-100 — Track merged PR #100 — lease acquire race serialization (P3, GPT-1, done)

- **Expected result:** Historical record only. MERGED 2026-12-24T15:23:32Z, head `b227a703`, 3 files.

### HISTORY-101 — Track merged PR #101 — agent registry cross-process counter lock (P3, GPT-1, done)

- **Expected result:** Historical record only. MERGED 2026-12-24T15:23:42Z, head `a9558dc0`, 2 files.
