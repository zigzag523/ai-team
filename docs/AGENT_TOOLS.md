# AGENT TOOLS — инструменты агентов (Tool Calling)

Документ описывает **реальное поведение** сборки: Agent Tool Runtime, наборы
инструментов этапов A–G, permission-уровни, лимиты цикла и границы
поддержки tool calling. Тесты: `tests/test_tool_runtime.py` (36).

## Архитектура: три слоя

| Слой | Модуль | Что делает |
|---|---|---|
| Router | `llm_router.ModelRouter` | маршрутизация, выбор бесплатного маршрута, **только запрашивает** tool calls (`Result.tool_calls`) |
| Provider Adapter | `ai_team/provider_platform.py` | единый контракт сообщений и нормализация ответов провайдера |
| Agent Tool Runtime | `ai_team/tool_runtime.py` + `ai_team/tool_sets.py` | валидация, права, исполнение, аудит, лимиты |

**Внутри Router нет выполнения ОС-команд.** Универсального `run_shell` нет:
команды выполняются только через allowlist-исполнитель в tool_sets
(фиксированные argv, cwd внутри выданного корня, таймаут, лимит вывода,
окружение без `*TOKEN*/*KEY*/*SECRET*`).

## Контракт сообщений и ответов

- `ProviderRequest.messages` — роли `system/developer/user/assistant/tool`;
  при пустом `messages` работает прежний режим prompt+system (текстовый режим
  не сломан).
- `ProviderRequest.tools` — JSON-Schema определения (`type: function`).
- `ProviderResponse.tool_calls` — одна внутренняя форма:
  `{id, name, arguments(dict), raw_arguments(str)}`; `ProviderResponse.raw`
  сохраняет оригинал сообщения провайдера (усечённый).
- Адаптер `openai-compatible` отправляет `tools`/`messages` и парсит
  `tool_calls`; пустой `content` допустим **только** при наличии tool calls.
- `ModelRouter.Result.tool_calls` переносит вызовы наружу; текстовый режим
  возвращает пустой кортеж.

## Капачности (capabilities) — только из разрешённых источников

Уровни поддержки различаются явно:

1. **API/протокол** — `supported_request_capabilities` адаптера
   (`openai-compatible` теперь включает `tools`);
2. **модель** — `ModelSpec.capabilities` из каталога провайдера
   (документация провайдера / owner-конфиг / compatible-API проверка);
3. **agent-local** — что доступно в tool_sets и разрешено ролью;
4. **role-allowed** — permission policy роли.

Никогда не выводится из имени модели или «похоже на JSON в тексте».
Если tool calling обязателен, а поддержки нет — `ToolCallingUnsupported`
или явный отказ рouting-а («нет разрешённых маршрутов с нужными
возможностями»). **Тихого fallback на текстовую модель нет** —
покрыто тестами.

## Agent Tool Runtime

- **Реестр**: `ToolRegistry` (имя, описание, JSON-Schema, tier, этап, handler,
  таймаут).
- **Права**: `PermissionPolicy` — уровни
  `READ_ONLY < SAFE_LOCAL_WRITE < CONTROLLED_GIT < EXTERNAL_MUTATION < HIGH_RISK`,
  множества этапов/инструментов роли, **grant-корни**: `CONTROLLED_GIT`
  работает только там, где корень явно выдан (в тестах — только этот репозиторий).
- **Валидация**: подмножество JSON Schema (type/required/additionalProperties/
  enum/length/limits/pattern) до вызова handler.
- **Исполнение**: handler в отдельном потоке с таймаутом; ошибки
  нормализуются в `error_kind`: `unknown_tool | invalid_args | forbidden |
  timeout | handler_error | cancelled | budget | deadline`.
- **Аудит**: JSONL (права 600) — вызов, роль, ok/error_kind, длительность,
  аргументы через `redact()` с усечением; **секретов в аудите нет**.
- **Лимиты цикла** (`run_tool_loop`): максимум итераций, максимум tool-вызовов,
  дедлайн, token-бюджет, кооперативная отмена, детект циклов (3 одинаковых
  вызова → стоп), персист каждой итерации через `history_sink`
  (restарт-восстановление читает durable-историю).

## Наборы инструментов (этапы A–G)

| Этап | Инструменты | Права |
|---|---|---|
| A | `repo_list_dir`, `repo_read_file` | READ_ONLY |
| B | `repo_search` | READ_ONLY |
| C | `git_status`, `git_diff` | READ_ONLY |
| D | `write_file` (create_only/overwrite, атомарно, без symlink-побегов) | SAFE_LOCAL_WRITE |
| E | `run_check` (health / pytest только allowlist-argv) | SAFE_LOCAL_WRITE |
| F | `git_create_branch`, `git_commit` (только указанные пути, без `add -A`), `git_push` (без force), `gh_pr_create` | CONTROLLED_GIT + grant корня |
| G | `task_create`, `task_status`, `task_attachments` | SAFE_LOCAL_WRITE / READ_ONLY |

