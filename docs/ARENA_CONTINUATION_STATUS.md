# Arena continuation status

Снимок состояния на **2026-12-20 (UTC)**. Это журнал продолжения работы, а не заявление о готовности проекта.

## Git и границы

- Репозиторий: `zigzag523/ai-team`; remote `origin` остаётся `https://github.com/zigzag523/ai-team.git`.
- Текущая ветка: `arena/2c0a9c37-ai-team` (active). Ветку не переключал.
- Активная ветка `arena/2c0a9c37-ai-team`; текущий HEAD `37a710905d4f6af4a1631fc2b92b7bac09acc4ae` (`Harden autonomy and Telegram lifecycle safety`), отправлен в origin. Родительская база и `origin/main` остаются `f11c237d6fc6e196513429b7c35b868c3bd645af`; `main` не изменял.
- `origin` остаётся `https://github.com/zigzag523/ai-team.git`; после push `git status` был чистым. Reflog/checkout не переключался; другие ветки не создавались.
- PR #33/#34 не изменял, не закрывал и не сливал; ветки не удалял.

## Интеграционное состояние PR #33 / #34

### PR #33

- Открыт: `AUTONOMY 3.0: независимый Supervisor, автономный Dispatcher, восстановление задач, Termux и Telegram-панель`.
- Актуальный head `6a74e3e892f48b085f96d3551a607186b3ea28d2`; PR открыт, base `main`=`f11c237d6fc6e196513429b7c35b868c3bd645af`. Последние push (`50627517763`) и pull_request (`50627523133`) runs для этого SHA успешны на Python 3.11/3.12/3.13.
- Также выявлен CI split для промежуточного PR #33 SHA `70bd478909f167e0733e7b0e77cd7f5edd3a67c3`: push run `50627256106` упал на Unit tests Python 3.12/3.13, PR run `50627261511` для того же SHA успешен на 3.11/3.12/3.13. Логи push-run завершились EOF, аннотации не получены; более поздний актуальный head `6a74e3e…` зелёный, но это не объясняет причину промежуточного расхождения.
- Скачанный в отдельный временный каталог codeload snapshot этого SHA протестирован локально на Python 3.11.2: **832 passed, 118 subtests passed**. Это подтвердило историческое число на конкретном remote SHA; не проверяет Android/Telegram/LLM live.
- Исходный PR-дифф содержит крупный автономный стек (Supervisor, Dispatcher, recovery, policy/config health, Termux, tests и документация); он не находится в текущем checkout.

### PR #34

- Открыт: Telegram autonomy panel; head `7a212395ddc04cf36b315da1cc911c2b0e24cae5`, base — ветка PR #33 (`arena/f4ae39c6-ai-team`). Compare с текущим PR #33 head показывает divergence: в #34 на 3 commit больше относительно точки расхождения, но текущий #33 на 22 commits впереди относительно PR #34 base. Интеграционная база #34 устарела.
- Для SHA #34 `7a21239…` push run `50596674221` завершился SUCCESS на всех Python; pull_request run `50596713136` в attempt 1 упал на Python 3.12/3.13 (3.11 прошёл), но attempt 2 завершился SUCCESS для всех трёх версий. GitHub сейчас показывает зелёные итоговые checks обоих runs.
- Logs/annotations для failed jobs (`156122314948`, `156122314637`) дают только общий exit code 1. `gh run view --log-failed` и `gh api .../logs` завершаются EOF на временном Actions log host. Причина не установлена; не классифицировать как доказанный флейк.
- Codeload snapshot точного PR #34 SHA прошёл локально на Python 3.11.2: **709 passed, 106 subtests passed**. Это не проверка Python 3.12/3.13 и не live/device.
- Дополнительные подтверждённые PR #34 findings (точный snapshot): (a) при symlinked `XDG_STATE_HOME/ai-team/supervisor` `Controller._show_dashboard()` выбрасывает `SupervisionError`: PR #34 удалил прежний try/except fallback; требуется экран «состояние автономии недоступно»; (b) `format_autonomy_report()` ставит зелёный mark любому живому PID независимо от `status`/heartbeat, поэтому `status="stuck"` + `alive=True` выглядит здоровым; (c) repo switch flow `_select_repo`/`_restart_service_for_repo` проверял только legacy `ai_team.service.component_pid()` и выводил несуществующую команду `ai-team service start`. На активной Arena-ветке добавлен условный адаптер: при наличии `ai_team.supervision` статус lifecycle берётся оттуда, иначе остаётся fallback для текущей main; подсказка и docs используют `scripts/ai-team-service`. Добавлено 3 регрессионных теста; remote PR #34 head не обновлялся. Findings (a) и (b) требуют fix+tests на PR head, который нельзя переключать из текущей Arena-ветки.

