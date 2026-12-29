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

Lease schema v2 records the *runner* (pid + starttime + pgid) that actually
executes the task, not only the dispatcher parent. That makes a live runner
visible after a dispatcher crash and prevents reclaiming/interrupting it. A
record with no live worker/parent but a live process in its process group (or
a fresh spawn window before the runner attaches) is "ambiguous": it is held
and alerted, never reclaimed or turned into an interruption. v1 records (parent
pid only) are read as worker-owned and get a short ambiguity grace.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ai_team import process_reaper
from ai_team.supervision import (
    SupervisionError,
    iso_from_ts,
    pid_identity,
    process_matches,
    read_json_file,
    supervision_dir,
    time_now,
    ts_from_iso,
    write_json_file,
)

LEASE_SCHEMA_VERSION = 2
LEASE_TTL_SECONDS = 300.0
# v1 leases predate worker ownership: they carry only the dispatcher pid, so a
# dead owner cannot be distinguished from a live pre-lock runner. Hold such a
# record for a grace window instead of reclaiming/interrupting it blind.
LEASE_LEGACY_GRACE_SECONDS = 60.0
# Between acquire_lease (spawn claim) and the runner attaching, the lease has
# no runner pid. A dead parent in that window is ambiguous for this long.
LEASE_SPAWN_GRACE_SECONDS = 30.0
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
    """True when the process that executes the task (runner, else owner) lives."""
    info = lease_worker(lease)
    if info is not None:
        return process_matches(info[0], info[1])
    if not isinstance(lease, dict):
        return False
    if _lease_kind(lease) == "spawn":
        # Spawn window: the dispatcher parent is alive and will attach/release.
        return process_matches(lease.get("pid"), lease.get("identity"))
    return False


def _lease_kind(lease: dict[str, Any]) -> str:
    kind = lease.get("lease_kind")
    return kind if kind in {"spawn", "worker"} else "worker"


def lease_kind(lease: dict[str, Any] | None) -> str:
    """Public "spawn" | "worker" classification (v1 legacy = worker)."""
    return _lease_kind(lease) if isinstance(lease, dict) else "worker"


def _safe_pgid(pid: int) -> int | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return None
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def lease_worker(
    lease: dict[str, Any] | None,
) -> tuple[int, str | None, int | None] | None:
    """(pid, starttime, pgid) of the process that actually executes the task.

    For a spawn-owned lease this is the attached runner; before the runner
    attaches (spawn window) it is None — the dispatcher parent is only a
    transient claim, never a worker.
    """
    if not isinstance(lease, dict):
        return None
    if _lease_kind(lease) == "spawn":
        runner_pid = lease.get("runner_pid")
        if isinstance(runner_pid, int) and not isinstance(runner_pid, bool):
            return (runner_pid, lease.get("runner_starttime"), lease.get("runner_pgid"))
        return None
    pid = lease.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool):
        return (pid, lease.get("identity"), lease.get("parent_pgid") or lease.get("runner_pgid"))
    return None


def _lease_age_seconds(lease: dict[str, Any], now: float) -> float:
    stamp = ts_from_iso(lease.get("heartbeat_at") or lease.get("acquired_at"))
    if stamp is None:
        return float("inf")
    return max(0.0, now - stamp)


def _schema_version(lease: dict[str, Any]) -> int:
    try:
        return int(lease.get("schema_version") or 1)
    except (TypeError, ValueError):
        return 1  # corrupt/unknown record is treated as the conservative legacy form


