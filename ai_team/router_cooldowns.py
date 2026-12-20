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
            except (OSError, ValueError, RecursionError):
                # ValueError covers JSONDecodeError, UnicodeDecodeError and the
                # CPython int-string-conversion limit (>4300 digits) that
                # json.loads raises as a plain ValueError, not JSONDecodeError.
                raise RouterCooldownError("Файл cooldown Router повреждён.") from None
            if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("routes"), dict):
                raise RouterCooldownError("Неподдерживаемый формат cooldown Router.")
            # Drop non-finite float fields before any caller can rewrite this
            # file: json.dump(..., allow_nan=False) refuses NaN/Infinity, so a
            # single corrupt sibling entry would otherwise block recording a
            # legitimate cooldown for another route (a silent bypass).
            for entry in data["routes"].values():
                if isinstance(entry, dict):
                    for field, value in list(entry.items()):
                        if isinstance(value, float) and not math.isfinite(value):
                            entry.pop(field, None)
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
            json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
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


def _safe_float(value: Any) -> float | None:
    """Overflow-safe numeric coercion for values loaded from JSON.

    ``float(10**1000)`` raises ``OverflowError`` (ints beyond ~1.8e308 have no
    float representation), while huge numeric *strings* silently become ``inf``.
    Both are treated as "no usable value" here instead of propagating: a raw
    exception would make callers skip cooldown enforcement entirely (bypass).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _active_retry_at(entry: Any, current: float | None = None) -> float | None:
    """Return a valid active cooldown deadline, ignoring corrupt/non-finite values.

    Legitimate cooldowns never exceed ``time.time() + MAX_BACKOFF_SECONDS`` at
    write time. Bounding by ``current + MAX_BACKOFF_SECONDS`` also guarantees
    callers (Dispatcher ``Event.wait``, orchestrator waits, Router sleeps) never
    receive ``inf`` or huge timestamps that overflow ``threading`` timeouts.
    """
    if not isinstance(entry, dict):
        return None
    retry_at = entry.get("retry_at")
    now_value = time.time() if current is None else current
    current_float = _safe_float(now_value)
    retry_float = _safe_float(retry_at)
    if current_float is None or retry_float is None:
        return None
    if current_float < retry_float <= current_float + MAX_BACKOFF_SECONDS:
        return retry_float
    return None


def route_retry_at(provider: str, model: str, now: float | None = None) -> float | None:
    stream, path, data = _read_locked()
    try:
        entry = data["routes"].get(route_key(provider, model))
        return _active_retry_at(entry, now)
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def mark_route_network_failed(provider: str, model: str) -> float:
    """Bounded cooldown after a connection-level failure (DNS, refused, reset).

    The request never produced a response, so the route is cooled down without
    treating it as an HTTP status and without any sleeping.
    """
    return _mark_route(provider, model, status=None, retry_after=None)


def mark_route_failed(provider: str, model: str, status: int,
                      retry_after: float | None = None) -> float:
    if status not in {408, 409, 425, 429, 500, 502, 503, 504}:
        raise ValueError("Для cooldown допустима только временная HTTP-ошибка.")
    return _mark_route(provider, model, status=status, retry_after=retry_after)


def _mark_route(provider: str, model: str, *,
                status: int | None, retry_after: float | None) -> float:
    if status is not None and status not in {408, 409, 425, 429, 500, 502, 503, 504}:
        raise ValueError("Для cooldown допустима только временная HTTP-ошибка.")
    if retry_after is not None:
        # Overflow-safe validation: float(10**1000) raises OverflowError and
        # float(-10**1000) does too (the sign check must happen on the int
        # itself, before any float conversion). Huge positive hints clamp to
        # MAX_BACKOFF_SECONDS exactly like 10**9 already does.
        if isinstance(retry_after, bool) or not isinstance(retry_after, (int, float)):
            raise ValueError("retry_after должно быть конечным числом секунд >= 0.")
        if isinstance(retry_after, int):
            if retry_after < 0:
                raise ValueError("retry_after должно быть конечным числом секунд >= 0.")
            retry_after = float(min(retry_after, MAX_BACKOFF_SECONDS))
        else:
            if not math.isfinite(retry_after) or retry_after < 0:
                raise ValueError("retry_after должно быть конечным числом секунд >= 0.")
            retry_after = min(retry_after, float(MAX_BACKOFF_SECONDS))
    stream, path, data = _read_locked()
    try:
        key = route_key(provider, model)
        old = data["routes"].get(key, {})
        try:
            previous_failures = int(old.get("failures", 0)) if isinstance(old, dict) else 0
        except (TypeError, ValueError, OverflowError):
            previous_failures = 0
        previous_failures = max(0, min(previous_failures, 15))
        failures = previous_failures + 1
        delay = min(float(INITIAL_BACKOFF_SECONDS * (2 ** (failures - 1))), float(MAX_BACKOFF_SECONDS))
        if retry_after is not None:
            delay = min(max(delay, float(retry_after)), float(MAX_BACKOFF_SECONDS))
        now_value = time.time()
        now = _safe_float(now_value)
        if now is None:
            raise RouterCooldownError("Clock is invalid; cooldown was not written.")
        retry_at = now + delay
        if not math.isfinite(retry_at) or retry_at <= now:
            raise RouterCooldownError("Cooldown timestamp is invalid.")
        # Keep a bounded registry; expired/corrupt entries are the first to go.
        if len(data["routes"]) >= MAX_COOLDOWN_ENTRIES:
            expired = [
                name for name, entry in data["routes"].items()
                if not isinstance(entry, dict) or _active_retry_at(entry, now) is None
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
    try:
        value = float(timestamp)
        if isinstance(timestamp, bool) or not math.isfinite(value) or value < 0 or value > 4_102_444_800:
            return "некорректное время"
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return "некорректное время"


def cooldown_status() -> str:
    """Return a small local-only summary of provider cooldowns (never credentials)."""
    stream, path, data = _read_locked()
    try:
        now = time.time()
        entries = []
        for key, value in sorted(data.get("routes", {}).items()):
            if not isinstance(value, dict):
                continue
            retry_at = _active_retry_at(value, now)
            if retry_at is not None:
                status = value.get("status")
                cause = f"HTTP {status}" if status is not None else "network"
                entries.append(
                    f"- {key}: {cause}; повтор после {format_retry_time(float(retry_at))} UTC"
                )
        return "\n".join(entries) if entries else "Нет активных cooldown Router."
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
