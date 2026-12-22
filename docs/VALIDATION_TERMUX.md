# Локальная проверка AI Team в обычном Termux

Валидатор запускается непосредственно в Termux на Android. Debian/proot не нужен.

## Однократная подготовка

Установи системные инструменты Termux:

    pkg update
    pkg upgrade
    pkg install git python python-pip gh

Перейди в существующий клон проекта:

    cd ~/ai-team

Если репозиторий ещё не клонирован, сначала авторизуйся через `gh auth login`, затем выполни:

    gh repo clone zigzag523/ai-team ~/ai-team
    cd ~/ai-team

Создай отдельное виртуальное окружение и установи тестовую зависимость:

    python -m venv ~/.venvs/ai-team-validation
    . ~/.venvs/ai-team-validation/bin/activate
    python -m pip install 'pytest>=8.2,<10'

Для самого валидатора нужен только pytest. Ruff и Rust toolchain ему не требуются; не устанавливай весь набор линтеров проекта ради проверки.

Авторизуй GitHub CLI один раз (если ещё не делал):

    gh auth login
    gh auth status

Не вставляй GitHub-токен в команды, файлы проекта или переписку.

## Первый запуск из PR #52

Рабочий клон должен быть чистым: валидатор намеренно откажется запускаться при незакоммиченных изменениях.

    cd ~/ai-team
    git fetch origin
    git switch --detach origin/tools/termux-project-validator
    source ~/.venvs/ai-team-validation/bin/activate
    python -m pytest tests/test_validate_project.py -q

Сначала запускается короткий набор тестов самого валидатора. Когда он пройдёт, полный ручной прогон запускается командой:

    python scripts/validate_project.py

После принятия PR #52 и обновления локального `main` валидатор можно будет запускать из `main`, без переключения на feature-ветку.

## Что делает обычный запуск

1. Получает свежие remote refs и список всех открытых PR, включая draft.
2. Создаёт временные detached worktree для актуального `main` и открытых PR, не переключая исходную ветку.
3. На `main` выполняет полный pytest.
4. Для каждого PR локально строит синтетический merge с его target branch и проверяет именно объединённый результат. Конфликт отмечается отдельно.
5. Выполняет `git diff --check`, offline health check, Python compileall, сбор тестов pytest, shell syntax и безопасные CLI-команды `--help`.
6. Для PR запускает тесты, относящиеся к изменённым файлам. Если production Python-файл не сопоставлен с тестами, запускается полный pytest для этой PR. Документационные изменения не запускают несвязанные тесты.

## Режимы

Полный pytest на каждой открытой PR-ветке:

    python scripts/validate_project.py --full

Дополнительно проверить remote-ветки без открытого PR:

    python scripts/validate_project.py --include-unlinked-branches

Проверить один открытый PR (полная базовая проверка `main` всё равно выполняется):

    python scripts/validate_project.py --pr 49

## Требования и ограничения

- Python 3.11+, Git 2.38+, GitHub CLI (`gh`) с авторизацией к `zigzag523/ai-team`, pytest (`python -m pip install 'pytest>=8.2,<10'`). Ruff и Rust toolchain не требуются.
- Git 2.38+ нужен для `git merge-tree --write-tree`; версия проверяется до начала длительного прогона.
- Исходный checkout должен быть чистым. Валидатор не коммитит, не пушит, не меняет PR и не выполняет merge.
- Временные worktree удаляются после проверки; исходная ветка не переключается самим валидатором.
- JSON-отчёт сохраняется вне репозитория с правами 0600 в `$HOME/.local/state/ai-team/validation-reports/` (или в `$XDG_STATE_HOME`, если он задан).
- Секреты GitHub и провайдеров не передаются тестовым процессам. Это не ОС-песочница: тесты выполняются с правами текущего пользователя и сохраняют потенциальный доступ к сети и файлам вне worktree. Запускай только ветки, которым доверяешь.
- На Android полный прогон всех открытых PR может быть долгим и требовательным к свободному месту, поскольку каждый PR проверяется во временном worktree.
- Локальный успешный прогон не заменяет обязательные GitHub Actions или независимое review.