## Выполнено в текущем checkout

- `llm_router.py`: добавлен жёсткий предел `MAX_RETRY_ATTEMPTS = 5`. Загрузка локального router config отклоняет больший `retry_attempts`; непосредственно перед маршрутизацией значение также валидируется, чтобы embedded-вызов с вручную переданной конфигурацией не мог запустить многократно повторяемый запрос. Это конечная защита от чрезмерного/почти бесконечного retry loop.
- `llm_router.py`: устранён обход free-only allow-list в CLI `ask`. Раньше после fail-closed обработки некорректной policy код снова добавлял все сконфигурированные dynamic free-provider routes. Теперь бесплатные dynamic-маршруты могут попасть в запрос только через policy-filtered config; отдельная ветка сохранилась только для явного per-call платного consent, когда оно разрешено настройками провайдера.
- `tests/test_llm_router_usage.py`: две regression-проверки retry-limit.
- `tests/test_model_route_safety.py`: regression-тест доказывает, что сконфигурированный custom free-маршрут не возвращается в `ask` после отказа policy.
- `ai_team/telegram_controller.py`: подтверждения `exec/apply/delete/cancel` теперь используют одноразовые случайные токены, связанные с текущей task revision и status. Старые callback payload с task ID и replay токена отклоняются; после рестарта подтверждения требуют повторного запроса.
- `ai_team/telegram_controller.py`: добавлена POSIX `flock` single-instance защита для polling, с symlink refusal, приватными правами lock-файла `0600`, fail-fast на второй экземпляр и release в `finally`. Очередь восстанавливается только после получения lock. Stop во время long poll проверяется до update processing; stop во время retry backoff замечается с интервалом не более секунды. Queue handoff закрывается в той же точке, где stop распознан, а worker завершает текущую операцию без старта следующей. Ожидающие jobs сохраняются как `interrupted` для явного retry. Исправлено несоответствие с `ai_team/service.py`, который уже заявлял наличие собственного polling lock.
- `ai_team/telegram_controller.py`: авторизация требует строгие integer-типы для configured owner ID, `from.id` и `chat.id`, а также равенство sender ID и private chat ID владельца (boolean не принимается как `1`). Входящие updates без настоящего целочисленного `update_id` отклоняются. Offset fail-closed при повреждении и проверяет строгую схему/частные права; сохранение cursor монотонно, а stale updates ниже offset не обрабатываются даже после вытеснения их terminal inbox-record. Inbox fail-closed при symlinked parent, широких правах, превышении лимита или неконсистентных record/update IDs вместо молчаливого удаления dedup state. Ошибка записи inbox восстанавливает in-memory snapshot и не позволяет offset продвинуться на основании недолговечного receipt; atomic replacements fsync-ят содержащую директорию, если filesystem это поддерживает. При ошибке Telegram send event cursor не продвигается; при crash между успешной отправкой и фиксацией cursor возможен повтор (at-least-once, не exact-once).
- `ai_team/service.py`: PID state читается fail-closed при повреждённом/слишком большом JSON, небезопасных правах, symlink или неверной схеме вместо молчаливого трактования как остановленного процесса. Живой PID без доступного start-token не считается безопасно идентифицированным; private state dirs выставляются в `0700`, записи атомарны (`0600`) с best-effort fsync каталога. Если child создан, но PID state сохранить не удаётся, запрашивается остановка и ожидание до 5 секунд без SIGKILL. При наличии AUTONOMY 3.0 legacy service CLI делегирует start/stop/restart/status/logs/doctor Supervisor, не запуская второй `watch-all`; без `ai_team.supervisor` сохранён текущий main behavior. Regression-тесты покрывают оба режима и PID-state failure cases.
- `ai_team/telegram_controller.py`: repo-switch lifecycle detection предпочитает `collect_autonomy_status` если supervisor runtime доступен и только при отсутствии модуля откатывается к legacy PID manager; команда service restart теперь ссылается на реально имеющийся wrapper. Это предотвращает рассинхронизацию от legacy pid files после интеграции AUTONOMY 3.0.
- `tests/test_ai_team_telegram_controller.py`: regression-тесты для одноразового confirmation token, strict owner/chat ID, единственного poller, graceful stop during long poll/backoff, crash recovery, malformed/oversized update IDs, write-failure rollback inbox, corrupt offset/inbox, symlinked offset/inbox parent, active inbox cap, stale redelivery после evict, retry event notification и нового Supervisor-aware repo-switch flow; дополнительно покрыта queue enqueue rollback при ошибке записи после evict старой истории.
- `.codex/tools/ai_team_orchestrator.py`: hung-worker notification timestamp обновляется только после успешной записи события. При недоступности event journal следующая reconcile-попытка повторяет уведомление, а счетчик `hung_notified` отражает только сохранённые события; покрыто regression-тестом в `tests/test_worker_recovery.py`.
- `tests/test_ai_team_orchestrator.py`: исправлен источник локальных периодических `KeyboardInterrupt` в полном suite. Тест подменял `time.sleep` на общем объекте `time`, что затрагивало `subprocess.wait()` во время `git`; теперь заменяется только clock-объект orchestrator. Это устраняет воспроизводимое межтестовое вмешательство; первоначальный GitHub CI fail PR #34 остаётся неподтверждённым отдельным случаем.
- `ai_team/execution_guard.py`: удалён как осиротевший модуль текущего `main`: поиск по репозиторию не обнаружил ни одного импорта/вызова его функций. Практические эквиваленты уже реализованы непосредственно в оркестраторе: строгий разбор единственного явного verdict (`parse_review_verdict`), привязка Tester/Reviewer к worktree snapshot, инвалидирование результата при изменении snapshot и запрет auto-complete при неоднозначном verdict. Существующие проверки: `tests/test_ai_team_orchestrator.py`, `tests/test_quality_engine.py`. Модуль не подключался только ради наличия импорта.
- Целевые проверки: `93 passed, 32 subtests passed` (router usage/reliability, orchestrator, quality engine), `36 passed, 11 subtests passed` (model-route safety, router usage/reliability, universal router); после queue rollback, notification retry и Supervisor-aware repo/service integration Telegram controller + service + worker recovery — `132 passed, 24 subtests passed`.
- Полный локальный набор после offset/inbox/queue hardening, interruptible stop, clock isolation, PID state hardening и Supervisor lifecycle integration: **647 passed, 110 subtests passed**. Controller + service + worker-recovery targeted: `132 passed, 24 subtests passed`.
- `python scripts/health_check.py`: успешно; Python 3.11, 14 обязательных файлов и синтаксис 78 Python-файлов. Офлайн.
- Offline fake-API soak на 2,000 updates выполнен; он не подтверждает внешние сервисы или долгосрочную стабильность.
- Remote branch указывает на exact commit `37a710905d4f6af4a1631fc2b92b7bac09acc4ae`. GitHub Actions run `50644663209` для него завершился SUCCESS на Python 3.11 (1m12s), 3.12 (54s), 3.13 (52s); во всех jobs прошли health, unit tests и новый bounded offline Telegram persistence soak.
- Android-устройство, live Telegram/LLM и длительный soak не запускались.

