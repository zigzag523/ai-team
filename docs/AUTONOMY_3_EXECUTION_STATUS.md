# AUTONOMY 3.0 — Execution Status

Этот документ фиксирует историю реализации AUTONOMY 3.0 (этапы A–H из PR #33, ветка
`arena/f4ae39c6-ai-team`) и актуальный статус объединённого кода на сессионной ветке
**`arena/4d0c94d6-ai-team`** (база `main` = `f11c237`; содержимое обычным fast-forward
выровнено с предыдущей сессионной веткой `arena/6075cad1-ai-team` на её HEAD `a93366b` —
потомке `arena/26417c08-ai-team` на `663ead0`, — и продолжено коммитом кода
`2d3287c246280dec9e8fb6c979dd4c0704f526c0` (tombstone при исчезнувшей дневной записи
Router Budget + fail-closed не-словарная запись) и документальным коммитом поверх него,
который является финальным HEAD сессии после пуша;
удалённая ветка `arena/26417c08-ai-team` при этом не изменялась и остаётся на `663ead0` —
подробности — в `docs/ARENA_CONTINUATION_STATUS.md`).

## Ветки и базовые точки (факты Git)

- Исходная реализация AUTONOMY 3.0 делалась на Arena-ветке `arena/f4ae39c6-ai-team` (PR #33,
  head `6a74e3e892f48b085f96d3551a607186b3ea28d2`) от точки `06fd51fa`, с последующим
  слиянием `origin/main` = `f11c237` (merge `2167a11`, эпоха AUTONOMY 2 / Quality Engine).
  Имя ветки платформа фиксировала сама, поэтому спецификационное имя ветки не использовалось.
- Telegram-панель поверх Supervisor дорабатывалась в stacked PR #34 (head `7a21239`, base
  `arena/f4ae39c6-ai-team`).
