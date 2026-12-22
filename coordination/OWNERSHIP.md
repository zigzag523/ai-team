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
| `coordination/**`, `AGENTS.md`, `tests/test_coordination.py` | GPT-1 | COORD-001 remains review/incomplete; four repository-local checks NOT RUN because no Git checkout is mounted. |

GPT-2 retains all review and merge authority. No owner may interpret merged historical work or a previous expired lock as authorization for new changes.
