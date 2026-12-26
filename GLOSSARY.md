# AI Team Routines

This context covers the scheduled agents that develop and maintain the `ai-team` repository: what each Routine is responsible for, how a Run becomes evidence, and when a change may reach `main`.

## Language

**Routine**:
A configured scheduled agent with one responsibility (for example Commander, Bug Hunter, Executor, sentinel, or Merge Gate). It runs on a schedule and must either do work or report why it had none.
_Avoid_: job, bot, worker.

**Run**:
One execution of a Routine at a scheduled time, identified by a RUN_ID. A Run is the unit of scheduling and reporting.
_Avoid_: invocation, cycle.

**Execution**:
The durable record of a Run's process lifetime (claimed/started/finished, status, error). It is the authoritative source for actual duration and failure, not a report's self-described window.
_Avoid_: log, run record.

**Sentinel**:
A read-only Routine that produces evidence or a queue disposition and does not edit code or merge. It may recommend; another Routine acts.
_Avoid_: auditor, checker (ambiguous with test checks).

**Merge Gate**:
The Routine with the only merge right. It may merge a Pull Request only when every gate condition passes on the exact head; otherwise the Pull Request stays open with a reason.
_Avoid_: auto-merge, bot.

**Candidate**:
An open Pull Request that the Merge Gate has selected for a merge attempt because it satisfies the size, base, and eligibility preconditions.
_Avoid_: ready PR, target.

**Ready**:
A Pull Request whose preconditions are satisfied enough for a merge decision; it still needs a green check set and, for sensitive paths, owner approval. Ready is not merged.
_Avoid_: mergeable (GitHub's field means something else).

**Blocked**:
A Pull Request that fails at least one gate condition and must remain open with a specific reason. Blocked is not a judgment about code quality alone.
_Avoid_: failed, rejected.

**Billing-blocked**:
A Pull Request or workflow whose checks fail only because GitHub Actions is unavailable or zero-step due to billing or account limits. It is not a code failure and is not green.
_Avoid_: CI failed, red.

**Silent**:
An Executor Run that has no assigned task and must return a silent no-op quickly instead of analyzing or testing.
_Avoid_: idle, empty.

**Claim**:
A registry record that assigns a task or Pull Request to one agent/routine to prevent duplicate work.
_Avoid_: ticket, assignment.

**Lock**:
A time-bound exclusivity on a task or files that works with a Claim to prevent concurrent edits.
_Avoid_: lease, lock file.

**Owner-approved**:
An explicit approval (label or recorded decision) for sensitive paths or a high-risk change. Without it, a Merge Gate must not merge.
_Avoid_: reviewed, checked.

**Creation→merge**:
Elapsed time from Pull Request creation to merge. It is the primary latency measure for the team's throughput.
_Avoid_: review time, wait time.

**Merges/day**:
The number of Pull Requests merged per day. It is the primary throughput measure, paired with median Creation→merge and an open-Pull Request guardrail.
_Avoid_: merge count, throughput.

**Consolidation**:
Folding a retired Routine's checks and obligations into another Routine's normal run, with separate budgets and no new scheduled job.
_Avoid_: merge, migration.

**Docs PR**:
A Pull Request that only changes documentation or decision records (GLOSSARY, ADRs), opened by Commander and mergeable by the Merge Gate under the same policy.
_Avoid_: docs update, note.

**Baseline**:
The recorded starting values for throughput and queue metrics before a change, used to judge whether the change worked.
_Avoid_: benchmark, target.

**Guardrail**:
A metric or limit that stops the primary metric from improving by gaming, such as an open-Pull Request count or oldest-age limit.
_Avoid_: restriction, constraint.