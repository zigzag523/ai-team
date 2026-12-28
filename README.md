# AI TEAM — автономная среда оркестрации AI-агентов

AI TEAM объединяет оркестратор задач, LLM Router, профили Codex-агентов, контроль бюджета, cooldown-механизм, аудит изменений и необязательный личный Telegram-пульт.

Проект устанавливается в собственный каталог. Он не требует копирования файлов в другие приложения и не использует их каталоги, Git-настройки или runtime-хранилища.

## Возможности

- **Оркестратор**: планирование, выполнение, независимое ревью, повторное продолжение и восстановление задач.
- **Project Memory**: отдельная долговременная память проекта с подтверждением владельца, поиском, защитой секретов и контекстом для Planner.
- **LLM Router**: автоматические вызовы только по точному бесплатному allow-list Gemini/OpenRouter; платные и неподтверждённые модели отклоняются до отправки запроса.
- **Политика маршрутов**: fail-closed allow-list для моделей, которые владелец отдельно проверил на бесплатный тариф.
- **Защитные механизмы**: явное подтверждение выполнения, проверка защищённых путей, фиксация исходного Git-состояния, безопасная обработка diff.
- **Учёт**: локальный дневной бюджет, cooldown после временных ошибок, учёт использования Codex.
- **Профили агентов**: General, Planner, Coder, Reviewer, Tester.
- **Telegram-пульт (необязательно)**: отдельный бот с allow-list владельца, паузой агентов и очередью команд. Пока нет `~/.config/ai-team/telegram-controller.json` (создаёт `scripts/configure_telegram.py`), Supervisor не запускает контроллер и показывает `Telegram: ⚪ не настроен`; после настройки запускает его автоматически.
- **Vision 1.0 (изображения)**: фото и скриншоты из Telegram сохраняются в приватное per-project хранилище вложений и попадают в задачу вместе с анализом vision-модели Router; без подтверждённой бесплатной vision-модели запрос честно отклоняется (без перехода на текстовую или платную модель).
- **Vision 1.1 (доступность)**: `ai-team vision status [--probe]` — отчёт о готовности vision-маршрутов по каталогу и allow-list владельца, без сетевых запросов по умолчанию и без секретов в выводе; строка `Vision:` есть в Telegram-dashboard.
- **Инструментальный контекст plan/run (AUTONOMY 2.0)**: роль planner исследует репозиторий реальными инструментами перед планом, перед Codex выполняется read-only преflight-исследование; лимиты, аудит и история — из существующего Tool Runtime; флаг `--research {auto,tools,off}`; при отсутствии tools-маршрута — честный отказ или старый текстовый режим (без имитации tool-calls).
- **Восстановление зависших workers (AUTONOMY 2.0)**: per-worker записи (pid + start_token, heartbeat, lock), детекция мёртвых/зависших процессов, восстановление активных задач по kernel-истине task_lock (`ai-team recover` + автоматический reconcile в dispatcher), уведомления однократные, процессы не убиваются, долгая живая задача не валяется.

## Изображения (Vision 1.0)

Сценарии в Telegram:

1. **Фото с подписью**: отправляешь изображение с caption («Найди ошибку») —
   бот подтверждает приём, ставит vision-анализ в очередь и создаёт задачу
   с текстом анализа; изображения прикрепляются к записи задачи.
2. **Фото, затем текст**: отправляешь изображение без подписи — бот просит
   текстовую инструкцию; следующее текстовое сообщение запускает тот же
   цепочку «анализ → задача». `/cancel` удаляет отложенные изображения.

Хранение и безопасность:

- вложения живут вне Git-рабочего дерева, в приватном каталоге состояния
  проекта (600/700, атомарная запись), с лимитами 8 МБ / 6 на задачу;
- реальный тип файла проверяется по magic bytes (jpeg/png/webp/gif),
  symlink и path-traversal отклоняются;
- бинарные данные и токен бота не попадают в логи и сообщения.

CLI (без Telegram), для прямых проверок и живого сценария:

```bash
/путь/к/ai-team/scripts/ai-team vision status           # отчёт о готовности, без сети (0/2)
/путь/к/ai-team/scripts/ai-team vision status --probe   # +1 реальный запрос к ГОТОВОЙ модели
/путь/к/ai-team/scripts/ai-team vision --prompt "Найди ошибку" --image shot.png
/путь/к/ai-team/scripts/ai-team vision --help
/путь/к/ai-team/scripts/ai-team attachments            # список вложений
/путь/к/ai-team/scripts/ai-team attachments --cleanup  # чистка (активные задачи защищены)
```