def _classify_lease(lease: dict[str, Any] | None, now: float) -> str:
    """Classify a lease record: "none" | "active" | "stale" | "ambiguous".

    active   — a live worker (or a live dispatcher spawn claim) owns it;
    stale    — no live worker/parent and no evidence of a live process in the
               recorded group: safe to reclaim and treat the stage as orphaned;
    ambiguous — the owner is gone but a live process in the recorded group (or
               a fresh spawn window) could still be the worker: never reclaim,
               never mark interrupted; hold and alert instead.
    """
    if not isinstance(lease, dict):
        return "none"
    kind = _lease_kind(lease)
    parent_alive = process_matches(lease.get("pid"), lease.get("identity"))
    worker = lease_worker(lease)
    worker_alive = worker is not None and process_matches(worker[0], worker[1])
    if worker_alive:
        return "active"
    if kind == "spawn":
        if parent_alive:
            # Dispatcher alive: it owns the spawn claim and will attach/release.
            return "active"
        pgid = lease.get("runner_pgid") or lease.get("parent_pgid")
        if pgid is not None and process_reaper.group_members(int(pgid)):
            return "ambiguous"
        # A recorded but dead runner with a clean group is a real orphan; only
        # the unattached spawn window keeps the grace.
        if worker is None and _lease_age_seconds(lease, now) < LEASE_SPAWN_GRACE_SECONDS:
            return "ambiguous"
        return "stale"
    # worker-owned (v1 legacy included)
    if parent_alive:
        return "active"
    pgid = lease.get("parent_pgid") or lease.get("runner_pgid")
    if pgid is not None and process_reaper.group_members(int(pgid)):
        # A live process in the worker group may still be executing (child or
        # grandchild); do not reclaim or interrupt blind.
        return "ambiguous"
    if _schema_version(lease) < 2:
        # v1 has no recorded group: hold for the grace before assuming dead.
        if _lease_age_seconds(lease, now) < LEASE_LEGACY_GRACE_SECONDS:
            return "ambiguous"
    return "stale"


def lease_state(root: Path, task_id: str) -> str:
    """"none" | "active" | "stale" | "ambiguous" for the task's lease."""
    lease = read_lease(root, task_id)
    if lease is None:
        return "none"
    return _classify_lease(lease, time_now())


def attach_runner_lease(root: Path, task_id: str, token: str, *,
                        pid: int, identity: str | None,
                        pgid: int | None) -> bool:
    """Attach the runner pid/starttime to a spawn-owned lease (v2 handshake).

    The dispatcher writes the lease before Popen and passes ``token`` to the
    child; the child attaches as its first act and the parent attaches right
    after Popen. Either side wins, the other is idempotent. A different live
    runner (or a re-acquired lease with another token) is refused.
    """
    if not isinstance(token, str) or not token:
        return False
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    with _mutations_lock(root):
        lease = read_lease(root, task_id)
        if lease is None or lease.get("spawn_token") != token:
            return False
        if _lease_kind(lease) != "spawn":
            return False
        current = lease.get("runner_pid")
        if isinstance(current, int) and not isinstance(current, bool) and current != pid:
            if process_matches(current, lease.get("runner_starttime")):
                return False  # another live runner owns the lease
        if current == pid and lease.get("runner_starttime") == identity:
            lease["heartbeat_at"] = iso_from_ts(time_now())
            write_json_file(lease_path(root, task_id), lease)
            return True
        lease["schema_version"] = LEASE_SCHEMA_VERSION
        lease["runner_pid"] = pid
        lease["runner_starttime"] = identity
        lease["runner_pgid"] = pgid
        lease["heartbeat_at"] = iso_from_ts(time_now())
        write_json_file(lease_path(root, task_id), lease)
        return True


def lease_active(root: Path, task_id: str) -> bool:
    """True when a live process currently owns the task lease."""
    return lease_owner_alive(read_lease(root, task_id))


