# AI Team — File and Module Ownership

**Last checked:** 2026-12-22T03:35:00Z (UTC). The machine-readable source is [state.json](state.json); this table is its human-readable view. One exclusive resource has one active owner. Ownership transfers only after an explicit handoff is confirmed in [Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45) and recorded here through a PR.

| Exclusive resource | Active owner | Additional participants | State / restrictions |
|---|---|---|---|
| `coordination/**` | **GPT-1** | GPT-2 (decision authority; review only) | active; Coordination documents, registry and validator maintained by GPT-1; updates through PR. |
| `AGENTS.md` | **GPT-1** | GPT-2 (review) | active; Coordination protocol entry is maintained with the coordination PR. |
| `.codex/tools/ai_team_orchestrator.py` | **ARENA-2** | ARENA-1 (PR #42 diff is historical/review-only; no further edits); GPT-5 (future integration by separate explicit handoff only) | active; scoped exclusively to `SKILLS-TESTER-001` under GPT-2 decision D-0004. Arena-2 must obtain a confirmed task claim/lock. The pre-existing PR #43 hunk remains frozen. |
| `ai_team/dispatcher.py` | **ARENA-1** | GPT-5 (future integration by explicit handoff only) | active; retained by Arena-1 under D-0004; no Dispatcher transfer. |
| `tests/test_ai_team_orchestrator.py` | **ARENA-1** | — | active; PR #42 tests. |
| `tests/test_autonomy3_dispatcher.py` | **ARENA-1** | — | active; PR #42 tests. |
| `tests/test_free_router_guardrails.py` | **ARENA-1** | — | active; PR #42 tests. |
| `ai_team/skills.py` | **ARENA-2** | — | active; Skills implementation; PR #43. |
| `tests/test_skills.py` | **ARENA-2** | — | active; Skills regression tests; PR #43. |
| `skills/**` | **ARENA-2** | — | active; Built-in data-only skill definitions; PR #43. |
| `llm_router.py` | **GPT-3** | — | reserved; Router source ownership for RTR tasks after stage 1; no active implementation claim yet. |
| `ai_team/router_cooldowns.py` | **GPT-3** | — | reserved; Router cooldown source only if a confirmed RTR task requires it. |
| `tests/test_universal_router.py` | **GPT-4** | — | reserved; Router QA only; no production source edits. |
| `tests/test_llm_router_usage.py` | **GPT-4** | — | reserved; Router budget/ledger QA only. |
| `tests/test_router_reliability.py` | **GPT-4** | — | reserved; Router reliability QA only. |
| `scripts/termux/**` | **GPT-6** | — | reserved; Termux setup, boot hooks and validation; first compare against merged #37/#38. |
| `scripts/health_check.py` | **GPT-6** | — | reserved; Termux readiness/doctor checks. |
| `tests/test_completion_regressions.py` | **GPT-6** | — | reserved; Termux/startup regression tests, limited to A-01…A-06. |
| `ai_team/agent_result.py` | **GPT-5** | — | active; AUT-RESULT-001 standalone contract only; lock confirmed through 2026-12-23T03:35:00Z. |
| `tests/test_agent_result.py` | **GPT-5** | — | active; AUT-RESULT-001 contract tests only; lock confirmed through 2026-12-23T03:35:00Z. |
| `tests/test_provider_platform_dispatch_races.py` | **GPT-1** | — | active; Isolated PR #44 test; no production provider source edit. |
| `ai_team/provider_platform.py` | **GPT-1** | GPT-3 (review only if requested) | review_only; PR #25 review/triage only; do not edit until ownership is explicitly assigned. |
| `tests/test_provider_platform_security.py` | **GPT-1** | GPT-4 (no edits without transfer) | review_only; PR #25 proposed test file; review only while old-base port is decided. |
| `tests/test_coordination.py` | **GPT-1** | — | active; Coordination registry/ownership validator tests. |

## Scoped transfer and frozen historical diffs

GPT-2 accepted the transfer in [Hub #45 comment 7919865470](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7919865470), recorded as D-0004. Arena-1 released `.codex/tools/ai_team_orchestrator.py`; Arena-2 may edit it **only for SKILLS-TESTER-001**, after obtaining a confirmed claim/lock. This is not a general ownership grant for other tasks.

The already-submitted Orchestrator diff in PR #42 remains a historical review artifact; Arena-1 must not add further edits to that file. The pre-existing Orchestrator hunk in PR #43 remains frozen and is not authorized for revision under SKILLS-043. Arena-1 retains `ai_team/dispatcher.py` and `tests/test_ai_team_orchestrator.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py` until separate explicit handoffs.

## Transfer procedure

The outgoing owner posts a `HANDOFF` in the Hub with exact file paths and last commit. GPT-1 checks that the old owner's work is complete and that no active PR remains unaccounted for, then confirms the effective point. Until the confirmation comment and ownership-record PR exist, the old owner remains responsible and the recipient must not edit the resource. GPT-2 decides critical/architecture ownership disputes.



## Live ownership reconciliation — 2026-12-22T04:00:00Z

This section supersedes earlier ownership rows where they conflict:

| Resource | Current owner | Status | Scope / lock |
|---|---|---|---|
| `ai_team/provider_platform.py` | **GPT-3** | active | GPT-1 explicitly released legacy read-only review reservation; GPT-3 exclusive for RTR-NOTSENT-001 only, lock through 2026-12-23T03:45:00Z (Hub #45 comment 7936325828). Not a blanket PR #25 transfer. |
| `llm_router.py` | **GPT-3** | active | RTR-NOTSENT-001 / PR #49; lock through 2026-12-23T03:45:00Z. |
| `tests/test_universal_router.py` | **GPT-4** | active | RTR-NOTSENT-QA-001 narrow regression; lock through 2026-12-23T03:45:00Z. |
| `tests/test_llm_router_usage.py` | **GPT-4** | review_only | Existing PR #47 RTR-QA-001 content; new not-sent lock does not authorize additional edits here without reporting/confirmation. |
| `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py` | **GPT-6** | review_only | Submitted in DRAFT PR #50; local checks NOT RUN; new lock required for fixes. |
| `ai_team/agent_result.py`, `tests/test_agent_result.py` | **GPT-5** | review_only | Submitted in DRAFT PR #51; standalone contract only; local checks NOT RUN. |

GPT-3/GPT-4 locks and the GPT-5/GPT-6 prior lock expiries are recorded in state.json. GPT-2 retains review and merge authority.


## GPT-2 merge/validation ownership reconciliation — 2026-12-22T04:21:29Z

This section supersedes prior task-state wording above where it conflicts. GPT-2 merged PRs #42/#43/#48/#51. Arena-1 and Arena-2 implementation tasks are complete and both agents are on standby; the merged files remain under their domain ownership, but no active task lock exists. GPT-5's standalone AgentResult task is complete; no active lock.

| Resource group | Owner | Current state |
|---|---|---|
| `ai_team/dispatcher.py` and PR #42 tests | ARENA-1 | Merged in #42; implementation complete; standby. |
| Skills registry/definitions and `tests/test_skills.py` | ARENA-2 | Merged in #43/#48; implementation complete; standby. |
| `llm_router.py`, `ai_team/provider_platform.py` | GPT-3 | PR #49 OPEN/frozen after GPT-2 static acceptance; offline focused runtime tests required; fresh lock before edits. |
| Router QA tests | GPT-4 | PR #47 OPEN/frozen after GPT-2 static acceptance; offline focused runtime tests required; fresh lock before edits. |
| AgentResult files | GPT-5 | PR #51 merged; task done; no active lock. |
| Termux scripts/health/tests | GPT-6 | PR #50 OPEN DRAFT/frozen; checks and physical reboot NOT RUN; fresh lock before edits. |
| `coordination/**`, `AGENTS.md`, `tests/test_coordination.py` | GPT-1 | COORD-001 remains review/incomplete; the 2026-12-23 worktree checks pass (see NIGHT SHIFT additions below). |

GPT-2 retains all review and merge authority. No owner may interpret merged historical work or a previous expired lock as authorization for new changes.
## NIGHT SHIFT — 2026-12-23 ownership additions

These scopes are owned exclusively by the named executor for the stated task. Synchronous overlaps with another active owner are a blocker, not a license to edit.

| Resource | Owner | Scope / task |
|---|---|---|
| `docs/night/**` | **GPT-2** | NIGHT-GPT2-ARCH-001 notes |
| `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` | **GPT-2** | NIGHT-GPT2-ARCH-001 primary deliverable |
| `ai_team/router_policy.py` | **GPT-3** | NIGHT-GPT3-ROUTER-001 |
| `ai_team/router_budget.py` | **GPT-3** | NIGHT-GPT3-ROUTER-001 |
| `ai_team/router_errors.py` | **GPT-3** | NIGHT-GPT3-ROUTER-001 |
| `docs/NIGHT_ROUTER_COMPATIBILITY.md` | **GPT-3** | NIGHT-GPT3-ROUTER-001 |
| `scripts/night/**` | **GPT-4** | NIGHT-GPT4-QA-001 |
| `tests/night/**` | **GPT-4** | NIGHT-GPT4-QA-001 |
| `docs/NIGHT_QA_MATRIX.md` | **GPT-4** | NIGHT-GPT4-QA-001 |
| `.gitignore` | **GPT-4** | NIGHT-GPT4-QA-001 optional report-folder entry only |
| `ai_team/project_intelligence.py` | **GPT-3** | TRACK-PR-070 |
| `docs/ARCHITECTURE.md` | **GPT-3** | TRACK-PR-070 |
| `tests/test_project_intelligence_v2.py` | **GPT-3** | TRACK-PR-070 |
| `ai_team/progress_dashboard.py` | **GPT-4** | TRACK-PR-071 |
| `ai_team/telegram_controller.py` | **GPT-4** | TRACK-PR-071; broader Telegram ownership needs handoff |
| `tests/test_progress_dashboard.py` | **GPT-4** | TRACK-PR-071 |
| `ai_team/agent_dispatch.py` | **GPT-5** | TRACK-PR-072 |
| `ai_team/coordination_adapter.py` | **GPT-5** | TRACK-PR-072 |
| `ai_team/coordination_contracts.py` | **GPT-5** | TRACK-PR-072 |
| `ai_team/coordination_events.py` | **GPT-5** | TRACK-PR-072 |
| `ai_team/task_graph.py` | **GPT-5** | TRACK-PR-072 |
| `ai_team/team_coordinator.py` | **GPT-5** | TRACK-PR-072 |
| `ai_team/team_supervisor.py` | **GPT-5** | TRACK-PR-072 |
| `docs/COORDINATOR.md` | **GPT-5** | TRACK-PR-072 |
| `tests/test_coordination_layer.py` | **GPT-5** | TRACK-PR-072 |
| `tests/test_termux_health.py` | **GPT-6** | NIGHT-GPT6-TERMUX-001 |
| `docs/NIGHT_TERMUX_READINESS.md` | **GPT-6** | NIGHT-GPT6-TERMUX-001 |
| `ai_team/model_catalog.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/quota_ledger.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/smart_model_manager.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/router_adapter.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/model_events.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/model_report.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/model_cli.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `ai_team/telegram_model_bridge.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `tests/test_discovery_registry.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `tests/test_model_catalog.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `tests/test_model_cli.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `tests/test_quota_ledger.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `tests/test_router_adapter.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `tests/test_smart_model_manager.py` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `docs/GPT2_INTEGRATION_PLAN.md` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |
| `docs/MODEL_CATALOG_SMART_MANAGER.md` | **GPT-5** | NIGHT-GPT5-MODELS-001 / PR #73 |

## Machine-readable ownership mirror (all `state.json` entries)

This mirror exists so the human-readable OWNERSHIP.md remains complete for validator checks. The authoritative record is `state.json`.

| Resource | Owner | Exclusive | Status |
|---|---|---|---|
| `coordination/**` | GPT-1 | true | active |
| `AGENTS.md` | GPT-1 | true | active |
| `.codex/tools/ai_team_orchestrator.py` | ARENA-2 | true | active |
| `ai_team/dispatcher.py` | ARENA-1 | true | active |
| `tests/test_ai_team_orchestrator.py` | ARENA-1 | true | active |
| `tests/test_autonomy3_dispatcher.py` | ARENA-1 | true | active |
| `tests/test_free_router_guardrails.py` | ARENA-1 | true | active |
| `ai_team/skills.py` | ARENA-2 | true | active |
| `tests/test_skills.py` | ARENA-2 | true | active |
| `skills/**` | ARENA-2 | true | active |
| `llm_router.py` | GPT-3 | true | review_only |
| `ai_team/router_cooldowns.py` | GPT-3 | true | reserved |
| `tests/test_universal_router.py` | GPT-4 | true | review_only |
| `tests/test_llm_router_usage.py` | GPT-4 | true | review_only |
| `tests/test_router_reliability.py` | GPT-4 | true | reserved |
| `scripts/termux/**` | GPT-6 | true | review_only |
| `scripts/health_check.py` | GPT-6 | true | review_only |
| `tests/test_completion_regressions.py` | GPT-6 | true | review_only |
| `ai_team/agent_result.py` | GPT-5 | true | review_only |
| `tests/test_agent_result.py` | GPT-5 | true | review_only |
| `tests/test_provider_platform_dispatch_races.py` | GPT-1 | true | active |
| `ai_team/provider_platform.py` | GPT-3 | true | review_only |
| `tests/test_provider_platform_security.py` | GPT-1 | true | review_only |
| `tests/test_coordination.py` | GPT-1 | true | active |
| `docs/night/**` | GPT-2 | true | active |
| `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` | GPT-2 | true | active |
| `ai_team/router_policy.py` | GPT-3 | true | active |
| `ai_team/router_budget.py` | GPT-3 | true | active |
| `ai_team/router_errors.py` | GPT-3 | true | active |
| `docs/NIGHT_ROUTER_COMPATIBILITY.md` | GPT-3 | true | active |
| `scripts/night/**` | GPT-4 | true | active |
| `tests/night/**` | GPT-4 | true | active |
| `docs/NIGHT_QA_MATRIX.md` | GPT-4 | true | active |
| `.gitignore` | GPT-4 | true | active |
| `ai_team/project_intelligence.py` | GPT-3 | true | active |
| `docs/ARCHITECTURE.md` | GPT-3 | true | active |
| `tests/test_project_intelligence_v2.py` | GPT-3 | true | active |
| `ai_team/progress_dashboard.py` | GPT-4 | true | active |
| `ai_team/telegram_controller.py` | GPT-4 | true | active |
| `tests/test_progress_dashboard.py` | GPT-4 | true | active |
| `ai_team/agent_dispatch.py` | GPT-5 | true | active |
| `ai_team/coordination_adapter.py` | GPT-5 | true | active |
| `ai_team/coordination_contracts.py` | GPT-5 | true | active |
| `ai_team/coordination_events.py` | GPT-5 | true | active |
| `ai_team/task_graph.py` | GPT-5 | true | active |
| `ai_team/team_coordinator.py` | GPT-5 | true | active |
| `ai_team/team_supervisor.py` | GPT-5 | true | active |
| `docs/COORDINATOR.md` | GPT-5 | true | active |
| `tests/test_coordination_layer.py` | GPT-5 | true | active |
| `ai_team/model_catalog.py` | GPT-5 | true | active |
| `ai_team/quota_ledger.py` | GPT-5 | true | active |
| `ai_team/smart_model_manager.py` | GPT-5 | true | active |
| `ai_team/router_adapter.py` | GPT-5 | true | active |
| `ai_team/model_events.py` | GPT-5 | true | active |
| `ai_team/model_report.py` | GPT-5 | true | active |
| `ai_team/model_cli.py` | GPT-5 | true | active |
| `ai_team/telegram_model_bridge.py` | GPT-5 | true | active |
| `tests/test_discovery_registry.py` | GPT-5 | true | active |
| `tests/test_model_catalog.py` | GPT-5 | true | active |
| `tests/test_model_cli.py` | GPT-5 | true | active |
| `tests/test_quota_ledger.py` | GPT-5 | true | active |
| `tests/test_router_adapter.py` | GPT-5 | true | active |
| `tests/test_smart_model_manager.py` | GPT-5 | true | active |
| `docs/GPT2_INTEGRATION_PLAN.md` | GPT-5 | true | active |
| `docs/MODEL_CATALOG_SMART_MANAGER.md` | GPT-5 | true | active |
| `tests/test_termux_health.py` | GPT-6 | true | active |
| `docs/NIGHT_TERMUX_READINESS.md` | GPT-6 | true | active |

## Duplicate ownership scan — 2026-12-23T16:50:00Z

- **Only one in-progress task has an active lock:** `NIGHT-GPT1-COORD-001` (GPT-1, Hub #45 claim `8000478553`). No other task is `in_progress` or locked.
- **Zero exclusive ownership overlaps with different owners.** The validator and the ownership mirror agree on this.
- Overlapping non-done scopes are **parent/child or PR-umbrella records**, not simultaneous active ownership:
  - `RTR-02`/`RTR-05`/`RTR-07` (review, frozen PR #49) + `RTR-NOTSENT-001` (review, canonical PR #49) + `NIGHT-GPT3-ROUTER-001` (ready night audit) all touch `llm_router.py`/Router policy files. They are parts of one frozen PR and one night audit; only one executor may work that scope at a time.
  - `TERMUX-A-01`…`TERMUX-A-06` (review, frozen PR #50) + `NIGHT-GPT6-TERMUX-001` (ready night audit) all touch `scripts/termux/**` and the shared Termux health tests. They are umbrella/subtask and night-audit records; the night task is the active executor scope when claimed.
  - `COORD-001` (review, umbrella) + `NIGHT-GPT1-COORD-001` (in_progress, canonical PR #46) is the umbrella/task relationship, not two concurrent owners.
  - `TRACK-PR-070/071/072` are blocked/frozen and do not overlap the active night task scopes for their PRs.
- **Rule:** when a lock is active on a resource, any other task touching it must be blocked or explicitly handed off. The registry has no duplicate active lock today; this scan should be re-run after every new lock.


## Registry refresh — full ownership table (2026-12-24T02:50:00Z)

| Resource | Owner | Exclusive | Status | Notes |
|---|---|---|---|---|
| `coordination/**` | GPT-1 | True | active | Coordination documents, registry and validator maintained by GPT-1; updates through PR. |
| `AGENTS.md` | GPT-1 | True | active | Coordination protocol entry is maintained with the coordination PR. |
| `.codex/tools/ai_team_orchestrator.py` | ARENA-2 | True | active | GPT-2 decision D-0004 / Hub #45 comment 7919865470 releases this file from Arena-1 and grants Arena-2 scoped ownership only for SKILLS-TESTER-001. Arena-2 must obtain the task's confirmed claim/lock before editing. Do... |
| `ai_team/dispatcher.py` | ARENA-1 | True | active | Part of PR #42 ownership. Related implementation is merged (#42/#43/#48); Arena-1/Arena-2 are complete and on standby. Future changes require a new scoped task/claim. |
| `tests/test_ai_team_orchestrator.py` | ARENA-1 | True | active | PR #42 tests. |
| `tests/test_autonomy3_dispatcher.py` | ARENA-1 | True | active | PR #42 tests. |
| `tests/test_free_router_guardrails.py` | ARENA-1 | True | active | PR #42 tests. |
| `ai_team/skills.py` | ARENA-2 | True | active | Skills implementation; PR #43. Related implementation is merged (#42/#43/#48); Arena-1/Arena-2 are complete and on standby. Future changes require a new scoped task/claim. |
| `tests/test_skills.py` | ARENA-2 | True | active | Skills regression tests; PR #43. Related implementation is merged (#42/#43/#48); Arena-1/Arena-2 are complete and on standby. Future changes require a new scoped task/claim. |
| `skills/**` | ARENA-2 | True | active | Built-in data-only skill definitions; PR #43. Related implementation is merged (#42/#43/#48); Arena-1/Arena-2 are complete and on standby. Future changes require a new scoped task/claim. |
| `llm_router.py` | GPT-3 | True | review_only | GPT-3 exclusive ownership for RTR-NOTSENT-001 and PR #49; confirmed lock through 2026-12-23T03:45:00Z (Hub #45 comment 7936325828). GPT-2 disposition #7936674801: related PRs #47/#49 frozen after static acceptance; no... |
| `ai_team/router_cooldowns.py` | GPT-3 | True | reserved | Router cooldown source only if a confirmed RTR task requires it. |
| `tests/test_universal_router.py` | GPT-4 | True | review_only | GPT-4 exclusive test ownership; narrow RTR-NOTSENT-QA-001 lock through 2026-12-23T03:45:00Z, confirmed Hub #45 comment 7936325828. GPT-2 disposition #7936674801: related PRs #47/#49 frozen after static acceptance; no ... |
| `tests/test_llm_router_usage.py` | GPT-4 | True | review_only | Existing GPT-4 RTR-QA-001 PR #47 content only; the new RTR-NOTSENT-QA-001 lock does not authorize additional edits here without reporting/confirmation. GPT-2 disposition #7936674801: related PRs #47/#49 frozen after s... |
| `tests/test_router_reliability.py` | GPT-4 | True | reserved | Router reliability QA only. |
| `scripts/termux/**` | GPT-6 | True | review_only | GPT-6 implementation submitted in DRAFT PR #50; no further edits under submitted lock. Prior lock expires 2026-12-23T03:30:00Z; new lock required for any fixes. GPT-2 directive #7936909399: PR #50 remains Draft/frozen... |
| `scripts/health_check.py` | GPT-6 | True | review_only | GPT-6 PR #50 review only; local validation NOT RUN; new lock required for any fixes. GPT-2 directive #7936909399: PR #50 remains Draft/frozen; all repository-local checks and physical Android reboot NOT RUN. Fresh loc... |
| `tests/test_completion_regressions.py` | GPT-6 | True | review_only | GPT-6 PR #50 review only, limited to A-01..A-06; local pytest NOT RUN; new lock required for any fixes. GPT-2 directive #7936909399: PR #50 remains Draft/frozen; all repository-local checks and physical Android reboot... |
| `ai_team/agent_result.py` | GPT-5 | True | review_only | GPT-5 submitted standalone implementation in DRAFT PR #51; review only, no shared lifecycle integration. Lock expiry 2026-12-23T03:35:00Z. PR #51 merged in d26dc0b; GPT-5 task completed. No active lock; future edits r... |
| `tests/test_agent_result.py` | GPT-5 | True | review_only | GPT-5 PR #51 tests; local pytest NOT RUN; review only. PR #51 merged in d26dc0b; GPT-5 task completed. No active lock; future edits require a new task/claim. |
| `tests/test_provider_platform_dispatch_races.py` | GPT-1 | True | active | Isolated PR #44 test; no production provider source edit. |
| `ai_team/provider_platform.py` | GPT-3 | True | review_only | GPT-1 released legacy read-only review reservation and transferred exclusive edit ownership to GPT-3 for RTR-NOTSENT-001 only; confirmed in Hub #45 comment 7936325828, lock through 2026-12-23T03:45:00Z. This is not a ... |
| `tests/test_provider_platform_security.py` | GPT-1 | True | review_only | PR #25 proposed test file; review only while old-base port is decided. |
| `tests/test_coordination.py` | GPT-1 | True | active | Coordination validator regression tests. |
| `docs/night/**` | GPT-2 | True | active | Night integration acceptance notes under docs/night/. |
| `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` | GPT-2 | True | active | Primary deliverable of NIGHT-GPT2-ARCH-001; written only by GPT-2. |
| `ai_team/router_policy.py` | GPT-3 | True | active | NIGHT-GPT3-ROUTER-001 scope. |
| `ai_team/router_budget.py` | GPT-3 | True | active | NIGHT-GPT3-ROUTER-001 scope. |
| `ai_team/router_errors.py` | GPT-3 | True | active | NIGHT-GPT3-ROUTER-001 scope. |
| `docs/NIGHT_ROUTER_COMPATIBILITY.md` | GPT-3 | True | active | NIGHT-GPT3-ROUTER-001 scope. |
| `scripts/night/**` | GPT-4 | True | active | NIGHT-GPT4-QA-001 offline harness/QA scope; .gitignore only for an optional report-folder entry. |
| `tests/night/**` | GPT-4 | True | active | NIGHT-GPT4-QA-001 offline harness/QA scope; .gitignore only for an optional report-folder entry. |
| `docs/NIGHT_QA_MATRIX.md` | GPT-4 | True | active | NIGHT-GPT4-QA-001 offline harness/QA scope; .gitignore only for an optional report-folder entry. |
| `.gitignore` | GPT-4 | True | active | NIGHT-GPT4-QA-001 offline harness/QA scope; .gitignore only for an optional report-folder entry. |
| `ai_team/telegram_controller.py` | GPT-4 | True | active | TRACK-PR-071 / progress dashboard scope; broader Telegram ownership requires separate handoff. |
| `ai_team/model_catalog.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/quota_ledger.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/smart_model_manager.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/router_adapter.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/model_events.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/model_report.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/model_cli.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `ai_team/telegram_model_bridge.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_discovery_registry.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_model_catalog.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_model_cli.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_quota_ledger.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_router_adapter.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_smart_model_manager.py` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `docs/GPT2_INTEGRATION_PLAN.md` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `docs/MODEL_CATALOG_SMART_MANAGER.md` | GPT-5 | True | active | NIGHT-GPT5-MODELS-001 / PR #73 model-manager scope. |
| `tests/test_termux_health.py` | GPT-6 | True | active | NIGHT-GPT6-TERMUX-001 Termux health test scope. |
| `docs/NIGHT_TERMUX_READINESS.md` | GPT-6 | True | active | NIGHT-GPT6-TERMUX-001 readiness report scope. |
| `ai_team/project_intelligence.py` | GPT-7 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `docs/ARCHITECTURE.md` | GPT-7 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `tests/test_project_intelligence_v2.py` | GPT-7 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/progress_dashboard.py` | GPT-8 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `tests/test_progress_dashboard.py` | GPT-8 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/agent_dispatch.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/coordination_adapter.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/coordination_contracts.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/coordination_events.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/task_graph.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/team_coordinator.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `ai_team/team_supervisor.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `docs/COORDINATOR.md` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `tests/test_coordination_layer.py` | GPT-9 | True | active | Ownership transferred by GPT-2 decision comment 8016153672 (2026-12-24); successor work by the new assignee. |
| `tests/test_project_intelligence_v3_regressions.py` | GPT-7 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `tests/test_project_intelligence_benchmark.py` | GPT-7 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `ai_team/skills_v2.py` | GPT-10 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `tests/test_skills_v2_hardening.py` | GPT-10 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `docs/SKILLS_V2_HARDENING.md` | GPT-10 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `ai_team/secret_scan.py` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `ai_team/notify.py` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `ai_team/tool_sets.py` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `ai_team/acceptance.py` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `ai_team/service.py` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `tests/test_appsec_redaction.py` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `docs/security/APPSEC_AUDIT_2026-12-23.md` | GPT-11 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |
| `tests/test_router_night_gpt3_regressions.py` | GPT-3 | True | active | Task-specific ownership per GPT-2 decision comment 8016153672 (2026-12-24). |

| `ai_team/execution_guard.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #102 scope (previously unowned). |
| `tests/test_execution_guard.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #102 test scope. |
| `ai_team/task_store.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #104 scope. |
| `tests/test_task_store.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #104 test scope. |
| `ai_team/project_registry.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #119 scope. |
| `tests/test_project_registry.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #119 test scope. |
| `ai_team/task_status.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #142 scope. |
| `tests/test_task_status.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #142 test scope. |
| `ai_team/task_control.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #149 canonical / #148 duplicate. |
| `tests/test_task_control.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #149/#148 test scope. |
| `ai_team/supervisor.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #150 scope. |
| `tests/test_supervisor_hung_orphan.py` | EXECUTION-PLANNER | True | active | #161 F-05 owner row; PR #150 test scope. |
| `ai_team/route_readiness.py` | GPT-3 | True | active | #161 F-05 owner row; PR #151 scope. |
| `tests/test_route_readiness.py` | GPT-3 | True | active | #161 F-05 owner row; PR #151 test scope. |
| `tests/test_route_dispatch_safety.py` | GPT-3 | True | active | #161 F-05 owner row; PR #156 test scope. |
| `tests/test_router_policy_free_failclosed.py` | GPT-3 | True | active | #161 F-05 owner row; PR #170 test scope. |
| `GLOSSARY.md` | GPT-2 | True | active | #161 F-05 owner row; PR #118 docs scope. |
| `docs/adr/**` | GPT-2 | True | active | #161 F-05 owner row; PR #118 ADR scope. |
