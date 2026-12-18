"""Transactional, project-scoped persistence for AI Team tasks."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1
MAX_TASK_CHARS = 50_000
MAX_TASK_FILE_BYTES = 2 * 1024 * 1024
MAX_HISTORY_EVENTS = 100
TASK_ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")
TASK_STATUSES = frozenset({
    "created", "planning", "planned", "executing", "executed", "reviewing",
    "reviewed", "changes_required", "review_incomplete", "execution_failed",
    "review_failed", "plan_failed", "quota_paused", "router_paused",
    "interrupted", "patch_ready", "cancelled",
})
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"(?i)\b(?:[A-Z0-9_-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|SECRET|PASSWORD|PRIVATE[_-]?KEY|COOKIE)[A-Z0-9_-]*)\s*[:=]\s*['\"]?[^\s'\"]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


class TaskStoreError(RuntimeError):
    """Base error for invalid or unavailable task state."""


class TaskConflictError(TaskStoreError):
    """The task was updated by another process after it was loaded."""


class TaskCorruptError(TaskStoreError):
    """The persisted record failed schema or identity validation."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _state_directory(root: Path) -> Path:
    project = root.expanduser().resolve()
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    team = base / "ai-team"
    orchestrator = team / "orchestrator"
    digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:20]
    directory = orchestrator / digest
    for path in (team, orchestrator, directory):
        if path.is_symlink():
            raise TaskStoreError("Каталог состояния задач не должен быть symlink.")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
    return directory


def _secret_like(value: str) -> bool:
    return any(pattern.search(value) for pattern in _SECRET_PATTERNS)


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and TASK_ID_PATTERN.fullmatch(value) is not None


