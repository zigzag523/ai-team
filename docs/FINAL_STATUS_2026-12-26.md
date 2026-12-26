# AI Team — финальный статус и закрытие проекта (2026-12-26)

Проект закрыт как **v0.1.0**. `main` = `e4fb4c3c`, полный набор тестов: **1415 passed / 466 subtests, 0 failed**
(Python 3.13, offline). CI (Python 3.11/3.12/3.13) зелёный. Автономные cron-рутины (10 шт.) поставлены на паузу.

## Что сделано в финальном цикле (PR #206–#216)

| Тема | Issue | PR |
|---|---|---|
| RouteRequest: typed pause на повреждённый конфиг, not_sent release, терминальный uncertain-исход, редакция reasons | #198 #199 #184 #205 | #206 |
| FREE_FIRST: явное per-call согласие на платный маршрут в оркестраторе | #120 #173 | #207 |
| Флейки: остановимый heartbeat Telegram, инжектируемый sleep оркестратора | #124 #90 | #208 |
| Единый детектор секретов на всех путях редакции + edge-gaps secret_scan | #165 #164 | #209 |
| config_health: отсутствующая policy — ошибка, а не policy_ok | #172 | #210 |
| Cancel терминален: очищает pause_requested, resume/pipeline его не игнорируют | #160 #174 #175 #176 | #211 |
| Примитив reaping процессов (attribution-first, /proc identity) | #178 #177 | #212 |
| Три reaping в dispatcher (runner tree), supervisor (crash group), leases (identity release) | #159 #158 #179 #180 #181 | #213 |
| Reaper зависшего lease-holder + worktree-снапшот восстановления | #166 #182 #146 | #214 |
| RouteRequest: connection_state readiness и pre-dispatch revalidation | #134 #136 #137 | #215 |
| Финальные release notes / статус | — | #216 |

После каждого PR: полный прогон тестов локально на точном head и merge через ADR-0002-гейт (`merge_batch.sh`:
CI 3.11–3.13 и локальный full suite зелёные, squash + удаление ветки).

## Закрытие бэклога

- Все открытые PR (40 шт., устаревшие ветки 18–25 декабря) закрыты как неактуальные/не планируемые к v0.1.0.
- Все открытые issue (68 шт.) закрыты: 28 — `completed` с указанием PR, 40 — `not planned` (отложенные
  архитектурные/фичевые срезы, governance-хвост, ночные umbrella-задачи).

## Что осталось вне достижимости из этого окружения

- **AC-4 (#201):** второй GitHub identity — нет второго аккаунта/токена; независимый approve невозможен
  (владелец и все routine делят `zigzag523`).
- **AC-5 (#201):** Termux/VPS-конвергенция — нет устройства Termux и второго хоста; проверяемо только локально.
- Живые e2e (реальные ключи провайдеров, реальный Codex CLI, реальный Telegram) не запускались —
  офлайн-контур и synthetic-тесты.

## Как запускать

См. `README.md`: установка/запуск (Termux или любой Linux/Python 3.11+), `scripts/ai-team doctor`,
`scripts/ai-team acceptance` (офлайн, 16 проверок), `scripts/health_check.py`.
