# Execution-planner verification + #158 implementation spec — 2026-12-25T06:06+06

**Role:** Orchestration & Execution Planner (domain: dispatcher/leases/task-store/worktrees/supervisor/supervision/execution-guard/acceptance/service).
**Base:** `main` = `306faf54b41a181bf878b5e6d23962b2292fa5c1` (`fix(agent-registry) #101`), `origin/main` verified before work; local HEAD and `origin/main` both `306faf5`, working tree clean except the pre-existing untracked `docs/audit/`.
**This run is read-only:** no source/tests/coordination edits, no commits/pushes/PRs/merges/claims, no Hub post, no live/paid/Telegram/Termux/production/deploy. The only new artifact is this untracked file (evidence, not in any PR).

---

## 1. State as of this run (no drift from the 05:20Z snapshot)

- `origin/main` = `306faf5`; no new commits since the snapshot. `git status`: clean except `?? docs/audit/`.
- Live open PRs/issues unchanged in count (65/65); no new issue after #169 (2026-12-24T23:55Z) and no new PR head after the 05:20Z snapshot.
- Ready batch heads (live): #102 `083754ad` (+97/−5, 2f, CLEAN); #142 `f735c821` (+446/−0, 2f, CLEAN); #149 `67cd0991` (+1549/−0, 2f, CLEAN, size-excluded >800); #148 `9f994a7` (+976/−0, UNSTABLE 3.11 #124); #151 `f03dce99` (+434/−4, 2f, CLEAN); #155 `6a66412a` (+157/−6, 2f, CLEAN); #156 `a4eb86c0` (+423/−16, 4f, CLEAN); #150 `b36da0c4` (+282/−18, 2f, CLEAN, hang-only).
- Hub #45 last comment: `2026-12-24T23:44Z` (≈05:44+06), body: executor-2 cumulative merge simulation / #149 full suite at exact head, run `05:50Z` (+06). No GPT-1/GPT-2 decision or new claim after that.
- **#161 remains unclaimed since 20:05Z** (~10 h); `coordination/state.json` still last committed `f91a54f` (2026-12-23T17:03Z) / 35 tasks. The key enabler is still not started.
- #158/#159/#160 remain Blocked (ownership/handoffs); #166 Blocked (B1/B2); #162–#165 Blocked/intake. No new actionable item in this domain appeared.

---

## 2. Verification results (new evidence, independent of the audit)

### 2.1 Focused domain suite on clean `main`

`pytest` on: `test_autonomy3_dispatcher.py`, `test_worker_recovery.py`, `test_leases_concurrent.py`, `test_leases_reclaim_race.py`, `test_task_store.py`, `test_worktrees.py`, `test_worktree_lifecycle.py`, `test_runtime_monitor.py` → **135 passed, 19 subtests, 16.08 s, exit 0**.

Plus `test_autonomy3_supervision.py` + `test_autonomy3_supervisor.py` → **48 passed, 1.12 s**.

This is a focused selection, not a full-suite gate. The full suite on main still aborts at ~89 passed with the known #90 `patch.object(time, "sleep")` leak (`KeyboardInterrupt`), so no clean 1089-pass main full run is claimed here; the known #90/#124 flakes remain as recorded.

### 2.2 `execution_guard` — verified: real pre-#102 hole, but latent (unwired) on main

`ai_team/execution_guard.py` on main is the **pre-#102** implementation: `parse_bound_verdict` takes the **last** `VERDICT` line and accepts a **prefix** of the expected digest (`expected.startswith(bound) or bound.startswith(expected)`), while the docstring/contract says "one exact snapshot-bound verdict". PR #102 (`083754ad`) changes this to exactly one binding line + full 64-hex equality (and a second commit requires the expected digest itself to be full 64-hex).

Independent probe on the exact heads (script `/opt/data/cache/scratch/probe_exec_guard.py`, both modules loaded from the two trees):

