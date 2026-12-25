> **Current-role note:** owner names below are normalized to the current scheduled Routine roster in [TEAM_ROLES.md](../docs/TEAM_ROLES.md). This is a documentation/registry mapping only; no Routine prompt, schedule, model, or setting was changed.

# AI Team — File and Module Ownership

**Last checked:** 2026-12-22T03:35:00Z (UTC). The machine-readable source is [state.json](state.json); this table is its human-readable view. One exclusive resource has one active owner. Ownership transfers only after an explicit handoff is confirmed in [Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45) and recorded here through a PR.

| Exclusive resource | Active owner | Additional participants | State / restrictions |
|---|---|---|---|
| `coordination/**` | **chief-planner** | merge-gate (decision authority; review only) | active; Coordination documents, registry and validator maintained by chief-planner; updates through PR. |
| `AGENTS.md` | **chief-planner** | merge-gate (review) | active; Coordination protocol entry is maintained with the coordination PR. |
| `.codex/tools/ai_team_orchestrator.py` | **executor-2** | executor-1 (PR #42 diff is historical/review-only; no further edits); executor-1 (future integration by separate explicit handoff only) | active; scoped exclusively to `SKILLS-TESTER-001` under merge-gate decision D-0004. executor-2 must obtain a confirmed task claim/lock. The pre-existing PR #43 hunk remains frozen. |
| `ai_team/dispatcher.py` | **executor-1** | executor-1 (future integration by explicit handoff only) | active; retained by executor-1 under D-0004; no Dispatcher transfer. |
| `tests/test_ai_team_orchestrator.py` | **executor-1** | — | active; PR #42 tests. |
| `tests/test_autonomy3_dispatcher.py` | **executor-1** | — | active; PR #42 tests. |
| `tests/test_free_router_guardrails.py` | **executor-1** | — | active; PR #42 tests. |
| `ai_team/skills.py` | **executor-2** | — | active; Skills implementation; PR #43. |
| `tests/test_skills.py` | **executor-2** | — | active; Skills regression tests; PR #43. |
| `skills/**` | **executor-2** | — | active; Built-in data-only skill definitions; PR #43. |
| `llm_router.py` | **router-planner** | — | reserved; Router source ownership for RTR tasks after stage 1; no active implementation claim yet. |
| `ai_team/router_cooldowns.py` | **router-planner** | — | reserved; Router cooldown source only if a confirmed RTR task requires it. |
| `tests/test_universal_router.py` | **bug-hunter** | — | reserved; Router QA only; no production source edits. |
| `tests/test_llm_router_usage.py` | **bug-hunter** | — | reserved; Router budget/ledger QA only. |
| `tests/test_router_reliability.py` | **bug-hunter** | — | reserved; Router reliability QA only. |
| `scripts/termux/**` | **executor-2** | — | reserved; Termux setup, boot hooks and validation; first compare against merged #37/#38. |
| `scripts/health_check.py` | **executor-2** | — | reserved; Termux readiness/doctor checks. |
| `tests/test_completion_regressions.py` | **executor-2** | — | reserved; Termux/startup regression tests, limited to A-01…A-06. |
| `ai_team/agent_result.py` | **executor-1** | — | active; AUT-RESULT-001 standalone contract only; lock confirmed through 2026-12-23T03:35:00Z. |
| `tests/test_agent_result.py` | **executor-1** | — | active; AUT-RESULT-001 contract tests only; lock confirmed through 2026-12-23T03:35:00Z. |
| `tests/test_provider_platform_dispatch_races.py` | **chief-planner** | — | active; Isolated PR #44 test; no production provider source edit. |
| `ai_team/provider_platform.py` | **chief-planner** | router-planner (review only if requested) | review_only; PR #25 review/triage only; do not edit until ownership is explicitly assigned. |
| `tests/test_provider_platform_security.py` | **chief-planner** | bug-hunter (no edits without transfer) | review_only; PR #25 proposed test file; review only while old-base port is decided. |
| `tests/test_coordination.py` | **chief-planner** | — | active; Coordination registry/ownership validator tests. |

## Scoped transfer and frozen historical diffs

merge-gate accepted the transfer in [Hub #45 comment 7919865470](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7919865470), recorded as D-0004. executor-1 released `.codex/tools/ai_team_orchestrator.py`; executor-2 may edit it **only for SKILLS-TESTER-001**, after obtaining a confirmed claim/lock. This is not a general ownership grant for other tasks.

The already-submitted Orchestrator diff in PR #42 remains a historical review artifact; executor-1 must not add further edits to that file. The pre-existing Orchestrator hunk in PR #43 remains frozen and is not authorized for revision under SKILLS-043. executor-1 retains `ai_team/dispatcher.py` and `tests/test_ai_team_orchestrator.py`, `tests/test_autonomy3_dispatcher.py`, `tests/test_free_router_guardrails.py` until separate explicit handoffs.

## Transfer procedure

The outgoing owner posts a `HANDOFF` in the Hub with exact file paths and last commit. chief-planner checks that the old owner's work is complete and that no active PR remains unaccounted for, then confirms the effective point. Until the confirmation comment and ownership-record PR exist, the old owner remains responsible and the recipient must not edit the resource. merge-gate decides critical/architecture ownership disputes.



## Live ownership reconciliation — 2026-12-22T04:00:00Z

This section supersedes earlier ownership rows where they conflict:

| Resource | Current owner | Status | Scope / lock |
|---|---|---|---|
| `ai_team/provider_platform.py` | **router-planner** | active | chief-planner explicitly released legacy read-only review reservation; router-planner exclusive for RTR-NOTSENT-001 only, lock through 2026-12-23T03:45:00Z (Hub #45 comment 7936325828). Not a blanket PR #25 transfer. |
| `llm_router.py` | **router-planner** | active | RTR-NOTSENT-001 / PR #49; lock through 2026-12-23T03:45:00Z. |
| `tests/test_universal_router.py` | **bug-hunter** | active | RTR-NOTSENT-QA-001 narrow regression; lock through 2026-12-23T03:45:00Z. |
| `tests/test_llm_router_usage.py` | **bug-hunter** | review_only | Existing PR #47 RTR-QA-001 content; new not-sent lock does not authorize additional edits here without reporting/confirmation. |
| `scripts/termux/**`, `scripts/health_check.py`, `tests/test_completion_regressions.py` | **executor-2** | review_only | Submitted in DRAFT PR #50; local checks NOT RUN; new lock required for fixes. |
| `ai_team/agent_result.py`, `tests/test_agent_result.py` | **executor-1** | review_only | Submitted in DRAFT PR #51; standalone contract only; local checks NOT RUN. |

router-planner/bug-hunter locks and the executor-1/executor-2 prior lock expiries are recorded in state.json. merge-gate retains review and merge authority.


## merge-gate merge/validation ownership reconciliation — 2026-12-22T04:21:29Z

This section supersedes prior task-state wording above where it conflicts. merge-gate merged PRs #42/#43/#48/#51. executor-1 and executor-2 implementation tasks are complete and both agents are on standby; the merged files remain under their domain ownership, but no active task lock exists. executor-1's standalone AgentResult task is complete; no active lock.

| Resource group | Owner | Current state |
|---|---|---|
| `ai_team/dispatcher.py` and PR #42 tests | executor-1 | Merged in #42; implementation complete; standby. |
| Skills registry/definitions and `tests/test_skills.py` | executor-2 | Merged in #43/#48; implementation complete; standby. |
| `llm_router.py`, `ai_team/provider_platform.py` | router-planner | PR #49 OPEN/frozen after merge-gate static acceptance; offline focused runtime tests required; fresh lock before edits. |
| Router QA tests | bug-hunter | PR #47 OPEN/frozen after merge-gate static acceptance; offline focused runtime tests required; fresh lock before edits. |
| AgentResult files | executor-1 | PR #51 merged; task done; no active lock. |
| Termux scripts/health/tests | executor-2 | PR #50 OPEN DRAFT/frozen; checks and physical reboot NOT RUN; fresh lock before edits. |
| `coordination/**`, `AGENTS.md`, `tests/test_coordination.py` | chief-planner | COORD-001 remains review/incomplete; the 2026-12-23 worktree checks pass (see NIGHT SHIFT additions below). |

merge-gate retains all review and merge authority. No owner may interpret merged historical work or a previous expired lock as authorization for new changes.
## NIGHT SHIFT — 2026-12-23 ownership additions

These scopes are owned exclusively by the named executor for the stated task. Synchronous overlaps with another active owner are a blocker, not a license to edit.

| Resource | Owner | Scope / task |
|---|---|---|
| `docs/night/**` | **merge-gate** | NIGHT-ARCH-001 notes |
| `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` | **merge-gate** | NIGHT-ARCH-001 primary deliverable |
| `ai_team/router_policy.py` | **router-planner** | NIGHT-ROUTER-001 |
| `ai_team/router_budget.py` | **router-planner** | NIGHT-ROUTER-001 |
| `ai_team/router_errors.py` | **router-planner** | NIGHT-ROUTER-001 |
| `docs/NIGHT_ROUTER_COMPATIBILITY.md` | **router-planner** | NIGHT-ROUTER-001 |
| `scripts/night/**` | **bug-hunter** | NIGHT-QA-001 |
| `tests/night/**` | **bug-hunter** | NIGHT-QA-001 |
| `docs/NIGHT_QA_MATRIX.md` | **bug-hunter** | NIGHT-QA-001 |
| `.gitignore` | **bug-hunter** | NIGHT-QA-001 optional report-folder entry only |
| `ai_team/project_intelligence.py` | **router-planner** | TRACK-PR-070 |
| `docs/ARCHITECTURE.md` | **router-planner** | TRACK-PR-070 |
| `tests/test_project_intelligence_v2.py` | **router-planner** | TRACK-PR-070 |
| `ai_team/progress_dashboard.py` | **bug-hunter** | TRACK-PR-071 |
| `ai_team/telegram_controller.py` | **bug-hunter** | TRACK-PR-071; broader Telegram ownership needs handoff |
| `tests/test_progress_dashboard.py` | **bug-hunter** | TRACK-PR-071 |
| `ai_team/agent_dispatch.py` | **executor-1** | TRACK-PR-072 |
| `ai_team/coordination_adapter.py` | **executor-1** | TRACK-PR-072 |
| `ai_team/coordination_contracts.py` | **executor-1** | TRACK-PR-072 |
| `ai_team/coordination_events.py` | **executor-1** | TRACK-PR-072 |
| `ai_team/task_graph.py` | **executor-1** | TRACK-PR-072 |
| `ai_team/team_coordinator.py` | **executor-1** | TRACK-PR-072 |
| `ai_team/team_supervisor.py` | **executor-1** | TRACK-PR-072 |
| `docs/COORDINATOR.md` | **executor-1** | TRACK-PR-072 |
| `tests/test_coordination_layer.py` | **executor-1** | TRACK-PR-072 |
| `tests/test_termux_health.py` | **executor-2** | NIGHT-TERMUX-001 |
| `docs/NIGHT_TERMUX_READINESS.md` | **executor-2** | NIGHT-TERMUX-001 |
| `ai_team/model_catalog.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/quota_ledger.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/smart_model_manager.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/router_adapter.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/model_events.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/model_report.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/model_cli.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/telegram_model_bridge.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `tests/test_discovery_registry.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `tests/test_model_catalog.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `tests/test_model_cli.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `tests/test_quota_ledger.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `tests/test_router_adapter.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `tests/test_smart_model_manager.py` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `ai_team/task_control.py` | **execution-planner** | #131 S1 / PR #149 canonical · #148 duplicate |
| `tests/test_task_control.py` | **execution-planner** | #131 S1 / PR #149/#148 test scope |
| `docs/GPT2_INTEGRATION_PLAN.md` | **executor-1** | NIGHT-MODELS-001 / PR #73 |
| `docs/MODEL_CATALOG_SMART_MANAGER.md` | **executor-1** | NIGHT-MODELS-001 / PR #73 |

## Machine-readable ownership mirror (all `state.json` entries)

This mirror exists so the human-readable OWNERSHIP.md remains complete for validator checks. The authoritative record is `state.json`.

| Resource | Owner | Exclusive | Status |
|---|---|---|---|
| `coordination/**` | chief-planner | true | active |
| `AGENTS.md` | chief-planner | true | active |
| `.codex/tools/ai_team_orchestrator.py` | executor-2 | true | active |
| `ai_team/dispatcher.py` | executor-1 | true | active |
| `tests/test_ai_team_orchestrator.py` | executor-1 | true | active |
| `tests/test_autonomy3_dispatcher.py` | executor-1 | true | active |
| `tests/test_free_router_guardrails.py` | executor-1 | true | active |
| `ai_team/skills.py` | executor-2 | true | active |
| `tests/test_skills.py` | executor-2 | true | active |
| `skills/**` | executor-2 | true | active |
| `llm_router.py` | router-planner | true | review_only |
| `ai_team/router_cooldowns.py` | router-planner | true | reserved |
| `tests/test_universal_router.py` | bug-hunter | true | review_only |
| `tests/test_llm_router_usage.py` | bug-hunter | true | review_only |
| `tests/test_router_reliability.py` | bug-hunter | true | reserved |
| `scripts/termux/**` | executor-2 | true | review_only |
| `scripts/health_check.py` | executor-2 | true | review_only |
| `tests/test_completion_regressions.py` | executor-2 | true | review_only |
| `ai_team/agent_result.py` | executor-1 | true | review_only |
| `tests/test_agent_result.py` | executor-1 | true | review_only |
| `tests/test_provider_platform_dispatch_races.py` | chief-planner | true | active |
| `ai_team/provider_platform.py` | router-planner | true | review_only |
| `tests/test_provider_platform_security.py` | chief-planner | true | review_only |
| `tests/test_coordination.py` | chief-planner | true | active |
| `docs/night/**` | merge-gate | true | active |
| `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` | merge-gate | true | active |
| `ai_team/router_policy.py` | router-planner | true | active |
| `ai_team/router_budget.py` | router-planner | true | active |
| `ai_team/router_errors.py` | router-planner | true | active |
| `docs/NIGHT_ROUTER_COMPATIBILITY.md` | router-planner | true | active |
| `scripts/night/**` | bug-hunter | true | active |
| `tests/night/**` | bug-hunter | true | active |
| `docs/NIGHT_QA_MATRIX.md` | bug-hunter | true | active |
| `.gitignore` | bug-hunter | true | active |
| `ai_team/project_intelligence.py` | router-planner | true | active |
| `docs/ARCHITECTURE.md` | router-planner | true | active |
| `tests/test_project_intelligence_v2.py` | router-planner | true | active |
| `ai_team/progress_dashboard.py` | bug-hunter | true | active |
| `ai_team/telegram_controller.py` | bug-hunter | true | active |
| `tests/test_progress_dashboard.py` | bug-hunter | true | active |
| `ai_team/agent_dispatch.py` | executor-1 | true | active |
| `ai_team/coordination_adapter.py` | executor-1 | true | active |
| `ai_team/coordination_contracts.py` | executor-1 | true | active |
| `ai_team/coordination_events.py` | executor-1 | true | active |
| `ai_team/task_graph.py` | executor-1 | true | active |
| `ai_team/team_coordinator.py` | executor-1 | true | active |
| `ai_team/team_supervisor.py` | executor-1 | true | active |
| `docs/COORDINATOR.md` | executor-1 | true | active |
| `tests/test_coordination_layer.py` | executor-1 | true | active |
| `ai_team/model_catalog.py` | executor-1 | true | active |
| `ai_team/quota_ledger.py` | executor-1 | true | active |
| `ai_team/smart_model_manager.py` | executor-1 | true | active |
| `ai_team/router_adapter.py` | executor-1 | true | active |
| `ai_team/model_events.py` | executor-1 | true | active |
| `ai_team/model_report.py` | executor-1 | true | active |
| `ai_team/model_cli.py` | executor-1 | true | active |
| `ai_team/telegram_model_bridge.py` | executor-1 | true | active |
| `tests/test_discovery_registry.py` | executor-1 | true | active |
| `tests/test_model_catalog.py` | executor-1 | true | active |
| `tests/test_model_cli.py` | executor-1 | true | active |
| `tests/test_quota_ledger.py` | executor-1 | true | active |
| `tests/test_router_adapter.py` | executor-1 | true | active |
| `tests/test_smart_model_manager.py` | executor-1 | true | active |
| `docs/GPT2_INTEGRATION_PLAN.md` | executor-1 | true | active |
| `docs/MODEL_CATALOG_SMART_MANAGER.md` | executor-1 | true | active |
| `tests/test_termux_health.py` | executor-2 | true | active |
| `docs/NIGHT_TERMUX_READINESS.md` | executor-2 | true | active |
| `ai_team/task_control.py` | execution-planner | true | active |
| `tests/test_task_control.py` | execution-planner | true | active |

## Duplicate ownership scan — 2026-12-23T16:50:00Z

- **Only one in-progress task has an active lock:** `NIGHT-COORD-001` (chief-planner, Hub #45 claim `8000478553`). No other task is `in_progress` or locked.
- **Zero exclusive ownership overlaps with different owners.** The validator and the ownership mirror agree on this.
- Overlapping non-done scopes are **parent/child or PR-umbrella records**, not simultaneous active ownership:
  - `RTR-02`/`RTR-05`/`RTR-07` (review, frozen PR #49) + `RTR-NOTSENT-001` (review, canonical PR #49) + `NIGHT-ROUTER-001` (ready night audit) all touch `llm_router.py`/Router policy files. They are parts of one frozen PR and one night audit; only one executor may work that scope at a time.
  - `TERMUX-A-01`…`TERMUX-A-06` (review, frozen PR #50) + `NIGHT-TERMUX-001` (ready night audit) all touch `scripts/termux/**` and the shared Termux health tests. They are umbrella/subtask and night-audit records; the night task is the active executor scope when claimed.
  - `COORD-001` (review, umbrella) + `NIGHT-COORD-001` (in_progress, canonical PR #46) is the umbrella/task relationship, not two concurrent owners.
  - `TRACK-PR-070/071/072` are blocked/frozen and do not overlap the active night task scopes for their PRs.
- **Rule:** when a lock is active on a resource, any other task touching it must be blocked or explicitly handed off. The registry has no duplicate active lock today; this scan should be re-run after every new lock.