`vision status` печатает `VISION_STATUS: READY | NOT_CONFIGURED |
VISION_UNAVAILABLE` с конкретной причиной (нет capability, нет пары в
allow-list, нет ключа — только имя переменной) и подсказкой настройки;
значения ключей никогда не выводятся.

Код `2` у `vision` означает `VISION_UNAVAILABLE`: подтверждённая бесплатная
vision-модель не настроена — это не ошибка кода и не повод для тихого
fallback. Как прогнать живой бесплатный сценарий: см.
`docs/VISION_FREE_MODEL_TEST.md`.

## Требования

- Python 3.11 или новее.
- Git.
- Для задач через Codex — установленный и авторизованный Codex CLI.
- Для автоматического бесплатного Router — ключ Gemini и/или OpenRouter; бесплатные модели дополнительно указываются в локальной policy.
- Для Telegram-пульта — отдельный Telegram Bot API token и числовой Telegram ID владельца.

Основные модули используют стандартную библиотеку Python. Для тестов нужен `pytest`.

## Установка и запуск в Termux (одной командой)

```bash
pkg install git -y && git clone https://github.com/zigzag523/ai-team.git ~/ai-team && sh ~/ai-team/scripts/termux/setup.sh
```

Если репозиторий уже склонирован:

```bash
sh ~/ai-team/scripts/termux/setup.sh
```

Скрипт `scripts/termux/setup.sh` идемпотентен: проверяет/ставит пакеты Termux (`python`, `git`, `gh`), создаёт приватные каталоги `~/.config/ai-team` и `~/.local/state/ai-team` (`0700`), при отсутствии создаёт шаблон `.env` (`0600`) без перезаписи существующих секретов, выполняет офлайн `health_check`, при наличии Termux ставит автозапуск Termux:Boot и запускает Supervisor (Telegram + Dispatcher). Флаги: `--project-root DIR`, `--branch NAME`, `--with-tests`, `--no-pkg`, `--no-autostart`, `--no-start`.

Обычная установка берёт стабильную ветку репозитория по умолчанию (`main`). Репозиторий может быть приватным: перед `git clone` авторизуйся в GitHub или скачай исходники способом, доступным для твоего аккаунта.

Для разработки и проверки ещё не смерженных изменений используй отдельную инструкцию: клонируй нужную ветку или PR-ветку явно, например `git clone --branch integration/termux-validation <url> ai-team`, и не подменяй ей обычную установку.

Проверь установку:

```bash
python scripts/health_check.py
PYTHONPATH=. python -m pytest -q
python -P -m ai_team --help
python llm_router.py --help
```

## Запуск оркестратора

Команды запускаются из каталога целевого Git-проекта. Сам AI TEAM остаётся в отдельном каталоге; его Router, пакет и профили загружаются из установки AI TEAM:

```bash
cd /путь/к/целевому-проекту
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py doctor
```

Либо используй обёртку из каталога AI TEAM:

```bash
cd /путь/к/целевому-проекту
/путь/к/ai-team/scripts/ai-team doctor
/путь/к/ai-team/scripts/ai-team plan --title "Проверка проекта" --task-file /путь/к/задаче.md
```

Обёртка всегда запускает код AI TEAM из его собственного каталога, а `--root` указывает Git-проект, который оркестратор должен исследовать. Router не импортируется из целевого проекта, даже если там есть файл с таким же именем. Для явного выбора цели можно использовать `AI_TEAM_PROJECT_ROOT=/путь/к/проекту`.

Доступные команды:

```bash
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py doctor
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py plan --help
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py run --help
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py status
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py watch-all --help
```

Перед `execute`, `resume`, `watch` или применением подготовленного diff внимательно проверяй план и список разрешённых файлов. Автоматические тесты не заменяют ревью изменений.

## Сервис (Telegram + dispatcher)

Долгоживущие процессы управляются одной командой: `start`, `stop`, `restart`, `status`, `logs`, `doctor`, `install-autostart`. Защита от дублей, мягкая остановка, логи и автозапуск через Termux:Boot:

