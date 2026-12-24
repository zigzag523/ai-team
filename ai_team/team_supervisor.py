"""Task supervision and bounded recovery for the coordinator (schema v1).

This is *task* supervision, distinct from ``ai_team/supervisor.py`` (which
supervises the long-running Dispatcher/Telegram processes).  It observes one
coordinated subtask at a time and decides whether it may safely resume, retry,
be reassigned, or needs a human.

Core rule: absence of activity is not proof of a hang.  Before any recovery the
supervisor requires real evidence: a live process, a held task lock, a lease
owner, worker records, or a checkpoint.  It never kills a process and never
repeats a write with an ambiguous outcome automatically.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

RUNNING = "running"
WAITING = "waiting"
BLOCKED = "blocked"
PAUSED = "paused"
RETRYING = "retrying"
RECOVERING = "recovering"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
UNKNOWN = "unknown"

SUPERVISION_STATES = frozenset(
    {RUNNING, WAITING, BLOCKED, PAUSED, RETRYING, RECOVERING, COMPLETED, FAILED, CANCELLED, UNKNOWN}
)

_TERMINAL_TASK_STATUSES = {
    "reviewed": COMPLETED,
    "changes_required": FAILED,
    "review_incomplete": FAILED,
    "execution_failed": FAILED,
    "review_failed": FAILED,
    "plan_failed": FAILED,
    "cancelled": CANCELLED,
}
_PAUSED_TASK_STATUSES = {"interrupted", "quota_paused", "router_paused"}

PERMANENT_MARKERS = (
    "billing",
    "http 402",
    "uncertain_result",
    "router_stop:billing",
    "router_stop:auth",
    "router_stop:router_configuration",
    "key not configured",
    "ключ не настроен",
    "permission denied",
    "branch protection",
)
TEMPORARY_MARKERS = (
    "timeout",
    "timed out",
    "quota",
    "rate limit",
    "http 429",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "connection",
    "temporarily",
    "cooldown",
    "interrupted",
)


@dataclass(frozen=True)
class SupervisorConfig:
    heartbeat_interval_seconds: float = 15.0
    stale_after_seconds: float = 60.0
    hung_after_seconds: float = 900.0
    max_attempts: int = 3
    base_backoff_seconds: float = 60.0
    max_backoff_seconds: float = 3600.0
    grace_seconds: float = 5.0

    def __post_init__(self) -> None:
        if self.heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat interval must be positive")
        if self.stale_after_seconds < self.heartbeat_interval_seconds:
            raise ValueError("stale_after must be >= heartbeat interval")
        if self.hung_after_seconds < self.stale_after_seconds:
            raise ValueError("hung_after must be >= stale_after")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")


@dataclass(frozen=True)
class Heartbeat:
    task_id: str
    agent_id: str | None
    stage: str | None
    state: str
    detail: str
    pid: int | None
    timestamp: float
    seq: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SupervisorView:
    task_id: str
    state: str
    reason: str
    last_heartbeat: float | None
    age_seconds: float | None
    process_alive: bool | None
    evidence: tuple[str, ...]
    checkpoint_available: bool
    recommended_action: str


@dataclass(frozen=True)
class RecoveryPlan:
    task_id: str
    action: str  # none | resume | retry | reassign | manual
    reason: str
    attempt: int
    delay_seconds: float = 0.0
    reassign_to: str | None = None
    safe_to_run: bool = False


class HeartbeatLog:
    """Append-only, durable heartbeat journal with per-task retention.

    A crash may lose the last few heartbeats, never earlier ones.  Malformed
    lines are ignored so one bad record cannot hide the real last heartbeat.
    """

    def __init__(self, directory: Path, *, max_records_per_task: int = 2000):
        self.directory = Path(directory).expanduser().resolve()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / "heartbeats.jsonl"
        self.max_records_per_task = max(10, int(max_records_per_task))
        self._lock = threading.Lock()

    def write(self, heartbeat: Heartbeat) -> Heartbeat:
        import fcntl

        line = json.dumps(heartbeat.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
        with self._lock:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.fchmod(descriptor, 0o600)
                view = memoryview(line.encode("utf-8"))
                while view:
                    written = os.write(descriptor, view)
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        return heartbeat

    def last(self, task_id: str, *, now: float | None = None) -> Heartbeat | None:
        result: Heartbeat | None = None
        try:
            with self.path.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if not isinstance(item, dict) or item.get("task_id") != task_id:
                        continue
                    try:
                        heartbeat = Heartbeat(**item)
                    except (TypeError, ValueError):
                        continue
                    result = heartbeat
        except FileNotFoundError:
            return None
        except OSError:
            return None
        if now is not None and result is not None:
            # A backwards clock must not make a stale heartbeat look fresh.
            if float(result.timestamp) > float(now) + 300:
                return None
        return result

    def history(self, task_id: str, *, limit: int = 50) -> list[Heartbeat]:
        items: list[Heartbeat] = []
        try:
            with self.path.open("r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        item = json.loads(line)
                        heartbeat = Heartbeat(**item)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                    if heartbeat.task_id == task_id:
                        items.append(heartbeat)
        except OSError:
            return []
        return items[-max(1, int(limit)):]

    def compact(self) -> int:
        """Keep the last N records per task; returns removed count."""
        import fcntl

        with self._lock:
            if not self.path.exists():
                return 0
            by_task: dict[str, list[Heartbeat]] = {}
            order: list[str] = []
            try:
                with self.path.open("r", encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            heartbeat = Heartbeat(**json.loads(line))
                        except (json.JSONDecodeError, TypeError, ValueError):
                            continue
                        if heartbeat.task_id not in by_task:
                            order.append(heartbeat.task_id)
                        by_task.setdefault(heartbeat.task_id, []).append(heartbeat)
            except OSError:
                return 0
            kept: list[Heartbeat] = []
            for task_id in order:
                kept.extend(by_task[task_id][-self.max_records_per_task:])
            temporary = self.path.with_suffix(".tmp")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    for heartbeat in kept:
                        stream.write(json.dumps(heartbeat.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                os.chmod(self.path, 0o600)
            except Exception:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return sum(max(0, len(v) - self.max_records_per_task) for v in by_task.values())


class TaskSupervisor:
    def __init__(
        self,
        state_dir: Path,
        *,
        config: SupervisorConfig | None = None,
        clock: Callable[[], float] = time.time,
        pid: int | None = None,
    ):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config = config or SupervisorConfig()
        self._clock = clock
        self._pid = pid or os.getpid()
        self.heartbeats = HeartbeatLog(self.state_dir / "heartbeats")

    def heartbeat(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        stage: str | None = None,
        state: str = RUNNING,
        detail: str = "",
        pid: int | None = None,
    ) -> Heartbeat:
        if state not in SUPERVISION_STATES:
            raise ValueError(f"unknown supervision state: {state}")
        last = self.heartbeats.last(task_id, now=self._clock())
        seq = (last.seq + 1) if last else 1
        heartbeat = Heartbeat(
            task_id=task_id,
            agent_id=agent_id,
            stage=stage,
            state=state,
            detail=detail[:1000],
            pid=pid if pid is not None else self._pid,
            timestamp=self._clock(),
            seq=seq,
        )
        return self.heartbeats.write(heartbeat)

    def classify(
        self,
        task_id: str,
        *,
        process_alive: bool | None,
        task_status: str,
        lock_held: bool = False,
        lease_active: bool = False,
        checkpoint_available: bool = False,
        has_operations: bool = False,
        now: float | None = None,
        attempt: int = 0,
        max_attempts: int | None = None,
    ) -> SupervisorView:
        now = self._clock() if now is None else float(now)
        heartbeat = self.heartbeats.last(task_id, now=now)
        age = None if heartbeat is None else max(0.0, now - float(heartbeat.timestamp))
        evidence: list[str] = []
        if heartbeat is not None:
            evidence.append(f"heartbeat_seq={heartbeat.seq}")
            evidence.append(f"heartbeat_state={heartbeat.state}")
        if process_alive is not None:
            evidence.append(f"process_alive={str(bool(process_alive)).lower()}")
        evidence.append(f"lock_held={str(bool(lock_held)).lower()}")
        evidence.append(f"lease_active={str(bool(lease_active)).lower()}")
        evidence.append(f"checkpoint={str(bool(checkpoint_available)).lower()}")
        evidence.append(f"task_status={task_status}")

        if task_status in _TERMINAL_TASK_STATUSES:
            return SupervisorView(task_id, _TERMINAL_TASK_STATUSES[task_status],
                                 "authoritative task state is terminal",
                                 None if heartbeat is None else float(heartbeat.timestamp), age,
                                 process_alive, tuple(evidence), checkpoint_available, "none")
        if task_status in _PAUSED_TASK_STATUSES or task_status in {"paused", "quota_paused", "router_paused"}:
            action = "resume" if checkpoint_available or task_status in {"interrupted", "paused"} else "manual"
            return SupervisorView(task_id, PAUSED, f"task paused: {task_status}",
                                 None if heartbeat is None else float(heartbeat.timestamp), age,
                                 process_alive, tuple(evidence), checkpoint_available, action)
        if task_status == "retrying":
            return SupervisorView(task_id, RETRYING, "task marked retrying",
                                 None if heartbeat is None else float(heartbeat.timestamp), age,
                                 process_alive, tuple(evidence), checkpoint_available, "retry")
        if task_status == "recovering":
            return SupervisorView(task_id, RECOVERING, "task marked recovering",
                                 None if heartbeat is None else float(heartbeat.timestamp), age,
                                 process_alive, tuple(evidence), checkpoint_available, "resume")

        if process_alive is True:
            if heartbeat is not None and age is not None and age <= self.config.stale_after_seconds:
                state = heartbeat.state if heartbeat.state in {RUNNING, WAITING, BLOCKED, PAUSED, RETRYING} else RUNNING
                return SupervisorView(task_id, state, "live process with fresh heartbeat",
                                     float(heartbeat.timestamp), age, True, tuple(evidence),
                                     checkpoint_available, "none")
            # Process alive but no fresh heartbeat.  Do not call it hung yet.
            if lock_held or has_operations or lease_active:
                return SupervisorView(
                    task_id, WAITING, "live process/lock but heartbeat stale; waiting for evidence",
                    None if heartbeat is None else float(heartbeat.timestamp), age, True,
                    tuple(evidence), checkpoint_available, "none",
                )
            if age is not None and age > self.config.hung_after_seconds:
                return SupervisorView(
                    task_id, BLOCKED, "live process has no heartbeat/lock/operations for a long time; investigate, do not kill automatically",
                    float(heartbeat.timestamp) if heartbeat else None, age, True,
                    tuple(evidence), checkpoint_available, "manual",
                )
            return SupervisorView(
                task_id, RUNNING, "live process; heartbeat backlog",
                None if heartbeat is None else float(heartbeat.timestamp), age, True,
                tuple(evidence), checkpoint_available, "none",
            )

        # No live process (or unknown liveness).
        if process_alive is False:
            if lock_held or lease_active:
                return SupervisorView(
                    task_id, RECOVERING, "lock/lease owner is not alive; safe to reclaim after inspection",
                    None if heartbeat is None else float(heartbeat.timestamp), age, False,
                    tuple(evidence), checkpoint_available, "resume" if checkpoint_available else "manual",
                )
            if checkpoint_available:
                return SupervisorView(
                    task_id, RECOVERING, "process exited with a checkpoint; safe resume path exists",
                    None if heartbeat is None else float(heartbeat.timestamp), age, False,
                    tuple(evidence), True, "resume",
                )
            return SupervisorView(
                task_id, UNKNOWN, "process exited without checkpoint or unambiguous evidence; manual review required",
                None if heartbeat is None else float(heartbeat.timestamp), age, False,
                tuple(evidence), False, "manual",
            )

        # process_alive is None: cannot prove liveness.  Prefer explicit
        # checkpoint evidence, otherwise UNKNOWN (never silently retry).
        if checkpoint_available:
            return SupervisorView(
                task_id, RECOVERING, "liveness unknown but checkpoint exists; verify before resume",
                None if heartbeat is None else float(heartbeat.timestamp), age, None,
                tuple(evidence), True, "resume",
            )
        return SupervisorView(
            task_id, UNKNOWN, "liveness unknown and no checkpoint; manual review required",
            None if heartbeat is None else float(heartbeat.timestamp), age, None,
            tuple(evidence), False, "manual",
        )

    def recovery_plan(
        self,
        task_id: str,
        *,
        view: SupervisorView,
        attempt: int = 0,
        max_attempts: int | None = None,
        error: str = "",
        checkpoint_available: bool | None = None,
    ) -> RecoveryPlan:
        max_attempts = int(max_attempts or self.config.max_attempts)
        checkpoint = bool(checkpoint_available if checkpoint_available is not None else view.checkpoint_available)
        if view.state in {COMPLETED, FAILED, CANCELLED} and view.recommended_action == "none":
            return RecoveryPlan(task_id, "none", view.reason, attempt)
        lowered = error.casefold()
        permanent = any(marker in lowered for marker in PERMANENT_MARKERS)
        temporary = any(marker in lowered for marker in TEMPORARY_MARKERS)
        if permanent:
            return RecoveryPlan(task_id, "manual", f"permanent/ambiguous error: {error[:300]}", attempt,
                                safe_to_run=False)
        if view.state == RECOVERING and checkpoint:
            if attempt < max_attempts:
                return RecoveryPlan(task_id, "resume", view.reason, attempt, safe_to_run=True)
            return RecoveryPlan(task_id, "manual", "attempt limit exhausted after recovery", attempt,
                                safe_to_run=False)
        if view.state == RETRYING or (view.state == BLOCKED and temporary and attempt < max_attempts):
            delay = self.backoff(attempt)
            return RecoveryPlan(task_id, "retry", view.reason, attempt, delay_seconds=delay, safe_to_run=True)
        if view.state == BLOCKED and temporary and not view.process_alive:
            return RecoveryPlan(task_id, "retry", view.reason, attempt,
                                delay_seconds=self.backoff(attempt), safe_to_run=True)
        if view.state == UNKNOWN:
            return RecoveryPlan(task_id, "manual", "ambiguous state; manual review required", attempt,
                                safe_to_run=False)
        return RecoveryPlan(task_id, "none", view.reason, attempt, safe_to_run=False)

    def backoff(self, attempt: int) -> float:
        exponent = max(0, int(attempt) - 1)
        delay = min(self.config.max_backoff_seconds, self.config.base_backoff_seconds * (2 ** exponent))
        # Small deterministic jitter to avoid thundering herds; not random so
        # tests remain reproducible.
        jitter = min(5.0, 0.1 * delay)
        return round(max(0.0, delay - jitter), 3)

    def should_retry(self, attempt: int, max_attempts: int | None = None, error: str = "") -> bool:
        max_attempts = int(max_attempts or self.config.max_attempts)
        if attempt >= max_attempts:
            return False
        lowered = error.casefold()
        if any(marker in lowered for marker in PERMANENT_MARKERS):
            return False
        return any(marker in lowered for marker in TEMPORARY_MARKERS) or bool(error)

    def reconcile(
        self,
        observations: Iterable[Mapping[str, Any]],
        *,
        now: float | None = None,
    ) -> list[RecoveryPlan]:
        """Rebuild recovery plans from a batch of observations (restart-safe).

        Observations may be duplicated (re-read heartbeat journal, retried
        batch).  Exactly one plan is emitted per task; when duplicate
        observations disagree, the least-permissive plan wins so a duplicate
        can never weaken a manual-review requirement or double-execute work.
        """
        now = self._clock() if now is None else float(now)
        priority = {"none": 0, "resume": 1, "retry": 2, "manual": 3, "reassign": 2}
        plans: dict[str, RecoveryPlan] = {}
        order: list[str] = []
        for item in observations:
            task_id = str(item.get("task_id", ""))
            if not task_id:
                continue
            view = self.classify(
                task_id,
                process_alive=item.get("process_alive"),  # type: ignore[arg-type]
                task_status=str(item.get("task_status", "")),
                lock_held=bool(item.get("lock_held", False)),
                lease_active=bool(item.get("lease_active", False)),
                checkpoint_available=bool(item.get("checkpoint_available", False)),
                has_operations=bool(item.get("has_operations", False)),
                now=now,
                attempt=int(item.get("attempt", 0)),
            )
            plan = self.recovery_plan(
                task_id,
                view=view,
                attempt=int(item.get("attempt", 0)),
                max_attempts=int(item.get("max_attempts", self.config.max_attempts)),
                error=str(item.get("error", "")),
                checkpoint_available=bool(item.get("checkpoint_available", False)),
            )
            existing = plans.get(task_id)
            if existing is None:
                plans[task_id] = plan
                order.append(task_id)
            elif priority.get(plan.action, 0) > priority.get(existing.action, 0):
                plans[task_id] = plan
        return [plans[task_id] for task_id in order]