def acquire_lease(root: Path, task_id: str, stage: str = "",
                  pid: int | None = None, identity: str | None = None, *,
                  runner_pid: int | None = None,
                  runner_starttime: str | None = None,
                  runner_pgid: int | None = None,
                  owner: str = "self") -> dict[str, Any]:
    """Take the lease for *task_id*; refuses when a live foreign owner holds it.

    ``owner="spawn"`` is the Dispatcher handing the task to a runner: the
    record is a spawn claim (parent = this process) until ``attach_runner_lease``
    records the runner. ``owner="self"`` (default) is a worker owning its own
    lease; its pid/identity is the worker.
    """
    owner_pid = os.getpid() if pid is None else int(pid)
    owner_identity = pid_identity(owner_pid) if identity is None else identity
    lease_kind = "spawn" if owner == "spawn" else "worker"
    if runner_pgid is None and runner_pid is not None:
        runner_pgid = _safe_pgid(int(runner_pid))
    with _mutations_lock(root):
        existing = read_lease(root, task_id)
        existing_worker = lease_worker(existing)
        different_owner = (
            existing is not None
            and (existing.get("pid") != owner_pid
                 or (lease_kind == "spawn"
                     and existing.get("lease_kind") != "spawn"))
        )
        live_worker = (
            existing_worker is not None
            and process_matches(existing_worker[0], existing_worker[1])
        )
        if different_owner and live_worker:
            raise LeaseHeldError(
                f"Задача {task_id} уже выполняется процессом {existing_worker[0]}."
            )
        lease = {
            "schema_version": LEASE_SCHEMA_VERSION,
            "task_id": task_id,
            "pid": owner_pid,
            "identity": owner_identity,
            "parent_pid": owner_pid,
            "parent_starttime": owner_identity,
            "parent_pgid": _safe_pgid(owner_pid),
            "lease_kind": lease_kind,
            "runner_pid": runner_pid,
            "runner_starttime": runner_starttime,
            "runner_pgid": runner_pgid,
            "stage": str(stage)[:40],
            "acquired_at": iso_from_ts(time_now()),
            "heartbeat_at": iso_from_ts(time_now()),
            "spawn_token": uuid.uuid4().hex,
        }
        write_json_file(lease_path(root, task_id), lease)
        return lease


def refresh_lease(root: Path, task_id: str, pid: int | None = None, *,
                  identity: str | None = None,
                  runner_pid: int | None = None,
                  runner_starttime: str | None = None) -> None:
    """Refresh the heartbeat; verify the owner and (for spawn leases) the runner.

    A recycled PID or a runner that has since died must not refresh the lease
    (#179 and the runner-ownership change).
    """
    owner_pid = os.getpid() if pid is None else int(pid)
    with _mutations_lock(root):
        lease = read_lease(root, task_id)
        if lease is None or lease.get("pid") != owner_pid:
            return
        if identity is not None and lease.get("identity") != identity:
            # A recycled PID must not refresh a lease it no longer owns (#179).
            return
        if runner_pid is not None:
            runner_pid = int(runner_pid)
            if lease.get("runner_pid") != runner_pid:
                return
            if runner_starttime is not None and lease.get("runner_starttime") != runner_starttime:
                return
            if not process_matches(runner_pid, runner_starttime):
                return
        lease["heartbeat_at"] = iso_from_ts(time_now())
        write_json_file(lease_path(root, task_id), lease)


def release_lease(root: Path, task_id: str, pid: int | None = None, *,
                  identity: str | None = None,
                  acquired_at: str | None = None,
                  runner_pid: int | None = None,
                  runner_starttime: str | None = None) -> bool:
    """Release the lease; refuses to drop a lease owned by another live process.

    With *identity* and/or *acquired_at* the stored record must still equal the
    observed owner: a recycled PID or a re-acquired lease is never deleted (#179).
    For a spawn-owned lease the runner identity must be supplied when the lease
    already has a runner, so a dead dispatcher cannot delete a live runner's
    lease.
    """
    owner_pid = os.getpid() if pid is None else int(pid)
    with _mutations_lock(root):
        path = lease_path(root, task_id)
        lease = read_lease(root, task_id)
        if lease is None:
            return False
        if _lease_kind(lease) == "spawn" and lease.get("runner_pid") is not None \
                and runner_pid is None:
            return False
        if runner_pid is not None:
            runner_pid = int(runner_pid)
            if lease.get("runner_pid") != runner_pid:
                return False
            if runner_starttime is not None and lease.get("runner_starttime") != runner_starttime:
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
        runner_pid=lease.get("runner_pid"),
        runner_starttime=lease.get("runner_starttime"),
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
    """Remove leases that are provably stale; live/ambiguous owners stay.

    A lease is stale only when it has no live worker/parent and no live process
    in its recorded process group (and, for v1/legacy or a fresh spawn window,
    the ambiguity grace has expired). A live pre-lock runner or a live
    grandchild therefore never gets its lease reclaimed under this change.
    """
    reclaimed: list[dict[str, Any]] = []
    now = time_now() if now is None else now
    with _mutations_lock(root):
        for lease in scan_leases(root):
            if _classify_lease(lease, now) != "stale":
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
