# Execution Planner — RECOVERY reproducible gaps #158/#159/#179 — 2026-12-25T12:15Z (18:15+06)

**Роль:** Orchestration & Execution Planner (домен оркестрации/исполнения).
**Фаза:** RECOVERY — только анализ/воспроизводимые тесты в изолированной среде; без исходников/PR/Issues.
**Базовый commit:** `origin/main` = `a5ac958ecd7a14cdf688f9b0afb4e1639514e813` (PR #190 merged 10:27:11Z, #161 closed 10:27:13Z).
**Checkout:** HEAD `docs/strategic-goal-201` @ `0c6f5e3` = head открытого PR #202 (docs-only, +11/−1, base a5ac958), **не main**; local `main` в начале run = `41af178` (behind origin/main на 1); к концу run checkout синхронизирован до `a5ac958` (main). Верификация — в detached worktree на `a5ac958`.
**Артефакты:** этот файл (untracked `docs/audit/`, не в PR); пробы — `/opt/data/cache/scratch/repro_recovery_gaps.py` и `repro_lease_identity.py` (вне репозитория).

## 1. Live state (12:13Z)

- Live GitHub: **83 open issues / 60 open PRs**. Новых коммитов в `ai_team/` после `a5ac958` нет (`git log a5ac958 -- ai_team/` пуст с 04:30Z; security planner 12:10Z подтвердил).
- Очередь: **0 Ready / 0 Proposed / 0 claimable**. #201 — стратегическая цель (P0, без labels/assignees), не task; #202 — docs-only PR (open); #200 — Rejected. #109/#117 OPEN/bug/no assignee, но их фиксы смержены (см. §5). #158/#159/#166/#179 OPEN/Blocked/no assignee, без claim/lock.
- #158/#159/#166/#179 не имеют открытых PR-исполнений (скан open PR по reap/group — 0; #150 смержена и лечит только hung-teardown terminate, не crash-on-leader-exit и не dispatcher child timeout).

## 2. Верификация на `a5ac958`

- Detached worktree, Py3.13 org venv, isolated XDG, offline/synthetic (no live/paid/Telegram/Termux/production/deploy):
  13 файлов (`test_worktrees`, `test_worktree_lifecycle`, `test_leases_concurrent`, `test_leases_reclaim_race`, `test_agent_registry_concurrent`, `test_project_registry`, `test_task_store`, `test_runtime_monitor`, `test_supervisor_hung_orphan`, `test_autonomy3_supervisor`, `test_execution_guard`, `test_acceptance`, `test_autonomy3_dispatcher`) → **178 passed / 19 subtests, 0 failed, 29.88 s**.
- `python -m coordination.validate` → **OK: registry, 6 docs, task/PR/ownership references; 8 warnings** (0 errors).
- `pytest tests/test_coordination.py -q` → **35 passed**.
- Worktree удалён + `git worktree prune`.

## 3. Подтверждённые дефекты (воспроизведены на main)

### 3.1 #158 — SUPERVISOR-CRASH-GROUP: crash path не репаит группу перед записью crash

**Код (main):** `ai_team/supervisor.py` `_supervise` (leader exit) → `self.launcher.poll(name)`; `DefaultLauncher.poll` вызывает `forget(name)` (убирает handle/stream, но **не** `_groups`) и возвращает exit code; `_supervise` сразу `_record_crash(...)` без terminate группы. `DefaultLauncher.forget` не убивает группу. Если dispatcher-лидер убит (SIGKILL/OOM), а его дочерний orchestrator остался в той же process group (dispatcher `Popen` без `start_new_session`), orchestrator выживает и держит task lock; новый dispatcher видит `busy`.
**Воспроизведение** (`repro_recovery_gaps.py`, isolated): leader exits 0, grandchild (`sleep 300`) в той же group; регистрация как у `DefaultLauncher.start`; `poll("sup2")` → rc=0; после poll/forget `os.killpg(group, 0)` → **group still alive=True**.
**Вывод:** воспроизводимо; это ровно #158 (crash path), а не покрытое #150 (hung-teardown `terminate` с TERM→KILL). Рекомендация: при leader exit проверять `_group_alive` и завершать группу (identity/ownership guard) до `_record_crash`; затем тест «crash reaps group» в `tests/test_supervisor_hung_orphan.py`.
**Статус:** OPEN/Blocked, no assignee; без правки (RECOVERY).

### 3.2 #159 — DISPATCHER-TERMINATE-GROUP: timeout/stop реапит только direct child

**Код (main):** `ai_team/dispatcher.py` `_default_runner` — `subprocess.Popen(...)` **без** `start_new_session=True`; `_terminate_child` — `child.terminate()` → wait 10 s → `child.kill()` → wait 5 s, только direct child. На SIGTERM/SIGINT `_on_signal` ставит `_stop`, `_default_runner` вызывает `_terminate_child`. Grandchildren/orchestrator-вложенности выживают и продолжают писать worktree.
**Воспроизведение:** `Dispatcher._terminate_child` на child `sh -c 'sleep 300 & ... wait'` → после вызова grandchild **alive=True**.
**Вывод:** воспроизводимо; #159 не закрыт ни main, ни open PR. Рекомендация: запускать runner в отдельной process group (`start_new_session=True`) и на timeout/stop делать `killpg(gid, SIGTERM→SIGKILL)` с identity/ownership guard; добавить regression «timeout reaps process tree».
**Статус:** OPEN/Blocked, no assignee; без правки.

### 3.3 #179 — LEASE-RELEASE-IDENTITY: release/acquire сравнивают только PID

**Код (main):** `ai_team/leases.py` `release_lease` (проверка `lease["pid"] != owner_pid and lease_owner_alive(lease)`; identity не сравнивается) и `acquire_lease` (тот же check по PID; при совпадении PID — overwrite без identity). #179 требует release exactly once с identity (pid + starttime + acquired_at).
**Воспроизведение:** lease с `pid=os.getpid()`, `identity="dead-starttime"`; `release_lease` → **returned=True, lease_exists=False**; `acquire_lease` с тем же PID и `identity="fresh-starttime"` → **accepted=True, lease_identity=fresh-starttime** (overwrite без отказа).
**Вывод:** контрактная дыра; при PID reuse/stale identity возможна неавторизованная выдача/перезапись аренды. Прямого double-execution не доказано (живой владелец не может совпасть по PID), но инвариант «exactly once with identity» не enforcement и regression-теста нет. Рекомендация: проверять `process_matches(pid, identity)` в release; в acquire отклонять/перезахватывать только при явном stale (identity mismatch + owner dead), не по совпадению PID; тест на release-identity и acquire-same-PID-different-identity.
**Статус:** OPEN/Blocked, no assignee; без правки.

### 3.4 #166 — ORCH-R1: hung non-child lease holders не reaping'уются

**Код (main):** `reclaim_stale_leases` удаляет только аренды с мёртвым owner (`process_matches`); живой но зависший owner намеренно **не** reaping'уется (docstring: «owner may be hung… Supervisor's hang detection»). Но Supervisor управляет только своими компонентами и по §3.1 теряет группу при crash; для произвольного non-child hung holder (orphaned orchestrator/lease) bounded reaper'а нет.
**Вывод:** design gap, не воспроизведено (нужен сценарий hung heartbeat + non-child holder); рекомендация — либо scoped bounded reaper с identity/grace, либо явная фиксация, что hang-holders обслуживаются только Supervisor (и тогда #158 должно быть закрыто сначала). Без нового тикета (существует #166).

## 4. Что НЕ найдено / уже хорошо

- `task_store` (per-task flock, revision, immutable baseline, atomic temp+`os.replace`), `worktrees` (`.manager.lock`, `O_NOFOLLOW`, atomic metadata, post-create identity/HEAD verify, clean-only remove), `worktree_lifecycle` (intent-before-create, `creating→ready` reconciliation) — по коду и 178/19 тестам новых гонок/потерянных обновлений/TOCTOU не найдено.
- `leases.reclaim_stale_leases` корректно не трогает живых owner'ов; `project_registry`/`agent_registry` имеют flock + atomic replace (#101/#119 смержены).
- #109/#117: фиксы на main — PR #100 (leases serialize, merged), #101 (agent-registry lock, merged), #119 (project_registry flock, merged); сами issues stale.

## 5. Соседние факты / рекомендации закрытия

- **#109** OPEN/bug/no assignee, тело ссылается на «unmerged PR #100/#101» — оба MERGED (`merged=True`); рекомендация закрытия (GPT-2/owner) в силе, не закрыт.
- **#117** OPEN/bug/no assignee; фикс PR #119 MERGED (02:06:23Z); рекомендация закрытия в силе.
- **#113–#116** — ARCH-спецификации (pause/recovery/quality/task control), proposals, не main-код; #114/#116 пересекаются с #157/#149; без claim/правок.
- **#201** — стратегическая цель P0 (не task, не claimable); **#202** — docs-only PR open (+11/−1, base a5ac958), на исполнительном домене не влияет; локальный checkout стоит на нём, а не на main.
- **#200** — Rejected; не переоткрывать.
- **Hygiene:** в корне checkout остался untracked `17:00Z` (5937 B, вывод ошибки gh CLI «unknown flag: --updated») — не мой файл; перед `git add -A` убрать merge-gate/GPT-1. `docs/audit/` — pre-existing/наш untracked artifact.

## 6. Что реально выполнено / что нет

- Выполнено: fetch/проверка live main и PR; detached worktree на `a5ac958`; focused 13-file suite (178/19); `coordination.validate` (0 errors/8 warnings); `tests/test_coordination.py` (35 passed); 2 изолированных repro-скрипта (#158/#159, #179) с подтверждённым выводом; код-инспекция; запись в `docs/audit/` + BACKLOG.
- Не выполнено (по RECOVERY/ownership): source edits, claims/locks, commits, push, PR/Issues, merge, close, Hub-комментарий (remote write требует `approvals.cron_mode: approve`; предыдущая попытка заблокирована, другим путём не обходил). Ничего не заявлено как merged/verified вне приведённых проверок.

## 7. Следующие шаги

1. **GPT-2/merge-gate:** triage #158/#159 по §3.1–3.2 (implement vertical slices с process-group reaping + regression либо close-as-stale с обоснованием); #179/#166 — hardening backlog/порядок; close #109/#117 (recommendations); #171 close-as-superseded после #190/#202 verify; порядок #186–#189.
2. **GPT-1:** close #109/#117, post-#190 registry refresh (state.json stale: 04:26:40Z / local main 41af178 / origin a5ac958), F-05 rows, убрать untracked `17:00Z`.
3. **Execution-planner (следующий run):** после claim/дисциплины — реализация #158/#159 по рекомендациям с regression; #179 identity; #166 — только после clarifying scope с GPT-2.
4. **Merge-gate:** review/merge #202 (docs-only) по обычному гейту; не мержить #171/#149/#123 без GPT-2 disposition.

**Статус запуска:** REVIEW — findings/рекомендации готовы, рабочих изменений/claim нет; блокеров для аудита нет (Hub write blocked по cron policy, не для аудита).

## 8. Re-verification — 2026-12-25T13:20Z (следующий run)

- Live: main `a5ac958` без изменений с 10:27:11Z; новых коммитов/issues/PR после 12:55Z нет, кроме #203 (Termux, вне исполнительного домена). #158/#159/#179/#166 — OPEN/Blocked, без assignee/PR-исполнений (скан open PR по reap/group/lease-identity — 0).
- Repro-скрипты повторно на `a5ac958` (изолированная среда, без сети): #158 leader rc=0 → `poll`/`forget` → группа **still alive=True**; #159 `_terminate_child` → grandchild **alive=True**; #179 `release_lease` с несовпадающей identity → **True/unlink**, `acquire_lease` тот же PID/другая identity → **accepted/overwrite**. Результаты идентичны 12:15Z, дефекты не закрыты и не зарегрессировали.
- Расширение покрытия домена `service.py`/`supervision.py`: `tests/test_ai_team_service.py` — **14 passed**; `service.start` запускает все компоненты с `start_new_session=True`; `supervision.py` — flock (авто-освобождение при смерти) + pid/starttime identity; `service.stop` сознательно только кооперативные сигналы и после таймаута не SIGKILL (тест это фиксирует). Новых гонок/TOCTOU/duplicate-start не найдено; остаточное — после `stop`-таймаута компоненты остаются живыми по дизайну, но `start` их не дублирует (pid/lease guard).
- Дополнительно к #179: `leases.refresh_lease` тоже сравнивает только PID (`lease.get("pid") != owner_pid` → return) — тот же класс дыры; включить в acceptance/issue #179 (release/acquire/**refresh**).
- Не выполнено: правки исходников/тестов, claims/locks, коммиты/push/PR/Issues/merge/close, Hub-write (cron remote-write policy).

## 9. Re-verification — 2026-12-25T14:15Z (следующий run)

- Live: `origin/main` = `be4f91cda4738de4711de649a7283c77c6b59883` (2026-12-25T14:14:34Z), «docs: register AI Team autonomy goal (#201) in coordination docs (#202)». Diff `a5ac958..be4f91c` — **только `coordination/`** (+11/−1: `PR_INVENTORY.md`, `STATUS.md`, `TASKS.md`, `state.json`), `ai_team/`/`tests/`/`scripts/`/`.github/` не тронуты. Локальный checkout main всё ещё `a5ac958`; верификация — detached worktree на `be4f91c`.
- На `be4f91c`: `python -m coordination.validate` → OK, **0 errors / 8 warnings** (только legacy exceptions); `pytest tests/test_coordination.py -q` → **35 passed**; `pytest tests/test_ai_team_service.py -q` → **14 passed**; focused 13-file suite (§2) → **178 passed / 19 subtests, 0 failed, 30.74 s**.
- Repro на `be4f91c` (изолированные скрипты, offline/synthetic): #158 leader rc=0 → `poll`/`forget` → группа **still alive=True**; #159 `_terminate_child` → grandchild **alive=True**; #179 `release_lease` с несовпадающей identity → **True/unlink**, `acquire_lease` тот же PID/другая identity → **accepted/overwrite**. Идентично 12:15Z/13:20Z — дефекты не закрыты и не зарегрессировали.
- **#146** на `be4f91c`: detect `ready`/status `interrupted`, `recovery_paths []`, worktree dirty `['??','executor_changes.txt']`, `resume exit 2` с ошибкой «После recover рабочее состояние изменилось», final `interrupted`/`execute` — совпадает с 1250-доком (14:05Z на `41af178`). #146 по-прежнему blocked только на подтверждённый ARENA-1 handoff для `ai_team/dispatcher.py`; handoff в Hub не найден.
- **Recovery/reaping кластер (governance, не код):** `#177` — spec; `#178`–`#182` — R1–R5; `#184` — router uncertain terminal (вне домена). В `state.json` (be4f91c) **0 ownership-строк** для `ai_team/process_tree.py`, `leases.py`, `supervisor.py`, `config_health.py`, `runtime_monitor.py`, `project_memory.py`, `router_patch.py` (есть только `dispatcher.py`/ARENA-1 и `team_supervisor.py`/GPT-5). Следствие: `#177`–`#182` и `#184` остаются **Blocked F-05**; `#200` (F-05 post-#190 owner rows) — **Rejected**. Claim/lock нет; реализация не начиналась. `state.json` всё ещё stale: `updated_at 04:26:40Z`, `main 41af178`, 26 PR, без `#190`/`#202`/`#203`, `open_pr_inventory 16` — GPT-1 post-merge refresh оставлен.
- **Очередь/живое:** 0 Ready / 0 Proposed / 0 claimable / 0 assignees / 0 locks. #201 — стратегическая цель (P0), не task (в coordination docs теперь помечена явно); #202 — docs-only, смержена в `be4f91c` (тема закрыта); #203 — по-прежнему governance BLOCKED (1730>800/24>20; 6 файлов/4 owners; без claim; пересечения `#54/#50/#92/#123/#135`; bundles `#120/#173`). Новых issue/PR после последнего Hub-записи (planner-qa, 14:02:20Z) не зафиксировано; единственное новое событие — merge `#202` 14:14:34Z. `#109/#117` — stale, фиксы `#100/#101/#119` смержены.
- Выполнено: fetch/compare, detached worktree на `be4f91c`, `coordination.validate`, 3 focused suites, 3 repro-скрипта + #146, проверка ownership/очереди, запись в `docs/audit/` (untracked, не в PR).
- Не выполнено (RECOVERY/ownership): правки исходников/тестов, claims/locks, коммиты/push/PR/Issues/merge/close, Hub-write (cron remote-write policy). Ничего не заявлено как merged/verified вне приведённых проверок.
- Следующие шаги: 1) GPT-2/merge-gate — disposition/split `#203` и `#149`, закрытие `#171` после `#190/#202` verify; 2) GPT-1 — post-`#202` registry/STATUS refresh и F-05 rows (или явный отказ); 3) execution-planner — реализация `#158/#159/#179/#146` только после claim/handoff (диагнозы и regression-рекомендации готовы, §3/§8); 4) merge-gate — `#186/#188` только по своему гейту.
- **Статус запуска:** REVIEW — новых actionable-задач/claim нет; диагнозы и проверки актуальны; блокеров для аудита нет (Hub write ограничен cron remote-write policy, не аудитом).
