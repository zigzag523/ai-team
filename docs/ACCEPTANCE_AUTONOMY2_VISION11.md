# Сценарий приёмки: AUTONOMY 2.0 + VISION 1.1 (один, для владельца)

Единый живой сценарий. Выполняется **на устройстве владельца (Termux)** или
в окружении с настоящими бесплатными ключами. Локальные мок-тесты и CI
зелёные, но **не заменяют** этот прогон: без него статусы
`INTEGRATION TESTED` (с живыми сервисами), `DEVICE VERIFIED` (на устройстве) и
`PRODUCTION READY` не заявляются.

Длительность: ~20–40 минут. Стоимость: 0 — используются только
бесплатные маршруты из allow-list владельца; платные вызовы запрещены.

## 0. Подготовка (один раз)

```bash
git pull --ff-only
python -m pytest -q            # ожидаемо: все зелёные (на момент приёмки milestone:
                               # 595 passed, 105 subtests; счётчик растёт — см. CI)
python scripts/health_check.py # ожидаемо: [OK]
```

Добавить (если ещё нет) бесплатные модели с нужными capabilities —
через Provider Platform / Telegram-меню «Модели»:

```bash
python llm_router.py add-model <provider> <model> --capabilities chat,tools
python llm_router.py add-model <provider> <model> --capabilities chat,vision
# и добавить обе пары в бесплатный allow-list роли planner (и coder для tools)
```

Ключи провайдеров — только в локальном окружении (`.env`/Termux), никогда
в чат, git или логи.

## 1. VISION 1.1 — статус доступности (без сети)

```bash
ai-team vision status
```

Ожидаемо (при настроенных моделях): `VISION_STATUS: READY`, строка
`✔ <provider>/<model> — free, ключ: есть (<ИМЯ_ПЕРЕМЕННОЙ>), allow-list: planner`,
`PROBE: не запрашивался`. Код возврата 0.
Без настроенных vision-моделей: `VISION_STATUS: NOT_CONFIGURED` (код 2) с
конкретной причиной и подсказкой настройки; платная модель никогда не
попадает в READY.

```bash
ai-team vision status --probe
```

Ожидаемо: `PROBE: ok · <provider>/<model> · request_id=…` — ровно один
реальный запрос к первой ГОТОВОЙ модели; при неготовности
`PROBE: пропущен` без сетевых вызовов.

Негативный контроль (C5): `cat $XDG_CONFIG_HOME/ai-team/providers.json`
подделать повреждённым → `VISION_STATUS: VISION_UNAVAILABLE`, содержимое
файла в выводе не появляется; никаких значений ключей в выводе/логах.

## 2. AUTONOMY 2.0 A — инструментальное исследование в plan

```bash
ai-team plan --title "Исследование" --task-file /tmp/task.txt --research tools
```

Ожидаемо (модель с `tools` в allow-list): в выводе
`Исследование планировщика: N итераций, инструменты: …` (реальные вызовы
`repo_list_dir`/`repo_read_file`/`git_status`), план составлен по фактам;
в записи задачи `plan_research.status = final`; в
`state/…/runtime/tool-history.jsonl` — записи с `stage=plan` и тегом
`task_id`; `runtime/tool-audit.jsonl` пополнился (режим 600).

Негативный контроль: убрать пару из allow-list и повторить с
`--research tools` → отказ «Инструментальный режим обязателен…», статус
`plan_failed`, ни одного обращения Router без tools-маршрута; с
`--research auto` → предупреждение «…текстовый режим» и план по
статическому индексу (A5: старый текстовый режим не сломан).

## 3. AUTONOMY 2.0 A — пред-исследование в execute

```bash
ai-team execute <ID> --isolate
```

Ожидаемо: перед Codex выводится `Предварительное исследование: N итераций…`
(или честное предупреждение о недоступности), в промпте Codex присутствует
блок «ПРЕДВАРИТЕЛЬНОЕ ИССЛЕДОВАНИЕ ИНСТРУМЕНТАМИ», в записи задачи
`execution_research.status = final` (или `unavailable`), выполнение и
дальнейший пайплайн работают как раньше; политика исследовательского цикла
не даёт прав на запись/ git-мутации (негативный контроль: попытка
`write_file` моделью → инструмент отклонён, файл не создан — покрыто
тестом `test_execution_research_forbidden_tool_is_refused`).

## 4. AUTONOMY 2.0 B — восстановление зависшего/мёртвого worker'а

Дрилл (безопасный, на тестовой задаче):

1. Запустите этап (`ai-team run …` в отдельном терминале) и убейте процесс
   (`kill -9 <pid>` этапа) в момент статуса `executing` — lock освобождается
   ядром.
2. Запустите: `ai-team recover` (или подождите цикл dispatcher).

Ожидаемо: задача получает `status=interrupted`, `interrupted_stage=execute`,
`worker_recovery.reason=task_lock_free_owner_dead`, worktree и частичные
изменения сохранены; событие `worker.recovered` в журнале; повторный
`recover` ничего не меняет (одноразовость).

Дрилл2 (долгая живая задача): при этапе старше 15 минут с захваченным
lock событие `worker.hung` приходит в Telegram **один раз** (повтор — не
ранее часа), задача остаётся активной (не валяется «за долгий срок»),
процесс не убивается.

В Telegram → 📊 Dashboard: блок «Воркеры» (pid/пульс/длительность/lock),
«Ожидают восстановления», «Долгие этапы с живым lock», строка последнего
восстановления; при убитом dispatcher — уведомление `dispatcher.stalled`
один раз в час.

## 5. Что записать в отчёт

| Шаг | Команда | Факт (код/вывод) |
|---|---|---|
| Vision status | `ai-team vision status` | READY/NOT_CONFIGURED/VISION_UNAVAILABLE |
| Vision probe | `ai-team vision status --probe` | ok/пропущен + request_id |
| Plan tools | `… --research tools` | итерации, инструменты, plan_research |
| Plan fallback | `… --research auto` без tools-маршрута | предупреждение + текстовый режим |
| Execute research | `ai-team execute <ID>` | блок в промпте, execution_research |
| Recover drill | kill + `ai-team recover` | interrupted + worker_recovery + 1 событие |
| Dashboard | Telegram 📊 | воркеры/восстановление/Vision-строка |

Статусы в отчёте — строго из шести разрешённых: IMPLEMENTED, UNIT TESTED, CI VERIFIED,
INTEGRATION TESTED, DEVICE VERIFIED, PRODUCTION READY. `INTEGRATION TESTED` с живыми
сервисами, `DEVICE VERIFIED` и `PRODUCTION READY` ставятся только по факту выполнения
этого сценария на реальном устройстве владельца (в песочнице: `DEVICE VERIFIED=нет`).
