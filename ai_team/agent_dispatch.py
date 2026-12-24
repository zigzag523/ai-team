"""Agent selection and real execution adapters for the team coordinator.

P-09 status (from PR #69, docs/AUTONOMY_3_EXECUTION_STATUS.md):
``dormant subagent profiles are not wired; false delegation is not removed``.

This module therefore has two distinct, non-interchangeable concepts:

1. A *subtask executor* is a real separate OS process: the orchestrator's
   ``watch`` command, which owns the task lock, worktree, Router policy,
   Tester/Reviewer stages and bounded repair.  ``OrchestratorWatchBackend``
   proves that such a process was started and reads the authoritative task
   state afterwards.  It never reports success from an exit code alone.
2. A *role child agent* (a separate harness-spawned agent with its own
   context/tools) is NOT available in this repository.  ``HarnessChildAgent``
   is the adapter interface for that capability; ``UnavailableHarnessChild``
   refuses to run.  No dormant profile is activated and no result is invented.

Mock/scripted backends are explicit and are only for tests.  They must never
be described as real delegation.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from . import leases as leases_mod
from .supervision import pid_is_alive, process_matches
from .task_store import TaskStore, TaskStoreError

ORCHESTRATOR_RELATIVE = Path(".codex/tools/ai_team_orchestrator.py")


class DispatchError(RuntimeError):
    """The executor could not be started or its state is not trustworthy."""


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    role: str
    capabilities: tuple[str, ...] = ()
    paid: bool = False
    enabled: bool = True
    max_concurrency: int = 1
    model: str | None = None
    provider: str | None = None
    success_rate: float | None = None
    cost_per_hour_usd: float | None = None
    max_context_chars: int | None = None

    def __post_init__(self) -> None:
        if not self.agent_id or not isinstance(self.agent_id, str):
            raise ValueError("agent_id must be a non-empty string")
        if self.role not in {"planner", "coder", "reviewer", "tester", "general"}:
            raise ValueError(f"unknown role: {self.role}")
        if self.max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        if self.success_rate is not None and not 0.0 <= self.success_rate <= 1.0:
            raise ValueError("success_rate must be within 0..1")


@dataclass(frozen=True)
class SelectionResult:
    agent: AgentSpec | None
    reason: str = ""


@runtime_checkable
class AgentPool(Protocol):
    def select(
        self,
        role: str,
        *,
        required_capabilities: frozenset[str] = frozenset(),
        complexity: str = "normal",
        context_chars: int = 0,
        exclude: frozenset[str] = frozenset(),
    ) -> SelectionResult:
        ...


class ConfigurableAgentPool:
    """Config-driven pool; never a fixed GPT-1..GPT-6 roster.

    Agents are executor slots with a role and capabilities.  The model itself is
    chosen by the existing Router free-route policy when the real orchestrator
    runs; this pool does not hardcode models or providers.
    """

    def __init__(
        self,
        agents: Sequence[AgentSpec],
        *,
        allow_paid: bool = False,
        clock: Callable[[], float] = time.time,
    ):
        self._agents = list(agents)
        self._allow_paid = allow_paid
        self._clock = clock
        self._lock = threading.Lock()
        self._busy: dict[str, int] = {agent.agent_id: 0 for agent in self._agents}
        self._history: dict[str, list[bool]] = {agent.agent_id: [] for agent in self._agents}

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        allow_paid: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> "ConfigurableAgentPool":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("agents", [])
        if not isinstance(raw, list):
            raise ValueError("agent config must be a list or {'agents': [...]}")
        agents: list[AgentSpec] = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ValueError(f"agent[{index}] must be an object")
            agents.append(
                AgentSpec(
                    agent_id=str(item["agent_id"]),
                    role=str(item["role"]),
                    capabilities=tuple(str(c) for c in item.get("capabilities", [])),
                    paid=bool(item.get("paid", False)),
                    enabled=bool(item.get("enabled", True)),
                    max_concurrency=int(item.get("max_concurrency", 1)),
                    model=item.get("model"),
                    provider=item.get("provider"),
                    success_rate=item.get("success_rate"),
                    cost_per_hour_usd=item.get("cost_per_hour_usd"),
                    max_context_chars=item.get("max_context_chars"),
                )
            )
        return cls(agents, allow_paid=allow_paid, clock=clock)

    def get(self, agent_id: str) -> AgentSpec | None:
        with self._lock:
            return next((a for a in self._agents if a.agent_id == agent_id), None)

    def reserved(self, agent_id: str) -> int:
        with self._lock:
            return int(self._busy.get(agent_id, 0))

    @property
    def allow_paid(self) -> bool:
        return self._allow_paid

    def record(self, agent_id: str, success: bool) -> None:
        with self._lock:
            if agent_id in self._history:
                self._history[agent_id].append(bool(success))
                del self._history[agent_id][:-20]

    def _effective_success_rate(self, agent: AgentSpec) -> float | None:
        if agent.success_rate is not None:
            return agent.success_rate
        history = self._history.get(agent.agent_id, [])
        if len(history) < 3:
            return None
        return sum(1 for value in history if value) / len(history)

    def select(
        self,
        role: str,
        *,
        required_capabilities: frozenset[str] = frozenset(),
        complexity: str = "normal",
        context_chars: int = 0,
        exclude: frozenset[str] = frozenset(),
    ) -> SelectionResult:
        del complexity, context_chars  # recorded in scoring metadata; no hidden model choice
        with self._lock:
            candidates = [
                agent for agent in self._agents
                if agent.enabled and agent.role == role and agent.agent_id not in exclude
            ]
        if not candidates:
            return SelectionResult(None, f"нет агента роли {role}")
        scored: list[tuple[float, AgentSpec]] = []
        for agent in candidates:
            if agent.paid and not self._allow_paid:
                continue
            missing = set(required_capabilities) - set(agent.capabilities)
            if missing:
                continue
            if agent.max_context_chars is not None and context_chars > int(agent.max_context_chars):
                continue
            if self._busy.get(agent.agent_id, 0) >= agent.max_concurrency:
                continue
            score = 0.0
            rate = self._effective_success_rate(agent)
            if rate is not None:
                score += 2.0 * rate
            if "tests" in required_capabilities and "tests" in agent.capabilities:
                score += 1.0
            if "review" in required_capabilities and "review" in agent.capabilities:
                score += 1.0
            if agent.cost_per_hour_usd is not None:
                score -= min(agent.cost_per_hour_usd, 10.0)
            scored.append((score, agent))
        if not scored:
            return SelectionResult(None, f"нет доступного неплатного агента роли {role}")
        scored.sort(key=lambda item: (-item[0], item[1].agent_id))
        return SelectionResult(scored[0][1])

    def reserve(self, agent_id: str) -> bool:
        with self._lock:
            if self._busy.get(agent_id, 0) >= next(
                (a.max_concurrency for a in self._agents if a.agent_id == agent_id), 0
            ):
                return False
            self._busy[agent_id] = self._busy.get(agent_id, 0) + 1
            return True

    def release(self, agent_id: str) -> None:
        with self._lock:
            self._busy[agent_id] = max(0, self._busy.get(agent_id, 0) - 1)

    def agents(self) -> tuple[AgentSpec, ...]:
        return tuple(self._agents)


def default_agent_pool() -> ConfigurableAgentPool:
    """Non-paid executor slots; model/provider remain Router-owned.

    This is configuration, not a claim that separate child agents exist.  The
    real execution is the orchestrator process described above.
    """
    specs = [
        AgentSpec("planner-01", "planner", ("plan",), paid=False),
        AgentSpec("coder-01", "coder", ("code", "tests"), paid=False),
        AgentSpec("reviewer-01", "reviewer", ("review", "tests"), paid=False),
        AgentSpec("tester-01", "tester", ("tests",), paid=False),
        AgentSpec("general-01", "general", ("code", "tests", "review"), paid=False),
    ]
    return ConfigurableAgentPool(specs)


@dataclass
class ExecutionHandle:
    backend: str
    agent_id: str
    task_id: str
    pid: int | None
    started_at: float
    log_path: Path
    root: Path
    process: subprocess.Popen[bytes] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def is_running(self) -> bool:
        with self._lock:
            if self.process is None:
                return False
            return self.process.poll() is None

    def poll(self) -> int | None:
        with self._lock:
            if self.process is None:
                return None
            return self.process.poll()

    def cancel(self, *, grace_seconds: float = 5.0) -> int | None:
        """Cooperative termination of the whole process group; no data deletion."""
        with self._lock:
            process = self.process
            if process is None or process.poll() is not None:
                return None
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + max(0.0, grace_seconds)
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                time.sleep(0.05)
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            return process.wait(timeout=5)


@dataclass(frozen=True)
class ExecutionResult:
    delegated: bool
    status: str
    exit_code: int | None
    leaf_status: str
    agent_id: str
    task_id: str
    summary: str = ""
    detail: str = ""


class ExecutionBackend(Protocol):
    def dispatch(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        ...

    def collect(self, handle: ExecutionHandle) -> ExecutionResult:
        ...

    def resume(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        """Continue an interrupted/paused leaf from its saved checkpoint.

        The default is unavailable; only a backend that proves safe resume may
        implement this.
        """
        raise DispatchError("this backend does not implement safe resume")

    def retry(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        """Re-run a failed/interrupted leaf from its saved checkpoint.

        The default is unavailable: a backend must prove it can resume without
        repeating an ambiguous write before this is used.
        """
        raise DispatchError("this backend does not implement safe retry")


class ScriptedBackend:
    """Explicit mock for coordinator tests only.

    ``is_mock`` is True so no caller can accidentally describe this as real
    delegation.  It never touches Git, TaskStore or a model.
    """

    is_mock = True

    def __init__(self, script: Mapping[str, ExecutionResult] | None = None):
        self._script = dict(script or {})
        self._lock = threading.Lock()
        self._started: set[str] = set()

    def dispatch(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        with self._lock:
            self._started.add(task_id)
        return ExecutionHandle(
            backend="scripted",
            agent_id=agent.agent_id,
            task_id=task_id,
            pid=None,
            started_at=time.time(),
            log_path=Path("<scripted>"),
        )

    def collect(self, handle: ExecutionHandle) -> ExecutionResult:
        result = self._script.get(
            handle.task_id,
            ExecutionResult(True, "completed", 0, "completed", handle.agent_id, handle.task_id),
        )
        if not result.delegated:
            raise AssertionError("scripted result must explicitly claim delegation")
        return result


class UnavailableHarnessChild:
    """P-09 adapter for a harness that can spawn a role-level child agent.

    Current repository: not available.  Use this only after the harness exposes
    a real spawn/cancel/heartbeat/result API; do not replace it with a mock.
    """

    name = "harness-child-agent"
    is_mock = False

    def __init__(self, reason: str = "harness child-agent API not wired"):
        self.reason = reason

    def spawn(self, *args: Any, **kwargs: Any) -> Any:
        raise DispatchError(self.reason)

    def cancel(self, handle: Any) -> None:
        raise DispatchError(self.reason)

    def heartbeat(self, handle: Any) -> bool:
        return False

    def collect(self, handle: Any) -> Any:
        raise DispatchError(self.reason)

    def status(self, handle: Any) -> str:
        return "unavailable"


@dataclass(frozen=True)
class ChildSpawnSpec:
    """Explicit contract for a role-level harness child agent (P-09).

    A real implementation must bind every field to a lease/claim and refuse to
    spawn without it.  The current repository has no such harness, so this is
    the interface only -- it is not a fake executor.
    """

    role: str
    model: str
    prompt: str
    context_budget: int
    allowed_tools: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    lease_id: str | None = None
    parent_task_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChildResult:
    """Structured result envelope required from a role-level child agent."""

    delegated: bool
    status: str
    summary: str
    detail: str = ""
    files: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@runtime_checkable
class HarnessChildAgent(Protocol):
    """Role-level child-agent capability required by P-09.

    ``spawn``/``cancel``/``heartbeat``/``collect`` must be backed by a real
    harness process.  ``UnavailableHarnessChild`` implements this surface and
    refuses every call until a real API exists.
    """

    name: str
    is_mock: bool

    def spawn(self, spec: ChildSpawnSpec) -> Any: ...

    def cancel(self, handle: Any) -> None: ...

    def heartbeat(self, handle: Any) -> bool: ...

    def collect(self, handle: Any) -> ChildResult: ...


def probe_harness_child() -> dict[str, Any]:
    """Report whether role-level child agents are actually available.

    The answer is derived from the real interface, not from a canned
    ``open`` string.  A mock is never substituted for a missing harness.
    """

    child = UnavailableHarnessChild()
    return {
        "available": False,
        "status": "UNAVAILABLE",
        "real": False,
        "mock_used": False,
        "interface": "HarnessChildAgent",
        "reason": child.reason,
        "required": (
            "spawn(role, model/route policy, prompt/context budget, allowed tools/paths, lease/claim)",
            "cancel(handle)",
            "heartbeat(handle) with stale policy",
            "collect(handle) -> structured ChildResult envelope",
            "explicit not-sent/uncertainty reporting",
        ),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


class OrchestratorWatchBackend:
    """Real executor: one separate ``watch`` process per subtask.

    The process is the orchestrator's end-to-end pipeline (plan/execute/review
    with a bounded repair loop).  It holds the existing task lock, creates the
    isolated worktree, and writes the authoritative state to TaskStore.
    """

    name = "orchestrator-watch"

    def __init__(
        self,
        root: Path,
        *,
        orchestrator_path: Path | None = None,
        codex_bin: str = "codex",
        timeout_seconds: int = 3600,
        poll_seconds: int = 15,
        max_wait_hours: int = 0,
        state_dir: Path | None = None,
        runner: Callable[..., subprocess.Popen[bytes]] | None = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.orchestrator_path = (
            Path(orchestrator_path).expanduser().resolve()
            if orchestrator_path is not None
            else self.root / ORCHESTRATOR_RELATIVE
        )
        self.codex_bin = codex_bin
        self.timeout_seconds = max(60, int(timeout_seconds))
        self.poll_seconds = max(5, int(poll_seconds))
        self.max_wait_hours = max(0, int(max_wait_hours))
        self.state_dir = (
            Path(state_dir).expanduser().resolve()
            if state_dir
            else leases_mod.orchestrator_state_dir(self.root) / "coordinator"
        )
        self.logs_dir = self.state_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._runner = runner or subprocess.Popen

    def _command(self, task_id: str) -> list[str]:
        return [
            sys.executable, str(self.orchestrator_path), "watch", task_id,
            "--poll-seconds", str(self.poll_seconds),
            "--max-wait-hours", str(self.max_wait_hours),
            "--codex-bin", self.codex_bin,
            "--timeout", str(self.timeout_seconds),
        ]

    def dispatch(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        if not self.orchestrator_path.is_file():
            raise DispatchError(f"orchestrator not found: {self.orchestrator_path}")
        log_path = self.logs_dir / f"{task_id}.log"
        log_handle = log_path.open("ab", buffering=0)
        try:
            process = self._runner(
                self._command(task_id),
                cwd=str(self.root),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            log_handle.close()
            raise
        # The log handle is inherited by the child; the parent can close its copy.
        log_handle.close()
        return ExecutionHandle(
            backend=self.name,
            agent_id=agent.agent_id,
            task_id=task_id,
            pid=process.pid,
            started_at=time.time(),
            log_path=log_path,
            root=self.root,
            process=process,
        )

    def retry(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        if not self.orchestrator_path.is_file():
            raise DispatchError(f"orchestrator not found: {self.orchestrator_path}")
        log_path = self.logs_dir / f"{task_id}.retry.log"
        log_handle = log_path.open("ab", buffering=0)
        try:
            process = self._runner(
                [sys.executable, str(self.orchestrator_path), "retry", task_id,
                 "--codex-bin", self.codex_bin, "--timeout", str(self.timeout_seconds)],
                cwd=str(self.root),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            log_handle.close()
            raise
        log_handle.close()
        return ExecutionHandle(
            backend=self.name + ":retry",
            agent_id=agent.agent_id,
            task_id=task_id,
            pid=process.pid,
            started_at=time.time(),
            log_path=log_path,
            root=self.root,
            process=process,
        )

    def resume(self, task_id: str, agent: AgentSpec) -> ExecutionHandle:
        if not self.orchestrator_path.is_file():
            raise DispatchError(f"orchestrator not found: {self.orchestrator_path}")
        log_path = self.logs_dir / f"{task_id}.resume.log"
        log_handle = log_path.open("ab", buffering=0)
        try:
            process = self._runner(
                [sys.executable, str(self.orchestrator_path), "resume", task_id,
                 "--codex-bin", self.codex_bin, "--timeout", str(self.timeout_seconds)],
                cwd=str(self.root),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            log_handle.close()
            raise
        log_handle.close()
        return ExecutionHandle(
            backend=self.name + ":resume",
            agent_id=agent.agent_id,
            task_id=task_id,
            pid=process.pid,
            started_at=time.time(),
            log_path=log_path,
            root=self.root,
            process=process,
        )

    def collect(self, handle: ExecutionHandle) -> ExecutionResult:
        if handle.process is None:
            # Scripted/mock or already reaped by a caller; still require the
            # authoritative TaskStore state before reporting completion.
            exit_code = None
        else:
            exit_code = handle.process.poll()
        if exit_code is None:
            return ExecutionResult(
                delegated=True, status="running", exit_code=None,
                leaf_status=_leaf_status(handle.root, handle.task_id), agent_id=handle.agent_id,
                task_id=handle.task_id, summary="execution process is still running",
            )
        leaf = _load_leaf(handle.root, handle.task_id)
        leaf_status = leaf.get("status", "") if leaf else "missing"
        summary = _safe_leaf_summary(leaf)
        if exit_code == 0 and leaf_status == "reviewed":
            return ExecutionResult(True, "completed", 0, leaf_status, handle.agent_id, handle.task_id, summary)
        if leaf_status == "changes_required":
            return ExecutionResult(True, "failed", exit_code, leaf_status, handle.agent_id, handle.task_id,
                                   "repair limit reached; manual review required", summary)
        if leaf_status in {"interrupted", "quota_paused", "router_paused"}:
            return ExecutionResult(True, "paused", exit_code, leaf_status, handle.agent_id, handle.task_id,
                                   "executor stopped for a recoverable reason", summary)
        if leaf_status in {"plan_failed", "execution_failed", "review_failed"}:
            return ExecutionResult(True, "failed", exit_code, leaf_status, handle.agent_id, handle.task_id,
                                   summary, "executor reported a stage failure")
        if leaf_status in {"reviewed", "changes_required", "review_incomplete",
                           "execution_failed", "review_failed", "plan_failed"}:
            # Exit code did not match the authoritative state: trust the state,
            # but record the mismatch for diagnostics.
            status = "completed" if leaf_status == "reviewed" else "failed"
            return ExecutionResult(True, status, exit_code, leaf_status, handle.agent_id, handle.task_id, summary,
                                   "exit/state mismatch; TaskStore is authoritative")
        if leaf_status == "cancelled":
            return ExecutionResult(True, "cancelled", exit_code, leaf_status, handle.agent_id, handle.task_id, summary)
        return ExecutionResult(True, "unknown", exit_code, leaf_status, handle.agent_id, handle.task_id,
                               "executor exited but leaf state is not a known terminal/recoverable state", summary)


def _leaf_status(root: Path, task_id: str) -> str:
    try:
        leaf = _load_leaf(root, task_id)
    except Exception:
        return "unknown"
    return str(leaf.get("status", "unknown")) if leaf else "missing"


def _load_leaf(root: Path, task_id: str) -> dict[str, Any] | None:
    try:
        return TaskStore(Path(root).expanduser().resolve()).load(task_id)
    except Exception:
        return None


def _safe_leaf_summary(leaf: dict[str, Any] | None) -> str:
    if not leaf:
        return ""
    parts = [str(leaf.get("title") or leaf.get("id") or "")[:120]]
    if leaf.get("error"):
        parts.append(str(leaf["error"])[:300])
    if leaf.get("tester_status"):
        parts.append(f"tester={leaf['tester_status']}")
    if leaf.get("review_report"):
        # Never embed the whole review; only a short verdict marker if present.
        report = str(leaf["review_report"])
        for marker in ("APPROVE", "CHANGES_REQUIRED", "BLOCKED"):
            if marker in report.upper():
                parts.append(marker)
                break
    return " | ".join(parts)[:800]


class TaskClaims:
    """Coordinator-level claims + existing task lease for double-run protection."""

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.claims_dir = self.state_dir / "claims"
        self.claims_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._streams: dict[str, Any] = {}

    def _path(self, task_id: str) -> Path:
        return self.claims_dir / f"{task_id}.lock"

    def try_acquire(self, task_id: str, owner: str) -> bool:
        import fcntl

        path = self._path(task_id)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        stream = os.fdopen(descriptor, "a+", encoding="utf-8")
        try:
            os.fchmod(stream.fileno(), 0o600)
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                stream.close()
                return False
            stream.seek(0)
            stream.truncate()
            stream.write(json.dumps({"owner": owner, "pid": os.getpid(), "at": time.time()},
                                    ensure_ascii=False))
            stream.flush()
            os.fsync(stream.fileno())
            # Keep the descriptor open: the flock lives for its lifetime.
            self._streams[task_id] = stream
            return True
        except Exception:
            stream.close()
            raise

    def release(self, task_id: str) -> None:
        import fcntl

        stream = self._streams.pop(task_id, None)
        if stream is None:
            return
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()


class TaskDispatcher:
    """Claims, leases and execution for one subtask at a time.

    The existing ``task_lock`` (taken by the orchestrator's ``watch``) remains
    the authoritative execution mutex.  This class adds a coordinator claim and
    a lease so that two coordinator processes cannot both dispatch, and so that
    a dead coordinator's claim can be recovered safely only after the task lock
    is free.
    """

    def __init__(
        self,
        root: Path,
        *,
        pool: AgentPool | None = None,
        backend: ExecutionBackend | None = None,
        state_dir: Path | None = None,
        max_parallel: int = 2,
        clock: Callable[[], float] = time.time,
    ):
        self.root = Path(root).expanduser().resolve()
        self.pool = pool or default_agent_pool()
        self.backend = backend or OrchestratorWatchBackend(self.root)
        self.state_dir = (
            Path(state_dir).expanduser().resolve()
            if state_dir
            else leases_mod.orchestrator_state_dir(self.root) / "coordinator"
        )
        self.claims = TaskClaims(self.state_dir)
        self.max_parallel = max(1, int(max_parallel))
        self._clock = clock
        self._lock = threading.RLock()
        self._active: dict[str, ExecutionHandle] = {}

    @property
    def active(self) -> dict[str, ExecutionHandle]:
        with self._lock:
            return dict(self._active)

    def _lease(self, task_id: str) -> dict[str, Any] | None:
        try:
            return leases_mod.read_lease(self.root, task_id)
        except Exception:
            return None

    def dispatch(
        self,
        task_id: str,
        *,
        role: str,
        required_capabilities: frozenset[str] = frozenset(),
        owner: str = "team-coordinator",
        force: bool = False,
    ) -> tuple[str, AgentSpec | None, str]:
        """Return (state, agent, reason).

        state is one of ``running``, ``queued``.  A running ticket is also
        recorded in ``_active``; the caller must call ``collect``.
        """
        with self._lock:
            if task_id in self._active:
                return "queued", None, "already active in this coordinator"
            if not force and task_lock_busy(self.root, task_id):
                return "queued", None, "task lock held by another executor"
            selection = self.pool.select(role, required_capabilities=required_capabilities)
            agent = selection.agent
            if agent is None:
                return "queued", None, selection.reason
            if not self.claims.try_acquire(task_id, owner):
                return "queued", None, "coordinator claim held by another process"
            try:
                lease = leases_mod.acquire_lease(self.root, task_id, stage="dispatch", pid=os.getpid(),
                                                identity=owner)
            except leases_mod.LeaseHeldError:
                self.claims.release(task_id)
                return "queued", None, "task lease held by another live process"
            except Exception as exc:
                self.claims.release(task_id)
                return "queued", None, f"cannot acquire task lease: {type(exc).__name__}"
            try:
                if not self.pool.reserve(agent.agent_id):
                    leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                    self.claims.release(task_id)
                    return "queued", None, "agent concurrency limit reached"
                handle = self.backend.dispatch(task_id, agent)
                try:
                    _remember_executor(self.root, task_id, handle)
                except Exception as exc:
                    leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                    self.claims.release(task_id)
                    self.pool.release(agent.agent_id)
                    return "queued", None, f"cannot record executor: {type(exc).__name__}: {exc}"
            except Exception as exc:
                leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                self.claims.release(task_id)
                self.pool.release(agent.agent_id)
                return "queued", None, f"executor start failed: {type(exc).__name__}: {exc}"
            with self._lock:
                self._active[task_id] = handle
            return "running", agent, ""

    def retry(
        self,
        task_id: str,
        *,
        role: str,
        required_capabilities: frozenset[str] = frozenset(),
        owner: str = "team-coordinator",
        reassign: bool = False,
        preferred_agent_id: str | None = None,
    ) -> tuple[str, AgentSpec | None, str]:
        with self._lock:
            if task_id in self._active:
                return "queued", None, "already active in this coordinator"
            if task_lock_busy(self.root, task_id):
                return "queued", None, "task lock held by another executor"
            previous = self._lease(task_id)
            previous_agent = previous.get("identity") if isinstance(previous, dict) else None
            exclude = frozenset({previous_agent}) if reassign and previous_agent and previous_agent != "team-coordinator" else frozenset()
            if preferred_agent_id:
                getter = getattr(self.pool, "get", None)
                reservable = getattr(self.pool, "reserved", None)
                agent = getter(preferred_agent_id) if callable(getter) else None
                if agent is None:
                    return "queued", None, f"preferred agent not found: {preferred_agent_id}"
                if not agent.enabled or (agent.paid and not getattr(self.pool, "allow_paid", False)):
                    return "queued", None, f"preferred agent not allowed: {preferred_agent_id}"
                if callable(reservable) and int(reservable(agent.agent_id)) >= agent.max_concurrency:
                    return "queued", None, "preferred agent is busy"
            else:
                agent = None
            if agent is None:
                selection = self.pool.select(
                    role,
                    required_capabilities=required_capabilities,
                    exclude=exclude,
                )
                agent = selection.agent
                if agent is None:
                    return "queued", None, selection.reason
            if not self.claims.try_acquire(task_id, owner):
                return "queued", None, "coordinator claim held by another process"
            try:
                leases_mod.acquire_lease(self.root, task_id, stage="retry", pid=os.getpid(), identity=owner)
            except leases_mod.LeaseHeldError:
                self.claims.release(task_id)
                return "queued", None, "task lease held by another live process"
            except Exception as exc:
                self.claims.release(task_id)
                return "queued", None, f"cannot acquire task lease: {type(exc).__name__}"
            try:
                if not self.pool.reserve(agent.agent_id):
                    leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                    self.claims.release(task_id)
                    return "queued", None, "agent concurrency limit reached"
                handle = self.backend.retry(task_id, agent)
                try:
                    _remember_executor(self.root, task_id, handle)
                except Exception as exc:
                    leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                    self.claims.release(task_id)
                    self.pool.release(agent.agent_id)
                    return "queued", None, f"retry start failed: cannot record executor: {type(exc).__name__}: {exc}"
            except Exception as exc:
                leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                self.claims.release(task_id)
                self.pool.release(agent.agent_id)
                return "queued", None, f"retry start failed: {type(exc).__name__}: {exc}"
            with self._lock:
                self._active[task_id] = handle
            return "running", agent, ""

    def resume(
        self,
        task_id: str,
        *,
        role: str,
        required_capabilities: frozenset[str] = frozenset(),
        owner: str = "team-coordinator",
        preferred_agent_id: str | None = None,
    ) -> tuple[str, AgentSpec | None, str]:
        with self._lock:
            if task_id in self._active:
                return "queued", None, "already active in this coordinator"
            if task_lock_busy(self.root, task_id):
                return "queued", None, "task lock held by another executor"
            selection = self._select_for(role, required_capabilities, preferred_agent_id)
            agent = selection[0]
            if agent is None:
                return "queued", None, selection[1]
            if not self.claims.try_acquire(task_id, owner):
                return "queued", None, "coordinator claim held by another process"
            try:
                leases_mod.acquire_lease(self.root, task_id, stage="resume", pid=os.getpid(), identity=owner)
            except leases_mod.LeaseHeldError:
                self.claims.release(task_id)
                return "queued", None, "task lease held by another live process"
            except Exception as exc:
                self.claims.release(task_id)
                return "queued", None, f"cannot acquire task lease: {type(exc).__name__}"
            try:
                if not self.pool.reserve(agent.agent_id):
                    leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                    self.claims.release(task_id)
                    return "queued", None, "agent concurrency limit reached"
                handle = self.backend.resume(task_id, agent)
                try:
                    _remember_executor(self.root, task_id, handle)
                except Exception as exc:
                    leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                    self.claims.release(task_id)
                    self.pool.release(agent.agent_id)
                    return "queued", None, f"resume start failed: cannot record executor: {type(exc).__name__}: {exc}"
            except Exception as exc:
                leases_mod.release_lease(self.root, task_id, pid=os.getpid())
                self.claims.release(task_id)
                self.pool.release(agent.agent_id)
                return "queued", None, f"resume start failed: {type(exc).__name__}: {exc}"
            with self._lock:
                self._active[task_id] = handle
            return "running", agent, ""

    def _select_for(self, role, required_capabilities, preferred_agent_id):
        if preferred_agent_id:
            getter = getattr(self.pool, "get", None)
            reservable = getattr(self.pool, "reserved", None)
            agent = getter(preferred_agent_id) if callable(getter) else None
            if agent is None:
                return None, f"preferred agent not found: {preferred_agent_id}"
            if not agent.enabled or (agent.paid and not getattr(self.pool, "allow_paid", False)):
                return None, f"preferred agent not allowed: {preferred_agent_id}"
            if callable(reservable) and int(reservable(agent.agent_id)) >= agent.max_concurrency:
                return None, "preferred agent is busy"
            return agent, ""
        result = self.pool.select(role, required_capabilities=required_capabilities)
        return (result.agent, result.reason) if result.agent is None else (result.agent, "")

    def collect(self, task_id: str) -> tuple[ExecutionResult | None, str]:
        """Collect one active task; releases resources on any terminal outcome."""
        with self._lock:
            handle = self._active.get(task_id)
            if handle is None:
                return None, "not active"
            result = self.backend.collect(handle)
            if result.status in {"completed", "failed", "cancelled", "paused", "unknown"}:
                self._finish(task_id, handle, result)
            return result, ""

    def _finish(self, task_id: str, handle: ExecutionHandle, result: ExecutionResult) -> None:
        try:
            self.pool.release(handle.agent_id)
        finally:
            leases_mod.release_lease(self.root, task_id, pid=os.getpid())
        self.claims.release(task_id)
        with self._lock:
            self._active.pop(task_id, None)

    def abort(self, task_id: str) -> bool:
        with self._lock:
            handle = self._active.get(task_id)
            if handle is None:
                return False
            handle.cancel()
            self._finish(task_id, handle, ExecutionResult(
                True, "cancelled", None, _leaf_status(self.root, task_id), handle.agent_id, task_id,
                "cancelled by coordinator",
            ))
            return True


def _remember_executor(root: Path, task_id: str, handle: ExecutionHandle | None) -> None:
    """Record the executor child PID/identity next to the coordinator lease.

    The lease owner is the coordinator (it holds the claim); the actual
    ``watch``/executor process is a child.  Cancellation must kill the child,
    not the coordinator, so the child PID/identity is persisted in the lease.
    """
    if handle is None or not handle.pid:
        return
    lease = leases_mod.read_lease(root, task_id)
    if not lease or int(lease.get("pid", -1)) != os.getpid():
        return  # not our lease; never overwrite another owner's record
    lease["executor_pid"] = int(handle.pid)
    lease["executor_identity"] = leases_mod.pid_identity(int(handle.pid))
    lease["executor_process_group"] = True
    leases_mod.write_json_file(leases_mod.lease_path(root, task_id), lease)


def task_lock_busy(root: Path, task_id: str) -> bool:
    """Existing orchestrator task lock (authoritative execution mutex)."""
    from .leases import task_lock_busy as _busy

    try:
        return bool(_busy(root, task_id))
    except Exception:
        # Fail closed: if the lock cannot be inspected, do not start a second executor.
        return True


def _terminate_process(pid: int, identity: Any = None, grace_seconds: float = 5.0) -> bool:
    """Terminate a recorded lease owner, verifying identity before each signal."""
    deadline = time.monotonic() + max(0.0, grace_seconds)

    def alive() -> bool:
        if identity is None:
            return pid_is_alive(pid)
        return process_matches(pid, identity)

    while time.monotonic() < deadline:
        if not alive():
            return True
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                return not alive()
        time.sleep(0.1)
    if alive():
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.2)
    return not alive()


TERMINAL_LEAF_STATUSES = {
    "completed", "failed", "cancelled", "reviewed",
    "changes_required", "review_incomplete",
    "plan_failed", "execution_failed", "review_failed",
}


def abort_task(root: Path, task_id: str, *, executor_pid: int | None = None,
               executor_identity: Any = None) -> tuple[bool, str]:
    """Abort a leaf that may live outside this coordinator's active handles.

    Safety rules:
      * a live lease owner is terminated only after its PID/start-time identity
        matches the lease, then the lease is released;
      * a task lock held without a lease is never guessed at -- return False so
        a human/supervisor resolves it instead of killing an unknown owner;
      * the leaf is marked ``cancelled`` only after the executor/lease is gone.

    ``executor_pid`` may be supplied by the caller that owns the active handle
    (e.g. the coordinator cancelling its own child); this lets cancellation not
    depend on a stale/incomplete lease record while still requiring the PID to
    be killed before the leaf is marked cancelled.
    """
    root = Path(root)
    store = TaskStore(root)
    try:
        leaf = store.load(task_id)
    except Exception:
        leaf = None
    if leaf is not None and str(leaf.get("status", "")) in TERMINAL_LEAF_STATUSES:
        try:
            leases_mod.release_lease(root, task_id)
        except Exception:
            pass
        return True, "already terminal; lease cleaned"

    lease = leases_mod.read_lease(root, task_id)
    if executor_pid is None:
        executor_pid = lease.get("executor_pid") if isinstance(lease, dict) else None
        executor_identity = lease.get("executor_identity") if isinstance(lease, dict) else None
    elif executor_identity is None:
        try:
            executor_identity = leases_mod.pid_identity(int(executor_pid))
        except Exception:
            executor_identity = None
    lease_live = bool(lease) and leases_mod.lease_owner_alive(lease)
    if executor_pid:
        if not _terminate_process(int(executor_pid), executor_identity):
            return False, "executor could not be terminated"
        # The lease owner may be a coordinator that is still alive; release the
        # lease by its recorded owner after the executor is gone.
        try:
            leases_mod.release_lease(root, task_id, pid=int(lease.get("pid", os.getpid())))
        except Exception:
            pass
    elif lease_live:
        return False, ("lease owner is alive but executor PID is not recorded; refusing to kill "
                      "the lease owner (it may be a coordinator); manual termination required")
    elif task_lock_busy(root, task_id):
        return False, ("task lock is held by an executor without a lease; "
                      "manual termination required (not guessing at an unknown owner)")
    elif lease is not None:
        return False, ("lease exists without executor PID; manual termination required "
                      "(refusing to guess at an unknown executor)")

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and task_lock_busy(root, task_id):
        time.sleep(0.1)
    if task_lock_busy(root, task_id):
        return False, "task lock is still held after abort attempt"

    try:
        leaf = store.load(task_id)
    except Exception:
        return False, "leaf disappeared while aborting"
    if str(leaf.get("status", "")) in TERMINAL_LEAF_STATUSES:
        return True, "already terminal"
    leaf["status"] = "cancelled"
    leaf["error"] = "cancelled by coordinator after aborting executor"
    leaf["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        store.save(leaf)
    except Exception as exc:
        return False, f"could not mark leaf cancelled: {exc}"
    return True, "executor aborted and leaf cancelled"