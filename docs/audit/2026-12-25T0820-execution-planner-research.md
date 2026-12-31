# Execution-domain research audit — 2026-12-25T08:20Z (main `595f2bb`)

**Role:** execution-domain research (read-only). No claim/merge/commit/push/PR/GitHub post; no live/paid/Telegram/Termux/production calls; no tracked-file edits. Artefact: this untracked `docs/audit/` file. Repro worktree: `/opt/data/cache/scratch/wt1225` @ `595f2bb` (clean). Scratch: `/opt/data/cache/scratch`.

**State checked:** `main` = `595f2bb` (CI #94). Since the 07:10 audit base `306faf5`, execution-relevant commits: `a06b453` (#150, merged, supervisor hang/process-group only), `2aa8b77` (#142, task_status dictionary; prior doc: not imported by orchestrator/controller/task_control), `30cfee8` (#102, execution_guard snapshot), `fe4cb8a` (#104, task_store baseline immutability), `6a5edc4` (#119, project_registry flock), `772d583` (#155), `595f2bb` (#94). No new dispatcher/worktree/lease logic. PR #149 head unchanged at `67cd0991` (worktree `wt149`, 60/60 tests). PR #171 was **not** re-verified (no worktree; no live GitHub allowed — see NOT VERIFIED).

## Summary table

| Issue | Prior status | Re-verify on `595f2bb` | NEW defect? | Readiness | Fold vs follow-up | Ownership / claim prereq | Smallest safe patch |
|---|---|---|---|---|---|---|---|
| **#158** (F-02) supervisor crash leaves orchestrator orphan holding task lock | P1, valid, not fixed by #150 | **Reproduced**: SIGKILL dispatcher → supervisor event `crashed` → orchestrator PID still holds lock → fresh dispatcher `busy/executing` | No | Fix feasible; blocked by ownership (no `supervisor.py` owner row on main) | **Follow-up PR** (#150 merged, so fold impossible; extend same group plumbing/branch) | GPT-1 must assign owner for `ai_team/supervisor.py`; implementer ARENA-1 or new owner; merge-gate review. No overlap with #149/#171 files | Crash-path group reap with PID-reuse/starttime guard + regression test (~40 lines + test) |
| **#159** (F-03) dispatcher timeout/stop reaps only direct child; grandchildren write | P2, valid | **Reproduced with real orchestrator + fake codex**: `_execute` rc=124 @1.01 s; codex writes 7 lines @+1 s and 16 @+3 s after return; writer alive; worktree dirty | No | Fix feasible; owner ARENA-1 (`dispatcher.py`) is standby → confirmed handoff/lock required | **Follow-up PR** (independent of #149/#158; shares dispatcher handoff with #146/RECOVERY-S1b; separate commit/test) | ARENA-1 handoff/lock for `ai_team/dispatcher.py` (no transfer per D-0004) | Runner in own session/group; killpg TERM→KILL on timeout/stop with /proc liveness + foreign-PID guard (~30–40 lines + test) |
| **#160** (F-04) cancel leaves `pause_requested=True`; resume on cancelled silent no-op | P1, valid on main and #149 | **Reproduced on main**: cancelled+`pause_requested=True` → `orchestrator resume` rc 0, flag cleared, status still `cancelled`, no output (silent no-op). #149 `task_control.cancel` same gap; its resume delegates to the same no-op | No | Minimal #149-only fix **verified by simulation**: clearing the flag in the same CAS-checked save makes resume exit 2 with explicit diagnostic | **Fold into open PR #149 before merge** (canonical task-control seam). Do not open a main-only follow-up duplicating the seam. Telegram path = separate GPT-4 follow-up; legacy orchestrator gate = ARENA-2-gated | #149 author/owner for new `ai_team/task_control.py` (unowned; #149 author). Telegram: GPT-4 / TRACK-PR-071 handoff. Orchestrator gate: ARENA-2 claim (SKILLS-TESTER-001 scope only) | `task_control.cancel`: set `pause_requested=False` in the same revision-checked `store.save(item)` (1 line) + regression test. Optional orchestrator guard: reject `cancelled` in `resume_task` (ARENA-2) |
| **#166** (ORCH-R1) hung non-child lease/lock holder not reaped | P1, Blocked (B1/B2) | **Reproduced**: SIGSTOP'd holder with lease+lock → dispatcher `busy` at t0 and t+65 s; lease/lock active; no automatic reaper | No | Still Blocked; do not claim/start parallel PR | Keep blocked. If #159 lands, fold the non-child reaper into #159's shared attribution guard (or split ORCH-R1a/R1b before claim); serial with #158/#159 | B1: ownership rows for `leases.py`/`supervisor.py`/`dispatcher.py` (GPT-1/#161). B2: ordering after #158/#159 | Bounded hang window + shared attribution guard + TERM→KILL only when attributable + lease release exactly once + negative PID-reuse/foreign-group/healthy tests (may split) |

**NEW DEFECTS on current main: none.** All four open issues reproduce exactly as previously documented; #150's merged hang helper passes its test and did not alter the crash path. The four-module/dispatcher audit found no new TOCTOU/lost-update/hung-worker/worktree-integrity defect beyond F-01…F-05 and #166.

## 1. #158 — crash residual re-verified on `595f2bb`

Command (real dispatcher + real orchestrator + fake sleeping `codex`, supervisor tick after SIGKILL):

```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_147_crash_group_ab.py /opt/data/cache/scratch/wt1225
```

Result (abridged):

```
dispatcher pid: 13108
orchestrator lock holder before kill: [13123] busy: True
dispatcher alive after SIGKILL: False
lock holders after SIGKILL (before supervisor tick): [13123]
supervisor events: ['crashed']
lock holders after supervisor crash handling: [13123]
orchestrator alive: True
fresh dispatcher result: busy status: executing
```

Why: `Supervisor._supervise` crash branch calls `launcher.forget(name)` then `_record_crash` and **does not terminate** — `ai_team/supervisor.py:365-366`. By contrast the hang path does: `_handle_hung` → `launcher.terminate(pid, identity)` (`:488-498`), which under #150 kills the recorded process group. `#150` (`a06b453`) diff is limited to `DefaultLauncher` group tracking/`_terminate_group`/`terminate` + its test; it never touches the `_supervise` crash branch. `poll()` keeps the group mapping while descendants live, but no crash-path caller uses it.

Secondary mechanism: the dispatcher leases the task (owner = dispatcher PID) but the orchestrator holds the `task-<id>.lock` flock; `reclaim_stale_leases` (`ai_team/leases.py:188-211`) only reaps dead owners, so the stale lease is reclaimable while the flock still busy-waits the fresh dispatcher (`dispatcher.py:715-722` runs it at startup). Hence `busy`, not lease error.

**Smallest patch sketch (not applied):** add `DefaultLauncher.reap_recorded_group(pid, identity, grace)` that (a) looks up the recorded pgid, (b) rejects if `/proc/<pid>/stat` starttime != recorded identity (PID reuse → return `pid-reuse-skip`, set `intervention_required`), (c) `killpg(TERM)` → grace → `killpg(KILL)` → reap leader, and call it in the `_supervise` crash branch before `_record_crash`/restart. Regression: mirror `tests/test_supervisor_hung_orphan.py` with SIGKILL instead of SIGSTOP; assert lock free + fresh dispatcher `ready`, and that a reused-PID/foreign-group case does not signal.

## 2. #159 — dispatcher timeout/stop reaps only the direct child

Command (real orchestrator, fake `codex` that appends to the isolated worktree and sleeps; `child_timeout=1.0`):

```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_exec_grandchild_1225.py
```

Result:

```
_execute returned code=124 after 1.01s (child_timeout=1.0)
codex writes 1s after dispatcher returned: 7
codex writes 3s after dispatcher returned: 16 -> writer alive after the dispatcher returned
worktree exists: True
worktree dirty: ['??', 'executor_changes.txt']
```

Code: `Dispatcher._default_runner` (`ai_team/dispatcher.py:518-561`) spawns the orchestrator without `start_new_session`; on timeout/stop `_terminate_child` (`:563-580`) signals only `self._child` (orchestrator). The real `codex` grandchild survives and keeps mutating the worktree. #150 does not touch this path (it only reaps supervisor-launched groups via `DefaultLauncher`). Prior doc F-03 also documents the later resume failing "state changed" with no human change; this run re-confirms the survivor/write-after-return half on current main.

**Smallest patch sketch (not applied):** start the runner in its own session/process group (`start_new_session=True`) and on timeout/stop `killpg(TERM)` → grace → `killpg(KILL)` with `/proc` liveness and a foreign-PID/PID-reuse guard (mirror #150), falling back to the single-PID path for non-owned PIDs. Test: reuse `repro_exec_grandchild` asserts no writer after `_execute` returns and a clean resume succeeds.

## 3. #160 — exact cancel/resume transitions and fold feasibility

On `main` there is **no** `ai_team/task_control.py`; it exists only in open PR #149. The canonical orchestrator gate is `resume_task` in `.codex/tools/ai_team_orchestrator.py:3151-3172`:

```
3156  if item.get("pause_requested"):
3157      if item.get("status") in {"planning","executing","reviewing"}:
3158          raise RuntimeError("... не прерывается.")
3161      item = store.set_pause_requested(args.id, False, expected_revision=item["revision"])
3164      result = 0
3165      if item.get("status") in {"interrupted","quota_paused","router_paused"}:
3166          result = _resume_task_unlocked(args)
3167  else:
3168      result = _resume_task_unlocked(args)
```

For `status == "cancelled"` with `pause_requested=True`, it clears the flag, sets `result = 0`, skips `_resume_task_unlocked`, and returns 0 — silent no-op. `telegram_controller._resume_task` (`:3551-3585`) delegates to the same CLI, and `_perform` maps exit 0 to “✅ Готово”, so the Telegram path reports success while the task stays `cancelled`. `telegram_controller._cancel_task` (`:3603-3649`) sets status `cancelled` but never clears `pause_requested`. PR #149's `task_control.cancel` (`wt149/ai_team/task_control.py:785-798`) has the same omission; its `resume` (`:365-395`) just runs `ai_team resume`, so it inherits the no-op. `store.save` does CAS by revision (`ai_team/task_store.py:492-536`), so the cancel cannot lose a concurrent pause via revision — the defect is purely the missing flag clear, not a TOCTOU.

Repro on main (isolated temp git project, `XDG_STATE_HOME` isolated):

```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python probe160_main.py
# BEFORE: cancelled True
# RESUME rc: 0
# AFTER: cancelled pause_requested= False
# STDOUT/STDERR: empty
```

Post-fix simulation (same fixture, but `pause_requested=False`, i.e. after the proposed 1-line cancel fix):

```
/opt/data/ai-team-org/venv/bin/python probe160_postfix.py
# BEFORE: cancelled False
# RESUME rc: 2
# AFTER: cancelled pause_requested= False
# STDERR: Ошибка: Продолжить можно только задачу со статусом interrupted, quota_paused, router_paused или changes_required.
```

This proves the minimal #149-only fix is sufficient for the **task-control CLI** path: cancel clears the flag in the same revision-checked write, and resume then falls through to the explicit rejection (exit 2). It does **not** fix (a) the Telegram cancel path (GPT-4 / TRACK-PR-071) or (b) the orchestrator gate for a *legacy* cancelled+`pause_requested=True` record (ARENA-2, SKILLS-TESTER-001-scoped; needs a confirmed claim). A main-only follow-up that touches neither frozen file cannot fix the full ticket; feasible only as a patch to #149's new module after it merges (no frozen files), which would duplicate the open PR — so fold now.

#149 state: head `67cd0991` unchanged; `wt149` 60/60 `tests/test_task_control.py` pass; diff vs main is only `ai_team/task_control.py` (+817) and `tests/test_task_control.py` (+732) — no telegram/orchestrator edits.

## 4. #166 — hung non-child holder (no new evidence)

Command (synthetic non-child holder holding lease+task lock, SIGSTOP; dispatcher poll at t0 and t+65 s):

```
cd /opt/data/cache/scratch
/opt/data/ai-team-org/venv/bin/python repro_hung_holder_1225.py
```

Result:

```
holder: 14566
lease active: True lock busy: True
holder SIGSTOPped (hung but alive)
t0: dispatcher sees=busy status=executing lease_active=True lock_busy=True
t+65s: dispatcher sees=busy status=executing lease_active=True lock_busy=True
DONE
```

Why unchanged: `reclaim_stale_leases` only removes leases whose owner PID is dead (`leases.py:188-211`); dispatcher startup reclaim (`dispatcher.py:715-722`) is the same rule; the supervisor monitors the dispatcher heartbeat, not task workers; the orchestrator `recover`/`reconcile_task_workers` only claims tasks whose lock is **free** and explicitly never kills a live holder. A live hung holder is therefore not reaped by any automated path on current main. This is the prior QA (04:15) + 07:10 conclusion, reproduced again. Still Blocked by B1 (ownership rows) / B2 (ordering after #158/#159); no new ticket/claim.

## 5. New audit: `worktree_lifecycle.py`, `leases.py`, `service.py`, `acceptance.py`, dispatcher runner lifecycle

- **`worktree_lifecycle.py`** (`:135-194` prepare; `:209-282` reconcile): intent-first (`store.save` creating) → create/inspect/match → clean-tree check → store-equality check; failures leave the intent for `reconcile`, which never auto-resumes/removes/overwrites and only promotes `creating→ready` when baseline/manager/HEAD/identity/clean all agree. No new race found. Code-read only (not reproduced): two concurrent `prepare` calls can both pass the “no worktree yet” check; the loser raises after a possible leftover worktree directory, and `reconcile` resolves the `creating` record — bounded, no data loss, not reproduced. `reconcile` has no revision CAS, but it only rewrites the same worktree record to `ready`/`needs_review`; a concurrent duplicate would produce the same transition (not reproduced).
- **`leases.py`** (`:73-94` mutation lock; `:110-170` acquire/release/refresh; `:188-211` reclaim): check-and-write is serialized by `.mutations.lock`; ownership uses pid+starttime identity; release refuses another live owner. Concurrent tests pass (`test_leases_concurrent.py`, `test_leases_reclaim_race.py`). The only gap is intentional: live/hung owners are never reclaimed → #166, not a new race.
- **`dispatcher.py` runner lifecycle** (`:480-514` active-stage check, `:518-606` runner/lease, `:608-631` bookkeeping, `:635-731` scan/run): instance lock serializes dispatchers; lease owner is the dispatcher while the task lock is held by the orchestrator child; `FileLock` is non-blocking (`.codex/tools/ai_team_orchestrator.py:435-500`), so a manual resume blocks on the task lock rather than double-executing. The lease/task-lock split explains #158 (stale dispatcher lease reclaimable, orchestrator flock still held) but is not itself a new defect. Timeout/stop direct-child-only reaping is #159.
- **`service.py`** (`:188-228` stop): requests stop and waits; deliberately **no auto-kill** (“автоубийство не выполняется”), so a hung component survives `service stop` and the command returns 1. Operational behavior, not a new concurrency defect; note it means the service manager is not a backstop for #166-style hung holders.
- **`acceptance.py`** (`:236-320` checks; `:635-692` report): static/read-only checks (TaskStore readable, worker registry readable, dispatcher scripts/heartbeat); no lease/lock mutation semantics and no reaper. `check_workers` points to `scripts/ai-team recover`, which only recovers lock-free tasks — not a hung-holder reaper. No new defect.

Baseline tests on `wt1225` @ `595f2bb` (offline, venv):

```
pytest tests/test_supervisor_hung_orphan.py tests/test_worktree_lifecycle.py \
       tests/test_leases_concurrent.py tests/test_leases_reclaim_race.py \
       tests/test_acceptance.py tests/test_ai_team_service.py -q
# 44 passed, 5 subtests passed
pytest tests/test_task_store.py tests/test_worktrees.py tests/test_execution_guard.py -q
# 53 passed
cd wt149 && pytest tests/test_task_control.py -q
# 60 passed
```

#150's hang regression (`test_supervisor_hung_orphan.py`, 2 tests) passes on merged main, confirming the hang fix is live and its test is not stale.

## 6. Recommendations (fold vs follow-up, prerequisites, smallest patch)

1. **#158 — follow-up PR (not foldable).** #150 is merged, so there is no open PR to fold into; a follow-up on `main` extending the same group-reaping code is the smallest coherent change (same author/branch style as #150). Prereqs: GPT-1 owner row/claim for `ai_team/supervisor.py` (F-05 gap; no row on main), implementer ARENA-1 or newly assigned owner, merge-gate review. No file overlap with #149 (`task_control.py`) or #171 (`coordination/**`), so it can run after ownership is assigned; do not merge while #150 is the only supervisor fix unless the crash residual is explicitly accepted (prior doc advises against).
2. **#160 — fold into open PR #149 before merge.** One line in `task_control.cancel` (`pause_requested=False` in the same revision-checked save) + a regression test for cancel→resume (exit 2 / explicit diagnostic). This fixes the canonical task-control CLI path and is verified by the post-fix simulation. Telegram path: separate GPT-4/TRACK-PR-071 follow-up. Legacy orchestrator gate: only with an ARENA-2 claim; otherwise document that legacy `cancelled+pause_requested` remains a silent no-op and that new cancels are clean. A main-only follow-up without frozen/handoff files is **not** feasible for the full ticket; do not open a duplicate-seam PR. If #149 is rejected/closed, re-plan: new module (duplicate seam) or handoffs — not recommended.
3. **#159 — follow-up PR**, independent of #149/#158 but sharing the `dispatcher.py` handoff with #146/RECOVERY-S1b; keep separate commit/test for revert granularity. Prereq: confirmed ARENA-1 handoff/lock (`dispatcher.py` owner row ARENA-1, no transfer per D-0004).
4. **#166 — keep Blocked; do not claim/parallel.** If #159 lands, fold the non-child reaper into #159's shared attribution guard (or split ORCH-R1a/R1b before claim) because both need the same PID/attribution helper; serialize with #158/#159. Prereqs: B1 ownership rows (GPT-1/#161) and B2 ordering; acceptance from the 04:15 QA still stands.

**No new defect ticket recommended.** The execution-domain backlog remains #158 (P1), #159 (P2), #160 (P1), #166 (P1, blocked).

## 7. NOT VERIFIED / limitations

- Full suite on `595f2bb` not run (targeted execution-domain files only: 97 passed across two runs); no claim of overall suite green.
- PR #171 current head/CI/ownership rows not re-verified (no worktree; live GitHub/Hub calls prohibited). Prior 07:10 doc records `89357bc7`; the task brief records `077ac69` — discrepancy unresolved offline.
- Telegram path not exercised end-to-end (no live Telegram; code-read of `_cancel_task`/`_resume_task`/`_perform` only).
- Concurrent `worktree_lifecycle.prepare` double-create and concurrent `reconcile` last-write behavior not reproduced (code-read only; bounded, no data loss observed).
- #166 repro uses a synthetic non-child holder; no real 6 h dispatcher-timeout or supervisor-hang cycle was waited out.
- Legacy `cancelled+pause_requested=True` under the proposed #149 fix was not patched in-tree (simulation only, via a fixture with the flag already false).

## Repro index

| # | Command | Expected/observed |
|---|---|---|
| 1 | `python repro_147_crash_group_ab.py /opt/data/cache/scratch/wt1225` | `crashed` → holder alive → fresh `busy/executing` (#158) |
| 2 | `python repro_exec_grandchild_1225.py` | rc=124 @1.01 s; writes 7→16 after return; dirty worktree (#159) |
| 3 | `python probe160_main.py` | resume rc 0, cancelled/True→False, no output (#160) |
| 4 | `python probe160_postfix.py` | resume rc 2 + explicit Russian diagnostic (post-fix simulation) |
| 5 | `python repro_hung_holder_1225.py` | busy at t0 and t+65 s, lease/lock active (#166) |
| 6 | targeted pytest on `wt1225` / `wt149` | 44+5 subtests, 53, 60 passed respectively |

## 8. Planning decision — execution-planner run 2026-12-25T0820Z

- No new defects; the execution backlog remains #158/#159/#160/#166.
- Merge queue: #171 open (head 077ac69, CLEAN, CI 3.11–3.13 green, +3307/−735 / 11 files → ADR-0002 size disposition/split required); #170 merged c59d7d5; #142/#150 merged (2aa8b77 / a06b453); #149 open (head 67cd0991, CLEAN, +1507 / 2 files: source +811, tests +696 → size disposition/split required); #148 open duplicate (+976 / 2, UNSTABLE) → close as superseded after #149 arbitration.
- #160: fold T1 into canonical #149 only if GPT-2 accepts the size; otherwise a small follow-up after #149 merge. T1=#174, T2=#175, spec=#176 (all Proposed, no claim). #174 is blocked by GPT-2 #148/#149 arbitration + size disposition and a GPT-1 owner row for `task_control.py`; #175 is blocked by the TRACK-PR-071 / GPT-4 handoff.
- #158: follow-up PR after the #171 owner row/claim; extend #150's group plumbing with a PID-reuse-guarded crash-path reap + SIGKILL regression.
- #159: follow-up PR after an ARENA-1 handoff for `dispatcher.py`; separate commit/test.
- #166: keep Blocked; fold the non-child reaper into #159's shared attribution guard if it lands, otherwise split ORCH-R1a/R1b before claim.
- No claims/merges/source edits. #174/#175/#176 were created as Proposed; sub-issue linking/comment POST is blocked by the cron approval policy, so parentage is recorded in the ticket bodies.