"""Supervision primitives for AI Team AUTONOMY 3.0.

Provides the building blocks used by the independent Supervisor, the Dispatcher
and the Telegram control panel:

- per-project state directory with atomic, permission-safe JSON persistence;
- PID records that carry a process start identity so PID reuse is detected;
- exponential backoff with jitter and a rolling restart budget;
- heartbeat files used to detect dead and hung component processes;
- single-instance (flock) locks that prevent duplicate supervisors/workers;
- notification deduplication state (no Telegram spam during restart loops);
- a read-only ``collect_autonomy_status`` summary for CLI/Telegram.

This module must stay dependency-light: it is imported by the Supervisor, the
Dispatcher and the Telegram controller, so it only uses the standard library
plus :mod:`ai_team.task_store`.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import random
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1
STATE_FILE = "state.json"
SUPERVISOR_LOCK = "supervisor.lock"
DISPATCHER_LOCK = "dispatcher.lock"
NOTIFICATIONS_FILE = "notifications.json"
NOTIFICATIONS_LOCK = "notifications.lock"
DISPATCHER_STATE_FILE = "dispatcher-state.json"

# Supervisor tuning defaults (overridable per instance / CLI).
DEFAULT_INTERVAL_SECONDS = 10.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0
DEFAULT_HANG_THRESHOLD_SECONDS = 180.0
DEFAULT_BACKOFF_BASE_SECONDS = 5.0
DEFAULT_BACKOFF_FACTOR = 2.0
DEFAULT_BACKOFF_MAX_SECONDS = 300.0
DEFAULT_BACKOFF_JITTER = 0.25
DEFAULT_RESTART_BUDGET_MAX = 10
DEFAULT_RESTART_BUDGET_WINDOW_SECONDS = 3600.0
DEFAULT_NOTIFY_INTERVALS = {
    "component_crashed": 300.0,
    "component_recovered": 300.0,
    "retry_budget_exhausted": 1800.0,
    "no_free_routes": 3600.0,
    "task_paused": 900.0,
    "intervention_required": 1800.0,
}

TASK_QUEUE_STATUSES = frozenset({"created", "planned", "patch_ready"})
TASK_RUNNING_STATUSES = frozenset({"planning", "executing", "reviewing"})
TASK_PAUSED_STATUSES = frozenset({"quota_paused", "router_paused", "interrupted"})
TASK_ATTENTION_STATUSES = frozenset({
    "changes_required", "review_incomplete", "execution_failed",
    "review_failed", "plan_failed",
})


class SupervisionError(RuntimeError):
    """Base error for supervision state and process-control failures."""


class DuplicateInstanceError(SupervisionError):
    """Another live instance already holds the requested lock."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def iso_from_ts(ts: float) -> str:
    # Ceil to whole seconds: retry/schedule timestamps must never land in the
    # past because of sub-second truncation (which would bypass backoff).
    import math
    return datetime.fromtimestamp(math.ceil(ts), timezone.utc).isoformat(timespec="seconds")


def ts_from_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def supervision_dir_path(root: Path) -> Path:
    """Pure deterministic state dir path (no mkdir/chmod/symlink side effects)."""
    project = root.expanduser().resolve()
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:20]
    return base / "ai-team" / "supervisor" / digest


def supervision_dir(root: Path) -> Path:
    """Return (and create) the per-project supervision state directory."""
    directory = supervision_dir_path(root)
    team = directory.parent.parent
    for path in (team, directory.parent, directory):
        if path.is_symlink():
            raise SupervisionError("Каталог состояния Supervisor не должен быть symlink.")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return directory


# ---------------------------------------------------------------------------
# Atomic, locked JSON persistence
# ---------------------------------------------------------------------------

