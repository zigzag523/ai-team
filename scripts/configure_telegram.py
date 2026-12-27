#!/usr/bin/env python3
"""Create the optional Telegram controller config without echoing its token."""
from __future__ import annotations

import getpass
import json
import os
import re
import sys
import tempfile
from pathlib import Path

TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")


def destination() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / "telegram-controller.json"


USAGE = (
    "Использование: python scripts/configure_telegram.py\n"
    "Интерактивный мастер настройки пульта Telegram (токен вводится скрыто).\n"
    "Аргументы не поддерживаются; для справки запусти с --help."
)


def main() -> int:
    if any(arg in {"-h", "--help"} for arg in sys.argv[1:]):
        print(USAGE)
        return 0
    path = destination()
    print("Настройка отдельного Telegram-пульта AI TEAM")
    print(f"Файл настроек: {path}")

    # getpass may open /dev/tty directly, even when stdin is redirected to
    # /dev/null. In Termux this can unexpectedly block an automated test
    # while still displaying an interactive token prompt. Require an
    # interactive stdin before touching the terminal or reading any secrets.
    if not sys.stdin.isatty():
        print("Ввод завершён (закрыт stdin); настройка отменена.", file=sys.stderr)
        return 1

    try:
        token = getpass.getpass("Bot API token (ввод скрыт): ").strip()
        if not TOKEN_RE.fullmatch(token):
            print("Некорректный формат Bot API token.", file=sys.stderr)
            return 2
        raw_owner = input("Числовой Telegram ID владельца: ").strip()
        if not raw_owner.isdigit() or int(raw_owner) <= 0:
            print("Telegram ID должен быть положительным целым числом.", file=sys.stderr)
            return 2
        if path.exists() and input("Настройки уже существуют. Перезаписать? [y/N]: ").strip().lower() != "y":
            print("Отменено; существующий файл не изменён.")
            return 1
    except EOFError:
        print("Ввод завершён (закрыт stdin); настройка отменена.", file=sys.stderr)
        return 1

    payload = {"schema_version": 1, "bot_token": token, "owner_telegram_id": int(raw_owner)}
    for component in (path.parent, *path.parent.parents):
        if component.exists() and component.is_symlink():
            print("Отказ: путь содержит символьную ссылку.", file=sys.stderr)
            return 2
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        print("Отказ: целевой файл является символьной ссылкой.", file=sys.stderr)
        return 2
    os.chmod(path.parent, 0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".telegram-controller.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    print("Настройки сохранены с правами 600. Токен не выводился.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