## Текущий diff

- `llm_router.py`, `tests/test_llm_router_usage.py`, `tests/test_model_route_safety.py` — retry cap и fail-closed free-only маршрутизация `ask`.
- `ai_team/telegram_controller.py`, `tests/test_ai_team_telegram_controller.py` — confirmations, poller lock, durable inbox/offset/queue, retry guards, queue rollback и Supervisor-aware repo lifecycle detection.
- `ai_team/service.py`, `tests/test_ai_team_service.py`, `scripts/ai-team-service` — PID-state hardening, cleanup on persistence failure, Supervisor CLI delegation если модуль установлен, script executable bit и regression-тесты.
- `.codex/tools/ai_team_orchestrator.py`, `tests/test_worker_recovery.py` — retry hung-worker notification only after durable event write.
- `tests/test_ai_team_orchestrator.py` — локальный clock mock вместо глобальной подмены `time.sleep`.
- `.github/workflows/tests.yml`, `scripts/telegram_controller_soak.py` — bounded offline persistence soak становится CI шагом; harness использует fake API и temp XDG state.
- `docs/AUTONOMOUS_DEVELOPMENT_STATUS.md`, `docs/DEPLOYMENT_TERMUX_24_7.md`, `docs/GITHUB_INTEGRATION.md`, `docs/TELEGRAM_CONTROLLER.md`, `docs/VISION_FREE_MODEL_TEST.md`, `docs/TELEGRAM_SMOKE_TEST.md` — точные wrapper-команды, статус levels, ограничения Android/live и smoke инструкция.
- `ai_team/execution_guard.py` — удаление мёртвого модуля после проверки использования и заменяющих гарантий.
- `docs/ARENA_CONTINUATION_STATUS.md` — журнал состояния/доказательств/блокеров.

