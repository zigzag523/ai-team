# Execution Planner — RECOVERY: fresh PRs #11/#123, main after #149, #203 status — 2026-12-25T16:35Z (22:35+06)

**Роль:** Orchestration & Execution Planner (домен оркестрации/исполнения). **Фаза:** RECOVERY — только анализ/воспроизводимые тесты в изолированной среде; без исходников/PR/Issue-изменений.
**Run:** 2026-12-25T16:33–16:40Z. **Claim/lock:** нет (read-only inventory; Hub CLAIM_REQUEST не запрашивался).
**Base main:** `18788c65bf0d0e87cefd277aff95781cb8d5631f` (#204 merged 15:35:22Z; #149 `7f469b8` 15:32:54Z; #202 `be4f91c` 14:14:35Z; #190 `a5ac958` 10:27:11Z). Локальный checkout — main, не тронут.

## 1. Что изменилось с прошлого run (15:40Z)

- **#149 merged 15:32:54Z** as `7f469b8` (`feat(task-control): add task actions seam (#131)`, base main, head `67cd0991`, +1549: `ai_team/task_control.py` +817, `tests/test_task_control.py` +732). Мёрж выполнил zigzag523.
- **#204 merged 15:35:22Z** as `18788c6` (`coordination/OWNERSHIP.md` +3/−0; F-05 owner rows: router_request/router_patch→GPT-3, config_health/runtime_monitor→GPT-6, project_memory/task_store/acceptance/log-redaction→GPT-11).
- **#11 обновлён 15:32:44Z**: новый коммит `eecdf9d8` «Add safe isolated Git worktree lifecycle for tasks (#13)» (+262 `ai_team/worktrees.py`, +121 `tests/test_worktrees.py`, +66 `docs/WORKTREE_ISOLATION.md`, +11 orchestrator, +27 orchestrator-тест, +4 ARCHITECTURE) — но PR-описание по-прежнему только про quota-resume.
- **#123 обновлён 15:33:05Z**: head `5231ef04` (+3805/−1, 3 файла) включает коммит `5231ef04` с QA-71-01-фиксом (`_mapping_records`, `_event_id`, `math`), хотя тело PR говорит, что фикс доставляется отдельно в PR-B (#107).
- **#203 не менялся**: head `d6b6d726`, updated 15:06:59Z; 2 ревью COMMENTED (15:06:32 / 15:06:59), `reviewDecision` пустой; фикс `only_cooling_down` не закоммичен.

## 2. Доказательства (реально выполнено)

### 2.1 main после #149/#204 — зелёный
`/opt/data/ai-team-org/venv/bin/python -m pytest -q` на main `18788c6` (16:35:05Z): **1237 passed, 433 subtests passed, 0 failed, 84.76 s**. Свежий мёрж #149 (`task_control.py` +817) не сломал main; #204 — только docs/ownership.

### 2.2 PR #11 (`fix/resume-execution-snapshot`, head `eecdf9d8`, base `71526c9` = `fix/plan-baseline-staleness`)
- 4 коммита, 6 файлов, **+491/−0**: quota-часть `1e6c570` (+11 orchestrator), `a8d886f` (+27 тест), `275ce59` (+4 docs) и worktree-часть `eecdf9d8` (+262/+121/+66/+11/+27/+4).
- **Quota-часть дублирует main:** `origin/main:.codex/tools/ai_team_orchestrator.py:3044–3060` уже содержит единую проверку `status in {quota_paused, router_paused} and stage == "execute"` с `after_paths`/`after_hashes` и fail-closed ошибками. PR #11 (по старому коду) добавляет только `quota_paused` — на актуальном main это избыточно.
- **Worktree-примитив новый и самодостаточен:** fail-closed, opt-in, не подключён к dispatcher; `_read_metadata` (O_NOFOLLOW, fstat regular/0600, лимит 16 KB, валидация schema/task_id/root/branch/base_commit, path внутри каталога), `create` (чистое дерево, pin SHA, нет перезаписи ветки/пути, атомарная metadata + fsync), `remove` (проверка идентичности, запрет dirty **включая ignored**, ветка сохраняется). 10/10 `tests/test_worktrees.py`, 43 passed/21 subtests `tests/test_ai_team_orchestrator.py` на detached worktree `eecdf9d8`.
- **Scope/bundling:** тело PR описывает только quota-resume; worktree-коммит (#13) в теле не упомянут. Base ≠ main → PR #11 не проходит merge-gate (base=main). CI 6/6 зелёный, но на старом base-контексте, не на main.
- 0 labels/assignees/reviews; автор zigzag523; Hub claim нет.

### 2.3 PR #123 (`executor-2/e2-2026-12-24-06-a`, head `5231ef04`, base main)
- Порт #71 (live task progress dashboard) на main: `ai_team/progress_dashboard.py` +2874, `ai_team/telegram_controller.py` +47/−1, `tests/test_progress_dashboard.py` +884; **+3805/−1** (тело говорит 3481 — это счёт до коммита фикса +352/−28).
- **Дубликат с #107 (PR-B):** commit `5231ef04` содержит тот же QA-71-01-фикс (`_mapping_records`, `_event_id`, `math`, пропуск non-dict), что и `refs/pull/107/head` (`66f35a69`, base `#71`-branch, +321/−15). Diff #107 vs #123: 25 строк в `progress_dashboard.py` + 31 в тестах. Тело #123 утверждает, что фикс в PR-B отдельно, но он уже в head #123 → при мёрже обоих дублирование/конфликт.
- CI на точном head: 19 checks, 15 SUCCESS + 4 NEUTRAL (netlify), без failure; 0 reviews/labels; mergeable MERGEABLE/CLEAN. Size >800 — явно PR-A разбивки, но требует явного disposition.
- #71 остаётся open/frozen; #123 — порт на main. После мёржа #123 #71 следует закрыть/пометить superseded, иначе дубль. Файлы — GPT-4 (TRACK-PR-071), согласно владению.

### 2.4 #203 — не READY (без изменений с прошлого run)
Head `d6b6d726` (тот же SHA), base main, 24 файла +1673/−57, MERGEABLE/CLEAN, CI green. Ревью: 2 × COMMENTED (15:06:32 / 15:06:59), `reviewDecision` пустой. Дефект `config_health.only_cooling_down` (mixed missing+cooldown → True, должно быть False) воспроизведён на этом же SHA в предыдущем run (15:35Z); fix-commit нет. Формального approve нет. Не squash-merge по старым COMMENTED.

### 2.5 #179/#166 — open + Blocked, дефекты подтверждены ранее
- #179 «[R4] Lease release exactly once with identity (pid + starttime + acquired_at)» — OPEN, label `Blocked`.
- #166 «[RECOVERY] ORCH-R1 — bounded reaper for hung non-child lease holders...» — OPEN, label `Blocked`.
- `ai_team/leases.py` на main последний раз менялся в `e30310d` (2026-12-24 21:23:32 +06), то есть до репро 12:15–14:15Z; дефекты (release/unlink при несовпавшей identity, acquire/overwrite по PID, busy на t0/t+65s для hung non-child holder) на актуальном main сохраняются. Не claimable (Blocked); отдельные слайсы, не в #203.

### 2.6 Registry/STATUS — устарел
`coordination/state.json`: `updated_at 2026-12-25T04:26:40Z`, `main 41af178`, 26 PR; **#190 записан open** (фактически merged 10:27:11Z), **#149 записан open** (merged 15:32:54Z), **#202/#203/#204 отсутствуют**; `open_pr_inventory 16`. `STATUS.md` snapshot 10:30Z / main 41af178. `PR_INVENTORY.md` тоже от старого снапшота. Необходим post-#190/#202/#149/#203/#204 refresh (GPT-1, `coordination/**`).
Рабочее дерево: untracked `17:00Z` (мусорный вывод gh CLI: `unknown flag: --updated:`) и `docs/audit/`; перед `git add -A` убрать `17:00Z`, `docs/audit/` держать untracked/ignored.

## 3. Решение / disposition

- **#11:** не мёржить как есть. Quota-часть на main уже есть (избыточна). Worktree-примитив новый, но: (а) завёрнут в PR про quota-resume, (б) base не main, (в) в теле не описан, (г) у него нет вызывающего кода (dispatcher-интеграция — отдельный слайс). Рекомендация: при желании — отдельный fresh PR от main только с `worktrees.py`/тестами/доком и явным решением, нужен ли примитив до dispatcher-слайса; quota-коммиты не включать (дубль) или ребазировать только если осмысленно. Claim/labels отсутствуют.
- **#123:** это PR-A порта #71, но head уже содержит фикс, который доставляет #107. Нужно решение: (A) #123 = чистый порт (убрать `5231ef04`), #107 доставляет фикс; либо (B) #123 оставляет фикс, #107 закрыть как included. После мёржа #123 #71 закрыть/пометить superseded. Size >800 — явная запись disposition (large feature port PR-A), без скрытого мёржа.
- **#203:** не READY; сначала фикс `only_cooling_down` (mixed → False) + regression на новом коммите, затем full suite → fresh review → merge-gate. #179/#166 в #203 не включать.
- **#149/#202/#204:** merged; main зелёный (1237/433). #190 merged 10:27Z. #171/#149/#99/#108 — disposition по registry/overlap (#149 теперь merged; #171 остаётся full-refresh handoff, #99/#108 superseded).
- **Merge-gate:** 0 eligible на 16:15Z; #11/#123 не eligible (base/size/duplication/no claims), #203 не ready (bug/no approval), #179/#166 Blocked.

## 4. Что реально выполнено / не выполнено

**Выполнено:** fetch/compare; main full suite (1237/433, 84.76 s); #11 detached worktree + focused tests (10/10, 43/21) + статический разбор worktrees.py; #123/#107 diff и сверка фиксов; чтение Hub/PR/Issue/state.json/OWNERSHIP; проверка #149/#190 merge times, #203 reviews/head, #179/#166 labels, leases.py last change; cleanup временного worktree/pruned refs (чужые worktrees не трогал).
**Не выполнено (RECOVERY/ownership):** правки исходников/тестов, claims/locks, коммиты/push/PR/Issue/merge/close, Hub-write (cron remote-write policy), live/paid/Telegram/Termux/production/deploy; секреты не печатались. #179/#166 не заявлены как fixed.

## 5. Следующие шаги

1. **Owner/GPT-2:** disposition #11 (split worktree primitive в fresh PR от main; quota-часть дубль/ребаз) и #123 vs #107 (dedupe фикса; закрыть/сupersede #71 после #123); явная запись size-disposition для #123.
2. **GPT-1:** post-#190/#202/#149/#203/#204 registry/STATUS/PR_INVENTORY refresh; убрать untracked `17:00Z`; держать `docs/audit/` untracked/ignored.
3. **Owner/GPT-6 (config_health owner):** fix `only_cooling_down` (mixed missing+cooldown → False) + regression → new commit → full suite → fresh review → merge-gate; не squash-merge по старым COMMENTED.
4. **#179/#166:** остаются Blocked; отдельные слайсы после снятия Blocked; не дублировать #203.
5. **Merge-gate:** после disposition #11/#123 и фикса #203 — перепроверка на актуальном main; иначе 0 eligible.

**Статус запуска:** REVIEW — аудит завершён; main зелёный после #149 (1237/433); #203 не READY (неисправленный дефект + нет approve); #11/#123 не eligible (base/size/дублирование/нет claims); #179/#166 Blocked. Блокеров для аудита нет; Hub-write ограничен cron policy.