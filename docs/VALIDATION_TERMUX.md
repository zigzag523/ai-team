# Локальная проверка AI Team в Termux

Команда для текущего Debian/Termux-клона:

    cd ~/AI-TEAM-VALIDATION/ai-team
    git fetch origin
    git switch tools/termux-project-validator 2>/dev/null || git switch --track -c tools/termux-project-validator origin/tools/termux-project-validator
    python scripts/validate_project.py

После принятия PR валидатор можно будет запускать из main обычной последней строкой.

## Что входит в обычный запуск

1. Забирает свежие refs GitHub, не переключая текущую ветку и не меняя файлы checkout.
2. Создаёт временные detached worktree для актуального main и всех открытых PR репозитория, включая draft PR.
3. На main выполняет полный pytest.
4. Для каждого PR вычисляет результат слияния PR с его целевой веткой во временный локальный synthetic commit (без обновления веток) и запускает проверки именно на объединённом коде. Дополнительно выполняет git diff --check, offline health check, Python compileall, сбор всех тестов pytest, shell-синтаксис и безопасные CLI-команды --help.
5. Для каждой PR-ветки запускает тесты, связанные с изменёнными файлами. Если меняется production Python-файл и валидатор не может найти соответствующие тесты, он запускает полный набор pytest для этой PR. Изменения только документации не запускают unrelated tests.

## Усиленные режимы

Полный pytest на каждой открытой PR-ветке:

    python scripts/validate_project.py --full

Дополнительно проверить remote-ветки, у которых нет открытого PR:

    python scripts/validate_project.py --include-unlinked-branches

Проверить один PR (базовый main всё равно прогоняется полностью):

    python scripts/validate_project.py --pr 49

## Требования и ограничения

- Python 3.11+, Git, GitHub CLI (gh) с действующей авторизацией к zigzag523/ai-team.
- Зависимость тестов — pytest из requirements-dev.txt. Если pytest не установлен, установи зависимости один раз: python -m pip install -r requirements-dev.txt.
- Рабочее дерево исходного checkout должно быть чистым. Валидатор откажется работать поверх локальных изменений.
- Временные worktree автоматически удаляются. Исходная ветка не переключается самим валидатором, рабочее дерево не меняется, synthetic merge commit не получает branch ref и не отправляется в GitHub.
- JSON-отчёт сохраняется с правами 0600 вне репозитория: XDG_STATE_HOME/ai-team/validation-reports/ или ~/.local/state/ai-team/validation-reports/.
- Сам валидатор не вызывает LLM или provider API; тестовые процессы не наследуют API-ключи/GitHub-токены и получают временные HOME/XDG-каталоги. Сетевой доступ ОС при этом не блокируется.
- Это не ОС-песочница: код тестов исполняется с правами текущего пользователя и потенциально может обращаться к сети/файлам вне worktree. Запускай только ветки, которым доверяешь; не запускай PR от неизвестных авторов.
- Успешный локальный прогон не заменяет обязательный GitHub Actions или независимое review.