```bash
cd /путь/к/ai-team
./scripts/ai-team-service start
./scripts/ai-team-service status
```

Подробности для Android/Termux: [docs/DEPLOYMENT_TERMUX_24_7.md](docs/DEPLOYMENT_TERMUX_24_7.md).

## Настройка LLM Router

### Подключение моделей через Termux

Команда `setup-provider` работает локально. Выбирайте только модели с API
Chat Completions. Проверьте точный ID, тариф и возможности в своём аккаунте.
Флаг `--confirm-free` отмечает профиль провайдера бесплатным и требует
проверки владельцем. Используйте отдельный ключ без платного перерасхода.
`--role planner` добавляет пару в разрешённый список и ставит её первой.
`--tools` указывайте лишь при поддержке вызовов функций. Ключ вводится
скрыто в Termux, хранится в конфигурации AI Team вне Git. Уже сохранённый
ключ не заменяется. При добавлении следующей модели опустите `--save-key`.

Примеры выполняются по одному из каталога AI Team. Замените ID при необходимости.

```sh
sh scripts/ai-team-router setup-provider opencode --model flint-v1.1-free --confirm-free --role planner --save-key
sh scripts/ai-team-router setup-provider mistral --model mistral-small-latest --tools --confirm-free --role planner --save-key
sh scripts/ai-team-router setup-provider cloudflare --account-id ACCOUNT_ID --model @cf/meta/llama-3.1-8b-instruct --confirm-free --role planner --save-key
```

