"""Worker leases: detect orphaned workers and safely release stale leases.

A lease records which process currently owns the execution of a task.  Leases
complement the orchestrator's ``task-<id>.lock`` flock:

- a lease with a dead (or PID-reused) owner is *stale* and may be reclaimed;
- a lease with a live owner is never touched, so two executors can never run
  the same task concurrently;
- leases are persisted atomically and survive process crashes, which lets the
  Dispatcher detect orphaned workers after a restart.

This module also exposes ``hold_task_lock`` which uses the *same* lock file and
flock semantics as ``.codex/tools/ai_team_orchestrator.py`` so cross-process
mutual exclusion stays intact.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ai_team.supervision import (
    SupervisionError,
    iso_from_ts,
    pid_identity,
    process_matches,
    read_json_file,
    supervision_dir,
    time_now,
    write_json_file,
)

LEASE_SCHEMA_VERSION = 1
LEASE_TTL_SECONDS = 300.0
TASK_ID_RE = re.compile(r"^[a-f0-9]{10}$")
# Serializes read-check-write cycles on a single lease.  Without it two
# executors can both observe "no lease" and both write one, so the lease no
# longer prevents duplicate execution (see the concurrency regression test).
MUTATION_LOCK_NAME = ".mutations.lock"


class LeaseError(RuntimeError):
    """Base error for lease operations."""


class LeaseHeldError(LeaseError):
    """A live owner already holds the lease for this task."""


def leases_dir(root: Path) -> Path:
    directory = supervision_dir(root) / "leases"
    if directory.is_symlink():
        raise LeaseError("Каталог lease не должен быть symlink.")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def lease_path(root: Path, task_id: str) -> Path:
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise LeaseError("Некорректный ID задачи для lease.")
    return leases_dir(root) / f"{task_id}.json"


@contextmanager
def _mutations_lock(root: Path) -> Iterator[None]:
    """Exclusive flock serializing check-and-write cycles for all leases.

    ``acquire_lease``/``release_lease``/``refresh_lease``/read-modify-write
    the lease file.  Without this lock two executors can both observe "no
    lease" and both create one, defeating the single-owner guarantee.
    """
    lock_path = leases_dir(root) / MUTATION_LOCK_NAME
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def read_lease(root: Path, task_id: str) -> dict[str, Any] | None:
    path = lease_path(root, task_id)
    if not path.exists():
        return None
    try:
        value = read_json_file(path, None)
    except SupervisionError:
        return None
    if not isinstance(value, dict) or value.get("task_id") != task_id:
        return None
    return value


def lease_owner_alive(lease: dict[str, Any] | None) -> bool:
    if not isinstance(lease, dict):
        return False
    return process_matches(lease.get("pid"), lease.get("identity"))


def lease_active(root: Path, task_id: str) -> bool:
    """True when a live process currently owns the task lease."""
    return lease_owner_alive(read_lease(root, task_id))


def acquire_lease(root: Path, task_id: str, stage: str = "",
                  pid: int | None = None, identity: str | None = None) -> dict[str, Any]:
    """Take the lease for *task_id*; refuses when a live foreign owner holds it."""
    owner_pid = os.getpid() if pid is None else int(pid)
    owner_identity = pid_identity(owner_pid) if identity is None else identity
    with _mutations_lock(root):
        existing = read_lease(root, task_id)
        if (existing is not None and existing.get("pid") != owner_pid
                and lease_owner_alive(existing)):
            raise LeaseHeldError(
                f"Задача {task_id} уже выполняется процессом {existing.get('pid')}."
            )
        lease = {
            "schema_version": LEASE_SCHEMA_VERSION,
            "task_id": task_id,
            "pid": owner_pid,
            "identity": owner_identity,
            "stage": str(stage)[:40],
            "acquired_at": iso_from_ts(time_now()),
            "heartbeat_at": iso_from_ts(time_now()),
        }
        write_json_file(lease_path(root, task_id), lease)
        return lease


def refresh_lease(root: Path, task_id: str, pid: int | None = None, *,
                  identity: str | None = None) -> None:
    owner_pid = os.getpid() if pid is None else int(pid)
    with _mutations_lock(root):
        lease = read_lease(root, task_id)
        if lease is None or lease.get("pid") != owner_pid:
            return
        if identity is not None and lease.get("identity") != identity:
            # A recycled PID must not refresh a lease it no longer owns (#179).
            return
        lease["heartbeat_at"] = iso_from_ts(time_now())
        write_json_file(lease_path(root, task_id), lease)


def release_lease(root: Path, task_id: str, pid: int | None = None, *,
                  identity: str | None = None,
                  acquired_at: str | None = None) -> bool:
    """Release the lease; refuses to drop a lease owned by another live process.

    With *identity* and/or *acquired_at* the stored record must still equal the
    observed owner: a recycled PID or a re-acquired lease is never deleted (#179).
    """
    owner_pid = os.getpid() if pid is None else int(pid)
    with _mutations_lock(root):
        path = lease_path(root, task_id)
        lease = read_lease(root, task_id)
        if lease is None:
            return False
        if identity is not None:
            if lease.get("identity") != identity or lease.get("pid") != owner_pid:
                return False
        elif lease.get("pid") != owner_pid and lease_owner_alive(lease):
            return False
        if acquired_at is not None and lease.get("acquired_at") != acquired_at:
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        return True


def release_recorded_lease(root: Path, task_id: str, lease: dict[str, Any]) -> bool:
    """Release exactly the observed lease record (pid + identity + acquired_at #179)."""
    if not isinstance(lease, dict):
        return False
    lease_pid = lease.get("pid")
    if isinstance(lease_pid, bool) or not isinstance(lease_pid, int):
        return False
    return release_lease(
        root, task_id, pid=lease_pid,
        identity=lease.get("identity"),
        acquired_at=lease.get("acquired_at"),
    )


def scan_leases(root: Path) -> list[dict[str, Any]]:
    directory = leases_dir(root)
    found: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            value = read_json_file(path, None)
        except SupervisionError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def reclaim_stale_leases(root: Path, now: float | None = None) -> list[dict[str, Any]]:
    """Remove leases whose owner process is dead; live owners are untouched.

    Returns the reclaimed (stale) lease records.  A lease whose owner is alive
    but has a stale heartbeat is *not* reclaimed — the owner may be hung, and
    touching it could allow a second executor; hung owners are handled by the
    Supervisor's hang detection instead.
    """
    del now  # reserved for future TTL-based policies; owner liveness is authoritative
    reclaimed: list[dict[str, Any]] = []
    with _mutations_lock(root):
        for lease in scan_leases(root):
            if lease_owner_alive(lease):
                continue
            path = lease_path(root, str(lease.get("task_id", ""))) if TASK_ID_RE.fullmatch(
                str(lease.get("task_id", ""))) else None
            if path is None:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            reclaimed.append(lease)
    return reclaimed


def orchestrator_state_dir(root: Path) -> Path:
    """Same directory as the orchestrator's ``state_dir`` (lock compatibility)."""
    project = root.expanduser().resolve()
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:20]
    path = base / "ai-team" / "orchestrator" / digest
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise LeaseError("Каталог состояния оркестратора не должен быть symlink.")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def task_lock_path(root: Path, task_id: str) -> Path:
    if not TASK_ID_RE.fullmatch(task_id):
        raise LeaseError("Некорректный ID задачи.")
    return orchestrator_state_dir(root) / f"task-{task_id}.lock"


def task_lock_busy(root: Path, task_id: str) -> bool:
    """True when another live process holds the orchestrator task lock."""
    path = task_lock_path(root, task_id)
    if path.is_symlink():
        raise LeaseError("Файл блокировки задачи не должен быть symlink.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    stream = os.fdopen(descriptor, "a+", encoding="utf-8")
    try:
        os.fchmod(stream.fileno(), 0o600)
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        stream.close()


@contextmanager
def hold_task_lock(root: Path, task_id: str) -> Iterator[bool]:
    """Hold the orchestrator task lock; yields False when it is already busy."""
    path = task_lock_path(root, task_id)
    if path.is_symlink():
        raise LeaseError("Файл блокировки задачи не должен быть symlink.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    stream = os.fdopen(descriptor, "a+", encoding="utf-8")
    acquired = False
    try:
        os.fchmod(stream.fileno(), 0o600)
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()
        else:
            stream.close()
