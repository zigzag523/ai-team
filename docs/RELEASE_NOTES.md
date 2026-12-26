# Release 0.1.0 — самостоятельная сборка

## Финализация 2026-12-26 (v0.1.0 close-out)

- RouteRequest hardening: typed `CONFIG_INVALID` pause вместо исключений на повреждённом конфиге, освобождение резерва только с `not_sent=True`, терминальный исход при неопределённом ответе транспорта (без fallback), редакция публичных reasons, проверка `connection_state` и повторная валидация маршрута перед dispatch.
- FREE_FIRST: оркестратор больше не выводит платное согласие из членства в роли; `allow_paid` — только явный per-call параметр (по умолчанию `False`).
- Безопасность: единый детектор `secret_scan.contains_secret_like_text` подключён к `runtime_monitor.redact`, `project_memory`, `task_store`, `acceptance`, `router_patch`; закрыты edge-gaps (длинные секреты, контейнеры под ключом, границы ключей).
- Восстановление: примитив `ai_team/process_reaper.py` (attribution-first reaping по `/proc`), reaping дерева запуска в dispatcher, reaping группы при крахе supervisor, identity-checked освобождение lease, reaper зависшего lease-holder, worktree-снапшот для изолированных задач.
- Task control: отмена терминальна (очищает `pause_requested`), resume/pipeline отменённую задачу не продолжают.
- config_health: отсутствующая policy — ошибка (`policy_ok=False`, `verdict=errors`).
- Стабильность тестов: остановимый heartbeat-поток Telegram, инжектируемый sleep оркестратора (устранены флейки #90/#124).
- Полный набор: **1415 passed / 466 subtests** (Python 3.13, offline). Все открытые PR/issue закрыты, автономные рутины остановлены.

## Базовая сборка

- Сведены совместимые части оркестратора V4, Router, управления агентами и Router patch.
- Runtime-конфигурация и state перенесены в отдельное пространство `ai-team`; старые каталоги автоматически не читаются.
- Исправлена загрузка Router: целевой Git-проект больше не может подменить модуль `llm_router.py` одноимённым файлом.
- Добавлены отдельные CLI entrypoints, инструкции Termux, health-check, конфигуратор Telegram с скрытым вводом токена и GitHub Actions.
- Удалены архивные инструкции установки, жёстко связанные с конкретной рабочей папкой.
- Добавлена команда `ai-sync`: строгая проверка корня и remote репозитория, запрет секретов/runtime-файлов, явный список путей и подтверждение перед отправкой.
- API-ключи ограничены переменными окружения; добавлено прямое безопасное получение списков моделей через GET API, без импорта внешнего `api_manager.py`.
