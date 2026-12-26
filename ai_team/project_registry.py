#!/usr/bin/env python3
"""Durable registry of connected projects (Telegram «📁 Репозитории»).

Stores per project: id, remote, owner/repo, local path, chosen/default
branch, last sync, status, checkout state and which project is active.
NO tokens or credentials are ever written here — authentication stays in
gh/git. Writes are atomic (temp + fsync + rename), the directory is mode
700 and the file mode 600, symlinks are rejected and corrupt files fail
closed with a clear error instead of being silently recreated.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_RECORDS = 100
MAX_FILE_BYTES = 512 * 1024
# Telegram callback_data is capped at 64 bytes; prefixes like
# "repos:select:" (13) must leave room for the id.
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
REMOTE_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)
STATUS_VALUES = frozenset({"connected", "error", "disconnected"})


class ProjectRegistryError(RuntimeError):
    """Корректность реестра проектов не может быть доказана."""


def _config_base() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()


def registry_path() -> Path:
    return _config_base() / "ai-team" / "projects.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and path.is_symlink():
        raise ProjectRegistryError("Каталог реестра проектов является ссылкой.")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        os.chmod(path, 0o700)
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise ProjectRegistryError("Небезопасные права каталога реестра проектов.")


def load() -> dict[str, Any]:
    """Возвращает пустой реестр, если файла ещё нет; иначе — проверенный."""
    path = registry_path()
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "active_id": None, "projects": []}
    if path.is_symlink():
        raise ProjectRegistryError("Файл реестра проектов является ссылкой.")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ProjectRegistryError("Файл реестра проектов подозрительно большой.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProjectRegistryError("Файл реестра проектов повреждён.") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ProjectRegistryError("Неизвестная схема реестра проектов.")
    projects = data.get("projects")
    if not isinstance(projects, list) or len(projects) > MAX_RECORDS:
        raise ProjectRegistryError("Некорректный список проектов в реестре.")
    validated = [_validate_record(item) for item in projects]
    active_id = data.get("active_id")
    if active_id is not None:
        if not isinstance(active_id, str) or not any(
            item["id"] == active_id and item["status"] != "disconnected"
            for item in validated
        ):
            raise ProjectRegistryError("Активный проект в реестре недействителен.")
    ids = [item["id"] for item in validated]
    if len(set(ids)) != len(ids):
        raise ProjectRegistryError("Дубликаты id проектов в реестре.")
    return {"schema_version": SCHEMA_VERSION, "active_id": active_id, "projects": validated}


def _validate_record(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ProjectRegistryError("Некорректная запись проекта.")
    project_id = item.get("id")
    remote = item.get("remote")
    local_path = item.get("local_path")
    status = item.get("status", "connected")
    if (not isinstance(project_id, str) or not ID_RE.fullmatch(project_id)
            or not isinstance(remote, str) or not REMOTE_RE.fullmatch(remote)
            or not isinstance(local_path, str) or not os.path.isabs(local_path)
            or status not in STATUS_VALUES):
        raise ProjectRegistryError("Запись проекта не прошла проверку структуры.")
    record = {
        "id": project_id,
        "name": str(item.get("name") or project_id)[:100],
        "remote": remote,
        "host": "github",
        "owner": str(item.get("owner") or REMOTE_RE.fullmatch(remote).group(1)),
        "repo": str(item.get("repo") or REMOTE_RE.fullmatch(remote).group(2)),
        "local_path": local_path,
        "branch": _opt_str(item.get("branch"), 255),
        "default_branch": _opt_str(item.get("default_branch"), 255),
        "last_sync_at": _opt_str(item.get("last_sync_at"), 40),
        "status": status,
        "checkout_state": _opt_str(item.get("checkout_state"), 2000),
        "created_at": _opt_str(item.get("created_at"), 40) or _now(),
        "updated_at": _opt_str(item.get("updated_at"), 40) or _now(),
    }
    return record


def _opt_str(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProjectRegistryError("Некорректное строковое поле проекта.")
    return value[:limit]


def save(data: dict[str, Any]) -> None:
    projects = data.get("projects")
    if (not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION
            or not isinstance(projects, list) or len(projects) > MAX_RECORDS):
        raise ProjectRegistryError("Отказ записи некорректного реестра проектов.")
    validated = [_validate_record(item) for item in projects]
    active_id = data.get("active_id")
    if active_id is not None and not any(item["id"] == active_id for item in validated):
        raise ProjectRegistryError("Активный проект отсутствует в реестре.")
    payload = {"schema_version": SCHEMA_VERSION, "active_id": active_id, "projects": validated}
    path = registry_path()
    _ensure_secure_dir(path.parent)
    fd, temp_name = _mkstemp(path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _mkstemp(directory: Path) -> tuple[int, str]:
    import tempfile
    return tempfile.mkstemp(prefix=".projects-", dir=str(directory))


def slug_for(remote: str) -> str:
    match = REMOTE_RE.fullmatch(remote.strip())
    if not match:
        raise ProjectRegistryError(
            "Ожидается GitHub-адрес вида owner/repo, https://github.com/owner/repo "
            "или git@github.com:owner/repo."
        )
    base = f"{match.group(1)}--{match.group(2)}".lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", base).strip("-")[:42]
    if not ID_RE.fullmatch(slug):
        slug = f"project-{secrets.token_hex(4)}"
    return slug


def add_project(remote: str, local_path: str | Path, *, branch: str | None = None,
                default_branch: str | None = None, status: str = "connected",
                name: str | None = None) -> dict[str, Any]:
    remote = remote.strip()
    match = REMOTE_RE.fullmatch(remote)
    if not match:
        raise ProjectRegistryError(
            "Ожидается GitHub-адрес вида owner/repo, https://github.com/owner/repo "
            "или git@github.com:owner/repo."
        )
    normalized = f"https://github.com/{match.group(1)}/{match.group(2)}.git"
    local = Path(local_path).expanduser().resolve()
    if not local.is_absolute():
        raise ProjectRegistryError("Путь проекта должен быть абсолютным.")

    def mutate(data: dict[str, Any]) -> dict[str, Any]:
        for item in data["projects"]:
            if item["remote"] == normalized or item["local_path"] == str(local):
                raise ProjectRegistryError("Этот репозиторий уже подключён.")
        if len(data["projects"]) >= MAX_RECORDS:
            raise ProjectRegistryError("Достигнут предел подключённых проектов.")
        project_id = slug_for(normalized)
        while any(item["id"] == project_id for item in data["projects"]):
            project_id = f"{project_id[:50]}-{secrets.token_hex(2)}"
        record = {
            "id": project_id,
            "name": (name or f"{match.group(1)}/{match.group(2)}")[:100],
            "remote": normalized,
            "host": "github",
            "owner": match.group(1),
            "repo": match.group(2),
            "local_path": str(local),
            "branch": branch,
            "default_branch": default_branch,
            "last_sync_at": None,
            "status": status,
            "checkout_state": None,
            "created_at": _now(),
            "updated_at": _now(),
        }
        record = _validate_record(record)
        data["projects"].append(record)
        if data.get("active_id") is None:
            data["active_id"] = project_id
        return record

    return _mutate(mutate)


def list_projects() -> list[dict[str, Any]]:
    return [dict(item) for item in load()["projects"]]


def get_project(project_id: str) -> dict[str, Any]:
    for item in load()["projects"]:
        if item["id"] == project_id:
            return dict(item)
    raise ProjectRegistryError("Проект не найден в реестре.")


def active_project() -> dict[str, Any] | None:
    data = load()
    if data.get("active_id") is None:
        return None
    for item in data["projects"]:
        if item["id"] == data["active_id"]:
            return dict(item)
    return None


@contextlib.contextmanager
def _registry_lock() -> Iterator[None]:
    """Serialise read-modify-write cycles against other processes/threads.

    flock is tied to the open file description, so separate os.open() calls
    (including in forked children) contend. The lock file is empty and is
    never replaced, so it cannot race with the atomic replace of the data.
    """
    path = registry_path()
    _ensure_secure_dir(path.parent)
    lock_path = path.parent / "projects.json.lock"
    if lock_path.is_symlink():
        raise ProjectRegistryError("Файл блокировки реестра проектов является ссылкой.")
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _mutate(mutator: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Reload, apply the mutation and persist it while holding the lock."""
    with _registry_lock():
        data = load()
        result = mutator(data)
        save(data)
        return result


