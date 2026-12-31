# Orchestration recovery, teardown and lease audit — 2026-12-25

**Scope:** task-lifecycle/recovery/teardown subsystem of `zigzag523/ai-team`.
**Base:** `main` = `306faf54b41a181bf878b5e6d23962b2292fa5c1` (`fix(agent-registry) #101`), fetched from `origin` before work.
**Deliverable:** this file only. No tracked source/tests/docs were edited, no commits/pushes/PRs/merges, no Hub posts, no live/paid/Telegram/Termux/production/deploy actions.

---

## 1. Scope, method and base

### 1.1 Environment and isolation

| Item | Value |
|---|---|
| Clean verification worktree | `/opt/data/cache/scratch/audit-main` (detached at `306faf54b41a181bf878b5e6d23962b2292fa5c1`, `git status` clean) |
| PR branches (read-only worktrees) | `pr150` @ `b36da0c` (PR #150 / #147), `pr149` @ `298be82` (PR #149 / #131 S1), `pr151` @ `563609f` (PR #151 / #139) |
| Python | `/opt/data/ai-team-org/venv/bin/python` → 3.13.5, pytest 9.2.0 (system `python3` is 3.14.9 without pytest) |
| Repros | `/opt/data/cache/scratch/repro_146_audit.py`, `repro_d_audit.py`, `repro_crash_group.py`, `repro_dispatcher_orphan.py`, `repro_149_main.py`, `repro_149_pause_cancel.py`, `repro_worktree_integrity.py` |
| Method | Read the actual code/tests; built clean worktrees from `origin/main`; ran focused pytest, full suites where cheap, and small fault-injection repros with real dispatcher/orchestrator/supervisor/launcher processes. Every finding has a command and observed output; anything not reproduced is marked "not reproduced". |

Rules honored: no edits to tracked files (repro scripts live outside the repo in scratch), no commits/branches/PRs/merges, no Hub claims, no live/paid/Telegram/Termux/production/deploy. Worktrees were removed/added only outside the repo; the main checkout was never modified (`git status` clean on `executor-1/...` and on `audit-main`).

### 1.2 What was read

`ai_team/dispatcher.py`, `task_store.py`, `leases.py`, `worktrees.py`, `worktree_lifecycle.py`, `agent_registry.py`, `runtime_monitor.py`, `supervisor.py`, `supervision.py`, `execution_guard.py`, `acceptance.py`, `service.py`, `.codex/tools/ai_team_orchestrator.py`, plus the focused tests (`test_autonomy3_dispatcher.py`, `test_worker_recovery.py`, `test_leases_*.py`, `test_task_store.py`, `test_worktrees.py`, `test_worktree_lifecycle.py`, `test_runtime_monitor.py`, `test_supervisor_hung_orphan.py`, `test_autonomy3_supervisor.py`, `test_autonomy3_supervision.py`, `test_coordination.py`). `coordination/PROTOCOL.md`, `TASKS.md`, `OWNERSHIP.md`, `STATUS.md`, `LOG.md`, `state.json` were read for ownership/vocabulary (not modified).

### 1.3 Base-state checks

- `origin/main` = `306faf5`; the local checkout was on `executor-1/e1-2026-12-25-147-supervisor-hung-orphan` @ `b36da0c` (PR #150 head). All clean runs used detached worktrees at `origin/main` or the named PR head.
- Full suite on `audit-main` does **not** complete cleanly in this environment because of the known #90 flake (see K-03): it aborts with `KeyboardInterrupt` at 89 passed. The ledger's 1089-passed baseline and the PR #150 run (1091 passed / 1 failed, the known #90 watch test) are recorded below; no claim is made that the full suite is green on main in this container.
- Focused domain suite on main: `91 passed, 5 subtests passed` (leases concurrent/reclaim, task store, worktrees, worktree lifecycle, runtime monitor, worker recovery).
- Focused suite on PR #150: `185 passed, 19 subtests passed` (adds the #147 regression and the supervisor/autonomy suites).
- `python -m coordination.validate` on main: `1 error` (`NIGHT-GPT1-COORD-001` expired lock, GPT-1 scope) + `8 warnings`, `Coordination validation failed`; `pytest tests/test_coordination.py -q` → `30 passed`. See F-05 for why this under-reports the registry/PR staleness.

---

## 2. Summary table

| ID | Kind | Title | Severity | Verified | Repro status | Existing ticket | Owner / blocked-by | Proposed slice |
|---|---|---|---|---|---|---|---|---|
| F-01 | Known defect (verified) | Isolated-task orphan snapshot uses the task root, not the worktree → auto-resume falsely blocks | P1 | **Y** on main `306faf5` | Reproduced (3 cases) | **#146** (open, Blocked) | `ai_team/dispatcher.py` = **ARENA-1**; blocked on a confirmed ARENA-1 handoff (per #146, #128 is not a code dependency) | `RECOVERY-S1b` (dispatcher snapshot root resolution + isolated-worktree regression) |
| F-02 | **New defect (verified)** | Supervisor **crash** recovery (SIGKILL of the dispatcher) leaves the orchestrator orphan holding the task lock; PR #150 does not fix it because the crash path never calls the group-terminating `terminate()` and `poll()` forgets the launcher handle once the leader exits | P1 | **Y** on main and on PR #150 `b36da0c` | Reproduced (real dispatcher/orchestrator, SIGKILL + supervisor tick) | #147 covers the **hang** variant only; no ticket for the crash path | `ai_team/supervisor.py` has **no owner row**; GPT-1 must assign (implementer: ARENA-1/new owner). Not blocked by code, blocked by ownership assignment | `SUPERVISOR-CRASH-GROUP` (extend PR #150 to the crash path; same branch/owner as #147) |
| F-03 | **New defect (verified)** | Dispatcher timeout/stop reaps only the direct child; grandchildren (codex/executor) survive and keep writing the task worktree after the dispatcher returned → later resume fails "state changed" with no human change | P2 (P1 if the orphan can keep working after cancel/stop) | **Y** on main | Reproduced (fake runner that mimics orchestrator→codex tree; real `Dispatcher._execute` timeout) | No ticket | `ai_team/dispatcher.py` = **ARENA-1** (same handoff as F-01); no code blocker | `DISPATCHER-TERMINATE-GROUP` (runner process-group reaping on timeout/stop) |
| F-04 | Known candidate (verified, broader than PR #149) | `cancel` leaves `pause_requested=True`; the orchestrator treats a cancelled task as "pause saved" and exits 0 without running; `resume` is a silent no-op | P1 | **Y** on main (Telegram `_cancel_task`) **and** on PR #149 `298be82` (`task_control.cancel`) | Reproduced on both | Recorded as "pre-existing / tracked separately" in **PR #149** description; no separate issue number | `ai_team/telegram_controller.py` = **GPT-4** (frozen via TRACK-PR-071); `ai_team/task_control.py` = **unowned**. Blocked by: #148/#149 canonical-PR decision, GPT-4/frozen-PR handoff, task_control lock | `CANCEL-PAUSE-CLEAR` (clear the flag in both cancel paths + explicit resume-on-cancelled; regression for both) |
| F-05 | **New governance finding (verified)** | `state.json`/`OWNERSHIP.md` have no records for PRs #147–#151 and no ownership rows for `supervisor.py`, `task_control.py`, `route_readiness.py`, `task_status.py`; the validator does not catch this | P2 (governance) | **Y** (validator output) | Reproduced (validate + grep) | COORD-001 umbrella; no dedicated ticket | `coordination/**` = **GPT-1**; merge = GPT-2/merge-gate | `COORD-REGISTRY-REFRESH` (PR records + ownership rows + validator coverage) |
| K-01 | Known defect (verification only) | #147 hang: SIGSTOP'd dispatcher, SIGTERM→KILL escalation kills only the leader PID, orchestrator keeps the task lock | P1 | **Y** on main | Reproduced (`repro_d_audit.py`); PR #150 regression test fails on main, passes on `b36da0c` | **#147** (open) | Fix in open **PR #150** (not merged); owner executor-1/ARENA-1 per PR; merge = GPT-2/merge-gate | Already covered by PR #150 for the hang path; extend per F-02 |
| K-02 | Test flake (known) | #124 heartbeat daemon thread outlives the test tempdir → `ENOTEMPTY` on teardown | Test-only | Not reproduced locally (5/5 green) | Not reproduced locally; ledger has CI 3.11/3.12 red + 0-interval deterministic repro | **#124** (Proposed, no assignee) | Test fix owner GPT-1; production fix touches `ai_team/telegram_controller.py` (GPT-4) | No new breakdown; fold into #124 |
| K-03 | Test flake (known) | #90 `patch.object(team.time, "sleep")` leaks into `Popen.wait`/interrupt tests → order-dependent red/abort | Test-only | **Y** (suite abort / known watch failure) | Reproduced as full-suite `KeyboardInterrupt` at 89 passed on main and as the single failure on PR #150 (1091 passed, 1 failed) | **#90** (owner GPT-1) | Test fix owner GPT-1 | No new breakdown; fold into #90 |
| K-04 | Fix state (no main defect) | PR #151 rejects `connection_state=unavailable` in capability readiness | P2 (routing) | **Y** on PR #151 head; 3/5 new tests fail on main | Reproduced (5/5 on head, 3 failed/2 passed on main) | **#139** (closed by PR #151, open/unmerged) | Owner executor-2/GPT-4 per PR; merge = GPT-2/merge-gate | None new; review/merge decision only. Does **not** cover #140 (probe re-check) |
| K-05 | Merged fixes (verification) | #100 lease check-and-write lock and #101 agent-registry file lock are merged and their regressions pass | — | **Y** (focused suite) | Reproduced (91 passed incl. leases/task store) | #100/#101 merged on main | — | None |
| K-06 | Integrity check (no defect) | Worktree commit/HEAD-move, foreign drift, deletion and symlink swap all fail closed | — | **Y** (6/6 fail closed) | Reproduced | — | — | None; note a diagnostic nit (branch rename → `worktree_unverifiable` instead of `identity_mismatch`, still fail-closed) |

---

## 3. Per-finding detail

### F-01 — #146: isolated-task recovery snapshot uses the task root, not the worktree (P1, verified)

**Existing ticket:** #146 (open, Blocked; parent #129 S2; blocked only on a confirmed ARENA-1 handoff for `ai_team/dispatcher.py`; #128 is explicitly not a code dependency per the 2026-12-25T00:55Z blocker clarification).

**Code (main `306faf5`):**
- `ai_team/dispatcher.py:480-514` — `_handle_active_stage` marks an orphaned RUNNING stage `interrupted`, then at **:504-506** records `recovery_paths = orchestrator.git_status_paths(self.root)` and `recovery_hashes = orchestrator.hash_dirty_paths(self.root, paths)`. `self.root` is the project root; the dispatcher contains no worktree awareness (`grep -i "worktree\|isolate" ai_team/dispatcher.py` → only an unrelated line 677).
- `.codex/tools/ai_team_orchestrator.py:627-659` — `resolve_task_workspace` correctly resolves the verified isolated worktree when `item["worktree"]` is set, and raises when the binding is missing for execute/review.
- `.codex/tools/ai_team_orchestrator.py:3035-3039` — `resume` compares the **workspace root** (worktree when bound) paths/hashes with `item["recovery_paths"/"recovery_hashes"]`.
- Test gap: `tests/test_autonomy3_dispatcher.py:175-227` (Scenario 13) covers recovery snapshots only on the plain root; no test constructs an isolated worktree for the snapshot. `grep "isolate=True" tests/test_autonomy3_dispatcher.py` → no matches.

**Expected:** for an isolated task with a verified worktree, the snapshot equals the worktree's dirty paths/hashes; resume then passes the recovery gate (subject to normal gates). For a non-isolated task, the root is correct.

**Actual (reproduced):** isolated → snapshot `[]`, worktree dirty `executor_changes.txt`, resume exits 2 with `После recover рабочее состояние изменилось...`. Non-isolated → snapshot equals the root dirty path, passes the recovery gate, then fails later on my minimal plan's missing allowed-files section (proves the snapshot mechanism itself works). Isolated + unrelated root change → snapshot contains the unrelated root path (false positive), and resume fails the root baseline check.

**Repro (clean `audit-main`):**
```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_146_audit.py
```
Observed (abridged):
```
--- isolate=True dirty_root_extra=False ---
detect result: ready | status: interrupted
recovery_paths: []
worktree dirty paths: ['executor_changes.txt']
MATCH: False
resume exit: 2
resume stderr: ['Ошибка: После recover рабочее состояние изменилось. Автоматическое продолжение остановлено; сначала проверь git status и diff.']
final status: interrupted | recovery_paths after: []
--- isolate=False dirty_root_extra=False ---
recovery_paths: ['executor_changes.txt']
MATCH: True
resume exit: 2
resume stderr: ['Ошибка: В плане нет отдельного раздела с разрешёнными к изменению файлами.']
--- isolate=True dirty_root_extra=True ---
recovery_paths: ['unrelated_root_change.txt']
worktree dirty paths: ['executor_changes.txt']
MATCH: False
resume exit: 2
resume stderr: ['Ошибка: Рабочее дерево изменилось после формирования плана. ...']
```
(The third case's baseline error is the intentional root baseline check in `validate_plan_baseline` at `.codex/tools/ai_team_orchestrator.py:333-385`, called with the project root at `:3026`; it is not a defect — it shows the root and the worktree are being treated as different workspaces.)

**Minimal fix direction:** resolve the task workspace (verified worktree when bound, else root) before recording the orphan snapshot, and pass that root/path to `git_status_paths`/`hash_dirty_paths`; keep the root baseline check for the user workspace; fail closed if the worktree cannot be resolved/verified. Add a regression that runs `_handle_active_stage` with `isolate=True` and asserts `recovery_paths/hashes` equal the worktree's, plus a resume-path assertion. Do not widen the snapshot to unrelated roots; preserve the RUNNING-status/lease guards.

**Spec/ticket breakdown:** warranted as a focused slice (`RECOVERY-S1b`), not a new spec — the invariant is "snapshot the same workspace the orchestrator will use". The existing #146 ticket already has scope/tests/acceptance; this audit only adds the no-regression-test gap and the exact repro. No code change made (ARENA-1 ownership/handoff).

---

### F-02 — Supervisor **crash** recovery orphans the orchestrator and keeps the task lock; PR #150 does not cover it (P1, new, verified)

**Why it is new:** #147 is the **hang** path (SIGSTOP → unhandleable SIGTERM → escalation). The same root cause — "teardown signals only the leader PID" — also occurs on a **natural crash** (SIGKILL/segfault). PR #150's group tracking only changes the hang/stop teardown path (`terminate()`); the crash path still records a crash and returns without reaping the group, so the fix does not cover the normal crash path. PR #150's own residual note frames the reaped-leader case as a narrow race; the repro shows it is the default crash path.

**Code (main and PR #150 `b36da0c`):**
- `ai_team/supervisor.py:348-393` — `_supervise` step 1 calls `self.launcher.poll(name)`; if it returns an exit code, the supervisor records a crash (`_record_crash`) and returns. It does **not** call `terminate()` or reap any surviving group on the crash path.
- PR #150 `ai_team/supervisor.py:141-153` — `poll()` reaps the leader with `handle.poll()` and calls `forget(name)`, removing the Popen handle/streams. It pops `_groups[pid]` only when the group is dead; if the orchestrator survives, the pgid may remain in `_groups`, but the launcher handle is gone.
- PR #150 `ai_team/supervisor.py:214-266` — `terminate()` kills a group only when `owned_group` is true: the leader identity must still match (`process_matches(pid, identity)`) or a live handle must exist (`handle is not None and handle.poll() is None`). After `poll()` reaped the leader and forgot the handle, both are false, so the recorded pgid is not used. The crash path does not call `terminate()` at all.
- `DefaultLauncher.start` (`:116-139`) starts components with `start_new_session=True` and records pgid, so the orchestrator is in the same group. The mechanism works for the **hang** path (leader alive/SIGSTOPped → `handle.poll() is None` → `owned_group` true → `killpg`), but the crash path never reaches it.

**Expected:** when the dispatcher leader dies (crash or hang), the supervisor should reap the whole group it started (after the TERM→KILL escalation) so no descendant keeps the task flock; a fresh dispatcher should then see the task as recoverable, not `busy`.

**Actual (reproduced):** start the real dispatcher with a hanging fake `codex` (it spawns the real orchestrator, which holds the task flock); SIGKILL the dispatcher; let `Supervisor._supervise` handle the crash; the orchestrator is still alive and holds the lock; a fresh dispatcher returns `busy`. Reproduced identically on main and on PR #150 `b36da0c`.

**Repro:**
```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_crash_group.py /opt/data/cache/scratch/audit-main
/opt/data/ai-team-org/venv/bin/python repro_crash_group.py /opt/data/cache/scratch/pr150
```
Observed (abridged, both):
```
dispatcher pid: 12820 | lock held by orchestrator: True
dispatcher status: executing execute
dispatcher alive after SIGKILL: False
supervisor events: ['crashed']
orchestrator still alive / lock held after supervisor crash handling: True
lock holders: [(12830, '.../ai_team_orchestrator.py --root ...')]
fresh dispatcher result: busy status: executing
```
On `pr150` the same output (new PIDs; `supervisor events: ['crashed']`, lock still held, fresh dispatcher `busy`). A direct `launcher.terminate(dpid, identity)` after the crash also returns `already-dead` and leaves the lock held: `poll()` forgot the launcher handle and the leader identity no longer matches, so the recorded pgid is not used. The fix therefore needs a crash-reap path that uses the recorded pgid with attribution, not just a call to `terminate()`.

**Additional PR #150 test evidence:** the new `tests/test_supervisor_hung_orphan.py` passes 2/2 on `b36da0c`, but when run against main it is `1 failed, 1 passed` — the SIGSTOP regression fails on main (`orphaned orchestrator still holds the task lock`), and the single-PID fallback test passes. The test does not cover the SIGKILL/crash path.

**Minimal fix direction:** in the crash path, after reaping the leader, detect that the launcher-started group still has live members and reap it with the same TERM→KILL escalation via a dedicated crash-reap path that does not require a live handle (or keep the handle/mapping and have `_supervise` call the group terminate before recording the crash). Guard with the launcher ownership record and `/proc` attribution/PID-reuse checks; never `killpg` a pgid that could have been recycled — if the group cannot be attributed, mark `intervention_required`/log rather than signal an unrelated group. Add a SIGKILL regression alongside the existing SIGSTOP test. (No code change made; `supervisor.py` is unowned.)

**Spec/ticket breakdown:** warranted — `SUPERVISOR-CRASH-GROUP`, ideally as a follow-up commit/PR to #150 (same owner/branch) rather than a separate implementation. Acceptance: after a dispatcher SIGKILL, the supervisor's crash handling leaves no lock holder and a fresh dispatcher returns a recoverable status; PID-reuse/foreign-group tests stay green. Edges: #147 (same root), F-03 is independent. Blocked by: ownership assignment for `ai_team/supervisor.py` (GPT-1) and merge-gate/GPT-2 review.

---

### F-03 — Dispatcher timeout/stop reaps only the direct child; grandchildren keep writing the worktree (P2, new, verified)

**Code (main `306faf5`):**
- `ai_team/dispatcher.py:518-561` — `_default_runner` starts the orchestrator with `subprocess.Popen(...)` (no `start_new_session`) and waits; on timeout/`self._stop` it calls `_terminate_child`.
- `ai_team/dispatcher.py:563-580` — `_terminate_child` calls `child.terminate()`, waits 10 s, then `child.kill()` + `wait(5)`. It signals only the direct child (the orchestrator), not its process group or descendants. In production the orchestrator spawns `codex exec` (or another executor) as a child; that grandchild survives the orchestrator being killed and can keep writing the task worktree.
- `ai_team/dispatcher.py:582-606` — `_execute` releases the lease in `finally` and calls `_after_run`; the task may be left `executing` with a failure backoff while the orphan still writes.

**Expected:** a runner timeout or dispatcher stop must terminate the whole runner process tree (or track descendants) so no worker keeps mutating the task workspace after the dispatcher has returned; the recovery snapshot must not be taken while an orphan is still writing.

**Actual (reproduced):** a fake runner mimics orchestrator→grandchild (grandchild appends to the task worktree every 0.2 s for ~12 s; the leader exits after 5 s). With `child_timeout=1.0`, `_execute` returns 124 after ~1.01 s; the grandchild is still alive and the file grows from 7 to 17 lines in 2 s — after the dispatcher returned. A new dispatcher then marks the task `interrupted` and snapshots the orphan's writes (`snapshot includes orphan writes: True`); when the orphan writes again, the real orchestrator `resume` exits 2 with `После recover рабочее состояние изменилось...` — no human changed anything.

**Repro:**
```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_dispatcher_orphan.py
```
Observed (abridged):
```
_execute returned code=124 after 1.01s (child_timeout=1.0)
grandchild pid=... alive=True; lines right after return=7
lines 2s later=17 -> worktree still being written after the dispatcher returned
grandchild still alive: True
orphan detection: ready status: interrupted
snapshot includes orphan writes: True
resume exit: 2
resume stderr: ['Ошибка: После recover рабочее состояние изменилось. ...']
```
The fake runner is a stand-in for the real orchestrator→codex tree; the mechanism under test is the dispatcher's direct-child-only reaping, not the fake's behavior.

**Minimal fix direction:** start the runner in its own session/process group and terminate the group on timeout/stop with the same PID-reuse/attribution guard used in `DefaultLauncher` (never killpg an unattributed/recycled group; fall back to single-PID + `intervention_required` if attribution is unclear), or explicitly track/reap descendants. Ensure the recovery snapshot is not taken while a known orphan is alive (or wait/reap it first). Add a regression with a real grandchild that writes after the timeout. No code change made (ARENA-1 `dispatcher.py` handoff).

**Spec/ticket breakdown:** warranted — `DISPATCHER-TERMINATE-GROUP`. Invariant: "a runner timeout/stop leaves no task-mutating descendant; the next recovery snapshot is stable." Needs a short acceptance/test (real grandchild, timeout, assert no writer and successful resume after a clean re-run). Edges: independent of F-01/F-02; same `dispatcher.py` handoff/lock as F-01 (can share one handoff but separate commits/tests for revert granularity). Blocked by the ARENA-1 handoff only.

---

### F-04 — `cancel` leaves `pause_requested=True`; a cancelled task is treated as "pause saved" and `resume` silently no-ops (P1, verified on main and on PR #149)

**Naming note:** the brief's "#149" is **PR #149** (`feat(task-control): add task actions seam (#131)`, head `298be82`, +1507/−0). The pause_requested defect is recorded in that PR's description as "pre-existing / tracked separately" and has no separate issue number. This audit shows it is **not confined to PR #149**: the same defect exists on main in the Telegram cancel path.

**Code:**
- Main, `ai_team/telegram_controller.py:3603-3649` — `_cancel_task` loads the task, checks `TASK_CANCELLABLE_STATUSES`, then at **:3633-3635** sets `item["status"] = "cancelled"` and `item["error"] = ...` and saves. It never clears `pause_requested`.
- Main, `.codex/tools/ai_team_orchestrator.py:2227-2233` — `continue_auto_pipeline` prints `Задача ...: запрос паузы сохранён; ...` and returns 0 whenever `pause_requested` is true, regardless of status.
- Main, `.codex/tools/ai_team_orchestrator.py:3147-3175` — `resume_task` sees `pause_requested` and a non-active status, clears the flag via `set_pause_requested(..., False)`, sets `result = 0`, and because the status is not in `{interrupted, quota_paused, router_paused}` it does **not** call `_resume_task_unlocked` → silent no-op exit 0.
- PR #149 `ai_team/task_control.py:789-791` — `cancel` sets status/error and saves, also without clearing `pause_requested` (pause at `:762-767` sets it).
- Orchestrator gate `.codex/tools/ai_team_orchestrator.py:3152-3170` (same silent-clear behavior) is the shared resume path.

**Expected:** cancel is terminal and clears all pause/resume intent; a cancelled task must not be reported as paused or silently resumed; `resume` on a cancelled task should be an explicit error/non-zero (or a clear no-op with a diagnostic), not exit 0 after clearing the flag.

**Actual — main (Telegram path), reproduced:**
```
pause ok: True status: executed pause_requested: True
after Telegram cancel: status: cancelled pause_requested: True revision: 4
Задача ...: запрос паузы сохранён; контрольная точка достигнута, следующий этап не запускается.
continue_auto_pipeline rc: 0 | codex executed: False
task state: {'status': 'cancelled', 'pause_requested': True}
resume exit: 0 | stdout: [] | stderr: []
after resume: status: cancelled pause_requested: False
```
**Actual — PR #149 (`task_control.cancel`), reproduced:** same persisted result (`status=cancelled`, `pause_requested=True`, revision 4); `continue_auto_pipeline` prints the pause message and does not run codex; `resume` exits 0 and clears the flag without changing the status.

**Repro:**
```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_149_main.py          # clean main, Telegram _cancel_task
/opt/data/ai-team-org/venv/bin/python repro_149_pause_cancel.py  # PR #149 head 298be82, TaskControl.cancel
```
(The main repro drives the real `Controller._cancel_task` with a stub API and the real `TaskStore`; the PR repro drives the real `TaskControl` CLI-backed action and the real orchestrator `continue_auto_pipeline`/`resume`.)

**Minimal fix direction:** in both cancel paths, clear `pause_requested` in the same revision-checked update as the status change (or build the updated record with the flag false and save under CAS); add a regression asserting the persisted record after cancel has `pause_requested is False` and that `continue_auto_pipeline` does not print the pause message/run codex. Separately, make `resume` on a cancelled terminal status an explicit error/non-zero (or a documented no-op with a diagnostic) instead of silently clearing the flag and exiting 0; optionally short-circuit cancelled in the auto-pipeline gate. The minimal fix can stay in the two cancel paths (no orchestrator edit); an orchestrator gate hardening would need a separate handoff because `.codex/tools/ai_team_orchestrator.py` is ARENA-2-owned and only scoped to SKILLS-TESTER-001.

**Spec/ticket breakdown:** warranted — `CANCEL-PAUSE-CLEAR`, with a short spec: "cancel is terminal; it clears pause/resume intent; resume on a cancelled task is rejected or explicitly reported." Acceptance: both cancel paths (Telegram main, task_control PR #149) leave the flag false; `continue_auto_pipeline` does not run; `resume` on cancelled exits non-zero or prints an explicit diagnostic. Edges: #148/#149 canonical-PR decision (see F-05/coordination), GPT-4/frozen TRACK-PR-071 for the Telegram file, unowned `task_control.py` (needs a lock), and the orchestrator gate only if the no-op is kept. Blocked by ownership/handoff and the duplicate-PR decision, not by the code change itself.

---

### F-05 — Coordination registry/ownership gaps for PRs #147–#151 and new files (P2 governance, new, verified)

**Actual (reproduced):**
- `coordination/state.json` has PR records only through #73 (grep for `"number": 14[7-9]|15[01]` → 0). It has no records for the merged #100/#101 either (they are commits, not PR records, which is acceptable, but the open PRs #147–#151 are absent).
- `coordination/OWNERSHIP.md`/`state.json` have no owner rows for `ai_team/supervisor.py`, `ai_team/task_control.py`, `ai_team/route_readiness.py`, or `ai_team/task_status.py`; `supervisor.py` appears only in a forbidden scope and a historical PR file list. PR #150 therefore modifies an unowned file; PR #149 modifies another unowned file; PR #151 modifies a third.
- `python -m coordination.validate` on main reports only `NIGHT-GPT1-COORD-001: task lock has expired` + 8 pre-existing legacy warnings, then `Coordination validation failed` (the expired lock is a registry-staleness symptom, not the missing PRs/owners). `pytest tests/test_coordination.py -q` → 30 passed. So the validator does not catch the missing PR/owner records.

**Impact:** the merge gate/validator cannot scope-check or uniquely own PRs #147–#151 or the files they touch; two executors could collide on `supervisor.py`/`task_control.py`; the registry is stale by at least five open PRs and several merged commits. This is governance, not a runtime defect.

**Minimal fix direction (GPT-1, `coordination/**` only):** refresh `state.json`/`TASKS.md`/`OWNERSHIP.md`/`LOG.md` with live heads for #147–#151 (and #100/#101 merge records if the registry tracks merges), add exclusive owner rows for `supervisor.py` + its test, `task_control.py` + its test, `route_readiness.py` + its test, `task_status.py` + its test, and add validator coverage that fails when an open PR touches an unowned file or when a PR record is missing. Do not edit source/tests. (I did not modify coordination/** per the task rules.)

**Spec/ticket breakdown:** warranted as `COORD-REGISTRY-REFRESH` (a governance task, not a code spec). Edges: precedes/parallels the merge of #150/#149/#151; the CANCEL-PAUSE-CLEAR and SUPERVISOR-CRASH-GROUP tickets need the owner rows before they can be claimed cleanly. The #148/#149 duplicate decision is a merge-gate/GPT-2 item; I did not diff #148 beyond the branch stat below.

**Coordination note (not fully verified by me):** PR #148 (`executor-1/e1-2026-12-25-131-task-control`, +976/−0, 2 files) and PR #149 (`executor-2/...`, +1507/−0, 2 files) are duplicate implementations of the same #131 S1; both exceed the ADR-0002 800-line limit per the planner note in PR #149. Branch stats were verified locally; the 800-line/ADR interpretation is quoted from the planner comment, not independently re-derived. Only one should merge; the cancel fix should land once in the canonical implementation.

---

### K-01 — #147 hang teardown: verified on main, fixed only on open PR #150 (not merged)

**Code:** main `ai_team/supervisor.py` `DefaultLauncher.terminate` signals only the leader PID (the pre-#150 behavior); PR #150 adds group tracking + `/proc`-based liveness and the regression test.

**Repro (main):** `repro_d_audit.py` (real dispatcher + real orchestrator + hanging fake codex; SIGSTOP the dispatcher; `Supervisor._handle_hung`):
```
dispatcher pid: 10376
task lock held by orchestrator: True
dispatcher alive after _handle_hung: False
orphan orchestrator pids (children of dead dispatcher): []   # reparented after the leader died; pgrep -P on the dead leader finds nothing
task lock still held by orphan: True
lock holders: [(10390, '.../ai_team_orchestrator.py --root ... res')]
events: ['crashed', 'hung_handled']
new dispatcher result for the task: busy status: executing
```
**PR #150 evidence:** `pytest tests/test_supervisor_hung_orphan.py` on `b36da0c` → `2 passed`; the same file against main → `1 failed, 1 passed` (the SIGSTOP test fails with `orphaned orchestrator still holds the task lock`). The fix is real for the hang path but unmerged; F-02 shows the crash path remains broken on the branch.

**Status:** not a new defect; #147 is valid and PR #150 is the fix vehicle. Do not merge #150 until F-02 is addressed or explicitly accepted as a known residual (the PR text already admits a reaped-leader residual, but the repro shows it is the normal crash path).

---

### K-02 — #124 heartbeat teardown ENOTEMPTY flake (test-only; not reproduced locally)

**Status:** ledger evidence: CI 3.11/3.12 red with `OSError: [Errno 39] Directory not empty` in `test_heartbeat_is_written_for_supervisor_monitoring`; a strengthened repro (heartbeat interval 15 s → 0) is 1/2 red; N=5 locally was 4/5 green with 1 red. In this session I ran the single test 5× on clean main: **5/5 passed** (0.32–0.35 s each). Root cause per the ledger/code: `_start_heartbeat` starts a daemon thread without stopping it; teardown rmtree races the heartbeat write. It is a test-isolation flake, not a product defect; the proposed production fix (`Event` + `_stop_heartbeat`/join + `addCleanup`) touches `ai_team/telegram_controller.py` (GPT-4) and the test (GPT-1). **Not reproduced locally in 5/5; classified as a known flake, not refuted as a product defect.** No new ticket; fold into #124.

---

### K-03 — #90 watch `time.sleep` patch leak (test-only; reproduced as suite instability)

**Status:** ledger: `patch.object(team.time, "sleep")` patches the global `time` module; `Popen.wait` polling calls `time.sleep(0.05)`, breaking `assert_not_called` and leaking a `KeyboardInterrupt` into later tests. In this session: full suite on main aborts with `KeyboardInterrupt` at 89 passed (`/usr/lib/python3.13/unittest/mock.py:1228`); full suite on PR #150 completes with `1 failed, 1091 passed, 234 subtests` — the single failure is `SUBFAILED(stage='execute') tests/test_ai_team_orchestrator.py::OrchestratorTests::test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` (the known watch test). This is order-dependent test pollution, not a product defect. Owner GPT-1; the validated proxy-`time` fix is in the ledger. **No new ticket; fold into #90.**

---

### K-04 — PR #151 (#139) capability-readiness fix: verified, open/unmerged, scoped, no orchestration impact

**Diff (verified):** `ai_team/route_readiness.py` (+67/−4) and `tests/test_route_readiness.py` (+303/−0), base `306faf5`, head `563609f` (total +370/−4). No changes to dispatcher/supervisor/task_store/leases/worktrees/orchestrator.

**Evidence:** 5/5 new tests pass on the PR head; the same file against main fails 3/5 (`unavailable` returns `READY`/not `UNAVAILABLE`; mixed lacks a non-ready entry; unreadable returns `NOT_CONFIGURED`), confirming the TDD claim and the defect on main. The PR fixes the report predicate only; `probe_ready_model` re-check before sending is #140 and explicitly out of scope. No live/paid calls.

**Status:** open/unmerged; merge-gate/GPT-2. Not a defect in main today (the fix is not merged), and it does not interact with the recovery/teardown/lease findings. No new ticket beyond #139/#151 review.

---

### K-05 — #100/#101 merged fixes: focused regressions pass, no new defect found

**Evidence:** `e30310d` (#100 leases mutation lock) and `306faf5` (#101 agent-registry file lock) are on main. Focused suite on clean main: `91 passed, 5 subtests` including `test_leases_concurrent.py`, `test_leases_reclaim_race.py`, `test_task_store.py`. The ledger has pre-fix red/fixed-green mutation evidence for both. I did not find a remaining TOCTOU in the covered paths: `leases.acquire_lease`/`release_lease`/`refresh_lease`/`reclaim_stale_leases` are serialized by `_mutations_lock` (`leases.py:126-211`), the task lock uses the same flock files as the orchestrator (`orchestrator.state_dir` == `leases.orchestrator_state_dir`, both `XDG_STATE_HOME/ai-team/orchestrator/<sha256(root)[:20]>`), and `TaskStore.save` is per-task CAS under a write lock with atomic replace (`task_store.py:354-400, 492-534`). One non-reproducible hardening note: `supervision.process_matches` returns True when the lease identity is missing (`supervision.py:239-252`), so a malformed lease with `identity: null` and a reused live PID would be treated as owned; all writers set identity, so this requires corrupt-state injection and was not reproduced.

---

### K-06 — Worktree integrity checks fail closed (no new defect)

`repro_worktree_integrity.py` on clean main (6 cases):
```
1 clean planned: state=ready issue=None
2 worktree HEAD moved (commit): state=needs_review issue=head_mismatch
3 planned with matching after_paths: state=ready issue=None
4 planned + foreign untracked file: state=needs_review issue=unexpected_changes
5 worktree directory deleted: state=needs_review issue=worktree_unverifiable
6 worktree replaced by symlink: state=needs_review issue=worktree_unverifiable
```
Interpretation: executor commits (HEAD != baseline), foreign drift, deletion and symlink swap are all refused/needs_review; a repair cycle with matching `after_paths` is allowed. No new integrity defect. Minor diagnostic nit: changing the worktree branch name yields `worktree_unverifiable` rather than `identity_mismatch` (still fail-closed; operator-facing wording only). The #146 root-snapshot defect is separate: the worktree binding itself is usable; the dispatcher records the wrong workspace.

---

## 4. What was NOT verified and why

1. **#124 not reproduced locally** (5/5 single-test green). Relying on the ledger's CI 3.11/3.12 red and the 0-interval strengthened repro; I did not run the full `test_autonomy3_telegram.py` N-times to catch the rare teardown race.
2. **Full suite on main is not cleanly runnable** in this container because of #90 (aborts at 89 passed with `KeyboardInterrupt`). The 1089-passed baseline is from the ledger; I did not obtain a clean 1089-pass main full run here. The PR #150 full run (1091 passed / 1 failed) is confounded by #90, so it is not a clean regression signal for #150 beyond the focused 185-test run.
3. **PR #150's claimed "1091 passed / 0 failed"** is not reproducible as stated: this run gave 1091 passed / 1 failed (the known #90 watch test), 234 subtests. The one failure is not attributable to the PR diff (it is the known #90 test), but I cannot honestly claim 0 failed.
4. **F-01/F-02/F-03 fixes were not implemented or validated.** No edits were made (ownership/handoff); the report gives directions only. The #146 fix in particular must be validated by ARENA-1 with an isolated-worktree regression.
5. **PR #150 PID-reuse/group-reuse residual** was assessed by code reading, not reproduced: deterministically forcing PID reuse of a leader/group between leader death and escalation is timing-dependent and was not flakily reproduced. The F-02 crash-path orphan was reproduced (including a direct `terminate()` returning `already-dead` while the orchestrator still holds the lock); the narrow "leader reaped before escalation" race was not independently isolated.
6. **Lease malformed-identity / PID-reuse hardening** (`process_matches` accepting `identity=None`) was not reproduced; it requires injecting a corrupt lease with a null identity and a reused live PID. All normal writers set identity.
7. **Termux/Android, live/paid providers, Telegram, production/deploy** were not tested (out of scope/constraints). Linux-only repros; no physical reboot, no real Codex/Telegram.
8. **`acceptance.py`/`service.py`** were inspected for task-lifecycle/recovery surfaces; no defect was found, but this was not an exhaustive audit of every acceptance check/service command. No clean bill of health is claimed beyond the inspected greps/tests.
9. **#148/#149 duplicate decision and the ADR-0002 800-line interpretation** are quoted from the planner/PR description; I verified the branch diff stats (+976 vs +1507, 2 files each) but did not independently adjudicate which PR is canonical or re-derive the ADR limit.
10. **#151's #140 probe re-check** was not implemented/tested; it is explicitly out of scope in the PR and a separate issue.

---

## 5. Proposed vertical ticket breakdown (blocking edges, ownership, domain vocabulary)

**Recommendation:** a spec/ticket breakdown **is warranted** for the new items (F-02, F-03, F-04) and for the registry refresh (F-05); F-01 already has #146 and should be split only into a focused slice, not a new spec. The known flakes (#124/#90) need no new breakdown — they belong to their existing test-fix tickets. The breakdown below uses the repo's vocabulary (`S1`/`S2` slices, `RECOVERY-*`, `SUPERVISOR-*`, `DISPATCHER-*`, `CANCEL-*`, `COORD-*`, `TRACK-*`, `ARENA-1/2`, `GPT-1..6`, `merge-gate/GPT-2`, ADR-0002) and respects the recorded ownership (`ai_team/dispatcher.py` = ARENA-1; `.codex/tools/ai_team_orchestrator.py` = ARENA-2, scoped to SKILLS-TESTER-001 unless a new handoff; `coordination/**` = GPT-1; merge = GPT-2/merge-gate).

| Slice | Title | Owner / claim | Depends on / blocked by | Acceptance (short) | Edges |
|---|---|---|---|---|---|
| `RECOVERY-S1b` | Dispatcher orphan snapshot resolves the verified worktree (fixes #146) | ARENA-1 (`ai_team/dispatcher.py`), only after a confirmed handoff/lock | **Blocked by ARENA-1 handoff**; not by #128 (per #146 clarification) | `_handle_active_stage` with `isolate=True` records worktree dirty paths/hashes; resume passes the recovery gate; non-isolated behavior unchanged; new regression fails on main/passes with fix | F-01; no dependency on F-02/F-03 |
| `SUPERVISOR-CRASH-GROUP` | Reap the started process group on dispatcher **crash**, not only hang; add a crash-reap path that uses the recorded pgid with attribution (extends PR #150) | `ai_team/supervisor.py` currently **unowned** → GPT-1 must assign; implementer ARENA-1 or a newly assigned owner; same branch/owner as #147 ideally | GPT-1 ownership assignment; #147 PR review/merge-gate; F-02 reproduced | SIGKILL of the dispatcher → supervisor crash handling leaves no lock holder; fresh dispatcher returns recoverable, not busy; SIGSTOP test still passes; PID-reuse/foreign-group fallback test green | #147 (same root); F-03 independent; must land before merging PR #150 or #150 is explicitly partial |
| `DISPATCHER-TERMINATE-GROUP` | Runner timeout/stop terminates the runner process tree; no task-mutating descendant survives (fixes F-03) | ARENA-1 (`ai_team/dispatcher.py`), same handoff/lock as RECOVERY-S1b | ARENA-1 handoff; no code blocker | With `child_timeout` expired, no descendant writes after `_execute` returns; a subsequent recovery snapshot is stable and resume does not fail "state changed" without a human change; foreign-group/PID-reuse guard test green | F-03; independent of F-01/F-02; can share the dispatcher handoff but keep separate commits/tests |
| `CANCEL-PAUSE-CLEAR` | Cancel clears `pause_requested` (Telegram + task_control) and resume-on-cancelled is explicit/rejected (fixes F-04) | Telegram path: GPT-4 (`ai_team/telegram_controller.py`, frozen via TRACK-PR-071 → needs a fresh handoff/lock). task_control path: unowned → new lock/author (PR #149 author or a new task). Orchestrator gate only with a separate ARENA-2 handoff | #148/#149 canonical-PR decision (merge-gate/GPT-2); GPT-4/frozen-PR handoff; task_control lock; if the orchestrator gate is changed, ARENA-2 handoff | Both cancel paths persist `pause_requested=False`; `continue_auto_pipeline` does not print the pause message/run codex; `resume` on cancelled exits non-zero or prints an explicit diagnostic; regressions for both paths | F-04; duplicate #148/#149 decision; frozen TRACK-PR-071 constraint; independent of F-01/F-02/F-03 |
| `COORD-REGISTRY-REFRESH` | Refresh `state.json`/TASKS/OWNERSHIP/LOG for #147–#151 and add owner rows/validator coverage for new files (fixes F-05) | GPT-1 (`coordination/**`), merge = GPT-2/merge-gate | None (independent); should precede or run parallel to the merges so the gate can scope-check | Validator passes with no expired-lock/unknown-owner errors for the new PRs/files; owner rows unique; missing-PR/unowned-file validator cases are red on a synthetic fixture; #148/#149 duplicate recorded | F-05; gates clean claiming for SUPERVISOR-CRASH-GROUP and CANCEL-PAUSE-CLEAR; independent of code slices |

**Blocking edges / merge order (suggested):**
1. `COORD-REGISTRY-REFRESH` can start immediately (GPT-1) and unblocks clean claims/scope checks for the other slices; it does not block the code fixes themselves.
2. `RECOVERY-S1b` and `DISPATCHER-TERMINATE-GROUP` both need the same ARENA-1 handoff/lock for `ai_team/dispatcher.py`; they can be one handoff with two commits/tests (or two locks sequentially). Neither is blocked by the other.
3. `SUPERVISOR-CRASH-GROUP` needs the GPT-1 owner row for `supervisor.py` first; it should be a follow-up to PR #150 (same branch/owner) so #147's fix and the crash fix are reviewed together. Do not merge #150 while F-02 is open unless the merge-gate explicitly accepts the known crash-path residual (the repro shows it is the normal crash path, not a narrow race).
4. `CANCEL-PAUSE-CLEAR` is blocked by the #148/#149 canonical-PR decision and by ownership: the Telegram path needs GPT-4 (frozen TRACK-PR-071) and the task_control path needs a lock/author. Apply the fix once, to the canonical implementation; add one regression per path (or a parametrized test) rather than duplicating in both PRs.
5. Merge order (suggested): `COORD-REGISTRY-REFRESH` → `SUPERVISOR-CRASH-GROUP` (with #150) → `RECOVERY-S1b` → `DISPATCHER-TERMINATE-GROUP` → `CANCEL-PAUSE-CLEAR`, subject to GPT-2/merge-gate. The exact order can change; the hard edges are the ARENA-1 handoff (F-01/F-03), the supervisor.py owner assignment (F-02), and the #148/#149 + GPT-4/frozen-PR decisions (F-04).

**Spec-ticket verdict per item:** F-01 yes (existing #146; focused slice, no new spec), F-02 yes (new ticket; short invariant/acceptance), F-03 yes (new ticket; short invariant/acceptance), F-04 yes (new ticket; short spec + both-path regressions), F-05 yes (governance task; PROTOCOL/OWNERSHIP are the spec), K-01/K-04 no new ticket (existing #147/#139/#151 review/merge), K-02/K-03 no new breakdown (existing #124/#90 test fixes).

---

## 6. Sources / citations

- Code: `ai_team/dispatcher.py:480-514, 518-606`; `ai_team/supervisor.py:116-266, 348-498`; `ai_team/telegram_controller.py:3531-3649`; `ai_team/task_control.py` (PR #149) `762-803`; `.codex/tools/ai_team_orchestrator.py:627-659, 2212-2233, 3026-3054, 3147-3175, 333-385`; `ai_team/leases.py:121-281`; `ai_team/supervision.py:239-252`; `ai_team/task_store.py:354-534`; `ai_team/worktree_lifecycle.py:135-282`; `ai_team/runtime_monitor.py:495-628`.
- Tests: `tests/test_autonomy3_dispatcher.py:175-227` (root-only Scenario 13), `tests/test_supervisor_hung_orphan.py` (PR #150 new), `tests/test_task_control.py` (PR #149 new), `tests/test_route_readiness.py` (PR #151 new), `tests/test_coordination.py` (30 passed).
- Tickets/PRs: #146 (open, Blocked; parent #129; #128 not a code dependency per 2026-12-25T00:55Z), #147 (open; fixed by PR #150 @ `b36da0c`, not merged), #149 = PR #149 (`298be82`, +1507/−0; duplicate of #148 `executor-1` @ `9f994a7`, +976/−0), #151 = PR #151 (`563609f`, +370/−4, closes #139, open/unmerged), #124/#90 (ledger/FLAKE_LEDGER.md), #100/#101 (merged `e30310d`/`306faf5`).
- Coordination: `coordination/PROTOCOL.md`, `TASKS.md`, `OWNERSHIP.md`, `STATUS.md`, `LOG.md`, `state.json` (read only; not modified). Validator output: 1 error (`NIGHT-GPT1-COORD-001` expired lock) + 8 warnings; `tests/test_coordination.py` 30 passed.
- Repro scripts (scratch, not committed): `/opt/data/cache/scratch/repro_146_audit.py`, `repro_d_audit.py`, `repro_crash_group.py`, `repro_dispatcher_orphan.py`, `repro_149_main.py`, `repro_149_pause_cancel.py`, `repro_worktree_integrity.py`. They are the exact commands used; the scripts are outside the repo by design (no tracked-file edits).

---

## 7. Independent verification addendum (this pass, 2026-12-24 ~20:00Z)

This addendum records a second, independent audit pass on the same clean base (`306faf54b41a181bf878b5e6d23962b2292fa5c1`, detached `/opt/data/cache/scratch/audit-clean`). It confirms the peer findings above and adds one hardening risk plus stronger/real-process evidence. No tracked file was edited; this is the only change to the findings file.

**Confirmations (same conclusions, independent scripts):**

- **F-01 / #146** — `/opt/data/cache/scratch/repro_a_verify.py` (real isolated worktree via `WorktreeLifecycle.prepare`, real orchestrator `resume`): `detect result: ready status: interrupted`, `recovery_paths (main root): []`, `worktree dirty paths: ['??', 'executor_changes.txt']`, `resume exit: 2`, stderr `После recover рабочее состояние изменилось...`, final `interrupted`, `recovery_paths after: []`. Same defect and output as F-01.
- **F-02 / #147 crash residual** — `/opt/data/cache/scratch/repro_147_crash_group_ab.py` (stock `DefaultLauncher`, real dispatcher/orchestrator, fake sleeping `codex`, dispatcher SIGKILL + one supervisor tick): on main `supervisor events: ['crashed']`, lock holder PID still alive, `fresh dispatcher result: busy status: executing`; on PR #150 head `b36da0c` the same (new PIDs). Confirms F-02 and that the crash path is not fixed by #150.
- **F-03 / dispatcher grandchild** — additionally reproduced with the **real orchestrator** (not just a fake runner) and a fake `codex` that appends to the isolated worktree (`/opt/data/cache/scratch/repro_exec_grandchild.py`, `child_timeout=1.0`): `_execute returned code=124 after 1.01s`; `codex writes 1s after dispatcher returned: 7`; `codex writes 3s after dispatcher returned: 17 -> writer alive after the dispatcher returned`; `worktree dirty: ['??', 'executor_changes.txt']`. This strengthens F-03: the survivor is the real codex grandchild of the real orchestrator, not a synthetic process.
- **F-04 / #149** — `/opt/data/cache/scratch/repro_149_cancel_pause.py` (real `TaskStore` + real `Controller._cancel_task` + real `continue_auto_pipeline`): `after pause: pause_requested = True status = planned`; `after cancel: status = cancelled pause_requested = True`; `continue_auto_pipeline rc: 0`; output `Задача ...: запрос паузы сохранён; контрольная точка достигнута, следующий этап не запускается.` Confirms F-04 on main (Telegram path). The peer also verified the PR #149 `task_control.cancel` path.
- **F-05 / governance** — independently checked: `grep` for `"number": 14[7-9]|15[01]` in `coordination/state.json` returns nothing; `OWNERSHIP.md` has no row for `ai_team/supervisor.py`, `ai_team/task_control.py`, `ai_team/route_readiness.py`, or `ai_team/task_status.py` (only `team_supervisor.py`); `python -m coordination.validate` → `ERROR: NIGHT-GPT1-COORD-001: task lock has expired` + 8 warnings, `Coordination validation failed: 1 error(s), 8 warning(s)`, and it does not flag the missing PR/owner records. Confirms F-05.

**New hardening risk (not in the peer file): ORCH-R1 — live hung worker/lease holder is not reaped; production relies on a 6h child timeout and a supervisor that monitors only the dispatcher heartbeat.**

- Code: `ai_team/dispatcher.py:58` (`DEFAULT_CHILD_TIMEOUT = 6 * 3600`), `:170` (`max(60, ...)`), `:518-580` (only the direct child is reaped); `ai_team/supervisor.py:302-310` (hang detection uses the dispatcher’s own heartbeat, not its children); `ai_team/leases.py:116-118` (`lease_active` = PID liveness only; no heartbeat/TTL) and `:188-211` (reclaim only at dispatcher startup, only dead owners); orchestrator `reconcile_task_workers` (`.codex/tools/ai_team_orchestrator.py:2853+`) notifies/classifies but never kills; `ai_team/runtime_monitor.py:456-493` is event-only.
- Repro (`/opt/data/cache/scratch/repro_hung_holder.py`): a helper holds a valid lease + task lock and is SIGSTOPped (hung but alive); the dispatcher reports `busy` and the task stays `executing` at t0 and t+65s:
  ```
  lease active: True lock busy: True
  holder SIGSTOPped (hung but alive)
  t0: dispatcher sees=busy status=executing lease_active=True lock_busy=True
  t+65s: dispatcher sees=busy status=executing lease_active=True lock_busy=True
  ```
- Interpretation: the dispatcher has no reaper for a non-child holder; in production the worker is the dispatcher’s child, so the 6h child timeout is the automatic reaper, but the supervisor monitors the dispatcher heartbeat (not the child), and the orchestrator’s reconciliation only notifies. Effective hang detection/teardown latency is up to 6h by default; a stray non-child lease holder is not reaped at all. Severity: Medium (hardening/latency), not a blocker for ORCH-01/03/04. The production 6h child path was not waited for in full (not a defect reproduction, a latency/ownership observation).

**PR #150/#151 fix-state additions:**

- PR #150 (`b36da0c`): the new hang regression passes 2/2 on `b36da0c`; the same test against clean main is `1 failed, 1 passed` (the SIGSTOP case fails with `orphaned orchestrator still holds the task lock`). The 3.12 CheckRun FAILURE (19:22:55Z) was **not reproduced**: this container has only Python 3.13 (`/usr/bin/python3.13`; no `python3.12`/`python3.11`), so the 3.12 red cannot be attributed here. merge-gate should re-run 3.12 before merge. PR #151 (`563609f`) touches only `ai_team/route_readiness.py` + `tests/test_route_readiness.py`, is green/MERGEABLE, and is outside the recovery/teardown domain; no orchestration impact.

**Status:** this addendum is read-only verification; no edits, commits, pushes, PRs, merges, or Hub claims were made. The only repo-tree change remains the new untracked findings file (this addendum included).

---

## 8. Delivery status (this run, 2026-12-25)

- Specification published: **#157** `[SPEC] Recovery & teardown hardening — crash-path reaping, runner process trees, cancel/pause consistency, registry refresh` (bug + Proposed).
- Tickets published, all sub-issues of #157, labels bug/enhancement + Proposed, no claims/locks:
  - **#158** `SUPERVISOR-CRASH-GROUP` (F-02) — native blocked-by **#147**; additionally GPT-1 ownership for the supervisor component and PR #150 reuse/merge-gate.
  - **#159** `DISPATCHER-TERMINATE-GROUP` (F-03) — confirmed ARENA-1 handoff/lock; serialize with #146/RECOVERY-S1b.
  - **#160** `CANCEL-PAUSE-CLEAR` (F-04) — #148/#149 canonical decision, GPT-4/frozen TRACK-PR-071 handoff, task-control lock/author, ARENA-2 only if the orchestrator gate changes.
  - **#161** `COORD-REGISTRY-REFRESH` (F-05) — GPT-1 `coordination/**` scope; no code blocker; validator coverage policy may need GPT-1/GPT-2 acceptance.
- Hub REPORT comment **8044708619** on #45 records the audit, artifacts, next steps and limits.
- This file remains untracked in the working tree; GPT-1 should include it in the coordination refresh/PR. No commits/pushes/PRs/merges were made by this run.