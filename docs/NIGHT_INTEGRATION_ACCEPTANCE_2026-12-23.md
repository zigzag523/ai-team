# Ночная интеграционная приёмка PR #69–#73 — NIGHT-GPT2-ARCH-001

- **Task ID:** NIGHT-GPT2-ARCH-001 (Issue #76), координация общей приёмки миссии #74.
- **Исполнитель:** GPT-2 (Architecture / Independent Acceptance).
- **Фактическая модель runtime:** `deepseek/deepseek-v4.1-flash-1214` (провайдер `nous`).
- **Дата (UTC):** 2026-12-23.
- **Квота:** отдельный счётчик DeepSeek/Portal в сессии **NOT VISIBLE**; точный процент не измерялся и не заявляется. Работа выполнена экономными пакетами без платных fallback и без live-вызовов провайдеров.
- **GitHub Actions:** BLOCKED / UNAVAILABLE (account billing/spending-limit). Не запускались, не перезапускались и не ожидались.
- **Область:** только новые документы `docs/NIGHT_INTEGRATION_ACCEPTANCE_2026-12-23.md` и `docs/night/**`. Production-модули, чужие PR-ветки, policy, secrets, budgets и тесты других исполнителей не изменялись. Merge/deploy не выполнялись.

> Все выводы ниже привязаны к live SHA, путям, diff или локально выполненным командам. Open PR не считаются частью `main`. Документ **не** утверждает, что система интегрирована.

---

## 1. Зафиксированные refs

Наблюдение live через `gh pr view` / `git fetch origin` в **2026-12-23T16:49:37Z**.

- **main:** `7c800d5afee45994a76056e124e344e317f78a57` — «Fix explicit analysis-only planning mode (#56)».
- Все пять PR имеют base = `7c800d5afee45994a76056e124e344e317f78a57`.

| PR | Head SHA (live) | Branch | Автор коммитов | +/−, files | GitHub mergeable | CI |
|---|---|---|---|---|---|---|
| #69 | `6546ff5aaf2680968b70c2756e62e88644e63e05` | `integration/audit-fixes` | GPT-1 (Harness) | +3742/−72, 34 | MERGEABLE / UNSTABLE | BLOCKED (billing) |
| #70 | `14f8391a47a9278a1ebfd20d54084badbd8d5d61` | `feat/project-intelligence-v2` | GPT-3 | +2241/−51, 3 | MERGEABLE / UNSTABLE | BLOCKED (billing) |
| #71 | `ceed9bd644c87066a8c844f43ea492d64967b5ff` | `feat/telegram-progress-dashboard-v2` | GPT-4 | +3481/−1, 3 | MERGEABLE / UNSTABLE | BLOCKED (billing) |
| #72 | `214f4ac13475d30483c1886dbb8c6a66517c255b` | `feat/autonomous-team-coordinator` | GPT-5 | +6065/−0, 9 | MERGEABLE / UNSTABLE | BLOCKED (billing) |
| #73 | `ab6bb28f18c80a6c8767c9c471054dd74c1dc171` | `GPT-5` | GPT-5 | +6851/−0, 16 | MERGEABLE / UNSTABLE | BLOCKED (billing) |

`UNSTABLE` — это не результат тестов; GitHub Actions недоступен по billing. Локальные проверки — раздел 4.

---

## 2. Метод

1. Отдельный временный integration worktree: ветка `integration/night-gpt2-001` от `origin/main` (`7c800d5`), в локальном клоне `optimize/ai-team-integration-main`.
2. Последовательно применены PR-кандидаты точными SHA: **#69 → #70 → #71 → #72 → #73** (`git merge --no-ff --no-edit`). Коммиты существуют **только** в локальной временной ветке; исходные PR-ветки, `main` и remote не изменялись, push не выполнялся.
3. Все пять merge прошли **без текстовых конфликтов** (`ort`, exit 0). Это не означает семантической совместимости — см. раздел 6.
4. На собранном дереве выполнены offline-проверки (раздел 4) и точечные контрактные проверки (разделы 5–6). Провайдеры, Telegram, Android, платные API не вызывались.
5. Для сравнения отдельно прогнан baseline `origin/main` в чистом worktree.

Воспроизводимые скрипты к находкам лежат в `docs/night/repro/` и запускаются из корня **интегрированного** дерева (после применения соответствующих PR):

```bash
python docs/night/repro/repro_pr70_label.py
python docs/night/repro/repro_dashboard_states.py
python docs/night/repro/repro_coord_replay.py
python docs/night/repro/repro_adapter_scope.py
python docs/night/repro/repro_coord_state_dir.py
python docs/night/repro/repro_cooldown_double_mark.py
```

---

## 3. Граф зависимостей и пересечения

```
                    main 7c800d5
                        │
        ┌───────────────┼───────────────┬───────────────┬───────────────┐
        ▼               ▼               ▼               ▼               ▼
      #69  ────────►  #70            #71             #72             #73
   GPT-1 (audit)   GPT-3 (PI v2)  GPT-4 (dash)   GPT-5 (coord)   GPT-5 (models)
        │               │               │               │               │
  TaskStore events  format_profile  telegram_controller  TaskStore/EventStore  standalone
  runtime_monitor   (public output) (shared file)        Router cooldowns      library
  project_intel.py      ▲               │               ownership validator   no runtime
        △               │               │                      ▲               wiring
        └── test_project_intelligence.py (PR #69 test vs PR #70 output)        │
                                                                              │
   #72 EventStore journal = <repo>/.ai-team-coordinator/runtime                 │
   #71/controller journal = <TaskStore dir>/runtime  ── different directories ─┘
```

- **Текстовых конфликтов нет** ни в одной паре. Пересечений по изменённым файлам между PR нет, кроме смысловых контрактов:
  - #69 ↔ #70: `format_profile()` output contract (`ai_team/project_intelligence.py`) и тест `tests/test_project_intelligence.py` (добавлен #69).
  - #71 ↔ #72: TaskStore-записи, создаваемые координатором; журнал событий; типы событий; `parent_task_id`.
  - #72 ↔ #46/#75: `coordination/state.json` (PR #46 не в main; адаптер #72 читает его при наличии).
  - #73 ↔ Router: standalone-библиотека; runtime wiring отсутствует (см. P2-04 и `docs/GPT2_INTEGRATION_PLAN.md`).
- **Независимые:** #73 не зависит от #69–#72 по файлам и коду; #70 зависит от #69 только через общий тест/выходной контракт; #71 зависит от #72 только на уровне UI-данных.

---

## 4. Локальные проверки (фактические команды и результаты)

Окружение: **Python 3.11.18**, pytest 9.2.0, offline; `XDG_STATE_HOME` — временный каталог там, где это требуется тестами.

| Проверка | Команда | Результат |
|---|---|---|
| Полный suite на integrated tree | `python -m pytest -q` | **2 failed, 1204 passed, 235 subtests passed in 45.69s** |
| Baseline main (чистый worktree) | `python -m pytest -q` | **1 failed, 1055 passed, 235 subtests passed in 38.64s** |
| #70 + #69 PI tests | `pytest -q tests/test_project_intelligence_v2.py tests/test_project_intelligence.py` | **1 failed, 21 passed** |
| #71 dashboard | `pytest -q tests/test_progress_dashboard.py` | **22 passed** |
| #72 coordinator | `pytest -q tests/test_coordination_layer.py` | **14 passed** |
| #73 model suite | `pytest -q tests/test_model_catalog.py tests/test_discovery_registry.py tests/test_smart_model_manager.py tests/test_router_adapter.py tests/test_quota_ledger.py tests/test_model_cli.py` | **45 passed** |
| #69 PI test on PR #69 alone | worktree @ `6546ff5`, `pytest -q tests/test_project_intelligence.py` | **7 passed** |
| Health check | `python scripts/health_check.py` | OK: Python 3.11, 23 required files, 147 files syntax, offline |
| Compile | `python -m compileall -q ai_team llm_router.py .codex/tools/ai_team_orchestrator.py scripts/termux/health.py` | OK |
| Diff check | `git diff --check origin/main..HEAD` | OK |

Два падения полного прогона на integrated tree:

1. `tests/test_project_intelligence.py::ProjectIntelligenceTests::test_symbol_ranking_and_limit_warnings_are_preserved` — **семантический конфликт #69 × #70** (P1-01).
2. `SUBFAILED(stage='plan') tests/test_ai_team_orchestrator.py::OrchestratorTests::test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` — **флейк, воспроизводится и на main** (P2-05).

Baseline main в тот же день упал на другом watch-тесте (`test_watch_waits_for_cooldown_before_resuming`), что подтверждает: падения семейства watch-тестов не вызваны PR #69–#73. Отдельный прогон `test_watch_empty_routes...` на main дважды подряд: **fail → pass**.

---

## 5. Матрица интерфейсов

### 5.1 TaskStore ↔ компоненты

| Контракт | Кто пишет | Кто читает | Статус |
|---|---|---|---|
| `TaskStore` JSON, `status`, `active_stage`, `auto_pipeline`, `auto_pipeline_complete` | orchestrator; coordinator создаёт leaf через `TaskStore.create(...)` + `item["plan"]`, `status="planned"` | dashboard #71 через `TaskStore.list()`, orchestrator, coordinator | Совместимо по схеме; `TaskStore.list()` существует (`ai_team/task_store.py:742`) |
| `parent_task_id` / `child_task_ids` | dashboard читает ключи `parent_task_id`, `parent_id`, `parentTaskId` (`progress_dashboard.py:1340`) | — | **Разрыв:** coordinator пишет только `coordinator_plan_id`, `coordinator_subtask_id`, `coordinator_role`, `coordinator_workflow`, `coordinator_parent_plan` (`team_coordinator.py:811-815`), не `parent_task_id` → parent/child не отображается (P2-01) |
| `status="cancelled"` | TaskStore допускает (`task_store.py:25`), orchestrator terminal-набор `watch_task` — нет (`ai_team_orchestrator.py:3780`) | dashboard | **Разрыв:** coordinator `cancel()` не переводит leaf в `cancelled`, `abort()` только убивает процесс (P1-07) |
| Переходы TaskStore → события | `TaskStore._emit_transition_events` пишет `task.created/started/stage_started/stage_completed/stage_failed/failed/paused/resumed/completed` в `<TaskStore dir>/runtime/events.jsonl` | dashboard, runtime_monitor | Совместимо; но покрытие статусов неполное (см. 5.3) |

### 5.2 Журналы событий

| Журнал | Путь | Кто пишет | Кто читает |
|---|---|---|---|
| Task runtime journal | `<TaskStore.directory>/runtime/events.jsonl` (XDG state) | TaskStore transitions, orchestrator `router.*`, `worker.*` | Telegram controller, dashboard #71 (`ProgressBoard.events`) |
| Coordinator journal (#72) | `<repo>/.ai-team-coordinator/runtime/events.jsonl` | `EventPublisher` (#72) | `EventPublisher.replay/events_for_task/verify_chain`, coordinator CLI |
| ModelEvents (#73) | опциональный JSONL (`ModelEventBus(path)`) + in-process callbacks | SmartModelManager | `TelegramModelEventBridge` (по callback), внешних потребителей нет |

**Вывод:** #72 и #71 работают с **разными** журналами; события координатора (`task.dispatched`, `task.blocked`, `agent.*`, `task.partially_completed`, `task.cancelled`) не попадают в журнал, который читает dashboard. `EventPublisher` создаётся с `directory=.ai-team-coordinator/runtime` по умолчанию (`coordination_events.py:152`), тогда как controller/dashboard используют `TaskStore(root).directory` (`telegram_controller.py:745-746`).

### 5.3 Типы событий: кто что понимает

| Тип | Источник | `#71 _derive_stages` | `#72 EVENT_TYPES` |
|---|---|---|---|
| `task.created`, `task.started` | TaskStore | понимает | `task.created` да; `task.started` **нет** |
| `task.stage_started/completed/skipped/failed` | TaskStore | понимает | нет |
| `task.failed`, `task.completed` | TaskStore/coordinator | понимает | `task.completed` да; `task.failed` **нет** |
| `task.queued`, `task.dispatched`, `task.blocked`, `task.retrying`, `task.recovered` | #72 | **не понимает** | да |
| `task.partially_completed`, `task.cancelled` | #72 | **не понимает** (нет перехода в `done`) | да |
| `agent.started/progress/waiting/completed/failed/stopped` | #72 / TaskStore / orchestrator | **не понимает** для стадий | да (кроме `task.started/failed`) |
| `router.completed/failed` | orchestrator | для usage не используется (см. 5.4) | нет |

Это не только косметика: для `partially_completed`/`cancelled` dashboard не завершает стадии, а `task.blocked` от координатора не виден в карточке leaf-задачи (P1-08).

### 5.4 Router usage ↔ #71 ↔ #73

| Источник | Поля | Потребитель | Замечание |
|---|---|---|---|
| `router-usage.json` (`llm_router.BudgetLedger`) | `task_id`, `role`, `provider` (только `gemini`/`openrouter` или `catalog_provider=True`), `model`, `tokens`, `status`, `at` | `progress_dashboard.read_usage_ledger` | `cached_tokens` **никогда не пишется** `llm_router.py` (grep: 0 вхождений) → dashboard всегда «Нет данных» по cached |
| Event journal `router.completed` (orchestrator, `.codex/...:963`) | payload: `agent`, `provider`, `model`, `attempts`, `total_tokens`; top-level `task_id` | `runtime_monitor` (`cached_tokens`, `total_tokens`) | `cached_tokens` в payload отсутствует; `runtime_monitor` и dashboard считают usage из **разных** источников |
| `QuotaLedger` (#73) | SQLite в XDG `ai-team/model-manager` | SmartModelManager | отдельный учёт; Router бюджет по-прежнему применяется внутри `ModelRouter.generate` (не обходится) |
| `ModelEventBus` (#73) | `model.selected/switched`, `quota.exhausted`, ... | `TelegramModelEventBridge` | dashboard НЕ подписан; «нейтральный progress_event» определён только в #73 (`model_events.py:170`), в #71 такого API нет |

Оркестратор уже передаёт `task_id` в `ModelRouter.generate` (`.codex/tools/ai_team_orchestrator.py:753,798,814`), поэтому тезис PR #71 «Router usage может не содержать task_id» для основного пути устарел; проблема остаётся для непокрытых путей и для `cached_tokens`.

### 5.5 #73 ↔ существующий Router: граница и guards

- `SmartModelRouterAdapter.complete()` → `ModelRouter.generate(role, prompt, system, max_output_tokens=..., required_capabilities=..., allow_paid=..., project_id=..., task_id=..., messages=..., tools=...)` — сигнатура совпадает с `llm_router.py:1334-1339`.
- `_narrow_config` задаёт `roles[role] = [route]`, `limits.max_fallbacks=0`, `limits.retry_attempts=0` — ключи существуют (`llm_router.py:83-84,1435-1436`).
- `_assert_approvable` вызывает `router_policy.confirmed_free_route` и `approved_paid_routes` — совпадает с фактическими API (`router_policy.py:20,117`); fail-closed при отсутствии подтверждения.
- Cooldown/сброс — общие функции `ai_team.router_cooldowns` (`mark_route_failed`, `route_retry_at`, `mark_route_network_failed`); сигнатуры совпадают (`router_cooldowns.py:147,163,181`).
- **Двойной учёт cooldown:** ModelRouter сам помечает неуспешный маршрут (`llm_router.py:1745-1782`), затем менеджер помечает его ещё раз (`smart_model_manager.py:745-765`) → один 429 даёт 120s вместо 60s (P1-09, repro `repro_cooldown_double_mark.py`).
- **Ограничение:** `ModelRouter.generate` для legacy-провайдеров (`gemini`/`openrouter`) отклоняет любой маршрут при `tools`/`vision` («capabilities are not verified in the legacy catalogue», `llm_router.py:1452-1460`). Адаптер добавляет `tools`/`vision` при их наличии → для legacy-маршрутов с инструментами/картинками вызов будет отклонён Router-ом. Это не регрессия PR #73 (поведение main), но интеграционный gate: wiring #73 в агентный tool-loop потребует решения по legacy-провайдерам.
- **Wiring отсутствует:** ни dispatcher, ни orchestrator, ни Telegram controller не импортируют `smart_model_manager`, `router_adapter`, `telegram_model_bridge`, `model_cli` (grep по репозиторию — только тесты). #73 — изолированная библиотека.

### 5.6 #70 ↔ orchestrator / Planner

- Оркестратор вызывает `format_profile(profile, max_chars=18000, query=item.get("request",""))` (`.codex/tools/ai_team_orchestrator.py:2299`) — то есть v2-рендерер **уже** подключён как default-выход `format_profile`, и `query` передаётся. Утверждение PR #70 «Planner не подключён» неточно: подключение идёт через существующий вызов, без нового tool call.
- Legacy-профили (без `files[]`) рендерятся (тесты `test_project_intelligence_v2.py` + наш прогон 21 passed).
- Но v2 удалил заголовок `Кандидаты по тексту задачи (эвристика, подсказки для проверки):`, который был в `main` (`project_intelligence.py:749` до PR) и который проверяет тест, добавленный #69 → P1-01.

### 5.7 #72 ↔ coordination/ (PR #46 / #75)

- На `main` (`7c800d5`) каталога `coordination/` **нет**; `CoordinationAdapter.available()` = False, проверка защищённых путей остаётся fail-closed (`report()` → `registry_available: False`).
- Проверка на копии реального `coordination/state.json` из ветки PR #46 (`ddb1cfa`): адаптер читает `tasks[].allowed_scope/forbidden_scope/assignee/lock/status`, `ownership[].resource/owner`, `main.sha` — **схема совпадает**; `check_write` для `coordination/state.json` → False, для `ai_team/project_intelligence.py` → protected floor.
- Семантика `check_write` имеет fail-open дефект (P1-06), проявляющийся именно при активном реестре.

### 5.8 P-09 / делегирование

- `HarnessChildAgent` / `UnavailableHarnessChild` присутствует (`ai_team/agent_dispatch.py:368`) и **не** даёт ложного результата; вызов завершается `DispatchError`.
- Полноценная Hermes subagent delegation не реализована; реальный исполнитель — `OrchestratorWatchBackend` (отдельный процесс `watch <task_id>`), что соответствует заявлению PR #72. **NOT VERIFIED** live (использовался mock watch в тестах).

---

## 6. Дефекты

### P1-01 — #69 × #70: удалён существующий output-заголовок `format_profile`

- **Владелец:** GPT-3 (PR #70); пересечение с тестом GPT-1 (PR #69).
- **Файлы:** `ai_team/project_intelligence.py` (v2 `format_profile_v2`, `РАНЖИРОВАННЫЕ ФАЙЛЫ` на строке 1695); `tests/test_project_intelligence.py:154`.
- **Симптом:** `ProjectIntelligenceTests.test_symbol_ranking_and_limit_warnings_are_preserved` падает на integrated tree: `AssertionError: 'Кандидаты по тексту задачи' not found in ...`.
- **Доказательство:** на PR #69 alone `tests/test_project_intelligence.py` → **7 passed**; на PR #70 файл теста не изменён (теста нет); в combined — **1 failed, 21 passed**. `repro_pr70_label.py` → `has_legacy_label: False, has_v2_ranking: True`.
- **Причина:** main-рендерер выводил секцию `Кандидаты по тексту задачи (эвристика, подсказки для проверки):` (`project_intelligence.py:749` в main); v2 заменил её на `РАНЖИРОВАННЫЕ ФАЙЛЫ (задача: ...)`.
- **Рекомендация:** в v2 сохранить legacy-заголовок (как строку-алиас/section label) либо согласованно обновить тест #69; решение по контракту — за GPT-2: предпочтительно сохранить заголовок, чтобы не менять поведение, видимое Planner-промпту.

### P1-02 — #72: `EventPublisher.replay/events_for_task/verify_chain` слепнут после первых 1000 записей журнала

- **Владелец:** GPT-5 (PR #72).
- **Файлы:** `ai_team/coordination_events.py:197-199` (`replay` → `read_events(after_id=0, limit=limit*3)`), `ai_team/runtime_monitor.py:210-212` (`read_events` режет `limit` до 1000).
- **Симптом:** после 1202 записей в журнале `replay(limit=1000)` возвращает только запись id=1; `events_for_task("task-0001-test")` → `['task.created']`; терминальное `task.completed` (id 1202) невидимо; `verify_chain` возвращает `[]` (ложно «цепочка цела»).
- **Доказательство:** `repro_coord_replay.py` → `published journal ids: 1 1202 / replay returned: 1 max journal id: 1 / events_for_task: ['task.created']`.
- **Влияние:** аудит/idempotency/replay на длинных сессиях перестаёт видеть новые события; это ломает заявленную «replay/проверка цепочки» и делает verify_chain бесполезным после ~1000 событий.
- **Рекомендация:** курсор по last id с пагинацией (loop `read_events(after_id=...)` до исчерпания) вместо чтения с 0; для `verify_chain` учитывать `prev_event_id` и не ограничиваться первыми 1000; добавить регрессию >1000 событий.

### P1-03 — #71: ручная задача в статусе `reviewed` показывает финальную карточку «Завершена», но 6/7 этапов и 86%

- **Владелец:** GPT-4 (PR #71).
- **Файл:** `ai_team/progress_dashboard.py:876` — `if status == "completed" or status == "reviewed" and task.get("auto_pipeline_complete") is True:` (приоритет `or`/`and`).
- **Симптом:** `reviewed` без `auto_pipeline_complete` (штатный результат ручного pipeline) → `outcome=completed`, `is_final=True`, `percent=86`, `note='Этапы завершены: 6/7'`, стадия `done` остаётся `pending`; в карточке «Статус: Завершена» и «Этапы: 6/7 завершено».
- **Доказательство:** `repro_dashboard_states.py` (реальные записи `TaskStore.create/save`, не синтетика): вывод выше.
- **Рекомендация:** явные скобки/отдельная ветка для терминального `reviewed` без auto-pipeline-complete; закрывать `done` (или не помечать `is_final`), согласовать с `_compute_progress`; regression-тест на manual-reviewed без событий.

### P1-04 — #71: `planned` авто-задача показывает 100% «Все этапы завершены» и текущий этап «Получение задания»

- **Владелец:** GPT-4 (PR #71).
- **Файлы:** `ai_team/progress_dashboard.py:1000` (`percent = completed / total * 100`, где `total = len(visible_stages)`), fallback текущего этапа `current = "intake"` в `_derive_stages`.
- **Симптом:** задача `status="planned"`, `auto_pipeline=True` (исполнение ещё не началось): `outcome=partial`, `is_final=False`, но `percent=100`, note «Все этапы завершены», в карточке «Текущий этап: Получение задания».
- **Доказательство:** `repro_dashboard_states.py` → «Авто задача: status=planned outcome=partial is_final=False percent=100 note='Все этапы завершены'»; `card: 📍 Текущий этап: Получение задания`.
- **Влияние:** ложный сигнал прогресса/этапа — ровно тот класс, который запрещён acceptance criteria #76 п.4.
- **Рекомендация:** для не-терминальных задач не показывать 100% (или считать по полному набору применимых этапов / показывать «План готов, ожидает выполнения»); текущим этапом считать последний завершённый/следующий ожидаемый, но не `intake`.

### P1-05 — #72: состояние координатора пишется внутрь рабочего дерева репозитория и не игнорируется git

- **Владелец:** GPT-5 (PR #72).
- **Файлы:** `ai_team/team_coordinator.py:378`, `ai_team/agent_dispatch.py:416,669`, `ai_team/coordination_events.py:152` — default `root / ".ai-team-coordinator"`; `.gitignore` не содержит этот путь.
- **Симптом:** `TeamCoordinator(root)` создаёт `.ai-team-coordinator/{plans,runs,dispatch,runtime,logs}` внутри репо; после первой записи `git status --porcelain` → `?? .ai-team-coordinator/`; `git check-ignore` exit 1.
- **Доказательство:** `repro_coord_state_dir.py`.
- **Влияние:** нарушает AGENTS.md (состояние AI TEAM должно быть в `${XDG_STATE_HOME}/ai-team`); пачкает baseline (`git_status_paths`/`hash_dirty_paths`) и создаёт риск захвата runtime-логов/планов в изменения задач и коммиты. В tests не видно, т.к. используются временные репозитории.
- **Рекомендация:** перенести state_dir по умолчанию в XDG (`ai-team/orchestrator/<digest>/coordinator` или `ai-team/coordinator`), оставив явный `--state-dir`; либо (если продуктовое решение иное) добавить `.ai-team-coordinator/` в `.gitignore` — но это shared-файл, нужен handoff GPT-2.

### P1-06 — #72: `CoordinationAdapter` fail-open на done-задаче с широким scope

- **Владелец:** GPT-5 (PR #72).
- **Файл:** `ai_team/coordination_adapter.py:175-188` (комментарий «Prefer the narrowest allowed scope», но `min(len(pattern))` выбирает **самый короткий** шаблон = самый широкий), `check_write` возвращает `allowed` для done-задачи до проверки остальных задач.
- **Симптом:** fixture B: `done` задача с `ai_team/**` + `in_progress` задача с `ai_team/foo.py` → `check_write("ai_team/foo.py")` → `allowed=True, basis='task done; scope archived', task=OLD-1` (активный владелец проигнорирован). Fixture A показывает, что выбирается более широкий scope (`ACTIVE-2`).
- **Доказательство:** `repro_adapter_scope.py`.
- **Влияние:** governance-проверка «чужих» путей может разрешить запись в файл активной задачи; это защитный слой, на который опирается координатор.
- **Рекомендация:** выбирать самый узкий (специфичный) scope: для точных путей приоритет выше `/**`, при равенстве — активная/не-done задача; проверять **все** задачи, покрывающие путь; done-задача не должна перекрывать активную.

### P1-07 — #72: `cancel()` не фиксируется в TaskStore — отмена не durable

- **Владелец:** GPT-5 (PR #72).
- **Файлы:** `ai_team/team_coordinator.py:1661-1680` (только `runtime["cancelled"]=True` + `dispatcher.abort`), `ai_team/agent_dispatch.py:881-891` (`abort` убивает процесс и снимает in-memory handle, но не меняет `TaskStore`).
- **Симптом:** leaf-задача отменённого плана остаётся в TaskStore в последнем записанном статусе (`executing`/`planned`) без `cancelled`, хотя TaskStore допускает `cancelled` (`task_store.py:25`). Dashboard будет показывать её как выполняющуюся/запланированную; повторный `watch-all`/`resume` может подхватить запись (для `planned`+`auto_pipeline` или `interrupted`) и перезапустить отменённую работу. После рестарта координатора `dispatcher._active` пуст, поэтому `abort()` вернёт `False` и уже запущенный `watch`-процесс не будет остановлен вовсе. Live-проверка не выполнялась (нет реального watch-процесса), но код-путь однозначен; тест `test_coordinator_pause_resume_and_cancel` проверяет только snapshot координатора.
- **Рекомендация:** в `abort`/`cancel` атомарно (под task lock) переводить leaf в `cancelled` с причиной/временем, либо фиксировать `pause_requested` + терминальный статус; regression-тест «после cancel TaskStore leaf = cancelled, повторный dispatch/watch его не берёт».

### P1-08 — #71 × #72: разные журналы и несовместимые типы событий — координатор невидим для dashboard

- **Владелец:** GPT-5 (журнал/события) + GPT-4 (отображение), решение по единому контракту — GPT-2.
- **Файлы:** `coordination_events.py:152` (`.ai-team-coordinator/runtime`), `telegram_controller.py:745-746`/`progress_dashboard.py` (`TaskStore(dir)/runtime`), `progress_dashboard.py:659-695` (распознаваемые типы), `coordination_contracts.py:47-73` (`EVENT_TYPES`).
- **Симптом:** события #72 `task.dispatched`, `task.blocked`, `task.partially_completed`, `task.cancelled`, `agent.*` пишутся в другой файл и/или не распознаются `_derive_stages`; `task.partially_completed`/`task.cancelled` не переводят стадии в завершённые; plan-level события (`task_id=plan.id`) не соответствуют ни одной задаче TaskStore.
- **Доказательство:** статический анализ путей/типов (раздел 5.2–5.3); см. также P2-02.
- **Рекомендация:** один канонический журнал (`TaskStore(dir)/runtime`) и один словарь типов; координатор должен эмитить совместимые типы либо dashboard должен их понимать; plan-level агрегаты — отдельной сущностью/префиксом, не раздувая per-task журнал.

### P1-09 — #73: двойной учёт cooldown при работе через `SmartModelRouterAdapter`

- **Владелец:** GPT-5 (PR #73); решение о едином владельце cooldown-учёта — GPT-2.
- **Файлы:** `llm_router.py:1745-1782` (ModelRouter сам вызывает `mark_route_failed`/`mark_route_network_failed` на transient/uncertain/network); `ai_team/smart_model_manager.py:745-765` (менеджер повторно вызывает `mark_route_failed` для 429 и `mark_route_network_failed` для сетевых сбоев); `ai_team/router_cooldowns.py:128` (`60s * 2^(failures-1)`).
- **Симптом:** один реальный HTTP 429 через адаптер даёт `failures=2` → cooldown **120s вместо 60s**; сетевые сбои аналогично удваиваются; повторные ошибки быстрее достигают потолка 24h. Это меняет защищённое поведение cooldown/retry, которое PR #73 обещает «не менять».
- **Доказательство:** `python docs/night/repro/repro_cooldown_double_mark.py` → `router calls: 1`, `exception: RouteUnavailable no_eligible_model`, `cooldown from now: 120.0 seconds (expected 60 for one 429)`. 45 тестов #73 используют fake runner, реальный путь ModelRouter→manager не покрывают.
- **Рекомендация:** единственный владелец учёта cooldown на путь вызова (либо ModelRouter, либо manager — не оба); например, manager не вызывает `mark_route_failed`, если runner уже сообщил `retry_at`/cooldown, либо адаптер вызывает ModelRouter с флагом «не записывать cooldown». Regression-тест на один 429 через реальный (mock-transport) ModelRouter.

### P2-01 — #71 × #72: parent/child не работает для leaf-задач координатора

- **Владелец:** GPT-5 (запись `parent_task_id` в leaf) + GPT-4 (fallback на `coordinator_parent_plan`).
- **Доказательство:** `_create_leaf` (`team_coordinator.py:809-816`) не пишет `parent_task_id`/`parent_id`; dashboard ищет только `parent_task_id/parent_id/parentTaskId` (`progress_dashboard.py:1340-1346`).
- **Рекомендация:** добавить `parent_task_id = plan.root_task_id` (или `plan.id`) в leaf-запись; dashboard — читать `coordinator_parent_plan` как fallback.

### P2-02 — #72: несогласованный `task_id` в событиях `task.blocked` и слабая `verify_chain`

- **Владелец:** GPT-5.
- **Файлы:** `team_coordinator.py:1186,1196` — `task_id=subtask_id` (не `leaf_id`, leaf ещё не создан); `coordination_events.py:220-230` — `actual` вычисляется, но не используется; проверяется только существование predecessor.
- **Влияние:** per-task цепочка/аудит для leaf не содержит причины блокировки; `verify_chain` не обнаруживает неверный `prev_event_id`, если id существует.
- **Рекомендация:** для plan-level блокировок использовать отдельный тип/явный `data.leaf_task_id=null`; в `verify_chain` сравнивать ожидаемый `prev_event_id` с фактическим предыдущим событием задачи.

### P2-03 — #69/#71: `cached_tokens` — поле, которое никто не пишет

- **Владелец:** GPT-1 (runtime_monitor/metrics) + GPT-4 (dashboard), решение — GPT-2.
- **Доказательство:** `llm_router.py` не содержит `cached`; `router.completed` payload (`.codex/tools/ai_team_orchestrator.py:960-967`) содержит `provider, model, attempts, total_tokens`, но не `cached_tokens` и не `tokens`; `runtime_monitor.py:788` и `progress_dashboard.py:424` читают `cached_tokens`. Тест `tests/test_runtime_monitor.py:204` подставляет событие с `cached_tokens` вручную.
- **Влияние:** P1-F «per-model cached-token aggregation» и колонка cached в dashboard работают только на синтетических событиях; в реальном трафике всегда «Нет данных». Это не регрессия, но недоказанная заявка PR #69/унаследованная неполнота.

### P2-04 — #73: `progress_event`/`ModelEventBus` не подключены к dashboard, «нейтральный контракт» отсутствует в #71

- **Владелец:** GPT-5 (PR #73) + GPT-4 (PR #71), wiring — GPT-2.
- **Доказательство:** `model_events.py:170` определяет `progress_event` внутри #73; в `progress_dashboard.py` нет импорта/функции `progress_event`, `ModelEventBus` нигде не создаётся вне тестов; `TelegramModelEventBridge` принимает `sender` и рендерит собственный plain-text, не формат карточек dashboard. `grep progress_event ai_team/` — только `model_events.py`, `telegram_model_bridge.py`, тесты.
- **Влияние:** смена модели SmartModelManager не появится в карточках агентов dashboard (dashboard берёт модели только из `router-usage.json`), пока не будет отдельного wiring; заявление PR #73 об «alignment with the neutral Progress Dashboard contract» не подтверждается кодом #71.

### P2-05 — Флейк watch-тестов оркестратора (pre-existing на main)

- **Владелец:** GPT-1 (orchestrator tests) / GPT-4 (QA).
- **Файлы:** `tests/test_ai_team_orchestrator.py` — `patch.object(team.time, "sleep")` патчит **глобальный** `time.sleep`; `project_root()` вызывает `subprocess.run(..., timeout=10)`, чей `Popen.wait` вызывает `time.sleep(0.05)` при опросе; тест падает на `sleep.assert_not_called()`.
- **Доказательство:** на main два прогона одного теста: fail → pass; полный baseline main упал на `test_watch_waits_for_cooldown_before_resuming`, полный integrated — на `test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears`; в изоляции падение плавает по subTest.
- **Рекомендация:** патчить `time.sleep` только в модуле оркестратора (или передавать sleep-функцию), либо не полагаться на `assert_not_called` при вложенных subprocess с timeout; не связано с PR #69–#73.

### P2-06 — Информационно: #70 уже подключён к Planner, вопреки примечанию PR

- Оркестратор уже передаёт `query=item.get("request","")` в `format_profile` (`.codex/tools/ai_team_orchestrator.py:2299`). Отдельный wiring не требуется; требуется только исправление P1-01. Владелец: GPT-3/GPT-2 (документация).

### P2-07 — #73: `_narrow_config` перечитывает конфиг с диска на каждый вызов

- `ai_team/router_adapter.py:165` (`_narrow_config`) вызывает `_load_base_config()` каждый раз; `_base_config_or_load` (`:187`) не используется. Не дефект корректности, но лишний I/O на каждый модель-вызов; рекомендуется кэшировать base config. Владелец: GPT-5.

### P2-08 — #72: `CoordinationAdapter` default `actor="GPT-6"`

- `coordination_adapter.py:132` — косметика/риск неверного actor в отчётах при использовании по умолчанию; рекомендуется обязательный actor. Владелец: GPT-5.

### P2-09 — #72: документация обещает запуск `coordination/validate.py`, код его не вызывает

- **Владелец:** GPT-5 (PR #72); учесть GPT-1 (#75/#46).
- **Файлы:** `docs/COORDINATOR.md:33,55` («reads `state.json` and runs the existing `validate.py` read-only»); `ai_team/coordination_adapter.py` — `grep validate` даёт только слово в docstring, вызовов `validate.py`/`subprocess` нет.
- **Влияние:** при наличии `coordination/state.json` адаптер доверяет любому валидному JSON (`available()` = dict); невалидный реестр (дубли владельцев, битые locks, несогласованные scope) не отклоняется, хотя документация заявляет обратное. Для #46/#75 это значит, что «единый validator» фактически не является частью runtime-проверки координатора.
- **Рекомендация:** либо реально вызывать `coordination/validate.py` read-only (и падать fail-closed при ошибке), либо исправить документацию и явно указать, что проверка не выполняется. Regression-тест с заведомо невалидным `state.json`.

---

### P2-10 — #72 × #69: два независимых диспетчера на одной очереди TaskStore

- **Владелец:** GPT-5 (PR #72) + GPT-1 (watch-all фильтр/приём); решение — GPT-2.
- **Файлы:** `ai_team/team_coordinator.py:764-817` (leaf: `auto_pipeline=True`, `status="planned"`), `ai_team/agent_dispatch.py:430-465` (спавн отдельного `watch`-процесса), `.codex/tools/ai_team_orchestrator.py:3865-3877` (`watch_all_candidates` берёт все `auto_pipeline=True`, `auto_pipeline_complete!=True`, включая leaf-задачи координатора).
- **Влияние:** если в проекте запущен штатный `watch-all`, он видит те же leaf-задачи, что и координатор, и пытается их исполнять (гонка двух диспетчеров; per-task flock предотвращает одновременное выполнение, но один из них получает `LockBusyError`/`busy`). При этом admission/лимиты `watch-all` (P1-E, PR #69) не применяются к путям координатора — координатор запускает до `max_parallel` своих `watch`-процессов независимо. Двойная постановка в очередь и обход единого admission — архитектурная неоднозначность ownership очереди.
- **Рекомендация:** явно развести очереди: либо leaf-задачи координатора помечаются (`coordinator_plan_id` уже есть) и `watch_all_candidates` их исключает, либо координатор использует admission/watch-all как единственный диспетчер; зафиксировать в `docs/COORDINATOR.md` и acceptance gate.

---

## 7. Независимое решение по каждому PR

| PR | Решение | Основание / обязательные условия |
|---|---|---|
| **#69** | **ACCEPT FOR NEXT REVIEW** | Единственный PR, который применяется первым и не имеет собственных дефектов в проверенных срезах. На integrated tree его тесты проходят, кроме флейка P2-05 (pre-existing на main) и пересечения с #70 (P1-01 — ответственность #70). Обязателен merge первым; CI — BLOCKED (billing). |
| **#70** | **NEEDS FIX** | P1-01: удалён заголовок `format_profile`, ломается тест #69 в combined tree. После сохранения legacy-заголовка (или согласованного обновления теста) и зелёного `tests/test_project_intelligence*.py` — ACCEPT FOR NEXT REVIEW. |
| **#71** | **NEEDS FIX** | P1-03 (manual-reviewed 86% при финальной карточке) и P1-04 (planned = 100% + неверный текущий этап) — ложные сигналы прогресса. P2-01/P2-04 — после согласования с #72/#73. После исправлений и regression-тестов — ACCEPT FOR NEXT REVIEW. |
| **#72** | **NEEDS FIX** | P1-02 (replay >1000), P1-05 (state внутри repo), P1-06 (fail-open adapter), P1-07 (cancel не durable), P1-08 (разные журналы/типы); P2-01/P2-02/P2-10. P-09 корректно не заявлен. Merge до исправлений не рекомендуется: координатор — governance-слой. |
| **#73** | **ACCEPT FOR NEXT REVIEW (библиотека, НЕ включена)** | 45/45 тестов, границы Router Policy/paid guards проверены кодом и тестами; нет runtime wiring, поэтому merge безопасен как изолированная библиотека. Включение в runtime — отдельный gate после `docs/GPT2_INTEGRATION_PLAN.md §5` (mock smoke: 2 free + 1 paid, quota fallback, 401 без paid switch, shared quota concurrency, restart recovery) и исправления **P1-09** (двойной cooldown). P2-04/P2-07/P2-08 — до wiring. |

Merge не выполнялся ни для одного PR. Решение не отменяет обязательные условия AGENTS.md Part-7 §10 (CI, независимое review, отсутствие конфликтов и т.д.).

---

## 8. Рекомендуемый безопасный порядок интеграции и gates

1. **#69** → merge первым (база). Gate: полный suite без новых падений; P2-05 (флейк) зафиксирован как известный, не блокирующий; CI — BLOCKED (billing), локальные проверки приложены.
2. **#70** после P1-01 → gate: `tests/test_project_intelligence.py tests/test_project_intelligence_v2.py` зелёные **вместе** с #69; повторный `repro_pr70_label.py` → `has_legacy_label: True`.
3. **#71** после P1-03/P1-04 → gate: `tests/test_progress_dashboard.py` + новые regression-тесты на manual-reviewed и planned-auto; `repro_dashboard_states.py` показывает согласованные проценты/этапы.
4. **#72** после P1-02/P1-05/P1-06/P1-07 и решения по P1-08 → gate: regression >1000 событий; state в XDG (или .gitignore через handoff); cancel → TaskStore cancelled; adapter fail-closed fixtures; после merge #46/#75 — прогон адаптера на реальном `coordination/state.json`.
5. **#73** последним (файлы независимы). Gate: 45 тестов + `docs/GPT2_INTEGRATION_PLAN.md §5` smoke на mock-провайдерах + исправление P1-09 (двойной cooldown); без live-вызовов. Runtime wiring — отдельная задача GPT-2/GPT-5.
6. Все merge — только при зелёном обязательном CI (сейчас BLOCKED billing) и независимом review; порядок не заменяет эти требования.

---

## 9. NOT VERIFIED

- Реальные прогоны Codex/Router, `OrchestratorWatchBackend` с настоящим `watch`-процессом и живыми задачами — не выполнялись (только mock watch в тестах #72).
- Live LLM-провайдеры, платные API, Telegram-команды, Android/Termux, физический reboot — не выполнялись.
- GitHub Actions — BLOCKED / UNAVAILABLE (billing); зелёный локальный suite не заменяет обязательный CI.
- Портал/квота DeepSeek — NOT VISIBLE; процент не измерен.
- Hermes subagent delegation / harness child agents — не реализованы (P-09 open), проверено только наличие `UnavailableHarnessChild`.
- Реальный E2E сценарий #73 `SmartModelRouterAdapter` через живой `ModelRouter` с реальными провайдерами — не выполнялся; проверены только сигнатуры/guards и mock-тесты.
- Влияние удалённого заголовка #70 на промпты реального Planner не измерялось live (только тест/рендер).
- P1-07 (cancel) доказан по коду и отсутствию записи в TaskStore; live-перезапуск `watch-all` не выполнялся.

---

## 10. Что передаётся владельцам

| Владелец | Задачи |
|---|---|
| GPT-3 (PR #70) | P1-01: вернуть/сохранить legacy-заголовок `format_profile` или согласовать изменение теста с GPT-1; P2-06 — поправить примечание о Planner wiring. |
| GPT-4 (PR #71) | P1-03, P1-04 + regression-тесты; P2-01 (fallback parent), P2-04 (приём model events) — после решения GPT-2 по контракту; P2-03 (cached) совместно с GPT-1; P2-05 (флейк) с GPT-1. |
| GPT-5 (PR #72, #73) | P1-02, P1-05, P1-06, P1-07, P1-08 (журнал/типы), P1-09 (двойной cooldown), P2-01 (parent в leaf), P2-02, P2-04, P2-07, P2-08, P2-09, P2-10. #73 — подготовить mock smoke по §5 плана. |
| GPT-1 (PR #69) | P1-01 со стороны теста (согласование с GPT-3), P2-03 (cached_tokens: продюсер в llm_router/orchestrator или убрать заявку), P2-05 (флейк watch-тестов), P2-10 (исключить leaf-задачи координатора из `watch_all_candidates` или согласовать единый admission). |
| GPT-2 | Решение по контракту: единый журнал/типы событий (P1-08), судьба legacy-заголовка (P1-01), приоритеты исправлений и порядок merge; координация #74; ветка/PR с этим документом. |

Связанные issue: #76 (этот отчёт), #74 (общая приёмка миссии), #75/#77/#78/#79/#80 — по владельцам.
