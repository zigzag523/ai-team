"""Small admission gate for concurrent AI Team workers.

The Dispatcher is intentionally serial.  ``watch-all`` can run several isolated
tasks, but it must not turn that into uncontrolled parallelism: overlapping
write scopes and the configured worker limit are admission rules, not hints.

This module is dependency-light and process-local.  The orchestrator's task locks
and Git snapshots remain the authoritative cross-process safety mechanisms; the
gate only prevents a single dispatcher from starting conflicting work at once.
"""
from __future__ import annotations

import threading
from pathlib import PurePosixPath
from typing import Iterable


class AdmissionError(RuntimeError):
    """Raised when an admission request is malformed."""


def _normalise_scope(scopes: Iterable[str] | None) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in scopes or []:
        value = str(raw).strip()
        if not value:
            continue
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts:
            raise AdmissionError(f"Недопустимый scope: {value!r}")
        normalised = path.as_posix().rstrip("/")
        if normalised and normalised not in seen:
            seen.add(normalised)
            result.append(normalised)
    return tuple(sorted(result))


def scopes_overlap(left: Iterable[str], right: Iterable[str]) -> bool:
    left_paths = _normalise_scope(left)
    right_paths = _normalise_scope(right)
    for first in left_paths:
        for second in right_paths:
            if first == second or first.startswith(second + "/") or second.startswith(first + "/"):
                return True
    return False


class AdmissionGate:
    """Admit tasks up to a worker limit and without overlapping write scopes."""

    def __init__(self, max_workers: int = 1) -> None:
        workers = int(max_workers)
        if workers < 1:
            raise AdmissionError("max_workers должен быть >= 1")
        self.max_workers = workers
        self._lock = threading.RLock()
        self._active: dict[str, tuple[str, ...]] = {}

    def try_acquire(self, task_id: str, scopes: Iterable[str] | None = None) -> bool:
        task_id = str(task_id)
        if not task_id:
            raise AdmissionError("task_id не может быть пустым")
        normalised = _normalise_scope(scopes)
        with self._lock:
            if task_id in self._active:
                raise AdmissionError(f"Задача {task_id} уже занимает слот")
            if len(self._active) >= self.max_workers:
                return False
            if any(scopes_overlap(existing, normalised) for existing in self._active.values()):
                return False
            self._active[task_id] = normalised
            return True

    def release(self, task_id: str) -> None:
        with self._lock:
            self._active.pop(str(task_id), None)

    def active_scopes(self, task_id: str) -> tuple[str, ...]:
        with self._lock:
            return self._active.get(str(task_id), ())

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)