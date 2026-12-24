# Autonomous Team Coordination Layer

This branch adds the missing coordination layer for AI TEAM: plan validation,
a dependency DAG, safe concurrency, real task delegation, bounded retries,
context handoff, evidence-based recovery and an auditable event journal. It is
a thin orchestrator over the existing mechanisms, not a replacement architecture.

## What exists before this branch

* `.codex/tools/ai_team_orchestrator.py` — plan/execute/review/repair pipeline,
  isolated worktrees, task locks, worker slots, Router/Codex quotas, Tester and
  Reviewer roles, bounded repair (`MAX_REPAIR_CYCLES = 2`).
* `ai_team/task_store.py` — durable task JSON, revisions, history, atomic saves,
  stage checkpoints, pause requests.
* `ai_team/leases.py` — per-task locks and leases with owner liveness.
* `ai_team/runtime_monitor.py` — durable `EventStore` (JSONL, cursors,
  redaction, compaction).
* `ai_team/telegram_controller.py` — owner authorization and existing commands.
* PR #46 (open, not merged) — `coordination/` protocol, registry, ownership and
  validator concepts.
* PR #69 (open, not merged) — GPT-1 integration work in Tool Runtime,
  Checkpoint, Admission, Runtime Monitor, Worktree and Orchestrator.

## What this branch adds

| Module | Responsibility |
| --- | --- |
| `ai_team/coordination_contracts.py` | schema v1 `Plan`/`SubTask`/`Handoff`/`EventEnvelope`, strict validation, cycles, duplicates, depth, secrets/forbidden event fields. |
| `ai_team/task_graph.py` | dependency DAG, readiness, blocked reasons, optional-failure degradation, deterministic scheduling with file/role reservations, aggregate status. |
| `ai_team/agent_dispatch.py` | configurable agent pool (no fixed GPT-1..6), per-task claims/leases, real `OrchestratorWatchBackend` (separate OS process running the orchestrator `watch` CLI), explicit `MockBackend` for tests only, P-09 status. |
| `ai_team/team_supervisor.py` | state machine and evidence-based classification (live process/lock/lease/worker/checkpoint), retry policy/backoff, pause/resume/cancel helpers; it never guesses a failure from a missing heartbeat. |
| `ai_team/coordination_events.py` | envelope validation, redaction, idempotent publication, replay and chain verification over the existing `EventStore`. |
| `ai_team/coordination_adapter.py` | read-only adapter to PR #46 `coordination/state.json`/`validate.py` when present; protected-path floor; P-09 status. It does not create a registry, ownership validator or second protocol. |
| `ai_team/team_coordinator.py` | plan creation/validation, task/leaf creation in `TaskStore`, scheduling, dispatch, handoff assembly, aggregation, CLI. |
| `tests/test_coordination_layer.py` | 14 tests covering contracts, DAG, optional failures, claims, supervisor evidence, events/handoff and end-to-end A→B execution. |

## Real delegation (P-09)

P-09 remains **open**: there is no harness child-session/profile wiring, so this
branch does not claim subagent delegation. `HarnessChildAgent` is
`UnavailableHarnessChild`; any attempt to dispatch through it fails explicitly.

The real executor is `OrchestratorWatchBackend`: it starts a separate OS process
running the orchestrator `watch <task-id>` CLI. That process is the existing
real executor (Codex + Router, isolated worktree, task lock, Tester, Reviewer,
bounded repair). The coordinator does not fake a result and does not mark a task
delegated unless the process started and the `TaskStore` record reached a real
terminal state. Paid routes remain forbidden by the existing Router policy; the
agent pool also refuses paid agents.

## Coordination Hub adapter

PR #46 is **not merged** and `coordination/` is absent from `origin/main`
(`7c800d5`). The adapter is fail-closed: when the directory exists it reads
`state.json` and runs the existing `validate.py` read-only; when it is absent or
invalid it reports `registry_available=False` and uses the protected-path floor.
It never writes the hub, never creates a competing task registry or ownership
validator, and never bypasses its constraints.

No files from PR #69 were edited. Integration is limited to calling the existing
orchestrator CLI and reading `TaskStore`/events.

## Safety and state rules

* Plans are rejected on cycles, duplicate scope, missing dependencies, depth
  beyond `max_depth`, more subtasks than `max_subtasks`, invalid roles/priorities,
  and analysis workflows that allow writes.
* A required failure blocks dependents; an optional failure produces a
  `degraded` handoff and the run continues (`partially_completed`, not `failed`).
* Same-file (or file/directory) conflicts never run in parallel.
* Claims use `flock`; a second coordinator cannot dispatch the same leaf. The
  orchestrator's task lock is authoritative during execution.
* Recovery requires evidence: live process/lock/lease/worker or a checkpoint.
  Unknown state stays `unknown`/`recovering` and needs review; it is not
  silently retried.
* Paid models, protected paths, prompts/tool arguments and secrets are rejected
  at the contract/event boundary.
* No merge, deploy or release is performed by this branch.

## Usage

```bash
# Create and validate a plan (Router, free routes only) without execution.
python -m ai_team.team_coordinator --root /path/to/repo plan "Do X" --json

# Create and run with up to 2 parallel leaves.
python -m ai_team.team_coordinator --root /path/to/repo run "Do X" --max-parallel 2

# Inspect / control a plan.
python -m ai_team.team_coordinator --root /path/to/repo status <plan_id>
python -m ai_team.team_coordinator --root /path/to/repo blocked <plan_id>
python -m ai_team.team_coordinator --root /path/to/repo pause <plan_id>
python -m ai_team.team_coordinator --root /path/to/repo resume <plan_id>
python -m ai_team.team_coordinator --root /path/to/repo retry <plan_id> <subtask_id>
python -m ai_team.team_coordinator --root /path/to/repo cancel <plan_id>
python -m ai_team.team_coordinator --root /path/to/repo delegation
python -m ai_team.team_coordinator --root /path/to/repo adapter
```

State (plans, runtime states, coordination event ledger) lives under
`${XDG_STATE_HOME:-~/.local/state}/ai-team/orchestrator/<project-digest>/coordinator`
(never inside the project tree); the coordination journal itself is the canonical
`<TaskStore.directory>/runtime/events.jsonl`. Leaf tasks remain in the existing
`TaskStore` state. The coordinator is idempotent on restart: leaves are reconciled
from their authoritative `TaskStore` records and live process/lock evidence.

## Tests

```bash
python -m pytest tests/test_coordination_layer.py -q
python -m pytest tests/test_coordination_layer.py tests/test_task_store.py tests/test_worktrees.py -q
```

Observed on this branch: `14 passed` for the new layer, `58 passed` together with
`test_task_store.py` and `test_worktrees.py`. The new layer is tested with a
deterministic fake `watch` executor for scheduler/handoff/event logic; production
execution remains the real orchestrator CLI. Long-running real Codex/Router
sessions, Telegram command wiring and Termux/CI matrices are not covered here.