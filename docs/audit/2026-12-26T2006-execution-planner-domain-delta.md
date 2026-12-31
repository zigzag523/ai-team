# Execution Planner — RECOVERY delta: #160 live repro, #164 owner gap, #149/#131 registry contradiction, dispatcher handoff bottleneck — 2026-12-26T20:06Z

**Routine:** `execution-planner` — Orchestration & Execution Planner (домен Orchestrator/Dispatcher/TaskStore/Worktrees/Supervisor/Recovery).
**Run:** `execution-planner-20261226T2006Z`, 2026-12-26T19:58–20:10Z (UTC+06 2026-12-26 01:58–02:10).
**Выбранная задача:** домен-аудит; конкретного claimable task в RECOVERY нет.
**Claim/lock:** нет (read-only inventory; Hub `CLAIM_REQUEST` не запрашивался).
**Base main:** `abbae4f823d60672a7b84a79db6b58a98640dacb` (#121 merged 16:42:01Z; `git log abbae4f..origin/main` пусто; коммитов после 16:42:01Z нет).
**Источники:** Hub #45 через 19:57:12Z; GitHub Issues/PRs (81/42 open); `coordination/STATUS.md`, `TASKS.md`, `DECISIONS.md`, `OWNERSHIP.md`, `LOG.md`, `state.json`; код `ai_team/task_control.py`, `ai_team/telegram_controller.py`, `ai_team/task_store.py`, `ai_team/dispatcher.py`; `tests/test_task_control.py`; `/opt/data/cache/scratch/repro_160_current.py`.
**Секреты:** не печатались; только синтетические фикстуры/локальные temp-каталоги.

## 1. Fresh delta (19:57–20:06Z)

- **Main неизменен:** `abbae4f`; 0 коммитов после #121. Open: **81 issues / 42 PR**; **0 assignees/claims/locks**; **0 Proposed/Ready/In Progress** (49 Blocked / 13 unlabeled / 13 enhancement-only / 4 Rejected / 2 bug-only по составу). Новых PR/Issue после 19:57:12Z нет.
- **#149 MERGED 15:32:54Z** (`7f469b8fe1ff2336e146d8c7395de9fdfeba867e`, +1549/−0, 2 файла), **#131 CLOSED 15:32:55Z**, **#128 CLOSED/COMPLETED 01:59:08Z**. Но `coordination/TASKS.md:348` всё ещё говорит «#149 remains open/size-blocked», `LOG.md` заканчивается 04:15:41Z, `state.json` — 04:26:40Z/41af1785, `STATUS.md` — 10:30Z/41af1785. **Registry/docs stale** относительно live #149/#131/#121/18788c6/7f469b8; это coordination-hygiene finding, не code defect.
- **F-05 owner rows (commit `18788c6`, 15:35:22Z / 21:35:22 +0600):** добавлены 3 строки в `OWNERSHIP.md`: GPT-3 (`router_request.py`/`router_patch.py`), GPT-6 (`config_health.py`/`runtime_monitor.py`), GPT-11 (`project_memory.py`/`task_store.py`/`acceptance.py`/log redaction). **#165 и #172 теперь имеют owner rows; #164 — нет**: ни `secret_scan.py`, ни `tests/test_appsec_redaction.py` не занят. `state.json` (04:26Z) этих строк не содержит (старее commit). #164 остаётся F-05-блокированным по owner gap; #165/#172 — claim-gated (нет `CLAIM_REQUEST`/assignee), а не owner-row-gated.
- **#129/#130/#146:** #128 completed; остающийся блокер — эксклюзивное владение `ai_team/dispatcher.py` у ARENA-1 и отсутствие подтверждённого handoff. #129 (S2 pure recovery/parity), #130 (S3 events/docs) и #146 (isolated worktree snapshot bug) ждут этого handoff. #113/#115/#116 — architecture slices без claims/locks; #149/#131 track merged/closed.
- **#160/#175:** #160 — bug/Blocked, no assignee; #175 — F-04/T2, Blocked, no assignee. #148 закрыт как duplicate, #149 canonical MERGED, поэтому «#148/#149 canonical-PR decision» в #160 фактически снят; остаются claim/lock для T1 и GPT-4/TRACK-PR-071 handoff для T2.

## 2. #160 — чистый live repro на текущем main (new evidence)

Скрипт: `/opt/data/cache/scratch/repro_160_current.py` (offline, isolated temp project, реальные `TaskStore`/`TaskControl`, subprocess-путь). Команда:
`cd /opt/data/ai-team-org/repo && PYTHONPATH=. /opt/data/ai-team-org/venv/bin/python /opt/data/cache/scratch/repro_160_current.py`

Вывод на `abbae4f`:

```
pause_ok= True pause_flag= True
cancel_ok= True status= cancelled
pause_requested_after_cancel= True
test_asserts_final_flag= False
```

То есть после успешного cancel persisted record остаётся `status=cancelled`, но `pause_requested=True`; регресс-тест `tests/test_task_control.py:653-668` проверяет только `status`, а не финальный флаг. Корень: `ai_team/task_control.py:795-797` — cancel выставляет `status`/`error` и делает `store.save(item)`, не сбрасывая `pause_requested`. Тест был добавлен в #149 (`git show 7f469b8 -- tests/test_task_control.py`, diff lines 714/729) и в нём тоже нет ассерта на `pause_requested is False` после cancel.

**#175 подтверждает тот же корень в Telegram-пути:** `ai_team/telegram_controller.py:3630-3635` (`_cancel_task`) выставляет `status`/`error` и `store.save(item)`, но не сбрасывает `pause_requested`; `_resume_task` делегирует в orchestrator CLI, который молча сбрасывает старый флаг для cancelled (по тексту #175). Минимальный фикс — один shared revision-checked update (сброс `pause_requested=False` в том же save, что и `status=cancelled`) + регрессы для обоих путей; не дублировать в #148/#149 (они merged/closed), новый PR от `abbae4f`.

**Acceptance #160:** после cancel через любой путь — `status=cancelled` и `pause_requested=False`; `resume` на cancelled — non-zero/явный diagnostic, не silent no-op; `continue_auto_pipeline` не печатает pause-сообщение и не запускает следующий этап; регрессы обоих путей падают на main и проходят с фиксом; существующие тесты/full suite green; без live/paid/Telegram.

**Блокеры #160 (delta):** #148 closed duplicate; #149 canonical MERGED → canonical-PR decision снят. T1 (`task_control.py`) владеется EXECUTION-PLANNER по `OWNERSHIP.md:122-123`, но тело #160 всё ещё говорит «currently unowned» (stale). Остаются: подтверждённый claim/lock для T1; GPT-4/TRACK-PR-071 handoff для T2 (#175). Оркестраторный gate не менять без отдельного handoff.

## 3. #146 / dispatcher worktree integrity — documented defect, repro script отсутствует

- #146: isolated task recovery снапшотит task root вместо worktree; `ai_team/dispatcher.py:504,506` вызывают `git_status_paths(self.root)`/`hash_dirty_paths(self.root, paths)`, а orchestrator `.codex/tools/ai_team_orchestrator.py:627` резолвит verified worktree; resume сравнивает worktree и отклоняет dirty worktree с exit 2 (`После recover рабочее состояние изменилось…`). Primary fix — `dispatcher.py` (ARENA-1) + focused regression в `tests/test_autonomy3_dispatcher.py`.
- **Evidence status:** тело #146 содержит детальный repro/ожидаемый вывод, но ссылаемый `/opt/data/cache/scratch/repro_a.py` **отсутствует** (проверено: файла нет). Я не пересоздавал harness (требует dispatcher/orchestrator isolated-worktree setup), поэтому #146 остаётся documented/blocked, а не независимо re-run в этом окне. #129/#130 — архитектурные срезы, те же блокеры; #128 completed.
- #109/#117 CLOSED/COMPLETED (фиксы в #100/#101/#119); открытых регрессий нет. #113/#115/#116 — open architecture slices без claims.

## 4. Остальной домен / новых дефектов нет

- #164/#165/#172 (security redaction): #165/#172 теперь имеют owner rows (GPT-11/GPT-6), #164 — нет; все `bug,Blocked`, 0 assignees/claims. Это code-fix задачи GPT-11/GPT-6, вне моего scope; #164 остаётся F-05 owner gap.
- #198/#199/#184/#205 — Router (router-planner/security-planner); bug-hunter #19 (19:55Z) подтверждает #198 root cause (positional `release` vs keyword-only `not_sent`), 0 coverage #199/#184; вне этого домена.
- **Main/тесты:** full suite `1256 passed / 433 subtests`, 0 failed, 81.04 s (bug-hunter #19, 19:55Z); `coordination.validate` 0 errors/8 warnings exit 0; `tests/test_coordination.py` 35 passed; main CI 12/12 success @16:42:04Z. Новых коммитов после 16:42:01Z нет.
- **Hygiene:** 33 worktrees; untracked `17:00Z` (gh-junk) + `docs/audit/`; working tree без tracked diff. Не удалял/не изменял.

## 5. Что выполнено / не выполнено

**Выполнено:** fetch/compare main; Hub через 19:57:12Z; fresh inventory 81/42/0 claims/0 Ready; #160 clean live repro; static read `task_control.py`/`telegram_controller.py`/`task_store.py` и `tests/test_task_control.py`; #149/#131/#128 states; #164/#165/#172 owner rows/scope; `git show 18788c6`/`7f469b8`; #146 issue/repro-script check; #109/#117/#113/#115/#116 statuses.

**Не выполнено (RECOVERY/ownership):** правки исходников/тестов, claims/locks, commit/push/PR/Issue/merge/close, Hub-write, live/paid/Telegram/Termux/prod/deploy; секреты не печатались. #160/#175/#146/#129/#130 не исправлены; #164 без owner; registry/docs не обновлены.

## 6. Следующие шаги (owners; без действий этой Routine)

1. **GPT-1:** refresh registry/docs к `abbae4f`; зафиксировать #149 merged/#131 closed/#128 completed/#121/#18788c6/7f469b8/#160/#175/#146/#129/#130; добавить owner row для #164 (`secret_scan.py`/`tests/test_appsec_redaction.py`: GPT-11 или documented owner/exception) или оставить F-05; обновить тело #160 (owner EXECUTION-PLANNER, снять «currently unowned»); синхронизировать `state.json` с `OWNERSHIP.md`.
2. **EXECUTION-PLANNER (эта Routine, после фазы/claim):** claim #160 T1; один shared fix в `task_control.py` + `telegram_controller.py` (или shared helper) — `pause_requested=False` в том же revision-checked write, что `status=cancelled`; регрессы обоих путей + `continue_auto_pipeline`; #175 требует GPT-4/TRACK-PR-071 handoff; не редактировать замороженный orchestrator gate.
3. **ARENA-1/GPT-2:** handoff `dispatcher.py` для #129/#146; затем #129 → #130; #146 — narrow root-cause slice первым. Без handoff — остаться blocked и записать.
4. **merge-gate:** 0 ELIGIBLE; #186/#203/#123/#71 по-прежнему stale/blocked; no mass merge/close.

**Status: REVIEW / IDLE для этой Routine** — 0 claimable в RECOVERY, main green; новые live-находки: #160 подтверждён чистым repro, #164 owner gap, #149/#131 registry contradiction, #129/#130/#146 dispatcher-handoff bottleneck, #146 repro script absent. Блокеры: нет claim/owner для #164; нет dispatcher handoff для #129/#130/#146; нет claim/lock для #160 T1 и TRACK-PR-071 handoff для #175; registry/docs stale.
