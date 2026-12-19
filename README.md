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
- **Telegram-пульт (необязательно)**: отдельный бот с allow-list владельца, паузой агентов и очередью команд. Он не запускается автоматически.

## Требования

- Python 3.11 или новее.
- Git.
- Для задач через Codex — установленный и авторизованный Codex CLI.
- Для автоматического бесплатного Router — ключ Gemini и/или OpenRouter; бесплатные модели дополнительно указываются в локальной policy.
- Для Telegram-пульта — отдельный Telegram Bot API token и числовой Telegram ID владельца.

Основные модули используют стандартную библиотеку Python. Для тестов нужен `pytest`.

## Установка в Termux

```bash
pkg update
pkg install python git gh -y
cd ~
git clone --branch feat/autonomous-core-clean https://github.com/zigzag523/ai-team.git ai-team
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
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py doctor
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py plan --help
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py run --help
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py status
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py watch-all --help
```

Перед `execute`, `resume`, `watch` или применением подготовленного diff внимательно проверяй план и список разрешённых файлов. Автоматические тесты не заменяют ревью изменений.

## Настройка LLM Router

Ключи берутся из переменных окружения. Поддерживаемые имена:

- `OPENROUTER_API_KEY`
- `GEMINI_API_KEY`

Скопируй пример и заполни только используемые ключи:

```bash
cp .env.example .env
nano .env
set -a
. ./.env
set +a
```

Файл `.env` исключён из Git. Не вставляй ключи в команды, скриншоты, задачи или исходный код. Можно не создавать `.env`, а экспортировать переменные непосредственно в текущей сессии оболочки.

Посмотреть провайдеры и настроить маршруты (в этом ядре будут только Gemini и OpenRouter):

```bash
python /путь/к/ai-team/llm_router.py providers
python /путь/к/ai-team/llm_router.py diagnose
python /путь/к/ai-team/llm_router.py set-route --role planner --provider gemini --model ИМЯ_МОДЕЛИ
python /путь/к/ai-team/llm_router.py show-routes
```

Автоматический Router разрешает только точные пары:
- Gemini: `gemini-3.5-flash-lite`.
- OpenRouter: `openrouter/free` или модель OpenRouter с суффиксом `:free`.

Создай локальную policy (не добавляй этот файл в Git):
```bash
mkdir -p ~/.config/ai-team
cat > ~/.config/ai-team/ai-team-policy.json <<'EOF'
{
  "schema_version": 1,
  "router_free_routes": {
    "planner": [
      {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
      {"provider": "openrouter", "model": "openrouter/free"}
    ],
    "reviewer": [
      {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
      {"provider": "openrouter", "model": "openrouter/free"}
    ]
  }
}
EOF
chmod 600 ~/.config/ai-team/ai-team-policy.json
```

Добавь те же точные пары в локальный `router.json`:
```bash
python /путь/к/ai-team/llm_router.py set-route --role planner --provider gemini --model gemini-3.5-flash-lite
python /путь/к/ai-team/llm_router.py set-route --role planner --provider openrouter --model openrouter/free
python /путь/к/ai-team/llm_router.py set-route --role reviewer --provider gemini --model gemini-3.5-flash-lite
python /путь/к/ai-team/llm_router.py set-route --role reviewer --provider openrouter --model openrouter/free
python /путь/к/ai-team/llm_router.py diagnose
```

Policy проверяется перед каждым автоматическим вызовом. Ключ сам по себе не подтверждает бесплатный тариф. Доступ Gemini Free Tier зависит от eligibility аккаунта/проекта; HTTP 401/403/402 останавливает задачу и требует ручного исправления. Автоматического платного fallback нет.

**Хранилище ключей:** этот релиз использует только переменные окружения. Он не импортирует `api_manager.py` из рабочих каталогов или других установок и не обещает зашифрованное сохранение ключей. Команда `discover` получает список моделей по API провайдера, передавая ключ только в заголовке запроса.

## Автономный цикл и восстановление

Запускай команду из целевого Git-репозитория после проверки, что исходный checkout чистый: создание изолированного worktree намеренно отказывается работать поверх незакоммиченных пользовательских изменений.

```bash
cd /путь/к/целевому-проекту
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py run "Краткое описание задачи"
```

По умолчанию `run` использует Router для read-only планирования и независимого ревью, Codex CLI — для исполнения в отдельном worktree. При `CHANGES_REQUIRED` допускается не более двух циклов исправления. Неоднозначный verdict, Router Auth/Billing отказ или ошибка проверки останавливает задачу.

Запускай диспетчер в отдельной сессии Termux; он подбирает автоматические задачи, восстанавливает прерванные стадии и по умолчанию использует двух workers:
```bash
python /путь/к/ai-team/.codex/tools/ai_team_orchestrator.py watch-all --workers 2
```

После закрытия/перезапуска Termux повторно запускай ту же команду. Частичные изменения остаются в worktree задачи. Вызовы общего Codex CLI сериализованы блокировкой проекта; Router-этапы и подготовка независимых задач могут работать параллельно. Пересекающиеся file scopes ожидают освобождения; dispatcher не объединяет ветки автоматически.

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
- Реальные запросы Router не запускаются unit-тестами; наличие API-ключа не гарантирует доступ к бесплатному тарифу. Codex CLI требует установленной авторизации и доступной квоты.
- Telegram-пульт опционален; его включение требует отдельной настройки и ручного запуска.
- Runtime-state, локальные конфигурации и журналы намеренно не поставляются.
