# PR Inventory — full live ledger (registry-refreshed 2026-12-24T02:50:00Z)

Registered in `coordination/state.json` (23 PRs). Open PRs are not part of `main`. All heads live at refresh time; re-fetch before any action.

| PR | State | Base | Head (branch) | HEAD short | Files | Task | Behind main | Disposition |
|---|---|---|---|---|---|---|---|---|
| #25 | open | integration/validate-pr23-pr24 | `fix/provider-transport-billing-safety` → `24324e5e7568` | 24324e5e | 2 | `PROVIDER-25-PORT` | 221 | OPEN — not in main |
| #26 | open | integration/validate-pr23-pr24 | `fix/router-policy-budget-safety` → `7b8eed8c5c48` | 7b8eed8c | 5 | `ROUTER-26-PORT` | 221 | OPEN — not in main |
| #37 | merged | main | `integration/termux-validation` → `d00fc09bae98` | d00fc09b | 79 | `HISTORY-037` | 0 | MERGED |
| #38 | merged | main | `feat/complete-ai-team` → `03482628f1ac` | 03482628 | 10 | `HISTORY-038` | 0 | MERGED |
| #42 | merged | main | `arena/e92cdc42-ai-team` → `27331360aeab` | 27331360 | 5 | `RECOVERY-042` | 0 | MERGED |
| #43 | merged | main | `arena/f0f0314a-ai-team` → `8ab01c5132d9` | 8ab01c51 | 12 | `SKILLS-043` | 0 | MERGED |
| #44 | open | main | `gpt1/provider-billing-race-regression` → `88688e514b25` | 88688e51 | 1 | `PROVIDER-RACE-044` | 74 | OPEN — not in main |
| #46 | merged | main | `feature/coordination-hub` → `f91a54ff158c` | f91a54ff | 14 | `NIGHT-GPT1-COORD-001` | 0 | MERGED |
| #47 | open | main | `gpt4/router-regression-tests` → `474bad00308a` | 474bad00 | 2 | `RTR-QA-001` | 74 | OPEN — not in main |
| #48 | merged | main | `arena/8bbd95b6-ai-team` → `7a3cfcd1b9f5` | 7a3cfcd1 | 2 | `SKILLS-TESTER-001` | 0 | MERGED |
| #49 | open | main | `gpt3/router-rtr-02-05-07` → `ed1017c35f26` | ed1017c3 | 2 | `RTR-NOTSENT-001` | 74 | OPEN — not in main |
| #50 | open | main | `gpt6/termux-readiness-hardening` → `be84fff2f006` | be84fff2 | 3 | `TERMUX-A-01` | 74 | OPEN — not in main |
| #51 | merged | main | `feature/aut-result-001` → `2531653b83ab` | 2531653b | 2 | `AUT-RESULT-001` | 0 | MERGED |
| #55 | merged | main | `gpt1/universal-router-diagnostics-001` → `e9a5e9fa6cd6` | e9a5e9fa | 13 | `HISTORY-055` | 0 | MERGED |
| #56 | merged | main | `fix/analytics-readonly-001` → `0b24396fec0e` | 0b24396f | 2 | `HISTORY-056` | 0 | MERGED |
| #70 | open | main | `feat/project-intelligence-v2` → `14f8391a47a9` | 14f8391a | 3 | `NIGHT-GPT7-PROJECT-INTEL-001` | 58 | OPEN — not in main |
| #71 | open | main | `feat/telegram-progress-dashboard-v2` → `ceed9bd644c8` | ceed9bd6 | 3 | `NIGHT-GPT8-TELEGRAM-PROGRESS-001` | 58 | OPEN — not in main |
| #72 | open | main | `feat/autonomous-team-coordinator` → `214f4ac13475` | 214f4ac1 | 9 | `NIGHT-GPT9-DAG-DELEGATION-001` | 58 | OPEN — not in main |
| #73 | open | main | `GPT-5` → `2ae2f4cb0170` | 2ae2f4cb | 16 | `NIGHT-GPT5-MODELS-001` | 58 | OPEN — not in main |
| #86 | open | main | `gpt2/night-integration-acceptance-2026-12-23` → `6ec54450cea2` | 6ec54450 | 7 | `NIGHT-GPT2-ARCH-001` | 58 | OPEN — not in main |
| #91 | open | main | `gpt3/night-router-077` → `7b8ba5961a7a` | 7b8ba596 | 6 | `NIGHT-GPT3-ROUTER-001` | 58 | OPEN — not in main |
| #92 | open | main | `gpt6/termux-runtime-001` → `db7735a4b49c` | db7735a4 | 8 | `NIGHT-GPT6-TERMUX-001` | 58 | OPEN — not in main |
| #93 | open | main | `gpt4/night-qa-001` → `0836e08bec60` | 0836e08b | 14 | `NIGHT-GPT4-QA-001` | 58 | OPEN — not in main |

