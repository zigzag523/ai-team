"""Structured contracts for the autonomous team coordinator (schema v1).

This module is pure data/validation: it performs no I/O, no model calls and no
execution.  Everything the coordinator persists or broadcasts passes through it,
so a malformed plan, a cycle, a duplicate subtask or an unsafe event cannot
enter the runtime.

Design rules
------------
* Subtasks are small and bounded by plan constraints (``max_subtasks``,
  ``max_depth``, ``max_parallel``).
* Dependencies form a DAG.  Cycles, missing edges and self-dependencies are
  rejected, not silently repaired.
* Each subtask has acceptance criteria, an allowed change set, a role, a
  priority and timestamps.
* Events are explicit envelopes.  They may not contain secrets, prompts,
  tool arguments or chain-of-thought; only bounded, safe summaries.

The schema version is part of every record.  Older readers must fail closed
rather than guess how to interpret an unknown version.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1

PLAN_STATUSES = frozenset(
    {"draft", "validated", "active", "paused", "completed",
     "partially_completed", "failed", "cancelled", "unknown"}
)
TASK_STATUSES = frozenset(
    {"pending", "ready", "running", "waiting", "blocked", "paused",
     "retrying", "recovering", "completed", "failed", "cancelled", "unknown",
     "partially_completed"}
)
ROLES = frozenset({"planner", "coder", "reviewer", "tester", "general"})
PRIORITIES = frozenset({"low", "normal", "high", "critical"})
WORKFLOWS = frozenset({"implement", "analysis", "docs", "fix"})
ACCEPTANCE_KINDS = frozenset({"test", "review", "manual", "command"})

EVENT_TYPES = frozenset(
    {
        "task.created",
        "task.planned",
        "task.plan_validated",
        "task.queued",
        "task.started",
        "task.dispatched",
        "task.blocked",
        "task.retrying",
        "task.recovered",
        "task.completed",
        "task.partially_completed",
        "task.failed",
        "task.cancelled",
        "task.stage_started",
        "task.stage_completed",
        "task.stage_skipped",
        "task.stage_failed",
        "agent.started",
        "agent.progress",
        "agent.waiting",
        "agent.completed",
        "agent.failed",
        # Compatibility with the existing runtime journal: these are useful and
        # do not change the contract above.
        "task.paused",
        "task.resumed",
        "agent.stopped",
    }
)

FORBIDDEN_DATA_KEYS = frozenset(
    {
        "prompt", "prompts", "full_prompt", "system_prompt", "tool_args",
        "tool_arguments", "arguments", "raw_arguments", "input", "raw_input",
        "headers", "authorization", "cookie", "cookies", "set-cookie",
        "api_key", "apikey", "token", "access_token", "refresh_token",
        "password", "secret", "client_secret", "chain_of_thought", "reasoning",
        "thinking", "thinking_history", "tool_calls", "raw_tool_calls",
    }
)

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,499}$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
SECRET_MARKERS = (
    "sk-", "sk-proj-", "ghp_", "gho_", "github_pat_", "AKIA",
    "xoxb-", "xoxp-", "BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY",
    "AI_KEY=", "api_key=", "apikey=", "token=", "password=",
)

# Conservative write-protection for plan scopes.  These are paths a coordinator
# must never hand to an executor as writable scope, even if a caller asks for
# them.  Read-only analysis tasks carry no paths, so they are unaffected.
PROTECTED_PATH_PARTS = frozenset({
    ".ssh", ".gnupg", ".aws", ".kube", "secret_store", "cookies",
    "sessions", "private_logs", "logs",
})
PROTECTED_PATH_PATTERNS = frozenset({
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks",
    "id_rsa*", "id_ed25519*", "*.ppk", "*.sqlite", "*.sqlite3", "*.db",
    "*.log", "*.secret", "*secret*", "*credential*", "*token*",
    "llm_router.py", "AGENTS.md",
    "ai_team/dispatcher.py", "ai_team/task_store.py", "ai_team/supervisor.py",
    "ai_team/provider_platform.py", "ai_team/agent_result.py",
    "ai_team/skills.py", "ai_team/telegram_controller.py",
    "ai_team/router_policy.py", "ai_team/router_budget.py",
    "ai_team/router_cooldowns.py", "ai_team/model_catalog.py",
    "ai_team/quota_ledger.py", "ai_team/smart_model_manager.py",
    "ai_team/router_adapter.py", "ai_team/model_events.py",
    "ai_team/model_report.py", "ai_team/model_cli.py",
    "ai_team/telegram_model_bridge.py", "ai_team/progress_dashboard.py",
    "ai_team/project_intelligence.py", "ai_team/runtime_monitor.py",
    "ai_team/tool_runtime.py", "ai_team/tool_checkpoint.py",
    "ai_team/project_memory.py", "ai_team/worktree_result.py",
    "ai_team/admission.py", "ai_team/research_brief.py",
    "ai_team/skills_v2.py", "ai_team/worktree_lifecycle.py",
    ".codex/tools/**", "coordination/**", "skills/**",
})


def _path_matches_pattern(path: str, pattern: str) -> bool:
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    if "*" in pattern or "?" in pattern:
        import fnmatch

        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern


def is_protected_path(path: str) -> bool:
    """True when *path* must not be writable coordinator scope."""
    if not isinstance(path, str) or not path.strip():
        return False
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    parts = PurePosixPath(normalized).parts
    if any(part in PROTECTED_PATH_PARTS for part in parts):
        return True
    return any(_path_matches_pattern(normalized, pattern) for pattern in PROTECTED_PATH_PATTERNS)


SECRET_TEXT_RE = re.compile(
    r"(?i)(?:\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}|xox[bap]-[A-Za-z0-9-]{10,}|BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY\b)"
    r"|(?:\b(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|SECRET|PASSWORD|PRIVATE[_-]?KEY)"
    r"\b\s*[:=]\s*['\"]?[^\s'\"]{12,}))"
)


def contains_secret_like_text(value: str) -> bool:
    """Fail-closed check for secrets/secret-looking values in plan text."""
    if not isinstance(value, str):
        return False
    lowered = value.casefold()
    if any(marker.casefold() in lowered for marker in SECRET_MARKERS):
        return True
    return SECRET_TEXT_RE.search(value) is not None

MAX_MESSAGE_CHARS = 600
MAX_SUMMARY_CHARS = 2400
MAX_CONTEXT_CHARS = 12000
MAX_ACCEPTANCE = 50
MAX_PATHS = 50
MAX_SUBTASKS = 12
MAX_DEPTH = 3


class ContractError(ValueError):
    """Base class for invalid coordination data."""


class PlanValidationError(ContractError):
    """One or more structural validation errors for a plan."""

    def __init__(self, errors: Sequence[tuple[str, str]]):
        self.errors = [(str(path), str(message)) for path, message in errors]
        super().__init__("; ".join(f"{path}: {message}" for path, message in self.errors[:12]))

    @property
    def codes(self) -> list[str]:
        return [code for code, _ in self.errors]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not ISO_RE.match(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _require_str(value: Any, field: str, errors: list[tuple[str, str]],
                *, minimum: int = 1, maximum: int = 10000) -> str | None:
    if not isinstance(value, str):
        errors.append((field, "должно быть строкой"))
        return None
    value = value.strip()
    if not value:
        errors.append((field, "не может быть пустым"))
        return None
    if len(value) < minimum or len(value) > maximum:
        errors.append((field, f"длина должна быть от {minimum} до {maximum} символов"))
        return None
    return value


def _validate_paths(paths: Any, field: str, errors: list[tuple[str, str]],
                   *, read_only: bool) -> list[str]:
    if not isinstance(paths, list):
        errors.append((field, "должен быть массивом путей"))
        return []
    if read_only and paths:
        errors.append((field, "read-only задача не может допускать файлы для изменения"))
        return []
    if len(paths) > MAX_PATHS:
        errors.append((field, f"слишком много путей (максимум {MAX_PATHS})"))
        return []
    result: list[str] = []
    for index, path in enumerate(paths):
        if not isinstance(path, str) or not PATH_RE.match(path):
            errors.append((f"{field}[{index}]", "некорректный относительный путь"))
            continue
        normalized = path.strip()
        if normalized.startswith("/") or ".." in normalized.split("/"):
            errors.append((f"{field}[{index}]", "запрещён абсолютный путь или '..'"))
            continue
        if normalized in result:
            continue
        result.append(normalized)
    return sorted(result)


def _validate_acceptance(
    value: Any, prefix: str, errors: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        errors.append((prefix, "нужен хотя бы один критерий приёмки"))
        return []
    if len(value) > MAX_ACCEPTANCE:
        errors.append((prefix, f"слишком много критериев приёмки (максимум {MAX_ACCEPTANCE})"))
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        path = f"{prefix}[{index}]"
        if not isinstance(item, dict):
            errors.append((path, "должен быть объектом"))
            continue
        unknown = set(item) - {"id", "description", "kind", "required", "command"}
        if unknown:
            errors.append((path, f"неизвестные поля: {', '.join(sorted(unknown))}"))
        description = _require_str(
            item.get("description"), f"{path}.description", errors, maximum=1000
        )
        kind = item.get("kind")
        if kind not in ACCEPTANCE_KINDS:
            errors.append((f"{path}.kind", f"допустимо: {sorted(ACCEPTANCE_KINDS)}"))
        criterion_id = item.get("id")
        if not isinstance(criterion_id, str) or not ID_RE.match(criterion_id):
            errors.append((f"{path}.id", "некорректный ID критерия"))
            criterion_id = f"ac{index}"
        elif criterion_id in seen:
            errors.append((f"{path}.id", "дубликат ID критерия"))
        else:
            seen.add(criterion_id)
        required = item.get("required", True)
        if type(required) is not bool:
            errors.append((f"{path}.required", "должен быть bool"))
        command = item.get("command")
        if command is not None:
            if not isinstance(command, str) or len(command) > 500:
                errors.append((f"{path}.command", "должен быть строкой до 500 символов"))
            elif any(ch in command for ch in ("\x00", "\n", "\r")):
                errors.append((f"{path}.command", "запрещённые символы в команде"))
        result.append(
            {
                "id": criterion_id,
                "description": description or "",
                "kind": kind,
                "required": bool(required),
                "command": command,
            }
        )
    return result


@dataclass(frozen=True)
class AcceptanceCriterion:
    id: str
    description: str
    kind: str
    required: bool = True
    command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "kind": self.kind,
            "required": self.required,
            "command": self.command,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AcceptanceCriterion":
        unknown = set(value) - {"id", "description", "kind", "required", "command"}
        if unknown:
            raise ContractError(f"Неизвестные поля критерия приёмки: {sorted(unknown)}")
        return cls(
            id=str(value["id"]),
            description=str(value["description"]),
            kind=str(value["kind"]),
            required=bool(value.get("required", True)),
            command=value.get("command"),
        )


@dataclass(frozen=True)
class SubTask:
    id: str
    parent_id: str | None
    title: str
    description: str
    expected_result: str
    role: str
    acceptance_criteria: tuple[AcceptanceCriterion, ...]
    allowed_paths: tuple[str, ...]
    dependencies: tuple[str, ...]
    priority: str = "normal"
    status: str = "pending"
    assignee: str | None = None
    workflow: str = "implement"
    optional: bool = False
    read_only: bool = False
    max_repair_cycles: int = 2
    timeout_minutes: int = 60
    context_refs: tuple[str, ...] = ()
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    completed_at: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "title": self.title,
            "description": self.description,
            "expected_result": self.expected_result,
            "role": self.role,
            "acceptance_criteria": [c.to_dict() for c in self.acceptance_criteria],
            "allowed_paths": list(self.allowed_paths),
            "dependencies": list(self.dependencies),
            "priority": self.priority,
            "status": self.status,
            "assignee": self.assignee,
            "workflow": self.workflow,
            "optional": self.optional,
            "read_only": self.read_only,
            "max_repair_cycles": self.max_repair_cycles,
            "timeout_minutes": self.timeout_minutes,
            "context_refs": list(self.context_refs),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SubTask":
        allowed = {
            "id", "parent_id", "title", "description", "expected_result", "role",
            "acceptance_criteria", "allowed_paths", "dependencies", "priority",
            "status", "assignee", "workflow", "optional", "read_only",
            "max_repair_cycles", "timeout_minutes", "context_refs",
            "created_at", "started_at", "completed_at", "error",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ContractError(f"Неизвестные поля подзадачи: {sorted(unknown)}")
        try:
            criteria = tuple(AcceptanceCriterion.from_dict(c) for c in value["acceptance_criteria"])
        except (KeyError, TypeError, ContractError) as exc:
            raise ContractError("Некорректный acceptance_criteria") from exc
        return cls(
            id=str(value["id"]),
            parent_id=value.get("parent_id"),
            title=str(value["title"]),
            description=str(value["description"]),
            expected_result=str(value["expected_result"]),
            role=str(value["role"]),
            acceptance_criteria=criteria,
            allowed_paths=tuple(dict.fromkeys(str(p) for p in value.get("allowed_paths", []))),
            dependencies=tuple(dict.fromkeys(str(d) for d in value.get("dependencies", []))),
            priority=str(value.get("priority", "normal")),
            status=str(value.get("status", "pending")),
            assignee=value.get("assignee"),
            workflow=str(value.get("workflow", "implement")),
            optional=bool(value.get("optional", False)),
            read_only=bool(value.get("read_only", False)),
            max_repair_cycles=int(value.get("max_repair_cycles", 2)),
            timeout_minutes=int(value.get("timeout_minutes", 60)),
            context_refs=tuple(str(c) for c in value.get("context_refs", [])),
            created_at=str(value.get("created_at") or _now()),
            started_at=value.get("started_at"),
            completed_at=value.get("completed_at"),
            error=value.get("error"),
        )


@dataclass(frozen=True)
class PlanConstraints:
    max_subtasks: int = MAX_SUBTASKS
    max_depth: int = MAX_DEPTH
    max_parallel: int = 2
    max_repair_cycles: int = 2
    max_context_chars: int = MAX_CONTEXT_CHARS

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_subtasks": self.max_subtasks,
            "max_depth": self.max_depth,
            "max_parallel": self.max_parallel,
            "max_repair_cycles": self.max_repair_cycles,
            "max_context_chars": self.max_context_chars,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "PlanConstraints":
        if value is None:
            return cls()
        unknown = set(value) - {
            "max_subtasks", "max_depth", "max_parallel",
            "max_repair_cycles", "max_context_chars",
        }
        if unknown:
            raise ContractError(f"Неизвестные ограничения плана: {sorted(unknown)}")
        data = {key: int(value[key]) for key in value if key in value}
        if data.get("max_subtasks", 1) < 1 or data["max_subtasks"] > MAX_SUBTASKS:
            raise ContractError("max_subtasks должен быть в диапазоне 1..12")
        if not 1 <= data.get("max_depth", 1) <= MAX_DEPTH:
            raise ContractError("max_depth должен быть в диапазоне 1..3")
        if not 1 <= data.get("max_parallel", 1) <= 4:
            raise ContractError("max_parallel должен быть в диапазоне 1..4")
        if not 0 <= data.get("max_repair_cycles", 0) <= 5:
            raise ContractError("max_repair_cycles должен быть в диапазоне 0..5")
        if not 512 <= data.get("max_context_chars", 1024) <= MAX_CONTEXT_CHARS:
            raise ContractError("max_context_chars должен быть в диапазоне 512..12000")
        return cls(**data)


@dataclass(frozen=True)
class Plan:
    id: str
    root_task_id: str
    goal: str
    expected_result: str
    subtasks: tuple[SubTask, ...]
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    status: str = "draft"
    source: str = "router"
    workflow: str = "implement"
    constraints: PlanConstraints = field(default_factory=PlanConstraints)
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": self.id,
            "root_task_id": self.root_task_id,
            "goal": self.goal,
            "expected_result": self.expected_result,
            "status": self.status,
            "source": self.source,
            "workflow": self.workflow,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "constraints": self.constraints.to_dict(),
            "metadata": dict(self.metadata),
            "subtasks": [s.to_dict() for s in self.subtasks],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Plan":
        allowed = {
            "schema_version", "id", "root_task_id", "goal", "expected_result",
            "status", "source", "workflow", "created_at", "updated_at",
            "constraints", "metadata", "subtasks",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ContractError(f"Неизвестные поля плана: {sorted(unknown)}")
        if value.get("schema_version") != SCHEMA_VERSION:
            raise ContractError("Неизвестная версия схемы плана")
        subtasks = tuple(SubTask.from_dict(s) for s in value["subtasks"])
        return cls(
            id=str(value["id"]),
            root_task_id=str(value["root_task_id"]),
            goal=str(value["goal"]),
            expected_result=str(value["expected_result"]),
            subtasks=subtasks,
            created_at=str(value.get("created_at") or _now()),
            updated_at=str(value.get("updated_at") or _now()),
            status=str(value.get("status", "draft")),
            source=str(value.get("source", "router")),
            workflow=str(value.get("workflow", "implement")),
            constraints=PlanConstraints.from_dict(value.get("constraints")),
            metadata=dict(value.get("metadata") or {}),
        )

    def subtask(self, subtask_id: str) -> SubTask | None:
        return next((s for s in self.subtasks if s.id == subtask_id), None)

    def validate(self) -> list[tuple[str, str]]:
        """Return structural errors; an empty list means the plan is usable."""
        errors: list[tuple[str, str]] = []
        if not ID_RE.match(self.id):
            errors.append(("id", "некорректный ID плана"))
        if not ID_RE.match(self.root_task_id):
            errors.append(("root_task_id", "некорректный ID корневой задачи"))
        if self.root_task_id != self.id:
            errors.append(("root_task_id", "должен совпадать с id плана"))
        if self.status not in PLAN_STATUSES:
            errors.append(("status", "неизвестный статус плана"))
        if self.workflow not in WORKFLOWS:
            errors.append(("workflow", "неизвестный тип работы"))
        if not isinstance(self.goal, str) or not self.goal.strip():
            errors.append(("goal", "не может быть пустым"))
        if not isinstance(self.expected_result, str) or not self.expected_result.strip():
            errors.append(("expected_result", "не может быть пустым"))
        if contains_secret_like_text(self.goal):
            errors.append(("goal", "секретные данные в цели плана запрещены"))
        if contains_secret_like_text(self.expected_result):
            errors.append(("expected_result", "секретные данные в ожидаемом результате запрещены"))
        if not self.subtasks:
            errors.append(("subtasks", "план не содержит подзадач"))
            return errors
        if len(self.subtasks) > self.constraints.max_subtasks:
            errors.append(("subtasks", f"больше подзадач, чем разрешено "
                                       f"({len(self.subtasks)} > {self.constraints.max_subtasks})"))

        ids: set[str] = set()
        scopes: dict[tuple[str, tuple[str, ...], tuple[str, ...]], str] = {}
        for index, subtask in enumerate(self.subtasks):
            prefix = f"subtasks[{index}]"
            if not ID_RE.match(subtask.id):
                errors.append((f"{prefix}.id", "некорректный ID"))
                continue
            if subtask.id in ids:
                errors.append((f"{prefix}.id", "дубликат ID подзадачи"))
            ids.add(subtask.id)
            if subtask.role not in ROLES:
                errors.append((f"{prefix}.role", f"допустимо: {sorted(ROLES)}"))
            if subtask.priority not in PRIORITIES:
                errors.append((f"{prefix}.priority", f"допустимо: {sorted(PRIORITIES)}"))
            if subtask.workflow not in WORKFLOWS:
                errors.append((f"{prefix}.workflow", "неизвестный тип работы"))
            if subtask.status not in TASK_STATUSES:
                errors.append((f"{prefix}.status", "неизвестный статус подзадачи"))
            if subtask.parent_id is not None and subtask.parent_id not in {self.id, *ids}:
                # IDs of later entries are still collected below; the explicit
                # parent check runs after the loop.
                pass
            if subtask.read_only and subtask.allowed_paths:
                errors.append((f"{prefix}.allowed_paths", "read-only подзадача не может допускать пути"))
            if not subtask.read_only and not subtask.allowed_paths:
                errors.append((f"{prefix}.allowed_paths", "нужен точный список файлов или read_only=true"))
            if not subtask.description.strip():
                errors.append((f"{prefix}.description", "не может быть пустым"))
            if not subtask.expected_result.strip():
                errors.append((f"{prefix}.expected_result", "не может быть пустым"))
            for field_name, value in (
                (f"{prefix}.title", subtask.title),
                (f"{prefix}.description", subtask.description),
                (f"{prefix}.expected_result", subtask.expected_result),
            ):
                if contains_secret_like_text(value):
                    errors.append((field_name, "секретные данные в подзадаче запрещены"))
            for criterion_index, criterion in enumerate(subtask.acceptance_criteria):
                if contains_secret_like_text(criterion.description):
                    errors.append((f"{prefix}.acceptance_criteria[{criterion_index}].description",
                                   "секретные данные в критерии приёмки запрещены"))
            if not subtask.acceptance_criteria:
                errors.append((f"{prefix}.acceptance_criteria", "нужен критерий приёмки"))
            if not 0 <= subtask.max_repair_cycles <= self.constraints.max_repair_cycles:
                errors.append((f"{prefix}.max_repair_cycles",
                               f"не может превышать {self.constraints.max_repair_cycles}"))
            if not 1 <= subtask.timeout_minutes <= 1440:
                errors.append((f"{prefix}.timeout_minutes", "должен быть 1..1440"))
            if subtask.status in {"completed", "failed", "cancelled"} and not subtask.completed_at:
                errors.append((f"{prefix}.completed_at", "завершённая подзадача без completed_at"))
            if subtask.status in {"pending", "ready", "running", "waiting", "blocked",
                                 "paused", "retrying", "recovering", "unknown"} and subtask.completed_at:
                errors.append((f"{prefix}.completed_at", "незавершённая подзадача с completed_at"))
            if subtask.assignee is not None and not isinstance(subtask.assignee, str):
                errors.append((f"{prefix}.assignee", "должен быть строкой или null"))
            scope = (
                " ".join(subtask.title.casefold().split()),
                tuple(subtask.allowed_paths),
                tuple(subtask.dependencies),
            )
            if scope in scopes:
                errors.append((f"{prefix}.id", "повторяющаяся подзадача с тем же объёмом и зависимостями"))
            else:
                scopes[scope] = subtask.id

        for index, subtask in enumerate(self.subtasks):
            prefix = f"subtasks[{index}]"
            if subtask.parent_id not in (None, self.id, *ids):
                errors.append((f"{prefix}.parent_id", "родительская подзадача не найдена"))
            for dependency in subtask.dependencies:
                if dependency == subtask.id:
                    errors.append((f"{prefix}.dependencies", "зависимость от себя"))
                elif dependency not in ids:
                    errors.append((f"{prefix}.dependencies", f"зависимость {dependency} не найдена"))

        # Parent links must form a tree rooted at the plan root (no parent cycles).
        parent_cycle = self._find_parent_cycle()
        if parent_cycle:
            errors.append(("parent_id", f"цикл в родительских связях: {' -> '.join(parent_cycle)}"))
        depth = self._tree_depth()
        if depth > self.constraints.max_depth:
            errors.append(("subtasks", f"глубина дерева {depth} превышает "
                                       f"{self.constraints.max_depth}"))

        # Dependency cycles (Kahn).  Report one concrete cycle path.
        cycle = self._dependency_cycle()
        if cycle:
            errors.append(("dependencies", f"цикл в зависимостях: {' -> '.join(cycle)}"))

        if self.workflow == "analysis":
            for index, subtask in enumerate(self.subtasks):
                if not subtask.read_only:
                    errors.append((f"subtasks[{index}].read_only",
                                   "аналитический workflow не может разрешать изменения файлов"))
        return errors

    def validate_or_raise(self) -> None:
        errors = self.validate()
        if errors:
            raise PlanValidationError(errors)

    def _find_parent_cycle(self) -> list[str] | None:
        parents: dict[str, str | None] = {s.id: s.parent_id for s in self.subtasks}
        state: dict[str, int] = {}
        path: list[str] = []

        def visit(node: str) -> list[str] | None:
            state[node] = 1
            path.append(node)
            parent = parents.get(node)
            if parent is not None:
                if state.get(parent) == 1:
                    start = path.index(parent)
                    return path[start:] + [parent]
                if state.get(parent, 0) == 0:
                    found = visit(parent)
                    if found:
                        return found
            path.pop()
            state[node] = 2
            return None

        for subtask in self.subtasks:
            if state.get(subtask.id, 0) == 0:
                found = visit(subtask.id)
                if found:
                    return found
        return None

    def _dependency_cycle(self) -> list[str] | None:
        nodes = [s.id for s in self.subtasks]
        children = {node: [] for node in nodes}
        indegree = {node: 0 for node in nodes}
        for subtask in self.subtasks:
            for dependency in subtask.dependencies:
                if dependency in children:
                    children[dependency].append(subtask.id)
                    indegree[subtask.id] += 1
        queue = [node for node in nodes if indegree[node] == 0]
        seen = 0
        while queue:
            node = queue.pop()
            seen += 1
            for child in children[node]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)
        if seen == len(nodes):
            return None
        remaining = {node for node in nodes if indegree[node] > 0}
        # Extract a concrete cycle for the error message.
        start = next(iter(remaining))
        path = [start]
        position = {start: 0}
        current = start
        while True:
            subtask = next(s for s in self.subtasks if s.id == current)
            nxt = next((d for d in subtask.dependencies if d in remaining), None)
            if nxt is None:
                return None
            if nxt in position:
                return path[position[nxt]:] + [nxt]
            position[nxt] = len(path)
            path.append(nxt)
            current = nxt

    def _tree_depth(self) -> int:
        children: dict[str, list[str]] = {s.id: [] for s in self.subtasks}
        roots: list[str] = []
        for subtask in self.subtasks:
            if subtask.parent_id in (None, self.id):
                roots.append(subtask.id)
            else:
                children.setdefault(subtask.parent_id, []).append(subtask.id)
        if not roots:
            return 0

        def depth(node: str, seen: frozenset[str]) -> int:
            if node in seen:
                return 0
            return 1 + max((depth(child, seen | {node}) for child in children.get(node, [])), default=0)

        return max((depth(root, frozenset()) for root in roots), default=0)

    def ready_task_ids(self) -> list[str]:
        """IDs with no unresolved dependencies (independent of runtime state)."""
        done: set[str] = set()
        ready: list[str] = []
        remaining = {s.id: set(s.dependencies) for s in self.subtasks}
        while remaining:
            progressed = False
            for subtask_id in sorted(remaining):
                if remaining[subtask_id] <= done:
                    ready.append(subtask_id)
                    done.add(subtask_id)
                    progressed = True
                    del remaining[subtask_id]
            if not progressed:
                break
        return ready


@dataclass(frozen=True)
class Handoff:
    """Bounded, structured context passed from one executor to the next."""

    subtask_id: str
    parent_task_id: str
    created_at: str = field(default_factory=_now)
    summary: str = ""
    files_changed: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    remaining_dependencies: tuple[str, ...] = ()
    next_actions: tuple[str, ...] = ()
    context_refs: tuple[str, ...] = ()
    budget_chars: int = MAX_CONTEXT_CHARS

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "subtask_id": self.subtask_id,
            "parent_task_id": self.parent_task_id,
            "created_at": self.created_at,
            "summary": self.summary,
            "files_changed": list(self.files_changed),
            "tests": list(self.tests),
            "findings": list(self.findings),
            "decisions": list(self.decisions),
            "warnings": list(self.warnings),
            "remaining_dependencies": list(self.remaining_dependencies),
            "next_actions": list(self.next_actions),
            "context_refs": list(self.context_refs),
            "budget_chars": self.budget_chars,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Handoff":
        allowed = {
            "schema_version", "subtask_id", "parent_task_id", "created_at",
            "summary", "files_changed", "tests", "findings", "decisions",
            "warnings", "remaining_dependencies", "next_actions", "context_refs",
            "budget_chars",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ContractError(f"Неизвестные поля handoff: {sorted(unknown)}")
        if value.get("schema_version") != SCHEMA_VERSION:
            raise ContractError("Неизвестная версия схемы handoff")
        return cls(
            subtask_id=str(value["subtask_id"]),
            parent_task_id=str(value["parent_task_id"]),
            created_at=str(value.get("created_at") or _now()),
            summary=str(value.get("summary", ""))[:MAX_SUMMARY_CHARS],
            files_changed=tuple(str(p) for p in value.get("files_changed", [])[:MAX_PATHS]),
            tests=tuple(str(t) for t in value.get("tests", [])[:20]),
            findings=tuple(str(f) for f in value.get("findings", [])[:20]),
            decisions=tuple(str(d) for d in value.get("decisions", [])[:20]),
            warnings=tuple(str(w) for w in value.get("warnings", [])[:20]),
            remaining_dependencies=tuple(str(d) for d in value.get("remaining_dependencies", [])[:20]),
            next_actions=tuple(str(a) for a in value.get("next_actions", [])[:20]),
            context_refs=tuple(str(c) for c in value.get("context_refs", [])[:20]),
            budget_chars=int(value.get("budget_chars", MAX_CONTEXT_CHARS)),
        )

    def _safe_items(self) -> tuple[tuple[str, ...], ...]:
        return (
            self.summary.splitlines(),
            self.files_changed,
            self.tests,
            self.findings,
            self.decisions,
            self.warnings,
            self.remaining_dependencies,
            self.next_actions,
        )

    def context_block(self) -> str:
        """Render only the next executor needs, with a hard character budget."""
        lines = ["Контекст от предыдущего исполнителя (только необходимое):"]
        if self.summary.strip():
            lines.append(f"Что сделано: {self.summary.strip()[:1200]}")
        if self.files_changed:
            lines.append("Изменённые файлы: " + ", ".join(self.files_changed[:50]))
        if self.tests:
            lines.append("Проверки: " + " | ".join(self.tests[:20]))
        blocking = [w for w in self.warnings if w.strip()]
        if blocking:
            lines.append("Важные предупреждения: " + " | ".join(blocking[:10]))
        if self.decisions:
            lines.append("Принятые решения: " + " | ".join(self.decisions[:10]))
        if self.findings:
            lines.append("Оставленные дефекты: " + " | ".join(self.findings[:10]))
        if self.next_actions:
            lines.append("Что нужно следующему: " + " | ".join(self.next_actions[:10]))
        if self.remaining_dependencies:
            lines.append("Остающиеся зависимости: " + ", ".join(self.remaining_dependencies[:20]))
        text = "\n".join(lines)
        if len(text) > self.budget_chars:
            text = text[: max(0, self.budget_chars - 40)] + "\n... [контекст обрезан]"
        return text


def _contains_secret(value: str) -> bool:
    lowered = value.casefold()
    return any(marker.casefold() in lowered for marker in SECRET_MARKERS)


def _scan_for_secrets(value: Any, path: str = "data", depth: int = 0) -> str | None:
    if depth > 16:
        return f"{path}: слишком глубокая вложенность"
    if isinstance(value, str):
        if _contains_secret(value):
            return path
        return None
    if isinstance(value, list):
        for index, item in enumerate(value[:200]):
            found = _scan_for_secrets(item, f"{path}[{index}]", depth + 1)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                return f"{path}: нестроковый ключ"
            if key.casefold() in FORBIDDEN_DATA_KEYS:
                return f"{path}.{key}"
            found = _scan_for_secrets(item, f"{path}.{key}", depth + 1)
            if found:
                return found
        return None
    return None


@dataclass(frozen=True)
class EventEnvelope:
    event_id: str
    event_type: str
    task_id: str
    parent_task_id: str | None
    agent_id: str | None
    role: str | None
    stage: str | None
    timestamp: str
    status: str
    message: str
    prev_event_id: str | None = None
    correlation_id: str | None = None
    schema_version: int = SCHEMA_VERSION
    model: str | None = None
    provider: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "task_id": self.task_id,
            "parent_task_id": self.parent_task_id,
            "agent_id": self.agent_id,
            "role": self.role,
            "stage": self.stage,
            "timestamp": self.timestamp,
            "status": self.status,
            "message": self.message[:MAX_MESSAGE_CHARS],
            "prev_event_id": self.prev_event_id,
            "correlation_id": self.correlation_id,
            "model": self.model,
            "provider": self.provider,
            "data": dict(self.data),
        }

    @classmethod
    def create(
        cls,
        event_type: str,
        *,
        task_id: str,
        parent_task_id: str | None = None,
        agent_id: str | None = None,
        role: str | None = None,
        stage: str | None = None,
        status: str,
        message: str = "",
        prev_event_id: str | None = None,
        correlation_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        data: Mapping[str, Any] | None = None,
        event_id: str | None = None,
        timestamp: str | None = None,
    ) -> "EventEnvelope":
        if event_type not in EVENT_TYPES:
            raise ContractError(f"Не разрешённый тип события: {event_type}")
        if not task_id:
            raise ContractError("task_id обязателен")
        if not isinstance(status, str) or not status:
            raise ContractError("status обязателен")
        return cls(
            event_id=event_id or str(uuid.uuid4()),
            event_type=event_type,
            task_id=task_id,
            parent_task_id=parent_task_id,
            agent_id=agent_id,
            role=role,
            stage=stage,
            timestamp=timestamp or _now(),
            status=status,
            message=(message or "")[:MAX_MESSAGE_CHARS],
            prev_event_id=prev_event_id,
            correlation_id=correlation_id,
            model=model,
            provider=provider,
            data=dict(data or {}),
        )

    def validate(self) -> list[tuple[str, str]]:
        errors: list[tuple[str, str]] = []
        if self.schema_version != SCHEMA_VERSION:
            errors.append(("schema_version", "неизвестная версия схемы"))
        if self.event_type not in EVENT_TYPES:
            errors.append(("event_type", "не разрешённый тип события"))
        if not ID_RE.match(self.task_id):
            errors.append(("task_id", "некорректный ID задачи"))
        if self.parent_task_id is not None and not ID_RE.match(self.parent_task_id):
            errors.append(("parent_task_id", "некорректный ID родителя"))
        if self.agent_id is not None and not isinstance(self.agent_id, str):
            errors.append(("agent_id", "должен быть строкой или null"))
        if self.role is not None and self.role not in ROLES:
            errors.append(("role", "неизвестная роль"))
        if not ISO_RE.match(self.timestamp or "") or _parse_iso(self.timestamp) is None:
            errors.append(("timestamp", "должно быть ISO-8601 UTC/смещённым"))
        if _parse_iso(self.timestamp) is not None:
            if _parse_iso(self.timestamp).tzinfo is None:
                errors.append(("timestamp", "требуется часовой пояс"))
        if not isinstance(self.message, str):
            errors.append(("message", "должна быть строкой"))
        if len(self.message) > MAX_MESSAGE_CHARS:
            errors.append(("message", f"слишком длинное (максимум {MAX_MESSAGE_CHARS})"))
        if contains_secret_like_text(self.message):
            errors.append(("message", "секретные данные в сообщении запрещены (используйте publish_safe/redact_text)"))
        if self.prev_event_id is not None and not isinstance(self.prev_event_id, str):
            errors.append(("prev_event_id", "должен быть строкой или null"))
        if self.model is not None and (not isinstance(self.model, str) or len(self.model) > 200):
            errors.append(("model", "должна быть строкой до 200 символов"))
        if self.provider is not None and (not isinstance(self.provider, str) or len(self.provider) > 200):
            errors.append(("provider", "должна быть строкой до 200 символов"))
        secret = _scan_for_secrets(self.data, "data")
        if secret:
            errors.append(("data", f"запрещённые/секретные данные: {secret}"))
        return errors

    def validate_or_raise(self) -> None:
        errors = self.validate()
        if errors:
            raise ContractError("; ".join(f"{path}: {message}" for path, message in errors[:10]))


def redact_text(text: str, *, limit: int = 2000) -> str:
    """Best-effort redaction for free-form text embedded in logs/events."""
    if not isinstance(text, str):
        return ""
    redacted = SECRET_TEXT_RE.sub("[REDACTED]", text)
    for marker in ("sk-", "ghp_", "github_pat_", "AKIA"):
        if marker in redacted:
            redacted = redacted.replace(marker, "[REDACTED]")
    if len(redacted) > limit:
        redacted = redacted[:limit] + "…"
    return redacted


def new_plan_id() -> str:
    return f"plan-{uuid.uuid4().hex[:12]}"


def subtask_id(prefix: str, index: int) -> str:
    safe_prefix = re.sub(r"[^a-z0-9_-]", "", prefix.casefold())[:16] or "task"
    return f"{safe_prefix}-{index:02d}"


def clone_plan(plan: Plan, **changes: Any) -> Plan:
    """Return a validated copy with only explicitly allowed fields replaced."""
    data = plan.to_dict()
    data.update(changes)
    if "constraints" in changes and isinstance(changes["constraints"], Mapping):
        data["constraints"] = dict(changes["constraints"])
    if "subtasks" in changes and isinstance(changes["subtasks"], Sequence) and not isinstance(changes["subtasks"], str):
        data["subtasks"] = [s.to_dict() if isinstance(s, SubTask) else s for s in changes["subtasks"]]
    clone = Plan.from_dict(data)
    clone.validate_or_raise()
    return clone


def order_subtasks(plan: Plan) -> list[SubTask]:
    """Deterministic topological order (dependencies first, then priority/ID)."""
    by_id = {s.id: s for s in plan.subtasks}
    indegree = {s.id: len(set(s.dependencies)) for s in plan.subtasks}
    children: dict[str, list[str]] = {s.id: [] for s in plan.subtasks}
    for subtask in plan.subtasks:
        for dependency in set(subtask.dependencies):
            children.setdefault(dependency, []).append(subtask.id)
    queue = [node for node, degree in indegree.items() if degree == 0]
    priority_rank = {"critical": 0, "high": 1, "normal": 2, "low": 3}
    ordered: list[str] = []
    while queue:
        queue.sort(key=lambda node: (priority_rank.get(by_id[node].priority, 9), by_id[node].created_at, node))
        node = queue.pop(0)
        ordered.append(node)
        for child in sorted(children.get(node, [])):
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if len(ordered) != len(plan.subtasks):
        raise PlanValidationError([("dependencies", "циклические зависимости")])
    return [by_id[node] for node in ordered]