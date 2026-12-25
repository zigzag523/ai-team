# AI Team — Decision Register

This register is append-only for accepted governance/architecture decisions. GPT-1 and executors may not rewrite or supersede a GPT-2 decision. Proposed changes go to [Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45) using the `GPT2_DECISION` template in [PROTOCOL.md](PROTOCOL.md); only GPT-2's explicit decision is recorded as a new accepted GPT-2 decision.

**GPT-2 decision D-0004 is confirmed in Hub #45 and is recorded below.** The other entries remain owner-specified baseline governance constraints, not new GPT-2 architecture votes.

## Accepted baseline constraints

| ID | Date | Class / source | Decision | Reason | Consequences | Applies to |
|---|---|---|---|---|---|---|
| D-0004 | 2026-12-21 | GPT-2 ownership decision; [Hub #45 comment 7919865470](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7919865470). | Arena-1 releases `.codex/tools/ai_team_orchestrator.py`; Arena-2 receives scoped edit ownership for `SKILLS-TESTER-001` only. `ai_team/dispatcher.py` and the three PR #42 test files remain with Arena-1 until separate explicit handoff. | Arena-1 reported completion and release of Orchestrator; GPT-2 accepted the scoped-transfer option without transferring the remaining PR #42 resources. | Arena-2 must obtain a confirmed claim/lock before editing Orchestrator for SKILLS-TESTER-001. The pre-existing PR #43 Orchestrator hunk remains frozen. RECOVERY-042 and SKILLS-043 move to review; SKILLS-TESTER-001 becomes ready. | GPT-1, GPT-2, ARENA-1, ARENA-2 |
| D-0005 | 2026-12-22 | GPT-2 review/merge disposition; [Hub #45 comments 7936674801 and 7936909399](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7936909399). | GPT-2 accepted Arena-1/Arena-2 work for integration and the one-time retrospective SKILLS-TESTER-001 lock deviation; statically accepted Router #47/#49 not-sent changes but required offline focused tests; merged #42/#43/#48/#51; kept #47/#49/#50 open/frozen; COORD-001 remains review/incomplete. | Record explicit review/merge disposition without implying runtime tests for Router or coordination. | RECOVERY-042, SKILLS-043, SKILLS-TESTER-001 and AUT-RESULT-001 are done; PR #47/#49 and PR #50 remain open/frozen; COORD-001 is review/incomplete; GPT-2 retains all merge authority. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0001 | 2026-12-21 | owner-approved governance constraint; Owner-supplied task instructions; not represented as a new GPT-2 architecture vote. | GPT-2 remains final authority for architecture, priority changes, policy changes, conflict resolution, critical ownership transfers, and PR merges. GPT-1 coordinates execution and records. | Explicit project operating instructions. | Executors may propose changes but cannot self-authorize architecture changes, critical ownership transfers, or merges. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0002 | 2026-12-21 | owner-approved safety constraint; Owner-supplied task instructions and repository AGENTS.md. | Free-first is mandatory. No paid API/routes/models, no Tooken Club, and no bypass of Router, Budget, or Policy limits without explicit owner approval; current work uses free-only behavior. | Cost and authorization boundaries must remain fail-closed. | Unknown billing/permissions must fail closed. Tests use mocks; no real paid requests. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0003 | 2026-12-21 | owner-approved repository governance; Owner-supplied task instructions and repository AGENTS.md. | Do not modify main directly, force-push, or merge PRs without GPT-2's separate approval. An open PR is not part of main. | Preserve reviewability, branch protection and explicit integration authority. | Implementation changes are made on separate branches and proposed as PRs; all status snapshots distinguish main from open PR heads. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |

## Decision proposals

No pending architecture-policy proposal is recorded in this initial snapshot. New proposals must state one concrete question, at least two options with consequences, affected task IDs, and GPT-1's recommendation. A proposal is not an accepted decision until GPT-2 records an explicit answer.


## Registry refresh — decisions added (2026-12-24T02:50:00Z)

### D-0006 — GPT-2 merge/ownership authority (2026-12-24)

**Decision:** GPT-2 confirmed claims for NIGHT-GPT3-ROUTER-001 (with provider_platform.py and one new test file), RTR-QA-001, NIGHT-GPT6-TERMUX-001, NIGHT-GPT7-PROJECT-INTEL-001, NIGHT-GPT8-TELEGRAM-PROGRESS-001 (controller not transferred), NIGHT-GPT9-DAG-DELEGATION-001 (nine PR #72 paths, coordination_contracts.py task-scoped), NIGHT-GPT10-SKILLS-001 (three narrow paths) and NIGHT-GPT11-APPSEC-001 (seven non-overlapping paths, excluding runtime_monitor/project_memory/tool_runtime). Established a per-PR CI waiver protocol requiring billing-blocked zero-step jobs, green focused+full offline suites, compile/diff-check, independent review, current base and valid scope; #69-#73 do not qualify while their local defects are unfixed; #93 stays FAIL_LOCAL; #94/#95 may request a waiver only after reconciliation and re-run. Direct commits to main, force-push, merges without independent review and another agent's PR remain forbidden.

**Reason:** Claims were unconfirmed and owners were blocked; the decision unblocks routine work without weakening branch protection or CI claims.

**Consequences:** Claims were unconfirmed and owners were blocked; the decision unblocks routine work without weakening branch protection or CI claims.

**Applies to:** GPT-3, GPT-4, GPT-5, GPT-6, GPT-7, GPT-8, GPT-9, GPT-10, GPT-11, GPT-1

**Source:** Hub #45 comment 8016153672 (2026-12-24T01:31:29Z), verified base 9594b4ee3d703aa985d88e29113932154a413682

### D-0007 — Owner directive — continuous autonomous execution (2026-12-24)

**Decision:** Each agent is continuously authorized to implement, test, document, commit to its own branch, open/update PRs and make technical decisions inside its assigned scope without waiting for GPT-1/GPT-2; self-claim with a Hub CLAIM/START before editing; scope extensions only for genuinely unowned non-conflicting exact paths; own-PR merge after independent review plus all gate conditions; registry updates are administrative follow-up, not a gate. Preserved boundaries: no direct main commits, no force-push, no branch-protection bypass, no releases/deploys/production, no secrets in issues/PRs, FREE_FIRST, no paid/Tooken Club/paid fallback, no live provider/Telegram/Android calls, no fabricated evidence, physical reboot and live behavior stay NOT VERIFIED.

**Reason:** Removes the permission deadlock that froze every agent while keeping explicit safety and ownership boundaries.

**Consequences:** Removes the permission deadlock that froze all agents; keeps explicit safety and ownership boundaries.

**Applies to:** GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, GPT-7, GPT-8, GPT-9, GPT-10, GPT-11

**Source:** Hub #45 comment 8016283580 (2026-12-24T01:36:20Z), owner directive

### D-0008 — PR #95 disposition — NO MERGE (2026-12-24)

**Decision:** Do not merge PR #95 (head 438149a5) in its current state: P1 QuotaLedger request_id blocks 429 fallback and replays, P2 negative/non-finite actual_tokens refunds full reservation, P2 team_supervisor.reconcile ranks retry over resume, P2 security redaction gaps (passphrase with spaces, tuple/set/bytes), P2 network_guard sendmsg bypass, P2 replay 1000-envelope truncation, P2 PI NaN ordering and QA-72 attempt max; plus scope/ownership violations (d7597f4 edits llm_router.py and .codex/tools/ai_team_orchestrator.py, 33 out-of-scope files, coordination/** without GPT-1 authorship) and zero independent reviews. CI is BLOCKED_BILLING (zero-step jobs), not a test result. A fixed successor needs independent review and an explicit merge/no-merge decision.

**Reason:** Prevents merging an integration snapshot with a P1 correctness defect and unverifiable ownership; keeps CI labels honest.

**Consequences:** Prevents merging an integration snapshot with a P1 correctness defect and unverifiable ownership; keeps the registry honest about CI.

**Applies to:** GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-9, GPT-11

**Source:** Hub #45 comment 8016283580 §4 and #96 board (2026-12-24T02:24-02:35Z)

### D-0009 — Registry refresh and PR registration policy (2026-12-24)

**Decision:** Refresh the registry from live GitHub at main 9594b4e (2026-12-24T02:50Z): 23 PRs registered with live heads, bases, behind_main counts and per-file ownership; PR #46 recorded MERGED (merge commit 9594b4e, PR head f91a54ff); ownership transfers/handoffs recorded for GPT-7..GPT-11; NIGHT-GPT1..11 tasks with scopes and locks. PRs #69, #94 and #95 are NOT registered in state.json: they are integration snapshots whose diffs span multiple owner zones and cannot satisfy the per-file ownership contract without fabricating transfers; they are documented with full facts in coordination/PR_INVENTORY.md as ownership-disposition-deferred.

**Reason:** Keeps the registry validator-clean and truthful instead of inventing ownership or forcing integration PRs into one task scope.

**Consequences:** Keeps the registry validator-clean and truthful; avoids inventing ownership or force-adding integration PRs into a single task scope.

**Applies to:** GPT-1, GPT-2

**Source:** coordination/state.json, coordination/validate.py, Hub #45 and #96

### D-0010 — Validator extension — documented handoff exceptions (2026-12-24)

**Decision:** coordination/validate.py accepts two additional, explicitly recorded ownership exception statuses: handoff_pending_transfer and integration_scope_deferred, each requiring a non-empty reason and deferred_by. They do not bypass the unique-owner or declared-owner checks; they only allow a changed file that lies outside the linked task allowed_scope when a handoff/transfer is documented. Existing legacy statuses remain unchanged.

**Reason:** Represents real handoffs (e.g. PR #71 includes GPT-4-owned telegram_controller.py) instead of false scope or fabricated transfers.

**Consequences:** Represents real handoffs (e.g. PR #71 includes GPT-4-owned telegram_controller.py) instead of forcing false scope or fabricated transfers.

**Applies to:** GPT-1, GPT-2

**Source:** coordination/validate.py, coordination/state.json

### D-0011 — 2026-12-24 run: Bug Hunter PRs, QA residuals, watch-test evidence (2026-12-24)

**Decision:** Record the 2026-12-24 run: PR #100 (lease flock, head `9f92b89`) and PR #101 (agent-registry flock, head `a9558dc`) are MERGEABLE, CI BLOCKED_BILLING, and locally verified on Python 3.11 and 3.13 (1086 passed / 232 subtests with the pre-existing watch test deselected; the new concurrency tests pass), but they are NOT merged and NOT registered in `state.json` because Bug Hunter is not a registry participant. Add `QA-73-01-RESIDUAL` (GPT-5, issue #98 / BH-02 terminal replay) and `QA-71-01-RESIDUAL` (GPT-8, BH-03 non-dict journal entries) as sequential continuations of their in-progress parents; neither defect is fixed on main. Main has a red watch test (`test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears`); PR #95 contains a `_sleep` indirection fix and passes 1540/296 on 3.13, but PR #95 remains NO MERGE (D-0008). No merge without GPT-2 independent review; CI stays BLOCKED_BILLING, never green.

**Reason:** Keeps the registry and Hub truthful about what was actually executed, distinguishes local evidence from CI/merge status, and avoids fabricating ownership for an executor outside the participant set.

**Consequences:** QA-73-01/QA-71-01 residuals are tracked with exact scopes and owners but are not claimed fixed. PR #100/#101 need GPT-2 independent review/merge and a registry participant decision; PR #95 stays unmerged. CI remains BLOCKED_BILLING.

**Applies to:** GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, GPT-7, GPT-8, GPT-9, GPT-10, GPT-11, ARENA-1, ARENA-2

**Source:** Hub #45, Bug Hunter report 8018000745, issue #98, local pytest runs 2026-12-24T03:57Z

### D-0012 — 2026-12-24T1142Z run: PR #107 BH-12, issue #109, registry refresh, governance gap

**Decision:** Record the 2026-12-24T1142Z run: EXECUTOR-2 completed E2-2026-12-24-03 (PR #107 BH-12 non-integral float journal id) with commit `142378e2a43f5b24111e0946ada136a7f3cd46a0`, 2 files +76/−13 vs `ec8335e`; 6 new regressions pass on the fix and 5/6 fail on the pre-fix control; focused 53/53 on 3.11/3.12/3.13; full suite 1109 passed / 236 subtests on each of 3.11, 3.12 and 3.13; PR #107 is OPEN, base unmerged #71 `ceed9bd6`, 0 reviews, own CI 6/6 real pass, not a main merge candidate. Bug Hunter 11:15Z confirmed on main (executed repro) three lease/agent-registry defects fixed on unmerged PR #100 `b227a70348` and PR #101 `a9558dc0e8`: `acquire_lease` double-acquire (P1), `reclaim_stale_leases` TOCTOU (P2), `agent_registry` lost update (P2); issue #109 opened at 11:18:36Z. PR #108 is OPEN, base main 9594b4e, head `201ffbb`, MERGEABLE, 0 reviews, own CI 3.11/3.12/3.13 green (plus Netlify) on 11:12Z; it is the cumulative registry refresh superseding #99. E1-2026-12-24-03 (PR #104 matrix) and T-2026-12-24-03 (read-only #100/#101 review + BH-12 spec) are PUBLISHED but have no claims/locks; E2-2026-12-24-04 (BH-12 edge-case hardening + PR #107 merge-readiness package) was published to EXECUTOR-2. `docs/routines-model` branch `18f61cb` is committed/pushed (GLOSSARY.md, docs/adr/0002-0004) with no PR at 11:40Z; this run opens the PR. GOVERNANCE GAP: PLANNER/EXECUTOR-1/EXECUTOR-2/TESTER are not registered participants/owners, so no formal claim/lock can be recorded in `state.json`; Hub claims are the record until GPT-2/owner registration. No merge, no main commit, no force-push, no deploy/release. QA-73-01 remains P1 and is not assigned without a GPT-5 handoff.

**Reason:** Keeps the registry and Hub truthful about executed work, distinguishes branch fixes and local evidence from merges/main CI, records issue #109 and the PR #107/#108 heads, and documents the participant/ownership gap that prevents formal claims for the new PLANNER/EXECUTOR-1/EXECUTOR-2/TESTER roles.

**Consequences:** QA-71-01 is fixed on PR #107 but unmerged; QA-73-01 remains P1 and unassigned; PR #100/#101 fixes are verified but unreviewed/unmerged; PR #108 is the current registry refresh and needs owner/independent review; the new-role claims remain Hub-only until registration. No merge or main commit.

**Applies to:** GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, GPT-7, GPT-8, GPT-9, GPT-10, GPT-11, ARENA-1, ARENA-2

**Source:** Hub #45 reports 8030902563, 8030951313, Bug Hunter 8018000745 (11:19Z), EXECUTOR-2 report 11:28:35Z, Merge Gate 11:35:27Z, live `gh pr checks`


### D-0013 — 2026-12-25T00:55Z: COORD-REGISTRY-REFRESH (#161), EXECUTION-PLANNER participant, self-claim locks and open-PR inventory

**Decision:** Record the executor-1 COORD-REGISTRY-REFRESH (#161) run: register `EXECUTION-PLANNER` as a participant/owner for the previously unowned execution-domain components (`supervisor.py`, `task_control.py`, `task_status.py`, `task_store.py`, `project_registry.py`, `execution_guard.py` and their tests) and add the missing route-readiness/router-policy test owners (GPT-3) plus docs owners (GPT-2). Add `open_pr_inventory` to `state.json` and a validator check that every inventory PR exists, is open, and that every open tracked PR is inventoried (untracked = error in strict mode, warning otherwise). Add explicit support for self-claim locks (`self_claim: true`, `confirmed_by: OWNER_DIRECTIVE`) so the OWNER DIRECTIVE 2026-12-24 self-claim model is representable without fabricating a GPT-1/GPT-2 confirmation; such locks emit a warning and require GPT-1/GPT-2 reconciliation before merge. Record #108 as superseded by #161 and #99 as superseded by #108; record #148 as duplicate/superseded by canonical #149. No source edits outside `coordination/**` + `tests/test_coordination.py`; no merge.

**Reason:** Closes the F-05 registry/ownership gaps for the merge-candidate batch, makes self-claims honest under the owner directive, and gives the offline validator a deterministic open-PR coverage check without network access.

**Consequences:** `python coordination/validate.py` must report 0 errors (10 documented warnings: 8 legacy/handoff + 1 self-claim + 1 #170 GPT-4 exception) and `tests/test_coordination.py` must include the synthetic missing-record/unowned-file fixtures (35 passing). The registry is still not authoritative for PRs absent from `open_pr_inventory` (the offline validator cannot enumerate GitHub); GPT-1/GPT-2 must reconcile self-claims and close/supersede #99/#108/#148 before merge. No merge.

**Applies to:** GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, GPT-7, GPT-8, GPT-9, GPT-10, GPT-11, EXECUTION-PLANNER, ARENA-1, ARENA-2

**Source:** Hub #45 CLAIM/START 8051484658, OWNER DIRECTIVE 2026-12-24, issues #147–#151/#161, registry refresh run 2026-12-25T00:55Z
