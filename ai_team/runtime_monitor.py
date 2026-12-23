"""Durable cross-process events and heartbeat state for one AI Team project.

The event journal is append-only JSONL protected by flock. Runtime/control snapshots
are atomically replaced and shared by the CLI dispatcher and the Telegram process.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

EVENT_RETENTION = 20_000
EVENT_MAX_BYTES = 8 * 1024 * 1024
ACTIVE_STATUSES = frozenset({"planning", "executing", "reviewing"})
CANDIDATE_STATUSES = frozenset({
    "created", "planning", "executing", "reviewing", "planned", "executed",
    "reviewed", "interrupted", "quota_paused", "router_paused",
})
# Канонические паттерны (ai_team.secret_scan): единый источник вместо
# локальной копии, которая разошлась (здесь отсутствовали PEM/AKIA).
from ai_team.secret_scan import SECRET_PATTERNS as _SECRET_PATTERNS


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def redact(value: Any, key: str = "") -> Any:
    normalized_key = key.casefold().replace("-", "_")
    safe_measurement_keys = {
        "pid_start_token", "total_tokens", "tokens", "token_count", "token_usage",
    }
    secret_key = (
        normalized_key not in safe_measurement_keys
        and (
            normalized_key == "token"
            or normalized_key.endswith("_token")
            or any(
                marker in normalized_key
                for marker in (
                    "api_key", "secret", "password", "authorization",
                    "private_key", "cookie", "bot_token",
                )
            )
        )
    )
    if secret_key:
        return "[секрет скрыт]"
    if isinstance(value, dict):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value[:100]]
    if isinstance(value, str):
        result = value[:4000]
        for pattern in _SECRET_PATTERNS:
            result = pattern.sub("[секрет скрыт]", result)
        return result
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


def _ensure_directory(directory: Path) -> Path:
    path = directory.expanduser()
    if path.is_symlink():
        raise RuntimeError("Каталог системного состояния AI Team не должен быть symlink.")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path.resolve()


@contextmanager
def _file_lock(path: Path, *, shared: bool = False) -> Iterator[None]:
    if path.is_symlink():
        raise RuntimeError("Файл блокировки системного состояния не должен быть symlink.")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if path.is_symlink():
        raise RuntimeError("Файл системного состояния не должен быть symlink.")
    if not path.exists():
        return dict(default)
    if not path.is_file() or path.stat().st_size > 256 * 1024:
        raise RuntimeError("Файл системного состояния недоступен или слишком велик.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RuntimeError("Файл системного состояния повреждён.") from None
    if not isinstance(data, dict):
        raise RuntimeError("Некорректная схема системного состояния.")
    return data


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temporary)
    try:
        os.fchmod(fd, 0o600)
        payload = (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class EventStore:
    """Per-project durable event journal with monotonic cursors and bounded retention."""

    def __init__(self, directory: Path):
        self.directory = _ensure_directory(Path(directory))
        self.path = self.directory / "events.jsonl"
        self.lock_path = self.directory / "events.lock"

    def emit(
        self,
        event_type: str,
        *,
        task_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(event_type, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{1,63}", event_type):
            raise ValueError("Некорректный тип системного события.")
        with _file_lock(self.lock_path):
            if self.path.is_symlink():
                raise RuntimeError("Журнал событий не должен быть symlink.")
            last_id = 0
            if self.path.exists():
                if not self.path.is_file() or self.path.stat().st_size > EVENT_MAX_BYTES * 2:
                    raise RuntimeError("Журнал событий превышает безопасный размер.")
                with self.path.open("r", encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            last_id = max(last_id, int(json.loads(line).get("id", 0)))
                        except (ValueError, TypeError, json.JSONDecodeError):
                            continue
            event = {
                "id": last_id + 1,
                "type": event_type,
                "at": utc_now(),
                "task_id": task_id,
                "payload": redact(payload or {}),
            }
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                data = (json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
            if self.path.stat().st_size > EVENT_MAX_BYTES:
                self._compact_locked()
            return event

    def _compact_locked(self) -> None:
        lines = self.path.read_text(encoding="utf-8").splitlines()
        retained = lines[-EVENT_RETENTION:]
        fd, temporary = tempfile.mkstemp(prefix=".events.", suffix=".tmp", dir=self.directory)
        tmp = Path(temporary)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write("\n".join(retained) + ("\n" if retained else ""))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    def read_events(self, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        after_id = max(0, int(after_id))
        limit = max(1, min(int(limit), 1000))
        with _file_lock(self.lock_path, shared=True):
            if not self.path.exists():
                return []
            if self.path.is_symlink() or self.path.stat().st_size > EVENT_MAX_BYTES * 2:
                raise RuntimeError("Журнал событий недоступен или превышает безопасный размер.")
            result: list[dict[str, Any]] = []
            with self.path.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and isinstance(item.get("id"), int) and item["id"] > after_id:
                        result.append(item)
                        if len(result) >= limit:
                            break
            return result

    def tail(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with _file_lock(self.lock_path, shared=True):
            if not self.path.exists():
                return []
            if self.path.is_symlink() or self.path.stat().st_size > EVENT_MAX_BYTES * 2:
                raise RuntimeError("Журнал событий недоступен или превышает безопасный размер.")
            lines = self.path.read_text(encoding="utf-8").splitlines()[-limit:]
            result = []
            for line in lines:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    result.append(item)
            return result

    def load_cursor(self, name: str = "telegram-events") -> int:
        path = self.directory / f"{name}.cursor"
        lock = self.directory / f"{name}.cursor.lock"
        with _file_lock(lock, shared=True):
            data = _read_json(path, {"cursor": 0})
        cursor = data.get("cursor", 0)
        return max(0, cursor) if isinstance(cursor, int) and not isinstance(cursor, bool) else 0

    def save_cursor(self, cursor: int, name: str = "telegram-events") -> None:
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ValueError("Некорректный курсор системных событий.")
        path = self.directory / f"{name}.cursor"
        lock = self.directory / f"{name}.cursor.lock"
        with _file_lock(lock):
            _atomic_json(path, {"cursor": cursor, "updated_at": utc_now()})


class RuntimeMonitor:
    """Shared dispatcher control plane and heartbeat for Telegram/CLI processes."""

    DEFAULT_CONTROL = {
        "schema_version": 1,
        "enabled": True,
        "paused": False,
        "workers": 2,
        "notifications": True,
        "stop_requested": False,
    }

    def __init__(self, directory: Path):
        self.directory = _ensure_directory(Path(directory))
        # Keep runtime JSON outside TaskStore's top-level *.json task scan.
        self.runtime_directory = _ensure_directory(self.directory / "runtime")
        self.events = EventStore(self.runtime_directory)
        self.control_path = self.runtime_directory / "dispatcher-control.json"
        self.control_lock = self.runtime_directory / "dispatcher-control.lock"
        self.runtime_path = self.runtime_directory / "dispatcher-runtime.json"
        self.runtime_lock = self.runtime_directory / "dispatcher-runtime.lock"
        self.workers_path = self.runtime_directory / "workers.json"

    def read_control(self) -> dict[str, Any]:
        with _file_lock(self.control_lock, shared=True):
            data = _read_json(self.control_path, self.DEFAULT_CONTROL)
        if data.get("schema_version") != 1:
            raise RuntimeError("Неизвестная схема управления dispatcher.")
        result = dict(self.DEFAULT_CONTROL)
        result.update(data)
        for key in ("enabled", "paused", "notifications", "stop_requested"):
            if type(result.get(key)) is not bool:
                raise RuntimeError(f"Некорректный флаг dispatcher: {key}.")
        workers = result.get("workers")
        if isinstance(workers, bool) or not isinstance(workers, int) or not 1 <= workers <= 4:
            raise RuntimeError("Количество workers должно быть от 1 до 4.")
        return result

    def update_control(self, **changes: Any) -> dict[str, Any]:
        allowed = {"enabled", "paused", "workers", "notifications", "stop_requested"}
        if not changes or set(changes) - allowed:
            raise ValueError("Неизвестный параметр управления dispatcher.")
        with _file_lock(self.control_lock):
            current = _read_json(self.control_path, self.DEFAULT_CONTROL)
            if current.get("schema_version") != 1:
                raise RuntimeError("Неизвестная схема управления dispatcher.")
            value = dict(self.DEFAULT_CONTROL)
            value.update(current)
            for key, item in changes.items():
                if key in {"enabled", "paused", "notifications", "stop_requested"} and type(item) is not bool:
                    raise ValueError(f"{key} должен быть bool.")
                if key == "workers" and (
                    isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 4
                ):
                    raise ValueError("Количество workers должно быть от 1 до 4.")
                value[key] = item
            value["updated_at"] = utc_now()
            _atomic_json(self.control_path, value)
            return value

    def read_runtime(self) -> dict[str, Any]:
        with _file_lock(self.runtime_lock, shared=True):
            return _read_json(self.runtime_path, {"state": "never_started"})

    def update_runtime(self, **fields: Any) -> dict[str, Any]:
        with _file_lock(self.runtime_lock):
            value = _read_json(self.runtime_path, {})
            value.update(redact(fields))
            value["schema_version"] = 1
            value["heartbeat_at"] = utc_now()
            _atomic_json(self.runtime_path, value)
            return value

    # ── Worker registry (AUTONOMY 2.0 / O6) ──────────────────────────
    WORKER_KINDS = frozenset({"cli", "dispatcher"})

    @staticmethod
    def _worker_key(kind: str, task_id: str | None) -> str:
        return f"{kind}:{task_id or '-'}"

    def upsert_worker(self, record: dict[str, Any]) -> dict[str, Any]:
        """Register/refresh one worker slot (B1 lifecycle record).

        Raises on malformed records — callers that only observe must catch.
        The pid + start_token pair is the anti-reuse identity: liveness is
        always re-checked against the real process at read time.
        """
        if not isinstance(record, dict):
            raise ValueError("Worker record must be a dict.")
        kind = record.get("kind")
        if kind not in self.WORKER_KINDS:
            raise ValueError("Unknown worker kind.")
        task_id = record.get("task_id")
        if task_id is not None and (
            not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{10}", task_id)
        ):
            raise ValueError("Invalid worker task_id.")
        pid = record.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError("Invalid worker pid.")
        start_token = record.get("start_token")
        if start_token is not None and not isinstance(start_token, str):
            raise ValueError("Invalid worker start_token.")
        stage = str(record.get("stage") or "")[:40]
        for stamp_key in ("heartbeat_at", "started_at"):
            value = record.get(stamp_key)
            if not isinstance(value, str) or not value:
                raise ValueError(f"Invalid worker {stamp_key}.")
        clean = {
            "kind": kind,
            "task_id": task_id,
            "pid": pid,
            "start_token": start_token,
            "heartbeat_at": record["heartbeat_at"],
            "started_at": record["started_at"],
            "stage": stage,
            "lock_held": bool(record.get("lock_held", False)),
        }
        key = self._worker_key(kind, task_id)
        with _file_lock(self.runtime_lock):
            data = _read_json(self.workers_path, {"schema_version": 1, "workers": {}})
            if data.get("schema_version") != 1 or not isinstance(data.get("workers"), dict):
                raise RuntimeError("Файл реестра workers повреждён.")
            existing = data["workers"].get(key)
            if (
                isinstance(existing, dict)
                and existing.get("pid") == pid
                and existing.get("start_token") == start_token
                and isinstance(existing.get("started_at"), str)
            ):
                # Same live process keeps its original start time.
                clean["started_at"] = existing["started_at"]
            data["workers"][key] = clean
            _atomic_json(self.workers_path, data)
            return dict(clean)

    def drop_worker(self, kind: str, task_id: str | None) -> None:
        if kind not in self.WORKER_KINDS:
            raise ValueError("Unknown worker kind.")
        key = self._worker_key(kind, task_id)
        with _file_lock(self.runtime_lock):
            data = _read_json(self.workers_path, {"schema_version": 1, "workers": {}})
            if not isinstance(data.get("workers"), dict) or key not in data["workers"]:
                return
            data["workers"].pop(key, None)
            _atomic_json(self.workers_path, data)

    def read_workers(self) -> list[dict[str, Any]]:
        """Worker records annotated with LIVE process/lock truth (B1/B2)."""
        try:
            with _file_lock(self.runtime_lock, shared=True):
                data = _read_json(self.workers_path,
                                  {"schema_version": 1, "workers": {}})
        except RuntimeError:
            return []  # corrupt registry must not break the dashboard
        workers = data.get("workers")
        if not isinstance(workers, dict):
            return []
        result: list[dict[str, Any]] = []
        for key in sorted(workers):
            record = workers[key]
            if not isinstance(record, dict):
                continue
            item = dict(record)
            pid = item.get("pid")
            start_token = item.get("start_token")
            alive = _pid_alive(pid, start_token)
            item["alive"] = alive
            item["heartbeat_age_seconds"] = _age_seconds(item.get("heartbeat_at"))
            item["duration_seconds"] = _age_seconds(item.get("started_at"))
            task_id = item.get("task_id")
            item["lock_held"] = bool(
                _task_lock_held(self.directory, task_id)
                if isinstance(task_id, str) else False
            )
            age = item.get("heartbeat_age_seconds")
            if not alive:
                item["status"] = "dead"
            elif age is None:
                item["status"] = "unknown"
            elif age > 600:
                item["status"] = "stale_heartbeat"
            elif age > 120:
                item["status"] = "slow"
            else:
                item["status"] = "working"
            item["key"] = key
            result.append(item)
        return result

    def note_dispatcher_stall(self, *, stale_after_seconds: int = 60,
                              reemit_seconds: int = 3600) -> bool:
        """Emit `dispatcher.stalled` at most once per reemit window (B5).

        A stall = the runtime claims the dispatcher is up (running/paused/
        starting) while the real process is dead or its heartbeat is stale.
        Deliberate stops/disabled states never count. Deduplication uses the
        durable event journal (once per window), never a runtime rewrite —
        rewriting the heartbeat would erase the stall evidence itself.
        """
        runtime = self.read_runtime()
        state = str(runtime.get("state") or "")
        if state not in {"running", "paused", "starting"}:
            return False
        alive = _pid_alive(runtime.get("pid"), runtime.get("pid_start_token"))
        age = _age_seconds(runtime.get("heartbeat_at"))
        stale = not alive or age is None or age > stale_after_seconds
        if not stale:
            return False
        try:
            recent = self.events.tail(50)
        except (OSError, RuntimeError, ValueError):
            recent = []
        for event in reversed(recent):
            if event.get("type") == "dispatcher.stalled":
                if (_age_seconds(event.get("at")) or 0.0) < reemit_seconds:
                    return False
                break
        try:
            self.events.emit("dispatcher.stalled", payload={
                "heartbeat_age_seconds": int(age) if age is not None else None,
                "pid": runtime.get("pid"),
                "process_alive": bool(alive),
                "state": state,
            })
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def snapshot(self, tasks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        runtime = self.read_runtime()
        control = self.read_control()
        state = str(runtime.get("state") or "never_started")
        pid = runtime.get("pid")
        alive = _pid_alive(pid, runtime.get("pid_start_token"))
        age = _age_seconds(runtime.get("heartbeat_at"))
        if state in {"running", "paused", "disabled", "stopping", "starting"}:
            if not alive:
                state = "stopped"
            elif age is None or age > 60:
                state = "stale"
        task_items = tasks or []
        active = [item for item in task_items if item.get("status") in ACTIVE_STATUSES]
        candidates = [
            item for item in task_items
            if item.get("auto_pipeline") is True
            and item.get("auto_pipeline_complete") is not True
            and item.get("isolate") is True
            and item.get("status") in CANDIDATE_STATUSES
        ]
        dispatcher_ids = {
            value for value in runtime.get("active_task_ids", [])
            if isinstance(value, str)
        }
        observed_by_id = {
            str(item.get("id")): item for item in [*active, *candidates]
            if isinstance(item.get("id"), str)
        }
        external_active_ids = {
            task_id for task_id, item in observed_by_id.items()
            if task_id not in dispatcher_ids
            and _task_lock_held(self.directory, task_id)
        }
        dispatcher_workers = int(runtime.get("worker_count", 0) or 0) if alive else 0
        external_workers = len(external_active_ids)
        queued_count = sum(
            1 for item in candidates
            if str(item.get("id") or "") not in dispatcher_ids
            and str(item.get("id") or "") not in external_active_ids
        )
        stale_tasks = []
        long_running_tasks = []
        pending_recovery = []
        hung_tasks = []
        for item in active:
            updated_age = _age_seconds(item.get("updated_at"))
            lock_held = _task_lock_held(self.directory, item.get("id"))
            if updated_age is not None and updated_age > 900:
                detail = {
                    "id": item.get("id"),
                    "title": str(item.get("title") or "")[:100],
                    "stage": item.get("active_stage") or item.get("status"),
                    "age_seconds": int(updated_age),
                    "lock_held": lock_held,
                }
                long_running_tasks.append(detail)
                if not lock_held:
                    stale_tasks.append(detail)
                else:
                    hung_tasks.append(detail)
            if not lock_held:
                # Active status but nobody holds the task lock: the owning
                # process is gone (kernel truth) — reconcile will recover it.
                pending_recovery.append({
                    "id": item.get("id"),
                    "title": str(item.get("title") or "")[:100],
                    "stage": item.get("active_stage") or item.get("status"),
                    "age_seconds": int(updated_age) if updated_age is not None else None,
                })
        workers_detail = self.read_workers()
        return {
            "workers_detail": workers_detail,
            "pending_recovery": pending_recovery,
            "hung_tasks": hung_tasks,
            "recovery": runtime.get("recovery"),
            "state": state,
            "pid": pid if alive else None,
            "heartbeat_at": runtime.get("heartbeat_at"),
            "heartbeat_age_seconds": age,
            "workers": dispatcher_workers + external_workers,
            "dispatcher_workers": dispatcher_workers,
            "external_workers": external_workers,
            "external_active_task_ids": sorted(external_active_ids),
            "configured_workers": control["workers"],
            "queued": queued_count,
            "active_tasks": active,
            "active_task_ids": runtime.get("active_task_ids", []),
            "candidate_count": len(candidates),
            "stale_tasks": stale_tasks,
            "long_running_tasks": long_running_tasks,
            "control": control,
            "last_error": str(runtime.get("last_error") or "")[:500],
            "started_at": runtime.get("started_at"),
        }


def _age_seconds(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds())
    except ValueError:
        return None


def _process_start_token(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        tail = raw.rsplit(")", 1)[1].split()
        return tail[19] if len(tail) > 19 else None
    except (OSError, IndexError):
        return None


def _pid_alive(pid: Any, start_token: Any = None) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    if isinstance(start_token, str) and start_token:
        actual = _process_start_token(pid)
        if actual is not None and actual != start_token:
            return False
    return True


def _task_lock_held(directory: Path, task_id: Any) -> bool:
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{10}", task_id):
        return False
    path = directory / f"task-{task_id}.lock"
    if path.is_symlink() or not path.exists():
        return False
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


class InstanceLease:
    """Non-blocking per-project process lease preventing duplicate watch-all instances."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.fd: int | None = None

    def __enter__(self) -> "InstanceLease":
        if self.path.is_symlink():
            raise RuntimeError("Файл блокировки dispatcher не должен быть symlink.")
        self.fd = os.open(
            self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600,
        )
        os.fchmod(self.fd, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            self.fd = None
            raise RuntimeError("Для этого проекта уже запущен другой экземпляр watch-all.") from None
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def event_metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    stage_started: dict[tuple[str, str], list[float]] = defaultdict(list)
    router_started: dict[tuple[str, str], list[float]] = defaultdict(list)
    stage_durations: dict[str, list[float]] = defaultdict(list)
    worker_durations: dict[str, list[float]] = defaultdict(list)
    task_created: dict[str, float] = {}
    task_started: dict[str, float] = {}
    task_durations: list[float] = []
    queue_waits: list[float] = []
    router_latencies: list[float] = []
    retries = router_requests = router_failures = 0
    task_failures = task_completions = 0
    measured_router_tokens = 0
    measured_router_calls = 0
    model_usage: dict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "tokens": 0, "cached_tokens": 0}
    )
    stage_completed_by_agent: dict[str, int] = defaultdict(int)
    task_stage_started: dict[tuple[str, str], list[float]] = defaultdict(list)
    task_stage_seconds: dict[tuple[str, str], list[float]] = defaultdict(list)
    task_router_tokens: dict[str, int] = defaultdict(int)
    task_router_cached: dict[str, int] = defaultdict(int)
    task_router_calls: dict[str, int] = defaultdict(int)
    task_router_failures: dict[str, int] = defaultdict(int)
    task_retries: dict[str, int] = defaultdict(int)
    task_ids: set[str] = set()
    task_outcomes: dict[str, str] = {}
    measured_router_cached_tokens = 0
    model_agent_stats: dict[tuple[str, str], dict[str, Any]] = {}

    def timestamp(event: dict[str, Any]) -> float | None:
        try:
            value = datetime.fromisoformat(str(event.get("at")).replace("Z", "+00:00"))
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.timestamp()
        except (TypeError, ValueError):
            return None

    for event in events:
        kind = event.get("type")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        task_id = str(event.get("task_id") or "")
        stage = str(payload.get("stage") or "")
        agent = str(payload.get("agent") or "")
        at_epoch = timestamp(event)
        if at_epoch is None:
            continue
        if task_id:
            task_ids.add(task_id)

        if kind == "task.created" and task_id:
            task_created[task_id] = at_epoch
        elif kind == "task.started" and task_id:
            task_started[task_id] = at_epoch
            created = task_created.get(task_id)
            if created is not None:
                queue_waits.append(max(0.0, at_epoch - created))
        elif kind == "task.stage_started":
            stage_started[(task_id, stage)].append(at_epoch)
            task_stage_started[(task_id, stage)].append(at_epoch)
        elif kind == "task.stage_completed":
            key = (task_id, stage)
            if stage_started.get(key):
                duration = max(0.0, at_epoch - stage_started[key].pop(0))
                stage_durations[stage].append(duration)
                if task_stage_started.get(key):
                    task_stage_seconds[key].append(
                        max(0.0, at_epoch - task_stage_started[key].pop(0))
                    )
                if agent:
                    worker_durations[agent].append(duration)
                    stage_completed_by_agent[agent] += 1
        elif kind == "task.retrying":
            retries += 1
            if task_id:
                task_retries[task_id] += 1
        elif kind == "router.requested":
            router_requests += 1
            if task_id:
                task_router_calls[task_id] += 1
            router_started[(task_id, agent)].append(at_epoch)
        elif kind in {"router.completed", "router.failed"}:
            if kind == "router.failed":
                router_failures += 1
                if task_id:
                    task_router_failures[task_id] += 1
            key = (task_id, agent)
            duration = None
            if router_started.get(key):
                duration = max(0.0, at_epoch - router_started[key].pop(0))
                router_latencies.append(duration)
            if kind == "router.completed":
                model = str(payload.get("provider") or "") + "/" + str(payload.get("model") or "")
                if model == "/":
                    model = "unknown"
                stats = model_agent_stats.setdefault((model, agent), {
                    "calls": 0, "failures": 0, "tokens": 0, "cached_tokens": 0,
                    "latency_seconds": [],
                })
                stats["calls"] += 1
                if duration is not None:
                    stats["latency_seconds"].append(duration)
                tokens = payload.get("total_tokens")
                cached = payload.get("cached_tokens")
                if not isinstance(cached, int) or isinstance(cached, bool) or cached < 0:
                    cached = 0
                if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                    measured_router_tokens += tokens
                    measured_router_calls += 1
                    task_router_tokens[task_id] += tokens
                    if model != "unknown":
                        model_usage[model]["calls"] += 1
                        model_usage[model]["tokens"] += tokens
                        model_usage[model]["cached_tokens"] += cached
                if cached:
                    stats["cached_tokens"] += cached
                    measured_router_cached_tokens += cached
                    task_router_cached[task_id] += cached
            else:
                stats = model_agent_stats.setdefault(("unknown", agent), {
                    "calls": 0, "failures": 0, "tokens": 0, "cached_tokens": 0,
                    "latency_seconds": [],
                })
                stats["failures"] += 1
        elif kind == "task.failed":
            task_failures += 1
            if task_id:
                task_outcomes[task_id] = "failed"
        elif kind == "task.completed":
            task_completions += 1
            if task_id:
                task_outcomes[task_id] = "completed"
            created = task_created.get(task_id)
            if created is not None:
                task_durations.append(max(0.0, at_epoch - created))

    stage_stats = {
        name: {
            "count": len(values),
            "average_seconds": sum(values) / len(values),
            "total_seconds": sum(values),
        }
        for name, values in stage_durations.items() if values
    }
    by_task: dict[str, dict[str, Any]] = {}
    for task_id in sorted(task_ids):
        stages = {
            stage: {"count": len(values), "total_seconds": sum(values)}
            for (tid, stage), values in task_stage_seconds.items()
            if tid == task_id and values
        }
        by_task[task_id] = {
            "status": task_outcomes.get(task_id, ""),
            "retries": task_retries.get(task_id, 0),
            "router_requests": task_router_calls.get(task_id, 0),
            "router_failures": task_router_failures.get(task_id, 0),
            "router_tokens": task_router_tokens.get(task_id) or None,
            "router_cached_tokens": task_router_cached.get(task_id) or None,
            "stages": stages,
        }
    worker_stats = {
        name: {
            "completed_stages": stage_completed_by_agent[name],
            "average_stage_seconds": sum(values) / len(values),
            "total_stage_seconds": sum(values),
        }
        for name, values in worker_durations.items() if values
    }
    return {
        "tasks_completed": task_completions,
        "tasks_failed": task_failures,
        "retries": retries,
        "router_requests": router_requests,
        "router_failures": router_failures,
        "stage_durations": stage_stats,
        "worker_performance": worker_stats,
        "average_task_seconds": sum(task_durations) / len(task_durations) if task_durations else None,
        "average_queue_wait_seconds": sum(queue_waits) / len(queue_waits) if queue_waits else None,
        "average_router_latency_seconds": (
            sum(router_latencies) / len(router_latencies) if router_latencies else None
        ),
        "measured_router_tokens": measured_router_tokens if measured_router_calls else None,
        "measured_router_cached_tokens": (
            measured_router_cached_tokens if measured_router_cached_tokens else None
        ),
        "router_models": dict(model_usage),
        "by_task": by_task,
        "router_model_detail": {
            f"{model}|{agent}": {
                "calls": stats["calls"],
                "failures": stats["failures"],
                "tokens": stats["tokens"],
                "cached_tokens": stats["cached_tokens"],
                "average_latency_seconds": (
                    sum(stats["latency_seconds"]) / len(stats["latency_seconds"])
                    if stats["latency_seconds"] else None
                ),
            }
            for (model, agent), stats in sorted(model_agent_stats.items())
        },
    }


def format_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "—"
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} с"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} мин {sec} с"
    hours, minute = divmod(minutes, 60)
    return f"{hours} ч {minute} мин"
