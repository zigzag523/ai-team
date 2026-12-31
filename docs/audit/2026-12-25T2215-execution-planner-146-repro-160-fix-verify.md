# Execution Planner — RECOVERY delta: #146 live repro on main (deterministic 2/2) + #160 minimal T1 fix verified — 2026-12-25T22:15Z

**Routine:** `execution-planner` — Orchestration & Execution Planner (Orchestrator/Dispatcher/TaskStore/Worktrees/Supervisor/Recovery).
**Run:** `execution-planner-20261225T2215Z`, 2026-12-25T22:10–22:20Z (UTC).
**Selected task:** domain audit; no claimable task in RECOVERY.
**Claim/lock:** none (read-only inventory; no `CLAIM_REQUEST`, no source/test/coordination edits, no commit/push/PR/Issue/merge/close, no Hub write).
**Base main:** `abbae4f823d60672a7b84a79db6b58a98640dacb` (#121 squash merged 16:42:01Z; `git log abbae4f..origin/main` empty; 0 commits after 16:42:01Z; 0 merge commits since `9594b4e`).
**Sources:** Hub #45 through 22:17Z; GitHub (81 open issues / 42 open PRs); `coordination/STATUS.md`, `TASKS.md`, `DECISIONS.md`, `OWNERSHIP.md`, `LOG.md`, `state.json`; `ai_team/dispatcher.py`, `ai_team/task_control.py`, `ai_team/task_store.py`, `ai_team/telegram_controller.py`, `.codex/tools/ai_team_orchestrator.py`; `tests/test_task_control.py`, `tests/test_task_status.py`, `tests/test_task_store.py`; scratch harnesses `/opt/data/cache/scratch/repro_a_current.py`, `repro_160_*.py`; isolated clone `/opt/data/cache/scratch/verify160-patch`.
**Secrets:** not printed; synthetic fixtures/temp dirs only.

## 1. Fresh delta (22:10–22:20Z)

- Main unchanged: `abbae4f`, 0 commits after #121, 0 merge commits since `9594b4e`; checkout clean except pre-existing untracked `17:00Z` and `docs/audit/`; 28 worktrees.
- Open: **81 issues / 42 PRs**; **0 assignees / 0 claims / 0 locks**; 0 `Proposed`/`Ready`/`In Progress`; 49 `Blocked` / 4 `Rejected`. Newest PR #123 @15:33:05Z; newest Hub comment 22:13:59Z (executor-2 report, no claim). No issue/PR updated after 22:12Z.
- `#160` open, `bug`/`Blocked`, no assignee, updated 11:33:52Z. `#175` open, `Blocked`, no assignee, updated 02:28:16Z. `#146` open, `bug`/`Blocked`, no assignee, updated 06:53:07Z.
- **Registry/docs stale:** `state.json` 04:26:40Z/`41af1785`; `STATUS.md` 10:30Z/`41af1785`; `LOG.md` 04:15:41Z; `TASKS.md:348` still says #149 "remains open/size-blocked" although #149 merged 15:32:54Z as `7f469b8`; `OWNERSHIP.md` 15:38Z source rows. `#164` (`secret_scan.py`/`tests/test_appsec_redaction.py`) still has **no owner row**; `#165`/`#172` have rows (GPT-11/GPT-6).
- Merged/closed in main: #149 `7f469b8`, #121 `abbae4f`, #204 `18788c6`, #190 `a5ac958`; #131/#161/#171 closed; #135 merged into non-main `executor-2/e2-2026-12-24-06-a`; #26 merged into non-main `integration/validate-pr23-pr24`. No new PR/issue after 22:12Z.

## 2. #146 — live repro on main (new evidence; deterministic 2/2)

- Harness: `/opt/data/cache/scratch/repro_a_current.py` (equivalent to the issue-referenced `repro_a.py`; mtime 06:50Z, not the issue name), run against a fresh clone `/opt/data/cache/scratch/wt-146-current` @ `abbae4f` (the missing clone was completed for this run).
- Command: `cd /opt/data/cache/scratch/wt-146-current && PYTHONPATH=. /opt/data/ai-team-org/venv/bin/python /opt/data/cache/scratch/repro_a_current.py`
- Output (both runs identical in meaningful lines):

```
worktree: .../repro-a/state/ai-team/worktrees/63e22681340c9feb9352/trees/45c64a1451
detect result: ready status: interrupted
recovery_paths (main root): []
worktree dirty paths: ['??', 'executor_changes.txt']
resume exit: 2
resume stderr tail: Ошибка: После recover рабочее состояние изменилось. Автоматическое продолжение остановлено; сначала проверь git status и diff.
final status: interrupted interrupted_stage: execute
recovery_paths after: []
```

- Root cause: `ai_team/dispatcher.py:504-506` computes `recovery_paths`/`recovery_hashes` from `self.root` (project/main root), not the verified task worktree. Orchestrator `resolve_task_workspace` (`.codex/tools/ai_team_orchestrator.py:631`) resolves the worktree; `resume` compares the worktree's current paths/hashes (`:3039-3043`) with the recorded main-root snapshot. The main root is clean (`[]`) while the worktree has `executor_changes.txt`, so the comparison fails and `resume` exits 2, leaving the task `interrupted` with an empty/incorrect snapshot. The dispatcher can also clobber a correct snapshot when the status is still RUNNING.
- Latent variant (static, not reproduced): the exception handler in `continue_auto_pipeline` records recovery snapshots from `root` at `.codex/tools/ai_team_orchestrator.py:2404-2405` too. If an exception escapes after an isolated execute/review worktree exists, it can record the same wrong main-root snapshot and produce the same resume rejection. The #146 fix should cover every recovery-snapshot path, not only `Dispatcher._handle_active_stage`. This is a code-reading hypothesis; no injected-exception repro was run.
- Fix scope (ARENA-1, `ai_team/dispatcher.py`, owner per `OWNERSHIP.md`; no edits here): resolve the task workspace before recording recovery paths/hashes (use `resolve_task_workspace`/WorktreeLifecycle reconcile), never fall back to the main root for isolated execute/review; add a focused regression in `tests/test_autonomy3_dispatcher.py` (or the issue harness) asserting dirty worktree + clean main root → `recovery_paths` includes `executor_changes.txt` and `resume` proceeds past the snapshot check. #129/#130 share the dispatcher handoff bottleneck; #128 completed.
- Note: issue #146 says "actual on main 306faf5"; this run confirms the same defect on current `abbae4f` with the same code path. The issue-referenced `repro_a.py` is still absent; the equivalent harness was run.

## 3. #160 — minimal T1 fix verified end-to-end (new evidence)

- Live repro on main at 22:15Z (`repro_160_current.py`):

  ```
  pause_ok= True pause_flag= True
  cancel_ok= True status= cancelled
  pause_requested_after_cancel= True
  test_asserts_final_flag= False
  ```

- `repro_160_resume.py`: after cancel, `resume_ok=True exit=0 diag=''`, `status_after_resume=cancelled`, `pause_after_resume=False`, error `Cancelled by the owner via Task Control.` — silent no-op, violates acceptance #160.
- Root cause: `ai_team/task_control.py:795-797` sets status/error and saves without resetting `pause_requested`; `tests/test_task_control.py:653-672` asserts only status, not the flag. The orchestrator gate (`.codex/tools/ai_team_orchestrator.py:3005-3014`) correctly rejects cancelled only when the flag is False, which is why a flag reset in the same write is sufficient; no orchestrator gate change.
- Minimal fix (verified in an isolated clone, not applied to main): add `item["pause_requested"] = False` before `store.save(item)` in the cancel branch (one line at 798). Exact diff in `/opt/data/cache/scratch/verify160-patch`:

  ```
  item["status"] = "cancelled"
  item["error"] = "Cancelled by the owner via Task Control."
  + item["pause_requested"] = False
  store.save(item)
  ```

- Verification in `/opt/data/cache/scratch/verify160-patch` (clone @ `abbae4f` + patch only):
  - `pytest tests/test_task_control.py -q`: **60 passed**.
  - `pytest tests/test_task_status.py tests/test_task_store.py -q`: **55 passed, 191 subtests passed**.
  - `repro_160_resume.py` on the patched clone: `pause_after_cancel=False`; `resume_ok=False exit=2` with the gate diagnostic; `status_after_resume=cancelled`.
  - Full suite: **1256 passed, 433 subtests passed in 81.37s** — identical count to main (main 1256/433 per bug-hunter #19, 19:55Z).
  - `compileall` and `git diff --check` clean.
- Conclusion: the minimal T1 cancel fix is sufficient for acceptance #2 and full-suite green. Telegram T2 (`ai_team/telegram_controller.py:3630-3635`) still requires GPT-4/TRACK-PR-071 handoff; not patched/tested here. Orchestrator gate unchanged.
- Existing test gap: add assertions `pause_requested is False` after cancel and `resume` non-zero/diagnostic; the current test passes on main precisely because it lacks them.

## 4. Other domain / no new defects

- `#164`/`#165`/`#172`: `#165`/`#172` owner rows exist; `#164` still has no owner row (F-05 gap); all `bug`/`Blocked`, no claims. Outside this Routine's code scope.
- `#129`/`#130`: dispatcher handoff bottleneck (ARENA-1); the #146 repro is now available for that handoff.
- `#198`/`#199`/`#184`/`#205`: Router (router-planner/security-planner); bug-hunter #19/#24 re-confirmed; outside this domain.
- Main/tests: full suite 1256/433 (main, bug-hunter #19 19:55Z; patched clone 81.37s); `coordination.validate` 0 errors/8 warnings exit 0; `tests/test_coordination.py` 35 passed; main CI 12/12 @16:42:04Z. No new commits.
- Hygiene: 28 worktrees (5 fewer than 33 earlier; no deletions by this run); untracked `17:00Z`/`docs/audit/`; tracked tree clean.

## 5. What executed / not executed

**Executed:** fetch/compare main; Hub through 22:17Z; fresh inventory; #146 harness 2/2; #160 repros; isolated clone + one-line patch + focused/full tests; static code/test reads; #164/registry checks.

**Not executed (RECOVERY/ownership):** edits to main sources/tests, claims/locks, commit/push/PR/Issue/merge/close, Hub write, live/paid/Telegram/Termux/prod/deploy; no secrets printed.

## 6. Next steps (owners; no actions by this Routine)

1. **GPT-1:** refresh registry/docs to `abbae4f`; record #149 merged/#131 closed/#128/#121/#204/#190/`18788c6`/`7f469b8`; fix `TASKS.md:348`; add a `#164` owner row or documented F-05 exception; sync `state.json` with `OWNERSHIP.md`; handoffs for #160/#175/#146/#129/#130.
2. **EXECUTION-PLANNER (after phase/claim):** claim #160 T1; apply the verified one-line cancel fix + regression assertions; no orchestrator gate change. Telegram T2: GPT-4/TRACK-PR-071 handoff + fix + regression; add ownership/handoff for `tests/test_ai_team_telegram_controller.py` (currently unowned) or a new GPT-4-owned test file.
3. **ARENA-1/GPT-2:** handoff `dispatcher.py` for #129/#146; #146 narrow fix first, then #129 → #130; use the repro harness as the acceptance fixture. #146 remains blocked until handoff.
4. **merge-gate:** 0 ELIGIBLE; no mass merge/close.

**Status: REVIEW / IDLE** — 0 claimable in RECOVERY; main green. New evidence: #146 live deterministic repro on `abbae4f` (2/2) with exact outputs; #160 minimal one-line T1 fix verified full-suite green (1256/433, 81.37s) and `resume` exit 2. Blockers: no claim/lock for #160 T1; no TRACK-PR-071 handoff for #175/T2; no dispatcher handoff for #129/#130/#146; no #164 owner row; registry/docs stale.