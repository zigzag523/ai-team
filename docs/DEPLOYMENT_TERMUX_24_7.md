# AI TEAM на Android / Termux

В актуальной версии долгоживущими процессами управляет **AUTONOMY 3.0 Supervisor**.
Точка входа — `scripts/ai-team-service`. Supervisor запускает и контролирует
Dispatcher и Telegram-контроллер, хранит heartbeat и состояние восстановления.
Старый `ai_team.service` оставлен для совместимости установки автозапуска;
его команды `start/status/watch-all` не являются актуальным способом запуска.

## Установка и запуск одной командой

```bash
pkg install git -y && git clone https://github.com/zigzag523/ai-team.git ~/ai-team && sh ~/ai-team/scripts/termux/setup.sh
```

Повторный запуск безопасен (идемпотентен): существующий `.env` не перезаписывается, значения секретов не выводятся, платные маршруты не включаются.

Полезные флаги:
- `--project-root /путь/к/проекту` — целевой каталог, которым управляет AI TEAM (по умолчанию `~/ai-team`);
- `--with-tests` — дополнительно установить `requirements-dev.txt` (`pytest`);
- `--no-start` — только подготовить и проверить окружение без запуска Supervisor;
- `--no-autostart` — не ставить Termux:Boot hook;
- `--no-pkg` — пропустить `pkg install`.

## Ручная установка

```bash
pkg update
pkg install python git gh -y
cd ~
git clone https://github.com/zigzag523/ai-team.git
cd ~/ai-team
python -m pip install -r requirements-dev.txt
python scripts/health_check.py
PYTHONPATH=. python -m pytest -q
```

Для приватного репозитория сначала авторизуй GitHub CLI (`gh auth login`)
или используй другой способ клонирования, доступный аккаунту. Для работы
агентов Codex CLI устанавливается и авторизуется отдельно. Telegram-пульт
необязателен для офлайн-проверки, но для его запуска нужен конфиг бота.

## Автоматическая офлайн-проверка

После установки зависимостей запусти полный набор тестов одной командой:

```bash
python -m pip install -r requirements-dev.txt
sh scripts/termux/validate.sh
```

Скрипт проверяет Python 3.11+, структурную целостность и синтаксис, весь pytest suite,
затем CLI smoke checks. Сетевые вызовы к провайдерам и платные LLM-запросы он не выполняет.

## Проверка и управление

Перед запуском укажи каталог целевого проекта. Сам AI TEAM может лежать
отдельно от управляемого репозитория:

```bash
TARGET="$HOME/my-project"
./scripts/ai-team-service --project-root "$TARGET" doctor
./scripts/ai-team-service --project-root "$TARGET" start
./scripts/ai-team-service --project-root "$TARGET" status
./scripts/ai-team-service --project-root "$TARGET" logs --component dispatcher --lines 120
./scripts/ai-team-service --project-root "$TARGET" logs --component telegram --lines 120
./scripts/ai-team-service --project-root "$TARGET" stop
```

Если AI TEAM должен управлять самим собой, используй `TARGET="$HOME/ai-team"`.
Флаг `--project-root` можно передавать перед командой; он также поддерживается
после неё. Без флага используется `AI_TEAM_PROJECT_ROOT`, затем текущий каталог.

`doctor` проверяет Python, каталоги состояния, блокировку single-instance,
файлы Supervisor, TaskStore, Telegram-конфигурацию, Termux и Router policy.
Отсутствие Telegram-конфига будет отмечено как проблема, пока пульт не настроен.
`status` показывает PID, heartbeat, рестарты и состояние компонентов.
Команда `logs` принимает параметры `--component dispatcher|telegram` и
`--lines N`.

## Автозапуск после перезагрузки Android

Рекомендуемый способ создаёт boot-hook и файл путей без секретов:

```bash
TARGET="$HOME/my-project"
./scripts/ai-team-service --project-root "$TARGET" install-autostart
```

Создаются:

- `~/.termux/boot/ai-team-service` — исполняемый boot-hook;
- `~/.config/ai-team/service.env` — пути к установке и целевому проекту,
  права файла ограничены владельцем (0600).

После установки **открой Termux:Boot один раз вручную**. Приложение Termux:Boot
должно быть установлено из того же источника, что и Termux.

Альтернативный статический hook можно установить командой
`scripts/termux/install-boot.sh`. Он использует тот же `service.env`, если
файл уже создан; без него предполагает установку в `~/ai-team` и целевой
каталог `$HOME`.

Для блокировки сна при установленном Termux:API:

```bash
pkg install termux-api -y
```

Затем проверь наличие `termux-wake-lock`. Wake-lock и Termux:Boot помогают
с фоновым запуском, но не гарантируют абсолютные 24/7: прошивка Android
может ограничивать фоновые процессы. Отключи оптимизацию батареи для Termux
и Termux:Boot в системных настройках, если устройство это позволяет.

## Диагностика

1. `./scripts/ai-team-service doctor`
2. `./scripts/ai-team-service status`
3. `./scripts/ai-team-service logs --component dispatcher --lines 200`
4. `./scripts/ai-team-service logs --component telegram --lines 200`
5. `python scripts/health_check.py`
6. `python scripts/termux/health.py --json` — проверка обязательных файлов, версии
   Python и заполнения диска (по умолчанию алерт/фейл на >=90%).
7. `python -m pytest -q`

`health.py` только читает состояние и не удаляет файлы. При заполнении диска
(например, старые worktree/логи/артефакты) освободите место вручную или по
разрешённой процедуре; скрипт не запускает автоматическую очистку. В Termux
диск и фоновая работа конкурируют, поэтому 24/7-режим требует контроля заполнения
и логов, а не только wake-lock.

Состояние и логи хранятся отдельно от Git-рабочего дерева в каталоге состояния
пользователя. Команды `stop` и `status` доступны локально в Termux; Telegram
для остановки не нужен.

## Границы Android

- Реальный запуск на конкретном устройстве нужно проверить командами выше.
- Termux:Boot запускается после первого ручного открытия приложения.
- Wake-lock не отменяет ограничения производителя Android.
- Непрерывную работу 24/7 нельзя гарантировать; следи за heartbeat и логами.