- На текущей сессионной ветке `arena/26417c08-ai-team` оба PR (#33 и #34) **влиты** в ветку
  (коммиты интеграции `b2be5fc` и merge `5fa6153b6de44d8e506cddb24bda1851da06e45c`), но сами
  удалённые PR #33/#34 в `origin/main` **не влиты и не закрывались агентом** — ветки и PR
  управляются только владельцем. `main` и `origin/main` (`f11c237`) агент не изменял.

## Допустимые статусы (строго 6)

В этом документе используются только шесть статусов:
`IMPLEMENTED`, `UNIT TESTED`, `CI VERIFIED`, `INTEGRATION TESTED`, `DEVICE VERIFIED`, `PRODUCTION READY`.

---

## Итог на текущей ветке `arena/4d0c94d6-ai-team` (6 статусов)

- **IMPLEMENTED** — Supervisor, Dispatcher, leases/locks, восстановление задач, free-only Router policy и cooldowns, панель Telegram от Supervisor, Termux boot/service скрипты объединены в одной кодовой базе вместе с модулями `origin/main` (`f11c237`, Quality Engine / `ProviderPlatform` / `ai_team.service`). Дополнительно в дереве этой ветки внесены исправления гонок heartbeat и блокировок, поведения `auto_pipeline_complete`, передачи `AI_TEAM_PROJECT_ROOT` в `50-ai-team.sh`, безопасного redact-секретов до обрезки текста и атомарности JSON/budget-записей (подробно в `docs/ARENA_CONTINUATION_STATUS.md`).
- **UNIT TESTED** — полный локальный набор тестов на Python 3.11 проходит зелёным при изоляции `HOME`/`XDG_*` каждого теста через `tests/conftest.py`: **1038 passed, 309 subtests passed** на коммите кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` (включая регрессионные тесты числового overflow `tests/test_numeric_overflow_regressions.py` — 24 теста/118 подтестов, suite строгой валидации счётчиков/безопасности лока и `TerminalIdempotenceTests` в `tests/test_router_budget.py`, дополненный тремя регрессиями tombstone/non-dict/save-failure коммита `2d3287c`; на `374b078` было 1035 passed/304 subtests, на `fa60484` — 1014 passed, 295 subtests). Дополнительно зелёны: `ruff check .` и точная CI-команда ruff (0.17.8), точная CI-команда compileall, `scripts/health_check.py` (110 Python-файлов), CLI `--help` по CI-тройке, `pytest -m soak -q` (1 passed), `pytest -m integration -q` (38 passed), офлайн-soak Telegram на 2000 итераций.
- **INTEGRATION TESTED** — подтверждён **локальными** интеграционными сценариями нескольких компонентов на Linux (реальные Git-репозитории, `flock`, SIGKILL дочерних процессов, перезапуск процессов, durable inbox/offset, offline soak на 2,000 fake updates — без сети к Telegram и LLM). Живые внешние сервисы (Telegram Bot API, реальные LLM/Codex) здесь **не проверены** — их живой `INTEGRATION TESTED` не заявляется.
- **CI VERIFIED (частично)** — зелёные runs: `419ecce` — run `50697365650` = `success`, `3c2c8ff` — run `50696933467` = `success` (все 4 jobs: `static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`), `7a0eb3c` (`arena/26417c08-ai-team`) — run `50650002478` = `success`, ранее также `50649693504` и `50646211179` = `success`. Для `fa60484` run `50708314116`, для `663ead0` run `50708874632`, для коммита кода `374b078` run `50713641278` и для коммита кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` run `50715793351` созданы на точных SHA, но jobs не стартовали из-за блокировки биллинга GitHub Actions — по API у всех четырёх jobs (`static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`) `steps=0`, тестовые шаги не выполнялись (см. `docs/ARENA_CONTINUATION_STATUS.md`); зелёный CI для этих коммитов не заявляется, локальный эквивалентный прогон на Python 3.11.2 зелёный (3.12/3.13 локально недоступны).
- **DEVICE VERIFIED** — `DEVICE VERIFIED=нет` (Android-устройства в среде разработки нет; прогон выполняется владельцем по 18 сценариям `docs/TERMUX_18_SCENARIOS.md`).
- **PRODUCTION READY** — не заявляется: требуются реальный Android, живой opt-in Telegram smoke и живые free-маршруты по решению владельца, плюс длительное наблюдение.

## Что сознательно НЕ подтверждено (честные границы 6 статусов)

Эти пункты открыты и требуют ресурсов владельца; раньше в конце документа стояла ошибочная
фраза об отсутствии любой оставшейся работы — она противоречила фактам и удалена:

1. **`DEVICE VERIFIED`** — `DEVICE VERIFIED=нет`: реальный Android/Termux, приложение Termux:Boot,
   реальный `termux-wake-lock` и поведение прошивки при экономии батареи не проверялись.
   Чек-лист из 18 сценариев для владельца: `docs/TERMUX_18_SCENARIOS.md`.
2. **`INTEGRATION TESTED` (живой Telegram Bot API)** — контроллер и панель проверены только с Fake API;
   ни одного сетевого вызова в `api.telegram.org` из песочницы не делалось: **LIVE TELEGRAM VERIFIED=нет**.
   Опт-in скрипт для владельца на **отдельном тестовом боте** и одноразовом проекте:
   `scripts/telegram_smoke_test.py`, инструкция: `docs/TELEGRAM_SMOKE_TEST.md`.
3. **`INTEGRATION TESTED` (живые LLM / Codex)** — реальные вызовы моделей/Codex из песочницы не выполнялись
   (нет разрешённых ключей; платные маршруты запрещены): **LIVE FREE ROUTER VERIFIED=нет**.
   Может запускаться владельцем только на явно разрешённых **бесплатных** маршрутах.
4. **Длительный прогон 5–10 часов на устройстве (`PRODUCTION READY`)** — непрерывный многочасовой
   прогон не проводился; есть только ограниченные backoff/budget/lock/soak-тесты.

---

## Историческая сводка этапов A–H (реализация PR #33, сохранена как протокол работ)

### Этап A — Изучение существующего кода
- **Статус этапа:** IMPLEMENTED (анализ выполнен; это этап анализа, не отдельный runtime-компонент).
- Базовый набор тестов до изменений: **206 passed, 13 subtests passed**.
- Изучены `.codex/tools/ai_team_orchestrator.py` (`MAX_REPAIR_CYCLES=2`, `resume`/`recover`/`watch`),
  `ai_team/task_store.py`, `ai_team/telegram_controller.py`, `ai_team/router_policy.py`, квоты и cooldown.
- Первоначальный снапшот оказался старше `origin/main`; в этапе H влит актуальный `f11c237` (AUTONOMY 2).

### Этап B — Supervisor
- **Статусы этапа:** IMPLEMENTED, UNIT TESTED (локально в PR #33 и в текущей ветке).
- `ai_team/supervision.py`: PID-идентичность и защита от PID-reuse (учёт zombie), `BackoffPolicy`,
  `RestartBudget`, `SupervisorStateStore` (атомарная запись, карантин битого JSON), heartbeat,
  single-instance locks, дедуп уведомлений, `collect_autonomy_status`.
- `ai_team/supervisor.py`: независимый Supervisor над `dispatcher` и `telegram`: контроль живости,
  restart с backoff+jitter и бюджетом (`waiting_budget`), различие graceful stop и crash,
  усыновление живых компонентов после рестарта Supervisor, CLI `run/start/stop/restart/status/doctor/logs`.

### Этап C — Recovery
- **Статусы этапа:** IMPLEMENTED, UNIT TESTED.
- `ai_team/leases.py`: lease-файлы задач (TTL, проверка PID владельца, захват устаревшего lease,
  `hold_task_lock` под тем же `task-<id>.lock` `flock`, что у оркестратора).
- `ai_team/notify.py`: `Notifier` с дедупликацией `should_notify`, защищённым от исключений вызовом и
  отложенным sender (без сети печатает в `stderr`).
- `ai_team/dispatcher.py`: перевод осиротевших активных этапов в `interrupted` под `task_lock`,
  возобновление `interrupted`/`quota_paused`/`router_paused`, single-instance lock, backoff неудач
  (60s→3600s) и уведомление об интервенции после 3 повторов.

### Этап D — Router и квоты (free-only)
- **Статусы этапа:** IMPLEMENTED, UNIT TESTED.
- Решения о паузе основаны только на `approved_routes` (подтверждённый бесплатный allow-list):
  ошибка политики → интервенция; дневной лимит → ожидание следующего UTC-дня; нет free-маршрутов →
  пауза `no_free_routes` (без busy-loop и без обращений к моделям); cooldown → ожидание `retry_at`.
- Платные маршруты запрещены: `PAID_PROVIDERS={"tookenclub"}`, политика отвергает платные и легаси-поля,
  `TaskStore` не принимает режим `paid-router`.

### Этап E — Termux
- **Статусы этапа:** IMPLEMENTED, UNIT TESTED; `DEVICE VERIFIED=нет`.
- `scripts/ai-team-service`: lifecycle (`start|stop|restart|status|doctor|logs|run`), диагностика
  `check-supervisor`/`check-dispatcher`, `recover`, `dispatcher`, `install-autostart`, `--project-root`.
- `scripts/termux/boot/50-ai-team.sh` и `scripts/termux/install-boot.sh`: `termux-wake-lock` при наличии,
  `exit 0` без жёсткого падения Termux:Boot и честные оговорки про батарею и 24/7.
- На текущей ветке дополнительно: `50-ai-team.sh` читает `service.env` (не из symlink) и пробрасывает
  `AI_TEAM_PROJECT_ROOT` в `ai-team-service --project-root ... start`.

### Этап F — Telegram
- **Статусы этапа:** IMPLEMENTED, UNIT TESTED; для живого Telegram API — см. раздел ограничений выше.
- Кнопка `🛰 Автономия` → `home:supervisor` (`_show_supervisor`), команда `/supervisor`, блок автономии в дашборде,
  кнопка resume для `changes_required`, heartbeat контроллера (15s daemon thread с штатной остановкой).
- Уведомления проходят через единый `Notifier`; ошибки диагностики состояния показываются честно
  («Состояние автономии временно недоступно»), а `stuck`/`hung`/мёртвый `running` не окрашиваются зелёным.

### Этап G — Тестирование (исторический снимок в PR #33)
- **Статусы этапа:** UNIT TESTED; CI VERIFIED относился к head `6a74e3e` ветки `arena/f4ae39c6-ai-team`.
- Исторические счётчики PR #33 (для сверки происхождения кода, не текущего diff): после слияния `main`
  на ветке PR #33 было **709 passed, 106 subtests passed** (Python 3.11). Актуальный счётчик этой
  ветки приведён в верхнем блоке «Итог на текущей ветке».
- Локальный smoke на этапе G (в песочнице без Telegram-конфига): `ai-team-service start` поднимал Supervisor
  и Dispatcher с heartbeat, Telegram-компонент с отсутствующим конфигом перезапускался с backoff, `stop` —
  штатная остановка.

### Этап H — Документация и интеграция (PR #33)
- **Статусы этапа:** IMPLEMENTED; CI VERIFIED для `6a74e3e` (run-ы PR #33, описание в `docs/ARENA_CONTINUATION_STATUS.md`).
- `README.md` («Автономная работа (AUTONOMY 3.0)») и `docs/ARCHITECTURE.md` («Автономность и надёжность
  процессов (AUTONOMY 3.0)») дополнены описанием Supervisor/Dispatcher, Termux и free-only ограничений.

## Ключевые файлы AUTONOMY 3.0

Новые модули: `ai_team/supervision.py`, `ai_team/supervisor.py`, `ai_team/leases.py`, `ai_team/notify.py`,
`ai_team/dispatcher.py`. Скрипты: `scripts/ai-team-service`, `scripts/termux/boot/50-ai-team.sh`,
`scripts/termux/install-boot.sh`. Основные тесты: `tests/test_autonomy3_supervision.py`,
`tests/test_autonomy3_supervisor.py`, `tests/test_autonomy3_dispatcher.py`,
`tests/test_autonomy3_integration.py`, `tests/test_autonomy3_telegram.py`,
`tests/test_autonomy3_pipeline_continuity.py`.