Роли (policy_for_role): planner — A,B,C,G; analyst'ы — A,B,C; tester —
A,B,C,E,G (**без D**: независимый Tester MILESTONE 2.1 читает и запускает
только разрешённые проверки, файлы проекта не изменяет); reviewer —
A,B,C,E; coder — A–G, но F требует отдельного grant. **Coder сейчас работает через Codex CLI** — профиль не переписан,
набор F задан для будущего подключения.

## Вложения изображений (Vision 1.0)

`task_attachments` (READ_ONLY, этап G) возвращает метаданные вложений задачи:
id, MIME, размер, sha256, путь в приватном хранилище, `vision_notes` и — в
пределах бюджета вывода (2 МБ) — сами изображения как `data:` URI для
мультимодального диалога. Задача определяется аргументом `task_id` либо
`ToolContext.task_id` (CLI `ai-team tools --task-id <id>`). Инструмент не
пишет файлы и не читает ничего вне хранилища вложений текущего проекта.
Анализ изображений выполняется vision-моделью на этапе постановки задачи
(см. docs/TELEGRAM_CONTROLLER.md), поэтому planner видит готовый текст
анализа в запросе задачи.

## Readiness-сценарий и негативы (тесты)

Позитив (mock-провайдер, реальный `ModelRouter` + реестр):
задача → список схем инструментов → модель запрашивает вызов → валидация →
исполнение → структурированный результат в `tool`-сообщении → следующий шаг →
финальный текст; каждая итерация сохранена.

Негативы: неверные аргументы, запрещённый инструмент (не выполняется),
лимиты итераций/вызовов, таймаут, отмена, ошибка провайдера, цикл,
token-бюджет, отсутствие capabilities у маршрута (явный отказ),
побеги путей (`../`, `/etc`, `.git`), ветки с `;`/`-`, push без grant.
Все вызовы LLM и `gh` в тестах замоканы; **платных запросов нет**.

## Подключение к оркестратору

Команда `ai-team tools --task "…" [--role planner|general|coder|reviewer|tester]
[--max-iterations N] [--max-tool-calls N] [--deadline-seconds N]` запускает
tool-цикл роли: Router запрашивает (`_router_generate_ex`), runtime исполняет;
история каждой итерации пишется в
`XDG_STATE_HOME/ai-team/orchestrator/<digest>/runtime/tool-history.jsonl`,
аудит — в `tool-audit.jsonl` (права `600`). Grant `CONTROLLED_GIT`
выдаётся только если корень задачи совпадает с установкой AI TEAM.
Выход `0` — цикл дошёл до финального ответа, `1` — лимит/ошибка/отмена.

## Инструментальный контекст PLAN/RUN (AUTONOMY 2.0)

Тот же runtime автоматически включён внутри stages `plan` и `execute`
(общий хелпер `run_stage_tool_loop` в оркестраторе):

- **plan**: роль `planner` исследует репозиторий инструментами этапов A–C
  и G перед составлением плана. Флаг `--research {auto,tools,off}`
  (у `plan` и `run`, по умолчанию `auto`): `auto` — при capability `tools`
  на подтверждённом бесплатном маршруте, иначе честное предупреждение и
  старый текстовый режим (регрессия A5); `tools` — обязательные инструменты
  или явный отказ; `off` — только статический индекс.
- **execute**: перед Codex выполняется read-only преflight ролью `coder` с
  суженной permission-policy (тиры READ_ONLY/SAFE_LOCAL_WRITE, этапы
  A/B/C/E/G — без этапа D и без git-мутаций); выжимка фактов попадает в
  промпт Codex блоком «ПРЕДВАРИТЕЛЬНОЕ ИССЛЕДОВАНИЕ ИНСТРУМЕНТАМИ».
- **Персистентность**: каждая итерация пишется в тот же
  `runtime/tool-history.jsonl` с тегами `task_id`/`stage`, аудит — в
  `tool-audit.jsonl`; результаты доступны после рестарта (метаданные
  `plan_research` / `execution_research` в записи TaskStore, размер
  ограничен и валидируется).
- **Лимиты**: итерации/вызовы/дедлайн/токен-бюджет, детект циклов,
  кооперативная отмена — из существующего Tool Runtime, второго
  набора лимитов нет.
- **Отказы**: capability-проблема определяется ДО вызова Router
  (`ai_team/route_readiness.py`), модель без `tools` не «имитирует»
  tool-calls и текст не парсится как вызовы; ошибка провайдера внутри
  цикла проходит наружу оригинальным исключением (semantics
  router_paused/cooldown сохранены), без тихого текстового fallback.

## Ограничения

- Stage F включает push/PR, но всегда требует явного grant-корня и команды
  владельца; автослияние не входит в инструменты.
- Внешние мутации (EXTERNAL_MUTATION) и HIGH_RISK тиры пока не имеют
  зарегистрированных инструментов — это осознанно, не «скрыто отключены».
- Реальный прогон tool-цикла на живой модели — на стороне владельца
  (бесплатный маршрут с capability `tools`).