[OpenCode Console](https://opencode.ai/docs/zen/) использует OPENCODE_API_KEY,
[Mistral](https://docs.mistral.ai/) — MISTRAL_API_KEY,
[Workers AI](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/)
— CLOUDFLARE_API_TOKEN и 32-значный Account ID. Для OpenCode выбирайте ID
с окончанием `-free` и именно методом `/chat/completions`.

[Tooken Club](https://tooken.club/guides/api/) использует TOOKENCLUB_API_KEY.
Только для явной регистрации платного профиля выполните
`sh scripts/ai-team-router setup-provider tookenclub --model MODEL_ID --allow-paid --save-key`.
Это не назначает роль и не вызывает модель. Для ручных платных запросов
по-прежнему нужны маршрут, разрешение роли и явное согласие на каждый вызов.
В автоматический Planner платные модели не попадают.

Проверьте `sh scripts/ai-team-router diagnose`, перезапустите сервис.
В Telegram отправьте одну команду и затем отдельным сообщением текст задачи.

- `/new` или `/new auto` — сначала инструменты. После HTTP 401, 402, 403 или 429 на
  первом шаге доступен переход к тексту в пределах max_fallbacks.
  Для 401, 402 и 403 Planner исключает пару минимум на пять минут. Для 429 учитывается Retry-After. Автоматическое переключение ограничено разрешёнными бесплатными моделями.
- `/new tools` — инструменты обязательны.
- `/new text` — план по индексу.
- `/new analysis` — исследование без реализации. Planner пробует инструменты
  чтения и при недоступности может перейти к тексту.
- `/new auto` распознаёт явные просьбы исследовать или объяснить код и
  указания «файлы не изменяй». Для смешанных задач с правками обычный
  план сохраняется. Режим выбирается по словам, для гарантии используйте
  `/new analysis`. Запуск реализации остаётся отдельным действием.

Для анализа Planner статически извлекает места вызовов из отслеживаемых
Python-файлов (до 24 кандидатов, до 6 файлов в запросе). Это выборка,
код не выполняется. Telegram отправляет сохранённый отчёт в Markdown.
Кнопка скачивания доступна и в карточке завершённого анализа.

### Проверка бесплатных моделей

`sh scripts/ai-team-router probe-free` делает по одному короткому запросу
на уникальную разрешённую бесплатную пару в настроенных маршрутах.
Для одной роли добавьте `--role planner`. Расходуется квота. Проверяется
текстовый ответ, поддержка tools отдельно не проверяется. Активные
периоды ожидания учитываются. При отказе модель временно исключается
без удаления ключа или изменения policy. Код 1 означает, что хотя бы
одна проверка не прошла либо нет доступных пар. `diagnose` остаётся локальным.

Тест полного цикла без API и Codex (после установки requirements-dev.txt)
запускается командой
`python -m pytest -q tests/test_quality_engine.py -k plan_through_repair`.
Временный Git-проект проходит планирование, исполнение, проверку и ревью,
исправление и повторную проверку. Ответы агентов имитируются, pytest
внутри рабочего дерева выполняется дважды.

По умолчанию неопределённый результат останавливает запрос. Только для
текстового анализа без реализации можно явно задать
`AI_TEAM_ANALYSIS_GATEWAY_FALLBACK=1` в окружении процесса перед запуском
или в локальном .env AI Team. Тогда при HTTP 502/503/504 возможен один
запрос к следующей разрешённой бесплатной модели. Первый запрос мог
выполниться и потратить квоту. Тайм-ауты без HTTP-кода не повторяются.

Planner использует до 4000 выходных токенов и до 180 секунд на запрос.
При стандартных настройках действуют 1200 токенов и 60 секунд. Меньшие
лимиты конфигурации и модели сохраняются. Для проверки запусти
`scripts/ai-team-router diagnose`. В начале отчёта видны лимиты Planner
и пять последних ошибок этой роли. История отдельной задачи доступна
через `scripts/ai-team-router errors --task-id ID`.

Локальный лимит токенов в минуту (TPM) включает оценку входа и резерв
для ответа. Для бесплатных моделей с таким лимитом Planner сокращает
индекс проекта, сохраняя текст задания и правила. При нехватке места
он уменьшает резерв ответа. Если лимит занят предыдущими вызовами,
Planner пробует другие разрешённые маршруты. В инструментальном режиме
он может подождать 61 секунду и один раз повторить текущий шаг без
повторного запуска инструментов. Если запрос не помещается даже в пустое
окно, планирование завершается с объяснением. Проверить локальные отказы
можно через `scripts/ai-team-router errors --task-id ID` (этап `local_budget`).

При однозначном HTTP 403 в бесплатном режиме Router пробует следующий
разрешённый бесплатный маршрут в пределах `max_fallbacks`. Для исследования
с инструментами Planner выбирает только готовые маршруты с поддержкой tools.
HTTP 401, HTTP 402 и неопределённый результат отправки останавливают запрос.

Встроенные Gemini/OpenRouter маршруты сохранены. Дополнительно Router поддерживает расширяемый каталог API-провайдеров, capability-based маршрутизацию, резервные модели и явное управление платными вызовами.

Ключи legacy-провайдеров и пользовательские API-ключи читаются из переменных окружения. В каталогах хранятся только имена переменных, но не секреты:

    cp .env.example .env
    # заполнить только используемые переменные
    export ACME_API_KEY='...'

Сохранённые ключи подхватываются автоматически и одинаково всеми
компонентами (CLI, Supervisor, Dispatcher, Telegram): единый loader
`ai_team/config_health.py` читает `.env` в порядке
`$AI_TEAM_ENV_FILE` → `${XDG_CONFIG_HOME:-~/.config}/ai-team/.env` →
корень установки AI Team. Реальное окружение всегда приоритетнее файла;
значения ключей никогда не печатаются и не перезапрашиваются.

Ключ можно безопасно сохранить из CLI: ввод скрыт (`getpass`), запись идёт
атомарно в `${XDG_CONFIG_HOME:-~/.config}/ai-team/.env` с правами 0600,
существующий секрет не перезаписывается, значение не отображается:

    python llm_router.py configure-provider --provider <id> \
        --api-key-env GEMINI_API_KEY --set-api-key

Проверка конфигурации до запуска: `python llm_router.py diagnose`,
`scripts/ai-team-service doctor`, `python -P -m ai_team.supervisor doctor` (флаг `-P` обязателен, если запускаешь из каталога проекта, где может лежать одноимённый пакет `ai_team`).
Безопасное возобновление «зависшей» после починки конфигурации задачи
(сначала dry-run-отчёт, затем `--apply` только при подтверждённой
бесплатной конфигурации; история задачи не переписывается):

    python scripts/safe_resume.py --root /путь/проекта --id <task-id> [--apply]

Для нового OpenAI-compatible API:

    python llm_router.py add-provider --id acme --label "Acme AI" --protocol openai-compatible --base-url https://api.acme.example/v1 --api-key-env ACME_API_KEY --billing-type free
    python llm_router.py add-model --provider acme --model acme-chat-latest --capabilities chat,reasoning --context-window 32000 --requests-per-minute 60
    python llm_router.py check-provider --provider acme
    python llm_router.py set-route --role planner --provider acme --model acme-chat-latest
    python llm_router.py show-routes

Для платного провайдера требуется provider-level approval и отдельное разрешение роли:

    python llm_router.py add-provider --id paid-acme --label "Paid Acme" --protocol openai-compatible --base-url https://api.acme.example/v1 --api-key-env PAID_ACME_API_KEY --billing-type paid --allow-paid
    python llm_router.py set-route --role reviewer --provider paid-acme --model acme-review
    python llm_router.py set-paid-role --role reviewer --allow
    python llm_router.py set-budget --usd 2.50

При наличии verified pricing source можно задать цену модели; неизвестные характеристики и цены не придумываются. По умолчанию платный доступ отключён. Ошибки авторизации не повторяются бесконечно, 429/временные сбои учитываются cooldown, а paid timeout с неопределённым результатом не запускается повторно.

Дополнительные команды: \`providers\`, \`models\`, \`configure-provider\`, \`configure-model\`, \`discover-provider\`, \`disable-provider\`, \`disable-model\`, \`usage\`, \`errors\`, \`set-route\`, \`set-primary\`, \`move-route\`, \`remove-route\`, \`allow-route\`, \`revoke-route\`, \`policy-repair\`, \`sync-routes\`, \`check-gemini\`.

`set-route` пишет только `router.json`; чтобы задачи не вставали на паузу,
подтверди пару в бесплатной policy командой
`python llm_router.py allow-route --role <роль> --provider <p> --model <m>`
(пара обязана пройти подтверждённый бесплатный allow-list; платные и
неизвестные маршруты отклоняются), затем выполни
`python llm_router.py sync-routes` — он выравнивает `router.json` с policy
по всем пяти ролям (добавляет недостающие пары, вычищает чужие; платные
пары попасть не могут). Легаси-файл policy с запрещёнными полями чинится
командой `python llm_router.py policy-repair` — строгие проверки загрузки
при этом не ослабляются. Для удаления пары: `revoke-route`.

Безопасная реальная проверка доступа Gemini (только бесплатный
`GET /v1beta/models`, генерации/платные запросы не выполняются, ключ не
печатается): `python llm_router.py check-gemini`.

Для добавления собственного протокола используется Python entry point \`ai_team.providers\` и контракт \`ProviderAdapter\`. Подробности: [docs/PROVIDER_PLATFORM.md](docs/PROVIDER_PLATFORM.md).

Политика бесплатных маршрутов остаётся точной и явной: пользовательские free-модели должны быть объявлены в каталоге как \`billing_type=free\` и добавлены в локальную free policy. Провайдеры с \`billing_type=unknown\` никогда не используются автоматически.

**Секреты:** встроенный CLI использует переменные окружения. Для встраивания существующего SecretStore предоставлен \`CallableSecretResolver\`; новая система хранения ключей не создаётся.

## Репозитории и GitHub

Несколько проектов подключаются через GitHub CLI (`gh auth login` на устройстве) и раздел «📁 Репозитории» телеграм-пульта: подключение, переключение активного проекта (с изоляцией задач/памяти/очереди), состояние git, открытые PR, отключение. Токены нигде не сохраняются: [docs/GITHUB_INTEGRATION.md](docs/GITHUB_INTEGRATION.md).

## Автономный цикл и восстановление

Запускай команду из целевого Git-репозитория после проверки, что исходный checkout чистый: создание изолированного worktree намеренно отказывается работать поверх незакоммиченных пользовательских изменений.

```bash
cd /путь/к/целевому-проекту
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py run "Краткое описание задачи"
```

По умолчанию `run` использует Router для read-only планирования и независимого ревью, Codex CLI — для исполнения в отдельном worktree. При `CHANGES_REQUIRED` допускается не более двух циклов исправления. Неоднозначный verdict, отказ Router без доступной альтернативы или ошибка проверки останавливает задачу.

Инструментальное исследование (AUTONOMY 2.0): `plan`/`run` принимают
`--research {auto,tools,off}` (по умолчанию `auto`). При наличии
подтверждённого бесплатного маршрута с capability `tools` роль исследует
репозиторий реальными инструментами (история — в
`runtime/tool-history.jsonl`, аудит — в `runtime/tool-audit.jsonl`); без
такого маршрута `auto` честно печатает предупреждение и строит план по
статическому индексу (старый текстовый режим), `tools` — явно отказывает.
Перед `execute` той же механизм делает read-only преflight-исследование и
вставляет его выжимку в промпт Codex; исследование не даёт прав на запись
и git-мутации.

Восстановление (AUTONOMY 2.0): `ai-team recover` помечает `interrupted`
только задачи, у которых активный статус и **свободен** task_lock (владелец
процесса мёртв по kernel-истине), сохраняя worktree и частичные изменения;
долгие этапы с занятым lock получают одноразовое уведомление `worker.hung`
и не валятся. Dispatcher вызывает тот же reconcile каждый цикл, поэтому
двойного исполнения после рестарта нет.

Запускай диспетчер в отдельной сессии Termux; он подбирает автоматические задачи, восстанавливает прерванные стадии и по умолчанию использует двух workers:
```bash
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py watch-all --workers 2
```

После закрытия/перезапуска Termux повторно запускай ту же команду. Частичные изменения остаются в worktree задачи. Вызовы общего Codex CLI сериализованы блокировкой проекта; Router-этапы и подготовка независимых задач могут работать параллельно. Пересекающиеся file scopes ожидают освобождения; dispatcher не объединяет ветки автоматически.

## Автономный Quality Engine (MILESTONE 2.1)

Система сама проверяет качество: после `execute` независимый **Tester**
(Tool Runtime, только чтение + `run_check`, без права на запись) изучает
реальный diff, ищет подходящие тесты, выполняет разрешённые проверки и
пишет структурированный отчёт (`TESTER_VERDICT`/`CHECK`/`FINDING`).
**Reviewer** при наличии free-маршрута с capability `tools` читает код и
diff настоящими инструментами; без такого маршрута работает прежний
безопасный текстовый режим (никакого имитирования tool-calling).

Замкнутый цикл: PLAN → EXECUTE → TEST → REVIEW → FIX → TEST → REVIEW →
COMPLETE. APPROVE не завершает задачу, пока Tester зафиксировал
неразрешённые ошибки (`fail`/`error`/`incomplete`): в Codex уходит
структурированный список ошибок (файл/место/вывод проверки/ожидание),
лимит циклов исправления остаётся **2**. Результаты Tester привязаны к
snapshot рабочего дерева: после рестарта идентичный snapshot переиспользует
проверенный результат, любое изменение файлов делает прежний вердикт
недействительным.

Приёмка (офлайн, без сети):

```bash
python .codex/tools/ai_team_orchestrator.py acceptance          # проверки 1–16
python .codex/tools/ai_team_orchestrator.py acceptance --full   # + полный pytest и health_check
python .codex/tools/ai_team_orchestrator.py acceptance --zip    # санитаризированная диагностика
python .codex/tools/ai_team_orchestrator.py acceptance --live   # явный opt-in: только free allow-list
```

Отчёт: `acceptance-report.json` + `.txt` (+ `acceptance-diagnostics.zip` —
только отчёты, без секретов, ключей, логов и текстов задач). Статусы:
PASS / FAIL / WARNING / NOT_CONFIGURED / NOT_TESTED; отсутствие API-ключа
никогда не маскируется под успех. Подробный сценарий — в
docs/ACCEPTANCE_QUALITY_ENGINE_21.md.

## Project Memory

Project Memory хранит долговременные сведения отдельно для каждого проекта. AI-предложения сначала попадают в pending и не используются Planner до подтверждения владельцем. Доступны поиск, архивирование устаревших записей и фильтрация секретов.

Команды из каталога целевого Git-проекта:

```bash
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory pending
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory list
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory search "платёжный адаптер"
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory approve ID_ЗАПИСИ
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory cleanup --older-than-days 180
```

Подробности API, безопасности и жизненного цикла: [docs/PROJECT_MEMORY.md](docs/PROJECT_MEMORY.md).

## Необязательный Telegram-пульт

Telegram-пульт работает через отдельный Bot API token. Он не использует токен основного бота какого-либо другого приложения и не запускается сам по себе, пока не выполнен `scripts/configure_telegram.py`: без файла настроек Supervisor держит компонент в состоянии `not_configured` (`Telegram: ⚪ не настроен` в `status`) и не перезапускает его.

Сначала создай отдельного бота через BotFather, затем запусти локальный конфигуратор:

```bash
python /путь/к/ai-team/scripts/configure_telegram.py
```

Конфигуратор запрашивает токен через скрытый ввод, Telegram ID владельца — через обычный ввод, записывает настройки в `~/.config/ai-team/telegram-controller.json` с правами `600` и не печатает токен. После этого:

```bash
# если Supervisor уже запущен — он сам подхватит конфиг на следующем тике;
# чтобы применить сразу:
/путь/к/ai-team/scripts/ai-team-service restart
/путь/к/ai-team/scripts/ai-team-service status   # Telegram: 🟢 running
```

Запускать `ai_team/telegram_controller.py` вручную нужно только тогда, когда Supervisor не используется: два одновременных контроллера с одним токеном конфликтуют (Telegram Bot API отвечает 409 Conflict). Для ручного запуска:

```bash
cd /путь/к/целевому-проекту
python /путь/к/ai-team/ai_team/telegram_controller.py --root "$PWD"
```

Пульт предназначен только для личного чата владельца. Не добавляй его в группы. Для остановки нажми `Ctrl+C`.

## Автономная работа (AUTONOMY 3.0)

Система состоит из трёх независимых процессов и продолжает задачи без постоянного участия владельца:

- **Supervisor** (`ai_team/supervisor.py`) — независим от Dispatcher: контролирует Dispatcher и Telegram-процесс, проверяет PID-идентичность (защита от PID reuse), heartbeat и зависания, перезапускает аварийно завершённые компоненты с ограниченным exponential backoff + jitter и бюджетом перезапусков, различает штатную остановку и аварию. Счётчики рестартов, причина последнего падения и время следующей попытки сохраняется на диске и переживают перезапуск Supervisor.
- **Dispatcher** (`ai_team/dispatcher.py`) — обнаруживает осиротевшие этапы (мёртвые worker-процессы), безопасно восстанавливает их под той же блокировкой задачи, что и оркестратор, возобновляет `interrupted`/`quota_paused`/`router_paused` задачи, когда доступен разрешённый бесплатный маршрут или квота, продолжает auto-pipeline. На время работы держит lease задачи: повторный запуск не создаёт дубликатов исполнителей. Ограниченный backoff после неудачных попыток и уведомление владельца после трёх повторов.
- **Telegram-пульт** — команда `/supervisor` и блок в `/status` показывают, работают ли Supervisor/Dispatcher/Telegram, число активных процессов и задач в каждой категории, heartbeat, число перезапусков, причину последнего падения, время следующей попытки и необходимость вмешательства. Уведомления (авария, восстановление, пауза задачи, отсутствие бесплатных маршрутов, исчерпание бюджета перезапусков, требуется вмешательство) дедуплицируются и не спамят при циклах рестарта.

Управление и диагностика:

```bash
scripts/ai-team-service start|stop|restart|status|doctor|logs
scripts/ai-team-service check-supervisor    # диагностика Supervisor
scripts/ai-team-service check-dispatcher    # диагностика Dispatcher и leases
scripts/ai-team-service recover             # отметить осиротевшие задачи interrupted
scripts/ai-team-service dispatcher status   # leases, очередь, backoff задач
scripts/ai-team supervisor status           # то же самое через CLI оркестратора
```

Безопасность автономии: платные маршруты (Tooken Club) никогда не включаются автоматически; при отсутствии подтверждённых бесплатных маршрутов задача остаётся на паузе `router_paused` и владелец получает одно уведомление; исчерпание лимита repair-циклов даёт статус `changes_required` (не «выполнено») с сохранённым контекстом и возможностью ручного продолжения через `resume`. Автоматически выполняются только задачи, запущенные владельцем через `run` (`auto_pipeline`).

### Termux и Android

```bash
scripts/termux/install-boot.sh   # кладёт хук в ~/.termux/boot/50-ai-team.sh
```

Хук выполняется при загрузке Android (нужен пакет Termux:Boot), берёт `termux-wake-lock`, если он доступен, и запускает Supervisor; после старта Supervisor сам поднимает Dispatcher и — если настроен (`scripts/configure_telegram.py`) — Telegram-пульт. `scripts/ai-team-service doctor` показывает heartbeat, число перезапусков, причину последнего падения и запланированную следующую попытку; `scripts/ai-team-service logs` — журналы.

Кратко: установка и запуск на Termux.

```bash
pkg install git -y && git clone https://github.com/zigzag523/ai-team.git ~/ai-team && sh ~/ai-team/scripts/termux/setup.sh
# Telegram-пульт (необязательно): один раз настроить бота и перезапустить сервис
python ~/ai-team/scripts/configure_telegram.py
~/ai-team/scripts/ai-team-service restart
~/ai-team/scripts/ai-team-service status   # Supervisor/Диспетчер/Telegram + задачи
```

Честно об ограничениях: Android может ограничивать фоновую работу, оптимизировать батарею и принудительно останавливать приложения — **гарантированной работы 24/7 на Android не существует**. Программно обеспечивается корректный перезапуск, восстановление состояния задач и диагностика после того, как ОС разрешила процессы работать. Для длительной работы отключи оптимизацию батареи для Termux и проверяй фактическое состояние командой `doctor`.

## Где хранятся локальные данные

По умолчанию AI TEAM использует отдельное пространство имён `ai-team`:

- конфигурация: `${XDG_CONFIG_HOME:-~/.config}/ai-team/`
- состояние и журналы учёта: `${XDG_STATE_HOME:-~/.local/state}/ai-team/`

Файлы состояния создаются с ограниченными правами доступа. Эти каталоги не входят в Git-репозиторий. Данные из старых каталогов конфигурации автоматически не импортируются.

## Тесты и проверка

```bash
python scripts/health_check.py
python -m pytest -q
python .codex/tools/ai_team_orchestrator.py acceptance --full   # приёмка: pytest + health со счётчиками
```

GitHub Actions запускает те же проверки на Python 3.11, 3.12 и 3.13.

## Структура

```text
.codex/agents/                 профили агентов
.codex/tools/                  оркестратор
ai_team/                       библиотечные модули и Telegram-пульт
tests/                         автоматические тесты
docs/                          архитектура и модель безопасности
scripts/                       проверки и безопасные обёртки
llm_router.py                  LLM Router
```

## Безопасная публикация изменений

Для отправки только выбранных файлов AI TEAM используй `scripts/ai-sync`. Команда определяет каталог по собственному расположению, проверяет Git-корень и точный remote `zigzag523/ai-team`, запрещает широкие пути (`.` и `..`), секреты, runtime-данные и служебные каталоги. Затем показывает список подготовленных файлов и спрашивает подтверждение перед commit/push.

Перед публикацией установи и авторизуй GitHub CLI, затем добавь короткую команду в Termux:

```bash
gh auth login
mkdir -p ~/bin
ln -sf ~/ai-team/scripts/ai-sync ~/bin/ai-sync
grep -q 'HOME/bin' ~/.bashrc || echo 'export PATH="$HOME/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

Примеры (указывай также все необходимые связанные файлы):

```bash
ai-sync llm_router.py tests/test_llm_router_diagnostics.py
ai-sync ai_team/router_policy.py tests/test_router_policy.py
ai-sync docs/ARCHITECTURE.md
```

Команда не угадывает зависимости автоматически: импорт может быть динамическим или зависеть от конфигурации. Перед подтверждением проверь полный список файлов. Она не читает и не использует `~/pp`, `~/TG_BOT` или любые другие рабочие каталоги.

## Ограничения текущего релиза

- Нативное хранение API-ключей через `api_manager.py` не реализовано; используются переменные окружения.
- Реальные запросы Router не запускаются unit-тестами; наличие API-ключа не гарантирует доступ к бесплатному тарифу. Codex CLI требует установленной авторизации и доступной квоты.
- Telegram-пульт опционален; его включение требует отдельной настройки и ручного запуска.
- Длительная автономная работа зависит от устройства и ОС: на Android ограничения
  производителя и оптимизация батареи могут останавливать фоновые процессы
  (см. «Автономная работа (AUTONOMY 3.0)»); программно гарантируется только
  восстановление состояния и диагностика после перезапуска.
- Runtime-state, локальные конфигурации и журналы намеренно не поставляются.
