# Termux / Android — 18 сценариев проверки автономии (DEVICE VERIFIED=нет)

Этот документ задаёт ровно **18 сценариев** приёмки AUTONOMY 3.0 на реальном устройстве
владельца под управлением Android / Termux и отделяет их от того, что реально проверено
в песочнице разработки.

> **Честное заявление:** в среде разработки (Linux sandbox Arena) **нет Android-устройства,
> нет приложения Termux:Boot и нет реального `termux-wake-lock`**. Поэтому на устройстве
> сейчас `DEVICE VERIFIED=нет` (по всем 18 сценариям). Запуск на реальном Android выполняет
> только владелец по этому документу и `docs/DEPLOYMENT_TERMUX_24_7.md`.

## Используемые статусы (строго 6)

В этом и других статусных документах применяются только шесть статусов:
`IMPLEMENTED`, `UNIT TESTED`, `CI VERIFIED`, `INTEGRATION TESTED`, `DEVICE VERIFIED`,
`PRODUCTION READY`.

Для компонентов Termux и сервисного wrapper на текущей ветке:
- **IMPLEMENTED** — код Supervisor, Dispatcher, service wrapper и Termux boot-скриптов есть в репозитории.
- **UNIT TESTED** — покрыт регрессионными и контрактными тестами (`pytest`, маркер `fast`).
- **INTEGRATION TESTED** — локальные интеграционные проверки на Linux (реальный `sh`, реальные права `0600`/`0700`, временные Git/XDG каталоги, вызов CLI `status`/`doctor` без запуска демонов и без сети) выполнены в `tests/test_termux_scenarios_matrix.py`. Это **локальные** интеграционные тесты нескольких компонентов, а не живой Telegram API и не Android.
- **CI VERIFIED** — подтверждается зелёным GitHub Actions run на точном commit ветки `arena/26417c08-ai-team` (см. `docs/ARENA_CONTINUATION_STATUS.md`); сам по себе статус локальных тестов CI не подтверждает.
- **DEVICE VERIFIED** — `DEVICE VERIFIED=нет` (не выполнялось на реальном Android-устройстве).
- **PRODUCTION READY** — не заявляется (требует `DEVICE VERIFIED`, живых проверок владельца и длительного наблюдения на устройстве).

## Связь «сценарий на устройстве ↔ локальный тест»

Каждый из 18 сценариев ниже имеет одноимённый локальный тест в
`tests/test_termux_scenarios_matrix.py` (`test_01` … `test_18`).
Локальный тест проверяет логику shell-скриптов, парсинг аргументов, права файлов,
безопасность `service.env` (не symlink, `0600`), разрешение `AI_TEAM_PROJECT_ROOT`
и CLI `status`/`doctor` на Linux с фиктивным регистратором вместо запуска демонов.
Это **не** заменяет реальный запуск на Android — поэтому у каждого сценария стоит `DEVICE VERIFIED=нет`.

---

## Сценарий 1 — Подготовка окружения Termux и health_check
- **На Android выполнить:** `pkg update && pkg install python git gh -y`, `cd ~/ai-team`, `python scripts/health_check.py`, проверить `python --version` (≥ 3.11) и `echo "$PREFIX"` (содержит `com.termux`).
- **Ожидаемый результат:** `health_check.py` завершается с кодом 0 и печатает `[OK]` по всем обязательным файлам и синтаксису; `doctor` показывает наличие Python/git и честный вердикт по Termux-компонентам.
- **Локально проверено:** `test_01` запускает настоящий `scripts/health_check.py` офлайн.
- **DEVICE VERIFIED=нет**

## Сценарий 2 — Синтаксис `sh -n` и исполняемые права Termux-скриптов
- **На Android выполнить:** `sh -n scripts/termux/boot/50-ai-team.sh && sh -n scripts/termux/install-boot.sh && sh -n scripts/ai-team-service`, убедиться что все три файла исполняемы (`test -x`).
- **Ожидаемый результат:** синтаксис без ошибок, все три скрипта имеют бит исполнения.
- **Локально проверено:** `test_02` выполняет `sh -n` и проверяет `os.access(..., X_OK)`.
- **DEVICE VERIFIED=нет**

