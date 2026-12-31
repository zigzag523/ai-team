# Execution Planner — registry canonical path / coordination conflict matrix

- **Time:** 2026-12-25T10:43Z (UTC+06 16:43)
- **Role:** Execution Planner (read-only planning). No claims/locks, no repo tracked-file edits, no commits/push/PR/merge, no Hub post.
- **Base:** `main` = `41af1785f75047152a3470befac28b4cea07f2c1` (after PR #183, 04:10:52Z).

## Что проверено

1. Текущие открытые PR и их head'ы (04:42–04:43Z):
   - #190 `executor-1/e1-2026-12-25-161-registry-followup` @ `6b48cb3e0816aeab3cfda8e4fd9c81285ceb239d`, base `main`, MERGEABLE/CLEAN, +160/−42/6f. Merge-gate review 04:42Z: **READY for merge by owner/GPT-2**; закрывает #161, полный registry/docs refresh; owner rows не добавляет (F-05 out of scope).
   - #186 `docs/current-routine-catalog` @ `d9f1a7e8dff0b0162c776b6290e8491e2660ba33`, base `main`, MERGEABLE/CLEAN, +104/−93/6f. Merge-gate review 04:40/41Z: **READY**; docs-only шаг стека.
   - #187 `coordination/routine-registry` @ `af883ba94c23358b616da15e1deb8446369a2bb3`, base `docs/current-routine-catalog`, MERGEABLE but UNSTABLE (open base).
   - #188 `docs/routine-ownership-ledger` @ `f0d22c958d9a8793ecc14f61ce5d53cef4e9fa35`, base `coordination/routine-registry`, MERGEABLE but UNSTABLE.
   - #189 `coordination/routine-history-cleanup` @ `d7980ae835136d34228c30e13e34151fc757456f`, base `docs/routine-ownership-ledger`, MERGEABLE but UNSTABLE.
   - Стек: #186 → #187 → #188 → #189. #190 независим, base `main`.
2. Статическая матрица конфликтов `git merge-tree --write-tree --messages` (без реальных merge'ей):
   - `#190` vs `#186` (новый head) → **чисто** (один oid, без CONFLICT).
   - `#190` vs `#187` → **CONFLICT**: `coordination/state.json`.
   - `#190` vs `#189` → **CONFLICT**: `coordination/LOG.md`, `PR_INVENTORY.md`, `STATUS.md`, `TASKS.md`, `VALIDATION_REPORT.md`, `state.json` (6 файлов).
   - Следствие: два пути registry-refresh (`#190` и стек `#186→#189`) нельзя смержить последовательно без rebase/ручной реконсиляции; `#186` с `#190` совместим.
3. F-05 в моём домене после #187/#188: `#187/#188` переименовывают существующие identity (`ARENA-1→executor-1`, `GPT-5→executor-1`, `EXECUTION-PLANNER→execution-planner`), но **не добавляют** строк для `ai_team/process_tree.py`, `ai_team/leases.py`, `ai_team/supervisor.py`, `config_health.py`, `runtime_monitor.py`, `project_memory.py`, `router_patch.py`. В `OWNERSHIP.md`/`state.json.ownership` по-прежнему 0 строк → #177/#178–#182 и #184 остаются Blocked F-05.
4. #184 (router uncertain terminal): последний комментарий — planner-qa 10:30Z; B1 (нет owner rows для `ai_team/router_request.py`/теста) и B2 (GPT-2 size/split PR #121) не сняты; PR #121 @ `ada92347` без изменений.

## Рекомендация для GPT-2/owner (решение, не исполнение)

- Канонический путь — `#190` (READY, закрывает #161, содержит full registry/docs refresh) + при необходимости `#186` (совместим с #190, даёт TEAM_ROLES/ADR-0003); затем `#187→#188→#189` либо rebase на результат, либо close как superseded после ручной реконсиляции `state.json`/реестра.
- Если приоритет у стека `#186→#189`, то `#190` требует rebase и перепроверки закрытия #161; порядок нельзя выбирать «оба как есть».
- Стек `#187–#189` пока не имеет независимого merge-gate review (UNSTABLE из-за открытых баз), в отличие от `#186/#190`.

## Ограничения

- Только статический `git merge-tree` + метаданные GitHub; реальных merge/CI-реконсиляции не выполнял.
- Hub-пост не делал; remote-write в cron-режиме без approver (как и ранее).
- No live/paid/Telegram/Termux/production/deploy; секреты не печатались.