# Arena continuation status

Снимок на **2026-12-21 (UTC)** для сессионной ветки **`arena/4d0c94d6-ai-team`**
(база `main` = `f11c237`; ветка обычным fast-forward выровнена с предыдущей сессионной
веткой `arena/6075cad1-ai-team` на её HEAD `a93366b55f24bb79aeab750e0b26dfbcf3b7ced6` —
потомке авторизованной ветки `arena/26417c08-ai-team` на `663ead04e356f58f0ef6aebfc8f64b4582991e4f`, —
затем дополнена новым коммитом кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` и этим
документальным коммитом поверх него).
Удалённая ветка `arena/26417c08-ai-team` при этом **не изменялась** и остаётся на `663ead0`:
имя сессионной ветки фиксировано платформой, пуш из этой сессии выполняется только в неё;
выравнивание авторизованной ветки обычным fast-forward до финального HEAD этой ветки —
действие владельца (команда — ниже в «Что остаётся за владельцем»).
Это журнал фактов и уровней проверки, а не заявление о готовности к эксплуатации.

## Git и границы действий

- Репозиторий: `zigzag523/ai-team` (`origin` — `https://github.com/zigzag523/ai-team.git`).
- Активная ветка сессии: `arena/4d0c94d6-ai-team` (переключения веток не было, новые ветки не создавались; обычная работа только в этой ветке; пуши — только в неё). Её дерево обычным `--ff-only` слиянием выровнено с `arena/6075cad1-ai-team` = `a93366b55f24bb79aeab750e0b26dfbcf3b7ced6` (проверено: `a93366b` — потомок `663ead0`, удалённая авторизованная ветка на момент проверки по-прежнему точно `663ead04e356f58f0ef6aebfc8f64b4582991e4f`).
- Базовый commit ветки от `main`: `f11c237d6fc6e196513429b7c35b868c3bd645af` (`f11c237`). Ветки `main` и `origin/main` равны `f11c237` и **не изменялись**.
- Начальное содержимое ветки выровнено с `arena/26417c08-ai-team` = `7a0eb3c3b40fa8babd16ffa75a8edafc9a92c5a1` (быстрое перемещение `--ff-only`, без force-push и без изменения других веток); зелёный baseline-запуск для этого содержимого — GitHub Actions run **`50650002478`** (`push` ветки `arena/26417c08-ai-team`, `success`).
- Коммиты сессии: `3c2c8ff` (класс числовых переполнений Router/BudgetLedger) → `419ecce` (документация, CI run `50697365650` = `success` на все 4 jobs) → `fa60484c1541d29022cd192a47d5e297c13d53ee` (`fa60484`, ужесточение `ai_team/router_budget.py`: строгие счётчики, защита от утечки flock в `release_router_budget`, идемпотентность, документация production-путей).
- **Восстановление авторизованной ветки:** `arena/26417c08-ai-team` проверена на ожидаемый SHA `7a0eb3c3b40fa8babd16ffa75a8edafc9a92c5a1` и затем обычным fast-forward (`7a0eb3c..419ecce`, без force-push, пересоздания веток и переписывания истории) выровнена с `419ecce`, после чего дополнена пушем `419ecce..fa60484`. Оба коммита `3c2c8ff` и `419ecce` сохранены. `main` и PR не изменялись.
- Предшествующий HEAD прошлого раунда: ветка `arena/26417c08-ai-team` на удалённом GitHub остаётся на **`663ead04e356f58f0ef6aebfc8f64b4582991e4f`** (последний документационный коммит поверх последнего коммита кода того раунда `fa60484c1541d29022cd192a47d5e297c13d53ee`); ветка `arena/6075cad1-ai-team` поверх неё — `374b078998d843e0025c9f21bb177a2f10bfdf24` (код) и `a93366b55f24bb79aeab750e0b26dfbcf3b7ced6` (документация). Пуши этого раунда идут только в сессионную ветку `arena/4d0c94d6-ai-team` (обычный fast-forward, без force-push).
- Последний коммит кода этого раунда: **`2d3287c246280dec9e8fb6c979dd4c0704f526c0`** поверх `a93366b` (replay-дыра `release_router_budget` при исчезнувшей дневной записи + fail-closed поведение при не-словарной записи дня, см. раздел ниже). Этот документальный коммит записан поверх `2d3287c` и является финальным HEAD сессии после пуша: его полный SHA равен `git rev-parse HEAD` на `arena/4d0c94d6-ai-team` (вшить собственный SHA в комментируемый текст невозможно — такая правка изменила бы сам SHA; финальный SHA назван в отчёте сессии). Финальный HEAD сессии — линейный потомок `663ead0`, поэтому владелец может обычным fast-forward сдвинуть `arena/26417c08-ai-team` с `663ead0` точно на него.
- CI для `fa60484`: GitHub Actions run **`50708314116`** создан на точном HEAD, но все 4 jobs (`static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`) не стартовали: аннотация GitHub — *«The job was not started because recent account payments have failed or your spending limit needs to be increased»* (блокировка биллинга аккаунта, повторный запуск — та же причина). Это **не** результат тестов; зелёный CI для `fa60484` **не заявляется**. Зелёные runs подтверждены для `419ecce` (`50697365650`), `3c2c8ff` (`50696933467`) и `7a0eb3c` (`50650002478`). Та же блокировка подтверждена по API для run `50708874632` (`663ead0`), для run **`50713641278`** на коммите кода `374b078` и для run **`50715793351`** на новом коммите кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0`: у всех четырёх jobs (`static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`) `steps=0` (тестовые шаги не выполнялись, jobs не стартовали с аннотацией биллинга «recent account payments have failed or your spending limit needs to be increased»), статус `completed/failure` — это блокировка биллинга, а не падение тестов; зелёный CI для `2d3287c` **не заявляется**. Локально доступны только Python 3.11.2 (pyenv/Docker/uv в среде отсутствуют), поэтому Python 3.12/3.13 этим раундом локально не проверялись; их последний зелёный результат — run `50697365650` на `419ecce`.
- Правки сначала проверяются локально (полный `pytest -q` и `scripts/health_check.py`), затем отправляются обычным fast-forward push в сессионную ветку `arena/4d0c94d6-ai-team` (без force-push). Актуальные ID CI-run записаны в блоке «Уровни подтверждения».
- **PR:** агент не создавал, не закрывал, не сливал и не перенацеливал ни один PR и не менял удалённые ветки PR. Классификация открытых PR ниже — аналитическая рекомендация владельцу, решения принимает только владелец.
- Платные маршруты (`allow_paid`, провайдер Tooken Club) нигде не включались; Router остаётся строго free-only.

## Как связаны PR #33 и #34 с текущей веткой

- **PR #33** (`AUTONOMY 3.0: независимый Supervisor...`): открыт на GitHub, `head` = `6a74e3e892f48b085f96d3551a607186b3ea28d2` (`arena/f4ae39c6-ai-team`), `base` = `main`. По `git rev-list` к `origin/main` (`f11c237`): отстаёт на 0 коммитов и содержит 26 коммитов поверх `origin/main` (то есть ветка линейно над `main`). На GitHub его итоговые CI-статусы зелёные; в песочнице проверены локальные снимки.
- **PR #34** (`Fix Telegram autonomy panel to use Supervisor state`): открыт на GitHub, `head` = `7a212395ddc04cf36b315da1cc911c2b0e24cae5` (`fix/telegram-autonomy-supervisor-ui`), `base` = ветка PR #33 (`arena/f4ae39c6-ai-team`), не `main`. Его стек над `origin/main` не отстаёт от `main` (`behind=0`), но база привязана к PR #33.
- Оба SHA (`6a74e3e` и `7a21239`, включая коммиты `7af30f5`, `916bc4a`, `bebb1bb`) проверены командой `git merge-base --is-ancestor` как **предки нашего `HEAD`** на ветке `arena/26417c08-ai-team` (влиты через `b2be5fc` и merge `5fa6153`). В `origin/main` они пока **не** входят.
- Исторический CI `pull_request` #34 на `7a21239` (`50596713136`, attempt 1) падал на Python 3.12/3.13 при прошедшем 3.11, а attempt 2 и отдельный `push` run `50596674221` зелёные; для промежуточного #33 `70bd478` наблюдался аналогичный разброс между push и PR runs. Логи тех старых failed jobs не загружались (`gh` возвращал EOF на log-host) — причина тех исторических сбоев остаётся не доказанной, флаком её не называем. В `37a7109` была устранена подмена общего `time.sleep` в одном тесте оркестратора (локальный источник `KeyboardInterrupt` в `subprocess.wait()`), но доказанной связи с теми внешними CI-сбоями нет.
- Дефекты #34, найденные на снимке `7a21239` (исключение дашборда при недоступном/symlinked каталоге состояния Supervisor, зелёный индикатор живому `stuck`/stale-heartbeat процессу, проверка только legacy pid-файла при переключении репозитория), **исправлены в текущей ветке `arena/26417c08-ai-team`**, но **не внесены в удалённую ветку самого PR #34** (`fix/telegram-autonomy-supervisor-ui` по-прежнему указывает на `7a21239`).

## Рекомендуемая классификация 18 открытых PR (только для решения владельца)

По `gh pr list --state open` на GitHub открыты ровно **18** PR:
`#4, #5, #6, #7, #8, #9, #10, #11, #12, #13, #14, #15, #16, #18, #25, #26, #33, #34`.
Владелец ранее закрыл (#1–3, #17, #19–24, #27–32) или слил часть старых PR — их списки открытых их не включают, агент их не трогал.

### Класс 1 — Интегрированы в `arena/26417c08-ai-team`, ожидают решения владельца по слиянию в `main` (2 PR)
| PR | Head / Base | Что это и рекомендация владельцу |
|---|---|---|
| **#33** | `6a74e3e` / base `main` (`arena/f4ae39c6-ai-team`) | Основной стек AUTONOMY 3.0, уже содержится в `arena/26417c08-ai-team`. Не закрывать как «устаревший» без переноса кода: его содержимое в `main` ещё не влито, но вся его работа уже проверена в нашей объединённой ветке. Решение (сливать ли #33 отдельно или закрыть в пользу сводного PR с ветки `arena/26417c08-ai-team`) — за владельцем. |
| **#34** | `7a21239` / base `arena/f4ae39c6-ai-team` (ветка #33) | Telegram-панель от Supervisor, тоже уже интегрирована в нашу ветку вместе с исправлениями панели и supervisor-зависимых путей. Если владелец сливает #33 в `main` раньше нашей ветки — после #33 перенацелить base #34 на `main` (делает владелец, не агент), учитывая, что исправления найденных в #34 дефектов есть в `arena/26417c08-ai-team`. |

### Класс 2 — Старые stacked-ветки до эпохи AUTONOMY 2/3 (`main` = `f11c237` их историю давно обошёл; агент НЕ закрывает) (16 PR)
PR: **#4, #5, #6, #7, #8, #9, #10, #11, #12, #13, #14, #15, #16, #18** (14 штук) и **#25, #26** (2 штуки) — всего 16.

Проверяемые факты (командным способом проверено по объектам локального репозитория):
- Все их GitHub `baseRefName` — старые тематические ветки (`feat/model-management-safety`, `feat/performance-intelligence`, `feat/continuous-task-dispatcher`, `fix/strict-review-verdict`, `fix/resume-execution-snapshot`, `feat/isolated-task-worktrees`, `feat/isolated-worktree-execution`, `feat/worktree-task-binding-recovery`, `integration/validate-pr23-pr24`), а **не `main`**.
- По `git rev-list --count` их head SHA отстают от текущего `origin/main` (`f11c237`) на **99 коммитов** (для #4–#16, #18; `behind_main=99`) или на **82 коммита** (для #25 и #26; `behind_main=82`). Их точки ответвления не содержат позднейшую интеграцию AUTONOMY 2 / Quality Engine и AUTONOMY 3.0.
- Официальный аудит открытых PR, влитый в `origin/main` коммитом `239a43b` («AUTONOMOUS QUALITY ENGINE Part D: stale-PR audit and documentation»), уже зафиксировал в `docs/ACCEPTANCE_QUALITY_ENGINE_21.md` (раздел аудита PR) итог по этой группе из 16 PR: **«оставлены открытыми; повторно не сливаются»** (старые PR больше не сливаются повторно; их судьбу — оставить как архив или закрыть комментарием владельца — решает только владелец).
- Детализация по **#25** (`24324e5`, `fix/provider-transport-billing-safety` → `integration/validate-pr23-pr24`) и **#26** (`7b8eed8`, `fix/router-policy-budget-safety` → та же интеграционная база): их тематическая линия вошла в историю `origin/main` через интеграционный merge `0292082` («Merge Universal Provider Platform and autonomous core (PR #19, #22-#27) with existing lineage», предок `origin/main`) и последующие коммиты в `origin/main` (`1ae421d` — защита provider transport/paid dispatch, `1758925` — харднинг route policy budgets и rolling cooldown accounting, `5e11aa0` и др.). Сами SHA `24324e5` и `7b8eed8` по `git cherry` дают несовпадающие по patch-id коммиты относительно итоговой (починенной) линии в `main` — сливать их старые ветки поверх нынешнего `main` опасно из-за возврата старых версий файлов.
- Отдельно отмеченные в старых заметках «опасные для `main` предки» `06fd51fa` и `23f4a2d5` проверены командой `git merge-base --is-ancestor`: они **уже являются предками `origin/main`** (поэтому причина не мержить #4–#16/#18 — не «непопавшие в `main` предки `06fd51f`», а их собственные 99 коммитов устаревшего diff и чужие базовые ветки, как записано в аудите Quality Engine).

## Выполнено в текущем checkout сессионной ветки `arena/4d0c94d6-ai-team` (рабочее дерево перед пушем)

### Панель автономии и Supervisor — честное состояние, без ложного зелёного
- `ai_team/supervision.py` и `ai_team/supervisor.py`:
  - `collect_autonomy_status` и форматирование отчёта (`format_autonomy_report`) при недоступном каталоге состояния (например, symlink на `supervisor` в `XDG_STATE_HOME`) не выбрасывают необработанное исключение наружу, а Telegram-панель показывает честное сообщение **«Состояние автономии временно недоступно»** вместо падения кнопки/дашборда.
  - Зелёный индикатор ставится только при подтверждённо живом и работоспособном состоянии с нормальным `status` и свежим heartbeat: `status="stuck"`/`hung`, просроченный heartbeat или мёртвый процесс с меткой `running` не показываются здоровыми.
  - Усилена работа с orphan-процессами (`_adopt_orphan` в supervisor), карантин/битый `state.json`, устойчивость чтения `read_json_file` (отказ на symlink, не-обычный файл, размере >1 МБ, битом JSON/UTF-8) и атомарной `write_json_file` (`mkstemp` в приватном каталоге, `0600`, `fsync` файла, `os.replace`, проверка отсутствия symlink у файла и родителя).
- `ai_team/telegram_controller.py`:
  - Экран панели автономии и дашборд используют единый источник `collect_autonomy_status`, а `_show_system_log` читает хвост `supervisor.log` через `os.open(..., O_NOFOLLOW|O_NONBLOCK)` с проверкой `S_ISREG` через `fstat` (не блокируется на FIFO и не идёт по symlink), читает последние 16 КБ, отбрасывает первый (возможно обрезанный) кусок строки, маскирует секреты **до** ограничения длины и отдаёт последние целые строки в лимите Telegram (`<3200` символов).
  - Маскирование секретов `_redact_secrets` расширено общим каноническим набором `ai_team.secret_scan.SECRET_PATTERNS` (плюс форматы Telegram-токенов, `sk-`, `AIza`, `gh*`, Bearer, `KEY=...`), поэтому GitHub/PRIVATE KEY/Bearer токены в журнале маскируются, а токен бота также маскируется в верхнеуровневом сообщении `main()` об ошибке запуска.
  - В `tests/test_autonomy3_telegram.py` добавлен `addCleanup(self.controller._stop_heartbeat)` — устранён источник плавающего падения полного `pytest` (`Directory not empty` в `TemporaryDirectory` из-за фонового потока heartbeat).

### Уведомления: недоставка в Telegram больше не «съедает» алерт на 5 минут
- `ai_team/notify.py` + `ai_team/supervision.py`:
  - `should_notify` сохраняет свой атомарный контракт для прямых unit-тестов (дедуп-окно по `NOTIFICATIONS_FILE` под `locked_file(NOTIFICATIONS_LOCK)`).
  - В `Notifier.send`: если `sender` выбросил исключение (Telegram/сеть недоступны), вновь записанная отметка дедупликации откатывается (`_rollback_undelivered_notification` под той же блокировкой и только если метка всё ещё равна нашему `stamp`), и `send` честно возвращает `False`. Повторная попытка после восстановления связи не блокируется интервалом 300 с.
  - При отсутствии настроенного sender контроллер по-прежнему печатает локальное сообщение `[уведомление:...]` в `stderr` (для офлайн-совместимости) и также откатывает резерв дедупа.
  - Повторно проверено, что **после успешной доставки** окно антиспама `min_interval` соблюдается (`should_notify` возвращает `False` в пределах интервала).

### Router free-only, cooldowns, бюджет и провайдеры
- `ai_team/router_cooldowns.py`: fail-closed поведение при битых значениях `failures`/`retry_at` (`corrupt`, `NaN`/`inf`/`1e20`, отрицательные и гигантские целые): нормализация `failures` в `[1..16]`, отказ записи при `NaN` часов (`RouterCooldownError`), ограничение верхней границы ожидания cooldown (`MAX_BACKOFF_SECONDS`), защита файла (`flock` через `.lock`, атомарная замена).

### Повторная финализация Router Budget: ровно один терминальный переход (коммит `374b078`)

Аудит прошлого раунда нашёл реальный дефект в `ai_team/router_budget.py`: `settle_router_budget()` дописывал `ticket_id` в `released_ids`, но **не проверял** его перед повторным списанием, а `settle(..., None, ...)` не сохранял завершённый ticket вообще. Воспроизведено до исправления: повторный settle копией ticket занижал дневные счётчики до 0, а release копией после `settle(None)` снимал сохранённый резерв неудачного запроса. Исправление — единый терминальный механизм для settle и release:

- `finalized_ids` в дневной записи: проверка «уже завершён», изменение счётчиков и запись id выполняются в одной критической секции под `flock` и сохраняются одним атомарным `os.replace`; первый терминальный переход (успешный settle, неудачный settle с `actual_tokens=None`/отрицательным значением либо release) выигрывает, все последующие — no-op для той же копии, объекта, другого процесса и после перезапуска процесса.
- Легаси-совместимость: прежний ключ `released_ids` читается как часть `finalized_ids` и мигрирует при следующей записи; не-списочный повреждённый `finalized_ids`/`released_ids` — fail-closed `RouterBudgetError` без изменения файла и с освобождённым локом.
- Размер и очистка: списки живут внутри дневных записей и удаляются только вместе с записью при скользящей 7-дневной очистке в `reserve()` (после этого settle по отсутствующей записи fail-closed, а release с валидным `ticket_id` пересоздаёт лишь zero-counter tombstone того же дня — мутация чужих счётчиков невозможна, см. коммит `2d3287c`). Тихая обрезка списка запрещена: при достижении `MAX_FINALIZED_IDS_PER_DAY = 256` операция завершается fail-closed ошибкой, файл не меняется.
- Ticket без `ticket_id` (ручные/легаси-объекты): только same-object идемпотентность через маркер `adjusted`; межкопийная дедупликация без постоянного идентификатора невозможна и не обещается. Билеты из `reserve_router_budget()` всегда несут `ticket_id` (pid + `time_ns` + случайный суффикс).
- Production-путь `.codex/tools/ai_team_orchestrator.py` (`_router_generate_ex`): резерв создаётся до диспетча, settle вызывается после каждой попытки, `finally` страхует незавершённый ticket как неудачный (полный резерв остаётся списан); добавленное ограждение в `finally` не даёт исключению повторного settle маскировать исходную ошибку (резерв при этом остаётся списанным — безопасная сторона). `release_router_budget` production-вызывающих по-прежнему не имеет; `ai_team/telegram_controller.py` и статусная команда читают только `router_budget_status()`.
- Регрессии: новый класс `TerminalIdempotenceTests` в `tests/test_router_budget.py` (**21 тест**): двойной settle объектом и копиями, `settle(None)` → release копией, release → settle, settle → release, многократные release, отрицательный `actual_tokens`, битые `actual_tokens` без финализации, barrier-синхронизированные конкурентные settle шести процессов, гонка settle-vs-release (ровно один терминальный исход), потоки, финализация свежим процессом (перезапуск) в обе стороны, повреждённые `finalized_ids`/JSON целиком, легаси `released_ids`, капа списка fail-closed, атомарный retry после сбоя сериализации, отсутствие отрицательных счётчиков и свобода flock вторым процессом во всех путях. Проверяется конкретное JSON-состояние до/после.

### Release при исчезнувшей дневной записи: tombstone, а не молчаливый пропуск (коммит `2d3287c`)

Последующий аудит нашёл оставшуюся replay-дыру именно в `release_router_budget()`: если дневная запись билета исчезала (ручное удаление записи дня при сохранённой схеме JSON), release молча возвращался, ничего не сохраняя. Тогда новая резервация B на тот же UTC-день создавала свежую запись, а скопированный устаревший билет A при повторном release вычитал уже резервацию B. Исправление (тот же механизм, что у `_finalize_failed_settlement`, коммит `2d3287c246280dec9e8fb6c979dd4c0704f526c0`):

- Исчезнувшая запись + валидный постоянный `ticket_id`: под тем же `flock` и тем же атомарным сохранением записывается zero-counter tombstone `{"requests": 0, "tokens": 0}` с финализированным id; in-memory маркер `adjusted` ставится только после успешного сохранения (сбой сохранения → билет не помечен, файл неизменён, повтор безопасен). Последующая резервация того же дня сохраняет `finalized_ids` tombstone, поэтому устаревшие копии A больше не могут изменить счётчики B ни release, ни settle.
- Существующая, но не-словарная запись дня (включая явный JSON `null` — он отличается от отсутствующего ключа проверкой `day not in days`): fail-closed `RouterBudgetError`, билет не помечается завершённым, успешный release не сообщается, исходный файл сохраняется байт-в-байт. Автоматического восстановления нет сознательно: оператор вручную (с резервной копией ledger) чинит или удаляет повреждённую запись дня — иначе тихий сброс счётчиков/id открыл бы те же replay-дыры.
- Ticket без `ticket_id` при исчезнувшей записи: только same-object in-memory маркер (как в `_finalize_failed_settlement`) — постоянного id для tombstone у него нет, межкопийная защита для таких ручных билетов по-прежнему не обещается.
- Соседняя семантика не ослаблялась: уникальность `finalized_ids`, миграция легаси `released_ids`, fail-closed капа на день, no-op повторов, освобождение `flock` на каждой ветке (второй процесс захватывает лок немедленно), гонки reserve/settle/release и запрет отрицательных счётчиков покрыты прежними тестами и тремя новыми: `test_release_missing_record_replay_cannot_subtract_later_reservation`, `test_release_non_dict_day_record_raises_preserves_bytes_and_frees_lock` (параметризована значениями строка/число/список/`null`/`true`), `test_release_missing_record_save_failure_does_not_mark_and_is_retryable`. Три прежних теста, утверждавших старое fall-through поведение (release при отсутствующей/не-словарной записи «ничего не меняет и не падает»), обновлены под новую семантику с более сильными проверками (tombstone в JSON, байт-в-байт неизменность файла, ошибка, свобода лока) — ни одна другая существующая проверка не ослаблялась.

### Числовой overflow: `float(10**1000)` и лимит цифровой длины `json.loads` (коммит `3c2c8ff`)
Класс дефектов закрыт целиком, а не точечно: `float()` на гигантском JSON-целом
(`10**1000` > ~1.8e308) бросает `OverflowError`, а `json.loads` на целом длиннее
4300 цифр (CPython int-string limit) бросает **обычный `ValueError`**, а не
`JSONDecodeError`. До исправления эти исключения либо падали наружу в
Telegram-панели/status/watch-цикле, либо считались вызывающими «cooldown нет»
(обход охлаждения), либо оставляли `flock` неподнятым в `_LedgerLock.__enter__`
(дедлок последующих операций ledger).
- `ai_team/router_cooldowns.py`: overflow-safe `_safe_float` в `_active_retry_at`
  и проверке часов `_mark_route`; валидация `retry_after` с проверкой знака на
  `int` **до** `float()` (отрицательные гиганты → `ValueError`, положительные
  гиганты `10**1000`/`10**9` → зажим к `MAX_BACKOFF_SECONDS`, как раньше
  `10**9`); `_read_locked` ловит `ValueError`+`RecursionError` и превращает в
  `RouterCooldownError` (файл-лок при этом снимается); не-конечные поля
  соседних записей вычищаются при чтении, чтобы `allow_nan=False` не блокировал
  запись легитимного cooldown другой маршрута (раньше — молчаливый обход).
- `ai_team/router_errors.py`: overflow-safe `to_record()`/`retry_after_of()`
  (`10**1000` → зажим к 24 ч, `NaN`/`inf`/`bool`/строки → `None`) и защита
  `__str__` от `{10**1000:g}` (`OverflowError` при форматировании сообщения).
- `llm_router.py` `BudgetLedger`: `_is_finite_number`/`_ledger_count`/
  `_ledger_money`; `reserve`/`settle`/`release` проверяют **все** поля,
  прочитанные из файла, **до** мутаций (повреждение → `RuntimeError` fail-closed,
  прежний JSON не перезаписывается); `actual_tokens`/`actual_cost_usd` и
  денежные поля с `10**1000`/`inf`/`NaN`/строками → `ValueError`/`RuntimeError`
  вместо `OverflowError`; `_LedgerLock.__enter__` снимает `flock` при **любом**
  исключении (`BaseException`) и оборачивает `ValueError` в fail-closed
  `RuntimeError`; `summary()` сделан read-only (`persist=False`) и не падает на
  `NaN`/гигантских `cost_usd` (нечисловые значения пропускаются).
- `ai_team/router_budget.py`: `json.loads`-`ValueError` → `RouterBudgetError`,
  `_coerce_count` (bool/строки/`inf`/`NaN`/`10**1000` → `RouterBudgetError`),
  `allow_nan=False` в `_save_and_unlock`.
- Отказоустойчивость вызывающих: Dispatcher `_router_decision` и
  `_watch_delay` оркестратора при нечитаемом cooldown-файле больше не resumes
  остывшие маршруты и не роняют цикл — ограниченное ожидание (`≤900 c`) с
  уведомлением владельца раз в час и автовосстановлением после починки файла;
  `llm_router.generate` при нечитаемом cooldown-файле не делает HTTP-запрос
  (fail-closed `RouterCooldownError`); `config_health` показывает проблему
  вместо ложной «готовности»; `telegram_controller` — overflow-safe
  `Retry-After` из тела ответа и `_poll_retry_delay` (потолок 180 c);
  разбор заголовка `Retry-After` отбрасывает не-конечные подсказки, чтобы
  локальный backoff всё равно записывался (раньше подсказка `1e400` → `inf` →
  `ValueError` в `mark_route_failed` молча глушился → cooldown не записывался).
- Регрессионные тесты: `tests/test_numeric_overflow_regressions.py`
  (**24 теста, 118 подтестов**): `retry_at` = `Infinity`/`NaN`/`1e20`/`10**1000`,
  JSON-целые на 4301+ цифр (`RouterCooldownError` + снятие `flock`),
  `retry_after` = `10**1000`/отрицательные/`bool`/строки, битый объект `routes`,
  переполнение финансовых полей `BudgetLedger`/`router_budget` (fail-closed,
  прежний JSON цел, `flock` свободен), fail-closed Dispatcher/watch/generate,
  overflow-safe Telegram/`Retry-After`. Итог локального прогона: **1000 passed,
  241 subtests passed**.
- `llm_router.py`:
  - Атомарная запись `_atomic_json` (`allow_nan=False` — `NaN` невозможно сериализовать в ledger/конфиг, файл остаётся прежним).
  - `_LedgerLock.__exit__` перезаписывает файл **только** при отсутствии исключения (`exc_type is None`); при любой ошибке в транзакции блокировка снимается (`LOCK_UN` + close), а исходный JSON остаётся нетронутым.
  - `BudgetLedger.reserve` проверяет: числа/не-bool/конечность `cost_estimate_usd` и `daily_budget_usd` (отвергает `NaN`/`inf`/`bool`), неотрицательность `cost_estimate_usd` (`0..1_000_000`) и `daily_budget_usd`, а также целочисленность и диапазон `estimate_tokens` (`int`, не `bool`, `0..100_000_000` — раньше отрицательный `estimate_tokens` мог уменьшить `reserved_tokens` и сломать следующие проверки счётчика!). Состояние `day` на отрицательные/`bool`/`NaN` поля проверяется до любого расчёта (при повреждённых полях ledger запрос блокируется `RuntimeError`).
  - В скользящем 60-секундном окне `requests_per_minute`/`tokens_per_minute` учёт токенов событий (`_event_token_weight`) не допускает вычитания из лимита из-за битых отрицательных `tokens` в JSON (консервативный возврат к `reserved_tokens` события).
  - `AdapterError` (`provider_platform.py`) маппится в `ProviderError` с сохранением `transient`, `status`, `retry_after`, `category` и `uncertain_result`, а базовый `ProviderPlatformError` вокруг обращений к реестру обрабатывается отдельно (`provider_configuration` / откат на legacy `PROVIDERS`, проверка доступности модели в каталоге).
- `ai_team/provider_platform.py`: `AdapterError.__str__` (и наследники `ProviderPlatformError` в пути ошибок адаптера) маскируют секреты (`api_key=...`, `Bearer ...`, `sk-...`) через `redact_text`, чтобы даже сообщения об ошибках платформы не выносили ключи в логи или Telegram.
- Платные маршруты не включались; проверено, что `policy` отклоняет `router_paid_routes`, `tookenclub` и неподтверждённые модели.

### `redact()` больше не режет секрет на границе обрезки и не теряет хвост
- **Найдено новым тестом переполнения лога:** `ai_team/runtime_monitor.py` делал `value[:4000]` **до** применения regex-замен секретов. Это (1) разрезало токен на символе 4000 так, что оставшаяся короткая часть `sk-or-...` не матчилась шаблоном и попадала в «очищенный» текст, и (2) выбрасывало самые свежие строки хвоста лога.
- Исправлено: добавлена `redact_text(text, limit=None)` — сначала применяются все `SECRET_PATTERNS` ко всему тексту, и только потом длина ограничивается `limit` (если `limit` задан). `redact()` для `str` вызывает `redact_text(value, limit=4000)` — теперь `redact_text` применяется ко всем ключам целиком, а после замены уже маскированного текста на `[:limit]` остаётся максимум обрезок плейсхолдера `[секрет скрыт]`, но не самого токена.

### Диспетчер, завершение авто-конвейера и resume после прерывания
- `ai_team/dispatcher.py`:
  - Задачи с `auto_pipeline_complete is True` (при которых оркестратор оставляет `status="reviewed"`) пропускаются в `decide` и `step` и считаются продвижением в `_after_run` (не накапливают ложные `task_failures` и не запускают бесконечный `watch` на уже завершённой задаче).
  - Новое исправление по `status="created"` + `auto_pipeline=True`: `run_full_task` сохраняет задачу в `TaskStore` со статусом `created` до захвата `task_lock` для этапа `plan`. Раньше при падении до начала `plan` наша ветка `Dispatcher` оставляла такую задачу вечно («статус не требует действий»), хотя legacy `_dispatch_watch_all_candidate` специально переводил её в `interrupted`/`plan`. Теперь `_handle_active_stage` под тем же `leases_mod.hold_task_lock` переводит такую pre-plan `created` задачу в `interrupted` с `interrupted_stage="plan"`, `recovery_paths`/`recovery_hashes` (только если не стоит `pause_requested`, не стоит `auto_pipeline_complete` и нет уже привязанного `worktree`), и дальше она штатно возобновляется через `resume <id>` (с проверкой free-only маршрута).
  - В `run()` в `finally` добавлен `join(timeout=2.0)` для потока heartbeat после `_heartbeat_stop.set()`, чтобы поток не переживал завершение и не писал в чужие каталоги состояния.
- `.codex/tools/ai_team_orchestrator.py`:
  - `watch_task` завершается сразу при `auto_pipeline_complete is True` и больше не считает промежуточный статус `reviewed` терминальным для `auto_pipeline=True`: на `reviewed` (APPROVE) вызывает `continue_auto_pipeline`, чтобы задача корректно пометилась `auto_pipeline_complete=True` (в том числе read-only планы) или пошла в bounded Repair при `CHANGES_REQUIRED`.
  - При переводе задачи в `interrupted` сбрасывается устаревший `pause_stage` (`""`); в `_resume_task_unlocked` для `status == "interrupted"` выбирается приоритет `interrupted_stage or pause_stage` (раньше старый `pause_stage="plan"` после прерывания на `review` заставлял повторять `plan` вместо свежего `review`).

### Терминальный слой Termux/Android: `50-ai-team.sh` и `AI_TEAM_PROJECT_ROOT`
- `scripts/termux/boot/50-ai-team.sh`:
  - При старте читает `${XDG_CONFIG_HOME:-$HOME/.config}/ai-team/service.env`, если это обычный файл и **не symlink** (symlink игнорируется и фиксируется в `~/.ai-team-boot.log`).
  - Уважает `AI_TEAM_ROOT` (по умолчанию `$HOME/ai-team`) и `AI_TEAM_PROJECT_ROOT` (из окружения или `service.env`, что критично при неинтерактивном запуске Termux:Boot без `~/.profile`).
  - При заданном `AI_TEAM_PROJECT_ROOT` проверяет, что каталог существует, делает `cd` в него, экспортирует переменную и вызывает `"$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$AI_TEAM_PROJECT_ROOT" start` (один аргумент пути — пути с пробелами не разбиваются).
  - Если `AI_TEAM_PROJECT_ROOT` не задан, делает `cd "$AI_TEAM_ROOT"` и запускает `start` (не остаётся в случайном `$PWD`).
  - При несуществующем `AI_TEAM_PROJECT_ROOT` или отсутствующем/неисполняемом `scripts/ai-team-service` сервис НЕ запускается в чужой каталог, пишется понятная строка `ERROR: ...` в `~/.ai-team-boot.log`, а код выхода хука всегда `0`.
- `scripts/termux/install-boot.sh`: поддерживает `--project-root PATH` (или `AI_TEAM_PROJECT_ROOT`), записывает `AI_TEAM_ROOT` и `AI_TEAM_PROJECT_ROOT` в `service.env` атомарно через временный файл с `chmod 0600` и сохраняет права `0700` на каталог `~/.termux/boot` и скрипт `50-ai-team.sh`. Без флага существующий `service.env` не затирает.
- Составлен документ приёмки на реальном устройстве `docs/TERMUX_18_SCENARIOS.md` (**18 сценариев**, у каждого явный **`DEVICE VERIFIED=нет`**) и написана 1:1 ему соответствующая локальная матрица `tests/test_termux_scenarios_matrix.py` (18 тестов на реальных `sh`-скриптах во временных `HOME`/`XDG`, без запуска настоящих демонов и без сети).

### Opt-in скрипт живого Telegram smoke (без сети в CI)
- Создан `scripts/telegram_smoke_test.py` (исполняемый, `0755`) строго по `docs/TELEGRAM_SMOKE_TEST.md`:
  - По умолчанию (без `--run` или с `--preflight`) работает офлайн: печатает чек-лист из 9 пунктов владельца и статусы предусловий без открытия сокетов и без запуска контроллера.
  - В режиме `--run` возвращает код `2` (отказ) **до** запуска каких-либо процессов или API-вызовов, если не выполнено хотя бы одно из предусловий: точная строка `AI_TEAM_TELEGRAM_SMOKE=I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT`; явные `XDG_CONFIG_HOME` и `XDG_STATE_HOME` (не symlink, существующие каталоги, не равные `~/.config`/`~/.local/state`/`$HOME`); отдельный disposable Git-корень (`git rev-parse --show-toplevel` совпадает с ним, не равен checkout AI TEAM); `load_config()` принимает `telegram-controller.json` (`0600`, не symlink, валидный формат токена и `int` `owner_telegram_id`); `load_policy()` принимает free-only политику (отсутствие free-маршрутов допускается для безопасного теста fail-closed на шаге 5, платные/неизвестные поля и провайдеры — отклоняются); `--duration` ограничен конечным числом `10..1800` секунд.
  - При полном прохождении гейтов запускает контроллер **из кода установки** (`TEAM_ROOT/ai_team/telegram_controller.py` с `PYTHONPATH=TEAM_ROOT`), ограниченное по времени окно наблюдения и остановку своего ребёнка по `SIGINT` с ограниченным ожиданием. Токен бота никогда не печатается и заменяется на `[секрет скрыт]` в любом выводе дочернего процесса.
  - Сам скрипт не присваивает `INTEGRATION TESTED` или `DEVICE VERIFIED` — эти статусы ставит только владелец после сверки 9 пунктов.
- Покрыт `tests/test_telegram_smoke_script.py` (30 тестов), где автоматически запрещены исходящие сетевые соединения (`socket.socket.connect`/`connect_ex`/`create_connection` выбрасывают `AssertionError`).

### Durability-матрица (14 сценариев) и глобальная изоляция тестов
- Создан `tests/test_durability_matrix.py` (`pytestmark = pytest.mark.integration`, офлайн, во временных `XDG_*`/Git-репозиториях) — **14 сценариев**:
  1. очередь переживает рестарт объекта `TaskStore` со всеми задачами;
  2. отсутствие подтверждённых free-маршрутов в policy → `RouterPolicyError` (пауза без paid-fallback), возвращение free-маршрута в policy → маршруты снова читаются;
  3. бюджет (`daily_budget_usd`) блокирует превышение через `CostBudgetExceeded` в новых экземплярах `BudgetLedger` на диске и корректно освобождается `release` (не `reserve` сбросом!);
  4. два экземпляра `Dispatcher` одновременно — только один захватывает `dispatcher.lock` (второй получает `DuplicateInstanceError`);
  5. `SIGKILL` процессу-держателю lock → ядро освобождает `flock`, `try_lock` сразу успешен; мёртвый воркер по PID → `lease_active=False` и `reclaim_stale_leases` удаляет lease, а живой воркер защищён;
  6. `SIGKILL` держателю `supervisor.lock` → блокировка снова берётся без ручного удаления lock-файлов;
  7. повреждённый JSON состояния Supervisor → карантин (`.corrupt-*`) и рабочее `default_state` (`desired` сохраняется как ключ); битая JSON-запись одной задачи изолирована (`last_list_errors`) и не стирает соседние задачи или сам файл для разбора владельцем;
  8. сбой `os.replace` при атомарной записи → старый валидный JSON цел, частичная запись не появилась;
  9. конкурентная запись со старой `revision` → `TaskConflictError`, запись победившего изменения не перезаписана;
  10. восстановление прерванной задачи: пока `task-<id>.lock` держится живым процессом — статус остаётся `executing`, после освобождения lock — переводится в `interrupted`/`interrupted_stage="execute"`;
  11. переполнение лога (`>160 КБ` с фейковым `sk-...` ключом) → экран журнала ограничен по длине (`<4000` символов), содержит самый свежий хвост и **не содержит** ни ключа, ни его обрезков; `read_json_file` отклоняет файл `>1 МБ` `SupervisionError`;
  12. недоступность Telegram и повторные ошибки отправки: `Notifier.send` не кидает исключений наружу, не подменяет их ложным «всё хорошо» (`return False`) и после восстановления сети доставляет алерт (rollback дедупа при сбое), после чего антиспам работает снова;
  13. межпоточная взаимоисключительность `hold_task_lock` — второй поток не входит в критическую секцию, пока первый держит `flock`;
  14. холодный перезапуск: новые экземпляры `TaskStore` и `SupervisorStateStore` читают сохранённые `status`/`revision`/`auto_pipeline`/`desired` из диска без потерь, `supervisor.lock` после чистой остановки свободен.
- Создан `tests/conftest.py`:
  - авто-фикстура `autouse` для каждого теста перенаправляет `HOME`, `XDG_STATE_HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME` в собственный временный каталог `tmp_path` через `monkeypatch` и удаляет из окружения ambient-переменные ключей LLM/Telegram и `AI_TEAM_TELEGRAM_SMOKE`. Проверено повторным полным прогоном: тесты больше не пишут в реальный `~/.local/state/ai-team` (`mtime` файлов состояния Router перестал обновляться);
  - авто-маркер `fast` ставится всем тестам, не помеченным `integration` или `soak`; маркеры `fast`, `integration`, `soak` зарегистрированы в `pyproject.toml` (в `pytest --markers` видны описания на русском, warnings по неизвестным маркерам нет).
- Реальный файл песочницы `~/.local/state/ai-team/router-cooldowns.json` (содержавший сделанную ранее тестовую запись `"failures":"corrupt"` для `gemini/gemini-3.5-flash-lite`) атомарно очищен до `{"schema_version": 1, "routes": {}}` с правами `0600`; `router-cooldowns.lock` и другие lock-файлы **не удалялись** (inode lock сохранён). Ранее созданные тестами до введения `conftest.py` записи в `router-usage.json`/`router-audit.json` и каталогах `orchestrator/`/`projects/` в `~/.local/state/ai-team` специально **не удалялись** из ограничения «не удалять данные» (это тестовый мусор песочницы, созданный сегодня нашими же прогонами, не пользовательские данные и не секреты).

### CI workflow и линтер
- `pyproject.toml`: включены правила Ruff `select = ["E9", "F"]` (ранее стоял только `F401`, поэтому `F821`/`F841` пропускались; сейчас все найденные `F841`/`F541` вычищены, в том числе сделаны явные `_ = ...` / удаление неиспользуемых локальных переменных). Скрытый каталог `.codex` проверяется явным путём `.codex/tools` (дефолтный поиск по `ruff check .` пропускает `.codex/`!).
- `requirements-dev.txt`: закреплены `pytest` и `ruff==0.17.8`.
- `.github/workflows/tests.yml`:
  - новый job `static-checks` (Python 3.11, `pip install -r requirements-dev.txt`, `python -m ruff check ai_team scripts .codex/tools llm_router.py tests`, `python -m compileall -q -f ...`, офлайн `--help` для `llm_router.py`, `ai_team.supervisor`, `ai_team.dispatcher`);
  - job `test` на матрице Python 3.11/3.12/3.13 (`fail-fast: false`): `health_check.py`, полный `pytest -q`, офлайн soak `scripts/telegram_controller_soak.py --run --iterations 2000` (Fake API кидает при сети, потолок — 2000 updates). Живой Telegram smoke в CI не вызывается.

### Тесты новых правок
- Новые наборы тестов (все офлайн):
  - `tests/test_autonomy3_pipeline_continuity.py` (`integration`, 6 тестов: `dispatcher` не перезапускает completed `auto_pipeline` и не считает его failure; `watch` на `reviewed` APPROVE ставит `complete` без повторного execute; `reviewed` CHANGES_REQUIRED → 1 repair → APPROVE; resume прерванного `review` игнорирует старый `pause_stage="plan"` и старый APPROVE и делает свежий `review`; сбой resume `review` ставит `interrupted`/`interrupted_stage="review"` и чистит `pause_stage`). На старом коде `HEAD` подтверждено, что ключевые проверки этого набора дают RED.
  - `tests/test_durability_matrix.py` (`integration`, 14 тестов).
  - `tests/test_termux_scenarios_matrix.py` (`integration`, 18 тестов).
  - `tests/test_telegram_smoke_script.py` (`fast`, 30 тестов).
  - `tests/test_router_and_supervisor_hardening.py` (`fast`, 12 тестов, включая границу `redact` на символе 4000).
  - `tests/test_telegram_autonomy_panel_regressions.py` (`fast`, 6 тестов панели: symlink state не падает, `stuck`/stale heartbeat не зелёные и т.д.).
  - `tests/test_dispatch_created_and_budget_hardening.py` (6 тестов: восстановление pre-plan `created` с задачей `auto_pipeline=True`, пропуск при чужом `task_lock`, ручная `created` без `auto_pipeline` не трогается, границы `BudgetLedger.reserve` и TPM-окно при отрицательном `tokens`, откат `_LedgerLock` при исключении).
  - `tests/test_status_docs_consistency.py` (`fast`) — закрепляет машинную проверку 6 статусов и `DEVICE VERIFIED=нет` в статусных документах.
  - `tests/test_bounded_offline_soak.py` (`soak`, 1 тест) — ограниченный офлайн-soak `telegram_controller_soak.py` на 400 фейковых update с запретом сети.

## Статусная дисциплина в документах

Обновлены 9 статусных/приёмочных документов (`docs/AUTONOMY_3_EXECUTION_STATUS.md`, `docs/AUTONOMOUS_DEVELOPMENT_STATUS.md`, `docs/ARENA_CONTINUATION_STATUS.md` — этот файл, `docs/ACCEPTANCE_AUTONOMY2_VISION11.md`, `docs/ACCEPTANCE_QUALITY_ENGINE_21.md`, `docs/VISION_FREE_MODEL_TEST.md`, `docs/DEPLOYMENT_TERMUX_24_7.md`, `docs/GITHUB_INTEGRATION.md`, `docs/TELEGRAM_CONTROLLER.md`), а также новый `docs/TERMUX_18_SCENARIOS.md`:
- везде используются шесть базовых статусов: IMPLEMENTED, UNIT TESTED, CI VERIFIED, INTEGRATION TESTED, DEVICE VERIFIED, PRODUCTION READY; в этом раунде в таблицы статусов дополнительно разведены LIVE TELEGRAM VERIFIED и LIVE FREE ROUTER VERIFIED (оба — «нет»: живых вызовов не выполнялось), чтобы живой контур не маскировался под офлайн-проверки;
- противоречивое заявление об отсутствии оставшейся работы из `docs/AUTONOMY_3_EXECUTION_STATUS.md` удалено и заменено честным списком неподтверждённых уровней проверки;
- старые неформальные ярлыки готовности убраны из всех `docs/*.md` и `README.md` (проверяется тестом `tests/test_status_docs_consistency.py`);
- строки CLI вывода (`VISION_STATUS` со значениями `READY` / `NOT_CONFIGURED` / `VISION_UNAVAILABLE`) и коды проверок `ai-team acceptance` (`PASS`/`FAIL`/`WARNING`/`NOT_CONFIGURED`/`NOT_TESTED` с подчёркиванием — значение enum команды) сохранены в inline-code как цитаты вывода программы, а не как статусы готовности проекта.

---

## Уровни подтверждения на момент пуша

- **IMPLEMENTED** — перечисленный выше код, скрипты и тесты внесены в сессионную ветку `arena/4d0c94d6-ai-team` (содержимое включает интеграцию PR #33 и PR #34 из предшествующей ветки `arena/26417c08-ai-team`, выровнено `--ff-only` с `arena/6075cad1-ai-team` = `a93366b` поверх `663ead0`, плюс коммит кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` и этот документальный коммит) и отправлены в `origin` (push только в сессионную ветку; удалённая `arena/26417c08-ai-team` остаётся на `663ead0`). Ветка не заменяет решение владельца о судьбе PR на GitHub.
- **UNIT TESTED** — локально (изолированный venv в `/tmp`, Python 3.11.2, pytest 9.2.0, ruff 0.17.8): полный набор `pytest -q` зелёный (**1038 passed, 309 subtests passed** на коммите кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0`; на `374b078` было 1035/304, на `fa60484` — 1014/295), включая suite `tests/test_router_budget.py` (43 теста: `StrictStoredCounterValidationTests`, `ReleaseLockSafetyTests`, `TerminalIdempotenceTests` — терминальная идемпотентность settle/release по всем переходам, копии, межпроцессные гонки, рестарт процесса, повреждённое состояние, капа списка, легаси-формат, свобода flock вторым процессом, плюс три новых регрессии `2d3287c` про tombstone/non-dict/save-failure), `python scripts/health_check.py` успешен (22 обязательных файла, **110** Python-файлов синтаксиса, офлайн), `ruff check .` и точная CI-команда `ruff check ai_team scripts .codex/tools llm_router.py tests` без замечаний, точная CI-команда `python -m compileall -q -f ai_team scripts .codex/tools llm_router.py tests` чиста (голое `compileall -q -f` без путей в песочнице пытается компилировать stdlib из `/usr/lib` и падает на правах записи — это ограничение среды, а не кода; форма с `.` чиста), `git diff --check` чист, секрет-скан diff чист (шаблоны `ai_team/secret_scan.py` + независимые regex по добавленным строкам — совпадений нет), CLI `--help` чист для `llm_router.py`, `ai_team.supervisor`, `ai_team.dispatcher` (точные CI-команды), офлайн-соаки: `telegram_controller_soak.py --run --iterations 2000` → `OFFLINE SOAK PASSED: 2000 unique updates`, `pytest -m soak -q` → 1 passed, `pytest -m integration -q` → 38 passed.
- **INTEGRATION TESTED** — подтверждён только для **локальных** интеграционных сценариев на Linux без внешних сервисов (реальные процессы, `SIGKILL`, `fcntl.flock`, межпроцессный `BudgetLedger`, Git, `sh`-скрипты Termux, полный прогон `TaskStore`/`resume`/`watch` с фейковыми провайдерами, offline soak на 2,000 fake updates: `OFFLINE SOAK PASSED: 2000 unique updates`). Живой Telegram Bot API и живые LLM/Codex здесь **не вызывались** — `INTEGRATION TESTED` для живых сервисов не заявляется.
- **CI VERIFIED (частично)** — зелёные runs подтверждены для коммитов до `fa60484`: `419ecce` — run **`50697365650` = `success`** (все 4 jobs: `static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`), `3c2c8ff` — run **`50696933467` = `success`** (те же 4 jobs), `7a0eb3c` — run **`50650002478` = `success`** (плюс предыдущие `50649693504` и `50646211179` = `success`). Для `fa60484` run **`50708314116`**, для `663ead0` run **`50708874632`**, для коммита кода `374b078` run **`50713641278`** и для нового коммита кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` run **`50715793351`** созданы на точных SHA, но все jobs **не стартовали из-за блокировки биллинга GitHub Actions** (аннотация: «recent account payments have failed or your spending limit needs to be increased»; по API у всех четырёх jobs `steps=0`, шаги не выполнялись) — зелёный CI для этих коммитов не заявляется; локальная эквивалентная проверка static-checks (ruff + compileall -f + CLI) и тестовой jobs (health_check + pytest + soak + integration) на `2d3287c` зелёная на Python 3.11.2; Python 3.12/3.13 локально в этой среде отсутствуют и этим раундом не запускались.
- **DEVICE VERIFIED** — `DEVICE VERIFIED=нет` (Android/Termux устройства у песочницы нет).
- **PRODUCTION READY** — не заявляется.

### Таблица восьми статусов (факты этого раунда)

| Статус | Подтверждение |
|---|---|
| IMPLEMENTED | да — код этого раунда в коммите `2d3287c246280dec9e8fb6c979dd4c0704f526c0` сессионной ветки `arena/4d0c94d6-ai-team` (документальный коммит поверх него — финальный HEAD сессии; авторизованная ветка на удалённом GitHub остаётся на `663ead0` до fast-forward владельцем) |
| UNIT TESTED | да — локально на Python 3.11.2: `1038 passed, 309 subtests passed` |
| INTEGRATION TESTED | только локально/offline (fake API, реальные процессы/локи/Git); живые сервисы не вызывались |
| CI VERIFIED | частично — зелёные runs до `fa60484` (последний `50697365650` на `419ecce`); запуски `50708314116`, `50708874632`, `50713641278`, `50715793351` заблокированы биллингом (`steps=0`, jobs не стартовали) — зелёный CI для `2d3287c` не заявляется |
| DEVICE VERIFIED | нет — `DEVICE VERIFIED=нет`, реального Android/Termux в среде нет |
| LIVE TELEGRAM VERIFIED | нет — сетевых вызовов Telegram не выполнялось; только opt-in скрипт и офлайн-soak |
| LIVE FREE ROUTER VERIFIED | нет — реальных запросов к бесплатным провайдерам не выполнялось; только фейки/моки |
| PRODUCTION READY | нет — не заявляется до устройства, живых проверок и длительного наблюдения |

## Что остаётся за владельцем (не выполняется агентом в песочнице)

1. Выровнять авторизованную ветку обычным fast-forward: сессионная ветка платформы фиксирована как `arena/4d0c94d6-ai-team`, и агент из этой сессии пушит только в неё — удалённая `arena/26417c08-ai-team` по-прежнему точно на `663ead04e356f58f0ef6aebfc8f64b4582991e4f`, а финальный HEAD сессии (документальный коммит поверх кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0`) является её линейным потомком через `a93366b`. Проверка и fast-forward владельцем: `git ls-remote origin refs/heads/arena/26417c08-ai-team` (ожидается `663ead0…`; если ветка сдвинулась иначе — не перетирать, а сначала разобраться), затем `git fetch origin arena/4d0c94d6-ai-team && git push origin <FINAL_SESSION_HEAD>:arena/26417c08-ai-team` (обычный push без `--force`: Git отклонит не-fast-forward). Принять решение по открытым PR на GitHub (по таблице выше, включая #33, #34 и 16 старых PR) и решение о вливании ветки в `main` (агент `main` не трогает и PR не сливает/не закрывает); после снятия биллинговой блокировки GitHub Actions повторно запустить CI на точном итоговом SHA (`gh run rerun 50715793351` или новый push) и проверить, что шаги тестов действительно выполнялись во всех четырёх jobs (`steps > 0` у каждого job) — до этого CI для `2d3287c` остаётся billing-blocked, а не зелёным.
2. Выполнить 18 сценариев `docs/TERMUX_18_SCENARIOS.md` на своём Android-устройстве (`docs/DEPLOYMENT_TERMUX_24_7.md`) и заполнить фактические результаты; без этого статус остаётся `DEVICE VERIFIED=нет`.
3. При желании проверить живой Telegram пульт на **отдельном тестовом боте** и одноразовом проекте владельца по `docs/TELEGRAM_SMOKE_TEST.md` с помощью opt-in скрипта `scripts/telegram_smoke_test.py` (строго с явным `AI_TEAM_TELEGRAM_SMOKE` и изолированными `XDG_*`), затем — при желании — прогонить `docs/ACCEPTANCE_AUTONOMY2_VISION11.md` и `docs/VISION_FREE_MODEL_TEST.md` только на подтверждённых бесплатных моделях и только по решению владельца.
4. Наблюдать за длительной (многочасовой) работой на устройстве — до этого `PRODUCTION READY` остаётся не заявляемым.

## Известные ограничения среды проверки

- В песочнице установлен Python **3.11.2**; локально версии Python 3.12 и 3.13 не запускались (их результаты подтверждаются только матрицей GitHub Actions).
- Нет реального Android-устройства, приложения Termux:Boot, реального `termux-wake-lock` и механизмов выдачи разрешений батареи Android. Все проверки boot-скриптов — локальные (`sh` на Linux с записывающими заглушками сервиса).
- Нет ключей LLM/доступа к платным API (и платные маршруты принципиально запрещены политикой) и нет обращений к реальному `api.telegram.org`.