## Not registered — integration/scope-deferred

| PR | State | Head | Files | Why not registered | Disposition |
|---|---|---|---|---|---|
| #69 | open | `6546ff5aaf2680968b70c2756e62e88644e63e05` | 34 | Integration branch of #57–68 spanning multiple owner zones (AI Team modules, skills, termux, tests); per-file ownership cannot be assigned without fabricating transfers. | Ownership disposition deferred (D-0009); read-only; do not merge as a substitute for reconciling components. |
| #94 | open | `5dc95668d781ced321720b3f77ab1e57dfaefb33` | 3 | CI workflow candidate touching `.github/workflows/ci.yml` (GPT-4), `llm_router.py` (GPT-3) and `.codex/tools/ai_team_orchestrator.py` (ARENA-2) — three owners in one PR. | Ownership disposition deferred; repeat local checks on live head before requesting the per-PR billing waiver. |
| #95 | open | `438149a5f07c83beadebf272086f2afb9194a016` | 100 | Integration snapshot merging #69–#73/#91–#93 plus audit hunks, with P1/P2 defects and scope/ownership violations; zero independent reviews. | **NO MERGE** (D-0008); fixed successor required; CI BLOCKED_BILLING, never green. |

## Key facts

- main is 9594b4ee3d703aa985d88e29113932154a413682 (merge PR #46). #46 is merged; its PR head `f91a54ff158c65f7354044a9359858e846606564` is a last-verified snapshot for the merged record.
- #25/#26 are 221 commits behind on `integration/validate-pr23-pr24` — read-only triage only.
- #44/#47/#49/#50 are 74 commits behind; #70–#73/#86/#91–#93 are 58 commits behind.
- #49 is CONFLICTING/DIRTY and frozen; #93 is FAIL_LOCAL and must not be relabeled PASS; #95 has 0 reviews and no valid CI signal.

## Bug Hunter fixes — verified, not registered (2026-12-24T03:57Z)

| PR | State | Head | Files | Verification | Disposition |
|---|---|---|---|---|---|
| #100 | open | `fix/lease-acquire-race` → `9f92b89fde479c42671c7407c92e02f2879932b9` | 2 (`ai_team/leases.py`, `tests/test_leases_concurrent.py`) | MERGEABLE; CI BLOCKED_BILLING; full suite 3.11/3.13: 1086 passed, 1 deselected (pre-existing watch test), 232 subtests; new concurrency test passes. | Bug Hunter fix; GPT-2 independent review/merge required; not registered (Bug Hunter not a participant). |
| #101 | open | `fix/agent-state-race` → `a9558dc0e873d6ab495b7b08e1b89cdaf1f92f6d` | 2 (`ai_team/agent_registry.py`, `tests/test_agent_registry_concurrent.py`) | MERGEABLE; CI BLOCKED_BILLING; full suite 3.13: 1086 passed, 1 deselected, 232 subtests; 3.11: 1085 passed + 1 flaky telegram heartbeat test that passes in isolation; new concurrency test passes. | Bug Hunter fix; GPT-2 independent review/merge required; not registered. |

## QA residual / Bug Hunter reports (2026-12-24)

| Report | Severity | Owner / task | Status |
|---|---|---|---|
| Issue #98 / BH-02 — terminal replay after definite failure returns a dead reservation and blocks FREE_FIRST fallback | High / P1 | GPT-5 / `QA-73-01-RESIDUAL` | Open; not fixed on main or #73; sequential continuation of NIGHT-GPT5-MODELS-001. |
| BH-03 — non-dict journal entries (`null`/number/string/list) crash `collect_task_progress` | Medium / P2 | GPT-8 / `QA-71-01-RESIDUAL` | Open; ownership resolved to GPT-8 per 8016153672 §5; `telegram_controller.py` remains GPT-4. |
| Watch test red on main (`test_watch_empty_routes...` patches `time.sleep` but the implementation sleeps via auth recovery) | Test/implementation | Fixed in unmerged #95 via `_sleep` indirection; 1540/296 on 3.13 | Pre-existing on main-based branches; not fixed on main; #95 NO MERGE (D-0008). |
