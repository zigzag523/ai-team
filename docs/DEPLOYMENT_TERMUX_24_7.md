# AI TEAM на Android / Termux: сервис 24/7

Единая точка управления долгоживущими процессами в текущем checkout — `./scripts/ai-team-service`.
При наличии AUTONOMY 3.0 обёртка передаёт lifecycle в независимый **Supervisor** (`ai_team.supervisor`), который запускает и контролирует ровно два дочерних компонента — **Dispatcher** (`python -m ai_team.dispatcher ... run`) и **Telegram-контроллер** (`ai_team/telegram_controller.py`), — защищая каждый single-instance flock и следя за heartbeat. Прямой legacy `watch-all` параллельно с Dispatcher не запускается (`ai_team.service` сохраняется для совместимости PID-state и генерации autostart через Supervisor).

## Что запускается

| Компонент | Процесс | Назначение |
|---|---|---|
| telegram | `ai_team/telegram_controller.py` | личный Telegram-пульт владельца |
| dispatcher | `python -m ai_team.dispatcher --root <проект> run` (управляет отдельными задачами через оркестратор `resume`/`watch` под leases/locks, а не монолитным legacy `watch-all`) | автономный цикл: очередь задач, детект зависших этапов, восстановление |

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

Корень целевого проекта: `--project-root /путь/к/проекту` или переменная `AI_TEAM_PROJECT_ROOT`
(иначе `$PWD`; `scripts/ai-team-service` передаёт его в Supervisor как `--root`, а Supervisor — в Dispatcher и Telegram-контроллер).
Важно различать каталог установки (`AI_TEAM_ROOT` = `~/ai-team`, код AI TEAM) и целевой Git-проект (`AI_TEAM_PROJECT_ROOT`, проект, над которым работает очередь).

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

### Альтернативный хук `50-ai-team.sh` и `AI_TEAM_PROJECT_ROOT` при загрузке

Скрипт `scripts/termux/install-boot.sh [--project-root /путь/к/проекту]` копирует
`scripts/termux/boot/50-ai-team.sh` в `~/.termux/boot/50-ai-team.sh` (`0700`) — именно этот путь проверяет
`ai_team.supervisor` в `doctor`. При запуске с `--project-root` (или с `AI_TEAM_PROJECT_ROOT` в окружении
инсталлятора) он также сохраняет `AI_TEAM_ROOT` и `AI_TEAM_PROJECT_ROOT` в
`${XDG_CONFIG_HOME:-~/.config}/ai-team/service.env` с правами `0600` (без секретов). Повторный запуск без
флага не затирает сохранённый `service.env`.

`50-ai-team.sh` работает при загрузке Android неинтерактивно (без `~/.bashrc` и `~/.profile`):
- читает `${XDG_CONFIG_HOME:-~/.config}/ai-team/service.env`, если это обычный файл **не symlink**;
- использует `AI_TEAM_ROOT` (по умолчанию `$HOME/ai-team`);
- если задан `AI_TEAM_PROJECT_ROOT` (из окружения или из `service.env`), переходит в него (`cd`), проверяет
  что каталог существует и вызывает `scripts/ai-team-service --project-root "$AI_TEAM_PROJECT_ROOT" start`;
- если `AI_TEAM_PROJECT_ROOT` не задан, выполняет `cd "$AI_TEAM_ROOT"` и запускает `scripts/ai-team-service start`;
- берёт `termux-wake-lock` при его наличии (отсутствие пакета не мешает старту), пишет всё в `~/.ai-team-boot.log`
  и всегда завершается `exit 0` (ошибка конфигурации не роняет Termux:Boot, а фиксируется в логе).

Полная приёмка на устройстве (18 сценариев, владельцем) — в `docs/TERMUX_18_SCENARIOS.md`.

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

## Короткий чек-лист владельца на реальном устройстве

Точные команды (детали каждого сценария и фиксируемые результаты — `docs/TERMUX_18_SCENARIOS.md`):