Точный список путей (21): `.codex/tools/ai_team_orchestrator.py`, `.github/workflows/tests.yml`, `ai_team/execution_guard.py` (deleted), `ai_team/service.py`, `ai_team/telegram_controller.py`, `docs/AUTONOMOUS_DEVELOPMENT_STATUS.md`, `docs/ARENA_CONTINUATION_STATUS.md`, `docs/DEPLOYMENT_TERMUX_24_7.md`, `docs/GITHUB_INTEGRATION.md`, `docs/TELEGRAM_CONTROLLER.md`, `docs/TELEGRAM_SMOKE_TEST.md`, `docs/VISION_FREE_MODEL_TEST.md`, `llm_router.py`, `scripts/ai-team-service`, `scripts/telegram_controller_soak.py`, `tests/test_ai_team_orchestrator.py`, `tests/test_ai_team_service.py`, `tests/test_ai_team_telegram_controller.py`, `tests/test_llm_router_usage.py`, `tests/test_model_route_safety.py`, `tests/test_worker_recovery.py`. Изменений вне этого репозитория нет.

## Уровни подтверждения

- **IMPLEMENTED:** перечисленные изменения вошли в commit `37a710905d4f6af4a1631fc2b92b7bac09acc4ae` активной Arena-ветки и отправлены в origin.
- **UNIT TESTED:** локальный полный suite — 647 passed, 110 subtests passed; `python scripts/health_check.py`, soak на 2,000 fake updates, wrapper help и `git diff --check` прошли.
- **CI VERIFIED:** Actions run `50644663209` для exact commit `37a7109…` завершился SUCCESS на Python 3.11/3.12/3.13; все три jobs выполнили health check, unit suite и новый offline Telegram persistence soak.
- **INTEGRATION TESTED:** нет; внешний Telegram/API/LLM сценарий не запускался. Offline fake API тесты не являются live integration.
- **DEVICE VERIFIED:** нет; Android/Termux устройство в распоряжении sandbox отсутствует.
- **PRODUCTION READY:** не заявляется; нужны оставшиеся аудиты, CI именно для diff и живые/устройственные проверки владельцем.

