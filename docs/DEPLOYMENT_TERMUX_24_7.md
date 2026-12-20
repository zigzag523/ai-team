# AI TEAM на Android / Termux: сервис 24/7

Единая точка управления долгоживущими процессами в текущем checkout — `./scripts/ai-team-service`.
Она запускает и останавливает **Telegram-контроллер** и **dispatcher (watch-all)** как один сервис, защищает от дублирующихся экземпляров и показывает состояние. Если проект интегрирует AUTONOMY 3.0, этот же wrapper маршрутизирует lifecycle в Supervisor; `ai_team.service` остаётся только для compatibility/autostart support.

## Что запускается

| Компонент | Процесс | Назначение |
|---|---|---|
| telegram | `ai_team/telegram_controller.py` | личный Telegram-пульт владельца |
| dispatcher | `.codex/tools/ai_team_orchestrator.py watch-all` | автономный цикл: очередь задач, workers, восстановление |

Оба процесса используют общий `TaskStore`, события `RuntimeMonitor` и mechanism'ы single-instance (файловая блокировка polling у контроллера, `InstanceLease` у dispatcher). Повторный `service start` не создаёт второй экземпляр.

## Установка

```bash
pkg update
pkg install python git gh -y
cd ~
git clone https://github.com/zigzag523/ai-team.git ai-team
cd ~/ai-team
python -m pip install -r requirements-dev.txt
python scripts/health_check.py
```

Codex CLI (основной исполнитель кода) устанавливается и авторизуется отдельно; проверка окружения — `./scripts/ai-team-service doctor`.

## Команды сервиса

```bash
./scripts/ai-team-service start              # telegram + dispatcher, без дублей
./scripts/ai-team-service stop               # мягкая кооперативная остановка
./scripts/ai-team-service restart
./scripts/ai-team-service status             # процессы, heartbeat, очередь задач
./scripts/ai-team-service logs telegram      # хвост лога (также: dispatcher)
./scripts/ai-team-service logs dispatcher --lines 200
./scripts/ai-team-service doctor             # окружение, конфиги, права
./scripts/ai-team-service install-autostart  # Termux:Boot скрипт + service.env
```

Корень проекта: `--project-root /путь/к/проекту` или переменная `AI_TEAM_PROJECT_ROOT`
(по умолчанию — текущий каталог). Тот же флаг используется всеми командами.

Как это работает:

- **start** — проверяет pid-файл с `start_token` (защита от переиспользования PID), при живом процессе не запускает второй; пишет pid-файлы с правами `600`, логи — в `$XDG_STATE_HOME/ai-team/logs/`.
- **stop** — кооперативный: контроллер проверяет флаг `stop_requested` также сразу после возврата long poll, перед каждым update и не реже раза в секунду во время retry backoff; очередь после stop не начинает следующую job. Dispatcher проверяет свой флаг в control-plane. Авто-kill не выполняется: если процесс не завершился за таймаут, сервис сообщает об этом и предлагает посмотреть логи.
- **status** — pid/heartbeat dispatcher (`state`, workers, возраст heartbeat), счётчики задач, непогашенные флаги остановки.
- **doctor** — Python ≥3.11, git/gh/codex, Telegram-конфиг, boot-скрипт, права логов.

## Автозапуск (Termux:Boot)

1. Установи приложение **Termux:Boot** из того же источника, что и Termux.
2. **Открой Termux:Boot один раз после установки** — без этого Android не выполнит его boot-скрипты.
3. Создай скрипт и зафиксируй корень проекта:

```bash
cd ~/ai-team
./scripts/ai-team-service install-autostart --project-root ~/ai-team
```

Создаётся `~/.termux/boot/ai-team-service` (права `700`) и `~/.config/ai-team/service.env` (права `600`, только пути, без секретов). Boot-скрипт берёт `termux-wake-lock` (если установлен пакет `termux-api`/`termux-tools`) и выполняет `service start`.

## Логи и диагностика

- Логи: `$XDG_STATE_HOME/ai-team/logs/telegram.log` и `dispatcher.log` (ротация при >5 МБ, `.1`).
- Состояние: `$XDG_STATE_HOME/ai-team/service/*.pid`, heartbeat — `status`.
- Почему-то не работает: `doctor` → `status` → `logs <компонент>` → `python scripts/health_check.py`.
- После рестарта выполняются recovery/reconciliation сохранённых inbox и worktree-состояний. Telegram job со статусом `queued` или `running`, оставшийся при аварийном завершении, помечается `interrupted` после получения polling lock и **не повторяется автоматически**: владелец должен явно проверить результат и запросить retry, чтобы не задвоить внешние действия. Для отдельных worker/recovery потоков применяются их собственные правила продолжения.

## Честные ограничения Android

`termux-wake-lock`, Termux:Boot и отключение оптимизации батареи **не гарантируют** абсолютный режим 24/7: прошивка и настройки устройства могут ограничивать фоновые процессы. Поэтому:

- `status` показывает возраст heartbeat — по нему видно, что процесс жив, но «спит»;
- после перезагрузки автозапуск срабатывает только если Termux:Boot был открыт хотя бы один раз;
- остановка сервиса всегда возможна локально: `./scripts/ai-team-service stop` (Telegram для этого не нужен).

## Будущий VPS

Архитектура переносима: тот же CLI, TaskStore, агенты, Telegram и реестр проектов. На Linux/service manager заменяются только механизм запуска (systemd-юнит вместо Termux:Boot), хранение секретов и мониторинг. VPS-инструкция появится при подключении; сейчас она не требуется.

## Проверено в этой сборке

- Юнит- и интеграционные тесты (`tests/test_ai_team_service.py`, `tests/test_ai_team_telegram_controller.py`) — локально на Linux (Python 3.11) и в CI (3.11/3.12/3.13).
- Запуск на реальном Android-устройстве выполняется владельцем: `doctor`, `start`, `status`, перезагрузка → автозапуск, `stop`.
