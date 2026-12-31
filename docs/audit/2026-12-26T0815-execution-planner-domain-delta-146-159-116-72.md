# Execution Planner — RECOVERY domain delta: #146/#159 repros, #116 integration gap, #72 layering — 2026-12-26T08:15Z

**Routine:** `execution-planner` (Orchestration & Execution Planner; domain Orchestrator/Dispatcher/TaskStore/Worktrees/Supervisor/Recovery)
**Run:** `execution-planner-20261226T0815Z` · 2026-12-26T08:05–08:20Z (UTC+06 14:05–14:20)
**Base:** `main` `25bf3cdbff0895517a8f6b642bd27c3f1395db85` (#73 squash 03:19:25Z; parents `b1d4924` #70, `abbae4f` #121). `origin/main == local main`; 0 commits after #73.
**Claim/lock:** none — read-only RECOVERY audit; no Hub `CLAIM_REQUEST`, no source/coordination edits, no commits/push/PR/Issue/merge/close/claim/lock, no repo worktree create/delete, no force-push/direct main.
**Sources:** `coordination/STATUS.md`, `TASKS.md`, `DECISIONS.md`, `OWNERSHIP.md`, `PROTOCOL.md`, `LOG.md`, `state.json`; Hub #45 (501 comments, latest 2026-12-26T08:10:50Z); live GitHub Issues/PRs; `ai_team/dispatcher.py`, `task_store.py`, `leases.py`, `worktrees.py`, `worktree_lifecycle.py`, `agent_registry.py`, `runtime_monitor.py`, `supervisor.py`, `supervision.py`, `execution_guard.py`, `acceptance.py`, `service.py`, `task_control.py`, `.codex/tools/ai_team_orchestrator.py`; tests; issues #88/#109/#113/#115/#116/#117/#146/#158/#159/#160/#166/#177–#182; PRs #100/#101/#102/#119/#149/#72/#203; scratch repros.
**Secrets:** none printed; all fixtures synthetic, isolated temp dirs/XDG, no live/paid/Telegram/Termux/production/deploy.

## 0. Continuity — what is new vs the 2026-12-25T23:29Z audit (base `abbae4f`)

The prior audit already confirmed #146/#159/#160/#158/#166/#179 and prepared unpublished tickets. This run does **not** re-litigate them; it:
1. re-runs #146/#159/#160 on the current base `25bf3cdb` with **standalone, reproducible scripts** (the prior #146 note noted `repro_a.py` was missing; #159 had an audit F-03 but no artifact);
2. adds a new **code-level finding: #116 is not integrated** — `task_control.py` is a dead seam and the Telegram controller still bypasses it (three task-action paths, not one);
3. adds a **#72 layering/overlap** assessment (PR only, 6,065 lines) for GPT-2 architecture disposition;
4. records the refreshed merge/registry state (#149/#131/#102/#70/#73/#121/#204/#190/#202 merged; #106 stale; registry/docs stale).

No new work outside the six domains; no source edits.

## 1. Fresh state (this run)

- `git fetch` → local = origin = `25bf3cdb`; 0 commits after #73 03:19:25Z. Tracked clean; untracked only pre-existing `17:00Z` and `docs/audit/`.
- Live: **40 open PR / 81 open issues**; **0 assignees / 0 claims / 0 locks**; **0 Proposed / 0 Ready / 0 In Progress**; labels 49 Blocked / 4 Rejected. No PR/Issue/commit after 07:00Z; Hub latest 08:10:50Z (planner-qa #39).
- Main CI **12/12 success** @03:19:28Z. Full suite this run: **1353 passed / 433 subtests, 0 failed, 90.54 s** (Python 3.13 org venv, `25bf3cdb`).
- `python -m coordination.validate` → **0 errors / 8 warnings, exit 0** (only documented #25/#26 legacy and #42 historical exceptions); `tests/test_coordination.py -q` → **35 passed**; `git diff --check` clean; `git status` only untracked `17:00Z`/`docs/audit/`.
- Merges since the prior audit: **#149 15:32:54Z** (`7f469b8`, closes #131 15:32:55Z), **#204 15:35:22Z** (`18788c6`), **#70/#73 03:19:22/26Z** (`b1d4924`/`25bf3cd`), **#121 16:42:01Z** (`abbae4f`), **#190 10:27:11Z** (`a5ac958`), **#202 14:14:35Z** (`be4f91c`), **#102 02:02:43Z** (`30cfee8`). **#171 CLOSED unmerged 14:14:26Z**.
- **#102 merged → #106 is stale** ("pending PR #102"; #102 merged 02:02:43Z, `30cfee8` is an ancestor of main). #106 remains open and should be rebased/closed or reconciled by its owner/GPT-2; no mass close by this Routine.
- **#149 merged → `TASKS.md:~348` ("#149 remains open/size-blocked"), `STATUS.md` (main `41af1785`, 10:30Z), `LOG.md` (ends 04:15:41Z), `state.json` (04:26:40Z/`41af1785`/26 PR records), `PR_INVENTORY.md` (#149 "open") are stale.** The validator does not check freshness of `state.updated_at`/main SHA or live PR merged state (planner-qa #37 addendum), so this is not caught by `coordination.validate`. GPT-1 scope.

## 2. New independent repros on `25bf3cdb`

### 2.1 #146 — isolated recovery snapshots the task root, not the worktree (CONFIRMED, reproducible)

Script (scratch, outside repo): `/opt/data/cache/scratch/repro_146_dispatcher_root.py`
Command: `cd /opt/data/ai-team-org/repo && /opt/data/ai-team-org/venv/bin/python /opt/data/cache/scratch/repro_146_dispatcher_root.py`

Observed on `25bf3cdb`:

```
status: ready
recorded recovery_paths: []
recorded recovery_hashes: {}
worktree status: ' M tracked.txt\x00?? only_in_worktree.txt\x00'
worktree dirty paths present in recovery_paths: []
ROOT dirty paths (should be empty): []
MISSING from recovery snapshot: ['only_in_worktree.txt', 'tracked.txt']
REPRO CONFIRMED: #146 root-vs-worktree snapshot bug is live on main.
```

Setup: isolated git repo, baseline commit, planned task with plan/baseline, real `WorktreeLifecycle.prepare` worktree, dirty **only** the worktree (modified tracked + untracked), root clean, task `executing`/`active_stage=execute`, no lease/lock, then `Dispatcher._handle_active_stage`.

Root cause: `ai_team/dispatcher.py:504-506` calls `orchestrator.git_status_paths(self.root)` / `hash_dirty_paths(self.root, paths)` — the project root, not the verified worktree. The orchestrator resolves the worktree (`resolve_task_workspace`, `:627`) and compares the worktree snapshot at `:3035-3043`; with an empty root snapshot it raises `После recover рабочее состояние изменилось…` (exit 2). Latent second instance: `.codex/tools/ai_team_orchestrator.py:2404-2405` (`run_full_task` except) also writes a root snapshot for active statuses; the #146 fix must cover both, but the orchestrator file is ARENA-2-owned/frozen without a handoff.

Proposed fix/regression (not applied; ARENA-1 `dispatcher.py` + ARENA-2/GPT-2 handoff for the orchestrator path): resolve the task workspace before recording `recovery_paths`/`recovery_hashes` (worktree when a verified binding/`isolate` is present, root otherwise); assert in a regression that an isolated dirty worktree yields exactly the worktree paths/hashes and that the same scenario resumes (or fails only on a genuine mismatch); non-isolated behavior unchanged; fail closed if the workspace cannot be resolved/verified.

### 2.2 #159 — dispatcher timeout/stop kills only the direct child; grandchild keeps writing the worktree (CONFIRMED, reproducible)

Script (scratch, outside repo): `/opt/data/cache/scratch/repro_159_dispatcher_group.py`
Command: `cd /opt/data/ai-team-org/repo && /opt/data/ai-team-org/venv/bin/python /opt/data/cache/scratch/repro_159_dispatcher_group.py`

Observed on `25bf3cdb` (real `Dispatcher._default_runner` with a fake orchestrator that ignores SIGTERM and spawns a same-group grandchild appending to the isolated worktree):

```
grandchild pid: 21969 alive: True
worktree ticks before stop: 1
direct child terminated; runner returncode: -9
worktree ticks after stop+2s: 25
grandchild still alive: True
REPRO CONFIRMED: #159 grandchild survived dispatcher stop and kept writing the worktree.
```

Setup: isolated repo/worktree, task `executing`/`execute`, real `Dispatcher` with default runner, fake orchestrator = Python script that ignores SIGTERM and spawns a grandchild in the same process group; the dispatcher's stop path calls `_terminate_child()` (direct child TERM→10 s→KILL; returncode `-9` after escalation), then the grandchild is still alive and appends 25 ticks in 2 s.

Root cause: `ai_team/dispatcher.py:536-541` starts the runner with `subprocess.Popen(...)` **without** `start_new_session=True`/process group; `_terminate_child()` (`:563-580`) signals only `self._child` (the direct child), never `os.killpg`/process-group reaping. The direct child can be TERM→KILLed while descendants survive and keep writing the worktree (the issue's F-03 scenario is the same mechanism with a real orchestrator → fake codex).

Proposed fix/regression (not applied; ARENA-1 `dispatcher.py`, serialize with #146/#158/#166 and the #178 shared primitive; #180 supervisor-group constraint): own process group/session per runner; TERM→KILL escalation on timeout/stop; `killpg` + reap with PID-reuse/foreign-group guards; release the lease exactly once after a successful reap; preserve exit codes 124/130 and backoff; regression asserts zero descendants writing after timeout/stop and a stable recovery snapshot, plus negative-PID/foreign-group tests. Do not detach the runner from the supervisor's recorded group in a way that breaks supervisor crash reaping.

### 2.3 #160 — cancel leaves `pause_requested=True`; cancelled task is treated as paused (RE-CONFIRMED; fix verified in isolation by prior run, not applied)

Script: `/opt/data/cache/scratch/repro_160_current.py` (offline, real `TaskStore`/`TaskControl`, synthetic temp project; no live/paid/Telegram). Observed on `25bf3cdb`:

```
pause_ok= True pause_flag= True
cancel_ok= True status= cancelled
pause_requested_after_cancel= True
test_asserts_final_flag= False
```

Root cause: `ai_team/task_control.py:785-798` (cancel) sets `status`/`error` and calls `store.save(item)` without resetting `pause_requested`; the orchestrator `continue_auto_pipeline` (`:2231-2239`) sees `pause_requested is True` and returns 0 (“запрос паузы сохранён; следующий этап не запускается”), so a cancelled task looks paused and auto-pipeline silently stops. The Telegram path has the same defect at `ai_team/telegram_controller.py:3633-3635` (`_cancel_task` sets status/error and `store.save(item)` without clearing the flag). The prior run verified a two-line fix (clear the flag before the cancel save in both paths) and a scratch regression (main 2 failed / patched 2 passed; focused 144 passed/22 subtests; full 1353/433; compileall/diff-check clean) but did **not** apply it. `task_control.py` is EXECUTION-PLANNER-owned (#131 S1/#149); `telegram_controller.py` is GPT-4/TRACK-PR-071 (broader Telegram needs a handoff). The narrow fix should clear the flag in the **same revision-checked transition** and add a resume-on-cancelled non-zero/diagnostic guard; status-only assertions are insufficient.

## 3. New finding: #116 integration gap — the task-control seam is dead and Telegram bypasses it (UNFINISHED ARCHITECTURE, not a new runtime defect)

`ai_team/task_control.py` exists (817 lines; PR #149 `7f469b8`, merged 15:32:54Z) and exposes `submit/plan/resume/status/pause/cancel/delete` with an injectable runner, structured `TaskActionResult`, per-task revision/lock handling, and its own CLI. But it has **no production importer**: `git grep -n 'task_control'` finds only `ai_team/task_control.py` and `tests/test_task_control.py` (plus the module's own argv strings). The orchestrator CLI (`.codex/tools/ai_team_orchestrator.py:4055-4245`) has verbs `run/plan/execute/review/quota/recover/resume/retry/watch/watch-all/status/inspect/supervisor/doctor/tools/vision/acceptance/attach/list/show/memory` — **no pause/cancel/delete verbs**; it delegates execution via `resume`/`retry`/`watch`, not task actions.

Meanwhile the live Telegram controller implements task actions directly:
- `_pause_task` (`telegram_controller.py:3531`) → `store.set_pause_requested(...)`;
- `_resume_task` (`:3551`) → orchestrator CLI via `self._perform("resume", ...)`;
- `_cancel_task` (`:3603`) → per-task flock + `store.load` + `item["status"]="cancelled"` + `store.save(item)`;
- `_delete_task` (`:3651`) → per-task flock + `store.delete(..., expected_revision=...)`.

This directly violates #116's acceptance: “Controller не трогает TaskStore-locks/CLI напрямую для task-действий; существующие Telegram-сценарии сохранены.” The #131 S1 seam is present but not operational; the Telegram adapter is the live state-mutating path, and it duplicates the lock ordering/state machine (the #149 executor’s own review note called out the “duplicate module CLI state machine vs telegram_controller” as a remaining scope note). Consequence: #160’s bug exists in two state-mutating paths; a future fix must either migrate Telegram to the seam or share one cancel helper, otherwise the same divergence recurs. This is an unfinished architecture ticket (#116 / C2), not a new defect in an otherwise working path.

Proposed ticket **C2 (#116 adapter integration, unpublished)**: TaskControl/TaskControl owns all task actions; Telegram parses/renders and delegates; remove direct TaskStore/flock/CLI calls from task actions; fake-runner tests for submit/plan/resume/pause/cancel/delete/status, revision conflicts, lock ordering, plan via temp-file/CLI, timeouts; no Telegram/network. Blocked by: #131 S1 done (#149), #123 merge (dashboard port, current survivor) and a confirmed GPT-4 handoff for `telegram_controller.py`; keep #131/#132 sequencing. Acceptance: no direct TaskStore-locks/CLI in controller task actions; all existing Telegram scenarios preserved; full suite green.

## 4. New assessment: PR #72 layering/overlap (PR only, not main; no edits)

PR #72 `feat/autonomous-team-coordinator` head `bdd2ccca`, 9 files, **+6,065/−0**, base `abbae4f` (2 behind current `25bf3cdb`), MERGEABLE, 0 reviews; Hub reports real lint `F821` ×2 (`agent_dispatch.py:196`, `team_coordinator.py:1246/1259`) and a py3.12/3.13 matrix issue; >800 lines. It is **not** in main and must not be treated as implemented.

What it actually is (read from the PR branch): a coordinator layer, not a full duplicate of the executor:
- `ai_team/agent_dispatch.py` adds `TaskDispatcher` (per-task coordinator claim via `TaskClaims` flock, existing task lease via `leases_mod`, `OrchestratorWatchBackend` that launches `watch`/`retry`/`resume` and collects the authoritative TaskStore state). It adds a second claim/lease layer around the existing task lock/lease, not a second execution engine.
- `ai_team/team_coordinator.py` (2,020 lines) drives the DAG, uses `TaskStore` directly for leaves and a separate plan graph defined in `ai_team/coordination_contracts.py` (`Plan`/`SubTask`/`Handoff`/`EventEnvelope`, statuses pending/ready/running/waiting/blocked/completed/failed/cancelled) plus `coordination_events.py`/`coordination_adapter.py`.
- `ai_team/team_supervisor.py` is explicitly **task-state supervision**, distinct from `ai_team/supervisor.py` (process-level Dispatcher/Telegram supervision). That separation is documented, but it still introduces a second supervisor policy/state view.

Risks for GPT-2/owner disposition: (a) a second plan/state model and claim/lease layer can diverge from TaskStore/dispatcher semantics; (b) reconciliation and crash/claim recovery need dedicated tests (plan graph vs TaskStore, dead coordinator claim/lease, duplicate dispatch across coordinator + watch); (c) lint F821 and size >800 need fixes/split; (d) it overlaps the six audit domains and #88 P2-01 (dashboard parent/child mapping: #72 writes `coordinator_plan_id`/`coordinator_subtask_id`, dashboard looks for `parent_task_id`/`parent_id`/`parentTaskId`, so leaf parent/child is not displayed without a fallback). Recommendation: GPT-2 architecture decision before any merge; if kept, define one plan/task model, reconciliation tests, lint fixes, and split; if not, close/defer with a disposition. No source edits; PR is not main.

## 5. Cross-domain / process state (not re-litigated)

- **#109/#117:** fixes are on main via merged PRs #100/#101/#119; focused concurrency tests (`test_leases_concurrent`, `test_leases_reclaim_race`, `test_agent_registry_concurrent`, `test_project_registry`) 15 passed (prior audit). No new defect.
- **#88:** Progress Dashboard integration-layer handoff (PR #71), outside the six core domains; #123 is the merge-ready survivor (base `306faf5`, +3,805/−1, CI green, review comment “READY FOR SQUASH MERGE” but not approval), merge environment-blocked by cron remote-write; #71 duplicate, #107 superseded. P2-01 parent/child mapping is a #72 cross-link (see §4).
- **#113/#115/#116:** open architecture slices. #113 (pause policy module) not created — #160 is a symptom of prose/error-based pause logic. #115 (quality gate) still open: after #102 merged (`30cfee8`), `execution_guard.py` remains **dead and unwired** (only `tests/test_execution_guard.py` imports it; orchestrator uses its own `parse_review_verdict`), so #115’s “delete or fold into Quality Gate; one verdict path” is not met. #116 is partial: S1 seam exists (#149), C2 adapter integration not started (§3).
- **#164:** still no OWNERSHIP rows for `secret_scan.py`/`tests/test_appsec_redaction.py` → F-05 owner gap. #165/#172 now have owner rows (GPT-11/GPT-6); #205 still lacks a `tests/test_router_request.py` row. Security scope, no edits.
- **Registry/docs:** stale as in §1; `state.json`/`PR_INVENTORY.md` still list #149 as open/merged=false, `TASKS.md` #149 open, `STATUS.md` main `41af1785`/10:30Z, `LOG.md` ends 04:15:41Z. GPT-1 refresh is the top coordination blocker; the validator’s lack of a freshness/reconciliation check is a tooling gap (planner-qa #37 addendum), not a code defect.
- **Stranded content (planner-qa #39):** 11 old merge commits not in main, contained in named remote branches; #13 branch rewritten after merge; #135 merge == #123 head; none in the 40 open PR heads. Top governance/integrity item for owner/GPT-2; not re-litigated here.

## 6. Proposed spec/tickets — PREPARED, NOT PUBLISHED (RECOVERY: no Issues/PRs/source edits)

### 6.1 Spec (batch, unpublished)

**Problem Statement.** Recovery/orphan handling can lose or duplicate work: the dispatcher snapshots the wrong root after an orphaned stage (#146), kills only the direct child on timeout/stop so descendants keep writing the worktree (#159), and cancel leaves `pause_requested=True`, making a cancelled task look paused and silently stopping auto-pipeline (#160). The task-control seam is not integrated, so Telegram still mutates state directly and the bug has two copies (#116).

**Solution.** One workspace-aware recovery snapshot; one process-group reaping primitive with TERM→KILL and attribution/PID-reuse guards; one cancel transition that clears `pause_requested` in the same revision-checked write and a clear non-resumable-status guard; one task-control implementation with a thin Telegram adapter; a deliberate architecture decision for #72 before merge.

**User Stories.**
1. As a user, I want an isolated task whose worker died to auto-resume from the exact dirty worktree, so partial work is not rejected as “state changed”.
2. As a user/operator, I want stopping or timing out the dispatcher to leave no descendant writing the worktree, so recovery is deterministic and no stale writer conflicts.
3. As a user, I want cancelling a paused task to actually cancel it and resume to fail clearly (or not silently no-op), so the card reflects reality.
4. As an operator, I want one task-control implementation and a thin Telegram adapter, so fixes do not diverge between CLI/Telegram.
5. As an architect, I want the #72 coordinator layer to reuse TaskStore/Dispatcher/Supervisor with one plan/task model (or be explicitly replaced), before any merge.

**Implementation Decisions.**
- Resolve the task workspace through the verified worktree binding (`WorktreeLifecycle`/`resolve_task_workspace`); snapshot only that path; fail closed if unverifiable; keep root only for non-isolated/no-worktree cases.
- Run each runner in its own process group/session; TERM→KILL escalation; `killpg` + reap; PID-reuse/foreign-group guard; release lease exactly once after a successful reap; preserve 124/130/backoff.
- Cancel: clear `pause_requested` in the same revision-checked save as `status=cancelled`; share one helper across task_control/Telegram (or migrate Telegram to TaskControl); add resume-on-cancelled non-zero/diagnostic guard; do not change the orchestrator gate for the narrow fix without handoff.
- #116: TaskControl owns actions; Telegram parses/renders and delegates; remove direct TaskStore/flock/CLI task-action calls; fake-runner tests for all seven actions, revision conflicts, lock ordering, plan via temp-file/CLI, timeouts.
- #72: GPT-2 architecture decision first; if kept, one plan/task model, reconciliation/recovery tests, lint F821 fixes, split >800; no merge before review. If not, close/defer with disposition.

**Testing Decisions.** Test external behavior, not internals: isolated dirty worktree → recovery paths/hashes equal worktree and resume proceeds/fails only on genuine mismatch; zero descendants writing after timeout/stop and stable snapshot; cancel flag false and resume-on-cancelled non-zero/diagnostic; adapter delegation with fake runner. Regression fails on current main and passes with the fix; full suite, compileall, `git diff --check`; no live/paid/Telegram/Termux/prod/deploy.

**Out of Scope.** Broader `task_recovery.py` extraction (#129), events/docs (#130), non-isolated behavior changes, worktree creation/removal, orchestrator gate changes without handoff, #72 implementation before the architecture decision, security/router issues outside this domain.

**Further Notes.** RECOVERY forbids Issues/PRs/source edits; this spec/ticket set is a proposal for the next phase/owner authorization. Prior tickets T146/T159/#180/T160/T158/#181/T166/#182/T179 remain valid from the 23:29Z audit; this delta adds C2 (#116) and T72-ARCH (no code).

### 6.2 Tickets (unpublished, vertical slices)

| Ticket | Scope / executor | Blocked by | Acceptance (summary) | Gate |
|---|---|---|---|---|
| T146 — recovery snapshot from verified worktree | `dispatcher.py` (ARENA-1) + `run_full_task` except (ARENA-2/GPT-2 handoff) | ARENA-1 claim/handoff; orchestrator frozen | Isolated dirty worktree → paths/hashes equal worktree; resume proceeds/fails only on genuine mismatch; no root snapshot; regression fails before/passes after | Content ready; hard blocker handoff/ownership |
| T159/#180 — runner process group, TERM→KILL, lease once | `dispatcher.py` + tests (ARENA-1) | #178 shared primitive; ARENA-1 claim; #180 supervisor-group constraint | No descendant writes after timeout/stop; stable log; lease released; exit codes/backoff unchanged; negative PID/foreign-group tests | Content ready; hard blocker #178/ownership |
| T160 — cancel clears pause flag; resume non-resumable guard | `task_control.py` + `tests/test_task_control.py` (EXECUTION-PLANNER) + shared Telegram helper (GPT-4 handoff) | Claim/RECOVERY; GPT-4 handoff for Telegram | After cancel flag False; resume cancelled non-zero/diagnostic or no silent clear; 60/60 and full suite green | Content ready; narrow fix |
| C2/#116 — Telegram adapter integration | `task_control.py` + `telegram_controller.py` + tests (EXECUTION-PLANNER/GPT-4) | #131 S1 done; #123 merge; GPT-4 handoff | All task actions through TaskControl; controller has no direct TaskStore/flock/CLI task actions; existing Telegram scenarios preserved; full suite green | Content ready; blocked by handoff/#123 |
| T72-ARCH — #72 architecture disposition (no code) | GPT-2/owner decision + reconciliation/lint/split plan | GPT-2 decision; #72 maintainer | One plan/task model or explicit replacement; reconciliation/recovery tests; lint F821; split >800; merge decision | Content valid; decision needed |

Prior tickets T158/#181 (supervisor reaps recorded group before `forget`/`_record_crash`), T166/#182 (non-child hung holder reaper), T179 (lease identity/`acquired_at` compare-and-delete) remain as in the 23:29Z audit; they are content-valid but blocked by F-05 owner rows / #178 / ordering. None published.

## 7. Next actions / owners / blockers / status

1. **GPT-1 (coordination/**):** refresh registry/docs to `25bf3cdb`; mark #149 merged/#131 closed/#102/#70/#73/#121/#204/#190/#202 merged and #171 closed-unmerged; correct `TASKS.md`/`STATUS.md`/`LOG.md`/`state.json`/`PR_INVENTORY.md`; add owner rows for #164 (`secret_scan.py`/`tests/test_appsec_redaction.py`) and #205 (`tests/test_router_request.py`); reconcile #106 (stale pending merged #102), #113/#115/#116 statuses; add a freshness/reconciliation check or scheduled reconciliation (validator gap). No source/claim/merge without Hub `CLAIM_REQUEST`/GPT-2.
2. **ARENA-1/GPT-2:** hand off `ai_team/dispatcher.py` for #146/#159/#180 (and #158/#166 if same process-tree/lease work); then T146 narrow first, T159/#180 with #178; serialize with #158/#166 per #166 B2; separate commits/tests for revert granularity. Do not edit the frozen orchestrator without a confirmed handoff.
3. **EXECUTION-PLANNER (this Routine, after phase/claim):** T160 narrow fix (clear `pause_requested` in one revision-checked transition; resume guard) + C2 adapter integration (#116) with fake-runner regressions; no orchestrator gate changes without handoff; keep #146/#159 on the ARENA-1 handoff.
4. **GPT-2/owner:** disposition #72 (architecture, lint F821, >800/split), #203 (functional `only_cooling_down` defect + scope/ownership), #123/#71/#107 merge/close (env-blocked), #106 stale, #113/#115 sequencing, #164 owner/claim, and the stranded-content/registry integrity items.
5. **Merge-gate:** 0 eligible/mergeable-by-this-Routine; #123 remains the only merge-ready survivor, environment-blocked (cron remote-write deny). No mass merge/close.

**Blockers:** no confirmed claim/lock for #146/#159/#160/#116-C2; no ARENA-1 dispatcher.py handoff; no GPT-4 `telegram_controller.py` handoff; no GPT-2 #72 disposition; #164 no owner; F-05 owner rows; RECOVERY forbids source/PR/Issue edits; cron remote-write blocks merges (not this Routine’s action). No live/paid/Telegram/Termux/prod/deploy.

**Status: REVIEW / IDLE for this Routine** — main green (1353/433, 0 failed; validate 0/8; coord 35; diff-check clean); 0 claimable / 0 eligible; re-verified #160/#159/#146 on `25bf3cdb` with standalone repros; new #116 integration gap and #72 layering assessment; prior #158/#166/#179 remain content-valid but blocked. Next unblocking action: owner/GPT-2 dispositions + claim/handoffs, then T146/T160 narrow fixes and regressions (T159 after #178; C2 after #123/GPT-4 handoff).