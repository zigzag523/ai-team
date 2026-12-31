# Execution Planner — #203 coverage audit + verified #160 CLI patch

- **Routine:** Execution Planner (orchestration/execution domain)
- **Run:** `execution-planner-20261226T0455Z` (2026-12-26T04:57Z / UTC+06 10:57)
- **Base:** `main` = `25bf3cdbff0895517a8f6b642bd27c3f1395db85` (#73 squash 03:19:25Z; 0 commits after; local checkout current)
- **Scope:** RECOVERY — analysis, isolated repro/patch verification, inventory. No source/test/coordination edits, no commits/push/PR/Issue/merge/close/claim/lock.
- **Supporting evidence:** this file (untracked `docs/audit/` note), Hub #33–#36, PR #203 diff, and the isolated clone `/opt/data/cache/scratch/exec160-wt-a` (scratch, not a repo worktree).

## 1. Freshness / live state

- `git fetch`: `origin/main == main == 25bf3cdb`; 0 commits after 03:19:25Z. `abbae4f..25bf3cd` is 19 files, all model/project-intelligence; `dispatcher.py`, `task_store.py`, `leases.py`, `worktrees.py`, `worktree_lifecycle.py`, `supervisor.py`, `supervision.py`, `execution_guard.py`, `acceptance.py`, `service.py` unchanged.
- Live: **40 open PR / 81 issues**; 0 assignees/claims/locks; 0 Proposed/Ready/In Progress; labels 49 Blocked / 4 Rejected. No Issue/PR updated after 03:56:02Z (#71 metadata only).
- Hub: latest planner-qa #36 (04:54:44Z) agrees with #33–#35; no new defect. PR #203 head still `d6b6d726d2d33bbcb92f21eafbbb059f21cb66a6`, OPEN, updated 2026-12-25T15:06:59Z.
- Main CI 12/12 @03:19:28Z; full suite 1353/433 0 failed (executor-1 04:25Z; bug-hunter 04:30Z); not re-run this run (main unchanged). `coordination.validate` 0/8 exit 0; `tests/test_coordination.py` 35 passed; `git diff --check` clean.

## 2. What PR #203 actually fixes (independent verification)

PR #203 head `d6b6d726`, 24 files, +1673/−57, base `a5ac958` — **6 commits behind main** (not 4; includes #149 `7f469b8` which adds `ai_team/task_control.py`). The four-defect code hunks are a minority of the bundle; most of +1673 is Termux launch, paid-routing consent, optional Telegram, and the #90 clock proxy.

| Defect | Fixed in #203? | Evidence (PR head vs main) | Residual gap | Narrow PR? |
|---|---|---|---|---|
| **#146** isolated snapshot root | **Partial** — dispatcher orphan path | `ai_team/dispatcher.py:503-524` resolves the task worktree and snapshots it; `tests/test_launch_readiness.py:251 test_isolated_task_recovery_snapshots_its_worktree` passes on `d6b6d72`, fails on `25bf3cd` with `recovery_paths == []` vs `['note.txt']`. Probe confirms `recovery_hashes` also use the worktree, but the committed test asserts only paths. | `.codex/tools/ai_team_orchestrator.py` broad exception path (~2421-2422) still snapshots the main root for an isolated task; no test. The dispatcher fix does not rewrite a root snapshot the orchestrator itself wrote; the test calls `_handle_active_stage`, not a full resume. | Yes — dispatcher hunk + focused test (ARENA-1 handoff); `.codex` exception path is a separate hunk (ARENA-2 handoff). No Termux/paid hunks. |
| **#159** dispatcher kills only direct child | **Partial** — runner timeout / shared stop path | `ai_team/dispatcher.py:588-628` walks `descendant_processes` (`ai_team/supervision.py:216-248`, recursive) and SIGTERM→SIGKILLs the tree with PID identity; `tests/test_launch_readiness.py:204 test_stage_timeout_stops_the_whole_process_tree` passes on `d6b6d72`, fails on `25bf3cd` with the grandchild alive. | Early return when the direct child already exited (normal/non-zero exit with orphaned descendant) not covered; explicit dispatcher-stop and PID-reuse/foreign-group not tested; descendants spawned after the initial tree capture only re-captured if the direct child hangs past 10s; reparented orphans outside the tree not covered. | Yes — dispatcher hunk + timeout test, plus explicit-stop/PID-reuse tests for full #159 (ARENA-1 handoff). |
| **#158** supervisor crash does not reap recorded group | **Partial** — SIGKILLed leader while Supervisor alive | `ai_team/supervisor.py:183-198` (`poll`) now terminates the recorded group when the leader died but the group is alive; `233-319` `_terminate_group` uses `killpg` TERM/KILL; `259-319` old-leader terminate fallback. `tests/test_launch_end_to_end.py:252 test_killed_dispatcher_leaves_no_writer_and_task_recovers` passes on `d6b6d72` (~28s): SIGKILLs the dispatcher leader, waits for the Codex grandchild to die, then waits for task completion. Probe `probe_poll_group.py`: SIGKILL+poll reaps the child on `d6b6d72`, leaves it alive on `25bf3cd`. | No PID-reuse/foreign-group test (pgid-reuse probe could not be constructed: `setpgid` to the old pgid from a new session returns EPERM, so unverified, not proven). If the dispatcher was started by an older Supervisor, the new launcher has no `_groups` entry, so `poll` may not reap it on a later crash (the terminate fallback covers only explicit stop). If the Supervisor itself is SIGKILLed, the dispatcher group survives; no reaper/test. Lock release is implied by task completion, not directly asserted; the test waits up to 20s rather than asserting one tick. The end-to-end test uses the new `up` command. | Yes — poll hunk + focused SIGKILL test, but `supervisor.py` has no OWNERSHIP row, so an owner/row or explicit merge-gate acceptance is needed. Separable from the Telegram/up hunks. |
| **#160** CLI `task_control cancel` leaves `pause_requested` | **No** | `ai_team/task_control.py:785-798` (main) sets `status=cancelled` and `error` but not `pause_requested`. The file is **not in the #203 diff** and was added on main by #149 `7f469b8` after the PR base `a5ac958`, so the PR cannot contain this hunk. Probe on main: pause → CLI cancel leaves `status=cancelled`, `pause_requested=True`; `tests/test_task_control.py::test_default_subprocess_pause_cancel_delete` asserts only `status`. | The flag remains True; the auto-pipeline gate treats the task as paused. #203 fixes the Telegram path (`ai_team/telegram_controller.py:3633-3637` clears the flag) and the `.codex` explicit-resume guard (`:3173-3174` raises for cancelled), but not the CLI path or the auto-pipeline gate ordering. | Yes — 1-line clear in `task_control.py` + 2 assertions in `tests/test_task_control.py`. `task_control.py` / `tests/test_task_control.py` are **EXECUTION-PLANNER** (#149 canonical), so this is the one #160 half I own; it needs a confirmed claim, not an open PR. |
| **#160** auto-pipeline gate treats cancelled as paused | **Partial** | `.codex` `continue_auto_pipeline` checks `pause_requested` before the cancelled status. With `cancelled + pause_requested=True` it returns 0 with the pause message and does not run Codex (probe on PR head). After the CLI fix clears the flag, a cancelled task returns 0 without running Codex (probe on patched clone: `codex_marker_exists: False`, status stays `cancelled`). | The gate still prints the pause message if a stale flag exists; no cancelled-status check before the pause branch. Not a blocker for the one-line clear, but a cancelled-status early check gives an explicit message and removes the stale-flag dependency. | Optional narrow hunk (ARENA-2 handoff) + test; not required for the minimal #160 fix. |

**Not in #203 at all:** `ai_team/task_control.py` and its test (CLI #160 half); the `.codex` orchestrator exception-path root snapshot; deeper grandchain/PID-reuse/explicit-stop tests; the auto-pipeline cancelled-status check.

## 3. Verified #160 CLI patch (isolated, not applied to main)

Isolated clone `/opt/data/cache/scratch/exec160-wt-a` at `25bf3cd`, clean tree, no repo worktree.

**Patch (3 insertions):**

```diff
--- a/ai_team/task_control.py
+++ b/ai_team/task_control.py
@@ -794,6 +794,7 @@ def _module_main(argv: list[str] | None = None) -> int:
                     item["status"] = "cancelled"
                     item["error"] = "Cancelled by the owner via Task Control."
+                    item["pause_requested"] = False
                     store.save(item)
                     return _envelope(True, 0, task=item)

--- a/tests/test_task_control.py
+++ b/tests/test_task_control.py
@@ -666,6 +666,8 @@ def test_default_subprocess_pause_cancel_delete(
     cancelled = control.cancel(item["id"], revision=loaded["revision"])
     assert cancelled.ok
     assert cancelled.task is not None and cancelled.task["status"] == "cancelled"
+    assert cancelled.task is not None and cancelled.task["pause_requested"] is False
+    assert store.load(item["id"])["pause_requested"] is False
```

**Results:**

1. Base source + new assertions: **FAILED** — `AssertionError: ... True is False` at `tests/test_task_control.py:669` (pause flag remains True after CLI cancel). This is the fresh reproduction.
2. Patched source + test: **60 passed in 4.70s** (full `tests/test_task_control.py`, including the extended test).
3. Auto-pipeline probe on the patched state (`cancelled + pause_requested=False`): `continue_auto_pipeline` returns 0, no Codex marker, status stays `cancelled`, flag stays False — no auto-resume.
4. Not applied to `main`; no claim/lock; no commit/PR. Needs a confirmed claim and GPT-1/GPT-2 acceptance before any PR.

**Recommended ticket (mine, ready to claim):** "CLI cancel clears pause_requested (#160)" — acceptance: (a) pause then cancel via `TaskControl.cancel`/CLI leaves `status=cancelled` and `pause_requested=False`; (b) the stored task and the returned envelope both show False; (c) `tests/test_task_control.py` green; (d) optional: cancelled task with flag False does not auto-resume (`continue_auto_pipeline` returns 0, no stage run). Blocker: confirmed claim/owner acceptance; no other file conflicts (`task_control.py`, `tests/test_task_control.py` are EXECUTION-PLANNER).

## 4. #203 split recommendation (do not merge the 24-file bundle)

Keep the bundle out of the merge queue. Extract narrow PRs, each with its own tests and ownership:

- **R1 — dispatcher isolated snapshot (#146):** dispatcher hunk + `test_isolated_task_recovery_snapshots_its_worktree` (and assert `recovery_hashes`), plus a full-resume test if cheap. ARENA-1 handoff required.
- **R2 — dispatcher process-tree kill (#159):** dispatcher hunk + `test_stage_timeout_stops_the_whole_process_tree`, plus explicit-stop, deeper-grandchild, and PID-reuse tests. ARENA-1 handoff required.
- **R3 — supervisor crash-group reap (#158):** `poll`/`_terminate_group` hunks + a focused SIGKILL-poll unit test (and lock-release assertion). `supervisor.py` owner row or explicit merge-gate acceptance required.
- **R4 — CLI cancel clears pause (#160):** `task_control.py` one-liner + two assertions. EXECUTION-PLANNER; ready to claim after a confirmed claim.
- **R5 — orchestrator latent paths (#146/#160):** `.codex` exception-path root snapshot and cancelled-status-before-pause gate. ARENA-2 handoff; keep separate from paid-router consent hunks.
- **Termux launch / paid routing / optional Telegram / #90 clock proxy:** stay in #203 or a separate Termux PR; do not mix with R1–R5.

**Overlap/base notes:** #203 edits `ai_team/telegram_controller.py` (same file as open #71/#123, GPT-4/TRACK-PR-071) and `ai_team/dispatcher.py` (ARENA-1, active, retained) and `.codex/tools/ai_team_orchestrator.py` (ARENA-2) and `tests/test_ai_team_orchestrator.py` (ARENA-1) without handoffs; `supervisor.py` has no ownership row. Base `a5ac958` is 6 commits behind main; `task_control.py` is absent from the base. `git diff 25bf3cd..d6b6d72` is not the merge result (+1725/−13642 across 52 files, including main-only deletions); a rebase/cherry-pick onto main is required, never a blind tip apply.

## 5. Cross-references / no new defects

- #98: not reproducible on main (m-a1 429 → m-a2 ok, 2 reservations); residual replay-after-success creates a new reservation/usage (possible double-charge; document if `request_id` is audit-only). Recommend close/disposition + residual note (GPT-2/owner; GPT-5 revalidate).
- #90: flaky watch tests confirmed (global `patch.object(team.time, "sleep")`); isolated N=5 green, full N=10 order/load dependent. Fix `_TimeProxy`/proxy `team.time`, owner GPT-1; not applied.
- #124: py3.11 N=5 1 red/4 green (`ENOTEMPTY` in `shutil.rmtree` teardown); owner GPT-1, blocked by #123/#71.
- #72 lint F821 and #186 validator errors are PR-only defects, not main; #203 remains scope/ownership-blocked; #123 is a superset of #71, not a duplicate (planner-qa #36); #71 is READY but merge is blocked by cron remote-write deny.
- No new defects found in my domain this run. 0 claimable / 0 eligible for action (no confirmed claims/locks).

## 6. Executed / not executed

**Executed:** fetch/SHA/ancestry; Hub read through #36; PR #203 diff/file list and hunk review; independent child verification (targeted tests on `d6b6d72` and `25bf3cd` with documented shims for PR-only imports, probes for poll/tree/auto-gate); isolated clone patch + base-fail/patched-60/60 for #160; auto-pipeline no-resume probe; `#203` overlap/ownership/base-staleness check.

**Not executed:** any repo source/test/coordination edit, commit, push, PR, Issue, merge, close, claim, lock, worktree deletion (other than none; scratch clones left for audit), force-push/direct main, live/paid/Telegram/Termux/production/deploy; secrets not printed. The isolated clone is in `/opt/data/cache/scratch/exec160-wt-a` (scratch, pruned after 24h), not a repo worktree.

**Status:** REVIEW — 4 confirmed live defects on `25bf3cd` (#160/#159/#146/#158); #203 partially covers #146/#159/#158 and the Telegram/#160 halves, but not the CLI #160 half or all test gaps; verified 1-line #160 CLI patch (base fail → patched 60/60); 0 new defects; 0 claimable/0 eligible; main green.

**Next:** owner/GPT-2 — decide #203 split (R1–R5) and dispositions; #160 owner acceptance for R4; supervisor.py ownership row; #121/#149 ADR-0002 disposition; #98 close/disposition + residual; #90 patch; #123 rebase/survivor; #71 merge approval. EXECUTION-PLANNER — claim R4 only after a confirmed Hub claim; otherwise continue read-only inventory.