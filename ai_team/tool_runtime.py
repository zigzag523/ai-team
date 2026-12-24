#!/usr/bin/env python3
"""Agent Tool Runtime — execution layer for model-requested tool calls.

Separation of powers (Part-7 / Phase D):
- the Router only *requests* tool calls (normalized ``tool_calls``);
- this runtime validates schemas, applies permission tiers, executes through
  registered handlers, records a secret-free audit and enforces limits;
- there is NO universal ``run_shell``: command execution lives in the tool
  layer behind an allowlisted controlled executor (see tool_sets).

Limits enforced by ``run_tool_loop``: iterations, tool-call count, deadline,
token budget, cooperative cancellation, cycle detection and per-iteration
persistence via ``history_sink`` (restart recovery reads the durable sink).
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ai_team.runtime_monitor import redact
from ai_team.tool_checkpoint import ToolCheckpointStore

MAX_ERROR_CHARS = 400
MAX_OUTPUT_CHARS = 8_000
MAX_AUDIT_ARGS_CHARS = 600
# Conservative tokenizer estimate: 1 token per 3 characters for mixed text.
# It deliberately overestimates for Cyrillic/JSON and underestimates only for
# very long ASCII tokens, which is acceptable as a guard rail (not billing).
TOKENS_PER_CHAR = 3
DEFAULT_CONTEXT_SAFETY_MARGIN = 4_096
DEFAULT_COMPACT_KEEP_RECENT = 8
COMPACT_PREVIEW_CHARS = 1_200
ARG_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")

PERMISSION_TIERS = (
    "READ_ONLY",
    "SAFE_LOCAL_WRITE",
    "CONTROLLED_GIT",
    "EXTERNAL_MUTATION",
    "HIGH_RISK",
)


class ToolRuntimeError(RuntimeError):
    """Base class; messages never contain secrets."""


class ToolCallingUnsupported(ToolRuntimeError):
    """Tool calling is required but unsupported — explicit, no fallback."""


class ToolNotFound(ToolRuntimeError):
    pass


class ToolArgumentsInvalid(ToolRuntimeError):
    def __init__(self, message: str, errors: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.errors = list(errors)


class ToolForbidden(ToolRuntimeError):
    pass


class ToolTimeout(ToolRuntimeError):
    pass


class LoopLimitExceeded(ToolRuntimeError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Mapping[str, Any]
    permission: str
    mutating: bool
    stage: str
    handler: Callable[[Mapping[str, Any], "ToolContext"], Any] = field(
        default=None, repr=False, compare=False)
    timeout_seconds: float = 30.0

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }


@dataclass
class ToolContext:
    root: Path
    role: str
    grants: Mapping[str, Any] = field(default_factory=dict)
    deadline: float | None = None
    cancel: Callable[[], bool] | None = None
    # Vision 1.0: task whose attachments the tools may inspect (none = no task).
    task_id: str | None = None

    def cancelled(self) -> bool:
        return bool(self.cancel and self.cancel())


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    ok: bool
    output: Any = None
    error_kind: str | None = None
    error: str | None = None
    duration_ms: int = 0

    def as_tool_message(self) -> dict[str, Any]:
        payload = {
            "ok": self.ok,
            "output": self.output if self.ok else None,
            "error_kind": self.error_kind,
            "error": self.error,
        }
        return {
            "role": "tool",
            "tool_call_id": self.call_id,
            "name": self.name,
            "content": json.dumps(payload, ensure_ascii=False)[:MAX_OUTPUT_CHARS],
        }


# ── JSON-Schema subset validation ──────────────────────────────────────

def validate_arguments(schema: Mapping[str, Any], value: Any, path: str = "$") -> list[str]:
    """Validate against the JSON-Schema subset used by our tool registry."""
    errors: list[str] = []
    if not isinstance(schema, Mapping):
        return [f"{path}: некорректная схема параметров"]
    expected = schema.get("type")
    if expected == "object":
        if not isinstance(value, dict):
            return [f"{path}: ожидался объект"]
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                errors.append(f"{path}: отсутствует обязательный параметр '{key}'")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in properties:
                    errors.append(f"{path}: неизвестный параметр '{key}'")
        for key, sub in properties.items():
            if key in value and isinstance(sub, Mapping):
                errors.extend(validate_arguments(sub, value[key], f"{path}.{key}"))
    elif expected == "array":
        if not isinstance(value, list):
            errors.append(f"{path}: ожидался массив")
        else:
            items = schema.get("items")
            if isinstance(items, Mapping):
                for index, item in enumerate(value[:100]):
                    errors.extend(validate_arguments(items, item, f"{path}[{index}]"))
            maximum = schema.get("maxItems")
            if isinstance(maximum, int) and len(value) > maximum:
                errors.append(f"{path}: слишком много элементов (макс. {maximum})")
    elif expected == "string":
        if not isinstance(value, str):
            errors.append(f"{path}: ожидалась строка")
        else:
            minimum = schema.get("minLength")
            if isinstance(minimum, int) and len(value) < minimum:
                errors.append(f"{path}: строка короче {minimum}")
            maximum = schema.get("maxLength")
            if isinstance(maximum, int) and len(value) > maximum:
                errors.append(f"{path}: строка длиннее {maximum}")
            pattern = schema.get("pattern")
            if isinstance(pattern, str):
                try:
                    if not re.search(pattern, value):
                        errors.append(f"{path}: значение не соответствует шаблону")
                except re.error:
                    pass
    elif expected == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            errors.append(f"{path}: ожидалось целое число")
        else:
            errors.extend(_number_limits(schema, value, path))
    elif expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{path}: ожидалось число")
        else:
            errors.extend(_number_limits(schema, value, path))
    elif expected == "boolean":
        if not isinstance(value, bool):
            errors.append(f"{path}: ожидался логический флаг")
    elif expected == "null":
        if value is not None:
            errors.append(f"{path}: ожидалось null")
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        if value not in schema["enum"]:
            errors.append(f"{path}: значение вне допустимого списка")
    return errors


def _number_limits(schema: Mapping[str, Any], value: Any, path: str) -> list[str]:
    errors: list[str] = []
    minimum = schema.get("minimum")
    if isinstance(minimum, (int, float)) and value < minimum:
        errors.append(f"{path}: значение меньше {minimum}")
    maximum = schema.get("maximum")
    if isinstance(maximum, (int, float)) and value > maximum:
        errors.append(f"{path}: значение больше {maximum}")
    return errors


# ── Audit (secret-free) ────────────────────────────────────────────────

class ToolAudit:
    """Append-only JSONL audit; arguments are redacted and truncated."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def record(self, entry: Mapping[str, Any]) -> None:
        payload = dict(entry)
        args = payload.get("arguments")
        if args is not None:
            try:
                text = json.dumps(args, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(args)
            payload["arguments"] = redact(text)[:MAX_AUDIT_ARGS_CHARS]
        # Redact the whole record, not only "arguments": callers/auxiliary
        # fields (note, error, output metadata) must not bypass the audit
        # control.  The key-aware redactor also removes credential-shaped
        # values that are not obvious from the arguments alone.
        payload = redact(payload)
        payload.setdefault(
            "at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        line = json.dumps(payload, ensure_ascii=False, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os_open_append(self.path)
            try:
                os_write_line(fd, line)
            finally:
                os_close(fd)


def os_open_append(path: Path) -> int:
    path = Path(path)
    if path.is_symlink():
        raise ToolRuntimeError("Audit log path must not be a symlink.")
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ToolRuntimeError("Audit log directory must be a real directory.")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ToolRuntimeError("Audit log path must be a regular file.")
        if info.st_mode & 0o077:
            os.chmod(path, 0o600)
    else:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    os.fchmod(fd, 0o600)
    return fd


def os_write_line(fd: int, line: str) -> None:
    import os
    os.write(fd, (line + "\n").encode("utf-8"))


def os_close(fd: int) -> None:
    import os
    os.close(fd)


# ── Registry and permissions ───────────────────────────────────────────

class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if not TOOL_NAME_RE.fullmatch(spec.name):
            raise ToolRuntimeError(f"Недопустимое имя инструмента: {spec.name!r}")
        if spec.permission not in PERMISSION_TIERS:
            raise ToolRuntimeError(f"Неизвестный уровень прав: {spec.permission}")
        if not callable(spec.handler):
            raise ToolRuntimeError(f"Инструмент {spec.name} без обработчика.")
        if spec.name in self._tools:
            raise ToolRuntimeError(f"Инструмент {spec.name} уже зарегистрирован.")
        if (not isinstance(spec.parameters, Mapping)
                or spec.parameters.get("type") != "object"):
            raise ToolRuntimeError(
                f"Схема параметров {spec.name} должна быть JSON Schema объекта.")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        spec = self._tools.get(name)
        if spec is None:
            raise ToolNotFound(f"Инструмент '{name}' не зарегистрирован.")
        return spec

    def specs(self) -> list[ToolSpec]:
        return [self._tools[name] for name in sorted(self._tools)]

    def schemas_for(self, policy: "PermissionPolicy") -> list[dict[str, Any]]:
        return [spec.schema() for spec in self.specs() if policy.allows(spec)]


@dataclass(frozen=True)
class PermissionPolicy:
    """Role- and grant-based authorization for tool execution."""

    role: str
    allowed_tiers: tuple[str, ...] = ("READ_ONLY",)
    allowed_stages: tuple[str, ...] = ()
    allowed_tools: frozenset[str] | None = None
    controlled_git_roots: tuple[str, ...] = ()
    safe_write_roots: tuple[str, ...] = ()

    def tier_allowed(self, permission: str) -> bool:
        if permission not in PERMISSION_TIERS:
            return False
        limit = max(
            (PERMISSION_TIERS.index(tier) for tier in self.allowed_tiers),
            default=-1,
        )
        return PERMISSION_TIERS.index(permission) <= limit

    def allows(self, spec: ToolSpec) -> bool:
        if not self.tier_allowed(spec.permission):
            return False
        if self.allowed_stages and spec.stage not in self.allowed_stages:
            return False
        if self.allowed_tools is not None and spec.name not in self.allowed_tools:
            return False
        return True

    def authorize(self, spec: ToolSpec, root: Path) -> None:
        if not self.tier_allowed(spec.permission):
            raise ToolForbidden(
                f"Роль '{self.role}' не имеет уровня прав {spec.permission} "
                f"для инструмента '{spec.name}'.")
        if self.allowed_stages and spec.stage not in self.allowed_stages:
            raise ToolForbidden(
                f"Инструмент '{spec.name}' (этап {spec.stage}) не входит в "
                f"набор этапов роли '{self.role}'.")
        if self.allowed_tools is not None and spec.name not in self.allowed_tools:
            raise ToolForbidden(
                f"Инструмент '{spec.name}' запрещён для роли '{self.role}'.")
        resolved = str(Path(root).resolve())
        if spec.permission == "CONTROLLED_GIT":
            if resolved not in {str(Path(item).resolve())
                                for item in self.controlled_git_roots}:
                raise ToolForbidden(
                    "CONTROLLED_GIT не выдан для этого репозитория "
                    "(grant относится только к разрешённым корням).")
        if spec.permission == "SAFE_LOCAL_WRITE":
            roots = self.safe_write_roots or (resolved,)
            if resolved not in {str(Path(item).resolve()) for item in roots}:
                raise ToolForbidden(
                    "SAFE_LOCAL_WRITE не выдан для этого репозитория.")


# ── Execution ──────────────────────────────────────────────────────────

@dataclass
class ExecutionBudget:
    max_calls: int = 20
    deadline: float | None = None
    calls_used: int = 0

    def charge(self) -> None:
        if self.calls_used >= self.max_calls:
            raise LoopLimitExceeded(
                "max_tool_calls",
                f"Достигнут лимит инструментов за цикл ({self.max_calls}).")
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise LoopLimitExceeded("deadline", "Достигнут дедлайн цикла инструментов.")
        self.calls_used += 1


def execute_call(
    registry: ToolRegistry,
    policy: PermissionPolicy,
    call: Mapping[str, Any],
    context: ToolContext,
    budget: ExecutionBudget,
    audit: ToolAudit | None = None,
) -> ToolResult:
    started = time.monotonic()
    call_id = str(call.get("id") or "")[:128] or "call"
    name = str(call.get("name") or "")[:128]
    arguments = call.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {"__unparsed__": str(arguments)[:500]}

    def finish(result: ToolResult) -> ToolResult:
        if audit is not None:
            audit.record({
                "call_id": result.call_id,
                "tool": result.name,
                "role": context.role,
                "ok": result.ok,
                "error_kind": result.error_kind,
                "duration_ms": result.duration_ms,
                "arguments": arguments,
            })
        return result

    def fail(kind: str, message: str) -> ToolResult:
        return finish(ToolResult(
            call_id=call_id, name=name, ok=False, error_kind=kind,
            error=message[:MAX_ERROR_CHARS],
            duration_ms=int((time.monotonic() - started) * 1000)))

    if context.cancelled():
        return fail("cancelled", "Операция отменена до запуска.")
    try:
        budget.charge()
    except LoopLimitExceeded as exc:
        return fail("budget", str(exc))
    try:
        spec = registry.get(name)
    except ToolNotFound as exc:
        return fail("unknown_tool", str(exc))
    try:
        policy.authorize(spec, context.root)
    except ToolForbidden as exc:
        return fail("forbidden", str(exc))
    errors = validate_arguments(spec.parameters, arguments)
    if errors:
        return fail("invalid_args", "; ".join(errors)[:MAX_ERROR_CHARS])
    if context.deadline is not None and time.monotonic() > context.deadline:
        return fail("deadline", "Дедлайн цикла истёк перед выполнением.")

    timeout = spec.timeout_seconds
    if context.deadline is not None:
        timeout = max(0.1, min(timeout, context.deadline - time.monotonic()))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"tool-{name}") as pool:
        future = pool.submit(spec.handler, arguments, context)
        try:
            output = future.result(timeout=timeout)
        except FuturesTimeout:
            future.cancel()
            return fail("timeout", f"Инструмент '{name}' не завершился за "
                                   f"{spec.timeout_seconds:.0f} с.")
        except Exception as exc:  # noqa: BLE001 — handler errors are contained
            return fail("handler_error",
                        f"{type(exc).__name__}: {redact(str(exc))}"[:MAX_ERROR_CHARS])
    if context.cancelled():
        return fail("cancelled", "Операция отменена после выполнения.")
    if not isinstance(output, (str, dict, list, int, float, bool)) and output is not None:
        output = str(output)
    if isinstance(output, str) and len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n…[обрезано]"
    return finish(ToolResult(
        call_id=call_id, name=name, ok=True, output=output,
        duration_ms=int((time.monotonic() - started) * 1000)))


# ── Multi-step loop ────────────────────────────────────────────────────

@dataclass(frozen=True)
class Turn:
    """One provider turn normalized for the loop (from ModelRouter.Result)."""

    text: str = ""
    tool_calls: tuple[Mapping[str, Any], ...] = ()
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True)
class LoopOutcome:
    status: str                 # final | limit | cancelled | provider_error
    text: str
    iterations: int = 0
    tool_calls_made: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str | None = None
    history: tuple[Mapping[str, Any], ...] = ()
    context_tokens: int = 0
    compactions: int = 0
    compaction_saved_chars: int = 0
    checkpoint_status: str = ""
    checkpoint_rejected: str = ""