| Case | main | PR #102 |
|---|---|---|
| contradictory: `CHANGES_REQUIRED` then `APPROVE` | `APPROVE` (wrong) | `None` |
| duplicate identical `APPROVE` x2 | `APPROVE` (wrong) | `None` |
| snapshot bound = first 8 hex of the real digest | `APPROVE` (wrong) | `None` |
| wrong snapshot | `None` | `None` |
| single correct `APPROVE` | `APPROVE` | `APPROVE` |

So #102 is a **real, non-tautological fix** for a genuine parsing hole. **But the module has no callers on main** (`grep -rn execution_guard` finds only the definition, the audit file and caches), and PR #102's second commit documents the intentional unwired status until S3/Quality Gate (#115). Impact today: **latent, not a live defect**; it becomes live only when a caller starts trusting the verdict before #115/#102 lands. #102 remains the vehicle and is still blocked for automated scope-check by F-05 (no `OWNERSHIP.md`/`state.json` row for `execution_guard.py`); that is a governance gap, not a new code defect. On exact head `083754ad` the 8 new tests pass (`8 passed`), confirming the fix is tested.

### 2.3 `supervision.process_matches` with missing identity — resolved as test-pinned design, not a defect

The audit's hardening note ("`process_matches` returns True when `identity` is None") is real code (`supervision.py:245-247`), but it is **pinned by existing tests as intentional best-effort/platform fallback**, not an oversight:

- `tests/test_autonomy3_supervisor.py:390` asserts `process_matches(pid, None)` is **True** for live component PIDs;
- `:272` and `:393` assert **False** only after the process is dead (the hung process was killed / after shutdown).

