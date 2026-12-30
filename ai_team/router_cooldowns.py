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

# Process-local fallback cooldowns, keyed by the resolved cooldown-file path
# ("" when even the state directory is unavailable). Persistent storage is
# authoritative whenever it can be read; this fallback only takes over when
# the persistent store cannot be read or written (corrupt/partial file,
# permission error, symlink, ...). It guarantees that a route limited during
# this process is not retried just because the file became unreadable, while
# never blocking unrelated routes: unknown routes simply have no entry.
_FALLBACK_COOLDOWNS: dict[str, dict[str, tuple[float, int]]] = {}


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
    """Canonical per-route (provider, model) cooldown identity.

    The same Gemini model may be configured as ``gemini-3.5-flash-lite`` or
    ``models/gemini-3.5-flash-lite``; both denote one route and must share a
    cooldown, otherwise a cooled-down model could be retried under its alias.
    """
    provider_name = str(provider).strip()
    model_name = str(model).strip()
    if provider_name == "gemini" and model_name.startswith("models/"):
        model_name = model_name[len("models/"):]
    return f"{provider_name}/{model_name}"


def _fallback_bucket() -> dict[str, tuple[float, int]]:
    try:
        key = str(_paths()[0])
    except Exception:
        key = ""
    bucket = _FALLBACK_COOLDOWNS.setdefault(key, {})
    if len(bucket) > MAX_COOLDOWN_ENTRIES:
        now = time.time()
        for name in [n for n, (retry_at, _f) in bucket.items() if retry_at <= now]:
            bucket.pop(name, None)
        while len(bucket) > MAX_COOLDOWN_ENTRIES:
            bucket.pop(next(iter(bucket)))
    return bucket


def _fallback_retry_at(provider: str, model: str, current: float) -> float | None:
    try:
        entry = _fallback_bucket().get(route_key(provider, model))
    except Exception:
        return None
    if entry is not None and entry[0] > current:
        return float(entry[0])
    return None


def _cooldown_delay(failures: int, retry_after: float | None) -> float:
    delay = min(INITIAL_BACKOFF_SECONDS * (2 ** (failures - 1)), MAX_BACKOFF_SECONDS)
    if retry_after is not None:
        delay = min(max(delay, retry_after), MAX_BACKOFF_SECONDS)
    return float(delay)


def _route_retry_at_persistent(provider: str, model: str, current: float) -> float | None:
    stream, path, data = _read_locked()
    try:
        entry = data["routes"].get(route_key(provider, model))
        retry_at = entry.get("retry_at") if isinstance(entry, dict) else None
        if isinstance(retry_at, (int, float)) and retry_at > current:
            return float(retry_at)
        return None
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def route_retry_at(provider: str, model: str, now: float | None = None) -> float | None:
    """Return the active per-route retry time, or None when the route is ready.

    A missing cooldown file legitimately means "no cooldown" (None). If the
    persistent store exists but cannot be read (corrupt/partial JSON,
    permission error, symlink), the process-local fallback learned during
    this process is consulted instead of raising: a route already limited
    here stays limited, every other route remains usable.
    """
    current = time.time() if now is None else now
    try:
        return _route_retry_at_persistent(provider, model, current)
    except Exception:
        return _fallback_retry_at(provider, model, current)


def mark_route_denied(provider: str, model: str) -> float:
    """Temporary exclusion after a definite free Planner permission denial."""
    return _mark_route(provider, model, status="denied", retry_after=300)


def mark_route_network_failed(provider: str, model: str) -> float:
    """Bounded cooldown after a connection-level failure (DNS, refused, reset).

    The request never produced a response, so the route is cooled down without
    treating it as an HTTP status and without any sleeping.
    """
    return _mark_route(provider, model, status="network", retry_after=None)


def _is_cooldown_http_status(status: Any) -> bool:
    """Accept the established transient statuses and every integer 5xx."""
    return (
        isinstance(status, int)
        and not isinstance(status, bool)
        and (status in {408, 409, 425, 429} or 500 <= status <= 599)
    )


def mark_route_failed(provider: str, model: str, status: int,
                      retry_after: float | None = None) -> float:
    if not _is_cooldown_http_status(status):
        raise ValueError("Для cooldown допустима только временная HTTP-ошибка.")
    return _mark_route(provider, model, status=status, retry_after=retry_after)


def _validate_mark(status: int | str | None, retry_after: float | None) -> float | None:
    if status is not None and status not in ("network", "denied") and not _is_cooldown_http_status(status):
        raise ValueError("Для cooldown допустима только временная HTTP-ошибка.")
    if retry_after is not None:
        if (isinstance(retry_after, bool)
                or not isinstance(retry_after, (int, float))
                or not math.isfinite(float(retry_after))
                or retry_after < 0):
            raise ValueError("retry_after должно быть конечным числом секунд >= 0.")
        retry_after = min(float(retry_after), float(MAX_BACKOFF_SECONDS))
    return retry_after


