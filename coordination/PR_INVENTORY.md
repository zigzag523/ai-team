# PR Inventory — PRs #46–73 + post-73 records (live as of 2026-12-25T09:50:00Z)

This is the full PR ledger for the night task scope plus the post-73 open PRs recorded by the minimal F-05 slice. `state.json` contains the task/ownership records; it does not assert ownership for every historical proposal. All SHAs are live GitHub heads at the time of writing; re-fetch before any action. Open PRs are not part of `main`.

| PR | Title / state | Base → HEAD | Files | Author / branch | Task / ownership | Duplicates, dependencies, risks |
|---|---|---|---|---|---|---|
| #46 | Add shared AI Team coordination hub, task registry and ownership validator — open | main → `ddb1cfad20486a336b414d8136ce9b18af3149d9` | 11 | GPT-1 | `NIGHT-GPT1-COORD-001` (canonical) | Open coordination PR; last-verified head ddb1cfa at 16:50Z; this update advances it. Not merged. |
| #47 | [RTR-QA-001] Add Router regression tests for availability, settlement and release — open | main → `474bad00308a7d0d7c8f876c05536eff982bfcdd` | 2 | GPT-4 | `RTR-QA-001` (canonical; P0 subset RTR-NOTSENT-QA-001) | Open/frozen after static acceptance; focused offline tests required. Two test files. |
| #48 | Integrate Tester skills into Tester prompts (SKILLS-TESTER-001) — closed (merged) | main → `7a3cfcd1b9f532f6a5e2d6ca7b3bbca3d65061a3` | 2 | ARENA-2 | `SKILLS-TESTER-001` (merged) | Merged 2026-12-22; historical. Frozen PR #43 Orchestrator hunk remains separate. |
| #49 | Implement Router RTR-02 RTR-05 RTR-07 fail-closed protections — open | main → `ed1017c35f26c06f15e1511782a757ac96beb8fa` | 2 | GPT-3 | `RTR-NOTSENT-001` (canonical; also RTR-02/05/07) | Open/frozen; focused offline tests required. Also implements RTR-02/05/07; canonical task is RTR-NOTSENT-001. |
| #50 | Harden Termux startup preflight and readiness verification — open | main → `be84fff2f0061cb4284a18e1610297e34742b8a2` | 3 | GPT-6 | `TERMUX-A-01` (canonical; umbrella A-01…A-06) | Open DRAFT/frozen; local checks and physical reboot NOT RUN. Umbrella for six Termux tasks. |
| #51 | AUT-RESULT-001: standalone typed agent result contract — closed (merged) | main → `2531653b83ab19b42b342a151d30cd41a9ef1b6c` | 2 | GPT-5 | `AUT-RESULT-001` (merged) | Merged 2026-12-22; standalone AgentResult only; no Dispatcher/Orchestrator integration. |
| #52 | Add manual Termux validator for main and all open PRs — open | main → `c593f08bdd7ed4abb151a07d628ebab8897bbd95` | 4 | zigzag523 / owner | No active task; proposal/validator ledger | Open manual Termux validator; stale/alternate proposal; no state task or ownership assertion. Do not duplicate work. |
| #53 | fix(router): book known cost when token usage is unknown — open | main → `8cc036d73f299b3637c86ac9ae5356c8d2d519e6` | 6 | Hermes | No active task; maintenance ledger | Open budget-ledger cost fix; maintenance proposal; no state task/ownership assertion. |
| #54 | fix(supervisor): optional Telegram without crash-loops — open | main → `396c10a104073cfb08eba4106e8348ee5b1fb146` | 7 | Hermes | No active task; supervisor ledger | Open optional-Telegram supervisor fix; maintenance proposal; no state task/ownership assertion. |
| #55 | [P0] Add unified Router provider diagnostics — closed (merged) | main → `e9a5e9fa6cd62b658e27e10b0ac43540138f2653` | 13 | GPT-1 | `HISTORY-055` (merged) | Merged 2026-12-23T05:16:06Z; historical. Included in current main. |
| #56 | Fix explicit analysis-only planning mode — closed (merged) | main → `0b24396fec0e9461371b9b24eddbf8e829e44ea3` | 2 | GPT-1 | `HISTORY-056` (merged) | Merged 2026-12-23T05:48:49Z; historical. Included in current main. |
| #57 | feat(tool-runtime): context governor for long tool loops — open | main → `3a861ab183c013f008699898a2800f4298356637` | 5 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #58 | P0-A/P0-B/P0-C/P0-D: governor, checkpoints, test gate, worktree results — open | main → `581f3a84075f9badd58def15bc478faea625c697` | 5 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #59 | P1-C: FTS5 index for approved project memory — open | main → `7f548d0575232985232e5d405a7990d8b245935f` | 7 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #60 | P1-F: per-task metrics and cached-token accounting — open | main → `77dbc38d971ef5cc92aa124133cadb863c9d1e8b` | 9 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #61 | P1-D: Skills v2 index, bounded selection, evals and conflicts — closed | main → `663725c2eb9e881aedc2a0e0db7eb0dd9a1c52da` | 15 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #62 | P1-D: Skills v2 index, bounded selection, evals and conflicts — open | main → `ad3ad158d4c17d80937e1172b277c5fff7e1f5c0` | 13 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #63 | P0-C: harden test gate, repair loop and verdict handling — open | main → `c56453e6ee392d6e20af632f5d337c649b2056af` | 7 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #64 | UX: show actionable next step for task status — open | main → `a0e9554e5113289a3f5f1cf27f083b90d0e1ce3e` | 3 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #65 | feat(research): add planner brief and skip duplicate preflight — open | main → `719b784916782abd6a272a94feb8c8c814d3b888` | 9 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #66 | feat(admission): scope-aware admission for watch-all — open | main → `f1b054bd6b8d9646ba9728976010b07c5c2a2718` | 9 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #67 | docs: refresh current status and keep Gitleaks clearance pending — open | main → `3bfca2da41c34cecb2c9f0ec7ce368c12b156ec2` | 9 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #68 | feat(termux): add offline health and disk monitoring — open | main → `9f598811315e421af5b9e431634cc8e4357d4399` | 11 | Harness | No active task; component proposal ledger | Open P0/P1/P2 component proposal; no state task/ownership assertion. Feeds PR #69; do not merge blindly. |
| #69 | integration: AI TEAM audit fixes, durable results, gate hardening — open | main → `6546ff5aaf2680968b70c2756e62e88644e63e05` | 34 | Harness | Integration snapshot (no separate active task) | Open integration branch of #57–68: 29 commits, 34 files. Not a duplicate implementation; do not merge as a substitute for reconciling component PRs. |
| #70 | feat(project-intelligence): deterministic v2 ranking and protected critical warnings — open | main → `14f8391a47a9278a1ebfd20d54084badbd8d5d61` | 3 | GPT-3 | `TRACK-PR-070` (frozen/unmerged) | Open, one commit, base main 7c800d5a. Separate from NIGHT-GPT3-ROUTER-001 (Router scope). |
| #71 | feat(telegram): live task progress dashboard — open | main → `ceed9bd644c87066a8c844f43ea492d64967b5ff` | 3 | GPT-4 | `TRACK-PR-071` (frozen/unmerged) | Open, one commit, base main 7c800d5a. Separate from NIGHT-GPT4-QA-001 (QA harness). |
| #72 | feat(coordinator): autonomous task DAG delegation layer — open | main → `214f4ac13475d30483c1886dbb8c6a66517c255b` | 9 | GPT-5 | `TRACK-PR-072` (frozen/unmerged) | Open, one commit, base main 7c800d5a. Separate from NIGHT-GPT5-MODELS-001 (model manager). |
| #73 | feat(model): smart provider catalog, quota ledger and FREE-first routing — open | main → `ab6bb28f18c80a6c8767c9c471054dd74c1dc171` | 16 | GPT-5 | `NIGHT-GPT5-MODELS-001` (implementation vehicle) | Open, one commit, base main 7c800d5a. Not part of main; no live availability claim. |

