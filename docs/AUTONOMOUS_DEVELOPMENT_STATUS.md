# Статус автономной разработки AI TEAM

Документ фиксирует **фактическое** состояние на 2026-12-19 (ветка
`arena/2d8a206c-ai-team`; PR #28 СЛИТ → `e769b59`, PR #29 (Vision 1.0) СЛИТ →
`78cb606`, CI main зелёный).
Обновляется по мере этапов; статусы
различают CODE COMPLETE / TESTS PASSED / DEPLOYMENT READY / DEPLOYED AND
RUNNING. Последнего статуса без реального запуска на устройстве не заявляется.

## 1. Состояние этапов

| Этап | Статус | Основание |
|---|---|---|
| A. Инвентаризация и замечания PR | **CODE COMPLETE + TESTS PASSED** | durable inbox, backoff+retry_after, menu/registry fixes, README pin — 500 passed/91 subtests, CI на PR #28 зелёный до последних коммитов (новые коммиты — после, CI перепроверяется GitHub) |
| B. Termux 24/7 сервис | **CODE COMPLETE + TESTS PASSED**; DEPLOYMENT READY (по коду) | `ai-team service start/stop/restart/status/logs/doctor/install-autostart`, cooperative stop, логи+ротация, Termux:Boot; **реального запуска на Android не было** |
| C. GitHub (этап 1: gh CLI) | **CODE COMPLETE + TESTS PASSED** | реестр проектов, «📁 Репозитории», безопасные git-чтения, PR-списки, переключение с изоляцией; `gh` в тестах замокан |
| C. GitHub App (этап 2) | НЕ НАЧАТ (по плану) | инструкция саморегистрации у владельца — в docs/GITHUB_INTEGRATION.md |
| D. Tool Calling | **CODE COMPLETE + TESTS PASSED** | единый контракт сообщений, нормализация tool_calls, Agent Tool Runtime, этапы A–G, лимиты/аудит; readiness-сценарий на mock-провайдере через реальный ModelRouter зелёный |
| E. Автономная разработка | **CODE COMPLETE + TESTS PASSED** (контролы и восстановление) | checkpoint = TaskStore + runtime_monitor + этот документ; Telegram-контролы start/pause/resume/stop/backlog/current/history/resources/limits есть; локальная остановка — `service stop` |
| Part-7 безопасность/финансы/git | **CODE COMPLETE + TESTS PASSED** | paid-guard включён до диспетчеризации, AGENTS.md узко разрешён (только этот репозиторий под задание), профили согласованы |
| Слияние PR #28 | **MERGED** → `main` `e769b59` | CI main `50513107394` success; условия Part-7 §10 выполнялись на момент слияния |
| F. Vision 1.0 (изображения) | **CODE COMPLETE + TESTS PASSED** (локально) | `ai_team/attachments.py` (приватный стор), vision-gate в Router/адаптере, Telegram-интейк photo/document + caption/текст-сценарии, `vision`/`attachments` CLI, инструмент `task_attachments`; 555 passed/105 subtests (стабильно, health_check OK); **живой e2e с реальной vision-моделью в песочнице не выполнялся** (нет ключей/сеть) — сценарий подготовлен в docs/VISION_FREE_MODEL_TEST.md; PR #29 слит в `main` `78cb606` после зелёного CI по Part-7 §10 |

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

### O3. Авто-включение tool-runtime в stages plan/run
- **Статус 2026-12-19**: CLI-вход `ai-team tools` реализован и протестирован
  (4 новых теста: путь исполнения, forbidden-инструмент, ошибка провайдера,
  парсер); glue `_router_generate_ex` возвращает tool_calls.
- **Осталось**: автоматически использовать инструменты внутри
  `plan`/`execute` (исследование репозитория ролью перед планированием),
  не ломая текущие текстовые потоки и лимиты ledger.
- **Критерий**: задача «исследуй репозиторий» выполняется ролью с
  инструментами A–C внутри plan; каждая итерация пишется в историю задачи;
  регрессионные тесты plan/run зелёные.

### O4. Синхронизация `last_sync_at` и checkout-state в реестре — ЗАКРЫТА
- Просмотр «🔍 Состояние» теперь обновляет `branch`, `last_sync_at` и
  `checkout_state` в реестре (атомарная запись, ошибки не ломают вид);
  тест в `TestRepositoryUI.test_repo_state_view_renders`.

### O5. GitHub App (этап 2)
- Только по решению владельца (саморегистрация, минимальные permissions).
  Этап 1 покрывает рабочие сценарии; внедрение не требуется для готовности.

### O6. Мониторинг зависших workers
- **Проблема**: heartbeat/stale видны в `status`, но автоматической
  замены зависшего worker'а нет (dispatcher дожидается timeout задачи).
- **Критерий**: по прошествии timeout задача помечается failed/interrupted
  с уведомлением владельца (частично покрыто existing timeout-логикой
  Codex-задач; требуется общий паттерн для всех типов).

## 3. Текущий этап

**Vision 1.0** доставлен (код+тесты+документация); открытые задачи —
O1 (запуск на устройстве), O2 (живой tool-loop), O3-часть «авто-включение
tool-runtime в plan/run», O5, O6. Живой прогон vision-сценария на
бесплатной модели — на устройстве/окружении владельца
(docs/VISION_FREE_MODEL_TEST.md).

## 4. Результаты тестов (последний полный прогон)

```
python scripts/health_check.py → [OK] (14 required files, 72 files syntax)
python -m pytest -q            → 555 passed, 105 subtests passed (повторные прогоны стабильны, 0 warnings)
```

Компонентные: telegram 73 + telegram-vision 18, attachments 14,
vision-router 13, vision-cli 6, service 13, tool runtime 36, registry 10,
github host 11, orchestrator 62, agent-policy docs 4; релизные регрессии
зелёные. CI main на PR #28: 3.11/3.12/3.13 зелёный (`50513107394`); CI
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
   «Vision работает на живой модели».
3. O1/O2 на устройстве владельца (статусы DEPLOYMENT READY →
   DEPLOYED AND RUNNING только по факту).
4. Остаток O3 (авто-включение tool-runtime в plan/run), O5, O6 — по плану.
