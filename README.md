# AI TEAM — автономная среда оркестрации AI-агентов

AI TEAM объединяет оркестратор задач, LLM Router, профили Codex-агентов, контроль бюджета, cooldown-механизм, аудит изменений и необязательный личный Telegram-пульт.

Проект устанавливается в собственный каталог. Он не требует копирования файлов в другие приложения и не использует их каталоги, Git-настройки или runtime-хранилища.

## Возможности

- **Оркестратор**: планирование, выполнение, независимое ревью, повторное продолжение и восстановление задач.
- **LLM Router**: текстовые запросы к OpenRouter, Tooken Club (tooken.club), Gemini, Groq, Cerebras и Mistral с fallback-маршрутами.
- **Политика маршрутов**: fail-closed allow-list для моделей, которые владелец отдельно проверил на бесплатный тариф.
- **Защитные механизмы**: явное подтверждение выполнения, проверка защищённых путей, фиксация исходного Git-состояния, безопасная обработка diff.
- **Учёт**: локальный дневной бюджет, cooldown после временных ошибок, учёт использования Codex.
- **Профили агентов**: General, Planner, Coder, Reviewer, Tester.
- **Project Memory**: долговременные заметки отдельно для каждого проекта; только подтверждённые владельцем факты попадают в контекст, предложения ревьюера требуют ручного одобрения.
- **Telegram-пульт (необязательно)**: отдельный бот с allow-list владельца, паузой агентов и очередью команд. Он не запускается автоматически.

## Требования

- Python 3.11 или новее.
- Git.
- Для задач через Codex — установленный и авторизованный Codex CLI.
- Для текстового Router — API-ключ одного или нескольких поддерживаемых провайдеров.
- Для Telegram-пульта — отдельный Telegram Bot API token и числовой Telegram ID владельца.

Основные модули используют стандартную библиотеку Python. Для тестов нужен `pytest`.

## Установка в Termux

```bash
pkg update
pkg install python git gh -y
cd ~
git clone https://github.com/zigzag523/ai-team.git ai-team
cd ~/ai-team
python -m pip install -r requirements-dev.txt
```

Репозиторий может быть приватным: перед `git clone` авторизуйся в GitHub или скачай исходники способом, доступным для твоего аккаунта.

Проверь установку:

```bash
python scripts/health_check.py
python -m pytest -q
python -m ai_team --help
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
/path/к/ai-team/scripts/ai-team doctor
/path/к/ai-team/scripts/ai-team plan --title "Проверка проекта" --task-file /путь/к/задаче.md
```

Обёртка всегда запускает код AI TEAM из его собственного каталога, а `--root` указывает Git-проект, который оркестратор должен исследовать. Router не импортируется из целевого проекта, даже если там есть файл с таким же именем. Для явного выбора цели можно использовать `AI_TEAM_PROJECT_ROOT=/путь/к/проекту`.

Доступные команды:

```bash
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py inspect
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py doctor
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py plan --help
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py run --help
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py status
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory show
```

Управление долговременной памятью:

```bash
# Добавить проверенный факт владельца — сразу доступен следующим задачам
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory add --category architecture --text "Playerok API-клиент находится в playerok/client.py" --evidence "playerok/client.py:PlayerokClient"

# Просмотреть заметки и предложения ИИ
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory show

# Одобрить / отклонить предложение ревьюера по его ID
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory approve ID_ЗАПИСИ
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory reject ID_ЗАПИСИ

# Удалить устаревшую запись
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py memory remove ID_ЗАПИСИ
```

Команда `inspect` строит безопасную карту целевого репозитория: языки, manifests и зависимости, точки входа, тестовые каталоги, Python-символы и локальные связи импортов. Команды `plan` и `run` обновляют профиль автоматически. Результаты Python AST кэшируются по файлам: неизменившиеся файлы не разбираются повторно, изменившиеся переиндексируются. Кэш содержит только метаданные, никогда исходный код, и хранится вне рабочего проекта в `XDG_STATE_HOME/ai-team/projects`. Анализ показывает время сканирования/AST, cache hits/misses и эвристические кандидаты по тексту задачи; релевантность — подсказка, не фильтр и не доказательство архитектуры. Project Memory хранится отдельно и изолирована хешем корня проекта.