## Post-73 open PRs recorded by the minimal F-05 slice (2026-12-25T09:50:00Z)

| PR | Title / state | Base → HEAD | Files | Author / branch | Task / ownership | Duplicates, dependencies, risks |
|---|---|---|---|---|---|---|
| #99 | coordination: refresh registry and extend validator handoff exceptions — open (superseded by #108) | main → `83b11d193ce78627626171f815979f31cf5527b3` | 11 | GPT-1 | `NIGHT-GPT1-COORD-001` (historical) | Historical registry refresh; cumulative predecessor of #108; recorded for history only; do not merge as-is. |
| #108 | coordination: refresh registry 2026-12-24T1330Z with run results and governance-gap record — open (superseded by #161 split) | main → `faa167247b85f79bfa8321d3e5fc4abf346b0e2b` | 11 | GPT-1 | `NIGHT-GPT1-COORD-001` (historical) | Cumulative registry refresh; superseded by the #161 split (minimal slice + follow-up); do not merge as-is. |
| #148 | feat(task-control): task_control.py scaffold (superseded) — open | main → `9f994a7c1a2fafe4c092c484cf801c6270a2c5d6` | 2 | executor-1 | `TASK-CONTROL-S1-131` (EXECUTION-PLANNER) | DUPLICATE/SUPERSEDED by canonical PR #149; do not merge; UNSTABLE (3.11 known #124 flake). |
| #149 | feat(task-control): task_control.py with injectable runner — open | main → `67cd0991c74a0980256a65c0ddd84a034ca2189c` | 2 | executor-2 | `TASK-CONTROL-S1-131` (EXECUTION-PLANNER) | Canonical #131 S1; +1549/−0; size >800 requires ADR-0002 disposition/split before merge. |

## Key findings

- **PR #69 is the integration branch**, not a duplicate: 29 commits correspond to the P0/P1/P2 component PRs #57–68, with 34 changed files. The component PRs remain open proposals; merging both #69 and all components would duplicate work.
- **PR #61 is closed/unmerged** and superseded by open PR #62 (same P1-D Skills v2 scope); #61 must not be used as a merge target.
- **PR #48 was stacked on #43**, then retargeted to main and merged; its historical Orchestrator hunk is separate from the frozen PR #43 hunk.
- **PR #70–73 are separate one-commit branches** from main `7c800d5a`; none is part of main. They are frozen for GPT-2 review.
- **PR #55/#56 are merged** and are the newest main commits (05:16:06Z / 05:48:49Z); main is `7c800d5a`.
- **Stale-base risk:** PRs #25/#26 are based on `integration/validate-pr23-pr24` and 147 commits behind main; they are read-only triage only.

## Refresh rule

Re-fetch each PR head/base and changed-file list before any review or merge decision. The stored SHAs are observations, not guarantees; an open PR can advance at any time.