## Сценарий 3 — Честные ограничения Android в boot-скрипте
- **На Android выполнить:** прочитать комментарии в `scripts/termux/boot/50-ai-team.sh`.
- **Ожидаемый результат:** скрипт имеет shebang `/data/data/com.termux/files/usr/bin/sh`, не обещает абсолютный 24/7 и прямо упоминает ограничения экономии батареи (`battery`) и отсутствие `guarantee`.
- **Локально проверено:** `test_03` проверяет shebang, `exit 0` и текст ограничений.
- **DEVICE VERIFIED=нет**

## Сценарий 4 — Установка хука `install-boot.sh` в `~/.termux/boot/`
- **На Android выполнить:** `scripts/termux/install-boot.sh`, затем проверить `ls -ld ~/.termux/boot ~/.termux/boot/50-ai-team.sh` и открыть приложение Termux:Boot один раз вручную.
- **Ожидаемый результат:** каталог `~/.termux/boot` имеет права `0700`, файл `50-ai-team.sh` — `0700`, скрипт печатает путь установки и напоминание открыть Termux:Boot.
- **Локально проверено:** `test_04` запускает `install-boot.sh` через `sh` в чистом временном `HOME` и проверяет пути и права `0700`.
- **DEVICE VERIFIED=нет**

## Сценарий 5 — `install-boot.sh --project-root` сохраняет безопасный `service.env`
- **На Android выполнить:** `scripts/termux/install-boot.sh --project-root ~/проект`, проверить `ls -l ~/.config/ai-team/service.env` (`${XDG_CONFIG_HOME:-~/.config}`).
- **Ожидаемый результат:** `service.env` создаётся с правами `0600`, содержит только строки `AI_TEAM_ROOT="..."` и `AI_TEAM_PROJECT_ROOT="..."` (без токенов/ключей); запуск без `--project-root` не затирает уже сохранённый `service.env`.
- **Локально проверено:** `test_05` проверяет оба запуска (с флагом и повторный без флага), права `0600` и отсутствие секретных слов.
- **DEVICE VERIFIED=нет**

## Сценарий 6 — `install-autostart` (совместимый путь) тоже даёт рабочий хук и `service.env`
- **На Android выполнить:** `./scripts/ai-team-service install-autostart --project-root ~/проект`, проверить сгенерированный boot-скрипт (`sh -n`) и `service.env`.
- **Ожидаемый результат:** оба пути установки (`install-autostart` → `ai-team-service` и `install-boot.sh` → `50-ai-team.sh`) создают совместимый `service.env` и не запускают параллельных `watch-all` в обход Supervisor.
- **Локально проверено:** `test_06` вызывает `install_autostart(...)` во временные каталоги и проверяет `sh -n`, права и `service.env`.
- **DEVICE VERIFIED=нет**

## Сценарий 7 — Холодный старт Termux:Boot в неинтерактивном `sh` (без `~/.profile`, из чужого `PWD`)
- **На Android выполнить:** перезагрузить телефон после установки и однократного открытия Termux:Boot, проверить `cat ~/.ai-team-boot.log` и `./scripts/ai-team-service status`.
- **Ожидаемый результат:** независимо от рабочего каталога `PWD` и без чтения `~/.bashrc` хук запускает `scripts/ai-team-service start` из `AI_TEAM_ROOT` (по умолчанию `$HOME/ai-team`), записывает строку старта в `~/.ai-team-boot.log` и завершается кодом `0`.
- **Локально проверено:** `test_07` запускает настоящий `50-ai-team.sh` через `sh` с `PWD` вне checkout и фиктивным сервисом-регистратором.
- **DEVICE VERIFIED=нет**

