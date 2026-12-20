# Статус автономной разработки AI TEAM

Документ фиксирует **фактическое** состояние на 2026-12-19 (ветка
`arena/2d8a206c-ai-team`; PR #28 СЛИТ → `e769b59`, PR #29 (Vision 1.0) СЛИТ →
`78cb606`, CI main зелёный; веха AUTONOMY 2.0 + VISION 1.1 — см. §1).
Это исторический snapshot этапа AUTONOMY 2.0 на 2026-12-19; актуальный статус текущей ветки ведётся в `docs/ARENA_CONTINUATION_STATUS.md`. В колонке «Статус» ниже используются строго 6 разрешённых статусов: IMPLEMENTED, UNIT TESTED, CI VERIFIED, INTEGRATION TESTED, DEVICE VERIFIED и PRODUCTION READY. Исторические детали слияния PR и номера CI-run перенесены в колонку «Основание»: локальные unit- и CI-проверки сами по себе не доказывают работу на Android или в production (`DEVICE VERIFIED=нет`).

## 1. Состояние этапов (исторический снимок AUTONOMY 2.0 на 2026-12-19)

Статусы в колонке «Статус» — только из шести строгих значений: IMPLEMENTED, UNIT TESTED, CI VERIFIED,
INTEGRATION TESTED, DEVICE VERIFIED, PRODUCTION READY.

