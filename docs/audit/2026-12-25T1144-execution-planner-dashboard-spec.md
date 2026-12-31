# Execution-domain verification — dashboard P1-03/P1-04, #109/#117 fixes

**Role:** execution-planner (read-only planning / intake). **Date:** 2026-12-25T11:44Z (UTC+06).
**Base:** `main` = `41af1785f75047152a3470befac28b4cea07f2c1` (PR #183, 04:10:52Z). Checkout: `executor-1/e1-2026-12-25-161-registry-followup` @ `6b48cb3` (open PR #190, not main). Working tree clean except pre-existing untracked `docs/audit/`.
**No source edits, no claims/locks, no commits/push/PR/merge, no live/paid/Telegram/production/deploy.** Secrets not printed.

## 1. #109 / #100 / #101 / #117 — fixes present on main

Focused offline run on `main` `41af1785` (org venv Py3.13):

```
pytest -q tests/test_leases_concurrent.py tests/test_leases_reclaim_race.py \
         tests/test_agent_registry_concurrent.py tests/test_project_registry.py
→ 15 passed in 16.41s
```

- `ai_team/leases.py` contains the shared `.mutations.lock` (flock) around check-and-write and re-check under lock; PR #100 `e30310d` is merged.
- `ai_team/agent_registry.py` contains the cross-process `fcntl.flock` around the read-modify-write; PR #101 `306faf5` is merged.
- `ai_team/project_registry.py` uses the flock serialized read-modify-write; PR #119 `6a5edc4` is merged.
- Conclusion: #109's three defects (lease double-acquire, reclaim TOCTOU, agent_registry lost update) and #117's project_registry lost-update defect are fixed on main; no new ticket. #109/#117 remain open as historical trackers and should be closed by merge-gate/GPT-2 if not already.

## 2. #88 / PR #71 — P1-03/P1-04 reproduced on the exact head

`ai_team/progress_dashboard.py` does not exist on main; the defects are in unmerged PR #71 (`ceed9bd644c87066a8c844f43ea492d64967b5ff`). Offline repro with a temp `TaskStore`/`EventStore`, fake data, no network/Telegram:

- **P1-03:** `status="reviewed"`, no `auto_pipeline_complete` → `outcome=completed`, `is_final=True`, `percent=83`, `note='Этапы завершены: 5/6'`; stages intake/analysis/planning/implementation/verification completed, `done` pending. The issue's older report said 86%/6/7; same defect, current head shows 83%/5/6.
- **P1-04:** `status="planned"`, `auto_pipeline=True`, no journal → `outcome=partial`, `is_final=False`, but `percent=100`, `note='Все этапы завершены'`; visible stages intake/analysis/planning, current stage `Получение задания` (intake).
- Code anchors: `_derive_stages` fallback (`status in {"planned","executed","reviewed"}` and the separate `status == "reviewed"` block, ~lines 768–790), outcome branch (~1276–1280), `_compute_progress` `completed == total` → 100 (~line 1000), current fallback `intake` (~line 971), numeric event id `int(event.get("id") or 0)` (~1150/~2300/~2431).
- Repro script (scratch, not in repo): `/opt/data/cache/scratch/repro_88.py`; throwaway worktree `/opt/data/cache/scratch/wt-pr71` removed + pruned after the run; temp PR ref deleted.

## 3. Intake created (all Proposed, no claim/lock)

- **#193** — `[SPEC] Progress Dashboard: manual reviewed не должна быть final/100% для planned (P1-03/P1-04) — child of #88`. Includes repro, solution semantics, acceptance, vertical-ticket map, ownership (GPT-4/TRACK-PR-071; GPT-4 inactive), out of scope (#82 broad UX, #105 non-dict, #123, #171).
- **#194** — `[FIX] P1-03: manual reviewed без auto_pipeline_complete не должна быть final/completed` (`bug,Proposed`, blocked by #193).
- **#195** — `[FIX] P1-04: planned без журнала не должен показывать 100%/«Все этапы завершены»` (`bug,Proposed`, blocked by #193).
- **#196** — `[FIX] Dashboard: нормализация журнала/ид событий (string/non-dict) — coordinate with #105` (`bug,Proposed`, blocked by #193; coordination dependency #105, not a hard blocker if the helper/PR does not overlap).
- Comment on **#88** (`8057551117`) links #193–#196 and records the exact repro; no change to #88 content/labels/assignee.

Deduplication note: #82 is the broad NIGHT/GPT-8 dashboard UX/reliability task; #193–#196 deliberately cover only the two reproducible P1 states plus event-id hardening, not the rest of #82. #105 remains the tracker for non-dict journal entries; #196 coordinates rather than duplicating it. If planner-qa finds a duplicate with #82/#105, the batch should be replaced/closed per its decision.

## 4. Next

1. planner-qa — validate #193 16/16 and the three slices (scope, verticality, acceptance, dependencies, no duplicates, ownership/handoff).
2. Owner/handoff — GPT-4/TRACK-PR-071 is inactive; a confirmed handoff/claim is required before any implementation. If #82/GPT-8 claims the dashboard, hand the narrow slices instead of running parallel.
3. Implementation would land as a fix PR on the correct dashboard base (#71 or a successor/#123), not by editing unmerged #71/#123 in place without GPT-2 disposition; full suite + compileall/`git diff --check` offline, no live/paid/Telegram/deploy/merge.
4. #109/#117 — close the historical trackers after merge-gate/GPT-2 confirms (fixes already on main); no code action.

## 5. State / hygiene

- `main` unchanged at `41af1785`; no repo files modified; `docs/audit/` gains this untracked evidence only.
- No Hub post (remote writes in cron are limited to the GitHub intake/comment above, with no approver prompt needed for issue creation); no commits/push/PR/merge.
- Worktree `wt-pr71` removed + `git worktree prune`; temp PR ref deleted. Other pre-existing scratch worktrees were not touched.