## Сценарий 8 — Пользовательский `AI_TEAM_ROOT` (AI TEAM установлен не в `~/ai-team`)
- **На Android выполнить:** задать `AI_TEAM_ROOT` в `service.env` или окружении, перезапустить хук вручную (`sh ~/.termux/boot/50-ai-team.sh`), проверить лог.
- **Ожидаемый результат:** хук вызывает именно `$AI_TEAM_ROOT/scripts/ai-team-service` из указанного каталога, а не жёстко прописанный путь.
- **Локально проверено:** `test_08` размещает фиктивный сервис в нестандартном пути с пробелом и проверяет факт вызова.
- **DEVICE VERIFIED=нет**

## Сценарий 9 — Передача `AI_TEAM_PROJECT_ROOT` в целевой Git-проект
- **На Android выполнить:** задать `AI_TEAM_PROJECT_ROOT=/data/data/com.termux/files/home/my-project` (отдельный Git-проект, не сам AI TEAM), запустить хук, проверить `scripts/ai-team-service status` и лог.
- **Ожидаемый результат:** в логе есть строка `project root: ...`, сервис получает `--project-root` с этим путём и работает над задачами этого проекта.
- **Локально проверено:** `test_09` проверяет, что регистратор получил одиночный аргумент `--project-root <путь>`, `start` и `cwd == project root`.
- **DEVICE VERIFIED=нет**

## Сценарий 10 — `AI_TEAM_PROJECT_ROOT` подхватывается из `service.env` при загрузке
- **На Android выполнить:** очистить экспорт `AI_TEAM_PROJECT_ROOT` в текущей оболочке (`unset AI_TEAM_PROJECT_ROOT`), убедиться, что он есть в `service.env` (сценарий 5), и запустить `env -u AI_TEAM_PROJECT_ROOT sh scripts/termux/boot/50-ai-team.sh`.
- **Ожидаемый результат:** несмотря на неинтерактивный запуск и `unset` в оболочке, `service.env` подхватывается, и сервис стартует с проектом из `service.env` — это главный путь для автозагрузки Android, где переменные сессии Termux не живут.
- **Локально проверено:** `test_10` проверяет отсутствие переменной в окружении при наличии `service.env` (с `XDG_CONFIG_HOME` во временном каталоге).
- **DEVICE VERIFIED=нет**

## Сценарий 11 — Путь к проекту с пробелами не разрывается
- **На Android выполнить:** создать Git-проект в каталоге с пробелом (`mkdir -p ~/projects/my app && git -C ~/projects/my\ app init`), записать путь в `AI_TEAM_PROJECT_ROOT` и запустить хук.
- **Ожидаемый результат:** сервис получает один аргумент `--project-root` со всем путём целиком (не разрезанный на «my» и «app»), в логе нет ошибки «not an existing directory».
- **Локально проверено:** `test_11` использует каталог проекта с двумя пробелами и кириллицей.
- **DEVICE VERIFIED=нет**

## Сценарий 12 — Предсказуемый приоритет: сохранённый `service.env` важнее случайного окружения
- **На Android выполнить:** записать `AI_TEAM_PROJECT_ROOT` в `service.env`, передать в команду `AI_TEAM_PROJECT_ROOT=/other/dir sh scripts/termux/boot/50-ai-team.sh` и проверить лог.
- **Ожидаемый результат:** источается сохранённая конфигурация `service.env` (одинаково в `50-ai-team.sh` и в скрипте `ai_team.service install-autostart`); без `service.env` используется окружение или `AI_TEAM_ROOT`. Поведение задокументировано и не зависит от порядка случайных экспортов.
- **Локально проверено:** `test_12` проверяет приоритет `service.env` над окружением и fallback на окружение при отсутствии `service.env`.
- **DEVICE VERIFIED=нет**

## Сценарий 13 — `service.env` как symlink игнорируется (защита от подмены)
- **На Android выполнить (опционально, для аудита):** подложить вместо `service.env` символическую ссылку на посторонний файл и запустить хук, затем вернуть обычный файл `0600`.
- **Ожидаемый результат:** хук **не** источает symlink, пишет в лог `service.env absent (or symlink skipped)`, продолжает со стандартными путями и завершается `0`.
- **Локально проверено:** `test_13` создаёт вредоносный файл-цель с командой записи маркера и проверяет, что маркер не создан.
- **DEVICE VERIFIED=нет**