def set_active(project_id: str) -> dict[str, Any]:
    def mutate(data: dict[str, Any]) -> dict[str, Any]:
        target = next((item for item in data["projects"] if item["id"] == project_id), None)
        if target is None:
            raise ProjectRegistryError("Проект не найден в реестре.")
        if target["status"] == "disconnected":
            raise ProjectRegistryError("Проект отключён; подключи его заново.")
        target["updated_at"] = _now()
        data["active_id"] = project_id
        idx = next(i for i, item in enumerate(data["projects"]) if item["id"] == project_id)
        data["projects"][idx] = _validate_record(target)
        return dict(data["projects"][idx])

    return _mutate(mutate)


def update_project(project_id: str, **fields: Any) -> dict[str, Any]:
    allowed = {"branch", "default_branch", "last_sync_at", "status", "checkout_state",
               "name", "local_path"}
    if set(fields) - allowed:
        raise ProjectRegistryError("Недопустимое поле проекта.")

    def mutate(data: dict[str, Any]) -> dict[str, Any]:
        target = next((item for item in data["projects"] if item["id"] == project_id), None)
        if target is None:
            raise ProjectRegistryError("Проект не найден в реестре.")
        for key, value in fields.items():
            if key == "status" and value not in STATUS_VALUES:
                raise ProjectRegistryError("Недопустимый статус проекта.")
            target[key] = value
        target["updated_at"] = _now()
        idx = next(i for i, item in enumerate(data["projects"]) if item["id"] == project_id)
        data["projects"][idx] = _validate_record(target)
        return dict(data["projects"][idx])

    return _mutate(mutate)


def disconnect(project_id: str) -> dict[str, Any]:
    """Помечает проект отключённым; локальные файлы не удаляются."""
    def mutate(data: dict[str, Any]) -> dict[str, Any]:
        target = next((item for item in data["projects"] if item["id"] == project_id), None)
        if target is None:
            raise ProjectRegistryError("Проект не найден в реестре.")
        target["status"] = "disconnected"
        target["updated_at"] = _now()
        if data.get("active_id") == project_id:
            data["active_id"] = None
        idx = next(i for i, item in enumerate(data["projects"]) if item["id"] == project_id)
        data["projects"][idx] = _validate_record(target)
        return dict(data["projects"][idx])

    return _mutate(mutate)