1. Установка и офлайн-проверка: `pkg install python git gh -y`, клонирование в `~/ai-team`, `python -m pip install -r requirements-dev.txt`, `python scripts/health_check.py`.
2. Автозапуск: открыть приложение Termux:Boot один раз; `./scripts/ai-team-service install-autostart --project-root ~/ai-team` (или `scripts/termux/install-boot.sh --project-root ~/ai-team`); при наличии — `termux-wake-lock`; вручную снять ограничение батареи для Termux в настройках Android.
3. Запуск и диагностика: `./scripts/ai-team-service start`, затем `status` и `doctor`; проверить свежесть heartbeat в `status` и хвост `./scripts/ai-team-service logs dispatcher --lines 50`.
4. Перезагрузка устройства → снова `status`: сервис должен подняться сам (boot-хук читает `service.env`, не symlink, и передаёт `AI_TEAM_PROJECT_ROOT`).
5. Остановка: `./scripts/ai-team-service stop`, затем `status` — процессы Supervisor/Dispatcher/Telegram остановлены, lock/pid-файлы не держатся мёртвыми процессами.
6. Живой Telegram — только по opt-in инструкции `docs/TELEGRAM_SMOKE_TEST.md` (отдельный тестовый бот, изолированные `XDG_*`, disposable-проект); до её выполнения статус ниже остаётся «нет».

## Статусы проверки (строго 6 + живые контуры)

- **IMPLEMENTED** — Supervisor, Dispatcher, `scripts/ai-team-service`, `50-ai-team.sh`, `install-boot.sh` и `install-autostart` реализованы и интегрированы.
- **UNIT TESTED** — контрактные тесты скриптов и сервиса (`tests/test_autonomy3_integration.py`, `tests/test_ai_team_service.py`); полный локальный набор на коммите кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` (сессионная ветка `arena/4d0c94d6-ai-team`, документальный коммит поверх него — финальный HEAD сессии) — **1038 passed, 309 subtests passed** (Python 3.11.2, pytest 9.2.0); на `374b078` было 1035 passed.
- **INTEGRATION TESTED** — локальные интеграционные тесты Linux (`sh`, права, `service.env`, `AI_TEAM_PROJECT_ROOT`, read-only `status`/`doctor` и `health_check.py`) в `tests/test_termux_scenarios_matrix.py` (18 локальных сценариев); с живым Telegram API/LLM не проводились.
- **CI VERIFIED (частично)** — по факту зелёных GitHub Actions runs: run `50697365650` для `419ecce` и run `50696933467` для `3c2c8ff` = `success` (все 4 jobs: `static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`); базовое содержимое `7a0eb3c` — run `50650002478` = `success`. Для `fa60484` run `50708314116`, для `663ead0` run `50708874632`, для коммита кода `374b078` run `50713641278` и для коммита кода `2d3287c246280dec9e8fb6c979dd4c0704f526c0` run `50715793351` созданы на точных SHA, но все jobs (`static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`) заблокированы биллингом GitHub Actions и не стартовали (`steps=0` по API; зелёный CI для них не заявляется, детали в `docs/ARENA_CONTINUATION_STATUS.md`). Удалённая авторизованная ветка `arena/26417c08-ai-team` остаётся на `663ead0` до обычного fast-forward владельцем до финального HEAD сессии (потомка через `a93366b` и `2d3287c`).
- **DEVICE VERIFIED** — `DEVICE VERIFIED=нет` (реального Android-устройства в среде разработки нет).
- **LIVE TELEGRAM VERIFIED** — нет: живой Telegram не вызывался, только фейковый API и офлайн-soak.
- **LIVE FREE ROUTER VERIFIED** — нет: реальные запросы к бесплатным провайдерам не выполнялись.
- **PRODUCTION READY** — не заявляется: 18 сценариев на реальном устройстве (`docs/TERMUX_18_SCENARIOS.md`) и живой opt-in smoke должен выполнить владелец.
