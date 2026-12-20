# Сценарий приёмки: MILESTONE 2.1 «AUTONOMOUS QUALITY ENGINE»

Единый сценарий для владельца. Офлайн-часть выполняется в любом окружении
с этим репозиторием; live-часть — только на окружении с бесплатными
ключами. Стоимость: 0 — используются только free-маршруты allow-list,
платные вызовы и обход политики Router запрещены.

## 0. Подготовка (один раз)

```bash
git pull --ff-only
python -m pytest -q            # ожидаемо: все зелёные (на момент приёмки milestone:
                               # 615 passed, 105 subtests; счётчик растёт — см. CI)
python scripts/health_check.py # ожидаемо: [OK]
```

## 1. Офлайн-приёмка (16 проверок)

```bash
python .codex/tools/ai_team_orchestrator.py acceptance
```

Что проверяется (статусы PASS / FAIL / WARNING / NOT_CONFIGURED / NOT_TESTED):

1. Python ≥ 3.11; 2. Git; 3. Codex CLI; 4. целостность конфигурации
(AGENTS.md, .codex, политика Router без symlink); 5. Router — одобренные
free-маршруты по ролям; 6. Provider Platform; 7. готовность capability
`tools` и `vision`; 8. free-маршруты и наличие API-ключей **только факт**
(имена переменных, без значений; нет ключа = NOT_CONFIGURED, не успех);
9. Project Intelligence; 10. Project Memory; 11. TaskStore;
12. Tool Runtime; 13. реестр воркеров и путь восстановления; 14. Telegram
(конфиг и права, без вывода токена и без сети); 15. service/dispatcher +
Termux-окружение и автозапуск при наличии; 16. health_check.

Отчёт: `acceptance-report.json` + `acceptance-report.txt` в
`state/acceptance` (путь печатается). Exit code: 0 — нет FAIL.

## 2. Полный прогон (`--full`)

```bash
python .codex/tools/ai_team_orchestrator.py acceptance --full
```

Добавляет полный `python -m pytest -q`: exit code, длительность, счётчики
passed/failed/skipped/errors, список упавших тестов. Health check входит
в 16 базовых проверок.

## 3. Живые проверки (`--live`, явный opt-in)

```bash
python .codex/tools/ai_team_orchestrator.py acceptance --live
```

- Один минимальный tool-calling пинг по одобренному free-маршруту с
  capability `tools` (если такого маршрута нет — NOT_CONFIGURED, без
  сетевых вызовов).
- Один probe первой READY vision-модели из free allow-list (иначе — честный
  NOT_CONFIGURED/NOT_TESTED).
- Физическая перезагрузка Android **никогда** не заявляется проверенной
  из программ — всегда NOT_TESTED с пояснением.
- Платные маршруты, auto-fallback и повторы после оплаты не используются;
  таймауты ограничены; ключи в отчёт не попадают.

## 4. Диагностика для GPT-2 (`--zip`)

```bash
python .codex/tools/ai_team_orchestrator.py acceptance --zip
```

`acceptance-diagnostics.zip` содержит только: отчёт JSON, отчёт TXT и
`env-facts.json` (версии, платформа, факт наличия ключей по именам).
Проверяется состав архива, testzip и скан на секретоподобные строки
**до** сохранения; при находке архив не создаётся. В архив не попадают:
ключи/токены, логи, тексты задач, исходники, изображения.

## 5. Аудит открытых GitHub PR (Part D, выполнен)

Метод: для каждого открытого PR — `git diff origin/main...head` +
`git apply --reverse --check` на чистом worktree origin/main +
`git merge-base --is-ancestor` / `git cherry`.

| Результат | PR | Действие |
|---|---|---|
| Полностью в main (ancestor, пустой diff) | #2, #3, #20, #21, #22, #23, #24, #27 | закрыты с поясняющим комментарием |
| Уникальные/невоспроизводимые изменения | #4–#16, #18, #25, #26 (16 шт.) | оставлены открытыми; повторно не сливаются |

## 6. Честность статусов

В статусном отчёте используются строго 6 статусов: IMPLEMENTED, UNIT TESTED, CI VERIFIED,
INTEGRATION TESTED, DEVICE VERIFIED, PRODUCTION READY. (`PASS`, `FAIL`, `WARNING`,
`NOT_CONFIGURED`, `NOT_TESTED` выше — значения отдельных проверок `ai-team acceptance`,
а не статусы готовности проекта.)

- Локально: код и тесты соответствуют IMPLEMENTED и UNIT TESTED; CI VERIFIED ставится только по зелёному CI конкретного commit.
- INTEGRATION TESTED с живыми сервисами, DEVICE VERIFIED на устройстве (`DEVICE VERIFIED=нет` в песочнице) и PRODUCTION READY без реального прогона на Termux не заявляются.
- Live-проверки не выполнялись в песочнице разработки (нет ключей): мок-тесты и офлайн-проверки этот пробел не закрывают.
