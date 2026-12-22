# Первый запуск AI TEAM на Android/Termux

Краткая инструкция для владельца: поставить, проверить, запустить/остановить
Supervisor, диагностировать, при желании подключить отдельный Telegram-пульт.
Telegram **необязателен**: без него Dispatcher и локальная работа работают.

> **Что проверено в этой задаче.** Linux-контейнер, Python 3.14, реальный
> Termux/Android не использовался. Live-вызовы Gemini/OpenRouter/Telegram API
> не выполнялись. Android-проверки, автозапуск после перезагрузки и работа
> пульта на устройстве требуют реального телефона (см. раздел 9).

Текущий checkout в среде разработки: `/workspace/opt/data/AI_TEAM/audit/ai-team`.
После установки на телефоне AI TEAM обычно лежит в `~/ai-team`; ниже `~` =
домашний каталог. Замени пути на свои, если ставь в другое место.

---

## 0. Три вещи, которые важны с первого запуска

1. **Supervisor** — долгоживущий процесс-контроллер. Он запускает и следит за
   **Dispatcher** и **Telegram-контроллером** (если настроен), хранит heartbeat,
   считает перезапуски и не даёт бесконечному циклу падений.
2. **Telegram — необязателен.** Нет конфига — компонент `NOT_CONFIGURED`,
   `doctor`/`status` проходят, Dispatcher работает локально. Некорректный
   конфиг — это `MISCONFIGURED`/ISSUE, а не «нет конфига»: Supervisor не
   перезапускает Telegram в цикле и ждёт исправления.
3. **`--project-root` — это проект, которым управляет AI TEAM**, а не каталог
   установки AI TEAM. Если AI TEAM должен управлять самим собой, цель —
   `~/ai-team`. Код AI TEAM всегда загружается из каталога установки.

---

## 1. Установка в Termux

Нужны Termux и, для автозапуска после перезагрузки, Termux:Boot (из того же
источника, что и Termux). Требуется Python 3.11+.

Одной командой (идемпотентно; существующие секреты и `.env` не перезаписывает):

```bash
pkg update
pkg install git -y
git clone https://github.com/zigzag523/ai-team.git ~/ai-team
sh ~/ai-team/scripts/termux/setup.sh
```

Полезные флаги `setup.sh`:

```text
--project-root DIR   целевой проект, которым управляет AI TEAM (по умолчанию ~/ai-team)
--with-tests         установить requirements-dev.txt (pytest) для офлайн-проверок
--no-pkg             пропустить pkg install
--no-autostart       не ставить Termux:Boot hook
--no-start           только подготовить/проверить, без запуска Supervisor
```

Если репозиторий приватный, сначала авторизуй GitHub (`gh auth login`) или
клонируй способом, доступным твоему аккаунту. Для проверки неmerged-изменений
клонируй нужную ветку/PR-ветку явно и не подменяй ею обычную установку.

Ручная установка, если `setup.sh` не подходит:

```bash
pkg update
pkg install python git gh -y
git clone https://github.com/zigzag523/ai-team.git ~/ai-team
cd ~/ai-team
python -m pip install -r requirements-dev.txt
python scripts/health_check.py
PYTHONPATH=. python -m pytest -q
```

`setup.sh` создаёт `~/.config/ai-team` и `~/.local/state/ai-team` (0700), шаблон
`.env` (0600) без перезаписи секретов, при наличии Termux ставит автозапуск и
запускает Supervisor. `scripts/ai-team-service` — **shell-скрипт**: запускай
`sh scripts/ai-team-service ...`, а не `python scripts/ai-team-service`.

---

## 2. Проверка окружения

```bash
cd ~/ai-team
python scripts/health_check.py
sh scripts/termux/validate.sh        # полный pytest + синтаксис + CLI smoke, без сети
python -m ai_team --help
python llm_router.py --help
sh scripts/ai-team-service doctor
```

Ожидаемо: `health_check.py` — OK; `validate.sh` — зелёный набор тестов
(около 1000 тестов; требует `pytest`, поставь `--with-tests` или
`pip install -r requirements-dev.txt`); `doctor` — OK. Отсутствие Telegram
не должно делать `doctor` красным.

`python -m pytest -q` — полный локальный прогон; он не выполняет сетевые
запросы к провайдерам. На Linux-контейнере в этой задаче прогон был зелёным;
это не заменяет прогон в GitHub Actions и на Android.

---

## 3. Запуск и остановка Supervisor

Подставь свой целевой проект (каталог Git-репозитория, который AI TEAM должен
управлять). Пример — отдельный проект `~/my-project`:

```bash
TARGET="$HOME/my-project"
sh scripts/ai-team-service --project-root "$TARGET" start
sh scripts/ai-team-service --project-root "$TARGET" status
```

Если AI TEAM управляет самим собой:

```bash
sh scripts/ai-team-service --project-root "$HOME/ai-team" start
```

Остановка и перезапуск:

```bash
sh scripts/ai-team-service --project-root "$TARGET" stop
sh scripts/ai-team-service --project-root "$TARGET" restart
```

`stop` — штатный: останавливает Supervisor и компоненты, сохраняет диагностику
прошлых падений. Telegram для остановки не нужен.

Формат команды: флаг `--project-root` можно ставить **до или после**
подкоманды; источник по умолчанию — `AI_TEAM_PROJECT_ROOT`, затем текущий
каталог (`$PWD`). Без флага AI TEAM возьмёт текущий каталог, поэтому из
каталога целевого проекта флаг часто не нужен — но явный путь надёжнее.

Прямой запуск Supervisor в фоне/передний план:

```bash
python -m ai_team.supervisor run --root "$TARGET"       # передний план, Ctrl+C — остановка
python -m ai_team.supervisor status --root "$TARGET"
python -m ai_team.supervisor doctor --root "$TARGET"
python -m ai_team.supervisor logs --root "$TARGET" --component dispatcher --lines 120
```

Что происходит при `start`: Supervisor поднимает Dispatcher; Telegram-запуск
получается только при наличии корректного конфига. Если конфига нет, Supervisor
не падает и не перезапускает пульт. Dispatcher продолжает свою работу
(очередь задач, восстановление, авто-пайплайн) без Telegram.

---

## 4. Диагностика

```bash
sh scripts/ai-team-service --project-root "$TARGET" doctor
sh scripts/ai-team-service --project-root "$TARGET" status
sh scripts/ai-team-service --project-root "$TARGET" logs --component dispatcher --lines 200
sh scripts/ai-team-service --project-root "$TARGET" logs --component telegram --lines 200
sh scripts/ai-team-service --project-root "$TARGET" check-supervisor
sh scripts/ai-team-service --project-root "$TARGET" check-dispatcher
python scripts/health_check.py
```

Как читать результат:

- `[OK] Компонент telegram: status=not_configured ... локальное использование` —
  норма для установки без пульта. `doctor` и `status` завершаются с кодом 0.
- `[ISSUE] ... misconfigured` / `MISCONFIGURED` — конфиг есть, но недействителен:
  битый JSON, права не `600`, неверный формат token или `owner_telegram_id`.
  Исправь конфиг; Supervisor не будет рестартовать Telegram в цикле.
- `status` выводит `Статус: здоров` / `НЕЗДОРОВЬЕ` и возвращает 0/1
  соответственно. `doctor` — 0 при отсутствии ISSUE, 1 при проблемах.
- При аварии Dispatcher/Telegram Supervisor перезапускает компонент с
  ограниченным backoff и бюджетом; в `status` видно число перезапусков,
  причину последнего падения и следующую попытку. Если бюджет исчерпан —
  нужна проверка причины, а не бесконечные рестарты.
- Состояние и логи вне Git-дерева: `~/.local/state/ai-team/supervisor/`
  (`state.json`, heartbeat, логи `supervisor.log`, `dispatcher.log`,
  `telegram.log`). Не коммить их и не публикуй.
- Если `start` пишет «Supervisor уже работает» — второй экземпляр не создан;
  смотри `status` и логи, принудительно не убивай процесс без необходимости.

---

## 5. Что нужно для бесплатного Router

- Python 3.11+, Git; основные модули — стандартная библиотека, тесты — `pytest`.
- Подтверждённые бесплатные маршруты в локальной policy и ключи провайдеров:
  **Gemini и/или OpenRouter**. Ключи — в окружении или в `.env`/конфиге AI TEAM
  с правами `0600`; значение не печатается. Безопасный ввод:
  `python llm_router.py configure-provider --provider <id> --api-key-env GEMINI_API_KEY --set-api-key`.
- Платные и неподтверждённые модели (`billing_type=unknown`) не используются
  автоматически. Если разрешённого бесплатного маршрута нет, задача остаётся
  в `router_paused`, а не уходит на платный маршрут.
- Проверка без сети: `python llm_router.py diagnose`,
  `python llm_router.py show-routes`, `sh scripts/ai-team-service ... doctor`.
  Наличие ключа не гарантирует бесплатный тариф; живые вызовы в этой задаче
  не выполнялись.

---

## 6. Codex CLI — устанавливается и авторизуется отдельно

Codex CLI не входит в `setup.sh` и не настраивается токенами AI TEAM.
Установи его по официальной инструкции Codex, затем:

```bash
codex --version
codex login
```

Без Codex исполнение задач через агентов не будет доступно; планирование и
ревью через Router могут работать, если настроены разрешённые бесплатные
маршруты, а локальные проверки (`doctor`, `status`, логи) работают всегда.
Авторизация Codex — отдельная, ей управляет сам Codex; не копируй её токены
в конфиги AI TEAM.

