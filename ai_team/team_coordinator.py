"""Autonomous team coordinator: plan -> DAG -> real dispatch -> supervise.

This is the missing coordination layer, not a replacement for the existing
executor.  It uses:

* :mod:`ai_team.coordination_contracts` for validated plans/handoffs/events;
* :mod:`ai_team.task_graph` for readiness, conflicts and aggregation;
* :mod:`ai_team.agent_dispatch` for agent selection, claims, leases and the
  real ``orchestrator watch`` process;
* :mod:`ai_team.team_supervisor` for task-state recovery policy;
* :mod:`ai_team.coordination_events` over the existing event journal;
* :mod:`ai_team.coordination_adapter` for read-only Hub ownership checks.

No file outside the coordinator's own state/scope is rewritten.  The executor
creates isolated Git worktrees and leaves them for review; the coordinator does
not merge, deploy or delete worktrees.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from . import coordination_adapter as governance
from . import leases as leases_mod
from .agent_dispatch import (
    AgentSpec,
    AgentPool,
    DispatchError,
    ExecutionBackend,
    ExecutionHandle,
    ExecutionResult,
    OrchestratorWatchBackend,
    TERMINAL_LEAF_STATUSES,
    TaskDispatcher,
    abort_task,
    default_agent_pool,
    task_lock_busy,
)
from .coordination_adapter import CoordinationAdapter
from .coordination_contracts import (
    EVENT_TYPES,
    MAX_CONTEXT_CHARS,
    Plan,
    PlanConstraints,
    PlanValidationError,
    SubTask,
    AcceptanceCriterion,
    Handoff,
    new_plan_id,
    subtask_id as make_subtask_id,
)
from .coordination_events import EventPublisher
from .task_store import TaskStore
from .task_graph import (
    BLOCKED,
    CANCELLED,
    COMPLETED,
    FAILED,
    PAUSED,
    RECOVERING,
    RETRYING,
    RUNNING,
    UNKNOWN,
    WAITING,
    RuntimeTask,
    TaskGraph,
    paths_overlap,
    human_waiting_reasons,
)
from .team_supervisor import (
    SupervisorConfig,
    TaskSupervisor,
)

COORDINATION_SCHEMA_VERSION = 1
MAX_REQUEST_CHARS = 50_000
MAX_PLAN_ATTEMPTS = 3
ORCHESTRATOR_PATH = Path(".codex/tools/ai_team_orchestrator.py")
_STATE_VERSION = 1


class CoordinatorError(RuntimeError):
    pass


class PlanRejected(CoordinatorError):
    def __init__(self, errors: Sequence[tuple[str, str] | str], raw: str | None = None):
        normalized: list[tuple[str, str]] = []
        for item in errors:
            if isinstance(item, str):
                normalized.append(("plan", item))
            else:
                path, message = item
                normalized.append((str(path), str(message)))
        self.errors = normalized
        self.raw = raw
        super().__init__("; ".join(f"{path}: {message}" for path, message in self.errors[:12]))


class PlannerUnavailable(CoordinatorError):
    pass


class Planner(Protocol):
    source: str

    def produce(
        self,
        *,
        request: str,
        title: str,
        workflow: str,
        constraints: PlanConstraints,
        context: str,
        attempt: int,
        feedback: Sequence[str],
    ) -> str:
        """Return a JSON object (as text) for the plan."""


class RouterPlanner:
    """Real planner through the existing Router, free routes only.

    The Router Policy remains the authority for model/route selection and paid
    controls.  This adapter only asks the existing ``planner`` role for JSON;
    it never chooses a paid route and never invents a plan when the Router is
    unavailable.
    """

    source = "router"

    def __init__(
        self,
        root: Path,
        *,
        orchestrator_path: Path | None = None,
        max_output_tokens: int = 6000,
        timeout_seconds: int = 300,
    ):
        self.root = Path(root).expanduser().resolve()
        self.orchestrator_path = (
            Path(orchestrator_path).expanduser().resolve()
            if orchestrator_path is not None
            else self.root / ORCHESTRATOR_PATH
        )
        self.max_output_tokens = max(256, int(max_output_tokens))
        self.timeout_seconds = max(30, int(timeout_seconds))

    def _module(self) -> Any:
        spec = importlib.util.spec_from_file_location(
            "ai_team_orchestrator_for_coordinator", self.orchestrator_path
        )
        if spec is None or spec.loader is None:
            raise PlannerUnavailable(f"orchestrator not importable: {self.orchestrator_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def produce(
        self,
        *,
        request: str,
        title: str,
        workflow: str,
        constraints: PlanConstraints,
        context: str,
        attempt: int,
        feedback: Sequence[str],
    ) -> str:
        try:
            module = self._module()
        except Exception as exc:  # noqa: BLE001
            raise PlannerUnavailable(f"orchestrator import failed: {type(exc).__name__}") from exc
        generator = getattr(module, "_router_generate_ex", None)
        if generator is None:
            raise PlannerUnavailable("existing Router generator interface is unavailable")
        constraints_text = (
            f"max_subtasks={constraints.max_subtasks}; max_depth={constraints.max_depth}; "
            f"max_parallel={constraints.max_parallel}; max_repair_cycles={constraints.max_repair_cycles}; "
            f"max_context_chars={constraints.max_context_chars}"
        )
        feedback_text = "\n".join(f"- {item}" for item in feedback[-8:]) or "- нет"
        context_text = context[:4000] if context else "нет"
        prompt = f"""Раз составь структурированный план задачи. Верни ТОЛЬКО JSON без пояснений и без markdown-кода.

Схема (пример):
{{
  "goal": "что должно быть достигнуто",
  "expected_result": "из чего пользователь увидит результат",
  "workflow": "implement|analysis|docs|fix",
  "subtasks": [
    {{
      "id": "unique-id",
      "parent_id": "root-id",
      "title": "короткий заголовок",
      "description": "что сделать",
      "expected_result": "из чего будет понятно, что сделано",
      "role": "coder|reviewer|tester|planner|general",
      "acceptance_criteria": [
        {{"id": "ac1", "description": "проверяемый критерий", "kind": "test|review|manual|command", "required": true}}
      ],
      "allowed_paths": ["relative/path.py"],
      "dependencies": [],
      "priority": "low|normal|high|critical",
      "workflow": "implement|analysis|docs|fix",
      "optional": false,
      "read_only": false,
      "max_repair_cycles": 2,
      "timeout_minutes": 60
    }}
  ]
}}

Правила:
- Не больше {constraints.max_subtasks} подзадач; не больше {constraints.max_depth} уровней вложенности по parent_id.
- Каждая подзадача: уникальный id, родитель (root-id или другая подзадача), роль, ожидаемый результат, хотя бы один критерий приёмки, точный список файлов (или read_only=true), зависимости, приоритет.
- Зависимости — только существующие id, без циклов и без зависимости от себя.
- Параллелизм: не более {constraints.max_parallel} одновременно. Один и тот же файл не должен быть у двух независимых подзадач; если нужно — поставь зависимость.
- Не создавай десятки мелких задач. Объединяй связанную работу. Для простой задачи используй 1-2 подзадачи.
- analysis/read-only: read_only=true и allowed_paths=[].
- Не включай секреты, полные промпты, tool calls или chain-of-thought.