class TaskStore:
    """Single source of truth shared by the CLI orchestrator and Telegram."""

    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        if not self.root.is_dir():
            raise TaskStoreError("Корень проекта для хранилища задач недоступен.")
        self.directory = _state_directory(self.root)
        self.last_list_errors: list[tuple[str, str]] = []

    def task_path(self, task_id: str) -> Path:
        if not _valid_id(task_id):
            raise TaskStoreError("Некорректный ID задачи.")
        return self.directory / f"{task_id}.json"

    def _validate(self, value: Any, expected_id: str | None = None) -> dict[str, Any]:
        if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
            raise TaskCorruptError("Неизвестная схема файла задачи; файл не изменён.")
        task_id = value.get("id")
        if not _valid_id(task_id) or (expected_id is not None and task_id != expected_id):
            raise TaskCorruptError("ID задачи не совпадает с именем файла.")
        title, request, status = value.get("title"), value.get("request"), value.get("status")
        if not isinstance(title, str) or not 1 <= len(title) <= 200:
            raise TaskCorruptError("В записи задачи некорректное название.")
        if not isinstance(request, str) or not request.strip() or len(request) > MAX_TASK_CHARS:
            raise TaskCorruptError("В записи задачи некорректный текст запроса.")
        if not isinstance(status, str) or status not in TASK_STATUSES:
            raise TaskCorruptError("В записи задачи неизвестный статус.")
        revision = value.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise TaskCorruptError("В записи задачи некорректная ревизия.")
        recorded_root = value.get("project_root")
        if recorded_root is not None:
            if not isinstance(recorded_root, str):
                raise TaskCorruptError("В записи задачи некорректный корень проекта.")
            try:
                if Path(recorded_root).expanduser().resolve() != self.root:
                    raise TaskCorruptError("Задача принадлежит другому Git-проекту.")
            except (OSError, RuntimeError):
                raise TaskCorruptError("В записи задачи некорректный корень проекта.") from None
        router_error = value.get("router_error")
        if router_error is not None:
            required_router_error = {
                "schema_version", "type", "code", "status", "provider",
                "model", "retryable", "requires_user_action", "retry_after",
            }
            if (
                not isinstance(router_error, dict)
                or set(router_error) != required_router_error
                or type(router_error.get("schema_version")) is not int
                or router_error.get("schema_version") != 1
                or router_error.get("type") not in {"RouterAuthError", "RouterBillingError"}
                or router_error.get("code") not in {"auth_required", "billing_required"}
                or (
                    (router_error.get("type") == "RouterAuthError"
                     and (router_error.get("code") != "auth_required"
                          or router_error.get("status") not in {401, 403}))
                    or (router_error.get("type") == "RouterBillingError"
                        and (router_error.get("code") != "billing_required"
                             or router_error.get("status") != 402))
                )
                or type(router_error.get("retryable")) is not bool
                or router_error.get("retryable") is not False
                or type(router_error.get("requires_user_action")) is not bool
                or router_error.get("requires_user_action") is not True
                or router_error.get("retry_after") is not None
                or (
                    router_error.get("provider") is not None
                    and (not isinstance(router_error.get("provider"), str)
                         or not 1 <= len(router_error["provider"]) <= 40
                         or any(ord(char) < 32 for char in router_error["provider"]))
                )
                or (
                    router_error.get("model") is not None
                    and (not isinstance(router_error.get("model"), str)
                         or not 1 <= len(router_error["model"]) <= 120
                         or any(ord(char) < 32 for char in router_error["model"]))
                )
            ):
                raise TaskCorruptError("В записи задачи повреждена типизированная ошибка Router.")
        history = value.get("history", [])
        if not isinstance(history, list) or len(history) > MAX_HISTORY_EVENTS:
            raise TaskCorruptError("В записи задачи повреждена история переходов.")
        for event in history:
            if not isinstance(event, dict):
                raise TaskCorruptError("В записи задачи повреждена история переходов.")
            previous, following = event.get("from"), event.get("to")
            if (type(event.get("revision")) is not int or event["revision"] < 1
                    or not isinstance(following, str) or following not in TASK_STATUSES
                    or (previous is not None and (not isinstance(previous, str) or previous not in TASK_STATUSES))
                    or not isinstance(event.get("at"), str)):
                raise TaskCorruptError("В записи задачи повреждена история переходов.")
        result = dict(value)
        result["revision"] = revision
        result["history"] = list(history)
        return result

    def _read_path(self, path: Path, expected_id: str) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file():
            raise TaskStoreError("Задача не найдена или её файл недоступен.")
        try:
            if path.stat().st_size > MAX_TASK_FILE_BYTES:
                raise TaskStoreError("Файл задачи превышает допустимый размер.")
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raise TaskCorruptError("Файл задачи повреждён или недоступен.") from None
        return self._validate(value, expected_id)

    @contextmanager
    def _write_lock(self, task_id: str) -> Iterator[None]:
        path = self.directory / f".task-{task_id}.write.lock"
        if path.is_symlink():
            raise TaskStoreError("Файл блокировки записи задачи не должен быть symlink.")
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            raise TaskStoreError("Не удалось открыть блокировку записи задачи.") from None
        stream = os.fdopen(descriptor, "a+", encoding="utf-8")
        try:
            os.fchmod(stream.fileno(), 0o600)
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()

    def _atomic_save(self, path: Path, value: dict[str, Any]) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise TaskStoreError("Отказ от записи задачи через symlink.")
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.stem}.", dir=str(path.parent))
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # Some Android filesystems do not support directory fsync.
                pass
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def load(self, task_id: str) -> dict[str, Any]:
        return self._read_path(self.task_path(task_id), task_id)

    def save(self, item: dict[str, Any]) -> None:
        task_id = item.get("id") if isinstance(item, dict) else None
        if not _valid_id(task_id):
            raise TaskStoreError("Некорректный ID задачи.")
        path = self.task_path(task_id)
        validated_input = self._validate(item, task_id)
        expected = validated_input["revision"]
        with self._write_lock(task_id):
            existing = self._read_path(path, task_id) if path.exists() else None
            actual = existing["revision"] if existing else 0
            if actual != expected:
                raise TaskConflictError(
                    f"Задача {task_id} уже обновлена другим процессом "
                    f"(ожидалась ревизия {expected}, текущая {actual}). "
                    "Перечитай задачу и повтори действие после проверки."
                )
            payload = dict(validated_input)
            previous = existing.get("status") if existing else None
            current = payload.get("status")
            next_revision = actual + 1
            history = list(existing.get("history", [])) if existing else []
            if previous != current:
                history.append({
                    "revision": next_revision,
                    "from": previous,
                    "to": current,
                    "at": _now(),
                })
            payload["revision"] = next_revision
            payload["history"] = history[-MAX_HISTORY_EVENTS:]
            payload["updated_at"] = _now()
            normalized = self._validate(payload, task_id)
            self._atomic_save(path, normalized)
            item.clear()
            item.update(normalized)

    def create(
        self,
        title: str,
        request: str,
        baseline_paths: list[str],
        baseline_hashes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(title, str) or not isinstance(request, str):
            raise TaskStoreError("Название и текст задачи должны быть строками.")
        title, request = title.strip(), request.strip()
        if not title or len(title) > 200:
            raise TaskStoreError("Название должно содержать от 1 до 200 символов.")
        if not request or len(request) > MAX_TASK_CHARS:
            raise TaskStoreError(f"Задача должна содержать от 1 до {MAX_TASK_CHARS} символов.")
        if _secret_like(title + "\n" + request):
            raise TaskStoreError("В задаче обнаружен текст, похожий на секрет. Удали ключи/токены и повтори.")
        if not isinstance(baseline_paths, list) or any(
            not isinstance(path, str) or not path or len(path) > 500 for path in baseline_paths
        ):
            raise TaskStoreError("Некорректный список исходных изменений проекта.")
        if baseline_hashes is not None and not isinstance(baseline_hashes, dict):
            raise TaskStoreError("Некорректная карта исходных хешей проекта.")
        task_id = os.urandom(16).hex()[:10]
        stamp = _now()
        item: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION, "id": task_id, "title": title,
            "request": request, "status": "created", "created_at": stamp,
            "updated_at": stamp, "project_root": str(self.root), "project_name": self.root.name,
            "baseline_paths": list(baseline_paths), "baseline_hashes": dict(baseline_hashes or {}),
            "planner_advice": "", "plan": "", "execution_report": "", "review_report": "",
            "after_hashes": {}, "allowed_paths": [], "unexpected_paths": [], "error": "",
            "revision": 0, "history": [],
        }
        self.save(item)
        return item

    def list(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        errors: list[tuple[str, str]] = []
        for path in sorted(self.directory.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                items.append(self._read_path(path, path.stem))
            except TaskStoreError as exc:
                errors.append((path.name, str(exc)))
        self.last_list_errors = errors
        return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)