@contextmanager
def locked_file(path: Path) -> Iterator[None]:
    """Exclusive advisory lock; released automatically if the holder dies."""
    if path.is_symlink():
        raise SupervisionError(f"Файл блокировки {path.name} не должен быть symlink.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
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


def read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    if path.is_symlink() or not path.is_file():
        raise SupervisionError(f"Файл состояния {path.name} недоступен.")
    if path.stat().st_size > 1024 * 1024:
        raise SupervisionError(f"Файл состояния {path.name} слишком большой.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise SupervisionError(f"Файл состояния {path.name} повреждён.") from None
    return value


def write_json_file(path: Path, data: Any) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise SupervisionError(f"Отказ от записи состояния через symlink: {path.name}.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.stem}.", dir=str(path.parent))
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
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


# ---------------------------------------------------------------------------
# PID identity and PID-reuse protection
# ---------------------------------------------------------------------------

def pid_is_alive(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        alive = True
    except OSError:
        return False
    else:
        alive = True
    if not alive:
        return False
    # A zombie is dead for supervision purposes: kill(pid, 0) still succeeds,
    # which would otherwise stall terminate() loops and block restarts.
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        closing = stat_text.rfind(")")
        if closing >= 0:
            fields = stat_text[closing + 2:].split()
            if fields and fields[0] == "Z":
                return False
    except OSError:
        pass
    return True


def pid_identity(pid: int) -> str | None:
    """Return the kernel process start identity (Linux /proc starttime).

    ``None`` means the platform cannot provide an identity; liveness checks then
    fall back to plain kill(pid, 0) semantics.
    """
    if not pid or pid <= 0:
        return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    closing = stat_text.rfind(")")
    if closing < 0:
        return None
    fields = stat_text[closing + 2:].split()
    # starttime is field 22 of /proc/<pid>/stat; after the comm field the list
    # starts at field 3, so starttime sits at index 22 - 3 == 19.
    if len(fields) <= 19:
        return None
    return fields[19]


def process_matches(pid: Any, identity: Any) -> bool:
    """True only if *pid* is alive AND still the recorded process (no PID reuse)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not pid_is_alive(pid):
        return False
    if identity is None or not isinstance(identity, str):
        # Record has no identity (platform limitation) — best effort.
        return True
    current = pid_identity(pid)
    if current is None:
        # Process alive but identity unreadable — accept best effort.
        return True
    return current == identity


# ---------------------------------------------------------------------------
# Backoff and restart budget
# ---------------------------------------------------------------------------

class BackoffPolicy:
    """Exponential backoff with symmetric jitter, hard-capped at ``max_delay``."""

    def __init__(self, base: float = DEFAULT_BACKOFF_BASE_SECONDS,
                 factor: float = DEFAULT_BACKOFF_FACTOR,
                 max_delay: float = DEFAULT_BACKOFF_MAX_SECONDS,
                 jitter: float = DEFAULT_BACKOFF_JITTER):
        if base <= 0 or factor < 1 or max_delay <= 0 or not 0 <= jitter < 1:
            raise SupervisionError("Некорректные параметры backoff.")
        self.base = float(base)
        self.factor = float(factor)
        self.max_delay = float(max_delay)
        self.jitter = float(jitter)

    def delay(self, attempt: int, rng: random.Random | None = None) -> float:
        attempt = max(1, int(attempt))
        raw = min(self.base * (self.factor ** (attempt - 1)), self.max_delay)
        if self.jitter > 0:
            generator = rng if rng is not None else random
            raw *= 1.0 + generator.uniform(-self.jitter, self.jitter)
        return max(0.0, min(raw, self.max_delay))


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def backoff_policy_from_env() -> BackoffPolicy:
    """Build the backoff policy from optional env overrides (fail-safe defaults)."""
    return BackoffPolicy(
        base=_env_float("AI_TEAM_BACKOFF_BASE", DEFAULT_BACKOFF_BASE_SECONDS),
        factor=_env_float("AI_TEAM_BACKOFF_FACTOR", DEFAULT_BACKOFF_FACTOR),
        max_delay=_env_float("AI_TEAM_BACKOFF_MAX", DEFAULT_BACKOFF_MAX_SECONDS),
        jitter=min(0.95, _env_float("AI_TEAM_BACKOFF_JITTER", DEFAULT_BACKOFF_JITTER)),
    )


class RestartBudget:
    """Rolling-window restart budget: protects against infinite restart loops."""

    def __init__(self, max_restarts: int = DEFAULT_RESTART_BUDGET_MAX,
                 window_seconds: float = DEFAULT_RESTART_BUDGET_WINDOW_SECONDS):
        if max_restarts < 1 or window_seconds <= 0:
            raise SupervisionError("Некорректные параметры restart budget.")
        self.max_restarts = int(max_restarts)
        self.window_seconds = float(window_seconds)

    def recent(self, restart_times: list[float], now: float) -> list[float]:
        return [ts for ts in restart_times
                if isinstance(ts, (int, float)) and 0 <= now - ts < self.window_seconds]

    def allow(self, restart_times: list[float], now: float) -> tuple[bool, float]:
        """Return (allowed, next_time_when_budget_frees_up)."""
        recent = self.recent(restart_times, now)
        if len(recent) >= self.max_restarts:
            return False, min(recent) + self.window_seconds
        return True, 0.0


# ---------------------------------------------------------------------------
# Supervisor state store
# ---------------------------------------------------------------------------

def default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "desired": "running",
        "supervisor": {
            "pid": None,
            "identity": None,
            "started_at": None,
            "stopped_at": None,
            "instance_starts": 0,
        },
        "components": {},
    }


def fresh_component() -> dict[str, Any]:
    return {
        "status": "never_started",
        "pid": None,
        "identity": None,
        "started_at": None,
        "last_start_at": None,
        "heartbeat_at": None,
        "restart_count": 0,
        "restart_times": [],
        "last_error": "",
        "last_exit_reason": "",
        "last_exit_at": None,
        "next_retry_at": None,
        "stopped_at": None,
    }


def validate_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
        raise SupervisionError("Неизвестная схема состояния Supervisor.")
    if value.get("desired") not in {"running", "stopped"}:
        raise SupervisionError("Некорректное желаемое состояние Supervisor.")
    components = value.get("components")
    if not isinstance(components, dict):
        raise SupervisionError("Некорректная карта компонентов Supervisor.")
    supervisor = value.get("supervisor")
    if not isinstance(supervisor, dict):
        raise SupervisionError("Некорректная запись Supervisor.")
    return value


class SupervisorStateStore:
    """Load/save the supervisor state file with quarantine on corruption."""

    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        self.directory = supervision_dir(self.root)
        self.path = self.directory / STATE_FILE
        self.lock_path = self.directory / (STATE_FILE + ".lock")

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return default_state()
        try:
            return validate_state(read_json_file(self.path, None))
        except SupervisionError:
            # Quarantine a corrupt file instead of bricking the service; a fresh
            # state is rebuilt and the corrupt copy stays for forensics.
            quarantine = self.directory / f"{STATE_FILE}.corrupt-{int(time_now())}"
            try:
                os.replace(self.path, quarantine)
            except OSError:
                pass
            return default_state()

    def save(self, state: dict[str, Any]) -> None:
        write_json_file(self.path, validate_state(state))

    @contextmanager
    def update(self) -> Iterator[dict[str, Any]]:
        with locked_file(self.lock_path):
            state = self.load()
            yield state
            self.save(state)


def time_now() -> float:
    import time
    return time.time()


# ---------------------------------------------------------------------------
# Heartbeats
# ---------------------------------------------------------------------------

def heartbeat_path(root: Path, component: str) -> Path:
    _validate_component_name(component)
    return supervision_dir(root) / f"heartbeat-{component}.json"


def _validate_component_name(component: str) -> None:
    if not isinstance(component, str) or not component.replace("_", "").isalnum():
        raise SupervisionError("Некорректное имя компонента.")


def write_heartbeat(root: Path, component: str, pid: int) -> None:
    path = heartbeat_path(root, component)
    write_json_file(path, {
        "schema_version": SCHEMA_VERSION,
        "component": component,
        "pid": pid,
        "identity": pid_identity(pid),
        "at": utc_now_iso(),
    })


def read_heartbeat(root: Path, component: str) -> dict[str, Any] | None:
    path = heartbeat_path(root, component)
    if not path.exists():
        return None
    try:
        value = read_json_file(path, None)
    except SupervisionError:
        return None
    if not isinstance(value, dict) or value.get("component") != component:
        return None
    return value


def heartbeat_age(root: Path, component: str, now: float | None = None) -> float | None:
    """Age of the last heartbeat in seconds; None when no heartbeat exists."""
    beat = read_heartbeat(root, component)
    if beat is None:
        return None
    stamp = ts_from_iso(beat.get("at"))
    if stamp is None:
        return None
    current = time_now() if now is None else now
    return max(0.0, current - stamp)


# ---------------------------------------------------------------------------
# Single-instance locks
# ---------------------------------------------------------------------------

def try_lock(path: Path) -> Any:
    """Acquire a non-blocking exclusive lock; returns an open stream or None."""
    if path.is_symlink():
        raise SupervisionError(f"Файл блокировки {path.name} не должен быть symlink.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    stream = os.fdopen(descriptor, "a+", encoding="utf-8")
    try:
        os.fchmod(stream.fileno(), 0o600)
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        stream.close()
        return None
    return stream


def release_lock(stream: Any) -> None:
    if stream is None:
        return
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


# ---------------------------------------------------------------------------
# Notification deduplication
# ---------------------------------------------------------------------------

def should_notify(root: Path, event: str, now: float,
                  min_interval: float | None = None) -> bool:
    """Record a notification decision for *event*; True when it should be sent.

    Deduplication state is persisted so restart loops cannot spam Telegram.
    """
    if not isinstance(event, str) or not event:
        raise SupervisionError("Некорректный тип события уведомления.")
    interval = DEFAULT_NOTIFY_INTERVALS.get(event, 300.0)
    if min_interval is not None:
        interval = float(min_interval)
    directory = supervision_dir(root)
    lock_path = directory / NOTIFICATIONS_LOCK
    data_path = directory / NOTIFICATIONS_FILE
    with locked_file(lock_path):
        try:
            data = read_json_file(data_path, {"schema_version": SCHEMA_VERSION, "events": {}})
        except SupervisionError:
            data = {"schema_version": SCHEMA_VERSION, "events": {}}
        if not isinstance(data, dict) or not isinstance(data.get("events"), dict):
            data = {"schema_version": SCHEMA_VERSION, "events": {}}
        events = data["events"]
        last = events.get(event)
        last_ts = last if isinstance(last, (int, float)) else None
        if last_ts is not None and now - last_ts < interval:
            return False
        events[event] = now
        write_json_file(data_path, data)
        return True


def _rollback_undelivered_notification(root: Path, event: str, stamp: float) -> None:
    """Remove a dedup stamp only if it still belongs to *this* failed attempt."""
    directory = supervision_dir(root)
    lock_path = directory / NOTIFICATIONS_LOCK
    data_path = directory / NOTIFICATIONS_FILE
    with locked_file(lock_path):
        try:
            data = read_json_file(data_path, {"schema_version": SCHEMA_VERSION, "events": {}})
        except SupervisionError:
            return
        if not isinstance(data, dict) or not isinstance(data.get("events"), dict):
            return
        current = data["events"].get(event)
        if isinstance(current, (int, float)) and not isinstance(current, bool) and current == stamp:
            data["events"].pop(event, None)
            write_json_file(data_path, data)


# ---------------------------------------------------------------------------
# Read-only autonomy status (CLI + Telegram)
# ---------------------------------------------------------------------------

def _task_counts(root: Path) -> dict[str, int]:
    counts = {"queue": 0, "running": 0, "paused": 0, "attention": 0, "total": 0,
              "corrupt": 0}
    try:
        from ai_team.task_store import TaskStore
        store = TaskStore(root)
        items = store.list()
    except Exception:  # noqa: BLE001 — status must never crash the panel
        return counts
    for item in items:
        status = item.get("status")
        counts["total"] += 1
        if status in TASK_QUEUE_STATUSES:
            counts["queue"] += 1
        elif status in TASK_RUNNING_STATUSES:
            counts["running"] += 1
        elif status in TASK_PAUSED_STATUSES:
            counts["paused"] += 1
        elif status in TASK_ATTENTION_STATUSES:
            counts["attention"] += 1
    counts["corrupt"] = len(getattr(store, "last_list_errors", []) or [])
    return counts


def collect_autonomy_status(root: Path, now: float | None = None) -> dict[str, Any]:
    """Snapshot of the autonomous system: supervisor, components, tasks, alerts."""
    current = time_now() if now is None else now
    state_error = ""
    try:
        directory = supervision_dir(root)
    except (SupervisionError, OSError) as exc:
        # Read-only status must still work for Telegram/CLI even when a state
        # directory component is a symlink or cannot be created/checked.
        directory = supervision_dir_path(root)
        state_error = f"{type(exc).__name__}: {str(exc)[:160]}"
    state = default_state()
    if not state_error:
        try:
            state = SupervisorStateStore(root).load()
        except (SupervisionError, OSError) as exc:
            state = default_state()
            state_error = f"{type(exc).__name__}: {str(exc)[:160]}"

    supervisor_record = dict(state.get("supervisor") or {})
    supervisor_pid = supervisor_record.get("pid")
    supervisor_alive = process_matches(supervisor_pid, supervisor_record.get("identity"))
    supervisor_lock_free = False
    if not state_error:
        try:
            lock_stream = try_lock(directory / SUPERVISOR_LOCK)
        except (SupervisionError, OSError):
            lock_stream = None
        else:
            supervisor_lock_free = lock_stream is not None
            release_lock(lock_stream)

    components: dict[str, Any] = {}
    active_processes = 0
    intervention = False
    desired = state.get("desired", "running")
    for name, record in sorted((state.get("components") or {}).items()):
        if not isinstance(record, dict):
            continue
        pid = record.get("pid")
        identity = record.get("identity")
        alive = process_matches(pid, identity)
        age = heartbeat_age(root, name, current)
        status = str(record.get("status", "unknown"))
        next_retry_ts = ts_from_iso(record.get("next_retry_at"))
        needs_attention = status in {
            "intervention_required", "waiting_budget", "stuck",
        } or (desired == "running" and status == "running" and not alive)
        heartbeat_stale = False
        if alive and status == "running":
            if age is None:
                started_ts = ts_from_iso(record.get("started_at"))
                # Mirror Supervisor._tick grace period for a fresh start.
                heartbeat_stale = (
                    started_ts is None
                    or (current - started_ts) > DEFAULT_HANG_THRESHOLD_SECONDS
                )
            else:
                heartbeat_stale = age > DEFAULT_HANG_THRESHOLD_SECONDS
        intervention = intervention or needs_attention
        if alive:
            active_processes += 1
        components[name] = {
            "status": status,
            "alive": alive,
            "pid": pid if alive else None,
            "heartbeat_age_seconds": None if age is None else round(age, 1),
            "heartbeat_stale": heartbeat_stale,
            "restart_count": int(record.get("restart_count", 0) or 0),
            "last_exit_reason": str(record.get("last_exit_reason") or ""),
            "last_exit_at": record.get("last_exit_at"),
            "last_error": str(record.get("last_error") or ""),
            "next_retry_at": record.get("next_retry_at"),
            "next_retry_in_seconds": None if next_retry_ts is None
            else max(0.0, round(next_retry_ts - current, 1)),
            "needs_attention": needs_attention,
        }
    if supervisor_alive:
        active_processes += 1

    tasks = _task_counts(root)
    intervention = intervention or tasks["attention"] > 0
    return {
        "desired": desired,
        "supervisor": {
            "alive": supervisor_alive,
            "pid": supervisor_pid if supervisor_alive else None,
            "started_at": supervisor_record.get("started_at"),
            "stopped_at": supervisor_record.get("stopped_at"),
            "instance_starts": int(supervisor_record.get("instance_starts", 0) or 0),
            "lock_free": supervisor_lock_free,
        },
        "components": components,
        "active_processes": active_processes,
        "tasks": tasks,
        "intervention_required": intervention,
        "state_error": state_error,
        "state_directory": str(directory),
        "observed_at": iso_from_ts(current),
    }