## Сценарий 14 — `termux-wake-lock` используется при наличии и не ломает старт при отсутствии
- **На Android выполнить:** (а) без установленного пакета `termux-api`/`termux-wake-lock` проверить `~/.ai-team-boot.log`; (б) после `pkg install termux-api` повторить старт.
- **Ожидаемый результат:** в (а) в логе `termux-wake-lock: not available (continuing without it)` и сервис всё равно стартует; в (б) в логе `termux-wake-lock: held` и `termux-wake-lock` действительно вызван (`dumpsys power` показывает WakeLock при необходимости проверки владельцем).
- **Локально проверено:** `test_14` прогоняет оба случая через `PATH` с фиктивным и без фиктивного `termux-wake-lock`.
- **DEVICE VERIFIED=нет**

## Сценарий 15 — Несуществующий `AI_TEAM_PROJECT_ROOT` не запускает работу в мусорной папке
- **На Android выполнить (диагностический тест):** временно указать `AI_TEAM_PROJECT_ROOT=/nonexistent/termux/path`, запустить хук, вернуть правильный путь.
- **Ожидаемый результат:** в `~/.ai-team-boot.log` явная строка `ERROR: AI_TEAM_PROJECT_ROOT is not an existing directory: ...`, запуск `ai-team-service` **не выполняется** (чтобы Supervisor не начал оперировать `$HOME` или `/`), код выхода хука всё равно `0`.
- **Локально проверено:** `test_15` проверяет отсутствие вызова сервиса, текст ошибки в логе и `returncode == 0`.
- **DEVICE VERIFIED=нет**

## Сценарий 16 — Неполная установка (`scripts/ai-team-service` отсутствует) не роняет Termux:Boot
- **На Android выполнить (диагностический тест):** указать `AI_TEAM_ROOT` на пустой существующий каталог и вызвать хук.
- **Ожидаемый результат:** в логе честный `ERROR: ... not found or not executable`, никакого необработанного падения оболочки, код возврата хука `0`.
- **Локально проверено:** `test_16` запускает настоящий `50-ai-team.sh` с пустым каталогом в роли `AI_TEAM_ROOT`.
- **DEVICE VERIFIED=нет**

## Сценарий 17 — Статус и `doctor` до и после `start`/`stop` без дублей и без сети
- **На Android выполнить:** `./scripts/ai-team-service status`, `./scripts/ai-team-service doctor`, затем `./scripts/ai-team-service start` и ещё раз `start` (второй старт не должен создать дублирующий Supervisor/Dispatcher/poller), затем `./scripts/ai-team-service stop`.
- **Ожидаемый результат:** `status` показывает честные состояния (`running` только при живых процессах и свежем heartbeat), `doctor` выполняется без сетевых проверок (`Сетевых проверок и обращений к моделям не выполнялось.`), повторный `start` блокируется single-instance flock, после `stop` статус показывает остановку.
- **Локально проверено:** `test_17` выполняет реальные `scripts/ai-team-service status` и `scripts/ai-team-service doctor` (не запуская демонов!) против временного Git-проекта с изолированными `XDG_*` и проверяет офлайн-вывод `doctor`.
- **DEVICE VERIFIED=нет**

## Сценарий 18 — Итоговая приёмка владельца: 18/18 на Android только по фактическим логам
- **На Android выполнить:** заполнить таблицу из 18 сценариев датой, моделью телефона, версией Android/Termux и фактическим выводом команд, проверив перезагрузку устройства, реальную остановку фонового процесса и отсутствие дублей.
- **Ожидаемый результат:** только после фактического успешного прогона владелец вправе отметить сценарии как `DEVICE VERIFIED`; отсутствие многочасового прогона или прошивочные ограничения делают `PRODUCTION READY` не заявляемым.
- **Локально проверено:** `test_18` проверяет целостность этого документа: ровно 18 пронумерованных сценариев, в каждом явный `DEVICE VERIFIED=нет`, отсутствие утверждений «проверено на устройстве» и использование только 6 строгих статусов.
- **DEVICE VERIFIED=нет**