def estimate_tokens(value: Any) -> int:
    """Conservative token estimate for a string/JSON-serializable value."""
    if value is None:
        return 0
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    if not text:
        return 0
    return max(1, (len(text) + TOKENS_PER_CHAR - 1) // TOKENS_PER_CHAR)


def _message_content(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    try:
        return json.dumps(content, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(content)


def _compact_tool_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """Keep tool identity/status and a bounded preview; never drop the call ID."""
    raw = _message_content(message)
    name = str(message.get("name") or "tool")
    try:
        payload = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        payload = {}
    ok = payload.get("ok") if isinstance(payload, Mapping) else None
    error = payload.get("error") if isinstance(payload, Mapping) else None
    preview = raw[:COMPACT_PREVIEW_CHARS]
    if len(raw) > COMPACT_PREVIEW_CHARS:
        preview += f"\n…[обрезано, символов: {len(raw)}]"
    content = (
        f"[tool result compressed: {name} ok={ok} chars={len(raw)}"
        + (f" error={error}" if error else "")
        + f"]\n{preview}"
    )
    result = dict(message)
    result["content"] = content[:MAX_OUTPUT_CHARS]
    return result


def _compact_assistant_message(message: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(message)
    content = _message_content(message)
    if len(content) > COMPACT_PREVIEW_CHARS * 2:
        result["content"] = content[:COMPACT_PREVIEW_CHARS * 2] + (
            f"\n…[содержимого сообщения обрезано: {len(content)} символов]"
        )
    return result


def compact_history(
    messages: Sequence[Mapping[str, Any]],
    *,
    keep_recent: int = DEFAULT_COMPACT_KEEP_RECENT,
) -> tuple[list[dict[str, Any]], int, int]:
    """Compress old tool/assistant messages while preserving system/task/recent.

    Returns (new_messages, original_chars, compacted_chars). System and task are
    always kept intact; the most recent turns stay intact so the model can act on
    current observations. Older tool results keep name/status/call id and a
    preview, which is safer than dropping them and orphaning tool_call IDs.
    """
    items = [dict(item) for item in messages]
    if not items:
        return items, 0, 0
    original_chars = sum(len(_message_content(item)) for item in items)
    if len(items) <= max(2, keep_recent):
        return items, original_chars, original_chars

    system = items[0] if items[0].get("role") == "system" else None
    user = items[1] if len(items) > 1 and items[1].get("role") == "user" else None
    protected = [item for item in (system, user) if item is not None]
    # Always keep the last two messages intact (usually an assistant/tool pair
    # that the model needs for the next action); keep_recent protects more.
    recent_start = max(2, len(items) - max(2, keep_recent))
    compressed: list[dict[str, Any]] = list(protected)
    for index, item in enumerate(items[2:], start=2):
        if index >= recent_start:
            compressed.append(dict(item))
            continue
        if item.get("role") == "tool":
            compressed.append(_compact_tool_message(item))
        elif item.get("role") == "assistant":
            compressed.append(_compact_assistant_message(item))
        else:
            # Old user/system-like messages: preserve a bounded excerpt.
            result = dict(item)
            content = _message_content(item)
            if len(content) > COMPACT_PREVIEW_CHARS:
                result["content"] = content[:COMPACT_PREVIEW_CHARS] + (
                    f"\n…[обрезано: {len(content)} символов]"
                )
            compressed.append(result)
    compacted_chars = sum(len(_message_content(item)) for item in compressed)
    return compressed, original_chars, compacted_chars


@dataclass(frozen=True)
class ContextPolicy:
    context_window_tokens: int = 0
    safety_margin_tokens: int = DEFAULT_CONTEXT_SAFETY_MARGIN
    keep_recent_messages: int = DEFAULT_COMPACT_KEEP_RECENT
    max_output_reserve_tokens: int = 1_600

    def effective_budget(self) -> int:
        if self.context_window_tokens <= 0:
            return 0
        return max(0, self.context_window_tokens - self.safety_margin_tokens)


def prepare_request(
    messages: Sequence[Mapping[str, Any]],
    tools_schema: Sequence[Mapping[str, Any]],
    policy: ContextPolicy,
    *,
    max_output_tokens: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return messages that fit the model context, or a context_limit result.

    The system/task and recent turns are never dropped. If even compacted
    history plus tools and an output reserve does not fit, the caller must not
    send the request; run_tool_loop converts that into an explicit limit.
    """
    tools = [dict(item) for item in tools_schema]
    base = {
        "requested": False,
        "compacted": False,
        "context_tokens": 0,
        "original_chars": 0,
        "compacted_chars": 0,
        "compactions": 0,
        "saved_chars": 0,
        "reason": "",
    }
    if policy.context_window_tokens <= 0:
        base["requested"] = True
        base["context_tokens"] = (
            estimate_tokens(list(messages)) + estimate_tokens(tools)
            + int(max_output_tokens or 0)
        )
        return [dict(item) for item in messages], base

    reserve = int(max_output_tokens or policy.max_output_reserve_tokens)
    budget = policy.effective_budget()
    if budget <= reserve:
        base["reason"] = "context_limit"
        return [dict(item) for item in messages], base

    working = [dict(item) for item in messages]
    for _ in range(4):
        total = estimate_tokens(working) + estimate_tokens(tools) + reserve
        base["context_tokens"] = total
        if total <= budget:
            base["requested"] = True
            return working, base
        compacted, original_chars, compacted_chars = compact_history(
            working, keep_recent=policy.keep_recent_messages)
        base["original_chars"] = original_chars
        base["compacted_chars"] = compacted_chars
        base["saved_chars"] = max(0, original_chars - compacted_chars)
        base["compactions"] += 1
        base["compacted"] = True
        if estimate_tokens(compacted) + estimate_tokens(tools) + reserve > budget:
            # The most recent tool outputs may themselves be large; compress
            # down to the mandatory last pair before giving up.
            tighter, tight_original, tight_compacted = compact_history(
                compacted, keep_recent=2)
            if tight_compacted < compacted_chars:
                compacted, compacted_chars = tighter, tight_compacted
                base["compacted_chars"] = compacted_chars
                base["saved_chars"] = max(
                    base["saved_chars"], tight_original - tight_compacted)
        if compacted == working:
            # No further safe reduction; do not send an oversized request.
            base["reason"] = "context_limit"
            return [dict(item) for item in messages], base
        working = compacted
    base["reason"] = "context_limit"
    return [dict(item) for item in messages], base


def _assistant_tool_calls(messages: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    for item in reversed(list(messages)):
        if item.get("role") == "assistant" and item.get("tool_calls"):
            return list(item["tool_calls"])
    return []


def run_tool_loop(
    request_fn: Callable[[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]], Turn],
    *,
    system: str,
    task: str,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    context: ToolContext,
    audit: ToolAudit | None = None,
    history_sink: Callable[[Mapping[str, Any]], None] | None = None,
    max_iterations: int = 8,
    max_tool_calls: int = 20,
    deadline_seconds: float = 300.0,
    token_budget: int = 200_000,
    parallel_tools: bool = False,
    context_policy: ContextPolicy | None = None,
    max_output_tokens: int = 1_600,
    checkpoint_store: ToolCheckpointStore | None = None,
    resume_checkpoint: bool = False,
) -> LoopOutcome:
    """Multi-step tool loop with hard limits, context governor and persistence.

    ``context_policy`` enables per-request context protection. When enabled the
    loop compacts old tool/assistant turns (never system/task/recent) and refuses
    to send an oversized request. ``history_sink`` still receives the original
    iteration events for audit/recovery.
    """
    if max_iterations < 1 or max_tool_calls < 1:
        raise ValueError("Лимиты цикла должны быть положительными.")
    deadline = time.monotonic() + max(0.0, deadline_seconds)
    budget = ExecutionBudget(max_calls=max_tool_calls, deadline=deadline)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": task},
    ]
    tools_schema = registry.schemas_for(policy)
    if not tools_schema:
        raise ToolCallingUnsupported(
            "Для роли доступны не поддерживаемые инструменты: проверь permission policy.")
    history: list[Mapping[str, Any]] = []
    seen_signatures: dict[str, int] = {}
    total_in = total_out = 0
    calls_made = 0
    governor = context_policy or ContextPolicy()
    last_context_stats: dict[str, Any] = {
        "requested": False, "compacted": False, "context_tokens": 0,
        "original_chars": 0, "compacted_chars": 0, "compactions": 0,
        "saved_chars": 0, "reason": "",
    }
    compactions = 0
    saved_chars = 0
    checkpoint_status = ""
    checkpoint_rejected = ""
    start_iteration = 1
    completed_entries: list[dict[str, Any]] = []

    if resume_checkpoint and checkpoint_store is not None:
        checkpoint = checkpoint_store.load()
        if checkpoint is not None:
            checkpoint_status = str(checkpoint.get("status") or "")
            if checkpoint_status == "final":
                return LoopOutcome(
                    "final", str(checkpoint.get("final_text") or ""),
                    int(checkpoint.get("iteration") or 0),
                    int(checkpoint.get("tool_calls_made") or 0),
                    int(checkpoint.get("input_tokens") or 0),
                    int(checkpoint.get("output_tokens") or 0),
                    None, tuple(checkpoint.get("messages") or ()),
                    checkpoint_status=checkpoint_status,
                )
            if checkpoint_status in {"limit", "cancelled"}:
                return LoopOutcome(
                    checkpoint_status, "",
                    int(checkpoint.get("iteration") or 0),
                    int(checkpoint.get("tool_calls_made") or 0),
                    int(checkpoint.get("input_tokens") or 0),
                    int(checkpoint.get("output_tokens") or 0),
                    "checkpoint_" + checkpoint_status,
                    tuple(checkpoint.get("messages") or ()),
                    checkpoint_status=checkpoint_status,
                )
            stored_messages = checkpoint.get("messages") or []
            if (len(stored_messages) < 2
                    or stored_messages[0].get("role") != "system"
                    or stored_messages[1].get("role") != "user"):
                checkpoint_rejected = "checkpoint_messages_invalid"
                return LoopOutcome(
                    "limit", "", 0, 0, 0, 0, "checkpoint_incomplete", (),
                    checkpoint_status=checkpoint_status,
                    checkpoint_rejected=checkpoint_rejected,
                )
            messages = [dict(item) for item in stored_messages]
            start_iteration = max(1, int(checkpoint.get("iteration") or 1))
            calls_made = int(checkpoint.get("tool_calls_made") or 0)
            total_in = int(checkpoint.get("input_tokens") or 0)
            total_out = int(checkpoint.get("output_tokens") or 0)
            completed_entries = [
                dict(item) for item in (checkpoint.get("completed_calls") or ())
                if isinstance(item, dict)
            ]
            if checkpoint_status == "executing":
                # A crash before the first result of this iteration: re-run only
                # if every pending call is read-only/idempotent. Mutations fail
                # closed so a crash cannot silently duplicate side effects.
                pending = _assistant_tool_calls(messages)
                unsafe = []
                for call in pending:
                    name = str(call.get("name") or "")
                    try:
                        spec = registry.get(name)
                    except ToolNotFound:
                        unsafe.append(name)
                        continue
                    if spec.permission != "READ_ONLY":
                        unsafe.append(name)
                if unsafe:
                    checkpoint_rejected = "checkpoint_incomplete_non_readonly:" + ",".join(unsafe[:5])
                    return LoopOutcome(
                        "limit", "", start_iteration - 1, calls_made, total_in, total_out,
                        "checkpoint_incomplete", tuple(messages),
                        checkpoint_status=checkpoint_status,
                        checkpoint_rejected=checkpoint_rejected,
                    )

    def persist(entry: Mapping[str, Any]) -> None:
        history.append(dict(entry))
        if history_sink is not None:
            history_sink(dict(entry))

    def save_checkpoint(status: str, *, iteration: int, final_text: str = "",
                        reason: str = "") -> None:
        if checkpoint_store is None:
            return
        try:
            checkpoint_store.save(
                iteration=iteration, status=status, messages=messages,
                completed_calls=completed_entries, input_tokens=total_in,
                output_tokens=total_out, tool_calls_made=calls_made,
                final_text=final_text, reason=reason,
            )
        except OSError:
            # Checkpointing must not break a working stage; the next attempt
            # can restart safely (mutations fail closed if resuming).
            pass

    for iteration in range(1, max_iterations + 1):
        if context.cancelled():
            return LoopOutcome("cancelled", "", iteration - 1, calls_made,
                               total_in, total_out, "cancelled", tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)
        if deadline_seconds <= 0 or time.monotonic() > deadline:
            return LoopOutcome("limit", "", iteration - 1, calls_made,
                               total_in, total_out, "deadline", tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)
        prepared, context_stats = prepare_request(
            messages, tools_schema, governor,
            max_output_tokens=max_output_tokens,
        )
        last_context_stats = context_stats
        if not context_stats.get("requested"):
            persist({"iteration": iteration, "event": "limit",
                     "reason": "context_limit",
                     "context_tokens": context_stats.get("context_tokens", 0)})
            if checkpoint_store is not None:
                save_checkpoint("limit", iteration=iteration, reason="context_limit")
            return LoopOutcome("limit", "", iteration - 1, calls_made,
                               total_in, total_out, "context_limit", tuple(history),
                               int(context_stats.get("context_tokens", 0)),
                               compactions, saved_chars)
        if context_stats.get("compactions"):
            compactions += int(context_stats.get("compactions", 0))
            saved_chars += int(context_stats.get("saved_chars", 0))
            persist({"iteration": iteration, "event": "context_compacted",
                     "original_chars": context_stats.get("original_chars", 0),
                     "compacted_chars": context_stats.get("compacted_chars", 0),
                     "saved_chars": context_stats.get("saved_chars", 0),
                     "context_tokens": context_stats.get("context_tokens", 0)})
        try:
            turn = request_fn(prepared, tools_schema)
        except Exception as exc:  # noqa: BLE001 — provider errors stop the loop
            persist({"iteration": iteration, "event": "provider_error",
                     "error": f"{type(exc).__name__}: {redact(str(exc))}"[:400]})
            if checkpoint_store is not None:
                save_checkpoint("limit", iteration=iteration, reason="provider_error")
            return LoopOutcome("provider_error", "", iteration - 1, calls_made,
                               total_in, total_out, "provider_error", tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)
        if context.cancelled():
            # Owner pressed stop while the model was thinking: no tool call
            # of this turn is executed.
            persist({"iteration": iteration, "event": "cancelled"})
            return LoopOutcome("cancelled", turn.text, iteration, calls_made,
                               total_in, total_out, "cancelled", tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)
        total_in += turn.input_tokens or 0
        total_out += turn.output_tokens or 0
        if total_in + total_out > token_budget:
            persist({"iteration": iteration, "event": "limit",
                     "reason": "token_budget"})
            if checkpoint_store is not None:
                save_checkpoint("limit", iteration=iteration, reason="token_budget")
            return LoopOutcome("limit", turn.text, iteration, calls_made,
                               total_in, total_out, "token_budget", tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)
        if not turn.tool_calls:
            persist({"iteration": iteration, "event": "final",
                     "output_tokens": turn.output_tokens})
            if checkpoint_store is not None:
                save_checkpoint("final", iteration=iteration, final_text=turn.text)
            return LoopOutcome("final", turn.text, iteration, calls_made,
                               total_in, total_out, None, tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)
        if calls_made + len(turn.tool_calls) > max_tool_calls:
            persist({"iteration": iteration, "event": "limit",
                     "reason": "max_tool_calls"})
            if checkpoint_store is not None:
                save_checkpoint("limit", iteration=iteration, reason="max_tool_calls")
            return LoopOutcome("limit", turn.text, iteration, calls_made,
                               total_in, total_out, "max_tool_calls", tuple(history),
                               last_context_stats.get("context_tokens", 0), compactions, saved_chars)

        assistant_content = turn.text or ""
        messages.append({
            "role": "assistant",
            "content": assistant_content,
            "tool_calls": [
                {"id": str(call.get("id") or f"call_{index}"),
                 "function": {
                     "name": str(call.get("name")),
                     "arguments": call.get("raw_arguments")
                     or json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                 }}
                for index, call in enumerate(turn.tool_calls)
            ],
        })

        if checkpoint_store is not None:
            save_checkpoint("executing", iteration=iteration, reason="iteration_started")

        def run_one(call: Mapping[str, Any]) -> ToolResult:
            return execute_call(registry, policy, call, context, budget, audit)

        if parallel_tools and len(turn.tool_calls) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(turn.tool_calls))) as pool:
                results = list(pool.map(run_one, turn.tool_calls))
        else:
            results = [run_one(call) for call in turn.tool_calls]

        iteration_entry: dict[str, Any] = {
            "iteration": iteration,
            "event": "tool_calls",
            "calls": [
                {"id": result.call_id, "tool": result.name, "ok": result.ok,
                 "error_kind": result.error_kind, "duration_ms": result.duration_ms}
                for result in results
            ],
        }
        persist(iteration_entry)
        for result in results:
            calls_made += 1
            messages.append(result.as_tool_message())
            completed_entries.append({
                "id": result.call_id,
                "tool": result.name,
                "ok": result.ok,
                "error_kind": result.error_kind,
                "duration_ms": result.duration_ms,
            })
            if checkpoint_store is not None:
                save_checkpoint("in_flight", iteration=iteration, reason="tool_result")
            signature = json.dumps(
                {"tool": result.name,
                 "args": _signature_args(turn, result)},
                ensure_ascii=False, sort_keys=True)
            seen_signatures[signature] = seen_signatures.get(signature, 0) + 1
            if seen_signatures[signature] >= 3:
                if checkpoint_store is not None:
                    save_checkpoint("limit", iteration=iteration, reason="cycle_detected")
                return LoopOutcome(
                    "limit", "", iteration, calls_made, total_in, total_out,
                    "cycle_detected", tuple(history),
                    last_context_stats.get("context_tokens", 0), compactions, saved_chars)
    if checkpoint_store is not None:
        save_checkpoint("limit", iteration=max_iterations, reason="max_iterations")
    return LoopOutcome("limit", "", max_iterations, calls_made,
                       total_in, total_out, "max_iterations", tuple(history),
                       last_context_stats.get("context_tokens", 0), compactions, saved_chars)


def _signature_args(turn: Turn, result: ToolResult) -> Any:
    for call in turn.tool_calls:
        if str(call.get("id")) == result.call_id:
            return call.get("arguments")
    return None


def ensure_tool_supporting_route(
    capabilities: Sequence[str],
    adapter_capabilities: Sequence[str],
    *,
    label: str = "route",
) -> None:
    """Explicit failure when tool calling is required but unsupported."""
    if "tools" not in set(capabilities):
        raise ToolCallingUnsupported(
            f"{label}: модель/маршрут не заявлена как поддерживающая tool calling "
            "(нет capabilities 'tools'); тихий текстовый fallback запрещён.")
    if "tools" not in set(adapter_capabilities):
        raise ToolCallingUnsupported(
            f"{label}: протокол адаптера не поддерживает tool calling; "
            "тихий текстовый fallback запрещён.")


def router_turn_from_result(result: Any) -> Turn:
    return Turn(
        text=getattr(result, "text", "") or "",
        tool_calls=tuple(getattr(result, "tool_calls", ()) or ()),
        input_tokens=getattr(result, "input_tokens", None),
        output_tokens=getattr(result, "output_tokens", None),
    )


def router_request_fn(router: Any, role: str, *, project_id: str | None = None,
                      task_id: str | None = None) -> Callable:
    """Glue: ModelRouter → loop request_fn (Router only *requests* calls)."""

    def request_fn(messages: Sequence[Mapping[str, Any]],
                   tools: Sequence[Mapping[str, Any]]) -> Turn:
        remaining = [dict(item) for item in messages]
        system_text = ""
        if remaining and remaining[0].get("role") == "system":
            system_text = str(remaining.pop(0).get("content") or "")
        if not remaining:
            raise ToolRuntimeError("Нет сообщений после system-промпта.")
        result = router.generate(
            role, "", system=system_text, messages=remaining, tools=tools,
            project_id=project_id, task_id=task_id,
        )
        return router_turn_from_result(result)

    return request_fn
