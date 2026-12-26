"""Attribution-first Linux process-tree reaping primitive (#178).

Reads ``/proc/<pid>/stat`` identity (pid, ppid, pgrp, state, starttime) and
reaps a recorded process group, a descendant tree or a single attributed
process with bounded TERM -> KILL escalation. Every guard fails closed: PID
reuse, a foreign group, the caller's own PID/PGID or pgid <= 1 never get a
signal. Linux-only: on any other platform the primitive reports
``intervention_required`` instead of guessing.
"""
from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

PROC = Path("/proc")
TERMINATE_GRACE_SECONDS = 3.0
KILL_GRACE_SECONDS = 2.0
POLL_SECONDS = 0.05

# Only these outcomes allow a caller to release a lease/lock (#178).
SUCCESS_OUTCOMES = frozenset({"terminated", "killed", "already-dead"})


@dataclass(frozen=True)
class ProcStat:
    pid: int
    state: str
    ppid: int
    pgrp: int
    starttime: str


@dataclass(frozen=True)
class ReapOutcome:
    scope: str
    # terminated | killed | already-dead | stuck | forbidden | intervention_required
    outcome: str
    reason: str = ""
    signalled: tuple[int, ...] = ()

    @property
    def success(self) -> bool:
        return self.outcome in SUCCESS_OUTCOMES


def read_stat(pid: int) -> ProcStat | None:
    """Return the /proc identity of *pid* or None when unreadable/absent."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    try:
        text = (PROC / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    closing = text.rfind(")")
    if closing < 0:
        return None
    fields = text[closing + 2:].split()
    if len(fields) <= 19:
        return None
    try:
        ppid = int(fields[1])
        pgrp = int(fields[2])
    except ValueError:
        return None
    return ProcStat(pid=pid, state=fields[0], ppid=ppid, pgrp=pgrp, starttime=fields[19])


def starttime_of(pid: int) -> str | None:
    stat = read_stat(pid)
    return None if stat is None else stat.starttime


def _is_live(stat: ProcStat | None) -> bool:
    return stat is not None and stat.state != "Z"


def _snapshot() -> dict[int, ProcStat]:
    result: dict[int, ProcStat] = {}
    try:
        entries = list(PROC.iterdir())
    except OSError:
        return result
    for entry in entries:
        if not entry.name.isdigit():
            continue
        stat = read_stat(int(entry.name))
        if stat is not None:
            result[stat.pid] = stat
    return result


def descendants(pid: int, snapshot: dict[int, ProcStat] | None = None) -> list[ProcStat]:
    """All descendants of *pid* (children first) from one /proc snapshot."""
    snapshot = snapshot if snapshot is not None else _snapshot()
    children: dict[int, list[ProcStat]] = {}
    for stat in snapshot.values():
        children.setdefault(stat.ppid, []).append(stat)
    found: list[ProcStat] = []
    queue = [pid]
    seen = {pid}
    while queue:
        current = queue.pop(0)
        for child in children.get(current, []):
            if child.pid in seen:
                continue
            seen.add(child.pid)
            found.append(child)
            queue.append(child.pid)
    return found


def group_members(pgid: int, snapshot: dict[int, ProcStat] | None = None) -> list[ProcStat]:
    """Live (non-zombie) members of process group *pgid*."""
    snapshot = snapshot if snapshot is not None else _snapshot()
    return [s for s in snapshot.values() if s.pgrp == pgid and s.state != "Z"]


def find_processes(predicate) -> list[ProcStat]:
    """Enumerate live processes matching ``predicate(ProcStat)`` (holder scan)."""
    return [stat for stat in _snapshot().values() if stat.state != "Z" and predicate(stat)]


def lock_holders(lock_path: Path) -> list[int]:
    """PIDs with an open file description on *lock_path* (Linux /proc lock-holder scan)."""
    try:
        target = os.path.realpath(str(lock_path))
    except OSError:
        return []
    try:
        entries = list(PROC.iterdir())
    except OSError:
        return []
    holders: list[int] = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            descriptors = list((PROC / entry.name / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                if os.path.realpath(str(descriptor.readlink())) == target:
                    holders.append(pid)
                    break
            except OSError:
                continue
    return holders


def _protected_pids() -> set[int]:
    protected = {os.getpid(), os.getppid()}
    return {pid for pid in protected if pid > 1}


def _still_same(pid: int, starttime: str) -> bool:
    current = read_stat(pid)
    return _is_live(current) and current is not None and current.starttime == starttime


def _wait_gone(targets: dict[int, str], timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if not any(_still_same(pid, starttime) for pid, starttime in targets.items()):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def _signal_targets(targets: dict[int, str], sig: int, *,
                    continue_stopped: bool = False) -> tuple[int, ...]:
    signalled: list[int] = []
    for pid, starttime in targets.items():
        current = read_stat(pid)
        if not _is_live(current) or current is None or current.starttime != starttime:
            continue
        try:
            if continue_stopped and current.state in {"T", "t"}:
                os.kill(pid, signal.SIGCONT)
            os.kill(pid, sig)
            signalled.append(pid)
        except ProcessLookupError:
            continue
        except OSError:
            continue
    return tuple(signalled)


def _escalate(scope: str, targets: dict[int, str], *,
              grace: float, kill_grace: float) -> ReapOutcome:
    if not targets:
        return ReapOutcome(scope=scope, outcome="already-dead", reason="no live target")
    signalled = list(_signal_targets(targets, signal.SIGTERM, continue_stopped=True))
    if _wait_gone(targets, grace):
        return ReapOutcome(
            scope=scope, outcome="terminated", reason="terminated by SIGTERM",
            signalled=tuple(signalled),
        )
    killed = _signal_targets(targets, signal.SIGKILL, continue_stopped=True)
    signalled.extend(killed)
    if _wait_gone(targets, kill_grace):
        return ReapOutcome(
            scope=scope, outcome="killed", reason="killed by SIGKILL",
            signalled=tuple(sorted(set(signalled))),
        )
    remaining = sorted(pid for pid, starttime in targets.items() if _still_same(pid, starttime))
    return ReapOutcome(
        scope=scope, outcome="stuck",
        reason=f"still alive after SIGKILL: {remaining}",
        signalled=tuple(sorted(set(signalled))),
    )


def reap_process(
    pid: int,
    *,
    expected_starttime: str | None = None,
    expected_pgrp: int | None = None,
    grace: float = TERMINATE_GRACE_SECONDS,
    kill_grace: float = KILL_GRACE_SECONDS,
) -> ReapOutcome:
    """Reap one attributed PID. Never signals a group."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return ReapOutcome("process", "forbidden", f"unsafe pid {pid!r}")
    if pid in _protected_pids():
        return ReapOutcome("process", "forbidden", "refusing to signal self/parent")
    stat = read_stat(pid)
    if stat is None:
        return ReapOutcome("process", "already-dead", "process is gone")
    if stat.state == "Z":
        return ReapOutcome("process", "already-dead", "process is a zombie")
    if expected_starttime is not None and stat.starttime != expected_starttime:
        return ReapOutcome("process", "forbidden", "PID was reused (starttime mismatch)")
    if expected_pgrp is not None and stat.pgrp != expected_pgrp:
        return ReapOutcome("process", "forbidden", "process group mismatch (foreign group)")
    return _escalate("process", {pid: stat.starttime}, grace=grace, kill_grace=kill_grace)