| Этап | Статус | Основание |
|---|---|---|
| A. Инвентаризация и замечания PR | CI VERIFIED | Durable inbox, backoff+`retry_after`, menu/registry fixes, README pin; CI PR #28 на `main` зелёный (`50513107394`, 3.11/3.12/3.13), PR #28 влит в `main` (`e769b59`) |
| B. Termux service (состояние AUTONOMY 2.0) | UNIT TESTED | `./scripts/ai-team-service` (start/stop/restart/status/logs/doctor/install-autostart), cooperative stop, ротация логов; реального запуска на Android не было — `DEVICE VERIFIED=нет` |
| C. GitHub (этап 1: `gh` CLI) | UNIT TESTED | Реестр проектов, «📁 Репозитории», безопасные git-чтения, PR-списки; `gh` в тестах замокан (CI VERIFIED на историческом PR #29) |
| D. Tool Calling | UNIT TESTED | Единый контракт сообщений, нормализация `tool_calls`, Agent Tool Runtime, этапы A–G, лимиты/аудит; readiness-сценарий проверен на mock-провайдере через реальный `ModelRouter` (CI VERIFIED на `main` по PR #29) |
| E. Автономная разработка | UNIT TESTED | Checkpoint = TaskStore + `runtime_monitor`; Telegram-контролы start/pause/resume/stop/backlog/current/history/resources/limits |
| Part-7 безопасность/финансы/git | UNIT TESTED | Paid-guard до диспетчеризации, узкая агентская политика AGENTS.md, профили согласованы |
| F. Vision 1.0 (изображения) | UNIT TESTED | `ai_team/attachments.py` (приватный стор), vision-gate, Telegram-интейк photo/document, CLI; PR #29 влит в `main` (`78cb606`, CI run `50568084711` зелёный — исторический CI VERIFIED на `main`); живой e2e с vision-моделью не выполнялся |
| AUTONOMY 2.0 Part A (O3 — Tool Runtime в plan/run) | UNIT TESTED | `run_stage_tool_loop`, `--research {auto,tools,off}`, честный текстовый fallback, пред-исследование execute, 13 тестов `test_stage_tool_research.py` (CI VERIFIED на `main` по слитому milestone) |
| AUTONOMY 2.0 Part B (O6 — зависшие workers) | UNIT TESTED | Реестр workers, heartbeat, lock, `reconcile_task_workers` (`interrupted`/`worker.recovered`), вызов из dispatcher, dashboard; 14 тестов `test_worker_recovery.py` |
| VISION 1.1 (доступность моделей) | UNIT TESTED | `ai-team vision status [--probe]` без сети по умолчанию (вывод команды `VISION_STATUS`: `READY` / `NOT_CONFIGURED` / `VISION_UNAVAILABLE` — это строки CLI, не статусы проекта), строка `Vision:` в Telegram, 10 тестов в `test_vision_cli.py` |
| MILESTONE 2.1 «AUTONOMOUS QUALITY ENGINE» | CI VERIFIED | Tester + Reviewer с `Tool Runtime`, gate `APPROVE`↔TESTER, лимит 2 цикла, snapshot-инвалидация, `ai-team acceptance` (16 офлайн-чеков); этот этап вошёл в `origin/main` (`f11c237` через PR #32) и проверен CI `main` |

Пункты, для которых код не написан (этап 2 «GitHub App», VPS/remote executors), статуса из этих 6 не имеют:
GitHub App этап 2 остаётся планом (см. ниже и `docs/GITHUB_INTEGRATION.md`).

## 2. Открытые задачи

### O1. Реальный запуск на устройстве Android (Termux)
- **Проблема**: 24/7-поведение (wake-lock, Termux:Boot, убийство фонового
  процесса прошивкой) проверяемо только на устройстве.
- **Доказательность**: код и тесты сервиса зелёные локально и в CI;
  `doctor` проверяет окружение на месте.
- **Что даст прогон**: фактическая проверка на устройстве для возможной отметки `DEVICE VERIFIED` и автозапуска после перезагрузки (сейчас `DEVICE VERIFIED=нет`).
- **Сложность/риск**: низкая сложность, риск — ограничения конкретного
  устройства (честно документированы).
- **Критерий готовности**: на устройстве: `doctor` без критических
  проблем → `start` → `status` (heartbeat живой) → Telegram отвечает →
  ребут → автозапуск → `stop` корректен.

### O2. Живой tool-loop на бесплатной модели с capability `tools`
- **Проблема**: e2e доказан на mock-провайдере; реальный ответ модели с
  tool_calls не проверялся (в песочнице нет владельческих ключей, платные
  вызовы запрещены).
- **Доказательность**: `tests/test_tool_runtime.py::RouterGlueReadinessTests`
  — реальный ModelRouter + mock `_call`; routing-отказ при отсутствии
  capabilities протестирован.
- **Выгода**: подтверждение на практике, что выбранный бесплатный маршрут
  поддерживает tool calling.
- **Критерий**: один бесплатный маршрут с `tools` → реальный вызов →
  `Result.tool_calls` → цикл завершается финальным текстом; без
  инструментов — явный отказ.

### O3. Авто-включение tool-runtime в stages plan/run — ЗАКРЫТА (2026-12-19)
- CLI-вход `ai-team tools` реализован и протестирован; glue
  `_router_generate_ex` возвращает tool_calls.
- **Доставлено в вехе AUTONOMY 2.0**: общий контекст
  `run_stage_tool_loop` внутри `plan` (исследование ролью planner) и
  `execute` (преflight ролью coder с суженной политикой: без git-мутаций и
  записи файлов), `--research {auto,tools,off}`; каждая итерация пишется в
  `runtime/tool-history.jsonl` (тег task_id/stage), лимиты итераций/вызовов/
  времени/токенов и циклозащита — из существующего Tool Runtime; отказ
  capability маскируется до вызова Router (честный текстовый fallback в
  `auto`, явный отказ в `tools`), ошибки Router проходят как оригинальное
  исключение; регрессионные тесты plan/run зелёные (595 passed).

### O4. Синхронизация `last_sync_at` и checkout-state в реестре — ЗАКРЫТА
- Просмотр «🔍 Состояние» теперь обновляет `branch`, `last_sync_at` и
  `checkout_state` в реестре (атомарная запись, ошибки не ломают вид);
  тест в `TestRepositoryUI.test_repo_state_view_renders`.

### O5. GitHub App (этап 2)
- Только по решению владельца (саморегистрация, минимальные permissions).
  Этап 1 покрывает рабочие сценарии; внедрение не требуется для готовности.

### O6. Мониторинг зависших workers — ЗАКРЫТА (2026-12-19)
- **Доставлено в вехе AUTONOMY 2.0**: per-worker жизненный цикл
  (pid + start_token против переиспользования PID, heartbeat, stage, lock),
  классификация working/slow/stale/dead/interrupted/stuck-dispatcher;
  восстановление по kernel-истине task_lock: lock свободен у активной
  задачи → `interrupted` + `worker_recovery` + событие `worker.recovered`
  (worktree и история сохраняются); lock занят >15 мин → событие
  `worker.hung` не чаще раза в час, задача НЕ валяется и процессы не
  убиваются; dispatcher вызывает reconcile каждый цикл (без двойного
  исполнения), Telegram-dashboard показывает воркеров/heartbeat/причины/
  состояние восстановления, уведомления одноразовые (cursor событий).

## 3. Текущий этап

**MILESTONE 2.1 «AUTONOMOUS QUALITY ENGINE»** доставлен (код+тесты+docs):
независимый Tester/Reviewer с инструментами (A1–A4), ограниченный цикл
исправлений (B1–B4), команда приёмки `ai-team acceptance` (C1–C4),
аудит и закрытие интегрированных stale-PR + документация (D), тесты
Part E. Открытые прежние задачи — O1 (запуск на устройстве), O2 (живой
tool-loop), O5; живые прогоны: `acceptance --live` (только free routes)
и acceptance-сценарий docs/ACCEPTANCE_QUALITY_ENGINE_21.md — на
окружении/устройстве владельца.

## 4. Результаты тестов (последний полный прогон)

```
python scripts/health_check.py → [OK] (14 required files, 77 files syntax)
python -m pytest -q            → 615 passed, 105 subtests passed (повторные прогоны стабильны, 0 warnings)
```

Компонентные: quality-engine 12 + acceptance 8 (MILESTONE 2.1), telegram 75 +
telegram-vision 18, attachments 14, vision-router 13, vision-cli 16,
service 13, tool runtime 36, registry 10, github host 11, orchestrator 62,
stage-tool-research 13, worker-recovery 14, agent-policy docs 4; релизные
регрессии зелёные. CI: перепроверяется GitHub на PR этого milestone
(3.11/3.12/3.13).

Компонентные: telegram 75 + telegram-vision 18, attachments 14,
vision-router 13, vision-cli 16, service 13, tool runtime 36, registry 10,
github host 11, orchestrator 62, stage-tool-research 13, worker-recovery 14,
agent-policy docs 4; релизные регрессии зелёные. CI main на PR #28: 3.11/3.12/3.13 зелёный (`50513107394`); CI
PR #29 (Vision): 3.11/3.12/3.13 — зелёный (run `50568084711`), слит по
Part-7 §10.

## 5. Ограничения (честно)

- **DEVICE VERIFIED и PRODUCTION READY не заявляются**: реального запуска на Android/24/7
  не было (`DEVICE VERIFIED=нет`).
- Codex CLI в песочнице CI не установлен — реальные codex-прогоны
  выполняет владелец; все тесты codex-путей моковые/офлайн.
- Tool-loop на живой модели не прогонялся (см. O2); платные вызовы
  запрещены и не выполнялись нигде.
- **Vision-анализ живой моделью не прогонялся**: в песочнице нет ключей
  Gemini/OpenRouter и сеть ограничена allowlist — тесты vision используют
  mock-провайдер. Готовность Vision 1.0 на живой бесплатной модели
  подтверждается только прогоном docs/VISION_FREE_MODEL_TEST.md
  владельцем; моковые тесты сами по себе готовность НЕ подтверждают.
- GitHub App не реализован (этап 2 по плану).
- VPS/remote executors — вне текущего приоритета (P3), не начаты.
- Инструментов уровней EXTERNAL_MUTATION/HIGH_RISK нет намеренно.

## 6. Следующие действия

1. ~~Vision-PR~~ — ВЫПОЛНЕНО: PR #29 слит по Part-7 §10 после зелёного CI
   3.11/3.12/3.13 (без подмены required CI локальными прогонами).
2. Живой vision-сценарий на бесплатной модели у владельца
   (docs/VISION_FREE_MODEL_TEST.md) — единственный путь к честному
   «Vision работает на живой модели»; перед прогоном —
   `ai-team vision status` (новая команда, без сети).
3. O1/O2 на устройстве владельца (`DEVICE VERIFIED` — только по факту прогона на реальном Android;
   `PRODUCTION READY` — только отдельным решением владельца после длительного наблюдения).
4. Единый сценарий приёмки AUTONOMY 2.0 + VISION 1.1 —
   docs/ACCEPTANCE_AUTONOMY2_VISION11.md (команды + ожидаемые результаты).
5. O5 — по плану владельца.
