"""Task dependency graph and deterministic scheduling policy (schema v1).

The graph is derived from the validated :class:`~ai_team.coordination_contracts.Plan`.
This module contains no model calls and no side effects: it answers "what may run
now", "why is something waiting", and "how should the plan be aggregated".

Safety rules implemented here
----------------------------
* A task is runnable only when every *required* dependency is completed.
* A failure of an optional subtask does not block its dependents; it becomes a
  degraded handoff warning instead.  Required failures block downstream work.
* Two tasks that touch the same file (or a file/directory pair) never run in
  parallel, even if the scheduler otherwise has capacity.
* Selection is deterministic (priority, created_at, id) so recovery and tests
  reproduce the same order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

from .coordination_contracts import (
    Plan,
    PlanValidationError,
    SubTask,
    TASK_STATUSES,
)

COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
BLOCKED = "blocked"
RUNNING = "running"
PAUSED = "paused"
RETRYING = "retrying"
RECOVERING = "recovering"
UNKNOWN = "unknown"
WAITING = "waiting"
PENDING = "pending"
READY = "ready"

_TERMINAL = {COMPLETED, FAILED, CANCELLED}
_SUCCESS = {COMPLETED}
_IN_PROGRESS = {RUNNING, WAITING, RETRYING, RECOVERING, PAUSED, BLOCKED, UNKNOWN}


@dataclass(frozen=True)
class RuntimeTask:
    """Runtime view of a subtask; plans are immutable, this is mutable state."""

    subtask_id: str
    status: str = PENDING
    assignee: str | None = None
    attempt: int = 0
    max_attempts: int = 3
    next_retry_at: float | None = None
    last_error: str | None = None
    optional: bool = False
    read_only: bool = False
    allowed_paths: tuple[str, ...] = ()
    handoff_summary: str | None = None

    def __post_init__(self) -> None:
        if self.status not in TASK_STATUSES:
            raise ValueError(f"Unknown task status: {self.status}")


@dataclass
class ScheduleDecision:
    task_id: str
    reason: str
    runnable: bool
    blocked: bool = False


@dataclass
class PlanSchedule:
    order: list[str] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)
    running: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    decisions: list[ScheduleDecision] = field(default_factory=list)


def paths_conflict(first: str, second: str) -> bool:
    """True when two file paths overlap (same file, or file inside a directory)."""
    if not first or not second:
        return False
    left, right = PurePosixPath(first), PurePosixPath(second)
    return left == right or left in right.parents or right in left.parents


def paths_overlap(first: Iterable[str], second: Iterable[str]) -> bool:
    left = tuple(first)
    right = tuple(second)
    if not left or not right:
        return False
    for a in left:
        for b in right:
            if paths_conflict(a, b):
                return True
    return False


class TaskGraph:
    def __init__(self, plan: Plan):
        plan.validate_or_raise()
        self.plan = plan
        self.subtasks = {s.id: s for s in plan.subtasks}
        self.dependencies: dict[str, tuple[str, ...]] = {
            s.id: tuple(dict.fromkeys(s.dependencies)) for s in plan.subtasks
        }
        self.dependents: dict[str, list[str]] = {s.id: [] for s in plan.subtasks}
        for subtask in plan.subtasks:
            for dependency in self.dependencies[subtask.id]:
                self.dependents.setdefault(dependency, []).append(subtask.id)
        for values in self.dependents.values():
            values.sort()

    # -- structure ---------------------------------------------------------

    def topo_order(self) -> list[str]:
        indegree = {node: len(deps) for node, deps in self.dependencies.items()}
        children: dict[str, list[str]] = {node: [] for node in self.subtasks}
        for node, deps in self.dependencies.items():
            for dependency in deps:
                children.setdefault(dependency, []).append(node)
        queue = [node for node, degree in indegree.items() if degree == 0]
        priority_rank = {"critical": 0, "high": 1, "normal": 2, "low": 3}
        queue.sort(key=lambda node: (priority_rank.get(self.subtasks[node].priority, 9), node))
        order: list[str] = []
        while queue:
            node = queue.pop(0)
            order.append(node)
            for child in sorted(children.get(node, [])):
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)
        if len(order) != len(self.subtasks):
            raise PlanValidationError([("dependencies", "циклические зависимости")])
        return order

    def ancestors(self, task_id: str) -> list[str]:
        result: list[str] = []
        stack = list(self.dependencies.get(task_id, ()))
        seen: set[str] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            result.append(node)
            stack.extend(self.dependencies.get(node, ()))
        return sorted(result)

    def descendants(self, task_id: str) -> list[str]:
        result: list[str] = []
        stack = list(self.dependents.get(task_id, ()))
        seen: set[str] = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            result.append(node)
            stack.extend(self.dependents.get(node, ()))
        return sorted(result)

    def critical_path_length(self) -> int:
        """Longest dependency chain length (1-based)."""
        memo: dict[str, int] = {}

        def depth(node: str) -> int:
            if node not in memo:
                memo[node] = 1 + max((depth(d) for d in self.dependencies[node]), default=0)
            return memo[node]

        return max((depth(node) for node in self.subtasks), default=0)

    def explain_chain(self, task_id: str) -> list[str]:
        """Dependency chain from a root to ``task_id`` (for user-facing reasons)."""
        chain = [task_id]
        current = task_id
        seen = {current}
        while self.dependencies.get(current):
            nxt = self.dependencies[current][0]
            if nxt in seen:
                break
            seen.add(nxt)
            chain.append(nxt)
            current = nxt
        return list(reversed(chain))

    # -- runtime queries ---------------------------------------------------

    def is_completed(self, task_id: str, states: Mapping[str, RuntimeTask]) -> bool:
        return states.get(task_id, RuntimeTask(task_id)).status == COMPLETED

    def _dependency_state(self, task_id: str, states: Mapping[str, RuntimeTask]) -> RuntimeTask:
        return states.get(task_id, RuntimeTask(task_id))

    def _optional_failure_blocks(self, subtask: SubTask, states: Mapping[str, RuntimeTask]) -> bool:
        """Whether an incomplete dependency is an optional failure that must not block."""
        for dependency in subtask.dependencies:
            dep = self._dependency_state(dependency, states)
            if dep.status == COMPLETED:
                continue
            if dep.status in {FAILED, CANCELLED, BLOCKED} and self.subtasks[dependency].optional:
                continue
            return True
        return False

    def blocked_reasons(
        self,
        task_id: str,
        states: Mapping[str, RuntimeTask],
        *,
        active_paths: Mapping[str, tuple[str, ...]] | None = None,
        available_roles: Mapping[str, bool] | None = None,
        max_parallel: int = 2,
        running_count: int | None = None,
        paused: bool = False,
        now: float | None = None,
    ) -> list[str]:
        subtask = self.subtasks.get(task_id)
        if subtask is None:
            return ["unknown task"]
        current = self._dependency_state(task_id, states)
        if current.status in _TERMINAL:
            return []
        reasons: list[str] = []

        if paused:
            reasons.append("координатор приостановлен")
        if current.status == PAUSED:
            reasons.append("задача приостановлена")
        if current.status == RETRYING and current.next_retry_at is not None:
            if now is None or float(current.next_retry_at) > float(now):
                reasons.append("ожидание повтора")
        if current.status == RECOVERING:
            reasons.append("требуется проверка восстановления")
        if current.status == UNKNOWN:
            reasons.append("состояние неизвестно, требуется проверка")

        incomplete = [d for d in subtask.dependencies if not self.is_completed(d, states)]
        if incomplete:
            blocking: list[str] = []
            optional_failures: list[str] = []
            for dependency in incomplete:
                dep_subtask = self.subtasks[dependency]
                dep_state = self._dependency_state(dependency, states)
                if dep_subtask.optional and dep_state.status in {FAILED, CANCELLED, BLOCKED}:
                    optional_failures.append(f"{dependency}: необязательная подзадача {dep_state.status}")
                else:
                    blocking.append(f"{dependency}: {dep_state.status}")
            if blocking:
                reasons.append("ожидание зависимостей: " + "; ".join(blocking))

        if active_paths:
            for active_id, active_path_set in active_paths.items():
                if active_id == task_id:
                    continue
                if paths_overlap(subtask.allowed_paths, active_path_set):
                    reasons.append(f"конфликт файлов с выполняемой {active_id}")
                    break

        if available_roles is not None and not available_roles.get(subtask.role, False):
            reasons.append(f"нет доступного исполнителя роли {subtask.role}")

        if running_count is None:
            running_count = sum(
                1 for state in states.values() if state.status == RUNNING
            )
        if current.status not in _TERMINAL and running_count >= max_parallel:
            reasons.append(f"достигнут лимит параллелизма ({max_parallel})")

        # Remove duplicate / pure-status noise while preserving stable order.
        deduped: list[str] = []
        for reason in reasons:
            if reason not in deduped:
                deduped.append(reason)
        return deduped

    def degradation_notes(
        self,
        task_id: str,
        states: Mapping[str, RuntimeTask],
    ) -> list[str]:
        """Warnings from optional subtasks that failed without blocking work."""
        subtask = self.subtasks.get(task_id)
        if subtask is None:
            return []
        notes: list[str] = []
        for dependency in subtask.dependencies:
            dep_subtask = self.subtasks.get(dependency)
            dep_state = self._dependency_state(dependency, states)
            if dep_subtask is not None and dep_subtask.optional and dep_state.status in {
                FAILED, CANCELLED, BLOCKED
            }:
                notes.append(f"{dependency}: необязательная подзадача {dep_state.status}")
        return notes

    def can_run(
        self,
        task_id: str,
        states: Mapping[str, RuntimeTask],
        **kwargs: Any,
    ) -> bool:
        return not self.blocked_reasons(task_id, states, **kwargs)

    def select_ready(
        self,
        states: Mapping[str, RuntimeTask],
        *,
        max_parallel: int = 2,
        active_paths: Mapping[str, tuple[str, ...]] | None = None,
        available_roles: Mapping[str, bool] | None = None,
        paused: bool = False,
        limit: int | None = None,
        now: float | None = None,
    ) -> list[str]:
        """Deterministically pick runnable tasks, reserving paths as they are chosen."""
        reservations: dict[str, tuple[str, ...]] = dict(active_paths or {})
        available = dict(available_roles) if available_roles is not None else None
        selected: list[str] = []
        running = sum(1 for state in states.values() if state.status == RUNNING)
        priority_rank = {"critical": 0, "high": 1, "normal": 2, "low": 3}
        _not_dispatchable = {RUNNING, RECOVERING, UNKNOWN, BLOCKED, PAUSED, *_TERMINAL}
        candidates = [
            subtask for subtask in self.plan.subtasks
            if self._dependency_state(subtask.id, states).status not in _not_dispatchable
        ]
        candidates.sort(
            key=lambda s: (
                priority_rank.get(s.priority, 9),
                s.created_at,
                s.id,
            )
        )
        for subtask in candidates:
            if len(selected) >= (limit if limit is not None else max_parallel):
                break
            if running + len(selected) >= max_parallel:
                break
            reasons = self.blocked_reasons(
                subtask.id,
                states,
                active_paths=reservations,
                available_roles=available,
                max_parallel=max_parallel,
                running_count=running + len(selected),
                paused=paused,
                now=now,
            )
            # The concurrency reason is expected while filling the budget: drop
            # it only if this task itself is otherwise runnable.
            real_reasons = [
                reason for reason in reasons
                if not reason.startswith("достигнут лимит параллелизма")
            ]
            if real_reasons:
                continue
            selected.append(subtask.id)
            reservations[subtask.id] = subtask.allowed_paths
        return selected

    def schedule_snapshot(
        self,
        states: Mapping[str, RuntimeTask],
        **kwargs: Any,
    ) -> PlanSchedule:
        ready = self.select_ready(states, **kwargs)
        blocked = [
            subtask.id for subtask in self.plan.subtasks
            if self._dependency_state(subtask.id, states).status not in _TERMINAL
            and subtask.id not in ready
            and self.blocked_reasons(subtask.id, states, **kwargs)
        ]
        completed = [
            subtask.id for subtask in self.plan.subtasks
            if self._dependency_state(subtask.id, states).status == COMPLETED
        ]
        return PlanSchedule(
            order=self.topo_order(),
            ready=ready,
            blocked=blocked,
            completed=completed,
        )

    def aggregate_status(
        self,
        states: Mapping[str, RuntimeTask],
        *,
        max_parallel: int = 2,
        paused: bool = False,
        cancelled: bool = False,
    ) -> str:
        statuses = [self._dependency_state(s.id, states).status for s in self.plan.subtasks]
        if cancelled:
            return "cancelled"
        if all(status == COMPLETED for status in statuses):
            return "completed"
        # If work can still run, the plan is not finished even when a
        # non-optional task has failed earlier in the DAG.
        if any(status in {RUNNING, WAITING, RETRYING, RECOVERING} for status in statuses):
            return "active"
        if self.select_ready(states, max_parallel=max_parallel):
            return "active"
        if any(status in {FAILED, BLOCKED, UNKNOWN} for status in statuses):
            optional_failure = any(
                self.subtasks[s.id].optional
                and self._dependency_state(s.id, states).status in {FAILED, CANCELLED, BLOCKED}
                for s in self.plan.subtasks
            )
            if optional_failure or any(status == COMPLETED for status in statuses):
                return "partially_completed"
            return "failed"
        if paused:
            return "paused"
        return "active"


def build_graph(plan: Plan) -> TaskGraph:
    return TaskGraph(plan)


def states_from_tasks(tasks: Iterable[SubTask], **overrides: Any) -> dict[str, RuntimeTask]:
    states: dict[str, RuntimeTask] = {}
    for subtask in tasks:
        states[subtask.id] = RuntimeTask(
            subtask_id=subtask.id,
            status=subtask.status,
            assignee=subtask.assignee,
            optional=subtask.optional,
            read_only=subtask.read_only,
            allowed_paths=subtask.allowed_paths,
        )
    return states


def merge_states(
    base: Mapping[str, RuntimeTask], updates: Mapping[str, RuntimeTask]
) -> dict[str, RuntimeTask]:
    result = dict(base)
    result.update(updates)
    return result


def human_waiting_reasons(
    graph: TaskGraph,
    task_id: str,
    states: Mapping[str, RuntimeTask],
    **kwargs: Any,
) -> list[str]:
    """Russian explanations for the UI/Telegram, including dependency identity."""
    reasons = graph.blocked_reasons(task_id, states, **kwargs)
    if not reasons:
        return []
    subtask = graph.subtasks[task_id]
    enhanced: list[str] = []
    for reason in reasons:
        if reason.startswith("ожидание зависимостей:"):
            detail = reason.split(":", 1)[1]
            enhanced.append(f"«{subtask.title}» ждет: {detail}.")
        elif reason.startswith("конфликт файлов"):
            enhanced.append(f"«{subtask.title}»: {reason}; запуск отложен до освобождения файла.")
        elif reason.startswith("нет доступного исполнителя"):
            enhanced.append(f"«{subtask.title}»: {reason}; задача осталась в очереди.")
        else:
            enhanced.append(f"«{subtask.title}»: {reason}.")
    return enhanced