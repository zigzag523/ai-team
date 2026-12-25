# Safe Integration Order — PRs #69–73 (for merge-gate acceptance)

Prepared by chief-planner for `NIGHT-ARCH-001` / issue #76. This is a proposal, not a merge authorization. No merge has been performed. All SHAs are live as of 2026-12-23T16:50:00Z.

## Current baselines

- `main`: `7c800d5afee45994a76056e124e344e317f78a57` (includes merged #55/#56).
- PR #69: `integration/audit-fixes` → `6546ff5aaf2680968b70c2756e62e88644e63e05`, 29 commits, 34 files, base main.
- PR #70: `feat/project-intelligence-v2` → `14f8391a47a9278a1ebfd20d54084badbd8d5d61`, 1 commit, 3 files.
- PR #71: `feat/telegram-progress-dashboard-v2` → `ceed9bd644c87066a8c844f43ea492d64967b5ff`, 1 commit, 3 files.
- PR #72: `feat/autonomous-team-coordinator` → `214f4ac13475d30483c1886dbb8c6a66517c255b`, 1 commit, 9 files.
- PR #73: `GPT-5` → `ab6bb28f18c80a6c8767c9c471054dd74c1dc171`, 1 commit, 16 files.

## Dependency graph

```text
#55/#56 (already merged) ──► main 7c800d5a

#57..#68 (component proposals) ──► #69 (integration snapshot)
#69 ──► #72 (coordinator engine/test gate) ──► #71 (dashboard UI contract)
#69 ──► #73 (model manager / Router adapter) ──► router-planner Router boundary (#49)
#70 (project intelligence) ── independent base, but shares test infrastructure with #69
#50 (Termux draft) ── #68 (Termux health, included in #69)
```

Key overlaps/risks:
- #69 owns the integration of `.codex/tools/ai_team_orchestrator.py` (executor-2), executor-1 dispatcher tests, worktree/tool/memory/skills v2/termos health files. It is a snapshot, not a second implementation.
- #72 introduces coordination contracts/task graph/team coordinator; it must not redefine TaskStore/EventStore schemas already used by #69/#71 without an adapter.
- #73 introduces model catalog/quota ledger/router adapter; it must preserve Router Policy, paid guards, FREE_FIRST and uncertain-result semantics from #69/router-planner #49.
- #71 adds a live dashboard; it may read coordinator/task events but must not become the source of truth.
- #70 changes project-intelligence ranking/warnings; it must preserve critical warnings and legacy profiles.
- #50 is a separate Termux draft; #68 is already inside #69. Do not merge both Termux paths blindly.

## Safe order (proposal)

1. **Freeze:** no merge/deploy. merge-gate records live SHAs and runs offline acceptance for each PR.
2. **Router baseline:** resolve/focus #47/#49 with offline tests (router-planner/bug-hunter), then merge as the Router baseline. Do not start #72/#73 integration until the Router boundary is stable.
3. **P0/P1/P2 bundle:** treat #69 as the integration candidate. Either merge #69 alone and close/supersede #57–68, or merge the components first and re-run/rebase #69. Do not merge #69 and all components simultaneously.
4. **Termux:** merge/accept #68's Termux health through #69; treat #50 as a separate draft requiring its own offline fault-injection and physical-reboot plan. No automatic #50+#68 merge.
5. **Project Intelligence:** merge #70 only after #69's test gate and critical-warning tests pass; keep legacy profiles.
6. **Coordinator/Dashboard:** merge #72 only after #69/#71 interface checks; then #71 dashboard against the coordinator/task-event contract. #72 before #71 if the dashboard depends on coordinator APIs; otherwise pair them.
7. **Model Manager:** merge #73 only after #69 and the router-planner Router boundary; run offline quota/uncertainty regressions and confirm no paid/Tooken route bypass.
8. **Final acceptance:** merge-gate records per-PR ACCEPT FOR NEXT REVIEW / NEEDS FIX / BLOCKED, exact commands/results, and a final dependency-ordered merge plan. chief-planner does not merge.

## Acceptance gates before any merge

- Exact live SHA/base/head recorded and re-fetched immediately before the decision.
- Offline focused tests pass on the exact head; no live provider/Telegram/Android calls.
- No scope/ownership violations per `coordination.validate`; no forbidden paths; no duplicate active locks.
- No data-loss/migration risk; no paid route/budget/policy bypass; Free-first preserved.
- Independent review disposition recorded; all blocking findings closed.
- GitHub Actions is BLOCKED/UNAVAILABLE (billing) and is never cited as a test result.

## NOT VERIFIED

- Physical Android reboot / 24-7 Termux uptime.
- Live provider/Telegram/integration behavior.
- GitHub Actions results (billing-blocked before steps).
- Any merge outcome (none performed).