def _mark_route(provider: str, model: str, *,
                status: int | str | None, retry_after: float | None) -> float:
    """Mark a route failed, persisting when possible.

    Validation errors raise ValueError as before. Persistence failures
    (corrupt/unreadable state file) never lose the cooldown: it is kept in
    the process-local fallback bucket and its retry time is returned.
    Successful persistent marks are mirrored into the fallback bucket so a
    later corruption in the same process still honours them.
    """
    retry_after = _validate_mark(status, retry_after)
    key = route_key(provider, model)
    try:
        retry_at, failures = _mark_route_persistent(
            provider, model, status=status, retry_after=retry_after,
        )
    except Exception:
        bucket = _fallback_bucket()
        previous = bucket.get(key, (0.0, 0))[1]
        failures = min(previous + 1, 16)
        retry_at = time.time() + _cooldown_delay(failures, retry_after)
        bucket[key] = (retry_at, failures)
        return retry_at
    try:
        _fallback_bucket()[key] = (retry_at, failures)
    except Exception:
        pass
    return retry_at


def _mark_route_persistent(provider: str, model: str, *,
                           status: int | str | None, retry_after: float | None) -> tuple[float, int]:
    retry_after = _validate_mark(status, retry_after)
    stream, path, data = _read_locked()
    try:
        key = route_key(provider, model)
        old = data["routes"].get(key, {})
        previous_failures = 0
        if isinstance(old, dict):
            raw_failures = old.get("failures", 0)
            if isinstance(raw_failures, int) and not isinstance(raw_failures, bool) and raw_failures > 0:
                previous_failures = raw_failures
        failures = min(previous_failures + 1, 16)
        retry_at = time.time() + _cooldown_delay(failures, retry_after)
        # Keep a bounded registry; expired entries are the first to go.
        if len(data["routes"]) >= MAX_COOLDOWN_ENTRIES:
            now = time.time()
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
        return retry_at, failures
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def mark_route_success(provider: str, model: str) -> None:
    """Clear a route cooldown after a success; never fail the success path.

    The process-local fallback entry is always cleared. Persistent clearing
    is best-effort: an unreadable state file must not turn an already
    successful provider response into a failure.
    """
    try:
        _fallback_bucket().pop(route_key(provider, model), None)
    except Exception:
        pass
    try:
        _mark_route_success_persistent(provider, model)
    except Exception:
        return


def _mark_route_success_persistent(provider: str, model: str) -> None:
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


def clear_route_cooldown(provider: str, model: str) -> None:
    """Remove a route cooldown after the owner explicitly raised its limits.

    The cooldown was computed for the previous RPM/TPM; once the owner raises
    a limit the entry is stale and must not block the next attempt. Best-effort:
    an unreadable state file must not turn a successful configuration into an
    error (the route simply stays cooled and will be re-evaluated).
    """
    key = route_key(provider, model)
    try:
        _fallback_bucket().pop(key, None)
    except Exception:
        pass
    try:
        stream, path, data = _read_locked()
    except Exception:
        return
    try:
        data["routes"].pop(key, None)
        _write_unlock(stream, path, data)
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass


def clear_all_cooldowns() -> None:
    """Drop every route cooldown after the owner raised a global daily limit.

    The entries were computed for the previous daily limit and typically expire
    at the next UTC midnight; without clearing them a new task would be paused
    with "Cooldown до ..." even though the exhausted limit was raised. The
    process-local fallback is always cleared. Best-effort: an unreadable state
    file must not turn a successful configuration into an error.
    """
    try:
        _fallback_bucket().clear()
    except Exception:
        pass
    try:
        stream, path, data = _read_locked()
    except Exception:
        return
    try:
        data["routes"] = {}
        _write_unlock(stream, path, data)
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass


def format_retry_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def cooldown_status() -> str:
    """Return a small local-only summary of provider cooldowns (never credentials)."""
    try:
        stream, path, data = _read_locked()
    except Exception:
        now = time.time()
        try:
            entries = [
                f"- {key}: cooldown (локальный fallback); повтор после {format_retry_time(retry_at)} UTC"
                for key, (retry_at, _failures) in sorted(_fallback_bucket().items())
                if retry_at > now
            ]
        except Exception:
            entries = []
        if entries:
            return "\n".join(entries)
        return "Нет активных cooldown Router (локальное состояние недоступно)."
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
                status = value.get("status")
                cause = "network error" if status in ("network", None) else ("HTTP 403" if status == "denied" else f"HTTP {status}")
                entries.append(
                    f"- {key}: {cause}; повтор после {format_retry_time(float(retry_at))} UTC"
                )
        return "\n".join(entries) if entries else "Нет активных cooldown Router."
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