---

## 7. Отдельный Telegram-пульт (опционально)

Пульт — отдельный бот, только личный чат владельца, не группы.

1. Создай отдельного бота через BotFather и получи его token.
2. Получи свой числовой Telegram ID.
3. Из каталога установки AI TEAM:

   ```bash
   cd ~/ai-team
   python scripts/configure_telegram.py
   ```

   Токен вводится скрыто, ID — обычным вводом. Файл
   `~/.config/ai-team/telegram-controller.json` создаётся с правами `600`,
   токен не печатается и не попадает в Git.
4. Если Supervisor запущен, он подхватит конфиг на ближайшем тике (по умолчанию
   ~10 с) и запустит контроллер — переустанавливать/перезапускать Supervisor
   не нужно. Проверь `status`: Telegram должен стать `running`.
5. Без Supervisor (ручной запуск только пульта):

   ```bash
   cd ~/my-project
   sh ~/ai-team/scripts/ai-team-telegram --project-root "$PWD"
   ```

   Обёртка берёт код AI TEAM из каталога установки и передаёт цель через
   `--root`. Не запускай `python -m ai_team.telegram_controller` из целевого
   проекта: там может быть одноимённый пакет. Остановка — `Ctrl+C`.
6. Управление Supervisor: `sh scripts/ai-team-service --project-root "$TARGET" stop`
   останавливает и пульт, если он запущен Supervisor'ом.

Сценарии с конфигом:

- нет файла — `NOT_CONFIGURED`, `doctor`/`status` OK, локальная работа идёт;
- файл недействителен (битый JSON, права, token/owner ID) — `MISCONFIGURED`/ISSUE,
  Supervisor не перезапускает пульт; исправь конфиг — после этого он запустится
  автоматически без переустройства;
- корректный конфиг добавлен/исправлен на работающем Supervisor — пульт
  запускается на следующем тике, Dispatcher продолжает работать.

Токен и конфиг не коммить, не передавай в чаты/логи. Telegram не является
end-to-end encrypted; PAT через Telegram — только если этот канал допустим
(иначе локальный `gh auth login`). Пульт не добавляй в группы.

---

## 8. Что доступно без Telegram

Без пульта работают: Supervisor и Dispatcher (перезапуски, восстановление
осиротевших этапов, очередь, lease, авто-пайплайн), локальные CLI-команды
(`ai-team plan/run/status`, оркестратор, `safe_resume`), Router-планирование/
ревью/патчи при настроенных бесплатных маршрутах, диагностика и логи.
Telegram нужен для удалённых команд, уведомлений в чат, приёма фото/визуала
и ввода GitHub-токена через чат — локальные эквиваленты есть в CLI/доках.
Если Codex не установлен, исполнение задач через агентов недоступно, но
локальная диагностика и Router-этапы могут работать.

---

## 9. Что требует реального Android-устройства (в этой задаче не проверялось)

- Termux:Boot автозапуск после перезагрузки (сначала один раз вручную открыть
  приложение), `termux-wake-lock`, исключение из оптимизации батареи.
- Реальная 24/7-работы: Android может ограничивать фоновые процессы;
  абсолютная гарантия не даётся — следи за heartbeat и логами.
- Реальный Telegram long polling, команды, уведомления и фото на устройстве.
- Codex CLI и его авторизация на Android; GitHub push/PR с устройства.
- Производительность/диск/лимиты процессов на конкретной прошивке; живые
  бесплатные вызовы моделей.

Проверка на телефоне: установить → `health_check.py` → `doctor`/`status` →
при необходимости настроить Telegram → перезагрузить устройство → убедиться,
что Supervisor/Dispatcher поднялись и логи без ошибок. В этой задаче
Android-проверка **не выполнялась** (Linux-контейнер, нет устройства и нет
разрешения на live-вызовы).

---

## 10. Минимальный чек-лист «завтра утром»

1. `sh ~/ai-team/scripts/termux/setup.sh` (или ручная установка).
2. `python scripts/health_check.py` и `sh scripts/ai-team-service doctor`.
3. `sh scripts/ai-team-service --project-root "$TARGET" start` и `status`.
4. Если нужен пульт: `scripts/configure_telegram.py`, дождаться тика, `status`
   показывает Telegram `running`.
5. При проблемах: `logs` по компонентам, `doctor`, затем `restart`/`stop`.
6. Если нужен автозапуск: `install-autostart`, один раз открыть Termux:Boot,
   перезагрузить и проверить `status`/логи.

Если `doctor` показывает `MISCONFIGURED` для Telegram — это не «пульт не
настроен», а неверный/небезопасный конфиг: исправь его, а не удаляй в надежде,
что проблема исчезнет.