# Статус автономной разработки AI TEAM

Документ фиксирует **фактическое** состояние на 2026-12-19 (ветка
`arena/2d8a206c-ai-team`; PR #28 СЛИТ → `e769b59`, PR #29 (Vision 1.0) СЛИТ →
`78cb606`, CI main зелёный; веха AUTONOMY 2.0 + VISION 1.1 — см. §1).
Это исторический snapshot этапа AUTONOMY 2.0 на 2026-12-19; актуальный статус текущей ветки ведётся в `docs/ARENA_CONTINUATION_STATUS.md`. Статусы разделяются строго: IMPLEMENTED, UNIT TESTED, CI VERIFIED, INTEGRATION TESTED, DEVICE VERIFIED и PRODUCTION READY. Формулировка DEPLOYMENT READY удалена: unit/CI проверки сами по себе не доказывают работу на Android, live API или в production.

## 1. Состояние этапов

| Этап | Статус | Основание |
|---|---|---|
| A. Инвентаризация и замечания PR | **CODE COMPLETE + TESTS PASSED** | durable inbox, backoff+retry_after, menu/registry fixes, README pin — 500 passed/91 subtests, CI на PR #28 зелёный до последних коммитов (новые коммиты — после, CI перепроверяется GitHub) |
| B. Termux service (историческое состояние AUTONOMY 2.0) | **IMPLEMENTED + UNIT TESTED**; NOT DEVICE VERIFIED; PRODUCTION READY не заявляется | `./scripts/ai-team-service start/stop/restart/status/logs/doctor/install-autostart`, cooperative stop, логи+ротация, Termux:Boot; **реального запуска на Android не было** |
| C. GitHub (этап 1: gh CLI) | **CODE COMPLETE + TESTS PASSED** | реестр проектов, «📁 Репозитории», безопасные git-чтения, PR-списки, переключение с изоляцией; `gh` в тестах замокан |
| C. GitHub App (этап 2) | НЕ НАЧАТ (по плану) | инструкция саморегистрации у владельца — в docs/GITHUB_INTEGRATION.md |
| D. Tool Calling | **CODE COMPLETE + TESTS PASSED** | единый контракт сообщений, нормализация tool_calls, Agent Tool Runtime, этапы A–G, лимиты/аудит; readiness-сценарий на mock-провайдере через реальный ModelRouter зелёный |
| E. Автономная разработка | **CODE COMPLETE + TESTS PASSED** (контролы и восстановление) | checkpoint = TaskStore + runtime_monitor + этот документ; Telegram-контролы start/pause/resume/stop/backlog/current/history/resources/limits есть; локальная остановка — `service stop` |
| Part-7 безопасность/финансы/git | **CODE COMPLETE + TESTS PASSED** | paid-guard включён до диспетчеризации, AGENTS.md узко разрешён (только этот репозиторий под задание), профили согласованы |
| Слияние PR #28 | **MERGED** → `main` `e769b59` | CI main `50513107394` success; условия Part-7 §10 выполнялись на момент слияния |
| F. Vision 1.0 (изображения) | **CODE COMPLETE + TESTS PASSED** (локально) | `ai_team/attachments.py` (приватный стор), vision-gate в Router/адаптере, Telegram-интейк photo/document + caption/текст-сценарии, `vision`/`attachments` CLI, инструмент `task_attachments`; 555 passed/105 subtests (стабильно, health_check OK); **живой e2e с реальной vision-моделью в песочнице не выполнялся** (нет ключей/сеть) — сценарий подготовлен в docs/VISION_FREE_MODEL_TEST.md; PR #29 слит в `main` `78cb606` после зелёного CI по Part-7 §10 |
| AUTONOMY 2.0 Part A (O3 — Tool Runtime в plan/run) | **CODE COMPLETE + TESTS PASSED** (локально) | общий `run_stage_tool_loop` (аудит/история/лимиты), `--research {auto,tools,off}` для plan/run, преflight по `capability_readiness` (честный текстовый fallback A5), пред-исследование execute + инъекция в промпт, метаданные `plan_research`/`execution_research` в TaskStore; 13 тестов `test_stage_tool_research.py` |
| AUTONOMY 2.0 Part B (O6 — детекция/восстановление зависших workers) | **CODE COMPLETE + TESTS PASSED** (локально) | реестр workers (pid+start_token, heartbeat, lock) в runtime, `worker_slot` для CLI-этапов, `reconcile_task_workers` (lock-free → interrupted + `worker.recovered`; lock-held >15 мин → `worker.hung` раз в час, без убийства задач), вызов из dispatcher каждый цикл, dashboard-блоки и события в Telegram; 14 тестов `test_worker_recovery.py` + telegram-тесты |
| VISION 1.1 (C — управление доступностью) | **CODE COMPLETE + TESTS PASSED** (локально) | `ai-team vision status [--probe]` (по умолчанию без сети; READY / NOT_CONFIGURED / VISION_UNAVAILABLE; только каталог+allow-list, без секретов), строка `Vision:` в Telegram-dashboard, общий модуль `ai_team/route_readiness.py`; 10 новых тестов в `test_vision_cli.py` |

| MILESTONE 2.1 «AUTONOMOUS QUALITY ENGINE» (Parts A–E) | **CODE COMPLETE + TESTS PASSED** (локально) | независимый Tester (read-only + run_check, без stage D) и Reviewer с инструментальным циклом/честным текстовым fallback, gate APPROVE↔TESTER, лимит 2 цикла сохранён, snapshot-инвалидация и resume, `ai-team acceptance` (16 офлайн-чеков + --full/--live/--zip, санитаризированная диагностика), аудит открытых PR: закрыто 8 полностью интегрированных (#2,3,20,21,22,23,24,27 — ancestor+пустой diff), 16 с уникальными изменениями оставлены; 615 passed/105 subtests, health OK |
## 2. Открытые задачи

### O1. Реальный запуск на устройстве Android (Termux)
- **Проблема**: 24/7-поведение (wake-lock, Termux:Boot, убийство фонового
  процесса прошивкой) проверяемо только на устройстве.
- **Доказательность**: код и тесты сервиса зелёные локально и в CI;
  `doctor` проверяет окружение на месте.
- **Выгода**: подтверждённый DEPLOYED AND RUNNING, автозапуск после ребута.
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

- **DEPLOYED AND RUNNING не заявляется**: реального запуска на Android/24/7
  не было.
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
3. O1/O2 на устройстве владельца (статусы DEPLOYMENT READY →
   DEPLOYED AND RUNNING только по факту).
4. Единый сценарий приёмки AUTONOMY 2.0 + VISION 1.1 —
   docs/ACCEPTANCE_AUTONOMY2_VISION11.md (команды + ожидаемые результаты).
5. O5 — по плану владельца.