## Незавершённые пункты плана и внешние блокеры

1. Диагностировать CI push-vs-pull-request split. Для #34 head `7a21239…` attempt 1 упал только на Python 3.12/3.13, attempt 2 и отдельный push-run зелёные; для промежуточного #33 SHA `70bd478…` аналогично расходятся push и PR runs. Логи Actions API недоступны (EOF), аннотации дают только exit code 1. Текущий #33 SHA `6a74e3…` зелёный; причина исторических failures остаётся неизвестной.
2. #34 имеет доказанные UI дефекты: dashboard падает при недоступном/symlinked Supervisor state (удалён fallback), formatter показывает живой `stuck`/stale-heartbeat процесс зелёным. Нужны fix+tests в PR #34 head; этот Arena checkout привязан к base-ветке, нельзя переключиться и править чужую ветку в обход ограничений.
3. Интеграционная база PR #34 сильно устарела: текущий #33 на 22 commits опережает её; #34 добавляет 3 собственных commits. Согласовать/обновить stacked интеграцию можно только на PR head ветке, не через текущую Arena-ветку.
4. В PR33 `docs/AUTONOMY_3_EXECUTION_STATUS.md` всё ещё содержит `Remaining work / next task: None`, хотя ниже явно перечислены неподтверждённые Android, Telegram API, реальные LLM и многочасовой run. Это открытый doc inconsistency в чужом PR tree; требуется исправление в PR33.
5. Локальный audit `llm_router ask` завершён по проверяемым сценариям: owner allow-list fail-closed, paid route не добавляется после policy failure, 401/403/402 останавливают fallback, 429 ограничивается route cooldown и approved-free fallback, retries ограничены, `Retry-After` capped, paid uncertain POST не повторяется, capability и secret checks до dispatch.
6. Локальный Telegram crash/recovery и offline soak покрыты тестами; 2000 fake updates прошли без сети. Live smoke, Android/Termux, external LLM и multi-hour run не выполнялись; продолжаются доступные локальные проверки.
7. PR #33/#34 остаются открытыми и не изменялись. Implementation commit `37a710905d4f6af4a1631fc2b92b7bac09acc4ae` прошёл GitHub Actions run `50644663209`; последующий status-doc commit `833caf1a5ad3dad2f893b478e4203d7ec94042aa` также прошёл run `50644874313` на Python 3.11/3.12/3.13. Последний commit `7b8e4a13647515af98fb4df8ebe72897165c4244` меняет только формулировку в этом статусном документе, отдельного CI run на него нет.

## Известные ограничения и блокеры

- GitHub Actions logs для #34 failed jobs Python 3.13 `156122314637` и Python 3.12 `156122314948` не загружаются: `gh run view --log-failed`/`gh api .../logs` завершаются EOF на `results-receiver.actions.githubusercontent.com` или временном blob storage; check annotations дают только exit code 1. Аналогичный push-run failure #33 intermediate SHA `70bd478…` также без доступных логов. Локальная замена общего `time.sleep` mock в тесте orchestrator убрала воспроизводимые локальные `KeyboardInterrupt` в `subprocess.wait()`, но связь с любым из CI failures не доказана.
- PR #34 review findings подтверждены на временном codeload snapshot, не в рабочей ветке: symlinked supervisor-state causes dashboard exception; живой процесс со stale heartbeat/`stuck` status получает зелёный индикатор. Remote PR branch не менялась.
- В PR #33 статусный документ противоречит собственному разделу NOT TESTED: «Remaining work: None» при отсутствующих device/live/long-run evidence.
- В sandbox локально доступен Python 3.11.2; версии Python 3.12/3.13 локально не установлены. Для них доступны только результаты GitHub Actions.
- Нет подтверждённого доступа к реальному Android-устройству, Telegram production-среде или разрешённым live LLM smoke-вызовам. Внешние вызовы не выполнялись.
