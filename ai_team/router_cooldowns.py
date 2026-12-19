"""Persistent, per-route cooldowns after provider rate-limit/transient failures."""
from __future__ import annotations

import fcntl
import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


INITIAL_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 24 * 60 * 60
MAX_COOLDOWN_ENTRIES = 256


class RouterCooldownError(RuntimeError):
    pass


def _paths() -> tuple[Path, Path]:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser() / "ai-team"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    if base.is_symlink():
        raise RouterCooldownError("Каталог cooldown Router не должен быть symlink.")
    os.chmod(base, 0o700)
    return base / "router-cooldowns.json", base / "router-cooldowns.lock"


def _read_locked() -> tuple[Any, Path, dict]:
    data_path, lock_path = _paths()
    if data_path.is_symlink() or lock_path.is_symlink():
        raise RouterCooldownError("Файлы cooldown Router не должны быть symlink.")
    stream = lock_path.open("a+", encoding="utf-8")
    os.chmod(lock_path, 0o600)
    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    try:
        if not data_path.exists():
            data = {"schema_version": 1, "routes": {}}
        else:
            if data_path.stat().st_size > 64 * 1024:
                raise RouterCooldownError("Файл cooldown Router слишком большой.")
            try:
                data = json.loads(data_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise RouterCooldownError("Файл cooldown Router повреждён.") from None
            if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("routes"), dict):
                raise RouterCooldownError("Неподдерживаемый формат cooldown Router.")
        return stream, data_path, data
    except Exception:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
        raise


def _write_unlock(stream: Any, path: Path, data: dict) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=".router-cooldowns.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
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
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def route_key(provider: str, model: str) -> str:
    return f"{provider}/{model}"


def route_retry_at(provider: str, model: str, now: float | None = None) -> float | None:
    stream, path, data = _read_locked()
    try:
        entry = data["routes"].get(route_key(provider, model))
        retry_at = entry.get("retry_at") if isinstance(entry, dict) else None
        current = time.time() if now is None else now
        if (
            isinstance(current, (int, float)) and not isinstance(current, bool)
            and math.isfinite(float(current))
            and isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool)
            and math.isfinite(float(retry_at)) and retry_at > current
        ):
            return float(retry_at)
        return None
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def _mark_route_failed(
    provider: str, model: str, status: int | str,
    retry_after: float | None = None,
) -> float:
    if retry_after is not None:
        if (isinstance(retry_after, bool)
                or not isinstance(retry_after, (int, float))
                or not math.isfinite(float(retry_after))
                or retry_after < 0):
            raise ValueError("retry_after должно быть конечным числом секунд >= 0.")
        retry_after = min(float(retry_after), float(MAX_BACKOFF_SECONDS))
    stream, path, data = _read_locked()
    try:
        key = route_key(provider, model)
        old = data["routes"].get(key, {})
        try:
            previous_failures = int(old.get("failures", 0)) if isinstance(old, dict) else 0
        except (TypeError, ValueError, OverflowError):
            previous_failures = 0
        failures = min(max(previous_failures, 0) + 1, 16)
        delay = min(INITIAL_BACKOFF_SECONDS * (2 ** (failures - 1)), MAX_BACKOFF_SECONDS)
        if retry_after is not None:
            delay = min(max(delay, retry_after), MAX_BACKOFF_SECONDS)
        # time.time() may be mocked or corrupted by the host; cap the persisted
        # duration so retry_at is never an unbounded/infinite wait.
        now = time.time()
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(float(now)):
            raise RouterCooldownError("Clock is invalid; cooldown was not written.")
        retry_at = float(now) + min(float(delay), float(MAX_BACKOFF_SECONDS))
        if not math.isfinite(retry_at):
            raise RouterCooldownError("Cooldown timestamp is invalid.")
        # Keep a bounded registry; expired entries are the first to go.
        if len(data["routes"]) >= MAX_COOLDOWN_ENTRIES:
            expired = [
                name for name, entry in data["routes"].items()
                if isinstance(entry, dict)
                and (not isinstance(entry.get("retry_at"), (int, float)) or entry["retry_at"] <= now)
            ]
            for name in expired[:len(data["routes"]) - MAX_COOLDOWN_ENTRIES + 1]:
                data["routes"].pop(name, None)
            while len(data["routes"]) >= MAX_COOLDOWN_ENTRIES:
                data["routes"].pop(next(iter(data["routes"])))
        data["routes"][key] = {
            "failures": failures,
            "status": status,
            "retry_at": retry_at,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _write_unlock(stream, path, data)
        return retry_at
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def mark_route_failed(
    provider: str, model: str, status: int, retry_after: float | None = None,
) -> float:
    if status not in {408, 409, 425, 429, 500, 502, 503, 504}:
        raise ValueError("Для cooldown допустима только временная HTTP-ошибка.")
    return _mark_route_failed(provider, model, status, retry_after)


def mark_route_network_failed(provider: str, model: str) -> float:
    """Apply bounded per-route backoff after a transient network failure."""
    return _mark_route_failed(provider, model, "network")


def mark_route_success(provider: str, model: str) -> None:
    stream, path, data = _read_locked()
    try:
        data["routes"].pop(route_key(provider, model), None)
        _write_unlock(stream, path, data)
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def format_retry_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def cooldown_status() -> str:
    """Return a small local-only summary of provider cooldowns (never credentials)."""
    stream, path, data = _read_locked()
    try:
        now = time.time()
        entries = []
        for key, value in sorted(data.get("routes", {}).items()):
            if not isinstance(value, dict):
                continue
            retry_at = value.get("retry_at")
            if (
                isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool)
                and math.isfinite(float(retry_at)) and retry_at > now
            ):
                status = value.get("status", "?")
                label = "network error" if status == "network" else f"HTTP {status}"
                entries.append(
                    f"- {key}: {label}; повтор после {format_retry_time(float(retry_at))} UTC"
                )
        return "\n".join(entries) if entries else "Нет активных cooldown Router."
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
