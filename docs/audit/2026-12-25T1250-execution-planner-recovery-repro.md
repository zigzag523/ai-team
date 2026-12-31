# Execution Planner — Recovery / Worktree Repro Audit (2026-12-25T06:50Z / 12:50 +06)

Base: `main` `41af1785f75047152a3470befac28b4cea07f2c1` (PR #183 merged).
Scope: read-only audit of dispatcher/worktree recovery. No source edits, no claims/locks, no commits/push/PR/merge.

## Results

- Full suite on `41af1785`: `1177 passed, 433 subtests passed` in 77.90s (exit 0).
- Focused suite (`test_task_store`, `test_worktrees`, `test_worktree_lifecycle`, `test_supervisor_hung_orphan`, `test_worker_recovery`, `test_sync_recovery`, `test_execution_guard`, `test_acceptance`, `test_ai_team_service`): `144 passed, 9 subtests passed` in 15.08s.
- `#146` (isolated-task recovery snapshots the task root instead of the worktree): still reproduces on current main.

## `#146` reproduction on current main

Worktree `wt-146-current` @ `41af1785`, temporary; removed + pruned after the run. Script: `/opt/data/cache/scratch/repro_a_current.py` (copy of `repro_a.py` with the audit checkout path).

Observed:

```
detect result: ready status: interrupted
recovery_paths (main root): []
worktree dirty paths: ['??', 'executor_changes.txt']
resume exit: 2
resume stderr tail: Ошибка: После recover рабочее состояние изменилось. Автоматическое продолжение остановлено; сначала проверь git status и diff.

final status: interrupted interrupted_stage: execute
recovery_paths after: []
```

Root cause: `Dispatcher._handle_active_stage` records `fresh["recovery_paths"]`/`recovery_hashes` via `git_status_paths(self.root)` / `hash_dirty_paths(self.root, ...)` (`ai_team/dispatcher.py:505-506`) instead of the verified isolated worktree used by `orchestrator.resolve_task_workspace`; the real `resume` then sees an empty snapshot against a dirty worktree and fails the state-change gate. `ai_team/dispatcher.py` remains ARENA-1 exclusive; no handoff was found in Hub #45, so no edit was attempted.

Status: `#146` remains `Blocked` — the only blocker is a confirmed ARENA-1 handoff for `ai_team/dispatcher.py` (per the 2026-12-25T00:55Z blocker clarification; `#128` S1 is CLOSED but explicitly not a dependency).

## Re-verification (2026-12-25T14:05Z / 20:05 +06)

- Fresh temp worktree @ `41af1785`, script `/opt/data/cache/scratch/repro_a.py` executed from a clean directory (the scratch root contains `queue.py`, which shadows stdlib `queue` when the script lives directly in it — hence the clean subdir). Identical result: `recovery_paths []`, worktree dirty `['??','executor_changes.txt']`, `resume exit: 2` with the state-change error, final `interrupted`/`execute`. No fix landed; temp worktree removed + pruned.
- Status unchanged: `#146` remains blocked only on the confirmed ARENA-1 handoff for `ai_team/dispatcher.py`; no edit attempted.

## Queue / dedup check

- `#193`–`#198`: processed by planner-qa at 12:50Z (+06) as BLOCKED/REJECT; no duplicate intake created here.
- `#177` (spec) and `#178`–`#182` (R1–R5) already cover the process-tree/lease/recovery hardening batch; no duplicate tickets created.
- `#190` (coordination refresh) is the only READY merge candidate; merge/close decisions belong to GPT-2/merge-gate, not this audit.
- `#171` remains an open full-registry handoff (CONFLICTING, >800); `#190` is the current-main replacement.

## Next steps (owners)

1. ARENA-1 → confirmed handoff for `ai_team/dispatcher.py`; then executor implements `#146` narrowly (worktree root for isolated tasks, non-isolated unchanged, regression + full suite).
2. GPT-2/merge-gate: merge/verify `#190`, then close `#171` as superseded only after verification; re-audit `#161`.
3. Planner-qa: re-run 16/16 on `#146` after the handoff, then Ready.

## Hygiene

Temporary worktree `wt-146-current` removed and `git worktree prune` run. Worktree janitor (dry-run gated: no open-PR head, no unpushed commits, clean tree, age >3h) removed 45 stale scratch worktrees; 21 remain, all kept because they are open-PR heads, dirty, or have unpushed commits. No repo changes beyond the untracked audit note.