Перед `execute`, `resume`, `watch` или применением подготовленного diff внимательно проверяй план и список разрешённых файлов. Автоматические тесты не заменяют ревью изменений.

### Диагностика производительности

```bash
# Время и успешность этапов новых задач (plan / execute / review)
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py performance

# Сравнить холодный и прогретый Project Intelligence cache
python /путь/к/ai-team/scripts/benchmark_project_intelligence.py --root . --runs 5
```

Команда `performance` показывает количество измерений, среднее, медиану, p95 и исход этапов. Хранятся только роль этапа, режим, длительность и временные метки; промпты, ответы, исходники, пути, ключи и токены не записываются. Бенчмарк использует временный `XDG_STATE_HOME`, поэтому не заменяет обычный локальный кэш AI TEAM и не изменяет целевой проект. Холодный/тёплый замер отражает только Project Intelligence на текущем устройстве и не является гарантией ускорения сетевых запросов LLM.

## Настройка LLM Router

Ключи берутся из переменных окружения. Поддерживаемые имена:

- `OPENROUTER_API_KEY`
- `TOOKENCLUB_API_KEY` — Tooken Club на `tooken.club`
- `GEMINI_API_KEY`
- `GROQ_API_KEY`
- `CEREBRAS_API_KEY`
- `MISTRAL_API_KEY`

Скопируй пример и заполни только используемые ключи:

```bash
cp .env.example .env
nano .env
set -a
. ./.env
set +a
```

Файл `.env` исключён из Git. Не вставляй ключи в команды, скриншоты, задачи или исходный код. Можно не создавать `.env`, а экспортировать переменные непосредственно в текущей сессии оболочки.

Посмотреть провайдеры и настроить маршрут:

```bash
python /путь/к/ai-team/llm_router.py providers
python /путь/к/ai-team/llm_router.py discover
python /путь/к/ai-team/llm_router.py diagnose
python /путь/к/ai-team/llm_router.py set-route --role planner --provider gemini --model ИМЯ_МОДЕЛИ
python /путь/к/ai-team/llm_router.py set-primary --role planner --provider gemini --model ИМЯ_МОДЕЛИ
python /путь/к/ai-team/llm_router.py show-routes
```

В Telegram открой «🎛 Модели» или отправь `/models`: можно назначить основную модель из уже подтверждённого бесплатного allow-list, а также безопасно управлять fallback-цепочкой — добавлять разрешённые бесплатные маршруты с найденным ключом, перемещать их вверх/вниз и удалять с подтверждением. Остальные маршруты сохраняются как fallback. Меню не изменяет policy, не выполняет сетевых проверок и не включает платный режим; маршруты вне бесплатного allow-list и платные Tooken Club отображаются только для чтения. Команда `set-primary` делает выбор основной модели из CLI, `move-route` меняет порядок fallback, а `audit-log` показывает локальную историю изменений `router.json`. Раздел «🕘 История маршрутов» в Telegram показывает те же события без ключей и промптов.

Router не делает предположений о бесплатности модели. Разрешённые бесплатные маршруты задаются отдельно в локальной policy; не добавляй туда модель, тариф которой не проверен самостоятельно. Команда `llm_router.py ask` использует только пары из `router_free_routes` и не может автоматически переключиться на платный Tooken Club. Провайдер `tookenclub` запрещён в `router_free_routes` и в изменениях `router.json`; его вызов возможен только через явный режим `paid-router` оркестратора.

### Отдельный платный режим Tooken Club

Платный Tooken Club не добавляется в `router_free_routes`. Для него используется отдельное поле `router_paid_routes` в файле `~/.config/ai-team/ai-team-policy.json` (или в каталоге `$XDG_CONFIG_HOME/ai-team/`). Не заменяй существующий файл policy: добавь к нему только новый раздел, сохранив все текущие бесплатные разрешения:

```json
{
  "schema_version": 1,
  "router_free_routes": {},
  "router_paid_routes": {
    "planner": [
      {"provider": "tookenclub", "model": "ТОЧНЫЙ_ID_МОДЕЛИ_ИЗ_DISCOVER"}
    ],
    "reviewer": [
      {"provider": "tookenclub", "model": "ТОЧНЫЙ_ID_МОДЕЛИ_ИЗ_DISCOVER"}
    ]
  }
}
```

Укажи точный ID модели Tooken Club, найденный командой `discover`. AI TEAM не выбирает GPT-5.5 автоматически: сравни доступные модели и их фактические тарифы в кабинете провайдера. Название модели само по себе не доказывает выгодность или доступность. Сейчас платный режим ограничен ролями `planner` и `reviewer`, одной моделью на роль и провайдером Tooken Club. Автоматические повторы и платный fallback отключены. Автоматический `watch` не повторяет платные запросы; повтор после проверки запускается вручную командой `resume`.

Явный вызов платного планировщика:

```bash
python .codex/tools/ai_team_orchestrator.py plan --title "Анализ задачи" --task-file TASK.md --planner paid-router
```

Явное платное ревью сохранённой задачи:

```bash
python .codex/tools/ai_team_orchestrator.py review ID_ЗАДАЧИ --reviewer paid-router
```

Для полного цикла можно отдельно выбрать `--planner paid-router` и/или `--reviewer paid-router` у команды `run`. Без этого выбора платный Tooken Club не вызывается.

Предохранитель платного режима: не более 2 запросов и 8 000 учитываемых токенов за UTC-сутки, отдельный локальный ledger `router-paid-usage.json`, а также ограничение вывода до 768 токенов для planner и 512 для reviewer. Большой контекст отклоняется до сетевого вызова. Это локальные лимиты по запросам/токенам, а не денежный лимит и не гарантия стоимости: реальные списания зависят от тарифа выбранной модели и правил Tooken Club. После вызова сверяй фактическое потребление в панели провайдера.


**Хранилище ключей:** этот релиз использует только переменные окружения. Он не импортирует `api_manager.py` из рабочих каталогов или других установок и не обещает зашифрованное сохранение ключей. Команда `discover` получает список моделей по API провайдера, передавая ключ только в заголовке запроса.

## Необязательный Telegram-пульт

Telegram-пульт работает через отдельный Bot API token. Он не использует токен основного бота какого-либо другого приложения и не запускается вместе с оркестратором.

Сначала создай отдельного бота через BotFather, затем запусти локальный конфигуратор:

```bash
python /путь/к/ai-team/scripts/configure_telegram.py
```

Конфигуратор запрашивает токен через скрытый ввод, Telegram ID владельца — через обычный ввод, записывает настройки в `~/.config/ai-team/telegram-controller.json` с правами `600` и не печатает токен. После этого:

```bash
cd /путь/к/целевому-проекту
python /путь/к/ai-team/ai_team/telegram_controller.py --root "$PWD"
```

Пульт предназначен только для личного чата владельца. Не добавляй его в группы. Для остановки нажми `Ctrl+C`.

## Где хранятся локальные данные

По умолчанию AI TEAM использует отдельное пространство имён `ai-team`:

- конфигурация: `${XDG_CONFIG_HOME:-~/.config}/ai-team/`
- состояние и журналы учёта: `${XDG_STATE_HOME:-~/.local/state}/ai-team/`

Файлы состояния создаются с ограниченными правами доступа. Эти каталоги не входят в Git-репозиторий. Данные из старых каталогов конфигурации автоматически не импортируются.

## Тесты и проверка

```bash
python scripts/health_check.py
python -m pytest -q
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
- Вызовы реальных LLM-провайдеров, Codex и Telegram требуют внешних учётных данных и не проверяются unit-тестами.
- Telegram-пульт опционален; его включение требует отдельной настройки и ручного запуска.
- Runtime-state, локальные конфигурации и журналы намеренно не поставляются.
