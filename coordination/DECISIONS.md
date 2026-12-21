# AI Team — Decision Register

This register is append-only for accepted governance/architecture decisions. GPT-1 and executors may not rewrite or supersede a GPT-2 decision. Proposed changes go to [Coordination Hub #45](https://github.com/zigzag523/ai-team/issues/45) using the `GPT2_DECISION` template in [PROTOCOL.md](PROTOCOL.md); only GPT-2's explicit decision is recorded as a new accepted GPT-2 decision.

**At this snapshot, no new GPT-2 architecture decision has been independently confirmed in the current repository/Issue evidence.** The entries below are owner-specified governance constraints from the operating instructions, not decisions invented or attributed to GPT-2.

## Accepted baseline constraints

| ID | Date | Class / source | Decision | Reason | Consequences | Applies to |
|---|---|---|---|---|---|---|
| D-0001 | 2026-12-21 | owner-approved governance constraint; Owner-supplied task instructions; not represented as a new GPT-2 architecture vote. | GPT-2 remains final authority for architecture, priority changes, policy changes, conflict resolution, critical ownership transfers, and PR merges. GPT-1 coordinates execution and records. | Explicit project operating instructions. | Executors may propose changes but cannot self-authorize architecture changes, critical ownership transfers, or merges. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0002 | 2026-12-21 | owner-approved safety constraint; Owner-supplied task instructions and repository AGENTS.md. | Free-first is mandatory. No paid API/routes/models, no Tooken Club, and no bypass of Router, Budget, or Policy limits without explicit owner approval; current work uses free-only behavior. | Cost and authorization boundaries must remain fail-closed. | Unknown billing/permissions must fail closed. Tests use mocks; no real paid requests. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |
| D-0003 | 2026-12-21 | owner-approved repository governance; Owner-supplied task instructions and repository AGENTS.md. | Do not modify main directly, force-push, or merge PRs without GPT-2's separate approval. An open PR is not part of main. | Preserve reviewability, branch protection and explicit integration authority. | Implementation changes are made on separate branches and proposed as PRs; all status snapshots distinguish main from open PR heads. | GPT-1, GPT-2, GPT-3, GPT-4, GPT-5, GPT-6, ARENA-1, ARENA-2 |

## Decision proposals

No pending architecture-policy proposal is recorded in this initial snapshot. New proposals must state one concrete question, at least two options with consequences, affected task IDs, and GPT-1's recommendation. A proposal is not an accepted decision until GPT-2 records an explicit answer.