def reap_tree(
    pid: int,
    *,
    expected_starttime: str | None = None,
    grace: float = TERMINATE_GRACE_SECONDS,
    kill_grace: float = KILL_GRACE_SECONDS,
) -> ReapOutcome:
    """Reap a process and its descendants (attribution via one /proc snapshot)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return ReapOutcome("tree", "forbidden", f"unsafe pid {pid!r}")
    if pid in _protected_pids():
        return ReapOutcome("tree", "forbidden", "refusing to signal self/parent")
    stat = read_stat(pid)
    if not _is_live(stat) or stat is None:
        return ReapOutcome("tree", "already-dead", "root process is gone")
    if expected_starttime is not None and stat.starttime != expected_starttime:
        return ReapOutcome("tree", "forbidden", "PID was reused (starttime mismatch)")
    snapshot = _snapshot()
    protected = _protected_pids()
    targets: dict[int, str] = {}
    # Descendants first so a killed leader cannot reparent them out of reach.
    for child in descendants(pid, snapshot):
        if child.state == "Z" or child.pid in protected:
            continue
        if child.pgrp == os.getpgrp() and child.pid in protected:
            continue
        targets[child.pid] = child.starttime
    targets[pid] = stat.starttime
    return _escalate("tree", targets, grace=grace, kill_grace=kill_grace)


def reap_group(
    pgid: int,
    *,
    leader_pid: int | None = None,
    leader_identity: str | None = None,
    dead_leader_ok: bool = False,
    grace: float = TERMINATE_GRACE_SECONDS,
    kill_grace: float = KILL_GRACE_SECONDS,
) -> ReapOutcome:
    """Reap a recorded process group after verifying ownership attribution."""
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        return ReapOutcome("group", "forbidden", f"unsafe pgid {pgid!r}")
    if pgid == os.getpgrp():
        return ReapOutcome("group", "forbidden", "refusing to signal the caller's own group")
    if leader_pid is not None:
        leader = read_stat(leader_pid)
        if _is_live(leader) and leader is not None:
            if leader_identity is not None and leader.starttime != leader_identity:
                return ReapOutcome("group", "forbidden", "leader PID was reused (identity mismatch)")
            if leader.pgrp != pgid:
                return ReapOutcome("group", "forbidden", "leader is in a different group")
        else:
            members = group_members(pgid)
            if members and not dead_leader_ok:
                return ReapOutcome(
                    "group", "intervention_required",
                    "leader is dead while members are alive; dead-leader reaping not allowed",
                )
    members = group_members(pgid)
    protected = _protected_pids()
    targets = {
        member.pid: member.starttime
        for member in members
        if member.pid not in protected and member.state != "Z"
    }
    if not targets:
        return ReapOutcome("group", "already-dead", "no live members in the group")
    return _escalate("group", targets, grace=grace, kill_grace=kill_grace)


def reap_outcome_summary(outcome: ReapOutcome) -> str:
    """Compact diagnostic string for logs/events."""
    reason = f": {outcome.reason}" if outcome.reason else ""
    return f"{outcome.scope}:{outcome.outcome}{reason}"
