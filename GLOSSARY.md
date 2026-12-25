# AI TEAM — Glossary

This glossary describes the ten configured scheduled Routines shown in the current AI TEAM setup. It documents role boundaries only; it does not change any Routine prompt, schedule, model, or setting.

## Current Routine roles

- **chief-planner** — Chief Planner / Commander / Portfolio Planner. Owns the task portfolio, priorities, cross-domain coordination and claim confirmation.
- **execution-planner** — Orchestration & Execution Planner. Plans orchestration/execution work, dependencies, sequencing and safe handoffs to Executors.
- **router-planner** — Router & Provider Platform Planner. Plans the LLM Router, models, providers, routes, quotas and routing constraints.
- **security-planner** — Security Planner. Plans security work covering secrets, access boundaries, dependencies and security checks.
- **evolution-planner** — Evolution Planner. Meta-plans continuous organizational improvement and proposes process/evolution tasks.
- **planner-qa** — Planner QA. Mandatory independent quality gate for plans: checks scope, feasibility, acceptance criteria, tests, dependencies and risks before execution.
- **executor-1** — Executor 1. Implements approved tickets only within the exact allowed file scope.
- **executor-2** — Executor 2. Implements approved tickets only within the exact allowed file scope.
- **bug-hunter** — Bug Hunter. Reproduces defects and regressions, checks flaky tests and test health, and reports evidence.
- **merge-gate** — Merge Gate + independent Reviewer. Reviews the exact PR head and performs merge only when every condition in ADR-0002 passes.

## Operational terms

**Routine** — A configured scheduled AI TEAM role with its own responsibility and schedule.
**Run** — One execution of a Routine, identified by its run/execution record.
**Claim** — A registry record assigning a task to one Routine to prevent duplicate work.
**Lock** — A time-bound exclusive reservation on a task or files. A lock must identify the assignee, confirming role and expiry.
**Owner-approved** — Explicit approval by the repository owner for a sensitive path or high-risk action. A Routine cannot substitute its own approval for the owner's.
**Ready** — A task or PR whose prerequisites are satisfied enough to proceed to the next gate. It is not the same as merged.
**Blocked** — A task or PR that cannot safely proceed; its concrete blocker must be recorded.
**Billing-blocked** — A workflow unavailable because of account billing or spending restrictions. It is neither successful CI nor evidence of a code defect.
**Creation→merge** — Time from PR creation until merge; used as a delivery-latency metric.
**Merges/day** — Number of PRs merged per day, considered with review latency and open-PR guardrails.
**Consolidation** — Moving a retired check into an existing Routine that owns the relevant domain, without creating a duplicate scheduled job.
**Docs PR** — A documentation-only PR. chief-planner coordinates it; merge-gate applies the same review and merge gates as for code.

## Separation of configuration layers

The Routine names above are the scheduled roles shown in the current setup. Files under `.codex/agents/` are separate technical Codex profiles. This documentation update does not alter either layer.

Existing Git branch names and PR file paths are preserved verbatim where they are historical source-control identifiers; they are not active Routine names and are not renamed by this change.
