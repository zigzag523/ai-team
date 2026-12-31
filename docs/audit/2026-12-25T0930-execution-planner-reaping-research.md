# Shared process-tree reaping primitive — execution-domain design (read-only research)

**Role:** execution-domain research (read-only). Base `main` `595f2bb` (CI #94). No source edits, no commits/push/PR/merge, no GitHub writes, no live/paid/Telegram. Artefact: this untracked `docs/audit/` file. Experiments ran in a throwaway worktree `/opt/data/cache/scratch/wt-reap` @ `595f2bb` (removed afterwards) plus `/opt/data/cache/scratch/proto_*.py` (outside the repo, not imported by it).

**State checked:** `main` = `595f2bb`. Since the 08:20 audit base `306faf5`: `a06b453` (#150, supervisor hang/group only), `2aa8b77` (#142), `30cfee8` (#102), `fe4cb8a` (#104), `6a5edc4` (#119), `772d583` (#155), `595f2bb` (#94). No new dispatcher/worktree/lease logic. All four open issues reproduce on `595f2bb` (re-ran #158/#159 this session; #166 unchanged per 08:20).

## 0. Reproduction this session (offline, isolated `XDG_STATE_HOME`, fake `codex`)

```
python repro_147_crash_group_ab.py wt-reap
dispatcher pid: 18419
orchestrator lock holder before kill: [18426] busy: True
dispatcher alive after SIGKILL: False
supervisor events: ['crashed']
lock holders after supervisor crash handling: [18426]
orchestrator alive: True
fresh dispatcher result: busy status: executing
```
→ #158 confirmed on `595f2bb`: the crash branch (`supervisor.py:365-366`) forgets the launcher and records the crash without terminating; the orchestrator survives in the dispatcher's group and holds the flock.

```
python repro_exec_grandchild_1225.py (wt-reap)
_execute returned code=124 after 1.01s (child_timeout=1.0)
codex writes 1s after dispatcher returned: 6
codex writes 3s after dispatcher returned: 16 -> writer alive after the dispatcher returned
worktree dirty: ['??', 'executor_changes.txt']
```
→ #159 confirmed: `dispatcher.py:536-541` spawns the orchestrator without `start_new_session`, so it shares the dispatcher's process group; `:563-580` signals only the direct child.

Prototype (`/opt/data/cache/scratch/proto_reap.py`, 10/10 assertions): group reaping with TERM→KILL; starttime mismatch → `intervention_required` with the target untouched; recorded-pgid mismatch → refusal; SIGSTOP'd holder reaped via SIGCONT+TERM/KILL; lease double-release → second call `False`; runner without `start_new_session` shares the caller pgid, with it does not.

End-to-end simulation (`proto_e2e.py`, #159 path with a runner that puts the orchestrator in its own session and reaps the tree): `rc=124 @1.05s`, writer log stable (2 lines at +1s and +3s), lease released, task not stranded (`executing`, not busy). #158 was reproduced with the real repro above; a second synthetic fixture (leader holds lease, child holds the flock) confirmed the helper kills a live group member after the leader's SIGKILL (`helper: killed | pgid …: 1 member(s) reaped`). Note: a first synthetic attempt failed to model the flock holder (child did not inherit/re-open the lock fd) — that fixture was discarded; `repro_147` remains the authoritative #158 evidence.

## 1. Inventory: existing APIs and limits

| API | Location | What it does | Limit for reaping |
|---|---|---|---|
| `DefaultLauncher.start` | `supervisor.py:116-139` | launches with `start_new_session=True`; records `pgid→pid` in `_groups` (109-114) and returns `pid`+`identity` (starttime) | group map is in-memory only; gone when the launcher/supervisor restarts; no crash-path use |
| `DefaultLauncher._terminate_group` / `terminate` | `supervisor.py:188-212`, `214-266` | `killpg(TERM)`→grace→`killpg(KILL)`, group-liveness check, owned-group guard, reaps the leader | only for handles the launcher owns (`_handles`/`_groups`); not reachable from the crash branch |
| `DefaultLauncher.poll` / `_group_alive` | `supervisor.py:141-172` | keeps the group mapping while descendants live | no signal, no reaping |
| `Supervisor._supervise` crash branch | `supervisor.py:365-366` | `forget(name)` + `_record_crash` | **does not terminate** → #158 residual |
| `Supervisor._handle_hung` | `supervisor.py:488-498` | `launcher.terminate(pid, identity)` (group via #150) | hang path only; SIGSTOP'd holder of a *task* lease is not a managed component |
| `Dispatcher._default_runner` | `dispatcher.py:518-561` | spawns orchestrator, waits in 1s slices, refreshes lease (557-561), rc 124/130 | no new session/group; no tree reaping |
| `Dispatcher._terminate_child` | `dispatcher.py:563-580` | `child.terminate()` → 10s → `child.kill()` → 5s | direct child only; grandchildren survive → #159 |
| `Dispatcher._execute` | `dispatcher.py:582-606` | acquire lease (588), run, release lease in `finally` (602) | release is PID-based; lease owner = dispatcher, not the runner |
| `reclaim_stale_leases` | `leases.py:188-211` | unlinks leases whose owner is dead (`lease_owner_alive` 110-113) | live/hung owners untouched (documented, intentional); no SIGSTOP/TIMESTAMP logic |
| `release_lease` / `refresh_lease` | `leases.py:156-170`, `146-153` | compare **pid only** (`lease.get("pid") != owner_pid`), delete/unlink under `.mutations.lock` | PID-reuse blind spot: a recycled PID can delete/replace a live lease; no identity/acquired_at compare |
| `task_lock_busy` / `hold_task_lock` | `leases.py:236-281` | flock probe/hold on `task-<id>.lock` | no holder enumeration; cannot tell *who* holds it |
| `worktree_lifecycle.prepare/reconcile` | `worktree_lifecycle.py:135-194`, `209-282` | intent-first worktree create/match, clean-tree + store-equality checks | process-agnostic; a surviving writer makes the tree dirty → spurious `needs_review`, so reaping must precede reconcile |
| `pid_identity` / `process_matches` | `supervision.py:216-236`, `239-252` | `/proc/<pid>/stat` field 22 (starttime) and full-identity check | `process_matches` accepts `identity=None` as alive (245-251) — must **not** be reused as a reaping guard |
| `service.py:167`, `supervisor.py:130,735` | — | `start_new_session=True` for managed components | dispatcher started by `service.py` is its own group leader, but the runner inherits that group |

Key structural fact: the lease owner (dispatcher) and the flock holder (orchestrator) are different processes; leases only prove the dispatcher's liveness, so a dead dispatcher leaves a reclaimable lease and a live flock holder (#158), while a hung non-child holder is invisible to every automated path (#166).

## 2. Proposed helper

**Module:** new `ai_team/process_tree.py` (no existing module owns process trees; `supervisor.py` has group logic but is launcher-coupled and unowned; putting it there would entangle #150's plumbing with the dispatcher path).

```python
# ai_team/process_tree.py
ReapOutcome = Literal["already-dead", "terminated", "killed", "stuck",
                      "forbidden", "intervention_required"]

@dataclass(frozen=True)
class ProcIdentity:
    pid: int
    starttime: str      # /proc/<pid>/stat field 22
    pgrp: int
    state: str          # R/S/D/T/t/Z ...

def read_proc_identity(pid: int) -> ProcIdentity | None: ...

def flock_holders(lock_path: Path) -> set[int]: ...   # /proc/<pid>/fd + /proc/locks inode

def reap_tree(
    leader: int,
    *,
    expected_starttime: str | None = None,
    expected_pgid: int | None = None,
    scope: Literal["group", "tree", "process"] = "group",
    grace: float = 5.0,
    kill_grace: float = 2.0,
    dead_leader_ok: bool = False,
    reap_leader: bool = False,
) -> tuple[ReapOutcome, str]: ...
```

Semantics:

1. **Attribution first, signal second.** Read `/proc/<leader>/stat`; if `expected_starttime` is set and differs → `intervention_required` ("PID reuse or wrong owner"), **no signal**. If `expected_pgid` is set and the live `pgrp` differs → `intervention_required` ("foreign group"). Refuse `pgid <= 1`, our own pgid (group scope), and our own PID. For `scope="process"` (non-child lease holder) signal only that PID and never its group, because its group may be shared with unrelated processes.
2. **`scope="group"`** — for supervisor-recorded groups and any group the current process created: enumerate live members (`/proc/*/stat` pgrp, skip zombies), `SIGCONT` any `T/t` member (a stopped target will not run a TERM handler), `killpg(TERM)`, wait ≤ `grace`, `killpg(KILL)`, wait ≤ `kill_grace`; survivors → `stuck` (caller maps to `intervention_required`). If the leader is gone but `dead_leader_ok` and the recorded pgid has live members, reap the group: a pgid is not reused until its last member exits, so every live member with that pgid belongs to the original group (the sound argument for #158 after SIGKILL of the dispatcher).
3. **`scope="tree"`** — for the dispatcher's own runner (which must not be killed, and should not get a new session): collect descendants iteratively via `/proc/<pid>/stat` ppid (leader excluded), TERM them, re-scan once for descendants spawned during the grace window, then KILL the remainder. Never signals the dispatcher or a non-descendant. Residual race: a grandchild reparented to init between the scan and the signal can escape; mitigate by killing the direct child (orchestrator) first and re-scanning, and by the orchestrator's existing recovery path. (Alternative: `start_new_session` for the runner plus a runner-pgid record the supervisor reads on crash — rejected as the primary because it creates durable runner state and can orphan the runner outside the supervisor's recorded group, weakening #158 unless the supervisor learns the new pgid.)
4. **`scope="process"`** — for #166: single PID, identity + lock attribution verified by the caller (see 6). Never group-signal.
5. **Escalation is bounded and deterministic:** TERM → `grace` (default 5s; 10s for orchestrator work if the caller wants cleanup time) → KILL → `kill_grace` (2s) → `stuck`. Total worst case ≈ 7–17s; the dispatcher's runner wait loop is synchronous and already blocks up to 10+5s today (`dispatcher.py:573-577`), so this does not add a new class of stall. Always `waitpid`/`Popen.wait` the leader afterwards to avoid a zombie masking the group (`supervisor.py:256-261` precedent).
6. **Lease/lock release exactly once.** The helper itself does not delete leases; it returns an outcome and the caller releases through a compare-and-delete:

```python
def release_lease_if_unchanged(root, task_id, *, pid, starttime, acquired_at) -> bool
```
   in `leases.py`, under `_mutations_lock`, unlinking only if the record still equals `pid+starttime+acquired_at`; otherwise leave it and return `False` (→ `intervention_required`). Rule: release only when the outcome is `terminated/killed/already-dead` **and** the lease record still matches the killed owner; never release on `forbidden/intervention_required/stuck`. `release_lease`/`refresh_lease` should gain an `identity` parameter and compare it (`leases.py:150-151,164-165` currently compare PID only) — the same PID-reuse gap that makes PID-only release unsafe.
7. **Fail closed.** Any unreadable `/proc` identity, ambiguous holder set (lease owner ≠ flock holder, multiple holders, lock held by a foreign PID), or `stuck` → `intervention_required` + a notification; never "best effort" kill. This is stricter than `process_matches` (which accepts `identity=None` as alive, `supervision.py:245-251`) by design.

Call sites (smallest set):

- **#159** `dispatcher._default_runner`: record `starttime`/`pgid` at Popen (or use `proc.pid` as its own group if a session is used), and on timeout/stop call `reap_tree(child.pid, expected_starttime=…, scope="tree", grace=…, reap_leader=True)` before returning 124/130; `_execute`'s `finally` releases the lease identity-checked.
- **#158** `supervisor._supervise` crash branch (`:365-366`): before `forget`/`_record_crash`, if `launcher._groups` has a pgid for the dead pid, call `reap_tree(pid, expected_starttime=record.identity, expected_pgid=pgid, dead_leader_ok=True, scope="group")`; then forget/crash/restart as today. `_handle_hung` can stay (it already terminates the group) or be routed through the same helper for one code path.
- **#166** dispatcher lease/lock reaper (new small step in `_handle_active_stage` or a `_reap_hung_holder`): when busy and the lease heartbeat is older than `LEASE_TTL_SECONDS` (300) with the holder `T/t` or otherwise stalled, verify `flock_holders(task_lock) == {lease.pid}` and the lease identity, then `reap_tree(pid, expected_starttime=lease.identity, scope="process", grace=…, kill_grace=…)`, then `release_lease_if_unchanged` with the observed record; otherwise `intervention_required`. If the holder is a descendant of the dispatcher, prefer `scope="tree"` with the dispatcher as root.

Ownership gaps (confirmed): `OWNERSHIP.md` has rows for `ai_team/dispatcher.py` → ARENA-1 (lines 10, 134) and its tests (12, 136), but **no rows** for `supervisor.py`, `leases.py`, `worktree_lifecycle.py`, or `tests/test_supervisor_hung_orphan.py` (the 08:20 audit's F-05 gap is still open). A new `ai_team/process_tree.py` also has no row; `coordination/validate.py` requires a declared owner (or a dated `ownership_exceptions` entry) for PR paths, so the helper needs a GPT-1-recorded row before its PR.

## 3. Smallest regression matrix

1. **#158 SIGKILL dispatcher:** real dispatcher + real orchestrator + fake `codex` that never returns; SIGKILL the dispatcher; one supervisor tick; assert `crashed`, **zero** lock holders, orchestrator dead, fresh dispatcher not `busy` (mirror `tests/test_supervisor_hung_orphan.py`, replacing SIGSTOP with SIGKILL and asserting the group is empty, not just the leader).
2. **#166 SIGSTOP'd non-child holder:** synthetic holder with lease + task flock, SIGSTOP; drive the reaper past the hang window; assert holder reaped (SIGCONT+TERM/KILL), lease gone exactly once, task executable, and no signal to any other PID.
3. **#159 grandchild writer after return:** dispatcher `child_timeout=1.0`, fake `codex` appending to the isolated worktree; assert after `_execute` returns the writer log is byte-stable for +3s, the worktree has no new writes, the lease is released, and a resume does not fail with "state changed".
4. **Negative attribution:** (a) recorded starttime ≠ current starttime → `intervention_required`, target alive, no signal; (b) recorded pgid ≠ live pgrp → refusal, foreign process alive; (c) `scope="process"` on a shared group never signals the group; (d) own pgid/own PID → `forbidden`; (e) dead leader, empty group → `already-dead`, no signal.
5. **Lease release once / identity:** release twice → second `False`; re-acquire with a new PID between release attempts → the stale release refuses; compare-and-delete leaves a changed record intact; `release_lease(pid=<recycled>)` no longer deletes a live lease (requires the identity parameter).
6. **Escalation:** process that ignores TERM → KILL after grace, group empty within `kill_grace`; SIGKILL during grace → clean `killed`; SIGTERM to the dispatcher during a run → same tree reap, rc 130, no orphan writer, supervisor sees a graceful stop, not a crash loop.

## 4. Files per slice (smallest coherent slices)

| Slice | Touches | Why / owner |
|---|---|---|
| A — helper + unit tests | new `ai_team/process_tree.py`, new `tests/test_process_tree.py`, `coordination/OWNERSHIP.md` row (GPT-1) | no existing source edits; helper must be owned before use |
| B — #159 dispatcher | `ai_team/dispatcher.py` (`_default_runner` record+tree reap, `_terminate_child` delegate, identity-checked lease release), `tests/test_autonomy3_dispatcher.py` | `dispatcher.py` + its tests are ARENA-1 (rows 10, 12, 134, 136); no handoff needed if ARENA-1 executes |
| C — #158 | `ai_team/supervisor.py` (crash branch + optional `DefaultLauncher.reap_recorded_group`), `tests/test_supervisor_hung_orphan.py` | `supervisor.py`/that test are **unowned** → GPT-1 row first (the 08:20 blocker); #150 is merged so this is a follow-up, not a fold |
| D — #166 | `ai_team/leases.py` (`release_lease_if_unchanged`, identity params), dispatcher reaper call site (B or D), `tests/test_leases_*.py` + a hung-holder test | `leases.py` unowned → row; fold D into B if B lands first (prior audit recommendation), else split ORCH-R1a/R1b |

Ordering: A → B → C → D (or B+D together if one owner). Slice A must land before B/C/D because all three import it; C and D both need ownership rows, which is the current blocker, not the design.

## 5. Risks and must-not-change

- **Do not** change `reclaim_stale_leases` to TTL-reclaim live leases: that would permit a second executor on the same task. Live owners stay untouched; only identity-attributed, hang-evidenced holders are signalled.
- **Do not** signal a group/PID from task data or a lease PID without the starttime/group check; no `killpg(-1)`, no `killpg` on a pgid the current process did not create/record.
- **Do not** reuse `process_matches`' `identity=None` laxness for reaping; unreadable identity → `intervention_required`.
- **Do not** touch `TaskStore` CAS (`task_store.py:492-536`), `worktree_lifecycle` (no process/cleanup logic), or auto-discard dirty worktrees; a killed writer may leave dirty state, and the existing reconcile/recovery path decides.
- **Do not** change dispatcher exit codes/backoff/intervention semantics or `_after_run`; only the reaping and identity-checked lease release.
- **Do not** change supervisor backoff/restart budget or the meaning of `crashed`; add a reap before recording it. Do not wire the helper into `service.py` — its deliberate "no auto-kill" policy (`service.py:188-228` per 08:20) is a product decision.
- **Do not** touch #149/`task_control.py`, #171 (`coordination/**`), or the orchestrator (ARENA-2, frozen under D-0004/SKILLS-043).
- **Portability:** `/proc` + `/proc/locks` are Linux-isms; Termux/other POSIX needs a documented fallback or fail-closed `intervention_required`. The helper must be Linux-only unless a `/proc`-free path is designed.
- **Residual risks:** (i) tree-scope reparenting race (documented, mitigated by killing the direct child first); (ii) a hung holder in uninterruptible sleep (D state) won't die from KILL until it returns — report `stuck`/intervention, don't loop; (iii) PID wraparound within a grace window is covered by starttime, but the recorded identity must be captured at spawn, not at timeout; (iv) `stuck` after KILL still leaves the lease — the next startup reclaim handles a dead owner, but a living stuck owner needs human/next-cycle attribution.

**Not verified:** full suite not run (targeted execution-domain files only in the 08:20 audit); the synthetic #158 v3 fixture was discarded after harness modeling errors, so #158 rests on `repro_147` (real orchestrator) plus the helper's dead-leader group test; no live/paid/Telegram path exercised; #171 not re-verified (no GitHub writes during the research; see addendum).

**Addendum — 2026-12-25T09:35Z (post-research intake):** After this research, the planner filed spec #177 and tickets #178 (R1), #179 (R4), #180 (R2/#159), #181 (R3/#158), and #182 (R5/#166) as Blocked/Proposed intake. No source edits, commits/push/PR/merge, claims/locks, or Hub posts resulted; the design above is unchanged.