So changing it to fail-closed would break an explicit design test and could break platforms where `/proc` starttime is unavailable. It is a deliberate trade-off (corrupt/legacy state with `identity: null` is treated as owned), not a reproducible defect under normal writers (all writers set identity; writes are atomic/fsync'd). **No ticket proposed**; if the org wants fail-closed, it must first change that test and document the platform exception — a design decision, not a bug fix.

---

## 3. #158 `SUPERVISOR-CRASH-GROUP` — implementation spec (for the owner/executor once `supervisor.py` is owned)

**Invariant:** when the dispatcher leader dies (SIGKILL/segfault/crash), the supervisor's crash handling must reap the *started process group* with the same TERM→KILL escalation, using a recorded group identity that is safe against PID/PGID reuse, so no descendant keeps the task flock and a fresh dispatcher returns a recoverable status (not `busy`).

**Why the existing #150 approach is insufficient:** #150 reaps the group only in the hang path, where the leader is alive (`process_matches(pid, identity)` or a live handle). On the crash path the leader is reaped/`poll()` forgets the handle, so `terminate()` cannot attribute the recorded pgid and returns `already-dead` while the orchestrator still holds the lock (reproduced on main and on `b36da0c`).

**Design decisions:**

1. **Extend PR #150's branch/owner, do not open a parallel implementation.** Keep the hang path and its SIGSTOP regression; add a crash-reap path that does not require a live handle. The launcher must record, at start, `pgid`, leader PID and leader `/proc/<pid>/stat` starttime (starttime is already used by `pid_identity`).
2. **Safe reaping rule (fail closed).** On crash, enumerate live processes whose `/proc/<pid>/stat` pgrp equals the recorded pgid. Reap the group **only if both**:
   - at least one live member has that pgid; and
   - there is **no** live process with `pid == recorded leader pid` **and** `pgid == recorded pgid` whose starttime differs from the recorded leader starttime.
   
   Rationale: a PGID cannot be reused while any member lives; a new group that reused the ID would necessarily have a leader with `pid == pgid == recorded leader pid` and a new starttime. If such a leader is present, the old group is empty and the live group is not ours → do not signal (`intervention_required`/log, leave the lease). If no live member exists, there is nothing of ours to reap → do not signal (avoid killing a future group that grabs the ID).
   
   Where a cgroup v2 scope is available and delegated, killing the cgroup is the stronger identity mechanism; the `/proc` rule above is the portable fallback and must be the default when cgroup delegation is absent. #158's existing acceptance already covers the outcomes (SIGKILL regression, hang regression, direct cleanup/`intervention_required`, PID-reuse/foreign-group no-signal); this section adds the *mechanism* the implementer should use, not new criteria.
3. **Escalation:** TERM the group → wait a bounded grace → KILL the group. Never signal an unattributed/recycled ID; on ambiguity set `intervention_required`, log the pids/starttimes, leave the lock and let a human/next recovery decide. Do not fall back to `killpg` on a stale mapping just because a handle was forgotten.
4. **Where:** in `Supervisor._supervise` crash step, after reaping the leader and before/after `_record_crash` (record the crash with the reaping outcome), call the launcher's crash-reap with the recorded pgid/starttime; the hang path keeps its current live-leader logic. If the group cannot be attributed, do not restart-loop on the assumption that the lock is free.
5. **Ordering with #147/#150:** this is the same root cause as the hang path; land as a follow-up commit/PR to #150 (same branch/owner) so #147's fix and the crash fix are reviewed together. Do not merge #150 while F-02 is open unless merge-gate/GPT-2 explicitly accepts the crash residual (the repro shows it is the normal crash path, not a narrow race).

**Acceptance (short):**

- SIGKILL the real dispatcher with a real orchestrator + fake `codex` holding the task flock; one supervisor tick → orchestrator gone, lock free, fresh dispatcher returns a recoverable status (not `busy`).
- Same scenario on PR #150 head before the fix → still `busy` (regression must fail pre-fix, pass post-fix).
- SIGSTOP/hang path: existing #147 regression still 2/2; no behavior change for the live-leader case.
- Unit tests with a fake process table: (a) old group with a live member and no reuse → TERM/KILL; (b) PGID reused by a new group (leader `pid == pgid`, new starttime) → **no** signal, `intervention_required`; (c) empty group → no signal; (d) attribution unclear (unreadable starttime/pgrp) → no signal, `intervention_required`.
- No signal to a group when the recorded leader is alive but a different PID reuses the ID (hang path unchanged).

**Edges / blockers:** GPT-1 ownership row for `ai_team/supervisor.py` (+ its test) and the #150 branch/owner; #147 PR review/merge-gate; F-02 reproduction is already available (`/opt/data/cache/scratch/repro_crash_group.py`). Independent of F-01/F-03/F-04. Merge order: this should land with or before #150; otherwise #150 is explicitly partial.

---

## 4. Findings / verdict

- **No new runtime defect** beyond the already-recorded F-01…F-05 (root/worktree snapshot, SIGKILL crash orphan, dispatcher grandchild, cancel/pause, registry/ownership gaps) and the known #90/#124 flakes.
- **New confirmations:** (a) #102 fixes a real but **latent** execution-guard parsing hole (unwired on main); (b) the `process_matches(None)` note is test-pinned design, not a defect; (c) focused domain suite is green on main (135/19 + 48), but the full-suite gate remains blocked by #90.
- **Top actionable item:** #158 (`SUPERVISOR-CRASH-GROUP`) — highest severity crash-path defect in this domain; spec above is ready for its owner. It is blocked only on `supervisor.py` ownership (GPT-1) and the #150 branch/reuse decision.
- **Governance reminder:** #161 is the only Ready item without a vehicle and is still unclaimed (~10 h); without its owner rows/PR records, merge-gate cannot scope-check #147–#151 and #158/#160 cannot claim cleanly.

## 5. Limits

No live/paid/Telegram/Termux/production/deploy; Linux-only repros; no source/test/coordination edits; no Hub post or GitHub write (remote writes require an approver in this cron profile). Full-suite green on main is not claimed (#90). The #158 spec is a design proposal, not implemented or validated code.
