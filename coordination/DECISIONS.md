# AI Team — Decision Register

This register is append-only for accepted governance/architecture decisions. GPT-1 and executors may not rewrite or supersede a GPT-2 decision. Proposed changes go to [Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45) using the `GPT2_DECISION` template in [PROTOCOL.md](PROTOCOL.md); only GPT-2's explicit decision is recorded as a new accepted GPT-2 decision.

**GPT-2 decision D-0004 is confirmed in Hub #45 and is recorded below.** The other entries remain owner-specified baseline governance constraints, not new GPT-2 architecture votes.

## Accepted baseline constraints

| ID | Date | Class / source | Decision | Reason | Consequences | Applies to |
|---|---|---|---|---|---|---|
| D-0004 | 2026-12-21 | GPT-2 ownership decision; [Hub #45 comment 7919865470](https://github.com/zigzag523/ai-team/issues/45#issuecomment-7919865470). | Arena-1 releases `.codex/tools/ai_team_orchestrator.py`; Arena-2 receives scoped edit ownership for `SKILLS-TESTER-001` only. `ai_team/dispatcher.py` and the three PR #42 test files remain with Arena-1 until separate explicit handoff. | Arena-1 reported completion and release of Orchestrator; GPT-2 accepted the scoped-transfer option without transferring the remaining PR #42 resources. | Arena-2 must obtain a confirmed claim/lock before editing Orchestrator for SKILLS-TESTER-001. The pre-existing PR #43 Orchestrator hunk remains frozen. RECOVERY-042 and SKILLS-043 move to review; SKILLS-TESTER-001 becomes ready. | GPT-1, GPT-2, ARENA-1, ARENA-2 |
| D-0001 | 2026-12-21 | owner-approved governance constraint; Owner-supplied task instructions; not represented as a new GPT-2 architecture vote. | GPT-2 remains final authority for architecture, priority changes, policy changes, conflict resolution, critical ownership transfers, and PR merges. GPT-1 coordinates execution and records. | Explicit project operating instructions. | Executors may propose changes but cannot self-authorize architecture changes, critical ownership transfers, or merges. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0002 | 2026-12-21 | owner-approved safety constraint; Owner-supplied task instructions and repository AGENTS.md. | Free-first is mandatory. No paid API/routes/models, no Tooken Club, and no bypass of Router, Budget, or Policy limits without explicit owner approval; current work uses free-only behavior. | Cost and authorization boundaries must remain fail-closed. | Unknown billing/permissions must fail closed. Tests use mocks; no real paid requests. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0003 | 2026-12-21 | owner-approved repository governance; Owner-supplied task instructions and repository AGENTS.md. | Do not modify main directly, force-push, or merge PRs without GPT-2's separate approval. An open PR is not part of main. | Preserve reviewability, branch protection and explicit integration authority. | Implementation changes are made on separate branches and proposed as PRs; all status snapshots distinguish main from open PR heads. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |

## Decision proposals

No pending architecture-policy proposal is recorded in this initial snapshot. New proposals must state one concrete question, at least two options with consequences, affected task IDs, and GPT-1's recommendation. A proposal is not an accepted decision until GPT-2 records an explicit answer.