Задача: {title}
Запрос: {request[:12000]}
Workflow: {workflow}
Ограничения: {constraints_text}
Ранее отклонённый план (исправь):
{feedback_text}
Дополнительный контекст (уже готово/важно):
{context_text}
Попытка {attempt + 1}. Верни только JSON."""
        system = ("Ты строгий планировщик. Не выдумывай файлы и зависимости. "
                  "Только JSON, умещающийся в схему и ограничения.")
        try:
            text, _identity, _tools, _in_tokens, _out_tokens = generator(
                self.root,
                "planner",
                prompt,
                system,
                self.max_output_tokens,
                task_id=None,
                timeout_seconds=self.timeout_seconds,
            )
        except TypeError:
            # Older signatures do not accept timeout_seconds.
            text, _identity, _tools, _in_tokens, _out_tokens = generator(
                self.root, "planner", prompt, system, self.max_output_tokens, task_id=None
            )
        except Exception as exc:
            raise PlannerUnavailable(f"Router planner failed: {type(exc).__name__}: {str(exc)[:300]}") from exc
        if not isinstance(text, str) or not text.strip():
            raise PlannerUnavailable("Router planner returned an empty response")
        return text


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("JSON object not found")
    value = json.loads(cleaned[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("planner JSON must be an object")
    return value


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class CoordinatorConfig:
    max_parallel: int = 2
    planner_retries: int = 2
    max_attempts: int = 3
    supervisor: SupervisorConfig = field(default_factory=SupervisorConfig)
    emit_events: bool = True
    paused_retry_seconds: float = 60.0
    max_pause_waits: int = 12
    poll_interval_seconds: float = 1.0
    max_runtime_seconds: float | None = None
    max_context_chars: int = MAX_CONTEXT_CHARS

    def __post_init__(self) -> None:
        if self.max_parallel < 1 or self.max_parallel > 4:
            raise ValueError("max_parallel must be 1..4")
        if self.planner_retries < 0 or self.planner_retries > MAX_PLAN_ATTEMPTS:
            raise ValueError("planner_retries out of range")
        if self.max_attempts < 1 or self.max_attempts > 10:
            raise ValueError("max_attempts out of range")
        if self.max_context_chars > MAX_CONTEXT_CHARS:
            raise ValueError("max_context_chars exceeds the contract limit")


@dataclass(frozen=True)
class CoordinatorResult:
    plan_id: str
    status: str
    summary: str
    subtasks: tuple[dict[str, Any], ...]
    event_errors: tuple[str, ...] = ()
    governance_available: bool = False
    delegation_p09: str = "open"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": COORDINATION_SCHEMA_VERSION,
            "plan_id": self.plan_id,
            "status": self.status,
            "summary": self.summary,
            "subtasks": list(self.subtasks),
            "event_errors": list(self.event_errors),
            "governance_available": self.governance_available,
            "delegation_p09": self.delegation_p09,
        }


class TeamCoordinator:
    def __init__(
        self,
        root: str | Path,
        *,
        planner: Planner | None = None,
        backend: ExecutionBackend | None = None,
        pool: AgentPool | None = None,
        config: CoordinatorConfig | None = None,
        state_dir: str | Path | None = None,
        governance: CoordinationAdapter | None = None,
        emit_events: bool | None = None,
        clock: Callable[[], float] = time.time,
        allow_mock_backend: bool = False,
    ):
        self.root = Path(root).expanduser().resolve()
        self.config = config or CoordinatorConfig()
        self.state_dir = (
            Path(state_dir).expanduser().resolve()
            if state_dir
            else leases_mod.orchestrator_state_dir(self.root) / "coordinator"
        )
        self.plans_dir = self.state_dir / "plans"
        self.runs_dir = self.state_dir / "runs"
        self.dispatch_dir = self.state_dir / "dispatch"
        for directory in (self.state_dir, self.plans_dir, self.runs_dir, self.dispatch_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.planner = planner or RouterPlanner(self.root)
        self.backend = backend or OrchestratorWatchBackend(self.root)
        if getattr(self.backend, "is_mock", False) and not allow_mock_backend:
            raise ValueError("mock backend requires allow_mock_backend=True (tests only)")
        self.pool = pool or default_agent_pool()
        self.dispatcher = TaskDispatcher(
            self.root,
            pool=self.pool,
            backend=self.backend,
            state_dir=self.dispatch_dir,
            max_parallel=self.config.max_parallel,
            clock=clock,
        )
        self.supervisor = TaskSupervisor(
            self.state_dir / "supervision",
            config=self.config.supervisor,
            clock=clock,
        )
        self.governance = governance or CoordinationAdapter(self.root)
        self.emit_events = self.config.emit_events if emit_events is None else bool(emit_events)
        self.events = (
            EventPublisher(self.root) if self.emit_events else None
        )
        self._clock = clock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._orchestrator_cache: Any | None = None
        self._event_errors: list[str] = []

    # -- persistence --------------------------------------------------------

    def _plan_path(self, plan_id: str) -> Path:
        return self.plans_dir / f"{plan_id}.json"

    def _run_path(self, plan_id: str) -> Path:
        return self.runs_dir / f"{plan_id}.json"

    def _save_plan(self, plan: Plan) -> None:
        _atomic_write_json(self._plan_path(plan.id), plan.to_dict())

    def _load_plan(self, plan_id: str) -> Plan:
        data = _read_json(self._plan_path(plan_id))
        if data is None:
            raise CoordinatorError(f"plan not found: {plan_id}")
        plan = Plan.from_dict(data)
        errors = plan.validate()
        if errors:
            raise CoordinatorError(f"stored plan is invalid: {errors[:3]}")
        return plan

    def _new_runtime(self, plan: Plan) -> dict[str, Any]:
        return {
            "schema_version": _STATE_VERSION,
            "plan_id": plan.id,
            "status": "active",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "baseline": None,
            "paused": False,
            "cancelled": False,
            "pause_count": 0,
            "subtasks": {
                subtask.id: {
                    "status": "pending",
                    "attempt": 0,
                    "leaf_task_id": None,
                    "assignee": None,
                    "started_at": None,
                    "completed_at": None,
                    "error": None,
                    "last_reason": None,
                    "next_retry_at": None,
                    "pause_count": 0,
                    "handoff": None,
                }
                for subtask in plan.subtasks
            },
        }

    def _load_runtime(self, plan_id: str, *, create: bool = False) -> dict[str, Any] | None:
        data = _read_json(self._run_path(plan_id))
        if data is None:
            if not create:
                return None
            plan = self._load_plan(plan_id)
            data = self._new_runtime(plan)
            _atomic_write_json(self._run_path(plan_id), data)
        return data

    def _save_runtime(self, runtime: Mapping[str, Any]) -> None:
        payload = dict(runtime)
        payload["updated_at"] = _now_iso()
        _atomic_write_json(self._run_path(str(runtime["plan_id"])), payload)

    @contextmanager
    def _plan_lock(self, plan_id: str):
        import fcntl

        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.state_dir / "locks" / f"{plan_id}.lock"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        stream = os.fdopen(descriptor, "a+", encoding="utf-8")
        deadline = time.monotonic() + 30.0
        try:
            os.fchmod(stream.fileno(), 0o600)
            while True:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise CoordinatorError(
                            f"plan {plan_id} is locked by another coordinator for more than 30s"
                        )
                    time.sleep(0.05)
            yield
        finally:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()

    # -- planning -----------------------------------------------------------

    def create_plan(
        self,
        request: str,
        *,
        title: str | None = None,
        workflow: str = "implement",
        constraints: Mapping[str, Any] | None = None,
        context: str = "",
    ) -> Plan:
        request = (request or "").strip()
        if not request:
            raise ValueError("запрос не может быть пустым")
        if len(request) > MAX_REQUEST_CHARS:
            raise ValueError(f"запрос слишком длинный (максимум {MAX_REQUEST_CHARS} символов)")
        if workflow not in {"implement", "analysis", "docs", "fix"}:
            raise ValueError(f"неизвестный workflow: {workflow}")
        parsed_constraints = PlanConstraints.from_dict(constraints) if constraints else PlanConstraints()
        plan_title = (title or request.splitlines()[0][:120]).strip()[:180] or "AI Team task"
        feedback: list[str] = []
        raw: str | None = None
        attempts = max(0, self.config.planner_retries)
        for attempt in range(attempts + 1):
            raw = self.planner.produce(
                request=request,
                title=plan_title,
                workflow=workflow,
                constraints=parsed_constraints,
                context=context,
                attempt=attempt,
                feedback=feedback,
            )
            try:
                plan = self._build_plan(
                    raw,
                    request=request,
                    title=plan_title,
                    workflow=workflow,
                    constraints=parsed_constraints,
                    source=getattr(self.planner, "source", "custom"),
                    attempt=attempt,
                )
            except Exception as exc:  # noqa: BLE001
                feedback.append(f"plan parse/build failed: {type(exc).__name__}: {str(exc)[:300]}")
                continue
            errors = plan.validate()
            if not errors:
                plan = replace(plan, status="validated", updated_at=_now_iso())
                self._save_plan(plan)
                self._emit(
                    "task.plan_validated",
                    task_id=plan.id,
                    status="validated",
                    message=f"План провалидирован: {len(plan.subtasks)} подзадач.",
                    data={"subtask_count": len(plan.subtasks), "source": plan.source},
                )
                return plan
            feedback.extend(f"{path}: {message}" for path, message in errors[:8])
        raise PlanRejected(feedback or [("plan", "планировщик не вернул корректный план")], raw)

    def register_plan(self, plan: Plan) -> Plan:
        """Persist an already-built/validated plan for a later start/step."""
        errors = plan.validate()
        if errors:
            raise PlanRejected(errors)
        self._save_plan(plan)
        self._load_runtime(plan.id, create=True)
        return plan

    def _build_plan(
        self,
        raw: str,
        *,
        request: str,
        title: str,
        workflow: str,
        constraints: PlanConstraints,
        source: str,
        attempt: int,
    ) -> Plan:
        value = _extract_json_object(raw)
        if "plan" in value and isinstance(value["plan"], dict):
            value = value["plan"]
        goal = str(value.get("goal") or request[:1000]).strip()
        expected = str(value.get("expected_result") or "Результат, описанный в запросе, должен быть проверен критериями приёмки.").strip()
        items = value.get("subtasks")
        if not isinstance(items, list) or not items:
            raise ValueError("план не содержит subtasks")
        if len(items) > constraints.max_subtasks:
            raise ValueError(f"больше подзадач, чем разрешено: {len(items)} > {constraints.max_subtasks}")
        plan_id = new_plan_id()
        subtasks: list[SubTask] = []
        seen_ids: set[str] = set()
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"subtasks[{index}] must be an object")
            subtask_id = str(item.get("id") or make_subtask_id("task", index))
            if subtask_id in seen_ids:
                raise ValueError(f"duplicate subtask id: {subtask_id}")
            seen_ids.add(subtask_id)
            parent = item.get("parent_id") or plan_id
            title = str(item.get("title") or "")[:200].strip()
            description = str(item.get("description") or "")[:8000].strip()
            expected_result = str(item.get("expected_result") or "")[:4000].strip()
            if not title or not description or not expected_result:
                raise ValueError(f"subtasks[{index}] must have title/description/expected_result")
            role = str(item.get("role") or "general")
            if role not in {"planner", "coder", "reviewer", "tester", "general"}:
                raise ValueError(f"subtasks[{index}] has unknown role: {role}")
            raw_criteria = item.get("acceptance_criteria")
            if not isinstance(raw_criteria, list) or not raw_criteria:
                raise ValueError(f"subtasks[{index}] must have acceptance_criteria")
            criteria = tuple(
                AcceptanceCriterion(
                    id=str(c["id"]),
                    description=str(c["description"]),
                    kind=str(c["kind"]),
                    required=bool(c.get("required", True)),
                    command=c.get("command"),
                )
                for c in raw_criteria
                if isinstance(c, dict) and c.get("description")
            )
            if not criteria:
                raise ValueError(f"subtasks[{index}] has no usable acceptance criteria")
            paths = tuple(dict.fromkeys(str(p) for p in (item.get("allowed_paths") or [])))
            read_only = bool(item.get("read_only", False))
            if read_only:
                paths = ()
            elif not paths:
                raise ValueError(f"subtasks[{index}] must have allowed_paths or read_only=true")
            dependencies = tuple(dict.fromkeys(str(d) for d in (item.get("dependencies") or [])))
            subtasks.append(
                SubTask(
                    id=subtask_id,
                    parent_id=str(parent),
                    title=title,
                    description=description,
                    expected_result=expected_result,
                    role=role,
                    acceptance_criteria=criteria,
                    allowed_paths=paths,
                    dependencies=dependencies,
                    priority=str(item.get("priority") or "normal"),
                    status="pending",
                    assignee=None,
                    workflow=str(item.get("workflow") or workflow),
                    optional=bool(item.get("optional", False)),
                    read_only=read_only,
                    max_repair_cycles=int(item.get("max_repair_cycles", constraints.max_repair_cycles)),
                    timeout_minutes=int(item.get("timeout_minutes", 60)),
                    context_refs=tuple(str(c) for c in (item.get("context_refs") or [])[:20]),
                    created_at=_now_iso(),
                )
            )
        return Plan(
            id=plan_id,
            root_task_id=plan_id,
            goal=goal[:4000],
            expected_result=expected[:4000],
            subtasks=tuple(subtasks),
            status="draft",
            source=source,
            workflow=workflow,
            constraints=constraints,
            metadata={
                "planner": source,
                "attempts": attempt,
                "prompt_version": "coordinator-plan-v1",
                "request_chars": len(request),
            },
        )

    # -- execution state ----------------------------------------------------

    def _runtime_states(self, runtime: Mapping[str, Any]) -> dict[str, RuntimeTask]:
        result: dict[str, RuntimeTask] = {}
        for subtask_id, state in (runtime.get("subtasks") or {}).items():
            result[subtask_id] = RuntimeTask(
                subtask_id=subtask_id,
                status=str(state.get("status") or "pending"),
                assignee=state.get("assignee"),
                attempt=int(state.get("attempt") or 0),
                next_retry_at=float(state["next_retry_at"]) if state.get("next_retry_at") else None,
                last_error=state.get("error"),
                optional=bool(state.get("optional", False)),
                allowed_paths=tuple(state.get("allowed_paths") or ()),
                handoff_summary=(state.get("handoff") or {}).get("summary"),
            )
        return result

    def _sync_runtime(self, runtime: dict[str, Any], plan: Plan) -> None:
        """Reconcile runtime with the authoritative TaskStore (never invent state)."""
        store = TaskStore(self.root)
        subtasks = {s.id: s for s in plan.subtasks}
        now = time.time()
        for subtask_id, state in (runtime.get("subtasks") or {}).items():
            subtask = subtasks.get(subtask_id)
            if subtask is None:
                continue
            leaf_id = state.get("leaf_task_id")
            if not leaf_id:
                continue
            try:
                leaf = store.load(leaf_id)
            except Exception:
                if state.get("status") not in {"completed", "failed", "cancelled"}:
                    state["status"] = "unknown"
                    state["last_reason"] = "leaf task record missing"
                continue
            leaf_status = str(leaf.get("status", ""))
            terminal_failed = {
                "plan_failed", "execution_failed", "review_failed",
                "changes_required", "review_incomplete",
            }
            if leaf_status == "reviewed":
                new_status = COMPLETED
            elif leaf_status in terminal_failed:
                new_status = FAILED
            elif leaf_status in {"interrupted", "quota_paused", "router_paused"}:
                new_status = RETRYING if leaf_status == "interrupted" else PAUSED
            elif leaf_status in {"cancelled"}:
                new_status = "cancelled"
            elif leaf_status in {"planning", "executing", "reviewing", "created", "planned", "executed"}:
                new_status = RUNNING
            else:
                new_status = str(state.get("status") or "unknown")
            if new_status != state.get("status"):
                state["status"] = new_status
                state["last_reason"] = f"task_store:{leaf_status}"
            if leaf_status in terminal_failed and not state.get("error"):
                state["error"] = str(leaf.get("error") or "executor failed")[:1000]
            if leaf_status == "reviewed" and not state.get("completed_at"):
                state["completed_at"] = leaf.get("updated_at") or _now_iso()
            # Persist allowed paths for scheduling/conflict checks.
            state["allowed_paths"] = list(subtask.allowed_paths)
            state["optional"] = bool(subtask.optional)
            state["read_only"] = bool(subtask.read_only)

    def _ensure_leaf(self, plan: Plan, subtask: SubTask, runtime: dict[str, Any], state: dict[str, Any]) -> str:
        existing = state.get("leaf_task_id")
        if existing:
            try:
                TaskStore(self.root).load(existing)
                return str(existing)
            except Exception:
                # If the record disappeared, do not silently overwrite a
                # completed/failed leaf; create a new one only when never run.
                if state.get("attempt", 0) == 0 and state.get("status") in {"pending", "ready"}:
                    pass
                else:
                    raise CoordinatorError(f"leaf task {existing} is missing and cannot be recreated safely")
        handoffs = self._gather_handoffs(plan, runtime, subtask)
        leaf_id = self._create_leaf(plan, subtask, handoffs)
        state["leaf_task_id"] = leaf_id
        self._emit(
            "task.queued",
            task_id=leaf_id,
            parent_task_id=plan.id,
            status="queued",
            message=f"Подзадача {subtask.id} поставлена в очередь исполнителя.",
            agent_id=None,
            role=subtask.role,
            stage=None,
            data={"subtask_id": subtask.id, "parent_subtask_id": subtask.parent_id},
        )
        return leaf_id

    def _create_leaf(
        self,
        plan: Plan,
        subtask: SubTask,
        handoffs: tuple[Handoff, ...],
    ) -> str:
        baseline = self._ensure_baseline(plan, runtime=None) if False else None  # placeholder for clarity
        baseline = self._baseline_for_plan(plan)
        request = self._leaf_request(plan, subtask, handoffs)
        markdown = self._render_leaf_plan(plan, subtask, handoffs)
        # Verify the renderer against the real orchestrator parser before
        # persisting anything; this is not a mock path.
        parser = self._orchestrator_module()
        try:
            parsed_paths = parser.allowed_plan_paths(markdown)
        except Exception as exc:
            raise CoordinatorError(f"leaf plan is not executable by the orchestrator: {exc}") from exc
        if subtask.read_only:
            if parsed_paths != []:
                raise CoordinatorError("read-only leaf rendered with writable paths")
        else:
            if set(parsed_paths) != set(subtask.allowed_paths):
                raise CoordinatorError(
                    "leaf plan paths do not match the approved scope: "
                    f"{sorted(set(parsed_paths))} != {list(subtask.allowed_paths)}"
                )
        store = TaskStore(self.root)
        item = store.create(
            title=subtask.title[:200],
            request=request[:49000],
            baseline_paths=list(baseline["paths"]),
            baseline_hashes=dict(baseline["hashes"]),
            baseline_commit=baseline["commit"],
            auto_pipeline=True,
            planner_mode="router",
            reviewer_mode="router",
            isolate=True,
        )
        item["plan"] = markdown
        item["status"] = "planned"
        item["active_stage"] = ""
        item["analysis_only"] = bool(subtask.read_only)
        item["auto_pipeline"] = True
        item["isolate"] = True
        item["planner_mode"] = "router"
        item["reviewer_mode"] = "router"
        item["repair_cycles"] = 0
        item["coordinator_plan_id"] = plan.id
        item["coordinator_subtask_id"] = subtask.id
        item["coordinator_role"] = subtask.role
        item["coordinator_workflow"] = subtask.workflow
        item["coordinator_parent_plan"] = plan.root_task_id
        item["parent_task_id"] = plan.root_task_id
        store.save(item)
        return str(item["id"])

    def _baseline_for_plan(self, plan: Plan) -> dict[str, Any]:
        runtime = self._load_runtime(plan.id, create=False)
        if runtime and runtime.get("baseline"):
            return runtime["baseline"]
        module = self._orchestrator_module()
        commit = module.git_head_commit(self.root)
        paths = module.git_status_paths(self.root)
        hashes = module.hash_dirty_paths(self.root, paths)
        return {"commit": commit, "paths": paths, "hashes": hashes}

    def _ensure_baseline(self, plan: Plan, runtime: dict[str, Any] | None = None) -> dict[str, Any]:
        runtime = runtime or self._load_runtime(plan.id, create=True)
        if not runtime.get("baseline"):
            baseline = self._baseline_for_plan(plan)
            runtime["baseline"] = baseline
            self._save_runtime(runtime)
        return runtime["baseline"]

    def _orchestrator_module(self) -> Any:
        if self._orchestrator_cache is not None:
            return self._orchestrator_cache
        path = self.root / ORCHESTRATOR_PATH
        if not path.is_file():
            raise CoordinatorError(f"orchestrator not found: {path}")
        spec = importlib.util.spec_from_file_location("ai_team_orchestrator_for_coordinator", path)
        if spec is None or spec.loader is None:
            raise CoordinatorError("orchestrator is not importable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._orchestrator_cache = module
        return module

    def _leaf_request(self, plan: Plan, subtask: SubTask, handoffs: tuple[Handoff, ...]) -> str:
        parts = [
            f"Задача: {subtask.title}",
            f"Описание: {subtask.description}",
            f"Ожидаемый результат: {subtask.expected_result}",
            "Критерии приёмки:",
            *[f"- [{c.id}] ({c.kind}, {'required' if c.required else 'optional'}) {c.description}" for c in subtask.acceptance_criteria],
        ]
        if handoffs:
            parts.append("Контекст предыдущих исполнителей (только необходимое):")
            parts.append(handoffs[-1].context_block() if len(handoffs) == 1 else _combined_handoffs(handoffs, self.config.max_context_chars).context_block())
        parts.append("Ограничения:")
        parts.append("- Не коммить, не merge, не deploy и не трогай чужие работы.")
        parts.append("- Работай только в разрешённых файлах; не выходи за их пределы.")
        parts.append("- Не удаляй незавершённые worktree и не переписывай Git-историю.")
        return "\n".join(parts)[:49000]

    def _render_leaf_plan(self, plan: Plan, subtask: SubTask, handoffs: tuple[Handoff, ...]) -> str:
        lines = [
            "Планировщик: Team Coordinator (coordination schema v1)",
            "",
            f"Родительская задача: {plan.root_task_id}",
            f"Подзадача: {subtask.id} — {subtask.title}",
            f"Роль: {subtask.role}",
            f"Приоритет: {subtask.priority}",
            f"Тип работы: {subtask.workflow}",
        ]
        if subtask.dependencies:
            lines.append(f"Зависимости: {', '.join(subtask.dependencies)}")
        if handoffs:
            lines.extend(["", _combined_handoffs(handoffs, self.config.max_context_chars).context_block()])
        lines.extend([
            "",
            "Ожидаемый результат: " + subtask.expected_result,
            "",
            "Критерии приёмки:",
        ])
        for criterion in subtask.acceptance_criteria:
            lines.append(
                f"- [{criterion.id}] ({criterion.kind}, {'required' if criterion.required else 'optional'}) "
                f"{criterion.description}"
            )
        lines.extend([
            "",
            "## Разрешённые к изменению файлы",
        ])
        if subtask.read_only:
            lines.append("- Нет файлов для изменения (read-only исследование)")
        else:
            for path in subtask.allowed_paths:
                lines.append(f"- `{path}`")
        lines.extend([
            "",
            "## Шаги реализации",
            "1. Прочитай текущий код и тесты в разрешённых файлах.",
            "2. Сделай минимальное изменение, соответствующее критериям приёмки.",
            "3. Проверь изменения локально; не оставляй отладочный код.",
            "4. Если проверка не проходит, исправь в рамках разрешённых файлов.",
            "",
            "## Локальные тесты",
            "- Запусти релевантные тесты и проверь, что они действительно проходят.",
            "- Если тестов нет, добавь или выполни эквивалентную проверку, если она допустима в задаче.",
            "",
            "## Риски и ограничения",
            "- Не коммить, не merge, не deploy; не переписывай Git-историю.",
            "- Не удаляй worktree и не трогай чужие изменения.",
            "- Работай только в разрешённых файлах; при необходимости остановись и сообщи.",
        ])
        if subtask.read_only:
            lines.append("- Это read-only задача: не создавай и не изменяй файлы.")
        return "\n".join(lines)

    # -- handoffs -----------------------------------------------------------

    def _gather_handoffs(
        self,
        plan: Plan,
        runtime: dict[str, Any],
        subtask: SubTask,
    ) -> tuple[Handoff, ...]:
        result: list[Handoff] = []
        for dependency in subtask.dependencies:
            state = (runtime.get("subtasks") or {}).get(dependency) or {}
            handoff = state.get("handoff")
            if isinstance(handoff, dict):
                try:
                    result.append(Handoff.from_dict(handoff))
                except Exception:
                    continue
        return tuple(result)

    def _build_handoff(
        self,
        plan: Plan,
        subtask: SubTask,
        leaf: dict[str, Any],
        runtime: dict[str, Any],
    ) -> Handoff:
        module = self._orchestrator_module()
        verdict = ""
        try:
            verdict = module.parse_review_verdict(str(leaf.get("review_report") or "")) or ""
        except Exception:
            verdict = ""
        files = list(leaf.get("new_or_changed_paths") or [])
        unexpected = list(leaf.get("unexpected_paths") or [])
        warnings: list[str] = []
        if unexpected:
            warnings.append("Вне разрешённых путей: " + ", ".join(unexpected[:20]))
        if leaf.get("preexisting_paths_modified_during_task"):
            warnings.append("Изменены ранее изменённые файлы: " + ", ".join(leaf["preexisting_paths_modified_during_task"][:20]))
        if leaf.get("disappeared_from_status_paths"):
            warnings.append("Исчезли ранее изменённые файлы: " + ", ".join(leaf["disappeared_from_status_paths"][:20]))
        tester_status = str(leaf.get("tester_status") or "")
        if tester_status in {"fail", "error", "incomplete"}:
            warnings.append(f"Тестер: {tester_status}")
        if verdict == "CHANGES_REQUIRED":
            warnings.append("Ревью: CHANGES_REQUIRED")
        elif verdict == "APPROVE":
            warnings.append("Ревью: APPROVE")
        elif verdict:
            warnings.append(f"Ревью: {verdict}")
        tests = [
            f"{check.get('name')}: {check.get('result')}"
            for check in (leaf.get("tester_checks") or [])[:20]
            if isinstance(check, dict)
        ]
        findings = [str(item) for item in (leaf.get("tester_findings") or [])[:20]]
        next_actions = [f"Устранить: {item}" for item in findings[:10]]
        if not next_actions and verdict == "CHANGES_REQUIRED":
            next_actions.append("Устранить замечания ревью в разрешённых файлах.")
        if not next_actions:
            next_actions.append("Пройти критерии приёмки и передать результат следующей подзадаче.")
        remaining = [
            dependency for dependency in subtask.dependencies
            if (runtime.get("subtasks", {}).get(dependency, {}).get("status") not in {COMPLETED, FAILED, CANCELLED})
        ]
        downstream = [
            dependent for dependent in (runtime.get("subtasks") or {})
            if dependent != subtask.id
            and (plan.subtask(dependent) is not None)
            and subtask.id in plan.subtask(dependent).dependencies
            and (runtime.get("subtasks", {}).get(dependent, {}).get("status") not in {COMPLETED, FAILED, CANCELLED})
        ]
        if downstream:
            next_actions.append("Задачи, ожидающие " + subtask.id + ": " + ", ".join(downstream[:20]))
        summary = (
            f"Подзадача {subtask.id} выполнена. Тестер: {tester_status or 'not_run'}; "
            f"ревью: {verdict or 'unknown'}; изменено файлов: {len(files)}."
        )
        return Handoff(
            subtask_id=subtask.id,
            parent_task_id=plan.root_task_id,
            summary=summary[:2000],
            files_changed=tuple(dict.fromkeys(files + unexpected))[:50],
            tests=tuple(tests),
            findings=tuple(findings),
            decisions=(),
            warnings=tuple(dict.fromkeys(warnings))[:20],
            remaining_dependencies=tuple(remaining[:20]),
            next_actions=tuple(dict.fromkeys(next_actions))[:20],
            budget_chars=min(self.config.max_context_chars, MAX_CONTEXT_CHARS),
        )

    # -- dispatch / supervision --------------------------------------------

    def _role_available(self, role: str) -> bool:
        try:
            return self.pool.select(role).agent is not None
        except Exception:
            return False

    def _governance_problem(self, subtask: SubTask) -> str | None:
        for path in subtask.allowed_paths:
            report = self.governance.check_write(path)
            if not report.allowed:
                return f"governance: {report.reason} ({path})"
        return None

    def _dispatch_ready(
        self,
        plan: Plan,
        runtime: dict[str, Any],
        states: dict[str, RuntimeTask],
        graph: TaskGraph,
        *,
        max_parallel: int,
        now: float,
    ) -> int:
        dispatched = 0
        # Retry terminal failures only when the leaf checkpoint supports it.
        for subtask in plan.subtasks:
            state = runtime["subtasks"][subtask.id]
            current = states.get(subtask.id)
            if current is None or current.status in {COMPLETED, FAILED, CANCELLED, BLOCKED, PAUSED, RUNNING, RECOVERING}:
                continue
            leaf_id = state.get("leaf_task_id")
            if not leaf_id:
                continue
            if leaf_id in self.dispatcher.active:
                # The collect loop below finishes this handle; retrying now
                # would be a double dispatch.
                continue
            try:
                leaf = TaskStore(self.root).load(leaf_id)
            except Exception:
                continue
            leaf_status = str(leaf.get("status", ""))
            if leaf_status not in {"plan_failed", "execution_failed", "review_failed"}:
                continue
            if not self._safe_retry_preconditions(leaf, subtask, state):
                continue
            if int(state.get("attempt") or 0) >= self._max_attempts_for(subtask):
                continue
            if not self._supports_retry():
                state["status"] = FAILED
                state["error"] = "safe retry is not supported by the active executor"
                self._emit("agent.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message="Safe retry unavailable; manual review required.",
                           data={"subtask_id": subtask.id})
                continue
            ok, agent, reason = self.dispatcher.retry(
                leaf_id,
                role=subtask.role,
                required_capabilities=frozenset({"tests"}) if subtask.role in {"coder", "general", "tester"} else frozenset(),
                preferred_agent_id=None,
            )
            if ok == "running" and agent is not None:
                state["status"] = RETRYING
                state["attempt"] = int(state.get("attempt") or 0) + 1
                state["assignee"] = agent.agent_id
                state["error"] = None
                state["last_reason"] = f"retry after executor failure: {leaf_status}"
                self._emit("task.retrying", task_id=leaf_id, parent_task_id=plan.id,
                           status="retrying", message=f"Повтор после ошибки {leaf_status}.",
                           agent_id=agent.agent_id, role=subtask.role, stage="execute",
                           data={"subtask_id": subtask.id, "leaf_status": leaf_status})
                dispatched += 1
            else:
                state["status"] = RETRYING
                state["next_retry_at"] = now + min(300.0, max(5.0, self.config.paused_retry_seconds))
                state["last_reason"] = f"retry not started: {reason}"
                self._emit("task.retrying", task_id=leaf_id, parent_task_id=plan.id,
                           status="retrying", message=f"Повтор отложен: {reason}",
                           data={"subtask_id": subtask.id, "reason": reason[:300]})
        # Recovery: interrupted leaves with a checkpoint can resume.
        for subtask in plan.subtasks:
            state = runtime["subtasks"][subtask.id]
            current = states.get(subtask.id)
            if current is None or current.status != RECOVERING:
                continue
            leaf_id = state.get("leaf_task_id")
            if not leaf_id:
                continue
            try:
                leaf = TaskStore(self.root).load(leaf_id)
            except Exception:
                continue
            if not self._safe_resume_preconditions(leaf, subtask, state):
                continue
            ok, agent, reason = self.dispatcher.resume(
                leaf_id,
                role=subtask.role,
                preferred_agent_id=None,
            )
            if ok == "running" and agent is not None:
                state["status"] = RUNNING
                state["attempt"] = int(state.get("attempt") or 0) + 1
                state["assignee"] = agent.agent_id
                state["last_reason"] = "resumed from checkpoint"
                self._emit("task.recovered", task_id=leaf_id, parent_task_id=plan.id,
                           status="recovering", message="Задача продолжена из checkpoint.",
                           agent_id=agent.agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id})
                dispatched += 1
            else:
                state["status"] = RECOVERING
                state["last_reason"] = f"resume not started: {reason}"
        # Paused quota/router: re-dispatch watch after the delay (it waits itself).
        for subtask in plan.subtasks:
            state = runtime["subtasks"][subtask.id]
            current = states.get(subtask.id)
            if current is None or current.status != PAUSED:
                continue
            if int(state.get("pause_count") or 0) >= self.config.max_pause_waits:
                state["status"] = BLOCKED
                state["last_reason"] = "max pause waits exceeded; manual review required"
                continue
            next_retry = state.get("next_retry_at")
            if next_retry and float(next_retry) > now:
                continue
            leaf_id = state.get("leaf_task_id")
            if not leaf_id:
                continue
            ok, agent, reason = self.dispatcher.dispatch(
                leaf_id,
                role=subtask.role,
                required_capabilities=frozenset({"tests"}) if subtask.role in {"coder", "general", "tester"} else frozenset(),
            )
            if ok == "running" and agent is not None:
                state["status"] = RUNNING
                state["attempt"] = int(state.get("attempt") or 0) + 1
                state["assignee"] = agent.agent_id
                state["pause_count"] = int(state.get("pause_count") or 0) + 1
                state["last_reason"] = "resumed after quota/cooldown wait"
                self._emit("task.resumed", task_id=leaf_id, parent_task_id=plan.id,
                           status="running", message="Пауза снята; выполнение возобновлено.",
                           agent_id=agent.agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id})
                dispatched += 1
            else:
                state["status"] = PAUSED
                state["next_retry_at"] = now + self.config.paused_retry_seconds
                state["last_reason"] = f"pause wait: {reason}"
        # Normal ready selection.
        active_paths = {
            sid: states[sid].allowed_paths
            for sid, state in states.items()
            if state.status in {RUNNING, RETRYING, RECOVERING, PAUSED}
            and sid in runtime["subtasks"]
        }
        available_roles = {role: self._role_available(role) for role in {"planner", "coder", "reviewer", "tester", "general"}}
        selected = graph.select_ready(
            states,
            max_parallel=max_parallel,
            active_paths=active_paths,
            available_roles=available_roles,
            now=now,
        )
        claimed_paths = dict(active_paths)
        for subtask_id in selected:
            subtask = plan.subtask(subtask_id)
            if subtask is None:
                continue
            state = runtime["subtasks"][subtask_id]
            if state.get("status") not in {"pending", "ready", "retrying", "recovering"}:
                continue
            # Retry/resume decisions are owned by the retry/recovery loops above;
            # re-dispatching them here would be a double dispatch.
            if state.get("status") in {RETRYING, RECOVERING}:
                continue
            # Path claims are batch-scoped: a subtask selected in the same
            # ready batch must not overlap a subtask already claimed by this
            # coordinator (including the case where both were selected before
            # either executor started).
            conflict = next(
                (other for other, paths in claimed_paths.items()
                 if other != subtask_id and paths_overlap(subtask.allowed_paths, paths)),
                None,
            )
            if conflict is not None:
                state["status"] = BLOCKED
                state["last_reason"] = f"конфликт файлов с {conflict} (в этом прогоне)"
                self._emit("task.blocked", task_id=plan.root_task_id, parent_task_id=plan.id,
                           status="blocked", message=state["last_reason"],
                           data={"subtask_id": subtask.id, "conflict_with": conflict})
                continue
            governance_problem = self._governance_problem(subtask)
            if governance_problem:
                state["status"] = BLOCKED
                state["last_reason"] = governance_problem
                self._emit("task.blocked", task_id=plan.root_task_id, parent_task_id=plan.id,
                           status="blocked", message=governance_problem,
                           data={"subtask_id": subtask_id, "reason": governance_problem[:300]})
                continue
            try:
                leaf_id = self._ensure_leaf(plan, subtask, runtime, state)
            except Exception as exc:
                state["status"] = BLOCKED
                state["last_reason"] = f"cannot create leaf: {type(exc).__name__}: {exc}"
                self._emit("task.blocked", task_id=plan.root_task_id, parent_task_id=plan.id,
                           status="blocked", message=f"Не удалось создать исполнение: {exc}",
                           data={"subtask_id": subtask_id})
                continue
            required = frozenset({"tests"}) if subtask.role in {"coder", "general", "tester"} else frozenset()
            ok, agent, reason = self.dispatcher.dispatch(
                leaf_id,
                role=subtask.role,
                required_capabilities=required,
            )
            if ok == "running" and agent is not None:
                state["status"] = RUNNING
                state["attempt"] = int(state.get("attempt") or 0) + 1
                state["assignee"] = agent.agent_id
                state["started_at"] = _now_iso()
                state["last_reason"] = None
                self._emit("task.dispatched", task_id=leaf_id, parent_task_id=plan.id,
                           status="dispatched", message=f"Подзадача {subtask.id} передана исполнителю.",
                           agent_id=agent.agent_id, role=subtask.role,
                           data={"subtask_id": subtask_id, "leaf_task_id": leaf_id})
                self._emit("agent.started", task_id=leaf_id, parent_task_id=plan.id,
                           status="running", message=f"Исполнитель {agent.agent_id} запущен.",
                           agent_id=agent.agent_id, role=subtask.role,
                           data={"subtask_id": subtask_id})
                dispatched += 1
                claimed_paths[subtask_id] = subtask.allowed_paths
            else:
                state["status"] = WAITING if self._is_waiting_reason(reason) else BLOCKED
                state["last_reason"] = reason
                if state["status"] == BLOCKED:
                    self._emit("task.blocked", task_id=leaf_id, parent_task_id=plan.id,
                               status="blocked", message=reason[:500],
                               data={"subtask_id": subtask_id, "reason": reason[:300]})
                else:
                    self._emit("agent.waiting", task_id=leaf_id, parent_task_id=plan.id,
                               status="waiting", message=reason[:500],
                               agent_id=None, role=subtask.role,
                               data={"subtask_id": subtask_id})
        return dispatched

    def _supports_retry(self) -> bool:
        return hasattr(self.dispatcher.backend, "retry") and not getattr(self.dispatcher.backend, "is_mock", False)

    def _supports_resume(self) -> bool:
        return hasattr(self.dispatcher.backend, "resume") and not getattr(self.dispatcher.backend, "is_mock", False)

    def _max_attempts_for(self, subtask: SubTask) -> int:
        return max(1, min(self.config.max_attempts, int(subtask.max_repair_cycles) + 1))

    def _safe_retry_preconditions(self, leaf: dict[str, Any], subtask: SubTask, state: Mapping[str, Any]) -> bool:
        if not self._supports_retry():
            return False
        if task_lock_busy(self.root, str(leaf.get("id") or "")):
            return False
        if not (leaf.get("worktree") or leaf.get("execution_report") or leaf.get("history")):
            return False
        error = str(leaf.get("error") or "")
        lowered = error.casefold()
        if any(marker in lowered for marker in ("billing", "http 402", "uncertain_result", "ключ не настроен")):
            return False
        return True

    def _safe_resume_preconditions(self, leaf: dict[str, Any], subtask: SubTask, state: Mapping[str, Any]) -> bool:
        if not self._supports_resume():
            return False
        if task_lock_busy(self.root, str(leaf.get("id") or "")):
            return False
        return bool(leaf.get("worktree") or leaf.get("interrupted_stage") or leaf.get("history"))

    def _is_waiting_reason(self, reason: str) -> bool:
        lowered = reason.casefold()
        return any(marker in lowered for marker in ("lock held", "lease held", "claim held", "busy", "waiting", "limit parallelism", "quota", "cooldown"))

    def _apply_result(
        self,
        plan: Plan,
        runtime: dict[str, Any],
        subtask: SubTask,
        state: dict[str, Any],
        result: ExecutionResult,
    ) -> None:
        leaf_id = str(result.task_id)
        # _sync_from_leaves already persists and emits the authoritative
        # transition; avoid duplicate events when the same terminal result is
        # collected after reconciliation.
        if result.status == "completed" and state.get("status") == COMPLETED and state.get("completed_at"):
            return
        if result.status == "failed" and state.get("status") == FAILED and state.get("error"):
            return
        if result.status == "failed" and state.get("status") == RETRYING:
            return
        if result.status == "paused" and state.get("status") == PAUSED:
            return
        if result.status == "cancelled" and state.get("status") == "cancelled":
            return
        if result.status == "completed":
            state["status"] = COMPLETED
            state["completed_at"] = _now_iso()
            state["error"] = None
            try:
                leaf = TaskStore(self.root).load(leaf_id)
                state["handoff"] = self._build_handoff(plan, subtask, leaf, runtime).to_dict()
            except Exception:
                state["handoff"] = None
            self._emit("agent.completed", task_id=leaf_id, parent_task_id=plan.id,
                       status="completed", message=f"Исполнитель завершил {subtask.id}.",
                       agent_id=result.agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id, "leaf_status": result.leaf_status})
            self._emit("task.completed", task_id=leaf_id, parent_task_id=plan.id,
                       status="completed", message=f"Подзадача {subtask.id} завершена.",
                       data={"subtask_id": subtask.id})
        elif result.status == "failed":
            state["error"] = (result.summary or result.detail or "executor failed")[:1000]
            if result.leaf_status == "changes_required":
                state["status"] = FAILED
                self._emit("agent.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message="Достигнут лимит исправлений; требуется ручная проверка.",
                           agent_id=result.agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id, "leaf_status": result.leaf_status})
                self._emit("task.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message=f"Подзадача {subtask.id} требует ручной проверки.",
                           data={"subtask_id": subtask.id})
            elif self._can_auto_retry(subtask, state):
                state["status"] = RETRYING
                state["next_retry_at"] = time.time()
                state["last_reason"] = f"executor failure: {result.leaf_status}"
                self._emit("task.retrying", task_id=leaf_id, parent_task_id=plan.id,
                           status="retrying", message=f"Повтор после {result.leaf_status}.",
                           agent_id=result.agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id, "leaf_status": result.leaf_status})
            else:
                state["status"] = FAILED
                self._emit("agent.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message=(result.summary or result.detail)[:500],
                           agent_id=result.agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id, "leaf_status": result.leaf_status})
                self._emit("task.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message=f"Подзадача {subtask.id} завершилась ошибкой.",
                           data={"subtask_id": subtask.id})
        elif result.status == "paused":
            state["status"] = PAUSED
            state["pause_count"] = int(state.get("pause_count") or 0) + 1
            state["next_retry_at"] = time.time() + self.config.paused_retry_seconds
            state["last_reason"] = result.summary or result.leaf_status
            self._emit("task.paused", task_id=leaf_id, parent_task_id=plan.id,
                       status="paused", message=result.summary[:500],
                       agent_id=result.agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id, "leaf_status": result.leaf_status})
        elif result.status == "cancelled":
            state["status"] = "cancelled"
            self._emit("task.cancelled", task_id=leaf_id, parent_task_id=plan.id,
                       status="cancelled", message="Подзадача отменена.",
                       agent_id=result.agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id})
        else:
            state["status"] = "unknown"
            state["last_reason"] = result.summary or result.leaf_status
            self._emit("agent.failed", task_id=leaf_id, parent_task_id=plan.id,
                       status="failed", message="Состояние исполнителя неизвестно; требуется проверка.",
                       agent_id=result.agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id, "leaf_status": result.leaf_status})
            self._emit("task.blocked", task_id=leaf_id, parent_task_id=plan.id,
                       status="blocked", message="Не удалось определить состояние выполнения.",
                       data={"subtask_id": subtask.id})

    def _can_auto_retry(self, subtask: SubTask, state: Mapping[str, Any]) -> bool:
        if not self._supports_retry():
            return False
        attempt = int(state.get("attempt") or 0)
        if attempt >= self._max_attempts_for(subtask):
            return False
        error = str(state.get("error") or "")
        lowered = error.casefold()
        if any(marker in lowered for marker in ("billing", "http 402", "uncertain_result", "ключ не настроен")):
            return False
        return True

    def _sync_from_leaves(self, plan: Plan, runtime: dict[str, Any], states: dict[str, RuntimeTask], now: float) -> None:
        for subtask in plan.subtasks:
            state = runtime["subtasks"][subtask.id]
            current = states.get(subtask.id)
            if current is None:
                continue
            leaf_id = state.get("leaf_task_id")
            if not leaf_id:
                continue
            try:
                leaf = TaskStore(self.root).load(leaf_id)
            except Exception:
                if current.status not in {COMPLETED, FAILED, CANCELLED}:
                    state["status"] = "unknown"
                    state["last_reason"] = "leaf task record missing"
                continue
            leaf_status = str(leaf.get("status", ""))
            terminal_failed = {"plan_failed", "execution_failed", "review_failed", "changes_required", "review_incomplete"}
            if leaf_status == "reviewed":
                new_status = COMPLETED
            elif leaf_status in terminal_failed:
                new_status = FAILED
            elif leaf_status in {"interrupted", "quota_paused", "router_paused"}:
                new_status = RETRYING if leaf_status == "interrupted" else PAUSED
            elif leaf_status == "cancelled":
                new_status = "cancelled"
            elif leaf_status in {"planning", "executing", "reviewing", "created", "planned", "executed"}:
                new_status = RUNNING
            else:
                new_status = current.status
            if new_status != current.status:
                state["status"] = new_status
                if new_status in {FAILED, RETRYING, PAUSED}:
                    state["last_reason"] = f"task_store:{leaf_status}"
                self._emit_synced_transition(plan, subtask, state, leaf_status, new_status)
            if leaf_status in terminal_failed and not state.get("error"):
                state["error"] = str(leaf.get("error") or "executor failed")[:1000]
            if leaf_status == "reviewed":
                if not state.get("completed_at"):
                    state["completed_at"] = leaf.get("updated_at") or _now_iso()
                try:
                    state["handoff"] = self._build_handoff(plan, subtask, leaf, runtime).to_dict()
                except Exception:
                    # A missing handoff must not fail an otherwise completed task;
                    # the next executor still receives its own acceptance contract.
                    state.setdefault("handoff_error", "handoff could not be built")
            state["allowed_paths"] = list(subtask.allowed_paths)
            state["optional"] = bool(subtask.optional)
            state["read_only"] = bool(subtask.read_only)

    def _reconcile_running_leaves(
        self,
        plan: Plan,
        runtime: dict[str, Any],
        states: dict[str, RuntimeTask],
        now: float,
    ) -> None:
        """Never trust a RUNNING leaf without a live executor handle/lease/lock.

        A previous coordinator may have died; a leaf can still say ``executing``
        after its process exited.  Without an active handle (this coordinator),
        a live lease/lock (the executor is alive elsewhere) is evidence to adopt
        and wait.  With neither, the state is unknown/blocked and is not
        resurrected or re-dispatched blindly.
        """
        for subtask in plan.subtasks:
            state = runtime["subtasks"][subtask.id]
            if state.get("status") != RUNNING:
                continue
            leaf_id = state.get("leaf_task_id")
            if not leaf_id or leaf_id in self.dispatcher.active:
                continue
            try:
                leaf = TaskStore(self.root).load(leaf_id)
            except Exception:
                if state.get("status") != "unknown":
                    state["status"] = "unknown"
                    state["last_reason"] = "leaf task record missing during reconciliation"
                    self._emit("task.blocked", task_id=str(leaf_id), parent_task_id=plan.id,
                               status="blocked", message="Leaf record missing; marked unknown.",
                               data={"subtask_id": subtask.id})
                continue
            leaf_status = str(leaf.get("status", ""))
            if leaf_status == "reviewed":
                continue  # _sync_from_leaves will mark it completed
            lease = leases_mod.read_lease(self.root, str(leaf_id))
            lease_live = bool(lease) and leases_mod.lease_owner_alive(lease)
            lock_busy = task_lock_busy(self.root, str(leaf_id))
            if lease_live or lock_busy:
                state["last_reason"] = "adopted: executor lease/lock active outside this coordinator"
                continue
            if state.get("status") != "unknown":
                state["status"] = "unknown"
                state["last_reason"] = ("executor is not active and no lease/lock evidence; "
                                       "leaf state is not trusted, manual review required")
                self._emit("task.blocked", task_id=str(leaf_id), parent_task_id=plan.id,
                           status="blocked",
                           message="Subtask has no live executor evidence; marked unknown.",
                           data={"subtask_id": subtask.id, "leaf_status": leaf_status})

    def _emit_synced_transition(
        self,
        plan: Plan,
        subtask: SubTask,
        state: dict[str, Any],
        leaf_status: str,
        new_status: str,
    ) -> None:
        """Emit the lifecycle event when reconciliation moves a subtask state."""
        leaf_id = str(state.get("leaf_task_id") or "")
        agent_id = state.get("assignee")
        if new_status == COMPLETED:
            if not state.get("completed_at"):
                state["completed_at"] = _now_iso()
            self._emit("agent.completed", task_id=leaf_id, parent_task_id=plan.id,
                       status="completed", message=f"Исполнитель завершил {subtask.id}.",
                       agent_id=agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id, "leaf_status": leaf_status})
            self._emit("task.completed", task_id=leaf_id, parent_task_id=plan.id,
                       status="completed", message=f"Подзадача {subtask.id} завершена.",
                       data={"subtask_id": subtask.id})
        elif new_status == FAILED:
            if leaf_status == "changes_required":
                self._emit("agent.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message="Достигнут лимит исправлений; требуется ручная проверка.",
                           agent_id=agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id, "leaf_status": leaf_status})
                self._emit("task.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message=f"Подзадача {subtask.id} требует ручной проверки.",
                           data={"subtask_id": subtask.id})
            elif self._can_auto_retry(subtask, state) and int(state.get("attempt") or 0) < self._max_attempts_for(subtask):
                state["status"] = RETRYING
                state["next_retry_at"] = time.time()
                state["last_reason"] = f"executor failure: {leaf_status}"
                self._emit("task.retrying", task_id=leaf_id, parent_task_id=plan.id,
                           status="retrying", message=f"Повтор после {leaf_status}.",
                           agent_id=agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id, "leaf_status": leaf_status})
            else:
                state["status"] = FAILED
                self._emit("agent.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message=str(state.get("error") or "executor failed")[:500],
                           agent_id=agent_id, role=subtask.role,
                           data={"subtask_id": subtask.id, "leaf_status": leaf_status})
                self._emit("task.failed", task_id=leaf_id, parent_task_id=plan.id,
                           status="failed", message=f"Подзадача {subtask.id} завершилась ошибкой.",
                           data={"subtask_id": subtask.id})
        elif new_status == RETRYING:
            self._emit("task.retrying", task_id=leaf_id, parent_task_id=plan.id,
                       status="retrying", message=f"Повтор после {leaf_status}.",
                       agent_id=agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id, "leaf_status": leaf_status})
        elif new_status == PAUSED:
            state["pause_count"] = int(state.get("pause_count") or 0) + 1
            state["next_retry_at"] = time.time() + self.config.paused_retry_seconds
            self._emit("task.paused", task_id=leaf_id, parent_task_id=plan.id,
                       status="paused", message=str(state.get("last_reason") or leaf_status)[:500],
                       agent_id=agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id, "leaf_status": leaf_status})
        elif new_status == "cancelled":
            self._emit("task.cancelled", task_id=leaf_id, parent_task_id=plan.id,
                       status="cancelled", message="Подзадача отменена.",
                       agent_id=agent_id, role=subtask.role,
                       data={"subtask_id": subtask.id})

    def _snapshot(self, plan: Plan, runtime: dict[str, Any]) -> dict[str, Any]:
        states = self._runtime_states(runtime)
        graph = TaskGraph(plan)
        subtasks = []
        for subtask in plan.subtasks:
            state = states.get(subtask.id)
            handoff = (runtime.get("subtasks") or {}).get(subtask.id, {}).get("handoff") or {}
            subtasks.append({
                "id": subtask.id,
                "title": subtask.title,
                "role": subtask.role,
                "status": state.status if state else "pending",
                "assignee": state.assignee if state else None,
                "attempt": state.attempt if state else 0,
                "leaf_task_id": (runtime.get("subtasks") or {}).get(subtask.id, {}).get("leaf_task_id"),
                "last_reason": (runtime.get("subtasks") or {}).get(subtask.id, {}).get("last_reason"),
                "handoff_summary": handoff.get("summary") if isinstance(handoff, dict) else None,
                "optional": subtask.optional,
                "read_only": subtask.read_only,
            })
        counts: dict[str, int] = {}
        for subtask in subtasks:
            counts[subtask["status"]] = counts.get(subtask["status"], 0) + 1
        ready_count = len(graph.select_ready(
            states,
            max_parallel=max(1, min(4, self.config.max_parallel)),
        ))
        blocked = []
        for subtask in plan.subtasks:
            state = states.get(subtask.id)
            if state and state.status in {BLOCKED, WAITING, PAUSED, RETRYING, RECOVERING, UNKNOWN}:
                reasons = human_waiting_reasons(
                    graph, subtask.id, states,
                    active_paths={sid: states[sid].allowed_paths for sid in states if states[sid].status == RUNNING},
                    available_roles={role: self._role_available(role) for role in {"planner", "coder", "reviewer", "tester", "general"}},
                    max_parallel=self.config.max_parallel,
                    paused=bool(runtime.get("paused")),
                )
                if (runtime.get("subtasks") or {}).get(subtask.id, {}).get("last_reason"):
                    reasons.append((runtime["subtasks"][subtask.id]["last_reason"])[:500])
                blocked.append({"id": subtask.id, "title": subtask.title, "status": state.status, "reasons": reasons[:10]})
        status = graph.aggregate_status(
            states,
            max_parallel=max(1, min(4, self.config.max_parallel)),
            paused=bool(runtime.get("paused")),
            cancelled=bool(runtime.get("cancelled")),
        )
        if runtime.get("cancelled"):
            status = "cancelled"
        elif runtime.get("paused") and status == "active":
            status = "paused"
        return {
            "schema_version": COORDINATION_SCHEMA_VERSION,
            "plan_id": plan.id,
            "status": status,
            "goal": plan.goal,
            "expected_result": plan.expected_result,
            "counts": counts,
            "ready": ready_count,
            "subtasks": subtasks,
            "blocked": blocked,
            "governance_available": self.governance.available(),
            "delegation_p09": self.governance.delegation_status().p09_status,
            "event_errors": list(self._event_errors[-5:]),
        }

    # -- public API ---------------------------------------------------------

    def start(self, plan_id: str, *, max_parallel: int | None = None, run: bool = True) -> dict[str, Any]:
        limit = max(1, min(4, int(max_parallel or self.config.max_parallel)))
        with self._plan_lock(plan_id):
            plan = self._load_plan(plan_id)
            runtime = self._load_runtime(plan.id, create=True)
            if runtime.get("cancelled"):
                return self._snapshot(plan, runtime)
            self._ensure_baseline(plan, runtime)
            self._save_runtime(runtime)
            if run:
                deadline = self._clock() + self.config.max_runtime_seconds if self.config.max_runtime_seconds else None
                iterations = 0
                while True:
                    summary = self._step_locked(plan.id, max_parallel=limit)
                    if summary["status"] in {"completed", "partially_completed", "cancelled", "paused", "unknown"}:
                        break
                    # A required failure with no runnable downstream work is
                    # terminal even while dependent rows are still "pending";
                    # an optional failure must keep the run alive.
                    if (summary["counts"].get("running", 0) == 0
                            and int(summary.get("ready", 0)) == 0
                            and any(status in {"failed", "blocked", "unknown"}
                                    for status in summary["counts"])):
                        break
                    iterations += 1
                    if iterations > 100000:
                        break
                    if deadline is not None and self._clock() >= deadline:
                        break
                    if self._stop.wait(self.config.poll_interval_seconds):
                        break
            return self._snapshot(plan, self._load_runtime(plan.id, create=False) or runtime)

    def step(self, plan_id: str, *, max_parallel: int | None = None) -> dict[str, Any]:
        with self._plan_lock(plan_id):
            return self._step_locked(plan_id, max_parallel=max_parallel)

    def _step_locked(self, plan_id: str, *, max_parallel: int | None = None) -> dict[str, Any]:
        limit = max(1, min(4, int(max_parallel or self.config.max_parallel)))
        if True:
            plan = self._load_plan(plan_id)
            runtime = self._load_runtime(plan.id, create=True)
            if runtime.get("cancelled"):
                return self._snapshot(plan, runtime)
            if runtime.get("paused"):
                self._emit("task.paused", task_id=plan.id, parent_task_id=None,
                           status="paused", message="Координатор приостановлен; новые запуски отключены.",
                           data={"plan_id": plan.id})
                return self._snapshot(plan, runtime)
            self._ensure_baseline(plan, runtime)
            states = self._runtime_states(runtime)
            # Collect any active handle before retry decisions.  A leaf can be
            # in RETRYING while its previous process is still finishing; retrying
            # it now would be a double dispatch.
            for subtask in plan.subtasks:
                state = runtime["subtasks"][subtask.id]
                leaf_id = state.get("leaf_task_id")
                if not leaf_id or leaf_id not in self.dispatcher.active:
                    continue
                result, _error = self.dispatcher.collect(leaf_id)
                if result is not None and result.status != "running":
                    self._apply_result(plan, runtime, subtask, state, result)
            self._sync_from_leaves(plan, runtime, states, self._clock())
            self._reconcile_running_leaves(plan, runtime, states, self._clock())
            graph = TaskGraph(plan)
            now = self._clock()
            # Retry/pause timers that came due keep their state so _dispatch_ready
            # uses the safe retry/resume path; clear only the deadline.
            for subtask in plan.subtasks:
                state = runtime["subtasks"][subtask.id]
                current = states.get(subtask.id)
                if current is None:
                    continue
                if current.status == RETRYING and current.next_retry_at is not None:
                    if float(current.next_retry_at) <= now:
                        state["next_retry_at"] = None
                if current.status == PAUSED:
                    next_retry = (runtime.get("subtasks") or {}).get(subtask.id, {}).get("next_retry_at")
                    if next_retry and float(next_retry) <= now:
                        state["next_retry_at"] = None
            dispatched = self._dispatch_ready(plan, runtime, states, graph, max_parallel=limit, now=now)
            # Collect active executions.
            for subtask in plan.subtasks:
                state = runtime["subtasks"][subtask.id]
                if state.get("status") != RUNNING:
                    continue
                leaf_id = state.get("leaf_task_id")
                if not leaf_id:
                    continue
                result, _error = self.dispatcher.collect(leaf_id)
                if result is not None and result.status != "running":
                    self._apply_result(plan, runtime, subtask, state, result)
            # Dispatch again after completions/free capacity and due retries.
            self._sync_from_leaves(plan, runtime, states, self._clock())
            self._reconcile_running_leaves(plan, runtime, states, self._clock())
            self._dispatch_ready(plan, runtime, states, graph, max_parallel=limit, now=self._clock())
            self._save_runtime(runtime)
            return self._snapshot(plan, runtime)

    def pause(self, plan_id: str) -> dict[str, Any]:
        with self._plan_lock(plan_id):
            plan = self._load_plan(plan_id)
            runtime = self._load_runtime(plan.id, create=True)
            runtime["paused"] = True
            self._save_runtime(runtime)
            self._emit("task.paused", task_id=plan.id, parent_task_id=None,
                       status="paused", message="Координатор приостановлен; новые запуски отключены.",
                       data={"plan_id": plan.id})
            return self._snapshot(plan, runtime)

    def resume(self, plan_id: str) -> dict[str, Any]:
        with self._plan_lock(plan_id):
            plan = self._load_plan(plan_id)
            runtime = self._load_runtime(plan.id, create=True)
            runtime["paused"] = False
            self._save_runtime(runtime)
            self._emit("task.resumed", task_id=plan.id, parent_task_id=None,
                       status="running", message="Координатор возобновлён.",
                       data={"plan_id": plan.id})
            return self._step_locked(plan.id)

    def cancel(self, plan_id: str, *, terminate_running: bool = True) -> dict[str, Any]:
        with self._plan_lock(plan_id):
            plan = self._load_plan(plan_id)
            runtime = self._load_runtime(plan.id, create=True)
            runtime["cancelled"] = True
            runtime["paused"] = False
            self._save_runtime(runtime)
            leaf_to_subtask = {
                str(state.get("leaf_task_id")): subtask_id
                for subtask_id, state in runtime["subtasks"].items()
                if state.get("leaf_task_id")
            }
            leaf_ids = set(leaf_to_subtask)
            # Also catch leaves created before/outside this runtime entry (for
            # example by an older coordinator or an interrupted process).
            for leaf in TaskStore(self.root).list():
                if (str(leaf.get("coordinator_plan_id", "")) == plan.id
                        and str(leaf.get("status", "")) not in TERMINAL_LEAF_STATUSES):
                    leaf_ids.add(str(leaf["id"]))
            incomplete: list[dict[str, str]] = []
            terminated = 0
            for leaf_id in sorted(leaf_ids):
                if leaf_id in self.dispatcher.active:
                    handle = self.dispatcher.active[leaf_id]
                    pid = getattr(handle, "pid", None)
                    ok, reason = abort_task(
                        self.root, leaf_id,
                        executor_pid=int(pid) if pid else None,
                    )
                    if not ok:
                        ok = bool(self.dispatcher.abort(leaf_id))
                        reason = "active handle aborted" if ok else "active handle abort failed"
                else:
                    ok, reason = abort_task(self.root, leaf_id)
                subtask_id = leaf_to_subtask.get(leaf_id)
                if subtask_id is None:
                    runtime.setdefault("orphan_cancellations", []).append(
                        {"leaf_task_id": leaf_id, "status": "cancelled" if ok else "blocked",
                         "reason": reason}
                    )
                else:
                    state = runtime["subtasks"][subtask_id]
                    state["status"] = "cancelled" if ok else "blocked"
                    state["last_reason"] = reason
                if ok:
                    terminated += 1
                else:
                    incomplete.append({"leaf_task_id": leaf_id, "reason": reason})
            self._emit("task.cancelled", task_id=plan.id, parent_task_id=None,
                       status="cancelled", message="План отменён координатором.",
                       data={"plan_id": plan.id, "terminate_running": bool(terminate_running),
                             "leaves": len(leaf_ids), "terminated": terminated,
                             "incomplete": len(incomplete)})
            snapshot = self._snapshot(plan, runtime)
            if incomplete:
                snapshot["cancel_incomplete"] = incomplete
            snapshot["cancel_terminated"] = terminated
            return snapshot

    def retry_subtask(self, plan_id: str, subtask_id: str, *, reassign: bool = False) -> dict[str, Any]:
        with self._plan_lock(plan_id):
            plan = self._load_plan(plan_id)
            runtime = self._load_runtime(plan.id, create=True)
            subtask = plan.subtask(subtask_id)
            if subtask is None:
                raise CoordinatorError(f"subtask not found: {subtask_id}")
            state = runtime["subtasks"][subtask_id]
            leaf_id = state.get("leaf_task_id")
            if not leaf_id:
                raise CoordinatorError("subtask has no leaf task")
            if state.get("status") in {COMPLETED, CANCELLED}:
                raise CoordinatorError("completed/cancelled subtask cannot be retried")
            if self.dispatcher.active.get(str(leaf_id)) is not None:
                raise CoordinatorError("subtask is already active")
            try:
                leaf = TaskStore(self.root).load(str(leaf_id))
            except Exception as exc:
                raise CoordinatorError(f"leaf task is unavailable: {exc}") from exc
            leaf_status = str(leaf.get("status", ""))
            if leaf_status in {"reviewed"}:
                raise CoordinatorError("subtask already completed successfully")
            if leaf_status in {"changes_required", "review_incomplete"}:
                raise CoordinatorError("repair/manual-review limit reached; safe automatic retry is refused")
            if leaf_status in {"plan_failed", "execution_failed", "review_failed"}:
                if not self._safe_retry_preconditions(leaf, subtask, state):
                    raise CoordinatorError("retry preconditions not met (ambiguous state or permanent error)")
                if not self._supports_retry():
                    raise CoordinatorError("active executor does not support safe retry")
                ok, agent, reason = self.dispatcher.retry(
                    str(leaf_id),
                    role=subtask.role,
                    reassign=reassign,
                    preferred_agent_id=None,
                )
            elif leaf_status in {"interrupted", "quota_paused", "router_paused"}:
                if not self._safe_resume_preconditions(leaf, subtask, state):
                    raise CoordinatorError("resume preconditions not met")
                ok, agent, reason = self.dispatcher.resume(
                    str(leaf_id),
                    role=subtask.role,
                    preferred_agent_id=None,
                )
            else:
                raise CoordinatorError(f"unsafe to retry from status {leaf_status}")
            if ok != "running" or agent is None:
                state["status"] = RETRYING
                state["next_retry_at"] = time.time() + self.config.paused_retry_seconds
                state["last_reason"] = reason
                return self._snapshot(plan, runtime)
            state["status"] = RETRYING
            state["attempt"] = int(state.get("attempt") or 0) + 1
            state["assignee"] = agent.agent_id
            state["last_reason"] = f"manual retry from {leaf_status}"
            self._emit("task.retrying", task_id=str(leaf_id), parent_task_id=plan.id,
                       status="retrying", message=f"Повторная попытка {subtask_id}.",
                       agent_id=agent.agent_id, role=subtask.role,
                       data={"subtask_id": subtask_id, "leaf_status": leaf_status})
            return self._step_locked(plan.id)

    def status(self, plan_id: str) -> dict[str, Any]:
        plan = self._load_plan(plan_id)
        runtime = self._load_runtime(plan.id, create=False)
        if runtime is None:
            return self._snapshot(plan, self._new_runtime(plan))
        return self._snapshot(plan, runtime)

    def tree(self, plan_id: str) -> dict[str, Any]:
        plan = self._load_plan(plan_id)
        runtime = self._load_runtime(plan.id, create=False) or self._new_runtime(plan)
        states = self._runtime_states(runtime)
        children: dict[str, list[str]] = {}
        for subtask in plan.subtasks:
            parent = subtask.parent_id if subtask.parent_id in {s.id for s in plan.subtasks} else plan.root_task_id
            children.setdefault(parent, []).append(subtask.id)
        def node(subtask_id: str) -> dict[str, Any]:
            subtask = plan.subtask(subtask_id)
            state = states.get(subtask_id) or RuntimeTask(subtask_id)
            return {
                "id": subtask_id,
                "title": subtask.title if subtask else subtask_id,
                "status": state.status,
                "assignee": state.assignee,
                "attempt": state.attempt,
                "children": [node(child) for child in sorted(children.get(subtask_id, []))],
            }
        return {"plan_id": plan.id, "root": node(plan.root_task_id), "subtasks": [node(s.id) for s in plan.subtasks]}

    def blocked(self, plan_id: str) -> dict[str, Any]:
        plan = self._load_plan(plan_id)
        runtime = self._load_runtime(plan.id, create=False) or self._new_runtime(plan)
        states = self._runtime_states(runtime)
        graph = TaskGraph(plan)
        items = []
        for subtask in plan.subtasks:
            state = states.get(subtask.id)
            if state is None or state.status in {COMPLETED, FAILED, CANCELLED}:
                continue
            reasons = human_waiting_reasons(
                graph, subtask.id, states,
                active_paths={sid: states[sid].allowed_paths for sid in states if states[sid].status == RUNNING},
                available_roles={role: self._role_available(role) for role in {"planner", "coder", "reviewer", "tester", "general"}},
                max_parallel=self.config.max_parallel,
                paused=bool(runtime.get("paused")),
                now=self._clock(),
            )
            last_reason = (runtime.get("subtasks") or {}).get(subtask.id, {}).get("last_reason")
            if last_reason:
                reasons.append(str(last_reason)[:500])
            if reasons:
                items.append({"id": subtask.id, "title": subtask.title, "status": state.status, "reasons": reasons[:20]})
        return {"plan_id": plan.id, "blocked": items}

    def assignees(self, plan_id: str) -> dict[str, Any]:
        plan = self._load_plan(plan_id)
        runtime = self._load_runtime(plan.id, create=False) or self._new_runtime(plan)
        items = []
        for subtask in plan.subtasks:
            state = (runtime.get("subtasks") or {}).get(subtask.id) or {}
            items.append({
                "subtask_id": subtask.id,
                "agent_id": state.get("assignee"),
                "role": subtask.role,
                "attempt": int(state.get("attempt") or 0),
                "status": state.get("status"),
            })
        return {"plan_id": plan.id, "assignees": items}

    def dependencies(self, plan_id: str, subtask_id: str | None = None) -> dict[str, Any]:
        plan = self._load_plan(plan_id)
        graph = TaskGraph(plan)
        if subtask_id is None:
            return {"plan_id": plan.id, "dependencies": {sid: list(graph.dependencies[sid]) for sid in graph.dependencies}}
        subtask = plan.subtask(subtask_id)
        if subtask is None:
            raise CoordinatorError(f"subtask not found: {subtask_id}")
        return {
            "plan_id": plan.id,
            "subtask_id": subtask_id,
            "dependencies": list(graph.dependencies[subtask_id]),
            "dependents": list(graph.dependents.get(subtask_id, [])),
            "chain": graph.explain_chain(subtask_id),
        }

    def delegation(self) -> dict[str, Any]:
        status = self.governance.delegation_status()
        p09 = asdict(status)
        return {
            "p09": p09,
            "p09_status": p09["p09_status"],
            "real_subtask_execution": status.real_subtask_execution,
            "role_level_child_agents": status.role_level_child_agents,
            "false_delegation": False,
            "false_delegation_removed": status.false_delegation_removed,
            "false_delegation_risk": not status.false_delegation_removed,
            "executor_backend": getattr(self.backend, "name", type(self.backend).__name__),
            "executor_is_mock": bool(getattr(self.backend, "is_mock", False)),
            "role_level_capability_probe": status.capability_probe,
        }

    def request_stop(self) -> None:
        self._stop.set()

    # -- internals ----------------------------------------------------------

    def _emit(
        self,
        event_type: str,
        *,
        task_id: str,
        parent_task_id: str | None = None,
        status: str,
        message: str,
        agent_id: str | None = None,
        role: str | None = None,
        stage: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        if self.events is None:
            return
        try:
            self.events.publish_safe(
                event_type,
                task_id=task_id,
                parent_task_id=parent_task_id,
                agent_id=agent_id,
                role=role,
                stage=stage,
                status=status,
                message=message,
                data=data or {},
            )
        except Exception as exc:  # noqa: BLE001 — observability must not break execution
            self._event_errors.append(f"{event_type}: {type(exc).__name__}")
            del self._event_errors[:-5]


def _combined_handoffs(handoffs: Sequence[Handoff], budget: int) -> Handoff:
    if not handoffs:
        raise ValueError("no handoffs")
    if len(handoffs) == 1:
        return handoffs[0]
    files: list[str] = []
    tests: list[str] = []
    findings: list[str] = []
    decisions: list[str] = []
    warnings: list[str] = []
    next_actions: list[str] = []
    remaining: list[str] = []
    for handoff in handoffs:
        for item in handoff.files_changed:
            if item not in files:
                files.append(item)
        for item in handoff.tests:
            if item not in tests:
                tests.append(item)
        for item in handoff.findings:
            if item not in findings:
                findings.append(item)
        for item in handoff.decisions:
            if item not in decisions:
                decisions.append(item)
        for item in handoff.warnings:
            if item not in warnings:
                warnings.append(item)
        for item in handoff.next_actions:
            if item not in next_actions:
                next_actions.append(item)
        for item in handoff.remaining_dependencies:
            if item not in remaining:
                remaining.append(item)
    return Handoff(
        subtask_id=" + ".join(h.subtask_id for h in handoffs)[:200],
        parent_task_id=handoffs[0].parent_task_id,
        summary=" ".join(h.summary for h in handoffs)[:2400],
        files_changed=tuple(files[:50]),
        tests=tuple(tests[:20]),
        findings=tuple(findings[:20]),
        decisions=tuple(decisions[:20]),
        warnings=tuple(warnings[:20]),
        remaining_dependencies=tuple(remaining[:20]),
        next_actions=tuple(next_actions[:20]),
        budget_chars=budget,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m ai_team.team_coordinator")
    parser.add_argument("--root", default=".", help="project Git root")
    parser.add_argument("--state-dir", default=None, help="coordinator state directory")
    sub = parser.add_subparsers(dest="command", required=True)

    plan = sub.add_parser("plan", help="create and validate a plan (no execution)")
    plan.add_argument("request")
    plan.add_argument("--title")
    plan.add_argument("--workflow", default="implement", choices=["implement", "analysis", "docs", "fix"])
    plan.add_argument("--json", action="store_true")

    run = sub.add_parser("run", help="create (or resume) and run a plan")
    run.add_argument("request", nargs="?")
    run.add_argument("--plan-id")
    run.add_argument("--title")
    run.add_argument("--workflow", default="implement", choices=["implement", "analysis", "docs", "fix"])
    run.add_argument("--max-parallel", type=int, default=2)

    for name in ("status", "tree", "blocked", "assignees", "dependencies"):
        command = sub.add_parser(name)
        command.add_argument("plan_id")
        if name == "dependencies":
            command.add_argument("subtask_id", nargs="?")

    pause = sub.add_parser("pause")
    pause.add_argument("plan_id")
    resume = sub.add_parser("resume")
    resume.add_argument("plan_id")
    cancel = sub.add_parser("cancel")
    cancel.add_argument("plan_id")
    cancel.add_argument("--no-terminate", action="store_true")

    retry = sub.add_parser("retry")
    retry.add_argument("plan_id")
    retry.add_argument("subtask_id")
    retry.add_argument("--reassign", action="store_true")

    sub.add_parser("delegation").add_argument("--root", default=".")
    sub.add_parser("adapter")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    root = Path(getattr(args, "root", ".") or ".").resolve()
    try:
        if args.command == "plan":
            coordinator = TeamCoordinator(root, state_dir=args.state_dir)
            plan = coordinator.create_plan(
                args.request,
                title=args.title,
                workflow=args.workflow,
            )
            output = plan.to_dict()
            if args.json:
                print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(f"plan={plan.id} subtasks={len(plan.subtasks)} status={plan.status}")
                for subtask in plan.subtasks:
                    print(f"  {subtask.id} [{subtask.role}] {subtask.title} deps={list(subtask.dependencies)}")
            return 0
        if args.command == "run":
            coordinator = TeamCoordinator(root, state_dir=args.state_dir)
            if args.plan_id:
                result = coordinator.start(args.plan_id, max_parallel=args.max_parallel)
            else:
                if not args.request:
                    print("request or --plan-id is required", file=sys.stderr)
                    return 2
                plan = coordinator.create_plan(args.request, title=args.title, workflow=args.workflow)
                result = coordinator.start(plan.id, max_parallel=args.max_parallel)
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, default=str))
            return 0
        coordinator = TeamCoordinator(root, state_dir=args.state_dir)
        if args.command == "status":
            print(json.dumps(coordinator.status(args.plan_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "tree":
            print(json.dumps(coordinator.tree(args.plan_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "blocked":
            print(json.dumps(coordinator.blocked(args.plan_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "assignees":
            print(json.dumps(coordinator.assignees(args.plan_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "dependencies":
            print(json.dumps(coordinator.dependencies(args.plan_id, args.subtask_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "pause":
            print(json.dumps(coordinator.pause(args.plan_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "resume":
            print(json.dumps(coordinator.resume(args.plan_id), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "cancel":
            print(json.dumps(coordinator.cancel(args.plan_id, terminate_running=not args.no_terminate), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "retry":
            print(json.dumps(coordinator.retry_subtask(args.plan_id, args.subtask_id, reassign=args.reassign), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "delegation":
            print(json.dumps(coordinator.delegation(), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        elif args.command == "adapter":
            print(json.dumps(coordinator.governance.report(), ensure_ascii=False, indent=2, sort_keys=True, default=str))
        return 0
    except (CoordinatorError, PlanRejected, PlannerUnavailable, DispatchError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())