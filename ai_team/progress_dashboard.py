"""Telegram progress dashboard for AI Team tasks.

The dashboard is a *read adapter*: it consumes the authoritative TaskStore
records and the durable runtime event journal, plus optional Router usage and
Tool Runtime telemetry, and renders one editable Telegram card per task plus a
per-chat overview.  It never writes task state and never replaces the existing
event system.

Design constraints
------------------
* all timings come from timestamps in the task record / event journal (or from
  an injected clock in tests), so they survive controller restarts;
* progress is derived from completed lifecycle stages, never from elapsed time;
* unknown metrics are rendered as ``Нет данных`` instead of zeros or guesses;
* tool arguments, prompts, keys and private URLs are never rendered;
* every Telegram edit is coalesced/throttled and retried without blocking the
  orchestrator.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

# ---------------------------------------------------------------------------
# Canonical lifecycle
# ---------------------------------------------------------------------------

STAGE_ORDER: tuple[str, ...] = (
    "intake",
    "analysis",
    "planning",
    "research",
    "implementation",
    "tools",
    "verification",
    "testing",
    "result",
    "done",
)

STAGE_META: dict[str, dict[str, str]] = {
    "intake": {
        "title": "Получение задания",
        "short": "Задание",
        "hint": "Задача создана и передана исполнителю.",
    },
    "analysis": {
        "title": "Анализ задачи",
        "short": "Анализ",
        "hint": "Разбор требований, ограничений и ожидаемого результата.",
    },
    "planning": {
        "title": "Планирование",
        "short": "План",
        "hint": "Формирование плана и перечня действий.",
    },
    "research": {
        "title": "Исследование проекта",
        "short": "Исследование",
        "hint": "Поиск связанных модулей, интерфейсов и мест использования.",
    },
    "implementation": {
        "title": "Выполнение изменений",
        "short": "Реализация",
        "hint": "Внесение и проверка изменений в коде.",
    },
    "tools": {
        "title": "Работа с инструментами",
        "short": "Инструменты",
        "hint": "Чтение, поиск, запуск проверок и другие инструменты агента.",
    },
    "verification": {
        "title": "Проверка изменений",
        "short": "Проверка",
        "hint": "Независимое ревью и сверка результата с планом.",
    },
    "testing": {
        "title": "Тестирование",
        "short": "Тесты",
        "hint": "Запуск целевых тестов и фиксация результата.",
    },
    "result": {
        "title": "Подготовка результата",
        "short": "Результат",
        "hint": "Фиксация diff/отчёта, подготовка PR и итоговых данных.",
    },
    "done": {
        "title": "Завершение",
        "short": "Готово",
        "hint": "Задача завершена, отменена или остановлена.",
    },
}

# TaskStore / orchestrator stage names -> canonical stages.  Unknown names are
# kept as implementation evidence rather than silently dropped.
STAGE_ALIASES: dict[str, str] = {
    "created": "intake",
    "intake": "intake",
    "planned": "planning",
    "planning": "planning",
    "plan": "planning",
    "analysis": "analysis",
    "research": "research",
    "researching": "research",
    "executing": "implementation",
    "execution": "implementation",
    "execute": "implementation",
    "implementation": "implementation",
    "implement": "implementation",
    "tools": "tools",
    "tool": "tools",
    "tool_runtime": "tools",
    "reviewing": "verification",
    "review": "verification",
    "verification": "verification",
    "testing": "testing",
    "test": "testing",
    "tests": "testing",
    "result": "result",
    "patch": "result",
    "router_patch": "result",
    "patch_ready": "result",
    "done": "done",
    "completed": "done",
    "completed_ok": "done",
}

ACTIVE_STATUSES = frozenset({"planning", "executing", "reviewing"})
TERMINAL_STATUSES = frozenset({
    "reviewed", "completed", "cancelled", "plan_failed", "execution_failed",
    "review_failed", "interrupted", "quota_paused", "router_paused",
    "changes_required", "review_incomplete",
})
ERROR_STATUSES = frozenset({
    "plan_failed", "execution_failed", "review_failed",
})
PAUSED_STATUSES = frozenset({
    "interrupted", "quota_paused", "router_paused", "changes_required",
    "review_incomplete",
})
PARTIAL_STATUSES = frozenset({
    "planned", "patch_ready", "executed", "changes_required", "review_incomplete",
})

# Evidence thresholds.  These are UI heuristics, not correctness decisions:
# a long stage with a live lock and a fresh heartbeat is never called hung.
STALE_AFTER_SECONDS = 900
LONG_STAGE_AFTER_SECONDS = 900
TOOL_WAIT_AFTER_SECONDS = 120
MAX_CARD_CHARS = 3800
MAX_OVERVIEW_CHARS = 3800
MAX_FIELD_CHARS = 400
MAX_ACTIVITY_CHARS = 240
MAX_ERROR_CHARS = 500


# ---------------------------------------------------------------------------
# Time / text helpers
# ---------------------------------------------------------------------------

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_ts(value: Any, *, default: datetime | None = None) -> datetime | None:
    """Parse an ISO timestamp; naive values are treated as UTC."""
    if not isinstance(value, str) or not value.strip():
        return default
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return default
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def ts_epoch(value: Any) -> float | None:
    stamp = parse_ts(value)
    return stamp.timestamp() if stamp else None


def format_duration(seconds: float | int | None) -> str:
    """Compact duration used by the card: 04:32, 1:02:03, — for unknown."""
    if seconds is None:
        return "—"
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "—"
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_clock(value: Any, *, now: float | None = None) -> str:
    """HH:MM:SS UTC for an ISO timestamp/epoch; — when unknown."""
    if isinstance(value, bool) or value is None:
        return "—"
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%H:%M:%S")
    epoch = ts_epoch(value)
    if epoch is None:
        return "—"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%H:%M:%S")


def format_date(value: Any) -> str:
    stamp = parse_ts(value)
    if stamp is None:
        return "—"
    return stamp.strftime("%d.%m.%Y %H:%M:%S UTC")


def _relative(epoch: float | None, now: float) -> str:
    if epoch is None:
        return "нет данных"
    seconds = max(0, int(now - epoch))
    if seconds < 5:
        return "только что"
    if seconds < 60:
        return f"{seconds} с назад"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} мин назад"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ч {minutes % 60:02d} мин назад"
    return f"{days_back(seconds)} дн назад"


def days_back(seconds: int) -> int:
    return seconds // 86400


_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp_|github_pat_|gho_|ghs_|ghu_)[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{16,}\b", re.IGNORECASE),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\b\s*[:=]\s*\S+"),
)


def redact_text(value: Any, limit: int | None = None) -> str:
    """Human-safe one-line text; never include raw tool arguments or JSON blobs."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = re.sub(r"\s+", " ", text).strip()
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[скрыто]", text)
    # Control characters can break Telegram entities and make cards noisy.
    text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    if limit is not None:
        text = truncate(text, limit)
    return text


def truncate(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit <= 1:
        return "…"
    return value[: max(0, limit - 1)] + "…"


def safe_field(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    """Render an allowlisted scalar; never a raw dict/list/arguments object."""
    if value is None:
        return "Нет данных"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return redact_text(value, limit) or "Нет данных"
    return "Нет данных"


def _bar(fraction: float | None, *, width: int = 10, indeterminate: bool = False) -> str:
    if indeterminate or fraction is None:
        return "▓" * width + " Выполняется"
    fraction = max(0.0, min(1.0, fraction))
    filled = int(round(fraction * width))
    return "█" * filled + "░" * (width - filled)


def _human_count(value: int | None) -> str:
    if value is None:
        return "Нет данных"
    return f"{value:,}".replace(",", " ")


# ---------------------------------------------------------------------------
# Telemetry sources
# ---------------------------------------------------------------------------

def read_usage_ledger(state_home: Path | None = None) -> list[dict[str, Any]]:
    """Read Router usage events (provider/model/tokens per task_id).

    The ledger is written by ``llm_router.BudgetLedger`` and contains no prompt
    or tool arguments.  A missing/corrupt file yields an empty list: metrics
    must fall back to ``Нет данных`` rather than fail the dashboard.
    """
    base = (state_home or Path(
        os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
    ).expanduser()) / "ai-team" / "router-usage.json"
    try:
        raw = json.loads(base.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, RuntimeError):
        return []
    if not isinstance(raw, dict):
        return []
    events: list[dict[str, Any]] = []
    for day in raw.values():
        if not isinstance(day, dict):
            continue
        items = day.get("events")
        if isinstance(items, list):
            events.extend(item for item in items if isinstance(item, dict))
    return events


def read_tool_history(root: Path) -> list[dict[str, Any]]:
    """Read Tool Runtime history, but only entries tagged with a task id.

    The shared ``runtime/tool-history.jsonl`` is intentionally not used for
    attribution while it is untagged: assigning its calls to whichever task is
    currently open would be a fabricated metric.  Tool Runtime may add
    ``task_id``/``role`` fields without any other change.
    """
    path = Path(root) / "runtime" / "tool-history.jsonl"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-5000:]
    except OSError:
        return []
    result: list[dict[str, Any]] = []
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and isinstance(item.get("task_id"), str) and item["task_id"]:
            result.append(item)
    return result


def _usage_for_task(events: Iterable[Mapping[str, Any]], task_id: str) -> list[dict[str, Any]]:
    return [
        event for event in events
        if str(event.get("task_id") or "") == task_id
        and str(event.get("status") or "") not in {"reserved", "released"}
    ]


_COORDINATOR_ACTIVITY = {
    "task.queued": "Задача в очереди исполнителей",
    "task.dispatched": "Задача передана исполнителю",
    "task.blocked": "Задача заблокирована",
    "task.retrying": "Выполняется повторная попытка",
    "task.recovered": "Задача восстановлена после сбоя",
    "task.partially_completed": "Задача выполнена частично",
    "task.cancelled": "Задача отменена",
    "agent.started": "Агент начал работу",
    "agent.completed": "Агент завершил работу",
    "agent.failed": "Агент завершился с ошибкой",
    "agent.stopped": "Агент остановлен",
}


def _safe_event_id(event: Mapping[str, Any]) -> int:
    """Return a numeric journal id or 0 for malformed/foreign values.

    The journal is an append-only JSONL file that can be edited or produced by
    older tools; a non-integer id must not crash progress collection.
    """
    raw = event.get("id")
    if isinstance(raw, bool) or raw is None:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    return value if value > 0 else 0


def _event_data(event: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten a journal event's payload for field access (payload wins)."""
    data = dict(event)
    payload = event.get("payload")
    if isinstance(payload, dict):
        data.update(payload)
    return data


def _aggregate_usage(
    events: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Aggregate usage per role and track safe model/provider change notes."""
    agents: dict[str, dict[str, Any]] = {}
    changes: list[str] = []
    for raw in events:
        event = _event_data(raw)
        role = str(event.get("role") or "general")
        provider = str(event.get("provider") or "").strip()
        model = str(event.get("model") or "").strip()
        if not provider and not model:
            continue
        label = f"{provider}/{model}" if provider and model else (model or provider or "неизвестный маршрут")
        item = agents.setdefault(role, {
            "role": role,
            "provider": "",
            "model": "",
            "calls": 0,
            "tokens": 0,
            "cached_tokens": None,
            "first_at": None,
            "last_at": None,
            "routes": {},
            "changes": [],
        })
        route = item["routes"].setdefault(label, {
            "provider": provider, "model": model, "calls": 0, "tokens": 0,
            "cached_tokens": None,
        })
        route["calls"] += 1
        item["calls"] += 1
        tokens = event.get("tokens")
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
            route["tokens"] += tokens
            item["tokens"] += tokens
        cached = event.get("cached_tokens")
        if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
            route["cached_tokens"] = max(0, int(route["cached_tokens"] or 0) + cached)
            item["cached_tokens"] = max(0, int(item["cached_tokens"] or 0) + cached)
        at = ts_epoch(event.get("at"))
        if at is not None:
            if item["first_at"] is None or at < item["first_at"]:
                item["first_at"] = at
            if item["last_at"] is None or at > item["last_at"]:
                item["last_at"] = at
        # Latest non-empty route wins; earlier routes become change notes.
        if provider or model:
            item["provider"], item["model"] = provider, model
        seen_routes = set(item["changes"])
        for previous_label in item["routes"]:
            if previous_label != label and previous_label not in seen_routes:
                item["changes"].append(f"{previous_label} → {label}")
                seen_routes.add(previous_label)
    # Flatten per-role change notes and de-duplicate globally in order.
    for item in agents.values():
        seen: set[str] = set()
        unique: list[str] = []
        for note in item["changes"]:
            if note not in seen:
                seen.add(note)
                unique.append(note)
        item["changes"] = unique
    seen_notes: set[str] = set()
    unique_changes: list[str] = []
    for item in agents.values():
        for note in item["changes"]:
            if note not in seen_notes:
                seen_notes.add(note)
                unique_changes.append(note)
    return agents, unique_changes


def _tool_events_for_task(
    events: Iterable[Mapping[str, Any]], task_id: str,
) -> list[dict[str, Any]]:
    return [
        event for event in events
        if str(event.get("task_id") or "") == task_id
        and str(event.get("type") or "").startswith(("tool.", "tool_"))
    ]


def _role_for_tool_stage(stage: str) -> str:
    """Map orchestrator stage names to the role that ran the tool loop."""
    return {
        "plan_research": "planner",
        "execute_research": "coder",
        "planning": "planner",
        "executing": "coder",
        "review": "reviewer",
        "testing": "tester",
    }.get(stage, "general")


def _has_nested_tool_events(events: Sequence[Mapping[str, Any]]) -> bool:
    """True when the feed uses Tool Runtime's nested ``tool_calls`` entries."""
    for raw in events:
        event = _event_data(raw)
        if (str(event.get("event") or event.get("type") or "") == "tool_calls"
                and isinstance(event.get("calls"), list)):
            if any(
                isinstance(call, dict)
                and (call.get("tool") or call.get("name"))
                for call in event["calls"]
            ):
                return True
    return False


def _tool_call_rows(
    event: Mapping[str, Any],
) -> Iterable[tuple[str, bool, str, str]]:
    """Yield (tool, ok, error_kind, role) from a flat or nested event.

    Tool Runtime persists one iteration as ``{"event": "tool_calls",
    "calls": [{"tool": ..., "ok": ..., "error_kind": ..., "duration_ms": ...}]``
    tagged with ``task_id``/``stage``.  Older feeds use flat ``tool.call``/
    ``tool_result`` events.  Both shapes must count each *call* once; treating a
    nested iteration as one call would hide most of the activity.
    """
    data = _event_data(event)
    nested = data.get("calls")
    if str(data.get("event") or data.get("type") or "") == "tool_calls" and isinstance(nested, list):
        role = str(data.get("role") or data.get("agent") or "").strip()
        if not role:
            role = _role_for_tool_stage(str(data.get("stage") or ""))
        for call in nested:
            if not isinstance(call, dict):
                continue
            tool = str(call.get("tool") or call.get("name") or "").strip()
            if not tool:
                continue
            ok = call.get("ok")
            if ok is None:
                ok = call.get("status")
            ok = _ok_flag(ok)
            error_kind = str(call.get("error_kind") or call.get("error") or "")
            yield tool, bool(ok), error_kind[:200], role
        return

    tool = str(data.get("tool") or data.get("name") or "").strip()
    if not tool:
        return
    ok = data.get("ok", data.get("status", ""))
    ok = _ok_flag(ok)
    error_kind = str(data.get("error_kind") or data.get("error") or "")
    role = str(data.get("role") or data.get("agent") or "general")
    yield tool, bool(ok), error_kind[:200], role


_FALSE_OK_STRINGS = {"false", "0", "no", "error", "failed", "failure"}


def _ok_flag(value: Any) -> bool:
    """Interpret boolean/string tool results without treating "false" as success."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_OK_STRINGS
    return bool(value)


def _aggregate_tools(
    events: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], dict[str, dict[str, Any]], list[str]]:
    """Aggregate per-tool call counts and per-role totals from tool events.

    Accepted shapes: flat ``tool.call``/``tool_result`` events with ``tool``,
    ``ok``/``status``, optional ``duration_ms``, ``role``/``agent`` and
    ``task_id``; and Tool Runtime's nested ``tool_calls`` entries with a
    ``calls`` list.  Only names, counts, success flags and durations are used;
    arguments and outputs are never read.
    """
    counts: dict[str, int] = {}
    by_role: dict[str, dict[str, Any]] = {}
    changes: list[str] = []
    for raw in events:
        event = _event_data(raw)
        at = ts_epoch(event.get("at"))
        for tool, ok, error_kind, role in _tool_call_rows(event):
            counts[tool] = counts.get(tool, 0) + 1
            item = by_role.setdefault(role, {"calls": 0, "tools": {}, "first_at": None, "last_at": None})
            item["calls"] += 1
            item["tools"][tool] = item["tools"].get(tool, 0) + 1
            if at is not None:
                if item["first_at"] is None or at < item["first_at"]:
                    item["first_at"] = at
                if item["last_at"] is None or at > item["last_at"]:
                    item["last_at"] = at
            if not ok:
                label = f"{_agent_label(role)}: ошибка инструмента {tool}"
                if error_kind:
                    label += f" ({redact_text(error_kind, 120)})"
                changes.append(truncate(label, 300))
    seen: set[str] = set()
    unique: list[str] = []
    for note in changes:
        if note not in seen:
            seen.add(note)
            unique.append(note)
    return counts, by_role, unique


def _research_metrics(task: Mapping[str, Any]) -> tuple[dict[str, int], dict[str, dict[str, Any]], list[str]]:
    """Read tool evidence already persisted on the task by the orchestrator.

    ``plan_research`` / ``execution_research`` contain real call counts and tool
    names; these are not live counts for the in-flight stage, so callers label
    them as stage evidence.
    """
    counts: dict[str, int] = {}
    by_role: dict[str, dict[str, Any]] = {}
    notes: list[str] = []
    for field_name, role in (("plan_research", "planner"), ("execution_research", "coder")):
        data = task.get(field_name)
        if not isinstance(data, dict):
            continue
        calls = data.get("calls")
        if not isinstance(calls, int) or isinstance(calls, bool) or calls <= 0:
            continue
        tools = data.get("tools_used")
        tool_names = [str(tool or "").strip() for tool in tools[:50]] if isinstance(tools, list) else []
        for name in tool_names:
            if name:
                counts[name] = counts.get(name, 0) + 1
        item = by_role.setdefault(role, {"calls": 0, "tools": {}, "first_at": None, "last_at": None})
        item["calls"] += calls
        for name in tool_names:
            item["tools"][name] = item["tools"].get(name, 0) + 1
        notes.append(f"{role}: {calls} вызовов инструментов")
    return counts, by_role, notes


# ---------------------------------------------------------------------------
# Progress model
# ---------------------------------------------------------------------------

@dataclass
class StageState:
    key: str
    title: str
    status: str  # pending|active|completed|error|skipped
    started_at: float | None = None
    completed_at: float | None = None
    duration_seconds: float | None = None
    description: str = ""
    note: str = ""

    @property
    def icon(self) -> str:
        return {
            "completed": "✅",
            "active": "🟢",
            "error": "🔴",
            "skipped": "↩️",
        }.get(self.status, "⚪")


@dataclass
class AgentMetrics:
    role: str
    name: str
    model: str
    provider: str
    calls: int | None
    tokens: int | None
    cached_tokens: int | None
    tool_calls: int | None
    duration_seconds: float | None
    model_changed: bool = False
    change_note: str = ""
    note: str = ""


@dataclass
class TaskProgress:
    task: dict[str, Any]
    stages: list[StageState]
    visible_stages: tuple[str, ...]
    percent: int | None
    progress_note: str
    activity: str
    activity_at: float | None
    agents: list[AgentMetrics]
    total_seconds: float | None
    queue_seconds: float | None
    last_activity_at: float | None
    staleness: str
    staleness_detail: str
    outcome: str  # completed|partial|cancelled|paused|error|running
    result_text: str
    tests_text: str
    pr_text: str
    problems: list[str]
    checkpoint_text: str
    model_changes: list[str]
    tool_counts: dict[str, int] | None
    tool_note: str
    parent_id: str | None
    child_ids: tuple[str, ...]
    is_final: bool
    tool_errors: tuple[str, ...] = ()
    elapsed_at: float | None = None
    paused_at: float | None = None
    ignored_late_events: int = 0
    pause_events: int = 0
    resume_events: int = 0
    last_paused_at: float | None = None
    last_resumed_at: float | None = None


def _stage_description(key: str, task: Mapping[str, Any], activity: str) -> str:
    meta = STAGE_META.get(key, {})
    if key == "intake":
        return "Задание принято и сохранено в TaskStore."
    if key == "analysis":
        return "Разбор требований и ограничений."
    if key == "planning":
        return "Формирование плана выполнения."
    if key == "research":
        return "Поиск связанных модулей и мест использования."
    if key == "implementation":
        return "Внесение изменений в проект."
    if key == "tools":
        return "Вызовы инструментов агента."
    if key == "verification":
        return "Ревью и сверка результата с планом."
    if key == "testing":
        return "Запуск проверок и тестов."
    if key == "result":
        return "Фиксация результата и подготовка PR."
    if key == "done":
        return "Завершение или остановка задачи."
    return meta.get("hint", "")


def _stage_from_event(event: Mapping[str, Any]) -> str | None:
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    raw = str(payload.get("stage") or payload.get("active_stage") or event.get("stage") or "")
    if not raw:
        return None
    return STAGE_ALIASES.get(raw.strip().lower(), "implementation" if raw else None)


def _derive_stages(
    task: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    now: float,
) -> tuple[list[StageState], tuple[str, ...], str]:
    """Return ordered visible stages, their states and the current stage key."""
    status = str(task.get("status") or "")
    created_at = ts_epoch(task.get("created_at"))
    started_at = ts_epoch(task.get("started_at")) or ts_epoch(next(
        (e.get("at") for e in events if e.get("type") == "task.started"), None,
    ))
    if created_at is None:
        created_at = ts_epoch(next((e.get("at") for e in events if e.get("type") == "task.created"), None))
    updated_at = ts_epoch(task.get("updated_at")) or now

    # Event-driven transitions.  ids keep late/out-of-order journal entries safe.
    transitions: list[tuple[int, float, str, str]] = []
    for event in events:
        event_id = _safe_event_id(event)
        at = ts_epoch(event.get("at"))
        if at is None:
            continue
        kind = str(event.get("type") or "")
        if kind == "task.created":
            transitions.append((event_id, at, "intake", "started"))
        elif kind == "task.started":
            transitions.append((event_id, at, "intake", "completed"))
            stage = _stage_from_event(event)
            if stage:
                transitions.append((event_id, at, stage, "started"))
        elif kind == "task.stage_started":
            stage = _stage_from_event(event)
            if stage:
                transitions.append((event_id, at, stage, "started"))
        elif kind == "task.stage_completed":
            stage = _stage_from_event(event)
            if stage:
                transitions.append((event_id, at, stage, "completed"))
        elif kind == "task.stage_skipped":
            stage = _stage_from_event(event)
            if stage:
                transitions.append((event_id, at, stage, "skipped"))
        elif kind == "task.stage_failed":
            stage = _stage_from_event(event)
            if stage:
                transitions.append((event_id, at, stage, "error"))
        elif kind == "task.failed":
            transitions.append((event_id, at, "done", "error"))
        elif kind == "task.completed":
            transitions.append((event_id, at, "done", "completed"))

    # Deterministic order: journal id, then time.
    transitions.sort(key=lambda item: (item[0], item[1]))

    states: dict[str, StageState] = {
        key: StageState(key=key, title=STAGE_META[key]["title"], status="pending",
                        description=_stage_description(key, task, ""))
        for key in STAGE_ORDER
    }
    current: str | None = None
    open_started: dict[str, float] = {}

    def open_stage(key: str, at: float) -> None:
        state = states[key]
        if state.status == "completed":
            # A stage was re-opened; keep its high-water progress elsewhere and
            # mark the new attempt explicitly.
            state.note = "этап повторно запущен"
            state.started_at = at
            state.completed_at = None
            state.duration_seconds = None
            state.status = "active"
        elif state.status in {"pending", "skipped"}:
            state.status = "active"
            state.started_at = at
            state.completed_at = None
            state.duration_seconds = None
        else:
            state.started_at = at
            state.completed_at = None
            state.duration_seconds = None
            state.status = "active"
        open_started[key] = at

    def close_stage(key: str, at: float, *, status: str = "completed") -> None:
        state = states[key]
        start = open_started.get(key) or state.started_at
        if start is None:
            start = at
        state.status = status
        state.started_at = start
        state.completed_at = at
        state.duration_seconds = max(0.0, at - start)
        open_started.pop(key, None)
        states[key] = state

    for _, at, key, action in transitions:
        if action == "started":
            current = key
            open_stage(key, at)
        elif action == "completed":
            # Planning contains analysis; close both when planning completes.
            close_stage(key, at)
            if key == "planning":
                close_stage("analysis", at)
            if key == "implementation" and states["tools"].status == "active":
                close_stage("tools", at)
            if key == "verification" and states["testing"].status == "active":
                close_stage("testing", at)
            if key == "done" and states["result"].status == "active":
                close_stage("result", at)
        elif action == "skipped":
            if states[key].status in {"pending", "active"}:
                states[key].status = "skipped"
                states[key].note = "этап пропущен"
        elif action == "error":
            if states[key].status in {"pending", "active"}:
                states[key].status = "error"
                states[key].note = "ошибка этапа"
                open_started.pop(key, None)

    # Fallback/status evidence for records without a complete journal (old tasks,
    # external writers, or events compacted away).
    if not any(state.status != "pending" for state in states.values()):
        if status in ACTIVE_STATUSES or status == "created":
            alias = STAGE_ALIASES.get(str(task.get("active_stage") or status).lower())
            if alias:
                states[alias].status = "active"
                states[alias].started_at = started_at or created_at or updated_at
                current = alias
        if status in {"planned", "executed", "reviewed"}:
            for key in ("intake", "analysis", "planning"):
                if states[key].status == "pending":
                    states[key].status = "completed"
                    states[key].started_at = created_at
                    states[key].completed_at = updated_at
                    states[key].duration_seconds = max(0.0, (updated_at or now) - (created_at or now))
        if status == "executed" and states["implementation"].status == "pending":
            states["implementation"].status = "completed"
            states["implementation"].started_at = created_at
            states["implementation"].completed_at = updated_at
        if status == "reviewed":
            for key in ("intake", "analysis", "planning", "implementation", "verification"):
                if states[key].status == "pending":
                    states[key].status = "completed"
                    states[key].started_at = created_at
                    states[key].completed_at = updated_at
                    states[key].duration_seconds = max(0.0, (updated_at or now) - (created_at or now))
        if status == "completed":
            for key in STAGE_ORDER:
                if states[key].status == "pending":
                    states[key].status = "completed"
                    states[key].started_at = created_at
                    states[key].completed_at = updated_at
                    states[key].duration_seconds = max(0.0, (updated_at or now) - (created_at or now))

    # Research / tools evidence from persisted orchestrator fields.
    plan_research = task.get("plan_research") if isinstance(task.get("plan_research"), dict) else {}
    execution_research = task.get("execution_research") if isinstance(task.get("execution_research"), dict) else {}
    research_calls = 0
    for data in (plan_research, execution_research):
        calls = data.get("calls")
        if isinstance(calls, int) and not isinstance(calls, bool) and calls > 0:
            research_calls += calls
    if research_calls and states["research"].status == "pending":
        window_start = started_at or created_at or updated_at
        window_end = updated_at
        if status in {
            "planning", "planned", "executing", "executed", "reviewing",
            "reviewed", "completed", "patch_ready", "interrupted",
            "quota_paused", "router_paused", "changes_required", "review_incomplete",
        }:
            # Planning research ends with the plan; execution research ends with
            # execution.  Without per-stage timestamps use the available phase.
            if plan_research and isinstance(plan_research.get("calls"), int) and plan_research["calls"] > 0:
                planning_end = next((
                    ts_epoch(e.get("at")) for e in events
                    if e.get("type") == "task.stage_completed"
                    and _stage_from_event(e) == "planning"
                ), None)
                if planning_end is not None:
                    window_end = min(updated_at, planning_end)
            states["research"].status = "completed"
            states["research"].started_at = window_start
            states["research"].completed_at = window_end
            states["research"].duration_seconds = max(0.0, window_end - window_start)
    tool_evidence = research_calls > 0 or any(
        str(e.get("type") or "").startswith(("tool.", "tool_")) for e in events
    )
    if tool_evidence and states["tools"].status == "pending":
        if any(str(e.get("type") or "").startswith(("tool.", "tool_")) for e in events):
            tool_times = [ts_epoch(e.get("at")) for e in events
                          if str(e.get("type") or "").startswith(("tool.", "tool_"))]
            tool_times = [value for value in tool_times if value is not None]
            if tool_times:
                states["tools"].status = "completed"
                states["tools"].started_at = min(tool_times)
                states["tools"].completed_at = max(tool_times)
                states["tools"].duration_seconds = max(0.0, max(tool_times) - min(tool_times))
        else:
            states["tools"].status = "completed"
            states["tools"].started_at = started_at or created_at
            states["tools"].completed_at = updated_at
            states["tools"].duration_seconds = max(0.0, updated_at - (started_at or created_at or updated_at))

    # Tester evidence implies a testing sub-stage of verification.
    tester_fields = any(task.get(key) is not None for key in (
        "tester_status", "tester_report", "tester_checks", "tester_findings",
        "tester_iterations", "tester_files",
    ))
    if tester_fields and states["testing"].status == "pending":
        states["testing"].status = "completed"
        states["testing"].started_at = states["verification"].started_at or started_at or created_at
        states["testing"].completed_at = states["verification"].completed_at or updated_at
        states["testing"].duration_seconds = max(
            0.0, (states["testing"].completed_at or now) - (states["testing"].started_at or now)
        )

    # Result evidence.
    result_evidence = any(task.get(key) not in (None, "", [], {}) for key in (
        "router_patch", "router_patch_paths", "pull_request", "pr_url", "pr_number",
        "execution_report", "review_report",
    ))
    if result_evidence and states["result"].status == "pending":
        states["result"].status = "completed"
        states["result"].started_at = started_at or created_at
        states["result"].completed_at = updated_at
        states["result"].duration_seconds = max(0.0, updated_at - (started_at or created_at or updated_at))
    if status == "patch_ready" and states["result"].status == "pending":
        states["result"].status = "active"
        states["result"].started_at = updated_at
    if status == "executed" and states["result"].status == "pending":
        states["result"].status = "completed"
        states["result"].started_at = started_at or created_at
        states["result"].completed_at = updated_at
        states["result"].duration_seconds = max(0.0, updated_at - (started_at or created_at or updated_at))

    # Terminal statuses.  Manual-pipeline "reviewed" is terminal even without
    # auto_pipeline_complete; otherwise the UI shows a final card at 86%/6 of 7.
    if status in {"completed", "reviewed"}:
        for key in STAGE_ORDER:
            if states[key].status in {"pending", "skipped"}:
                states[key].status = "completed"
                states[key].started_at = states[key].started_at or created_at or updated_at
                states[key].completed_at = states[key].completed_at or updated_at
                states[key].duration_seconds = max(
                    0.0, (states[key].completed_at or now) - (states[key].started_at or now)
                )
        states["done"].status = "completed"
        current = "done"
    elif status in ERROR_STATUSES:
        # The failing stage is marked by task.stage_failed when available; if the
        # journal only carries task.failed, mark the last active stage as error.
        failing = next((key for key, state in states.items() if state.status == "error"), None)
        if failing is None:
            failing = next((key for key in reversed(STAGE_ORDER) if states[key].status == "active"), None)
        if failing is not None:
            states[failing].status = "error"
            states[failing].note = "ошибка этапа"
        if states["done"].status == "pending":
            states["done"].status = "error"
            states["done"].note = "задача завершилась ошибкой"
        current = failing or "done"
    elif status in PAUSED_STATUSES or task.get("pause_requested") is True:
        if states["done"].status == "pending":
            states["done"].status = "skipped"
            states["done"].note = "остановлено до завершения"
        for key, state in states.items():
            if state.status == "active":
                state.note = "приостановлено/ожидает контрольной точки"
        current = next((key for key in reversed(STAGE_ORDER) if states[key].status == "active"), current)
    elif status == "cancelled":
        for key in STAGE_ORDER:
            if states[key].status == "active":
                states[key].status = "skipped"
                states[key].note = "отменено"
        states["done"].status = "completed"
        states["done"].note = "задача отменена"
        current = "done"
    elif status in ACTIVE_STATUSES:
        if current is None:
            alias = STAGE_ALIASES.get(str(task.get("active_stage") or status).lower())
            if alias:
                current = alias
                if states[alias].status == "pending":
                    states[alias].status = "active"
                    states[alias].started_at = started_at or created_at or updated_at

    # Visible stages: evidence only.  intake is always shown; done only when the
    # task has a terminal state (or is paused/errored, where completion matters).
    visible: list[str] = ["intake"]
    for key in STAGE_ORDER[1:]:
        state = states[key]
        if key == "done":
            if status in TERMINAL_STATUSES or status in ACTIVE_STATUSES and False:
                visible.append(key)
            continue
        if state.status != "pending" or key in {"analysis", "planning"}:
            if state.status != "pending":
                visible.append(key)
        elif key in {"research", "tools", "testing"} and (
            research_calls or tool_evidence or tester_fields
        ):
            visible.append(key)
        elif key == "result" and result_evidence:
            visible.append(key)
        elif key == "implementation" and status in ACTIVE_STATUSES | PARTIAL_STATUSES | TERMINAL_STATUSES | {"planned"}:
            visible.append(key)
        elif key == "verification" and status in ACTIVE_STATUSES | PARTIAL_STATUSES | TERMINAL_STATUSES:
            visible.append(key)
    # Never show a pending stage before its predecessor in the canonical order.
    seen_active = False
    ordered_visible: list[str] = []
    for key in ["intake"] + [k for k in STAGE_ORDER if k != "intake"]:
        if key not in visible:
            continue
        if states[key].status == "pending" and seen_active and key not in {"result", "done"}:
            # Do not present unrelated pending stages as part of this task.
            continue
        ordered_visible.append(key)
        if states[key].status != "pending":
            seen_active = True
    if (
        status == "planned"
        and "implementation" in visible
        and "implementation" not in ordered_visible
    ):
        # A planned task is waiting for execution: show the next stage instead
        # of hiding it behind the completed planning stages.
        ordered_visible.append("implementation")
    if not ordered_visible:
        ordered_visible = ["intake"]
    visible_tuple = tuple(ordered_visible)

    # Current stage: prefer the task's active_stage, then the last open stage.
    if current is None or states.get(current).status == "pending":
        alias = STAGE_ALIASES.get(str(task.get("active_stage") or status).lower())
        if alias and states.get(alias) and states[alias].status != "pending":
            current = alias
    if current is None:
        current = next((key for key in reversed(STAGE_ORDER) if states[key].status == "active"), None)
    if current is None and str(task.get("status") or "") not in TERMINAL_STATUSES:
        # For a non-terminal task with no active stage (e.g. planned), point at
        # the next pending visible stage instead of falling back to "intake".
        current = next(
            (key for key in visible_tuple if states[key].status == "pending"),
            None,
        )
    if current is None:
        current = next(
            (key for key in reversed(visible_tuple) if states[key].status == "completed"),
            None,
        )
    if current is None:
        current = "intake"
    return [states[key] for key in visible_tuple], visible_tuple, current


def _compute_progress(
    stages: Sequence[StageState],
    status: str,
    *,
    previous_high_water: int | None = None,
) -> tuple[int | None, str, bool]:
    """Stage-weighted progress; time is never used as a progress signal."""
    if not stages:
        return None, "Нет данных о этапах", False
    total = len(stages)
    completed = sum(1 for stage in stages if stage.status == "completed")
    active = sum(1 for stage in stages if stage.status == "active")
    errors = sum(1 for stage in stages if stage.status == "error")
    if total and completed == total:
        if status in {"completed", "reviewed", "cancelled"} or status in ERROR_STATUSES:
            return 100, "Все этапы завершены", False
        # Non-terminal tasks must never report a fabricated 100% completion.
        return min(99, int(round(completed / total * 100))), (
            "Этапы ожидают продолжения: задача ещё не завершена"
        ), False
    if status == "created" and not any(stage.status != "pending" for stage in stages):
        return 0, "Задание создано, исполнитель ещё не запущен", False
    if active == 0 and completed == 0:
        if status in ERROR_STATUSES:
            return 0, "Ошибка до начала этапов", False
        return None, "Прогресс не определён: нет завершённых этапов", True
    if active and completed == 0 and status in ACTIVE_STATUSES:
        # A running first stage is real work, but its internal completion is
        # unknown, so report zero completed stages rather than a fake percentage.
        return 0, "Этап в работе: завершённых этапов пока нет", False
    percent = int(round(completed / total * 100))
    note = f"Этапы завершены: {completed}/{total}"
    if active:
        note += " · текущий этап ещё не завершён"
    if errors:
        note += " · есть ошибка этапа"
    reopened = any("повторно запущен" in (stage.note or "") for stage in stages)
    if reopened:
        note += " · прогресс не уменьшается при повторном запуске этапа"
    if previous_high_water is not None and percent < previous_high_water:
        return previous_high_water, f"{note} · сохранён предыдущий итог {previous_high_water}%", True
    return percent, note, False


def _agent_label(role: str) -> str:
    return {
        "general": "General",
        "planner": "Planner",
        "coder": "Coder",
        "reviewer": "Reviewer",
        "tester": "Tester",
    }.get(role, role.title())


def _build_agents(
    usage_agents: Mapping[str, Mapping[str, Any]],
    tool_agents: Mapping[str, Mapping[str, Any]],
    task: Mapping[str, Any],
    *,
    now: float,
    started_at: float | None,
) -> list[AgentMetrics]:
    roles: list[str] = []
    for role in (*usage_agents, *tool_agents):
        if role not in roles:
            roles.append(role)
    for role in ("planner", "coder", "reviewer", "tester", "general"):
        if role not in roles:
            # Include roles that only appear as persisted stage evidence.
            if role == "planner" and task.get("plan_research"):
                roles.append(role)
            elif role == "coder" and (task.get("execution_research") or task.get("execution_report")):
                roles.append(role)
            elif role == "reviewer" and task.get("review_report"):
                roles.append(role)
            elif role == "tester" and any(
                task.get(key) is not None for key in (
                    "tester_status", "tester_report", "tester_checks", "tester_findings",
                )
            ):
                roles.append(role)
    agents: list[AgentMetrics] = []
    for role in roles:
        usage = usage_agents.get(role) or {}
        tools = tool_agents.get(role) or {}
        provider = str(usage.get("provider") or "")
        model = str(usage.get("model") or "")
        calls = usage.get("calls")
        tokens = usage.get("tokens")
        cached = usage.get("cached_tokens")
        tool_calls = tools.get("calls")
        has_evidence = bool(usage) or bool(tools)
        if has_evidence:
            first = usage.get("first_at") or tools.get("first_at") or started_at
            last = usage.get("last_at") or tools.get("last_at") or now
            duration = max(0.0, float(last) - float(first)) if first and last else None
        else:
            duration = None
        change_note = ""
        if usage.get("changes"):
            change_note = "Смена маршрута: " + "; ".join(str(x) for x in usage["changes"][:3])
        agents.append(AgentMetrics(
            role=role,
            name=_agent_label(role),
            model=f"{provider}/{model}" if provider and model else "Нет данных",
            provider=provider or "Нет данных",
            calls=None if calls is None else int(calls),
            tokens=None if tokens is None else int(tokens),
            cached_tokens=None if cached is None else int(cached),
            tool_calls=None if tool_calls is None else int(tool_calls),
            duration_seconds=duration,
            model_changed=bool(usage.get("changes")),
            change_note=change_note,
        ))
    return agents


def _staleness(
    task: Mapping[str, Any],
    *,
    now: float,
    runtime: Mapping[str, Any] | None,
    lock_held: bool | None,
    last_event_at: float | None,
) -> tuple[str, str]:
    status = str(task.get("status") or "")
    updated = ts_epoch(task.get("updated_at")) or now
    age = max(0.0, now - updated)
    if status in PAUSED_STATUSES or task.get("pause_requested") is True:
        return "paused", "Задача приостановлена или ожидает контрольной точки."
    if status in ERROR_STATUSES:
        return "error", "Этап завершился ошибкой; проверь причину и checkpoint."
    if status == "cancelled":
        return "cancelled", "Задача отменена."
    waiting = str(task.get("waiting_for") or "")
    runtime_state = str((runtime or {}).get("state") or "")
    if waiting or runtime_state in {"waiting", "blocked", "waiting_for_agent"}:
        return "waiting_agent", "Ожидание другого агента/задачи; активный процесс ещё работает."
    if runtime:
        runtime_state = str(runtime.get("state") or "")
        if runtime_state in {"stopped", "dead"}:
            return "recovering", "Диспетчер не запущен; задача ждёт восстановления."
    if lock_held is False:
        if age > STALE_AFTER_SECONDS:
            return "recovering", (
                "Активная задача без lock: владелец процесса, вероятно, не работает. "
                "Ожидает восстановления, а не автоматически зависнет."
            )
        return "working", "Активность есть; lock пока не удерживается."
    if lock_held is None:
        return "unknown", "Состояние lock/процесса неизвестно; проверь heartbeat."
    if age > LONG_STAGE_AFTER_SECONDS:
        # A live lock plus a long stage is a warning, not proof of a hang.
        return "slow", (
            f"Долгий этап ({format_duration(age)} без обновления). "
            "Lock удерживается; это может быть медленная работа или ожидание инструмента."
        )
    if last_event_at is not None and now - last_event_at > TOOL_WAIT_AFTER_SECONDS:
        return "waiting_tool", (
            "Нет новых событий дольше 2 минут, но lock удерживается. "
            "Вероятно ожидание инструмента; не считать зависшим."
        )
    return "working", "Агент работает; свежие события/lock подтверждают активность."


def _last_event_time(
    events: Sequence[Mapping[str, Any]],
    event_types: set[str],
) -> float | None:
    latest: float | None = None
    for raw in events:
        event = _event_data(raw)
        if str(event.get("type") or event.get("event") or "") not in event_types:
            continue
        at = ts_epoch(event.get("at"))
        if at is not None and (latest is None or at > latest):
            latest = at
    return latest


TERMINAL_STATUSES = frozenset(
    {"completed", "reviewed", "cancelled", *ERROR_STATUSES, *PAUSED_STATUSES}
)


def _terminal_event_types(status: str) -> frozenset[str]:
    """Terminal event types that match the task's current status.

    Using the status-specific set prevents a late duplicate of a different
    terminal event (e.g. a stale pause after completion) from becoming the new
    terminal boundary.
    """
    if status in PAUSED_STATUSES:
        return frozenset({"task.paused", "task.pause_requested"})
    if status in ERROR_STATUSES:
        return frozenset({"task.failed"})
    if status in {"completed", "reviewed"}:
        return frozenset({"task.completed"})
    if status == "cancelled":
        return frozenset({"task.completed", "task.failed"})
    return frozenset()


def _elapsed_end(
    now: float,
    last_activity_at: float,
    task: Mapping[str, Any],
    runtime: Mapping[str, Any] | None,
    lock_held: bool | None,
    *,
    freeze_at: float | None = None,
) -> float:
    """Wall-clock point used for elapsed and active-stage calculations.

    Paused/terminal tasks and a task whose runtime is stopped/dead (or whose
    lock disappeared longer than the stale threshold) must not accumulate time
    while nothing is running.  Unknown lock state does not freeze: the process
    may still be alive, and elapsed wall-clock is a fact, not a progress claim.
    """
    status = str(task.get("status") or "")
    if status in PAUSED_STATUSES or task.get("pause_requested") is True:
        return freeze_at or last_activity_at
    if status in TERMINAL_STATUSES:
        return freeze_at or last_activity_at
    if status in ERROR_STATUSES or status == "cancelled":
        return last_activity_at
    if runtime and str(runtime.get("state") or "") in {"stopped", "dead"}:
        return last_activity_at
    updated = ts_epoch(task.get("updated_at")) or now
    if lock_held is False and max(0.0, now - updated) > STALE_AFTER_SECONDS:
        return last_activity_at
    return now


def collect_task_progress(
    task: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    usage_events: Sequence[Mapping[str, Any]] = (),
    tool_events: Sequence[Mapping[str, Any]] = (),
    now: float | None = None,
    runtime: Mapping[str, Any] | None = None,
    lock_held: bool | None = None,
    previous_high_water: int | None = None,
) -> TaskProgress:
    """Build the full progress model for one task from real records."""
    now = time.time() if now is None else float(now)
    task_id = str(task.get("id") or "")
    task_events = [event for event in events if str(event.get("task_id") or "") == task_id]
    task_events.sort(key=lambda event: (_safe_event_id(event), str(event.get("at") or "")))
    usage_events = [event for event in usage_events if str(event.get("task_id") or "") == task_id]
    tool_events = [event for event in tool_events if str(event.get("task_id") or "") == task_id]
    created_at = ts_epoch(task.get("created_at"))
    started_at = ts_epoch(task.get("started_at"))
    if started_at is None:
        started_at = next((ts_epoch(e.get("at")) for e in task_events if e.get("type") == "task.started"), None)
    if started_at is None:
        started_at = created_at
    updated_at = ts_epoch(task.get("updated_at")) or now
    last_activity_at = max(
        [value for value in (
            started_at,
            updated_at,
            *(ts_epoch(e.get("at")) for e in task_events[-20:]),
        ) if value is not None],
        default=now,
    )

    task_status = str(task.get("status") or "")
    terminal_types = _terminal_event_types(task_status)
    terminal_at = _last_event_time(task_events, terminal_types) if terminal_types else None
    if task_status in TERMINAL_STATUSES and terminal_at is not None:
        # A late/duplicate stage transition after the terminal event must not
        # reopen a completed stage or extend the task's activity/time.
        display_events = [
            event for event in task_events
            if (ts_epoch(event.get("at")) or 0) <= terminal_at
        ]
        late_events = [
            event for event in task_events
            if (ts_epoch(event.get("at")) or 0) > terminal_at
        ]
        last_activity_at = max(
            [value for value in (
                started_at,
                terminal_at,
                *(ts_epoch(e.get("at")) for e in display_events[-20:]),
            ) if value is not None],
            default=terminal_at,
        )
    else:
        display_events = task_events
        late_events = []

    pause_events = [
        event for event in display_events
        if str(event.get("type")) in {"task.paused", "task.pause_requested"}
    ]
    resume_events = [
        event for event in display_events if str(event.get("type")) == "task.resumed"
    ]
    last_paused_at = _last_event_time(
        display_events, {"task.paused", "task.pause_requested"}
    )
    last_resumed_at = _last_event_time(display_events, {"task.resumed"})

    stages, visible, current = _derive_stages(task, display_events, now=now)
    status = task_status
    active_stage = str(task.get("active_stage") or "")
    if (
        status in ACTIVE_STATUSES
        and active_stage not in STAGE_META
        and not any(stage.status != "pending" for stage in stages)
    ):
        # Нет ни одного распознанного этапа и неизвестный текущий этап:
        # не выдумываем процент, показываем неопределённый индикатор.
        percent, progress_note, reopened = None, "Выполняется: текущий этап не распознан, прогресс не оценён", False
    else:
        percent, progress_note, reopened = _compute_progress(
            stages, status, previous_high_water=previous_high_water,
        )

    usage_agents, changes = _aggregate_usage(_usage_for_task(usage_events, task_id))
    flat_counts, flat_agents, flat_errors = _aggregate_tools(tool_events)
    research_counts, research_agents, _research_notes = _research_metrics(task)
    # Tool Runtime persists one event per model iteration with a nested
    # ``calls`` list.  Such entries are the live call ledger; the persisted
    # plan/execution research summary describes the same preflight calls, so it
    # must not be added on top (that would double-count).  Flat journal events
    # without nested entries keep the old combine-with-research behaviour.
    if _has_nested_tool_events(tool_events):
        tool_counts = flat_counts
        tool_agents = flat_agents
        tool_errors = tuple(flat_errors[:8])
        tool_counts_value = tool_counts or None
        tool_note = "по истории инструментов" if tool_counts else "Нет данных"
    else:
        tool_counts = dict(flat_counts)
        tool_agents = dict(flat_agents)
        for name, count in research_counts.items():
            tool_counts[name] = tool_counts.get(name, 0) + count
        for role, item in research_agents.items():
            merged = dict(tool_agents.get(role, {"calls": 0, "tools": {}, "first_at": None, "last_at": None}))
            merged["calls"] = int(merged.get("calls") or 0) + int(item.get("calls") or 0)
            merged["tools"] = {**merged.get("tools", {}), **item.get("tools", {})}
            tool_agents[role] = merged
        tool_errors = tuple(flat_errors[:8])
        tool_counts_value = tool_counts or None
        tool_note = (
            "по событиям инструментов"
            if flat_counts
            else ("по сохранённым данным этапов" if research_counts else "Нет данных")
        )

    agents = _build_agents(
        usage_agents, tool_agents, task, now=now, started_at=started_at,
    )

    # Activity: safe, allowlisted descriptions from the newest relevant events.
    activity = ""
    activity_at: float | None = None
    for event in reversed(display_events[-40:]):
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        kind = str(event.get("type") or "")
        if kind.startswith("tool."):
            tool = redact_text(payload.get("tool") or payload.get("name") or "инструмент", 80)
            activity = f"Выполняю инструмент: {tool}"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.stage_started":
            stage = str(payload.get("stage") or "этап")
            activity = f"Запущен этап: {stage}"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.stage_completed":
            stage = str(payload.get("stage") or "этап")
            activity = f"Этап завершён: {stage}"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.stage_failed":
            stage = str(payload.get("stage") or "этап")
            activity = f"Ошибка на этапе: {stage}"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.failed":
            activity = "Задача завершилась ошибкой"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.completed":
            activity = "Задача завершена"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.paused":
            activity = "Задача приостановлена"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind == "task.resumed":
            activity = "Задача возобновлена"
            activity_at = ts_epoch(event.get("at"))
            break
        if kind in _COORDINATOR_ACTIVITY:
            activity = _COORDINATOR_ACTIVITY[kind]
            activity_at = ts_epoch(event.get("at"))
            break
    if not activity:
        active_stage = str(task.get("active_stage") or task.get("status") or "")
        activity = f"Работаю: {active_stage}" if active_stage else "Ожидаю событий выполнения"
        activity_at = updated_at
    activity = truncate(redact_text(activity, MAX_ACTIVITY_CHARS), MAX_ACTIVITY_CHARS)

    freeze_at = last_activity_at
    paused_at: float | None = None
    status_for_time = str(task.get("status") or "")
    if status_for_time in PAUSED_STATUSES or task.get("pause_requested") is True:
        paused_event = _last_event_time(task_events, {"task.paused", "task.pause_requested"})
        if paused_event is not None:
            freeze_at = paused_event
            paused_at = paused_event
        else:
            paused_at = freeze_at
    elapsed_end = _elapsed_end(
        now, last_activity_at, task, runtime, lock_held, freeze_at=freeze_at,
    )
    total_seconds = max(0.0, elapsed_end - (started_at or elapsed_end))
    queue_seconds: float | None
    created_epoch = created_at if created_at is not None else started_at
    if created_epoch is not None and started_at is not None and started_at > created_epoch:
        queue_seconds = max(0.0, started_at - created_epoch)
    else:
        queue_seconds = 0.0

    # Outcome / final card data.
    status = str(task.get("status") or "")
    if status in {"completed", "reviewed"} and task.get("auto_pipeline_complete") is True:
        outcome = "completed"
    elif status in {"completed", "reviewed"}:
        outcome = "completed"
    elif status == "cancelled":
        outcome = "cancelled"
    elif status in ERROR_STATUSES:
        outcome = "error"
    elif status in PAUSED_STATUSES or task.get("pause_requested") is True:
        outcome = "paused"
    elif status in PARTIAL_STATUSES or status in ACTIVE_STATUSES:
        outcome = "partial" if status in PARTIAL_STATUSES else "running"
    else:
        outcome = "partial"

    result_text = ""
    for key in ("execution_report", "review_report", "plan"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            result_text = value.strip()
            break
    if not result_text and status in {"completed", "reviewed"}:
        result_text = "Итоговый отчёт не найден в TaskStore."
    result_text = truncate(redact_text(result_text, 1200), 1200)

    tests_text = _format_tests(task)
    pr_text = _format_pr(task)
    problems = _format_problems(task, outcome)
    checkpoint_text = _format_checkpoint(task, outcome)

    staleness, staleness_detail = _staleness(
        task,
        now=now, runtime=runtime, lock_held=lock_held, last_event_at=last_activity_at,
    )

    return TaskProgress(
        task=dict(task),
        stages=stages,
        visible_stages=visible,
        percent=percent,
        progress_note=progress_note,
        activity=activity,
        activity_at=activity_at,
        agents=agents,
        total_seconds=total_seconds,
        queue_seconds=queue_seconds,
        last_activity_at=last_activity_at,
        staleness=staleness,
        staleness_detail=staleness_detail,
        outcome=outcome,
        result_text=result_text,
        tests_text=tests_text,
        pr_text=pr_text,
        problems=problems,
        checkpoint_text=checkpoint_text,
        model_changes=changes,
        tool_counts=tool_counts_value,
        tool_note=tool_note,
        tool_errors=tool_errors,
        parent_id=_parent_id(task),
        child_ids=tuple(str(x) for x in (task.get("child_task_ids") or task.get("subtask_ids") or ()) if str(x)),
        is_final=outcome in {"completed", "cancelled", "error", "paused"},
        elapsed_at=elapsed_end,
        paused_at=paused_at,
        ignored_late_events=len(late_events),
        pause_events=len(pause_events),
        resume_events=len(resume_events),
        last_paused_at=last_paused_at,
        last_resumed_at=last_resumed_at,
    )


def _parent_id(task: Mapping[str, Any]) -> str | None:
    for key in (
        "parent_task_id", "parent_id", "parentTaskId",
        "coordinator_parent_plan",
    ):
        value = task.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _format_tests(task: Mapping[str, Any]) -> str:
    status = task.get("tester_status")
    if status is None and not any(
        task.get(key) is not None for key in (
            "tester_checks", "tester_findings", "tester_iterations", "tester_report",
        )
    ):
        return "Нет данных"
    checks = task.get("tester_checks")
    passed = failed = skipped = 0
    if isinstance(checks, list):
        for check in checks[:50]:
            if not isinstance(check, dict):
                continue
            result = str(check.get("result") or check.get("status") or "").lower()
            if result in {"pass", "passed", "ok", "success"}:
                passed += 1
            elif result in {"fail", "failed", "error"}:
                failed += 1
            else:
                skipped += 1
    parts = [f"Статус тестирования: {str(status or 'не завершено')}"]
    if checks is not None:
        parts.append(f"Проверки: {passed} pass, {failed} fail, {skipped} skip")
    iterations = task.get("tester_iterations")
    if isinstance(iterations, int) and not isinstance(iterations, bool):
        parts.append(f"Итераций: {iterations}")
    findings = task.get("tester_findings")
    if isinstance(findings, list) and findings:
        parts.append(f"Найдено замечаний: {len(findings)}")
    return "; ".join(parts)


def _format_pr(task: Mapping[str, Any]) -> str:
    pr_url = task.get("pr_url") or task.get("pull_request_url") or task.get("pull_request")
    pr_number = task.get("pr_number") or task.get("pull_request_number")
    branch = task.get("branch") or task.get("head_branch")
    if pr_url:
        return redact_text(pr_url, 240)
    if pr_number:
        return f"#{pr_number}" + (f" ({redact_text(branch, 120)})" if branch else "")
    if task.get("router_patch") or task.get("router_patch_paths"):
        return "Diff подготовлен; PR ещё не создан."
    return "Нет данных (PR не создавался)"


def _format_problems(task: Mapping[str, Any], outcome: str) -> list[str]:
    problems: list[str] = []
    status = str(task.get("status") or "")
    error = task.get("error")
    if isinstance(error, str) and error.strip():
        problems.append(truncate(redact_text(error, MAX_ERROR_CHARS), MAX_ERROR_CHARS))
    unexpected = task.get("unexpected_paths")
    if isinstance(unexpected, list) and unexpected:
        problems.append("Неожиданные пути: " + ", ".join(str(p) for p in unexpected[:10]))
    findings = task.get("tester_findings")
    if isinstance(findings, list) and findings:
        problems.append(f"Замечания тестирования: {len(findings)}")
    review = task.get("review_report")
    if isinstance(review, str) and re.search(r"\b(FAIL|Finding|findings)\b", review, re.IGNORECASE):
        problems.append("В отчёте ревью есть замечания/ошибки.")
    if outcome == "paused":
        reason = _STATUS_LABELS.get(status, ("", "Приостановлена"))[1]
        problems.append(f"Причина: {reason}; продолжение требует контрольной точки.")
    if outcome == "cancelled":
        problems.append("Задача отменена владельцем; файлы не откатывались.")
    if not problems:
        problems.append("Не обнаружено.")
    return problems


def _format_checkpoint(task: Mapping[str, Any], outcome: str) -> str:
    revision = task.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool) and revision > 0:
        if outcome in {"error", "paused", "cancelled"}:
            return f"Checkpoint: сохранён (rev {revision}, {format_date(task.get('updated_at'))})."
        return f"Checkpoint: актуальный (rev {revision}, {format_date(task.get('updated_at'))})."
    return "Checkpoint: нет данных (задача только создана)."


def _parent_id_or_none(task: Mapping[str, Any]) -> str | None:
    return _parent_id(task)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "created": ("🟡", "Создана"),
    "planning": ("🟢", "Выполняется: планирование"),
    "executing": ("🟢", "Выполняется: реализация"),
    "reviewing": ("🟢", "Выполняется: проверка"),
    "planned": ("🔵", "План готов — нужен запуск"),
    "patch_ready": ("🔵", "Diff готов — нужен запуск/применение"),
    "executed": ("🔵", "Исполнение завершено — ревью"),
    "reviewed": ("🔵", "Ревью завершено — готово к итогу"),
    "changes_required": ("🟠", "Требуется действие"),
    "review_incomplete": ("🟠", "Ревью не завершено"),
    "interrupted": ("🟠", "Приостановлена"),
    "quota_paused": ("🟠", "Пауза квоты"),
    "router_paused": ("🟠", "Пауза маршрутизатора"),
    "plan_failed": ("🔴", "Ошибка планирования"),
    "execution_failed": ("🔴", "Ошибка исполнения"),
    "review_failed": ("🔴", "Ошибка ревью"),
    "cancelled": ("⚫", "Отменена"),
    "completed": ("✅", "Завершена"),
}


def _status_parts(task: Mapping[str, Any], progress: TaskProgress) -> tuple[str, str]:
    status = str(task.get("status") or "")
    icon, label = _STATUS_LABELS.get(status, ("❓", f"Статус: {status or 'unknown'}"))
    if progress.outcome == "running" and status in ACTIVE_STATUSES:
        return "🟢", "Выполняется"
    if progress.outcome == "paused":
        return "🟠", "Приостановлена"
    if progress.outcome == "error":
        return "🔴", "Ошибка"
    if progress.outcome == "cancelled":
        return "⚫", "Отменена"
    if progress.outcome == "completed":
        return "✅", "Завершена"
    if progress.outcome == "partial":
        return icon, label
    return icon, label


def _role_for_stage(stage: str) -> str:
    return {
        "intake": "general",
        "analysis": "planner",
        "planning": "planner",
        "research": "planner",
        "implementation": "coder",
        "tools": "coder",
        "verification": "reviewer",
        "testing": "tester",
        "result": "coder",
        "done": "general",
    }.get(stage, "general")


def _agent_for_stage(progress: TaskProgress, stage: str) -> AgentMetrics | None:
    preferred = _role_for_stage(stage)
    for agent in progress.agents:
        if agent.role == preferred:
            return agent
    if progress.agents:
        return progress.agents[0]
    return None


def _stage_compact(stage: StageState, now: float, elapsed_now: float | None = None) -> str:
    if stage.status == "active":
        started = format_clock(stage.started_at)
        clock = elapsed_now if elapsed_now is not None else now
        elapsed = format_duration(max(0.0, clock - stage.started_at)) if stage.started_at else "—"
        note = f" · {stage.note}" if stage.note else ""
        return f"{stage.icon} {stage.title} · {started} · идёт {elapsed}{note}"
    if stage.status == "completed":
        started = format_clock(stage.started_at)
        duration = format_duration(stage.duration_seconds)
        note = f" · {stage.note}" if stage.note else ""
        return f"{stage.icon} {stage.title} · {started} · {duration}{note}"
    if stage.status == "error":
        return f"{stage.icon} {stage.title} · ошибка{stage.note and ' · ' + stage.note}"
    if stage.status == "skipped":
        return f"{stage.icon} {stage.title} · пропущен"
    return f"{stage.icon} {stage.title} · ожидание"


_TOOL_LABELS: dict[str, str] = {
    "repo_read_file": "Чтение файлов",
    "read_file": "Чтение файлов",
    "repo_search": "Поиск по проекту",
    "search": "Поиск по проекту",
    "grep": "Поиск по проекту",
    "terminal": "Terminal",
    "run_tests": "Запуск тестов",
    "pytest": "Запуск тестов",
    "write_file": "Запись файлов",
    "patch_file": "Правка файлов",
    "apply_patch": "Правка файлов",
    "git_status": "Статус Git",
    "git_diff": "Просмотр изменений",
    "list_files": "Список файлов",
    "web_search": "Веб-поиск",
}


def _tool_label(name: str) -> str:
    return _TOOL_LABELS.get(name) or (name.replace("_", " ").title() if name else "Нет данных")


def _tool_lines(progress: TaskProgress, limit: int = 6) -> list[str]:
    if not progress.tool_counts:
        return ["Нет данных"]
    items = sorted(progress.tool_counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
    lines = [f"• {_tool_label(name)} — {count}" for name, count in items]
    if len(progress.tool_counts) > limit:
        lines.append(f"• и ещё {len(progress.tool_counts) - limit} типов")
    lines.append(f"Источник: {progress.tool_note}")
    return lines


def _agent_line(agent: AgentMetrics, *, include_tools: bool = True) -> list[str]:
    lines = [
        f"🧠 {agent.name} ({agent.role})",
        f"🤖 Модель: {agent.model}",
        f"🔌 Провайдер: {agent.provider}",
        f"🔢 Вызовов модели: {_human_count(agent.calls)}",
        f"📊 Токены: {_human_count(agent.tokens)}"
        + (f" · cached: {_human_count(agent.cached_tokens)}" if agent.cached_tokens is not None else ""),
    ]
    if include_tools:
        lines.append(f"🛠 Вызовов инструментов: {_human_count(agent.tool_calls)}")
    lines.append(f"⏱ Работа: {format_duration(agent.duration_seconds)}")
    if agent.model_changed and agent.change_note:
        lines.append(f"🔁 Смена модели: {agent.change_note}")
    elif agent.model_changed:
        lines.append("🔁 Смена модели/провайдера зафиксирована")
    if agent.note:
        lines.append(f"ℹ️ {agent.note}")
    return lines


def _render_live_card(progress: TaskProgress, *, now: float) -> str:
    task = progress.task
    icon, status_label = _status_parts(task, progress)
    current = next((stage for stage in progress.stages if stage.status == "active"), None)
    if current is None:
        current = next((stage for stage in progress.stages if stage.key == "done"), None)
    if current is None and str(task.get("status") or "") not in TERMINAL_STATUSES:
        current = next((stage for stage in progress.stages if stage.status == "pending"), None)
    if current is None:
        current = next(
            (stage for stage in reversed(progress.stages) if stage.status == "completed"),
            None,
        )
    if current is None:
        current = progress.stages[0] if progress.stages else None
    agent = _agent_for_stage(progress, current.key) if current else None
    lines = [
        "━" * 16,
        "⚙️ AI TEAM · ВЫПОЛНЕНИЕ ЗАДАЧИ",
        "━" * 16,
        f"📌 {truncate(redact_text(task.get('title') or 'Без названия', 180), 180)}",
        f"🆔 {task.get('id')}",
        "",
        f"{icon} Статус: {status_label}",
        (("🧷 Родитель: " + str(progress.parent_id)) if progress.parent_id else "")
        + ((" · 🌿 Подзадачи: " + ", ".join(progress.child_ids[:6])
            + (" …" if len(progress.child_ids) > 6 else "")) if progress.child_ids else ""),
        f"⏱ Время работы: {format_duration(progress.total_seconds)}"
        + (f" · очередь: {format_duration(progress.queue_seconds)}"
           if progress.queue_seconds and progress.queue_seconds > 0 else ""),
        f"🕒 Запущена: {format_clock(progress.task.get('started_at') or progress.task.get('created_at'))}"
        f" · обновлено: {format_clock(progress.task.get('updated_at'))}",
        "",
    ]
    if current is not None:
        lines.append(f"📍 Текущий этап: {current.title}")
        if current.note:
            lines.append(f"   {current.note}")
    else:
        lines.append("📍 Текущий этап: —")
    if agent is not None:
        lines.extend([
            f"🧠 Агент: {agent.name} ({agent.role})",
            f"🤖 Модель: {agent.model}",
            f"🔌 Провайдер: {agent.provider}",
        ])
        if agent.model_changed and agent.change_note:
            lines.append(f"🔁 Смена модели: {agent.change_note}")
    else:
        lines.extend(["🧠 Агент: Нет данных", "🤖 Модель: Нет данных", "🔌 Провайдер: Нет данных"])
    lines.extend([
        "",
        "🔧 Сейчас выполняет:",
        progress.activity,
        "",
        "🛠 Используемые инструменты:",
        *_tool_lines(progress),
    ])
    if progress.tool_errors:
        lines.append("⚠️ Ошибки инструментов: " + "; ".join(progress.tool_errors[:3]))
    lines.extend([
        "",
        "📊 Прогресс:",
        f"{_bar(progress.percent / 100 if progress.percent is not None else None, indeterminate=progress.percent is None)} "
        + (f"{progress.percent}%" if progress.percent is not None else "Выполняется"),
        progress.progress_note,
        "",
        "🗂 Этапы:",
    ])
    elapsed_now = progress.elapsed_at or now
    lines.extend(_stage_compact(stage, now, elapsed_now) for stage in progress.stages[:10])
    lines.extend([
        "",
        f"⏳ Последняя активность: {format_clock(progress.last_activity_at)}"
        f" ({_relative(progress.last_activity_at, now)})",
    ])
    if progress.staleness == "paused":
        lines.append(
            f"⏸ Пауза с: {format_clock(progress.paused_at or progress.last_activity_at)} · "
            "продолжение после контрольной точки."
        )
    if progress.staleness not in {"working", "completed"}:
        icon = {"paused": "⏸", "recovering": "🔄", "slow": "⚠️", "waiting_tool": "⏳",
                "error": "🔴", "cancelled": "⚫", "unknown": "❓"}.get(progress.staleness, "•")
        lines.append(f"{icon} {progress.staleness_detail}")
    else:
        lines.append("✅ Агент работает; активность подтверждена.")
    if progress.ignored_late_events:
        lines.append(
            f"ℹ️ Поздние события после завершения игнорированы: "
            f"{progress.ignored_late_events}."
        )
    if progress.pause_events or progress.resume_events:
        lines.append(
            f"⏸ Было пауз: {progress.pause_events} · "
            f"🔄 Восстановлено: {progress.resume_events}"
        )
    return "\n".join(lines)


def _render_final_card(progress: TaskProgress, *, now: float) -> str:
    task = progress.task
    icon = {"completed": "✅", "error": "⛔", "paused": "⏸", "cancelled": "🗑"}.get(
        progress.outcome, "ℹ️"
    )
    title = {
        "completed": "ИТОГ ВЫПОЛНЕНИЯ ЗАДАЧИ",
        "error": "ОШИБКА ВЫПОЛНЕНИЯ",
        "paused": "ПАУЗА / ЧАСТИЧНЫЙ РЕЗУЛЬТАТ",
        "cancelled": "ОТМЕНА ЗАДАЧИ",
    }.get(progress.outcome, "ИТОГ ЗАДАЧИ")
    completed = sum(1 for stage in progress.stages if stage.status == "completed")
    errors = sum(1 for stage in progress.stages if stage.status == "error")
    models = []
    for agent in progress.agents:
        if agent.model and agent.model != "Нет данных" and agent.model not in models:
            models.append(agent.model)
    tool_total = sum(progress.tool_counts.values()) if progress.tool_counts else None
    if progress.tool_counts:
        tools_line = f"🛠 Инструменты: {_human_count(tool_total)} ({progress.tool_note})"
    else:
        tools_line = "🛠 Инструменты: Нет данных"
    lines = [
        "━" * 16,
        f"{icon} AI TEAM · {title}",
        "━" * 16,
        f"📌 {truncate(redact_text(task.get('title') or 'Без названия', 180), 180)}",
        f"🆔 {task.get('id')}",
        "",
        f"{icon} Статус: {_status_parts(task, progress)[1]}",
        (("🧷 Родитель: " + str(progress.parent_id)) if progress.parent_id else "")
        + ((" · 🌿 Подзадачи: " + ", ".join(progress.child_ids[:6])
            + (" …" if len(progress.child_ids) > 6 else "")) if progress.child_ids else ""),
        f"⏱ Время: {format_duration(progress.total_seconds)}"
        + (f" · очередь: {format_duration(progress.queue_seconds)}"
           if progress.queue_seconds and progress.queue_seconds > 0 else ""),
        f"🗂 Этапы: {completed}/{len(progress.stages)} завершено"
        + (f" · ошибок: {errors}" if errors else ""),
        "✅ Выполнено: " + (
            ", ".join(stage.title for stage in progress.stages if stage.status == "completed")[:600]
            or "пока нет"
        ),
        "",
        "📄 Результат:",
        truncate(progress.result_text or "Результат не найден.", 900),
        "",
        "🤖 Модели: " + (", ".join(models[:6]) if models else "Нет данных"),
        tools_line,
        *(["⚠️ Ошибки инструментов: " + "; ".join(progress.tool_errors[:3])]
          if progress.tool_errors else []),
        f"🧪 Тесты: {progress.tests_text}",
        f"📄 PR: {progress.pr_text}",
        "",
        "⚠️ Остатки / проблемы:",
        *progress.problems[:6],
        "",
        f"💾 {progress.checkpoint_text}",
        f"🔁 Продолжить: {_resume_hint(progress)}",
        "",
        f"⏳ Последняя активность: {format_clock(progress.last_activity_at)}",
    ]
    if progress.outcome == "paused":
        current = next((stage for stage in progress.stages if stage.status == "active"), None)
        lines.append("")
        lines.append("📍 Пауза на этапе:")
        if current is not None:
            duration = (
                format_duration(max(0.0, (progress.elapsed_at or now) - current.started_at))
                if current.started_at else "—"
            )
            lines.append(
                f"{current.title} · запущен {format_clock(current.started_at)} · "
                f"длительность {duration}"
            )
        if progress.paused_at is not None:
            lines.append(
                f"⏸ Пауза с: {format_clock(progress.paused_at)} · "
                "продолжение после контрольной точки."
            )
    if progress.ignored_late_events:
        lines.append(
            f"ℹ️ Поздние события после завершения игнорированы: "
            f"{progress.ignored_late_events}."
        )
    if progress.pause_events or progress.resume_events:
        lines.append("")
        lines.append("⏸/🔄 Пауза и восстановление:")
        lines.append(
            f"пауз: {progress.pause_events} · "
            f"восстановлений: {progress.resume_events}"
        )
        if progress.last_paused_at is not None:
            lines.append(f"последняя пауза: {format_clock(progress.last_paused_at)}")
        if progress.last_resumed_at is not None:
            lines.append(
                f"последнее восстановление: {format_clock(progress.last_resumed_at)}"
            )
    return "\n".join(lines)


def _resume_hint(progress: TaskProgress) -> str:
    status = str(progress.task.get("status") or "")
    if progress.outcome == "cancelled":
        return "нет: задача отменена"
    if progress.outcome == "completed":
        return "не требуется"
    if progress.outcome == "error":
        return ("да, с сохранённого checkpoint, если статус допускает повтор"
                if status in {"plan_failed", "execution_failed", "review_failed"} else "только после разбора ошибки")
    if progress.outcome == "paused":
        return "да, после контрольной точки / по кнопке Продолжить"
    return "по мере завершения этапов"


def _render_stages(progress: TaskProgress, *, now: float) -> str:
    lines = [
        "🗂 ЭТАПЫ ЗАДАЧИ",
        f"📌 {truncate(redact_text(progress.task.get('title') or 'Без названия', 160), 160)}",
        f"Прогресс: "
        + (f"{progress.percent}%" if progress.percent is not None else "Выполняется")
        + f" · {progress.progress_note}",
        "",
    ]
    if progress.ignored_late_events:
        lines.append(
            f"ℹ️ Поздние события после завершения игнорированы: "
            f"{progress.ignored_late_events}."
        )
        lines.append("")
    if progress.pause_events or progress.resume_events:
        lines.append(
            f"⏸ Было пауз: {progress.pause_events} · "
            f"🔄 Восстановлено: {progress.resume_events}"
        )
        lines.append("")
    for stage in progress.stages:
        if stage.status == "completed":
            head = f"✅ Завершён · {stage.title}"
            times = f"{format_clock(stage.started_at)} → {format_clock(stage.completed_at)}"
            duration = format_duration(stage.duration_seconds)
        elif stage.status == "active":
            head = f"🟢 Выполняется · {stage.title}"
            times = f"начало {format_clock(stage.started_at)}"
            duration = "идёт"
        elif stage.status == "error":
            head = f"🔴 Ошибка · {stage.title}"
            times = f"{format_clock(stage.started_at)} → {format_clock(stage.completed_at)}"
            duration = format_duration(stage.duration_seconds)
        elif stage.status == "skipped":
            head = f"↩️ Пропущен · {stage.title}"
            times = "—"
            duration = "—"
        else:
            head = f"⚪ Ожидание · {stage.title}"
            times = "—"
            duration = "—"
        lines.append(head)
        lines.append(f"   {times} · {duration}")
        lines.append(f"   {stage.description or STAGE_META.get(stage.key, {}).get('hint', '')}")
        if stage.note:
            lines.append(f"   ℹ️ {stage.note}")
        lines.append("")
    current = next((stage for stage in progress.stages if stage.status == "active"), None)
    if current is not None:
        lines.extend([
            "📝 Текущий этап:",
            f"{current.title}: {current.description or STAGE_META.get(current.key, {}).get('hint', '')}",
            f"Запущен {format_clock(current.started_at)}; длительность {format_duration(max(0.0, (progress.elapsed_at or now) - current.started_at)) if current.started_at else '—'}.",
        ])
    else:
        lines.append("📝 Активный этап сейчас не отображается.")
    return "\n".join(lines).strip()


def _render_agents(progress: TaskProgress, *, now: float) -> str:
    lines = [
        "🤖 АГЕНТЫ И МОДЕЛИ",
        f"📌 {truncate(redact_text(progress.task.get('title') or 'Без названия', 160), 160)}",
        "",
    ]
    if not progress.agents:
        lines.append("Нет данных: по этой задаче пока нет измеренных вызовов модели/инструментов.")
        return "\n".join(lines)
    for index, agent in enumerate(progress.agents, 1):
        if index > 1:
            lines.append("")
        lines.extend(_agent_line(agent))
        if agent.model_changed and agent.change_note:
            lines.append(f"🔁 Смена: {agent.change_note}")
    if progress.model_changes:
        lines.extend(["", "🔁 История смен маршрута:"])
        lines.extend(f"• {note}" for note in progress.model_changes[:8])
    lines.extend([
        "",
        "ℹ️ Токены и cached показываются только если они реально возвращены провайдером.",
        f"⏳ Последняя активность: {format_clock(progress.last_activity_at)}",
    ])
    return "\n".join(lines)


def _render_result(progress: TaskProgress, *, now: float) -> str:
    if not progress.is_final:
        current = next((stage for stage in progress.stages if stage.status == "active"), None)
        lines = [
            "📁 РЕЗУЛЬТАТ",
            f"📌 {truncate(redact_text(progress.task.get('title') or 'Без названия', 160), 160)}",
            "",
            "Результат ещё не готов: задача продолжается.",
        ]
        if current is not None:
            lines.append(f"Текущий этап: {current.title}")
            lines.append(current.description or STAGE_META.get(current.key, {}).get("hint", ""))
        lines.extend([
            "",
            f"⏱ Время работы: {format_duration(progress.total_seconds)}",
            f"🧪 Тесты: {progress.tests_text}",
            f"📄 PR: {progress.pr_text}",
            f"💾 {progress.checkpoint_text}",
            "",
            "⚠️ Остатки / проблемы:",
            *progress.problems[:6],
        ])
        return "\n".join(lines)
    lines = [
        "📁 РЕЗУЛЬТАТ И ИТОГ",
        f"📌 {truncate(redact_text(progress.task.get('title') or 'Без названия', 160), 160)}",
        "",
        "Результат:",
        truncate(progress.result_text or "Результат не найден.", 1800),
        "",
        f"⏱ Время: {format_duration(progress.total_seconds)}"
        + (f" · очередь: {format_duration(progress.queue_seconds)}"
           if progress.queue_seconds and progress.queue_seconds > 0 else ""),
        f"🧪 Тесты: {progress.tests_text}",
        f"📄 PR: {progress.pr_text}",
        f"🛠 Инструменты: {_human_count(sum(progress.tool_counts.values()) if progress.tool_counts else None)}"
        f" ({progress.tool_note})",
        *(["⚠️ Ошибки инструментов: " + "; ".join(progress.tool_errors[:3])]
          if progress.tool_errors else []),
        "",
        "⚠️ Остатки / проблемы:",
        *progress.problems[:8],
        "",
        f"💾 {progress.checkpoint_text}",
        f"🔁 Продолжить: {_resume_hint(progress)}",
        "",
        f"⏳ Последняя активность: {format_clock(progress.last_activity_at)}",
    ]
    return "\n".join(lines)


def render_task_card(progress: TaskProgress, *, section: str = "card", now: float | None = None) -> str:
    """Render one section of a task card; never exceeds Telegram text limits."""
    now = time.time() if now is None else float(now)
    if section == "stages":
        text = _render_stages(progress, now=now)
    elif section == "agents":
        text = _render_agents(progress, now=now)
    elif section == "result":
        text = _render_result(progress, now=now)
    elif progress.is_final and section == "card":
        text = _render_final_card(progress, now=now)
    else:
        text = _render_live_card(progress, now=now)
    if len(text) > MAX_CARD_CHARS:
        text = text[:MAX_CARD_CHARS - 1] + "…"
    return text


_OVERVIEW_STALENESS = {
    "paused": "⏸ пауза",
    "error": "🔴 ошибка",
    "cancelled": "⚫ отменена",
    "recovering": "🔄 восстановление",
    "slow": "⚠️ долго",
    "waiting_tool": "⏳ ожидание инструмента",
    "waiting_agent": "⏳ ожидание агента",
    "unknown": "❓ статус неизвестен",
}


def render_overview(
    progresses: Sequence[TaskProgress],
    *,
    now: float | None = None,
    scope: str = "active",
    limit: int = 8,
) -> str:
    now = time.time() if now is None else float(now)
    if scope == "all":
        selected = list(progresses)
    else:
        selected = [
            item for item in progresses
            if item.outcome in {"running", "partial", "paused", "error"}
        ]
    selected.sort(key=lambda item: (item.last_activity_at or 0), reverse=True)
    visible = selected[:limit]
    completed = sum(1 for item in progresses if item.outcome == "completed")
    errors = sum(1 for item in progresses if item.outcome == "error")
    paused = sum(1 for item in progresses if item.outcome == "paused")
    lines = [
        "━" * 16,
        "🤖 AI TEAM · АКТИВНЫЕ ЗАДАЧИ",
        "━" * 16,
        f"Активных/требующих внимания: {len(selected)}",
        f"Завершено: {completed} · ошибок: {errors} · пауз: {paused}",
        "",
    ]
    if not visible:
        lines.append("Сейчас нет активных задач.")
    by_id = {str(item.task.get("id")): item for item in progresses}
    for item in visible:
        icon = {"completed": "✅", "error": "🔴", "paused": "🟠", "cancelled": "⚫"}.get(
            item.outcome, "🟢"
        )
        current = next((stage for stage in item.stages if stage.status == "active"), None)
        stage_label = current.title if current else (
            item.stages[-1].title if item.stages else "—"
        )
        percent = f"{item.percent}%" if item.percent is not None else "Выполняется"
        relation = ""
        if item.parent_id:
            relation = " ↳ дочерняя"
        elif item.child_ids:
            known = [by_id.get(str(child_id)) for child_id in item.child_ids]
            known = [child for child in known if child is not None]
            done = sum(1 for child in known if child.outcome == "completed")
            relation = (
                f" ↳ дочерних: {len(item.child_ids)} · "
                f"выполнено: {done}/{len(item.child_ids)}"
            )
            missing = len(item.child_ids) - len(known)
            if missing:
                relation += f" · неизвестно: {missing}"
        marker = _OVERVIEW_STALENESS.get(item.staleness)
        if marker:
            relation = f"{relation} {marker}" if relation else f" {marker}"
        lines.append(
            f"{icon} {truncate(redact_text(item.task.get('title') or 'Без названия', 70), 70)}{relation}"
        )
        lines.append(
            f"   {stage_label} · {format_duration(item.total_seconds)} · {percent}"
        )
    if len(selected) > limit:
        lines.extend(["", f"… и ещё {len(selected) - limit} задач. Открой «Все задачи»."])
    last_activity = max((item.last_activity_at or 0) for item in progresses) if progresses else 0
    lines.extend([
        "",
        f"⏳ Последняя активность: {format_clock(last_activity) if last_activity else '—'}",
        f"Обновлено: {format_clock(now)}",
    ])
    return "\n".join(lines)


def render_task_list(
    progresses: Sequence[TaskProgress],
    *,
    now: float | None = None,
    scope: str = "all",
    limit: int = 20,
) -> str:
    now = time.time() if now is None else float(now)
    selected = list(progresses)
    if scope == "active":
        selected = [item for item in selected if item.outcome in {"running", "partial", "paused", "error"}]
    selected.sort(key=lambda item: (item.last_activity_at or 0), reverse=True)
    visible = selected[:limit]
    lines = [
        "📋 ЗАДАЧИ AI TEAM",
        f"Показано: {len(visible)} из {len(selected)}",
        "",
    ]
    if not visible:
        lines.append("Задач нет.")
    for item in visible:
        icon = {"completed": "✅", "error": "🔴", "paused": "🟠", "cancelled": "⚫"}.get(
            item.outcome, "🟢"
        )
        percent = f"{item.percent}%" if item.percent is not None else "—"
        lines.append(
            f"{icon} {item.task.get('id')} · {truncate(redact_text(item.task.get('title') or 'Без названия', 80), 80)}"
            f" · {percent}"
        )
    lines.extend([
        "",
        "Нажми на задачу, чтобы открыть карточку.",
        "",
        f"⏳ Обновлено: {format_clock(now)}",
        "",
        "⬅️ К прогрессу · 🏠 Меню",
    ])
    return "\n".join(lines)


def progress_task_keyboard(task_id: str, *, final: bool = False) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = [
        [
            {"text": "📊 Прогресс", "callback_data": f"progress:view:{task_id}:card"},
            {"text": "🔍 Подробности", "callback_data": f"progress:view:{task_id}:details"},
        ],
        [
            {"text": "🤖 Агенты", "callback_data": f"progress:view:{task_id}:agents"},
            {"text": "📋 Этапы", "callback_data": f"progress:view:{task_id}:stages"},
        ],
        [
            {"text": "📁 Результат", "callback_data": f"progress:view:{task_id}:result"},
            {"text": "↻ Обновить", "callback_data": f"progress:refresh:{task_id}"},
        ],
        [
            {"text": "📋 Все задачи", "callback_data": "progress:list"},
            {"text": "🏠 Меню", "callback_data": "home:menu"},
        ],
    ]
    return {"inline_keyboard": rows}


def progress_overview_keyboard(progresses: Sequence[TaskProgress], *, limit: int = 8) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for item in progresses[:limit]:
        icon = {"completed": "✅", "error": "🔴", "paused": "🟠", "cancelled": "⚫"}.get(
            item.outcome, "🟢"
        )
        title = truncate(redact_text(item.task.get("title") or "Без названия", 40), 40)
        rows.append([{
            "text": f"{icon} {title}",
            "callback_data": f"progress:task:{item.task.get('id')}",
        }])
    rows.append([
        {"text": "🔄 Обновить", "callback_data": "progress:overview"},
        {"text": "📋 Все задачи", "callback_data": "progress:list"},
    ])
    rows.append([{"text": "🏠 Меню", "callback_data": "home:menu"}])
    return {"inline_keyboard": rows}


def progress_task_list_keyboard(
    progresses: Sequence[TaskProgress], *, limit: int = 20,
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for item in progresses[:limit]:
        icon = {"completed": "✅", "error": "🔴", "paused": "🟠", "cancelled": "⚫"}.get(
            item.outcome, "🟢"
        )
        title = truncate(redact_text(item.task.get("title") or "Без названия", 40), 40)
        rows.append([{
            "text": f"{icon} {title}",
            "callback_data": f"progress:task:{item.task.get('id')}",
        }])
    rows.extend([
        [{"text": "⬅️ К прогрессу", "callback_data": "progress:overview"}],
        [{"text": "🏠 Меню", "callback_data": "home:menu"}],
    ])
    return {"inline_keyboard": rows}


# ---------------------------------------------------------------------------
# Persistent view state (per chat/task message ids + progress high-water)
# ---------------------------------------------------------------------------

class ProgressStateStore:
    """Small atomic JSON state.

    Deliberately not SQLite: the dashboard writes a few small documents on
    send/edit, and a corrupt file must not stop task execution.  Timestamps and
    progress high-water marks live here so a controller restart restores the
    existing message instead of posting duplicates.
    """

    SCHEMA_VERSION = 1

    def __init__(self, root: Path | str, *, state_home: Path | str | None = None):
        self.root = Path(root).expanduser().resolve()
        digest = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:24]
        base = Path(state_home or os.environ.get(
            "XDG_STATE_HOME", Path.home() / ".local/state"
        )).expanduser() / "ai-team" / "telegram-progress"
        self.path = base / f"{digest}.json"
        self._lock = threading.RLock()
        self._data = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            if self.path.is_symlink() or self.path.parent.is_symlink():
                raise RuntimeError("symlink")
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if (isinstance(raw, dict) and raw.get("schema_version") == self.SCHEMA_VERSION
                    and isinstance(raw.get("chats"), dict) and isinstance(raw.get("tasks"), dict)):
                return raw
        except (OSError, RuntimeError, json.JSONDecodeError):
            pass
        if self.path.exists():
            try:
                self.path.replace(self.path.with_name(
                    f"{self.path.name}.corrupt-{int(time.time())}"
                ))
            except OSError:
                pass
        return {"schema_version": self.SCHEMA_VERSION, "chats": {}, "tasks": {}}

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise RuntimeError("Путь состояния прогресса содержит symlink.")
        descriptor, temporary = tempfile.mkstemp(
            prefix=".progress-", suffix=".json", dir=str(self.path.parent),
        )
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(self._data, stream, ensure_ascii=False, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def _chat(self, chat_id: int) -> dict[str, Any]:
        chats = self._data.setdefault("chats", {})
        key = str(chat_id)
        if key not in chats or not isinstance(chats[key], dict):
            chats[key] = {"overview_message_id": None, "list_message_id": None,
                          "current_task_id": None, "tasks": {}}
        return chats[key]

    def overview_message_id(self, chat_id: int) -> int | None:
        with self._lock:
            value = self._chat(chat_id).get("overview_message_id")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def set_overview_message_id(self, chat_id: int, message_id: int | None) -> None:
        with self._lock:
            self._chat(chat_id)["overview_message_id"] = message_id
            self.save()

    def list_message_id(self, chat_id: int) -> int | None:
        with self._lock:
            value = self._chat(chat_id).get("list_message_id")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def set_list_message_id(self, chat_id: int, message_id: int | None) -> None:
        with self._lock:
            self._chat(chat_id)["list_message_id"] = message_id
            self.save()

    def current_task_id(self, chat_id: int) -> str | None:
        with self._lock:
            value = self._chat(chat_id).get("current_task_id")
        return value if isinstance(value, str) else None

    def set_current_task_id(self, chat_id: int, task_id: str | None) -> None:
        with self._lock:
            self._chat(chat_id)["current_task_id"] = task_id
            self.save()

    def task_message(self, chat_id: int, task_id: str) -> int | None:
        with self._lock:
            tasks = self._chat(chat_id).get("tasks", {})
            value = tasks.get(task_id, {}).get("message_id") if isinstance(tasks, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def set_task_message(
        self, chat_id: int, task_id: str, message_id: int | None, text_hash: str | None = None,
    ) -> None:
        with self._lock:
            tasks = self._chat(chat_id).setdefault("tasks", {})
            entry = tasks.setdefault(task_id, {})
            entry["message_id"] = message_id
            if text_hash is not None:
                entry["hash"] = text_hash
            entry["updated_at"] = time.time()
            self.save()

    def clear_task_message(self, chat_id: int, task_id: str) -> None:
        with self._lock:
            tasks = self._chat(chat_id).get("tasks", {})
            if isinstance(tasks, dict):
                tasks.pop(task_id, None)
            self.save()

    def task_hash(self, chat_id: int, task_id: str) -> str | None:
        with self._lock:
            chats = self._data.get("chats", {}).get(str(chat_id), {})
            tasks = chats.get("tasks") if isinstance(chats, dict) else None
            entry = tasks.get(task_id) if isinstance(tasks, dict) else None
        return entry.get("hash") if isinstance(entry, dict) and isinstance(entry.get("hash"), str) else None

    def set_task_hash(self, chat_id: int, task_id: str, text_hash: str) -> None:
        with self._lock:
            tasks = self._chat(chat_id).setdefault("tasks", {})
            entry = tasks.setdefault(task_id, {})
            entry["hash"] = text_hash
            self.save()

    def overview_hash(self, chat_id: int) -> str | None:
        with self._lock:
            chats = self._data.get("chats", {}).get(str(chat_id), {})
            entry = chats.get("overview") if isinstance(chats, dict) else None
        return entry.get("hash") if isinstance(entry, dict) and isinstance(entry.get("hash"), str) else None

    def set_overview_hash(self, chat_id: int, text_hash: str) -> None:
        with self._lock:
            self._chat(chat_id)["overview"] = {"hash": text_hash}
            self.save()

    def list_hash(self, chat_id: int) -> str | None:
        with self._lock:
            chats = self._data.get("chats", {}).get(str(chat_id), {})
            entry = chats.get("list") if isinstance(chats, dict) else None
        return entry.get("hash") if isinstance(entry, dict) and isinstance(entry.get("hash"), str) else None

    def set_list_hash(self, chat_id: int, text_hash: str) -> None:
        with self._lock:
            self._chat(chat_id)["list"] = {"hash": text_hash}
            self.save()

    def high_water(self, task_id: str) -> int | None:
        with self._lock:
            value = self._data.get("tasks", {}).get(task_id, {}).get("high_water")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def set_high_water(self, task_id: str, percent: int) -> None:
        with self._lock:
            tasks = self._data.setdefault("tasks", {})
            entry = tasks.setdefault(task_id, {})
            entry["high_water"] = max(int(entry.get("high_water") or 0), int(percent))
            self.save()

    def last_event_id(self, task_id: str) -> int:
        with self._lock:
            value = self._data.get("tasks", {}).get(task_id, {}).get("last_event_id", 0)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def set_last_event_id(self, task_id: str, event_id: int) -> None:
        with self._lock:
            entry = self._data.setdefault("tasks", {}).setdefault(task_id, {})
            entry["last_event_id"] = max(int(entry.get("last_event_id") or 0), int(event_id))
            self.save()


# ---------------------------------------------------------------------------
# Telegram board
# ---------------------------------------------------------------------------

class _EditOutcome(str):
    """Kind of result from an edit/send attempt."""
    EDITED = "edited"
    SENT = "sent"
    NOT_FOUND = "not_found"
    RATE_LIMIT = "rate_limit"
    ERROR = "error"


def _classify_edit_error(exc: BaseException) -> tuple[str, float | None]:
    text = str(exc).lower()
    retry_after = getattr(exc, "retry_after", None)
    if isinstance(retry_after, (int, float)) and retry_after > 0:
        return _EditOutcome.RATE_LIMIT, min(float(retry_after), 120.0)
    if "not found" in text or "message_id_invalid" in text or "message to edit" in text:
        return _EditOutcome.NOT_FOUND, None
    if "too many" in text or "retry_after" in text or "flood" in text:
        return _EditOutcome.RATE_LIMIT, 5.0
    return _EditOutcome.ERROR, None


class ProgressBoard:
    """Editable Telegram cards for tasks, with coalescing and restart recovery."""

    def __init__(
        self,
        root: Path | str,
        api: Any,
        owner_id: int,
        *,
        events: Any | None = None,
        state_store: ProgressStateStore | None = None,
        clock: Callable[[], float] = time.time,
        min_chat_interval: float = 2.0,
        min_task_interval: float = 2.0,
        timer_interval: float = 20.0,
        max_overview_tasks: int = 8,
        max_task_list: int = 20,
        usage_loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        tool_loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        enabled: bool = True,
    ):
        self.root = Path(root).expanduser().resolve()
        self.api = api
        self.owner_id = int(owner_id)
        self.events = events
        self.store = state_store or ProgressStateStore(self.root)
        self.clock = clock
        self.min_chat_interval = max(0.0, float(min_chat_interval))
        self.min_task_interval = max(0.0, float(min_task_interval))
        self.timer_interval = max(1.0, float(timer_interval))
        self.max_overview_tasks = max(1, int(max_overview_tasks))
        self.max_task_list = max(1, int(max_task_list))
        self._usage_loader = usage_loader or (lambda: read_usage_ledger())
        self._tool_loader = tool_loader or (lambda: read_tool_history(self.root))
        self.enabled = enabled
        self._lock = threading.RLock()
        self._cursor = 0
        self._events_by_task: dict[str, list[dict[str, Any]]] = {}
        self._seen_ids: dict[str, set[int]] = {}
        self._pending: dict[tuple[int, str], float] = {}
        self._retry: dict[tuple[int, str], tuple[float, int]] = {}
        self._last_render: dict[tuple[int, str], float] = {}
        self._pending_overview: dict[int, float] = {}
        self._usage_cache: tuple[tuple[int, int], list[dict[str, Any]]] | None = None
        self._tool_cache: tuple[tuple[int, int], list[dict[str, Any]]] | None = None
        self._task_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._load_initial_events()

    # -- event ingestion -------------------------------------------------
    def _load_initial_events(self) -> None:
        if self.events is None:
            return
        try:
            events = self.events.tail(500)
        except Exception:  # noqa: BLE001
            return
        for event in events:
            self._add_event(event)
        if events:
            self._cursor = max((_safe_event_id(event) for event in events), default=0)

    def _add_event(self, event: Mapping[str, Any]) -> None:
        event_id = _safe_event_id(event)
        if event_id <= 0:
            return
        task_id = str(event.get("task_id") or "")
        if task_id:
            bucket = self._events_by_task.setdefault(task_id, [])
            seen = self._seen_ids.setdefault(task_id, set())
            if event_id in seen:
                return
            bucket.append(dict(event))
            seen.add(event_id)
            bucket.sort(key=lambda item: (_safe_event_id(item), str(item.get("at") or "")))
            if len(bucket) > 2000:
                del bucket[:-2000]
                # Keep the dedupe set bounded with the retained window.
                self._seen_ids[task_id] = {
                    _safe_event_id(item) for item in bucket
                }
        if event_id > self._cursor:
            self._cursor = event_id

    def observe(self, events: Sequence[Mapping[str, Any]]) -> None:
        """Consume new journal events (also called by the Telegram controller)."""
        with self._lock:
            for event in events:
                self._add_event(event)
            for task_id in {str(e.get("task_id")) for e in events if e.get("task_id")}:
                if not task_id:
                    continue
                now = self.clock()
                for chat_id in self._chats_for_task(task_id):
                    self._pending[(chat_id, task_id)] = min(
                        self._pending.get((chat_id, task_id), now), now
                    )
                self._pending[(self.owner_id, task_id)] = min(
                    self._pending.get((self.owner_id, task_id), now), now
                )
            for chat_id in list(self._data_chats()):
                self._pending_overview[chat_id] = min(
                    self._pending_overview.get(chat_id, self.clock()), self.clock()
                )

    def _chats_for_task(self, task_id: str) -> list[int]:
        chats = []
        for chat_id, chat in self.store._data.get("chats", {}).items():  # noqa: SLF001
            if not isinstance(chat, dict):
                continue
            tasks = chat.get("tasks") or {}
            if isinstance(tasks, dict) and task_id in tasks:
                try:
                    chats.append(int(chat_id))
                except (TypeError, ValueError):
                    continue
        if self.owner_id not in chats:
            chats.append(self.owner_id)
        return chats

    def _data_chats(self) -> list[int]:
        result = []
        for chat_id in self.store._data.get("chats", {}):  # noqa: SLF001
            try:
                result.append(int(chat_id))
            except (TypeError, ValueError):
                continue
        return result

    def _drain(self) -> None:
        if self.events is None:
            return
        while not self._stop.is_set():
            try:
                events = self.events.read_events(self._cursor, limit=200)
            except Exception:  # noqa: BLE001
                return
            if not events:
                return
            new_tasks: set[str] = set()
            for event in events:
                self._add_event(event)
                task_id = str(event.get("task_id") or "")
                if task_id:
                    new_tasks.add(task_id)
            now = self.clock()
            for task_id in new_tasks:
                for chat_id in self._chats_for_task(task_id):
                    self._pending[(chat_id, task_id)] = min(
                        self._pending.get((chat_id, task_id), now), now
                    )
                self._pending[(self.owner_id, task_id)] = min(
                    self._pending.get((self.owner_id, task_id), now), now
                )
            for chat_id in self._data_chats():
                self._pending_overview[chat_id] = min(
                    self._pending_overview.get(chat_id, now), now
                )
            if not events:
                return

    # -- task/task-list data ----------------------------------------------
    def _tasks(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        now = self.clock()
        if not force and self._task_cache and now - self._task_cache[0] < 1.0:
            return self._task_cache[1]
        try:
            from ai_team.task_store import TaskStore
            items = TaskStore(self.root).list()
            tasks = {str(item.get("id")): item for item in items if item.get("id")}
        except Exception:  # noqa: BLE001
            if self._task_cache:
                return self._task_cache[1]
            tasks = {}
        self._task_cache = (now, tasks)
        return tasks

    def _telemetry(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return list(self._usage_loader()), list(self._tool_loader())

    def _progress(
        self, task_id: str, *, now: float, runtime: Mapping[str, Any] | None,
        lock_held: bool | None,
    ) -> TaskProgress | None:
        tasks = self._tasks()
        task = tasks.get(task_id)
        if task is None:
            return None
        usage, tools = self._telemetry()
        journal_tools = [
            event for event in self._events_by_task.get(task_id, [])
            if str(event.get("type") or "").startswith(("tool.", "tool_"))
        ]
        seen_tool_ids = {_safe_event_id(event) for event in journal_tools}
        merged_tools = list(journal_tools)
        for event in tools:
            event_id = _safe_event_id(event)
            if event_id and event_id in seen_tool_ids:
                continue
            merged_tools.append(event)
        progress = collect_task_progress(
            task,
            self._events_by_task.get(task_id, []),
            usage_events=usage,
            tool_events=merged_tools,
            now=now,
            runtime=runtime,
            lock_held=lock_held,
            previous_high_water=self.store.high_water(task_id),
        )
        if progress.percent is not None:
            self.store.set_high_water(task_id, progress.percent)
        return progress

    def _runtime_snapshot(self) -> tuple[Mapping[str, Any] | None, dict[str, bool | None]]:
        runtime: Mapping[str, Any] | None = None
        locks: dict[str, bool | None] = {}
        try:
            from ai_team.runtime_monitor import RuntimeMonitor
            from ai_team.task_store import TaskStore
            store = TaskStore(self.root)
            runtime = RuntimeMonitor(store.directory).read_runtime()
            for task_id in self._tasks():
                lock_path = store.directory / f"task-{task_id}.lock"
                locks[task_id] = _lock_held(lock_path)
        except Exception:  # noqa: BLE001
            pass
        return runtime, locks

    # -- rendering / delivery ---------------------------------------------
    def _render_task(
        self, chat_id: int, task_id: str, *, section: str = "card",
        message_id: int | None = None, force: bool = False,
    ) -> str:
        now = self.clock()
        runtime, locks = self._runtime_snapshot()
        progress = self._progress(task_id, now=now, runtime=runtime, lock_held=locks.get(task_id))
        if progress is None:
            return "missing"
        text = render_task_card(progress, section=section, now=now)
        keyboard = progress_task_keyboard(task_id, final=progress.is_final)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        target = message_id or self.store.task_message(chat_id, task_id)
        if target and not force:
            stored = self._task_hash(chat_id, task_id)
            if stored == digest:
                return "unchanged"
        outcome, new_id, retry_after = self._edit_or_send(
            chat_id, target, text, keyboard,
        )
        if outcome in {_EditOutcome.EDITED, _EditOutcome.SENT}:
            self.store.set_task_message(chat_id, task_id, new_id, digest)
            self.store.set_current_task_id(chat_id, task_id)
            self._last_render[(chat_id, task_id)] = now
            self._pending.pop((chat_id, task_id), None)
            self._retry.pop((chat_id, task_id), None)
            return outcome.lower()
        if outcome == _EditOutcome.RATE_LIMIT:
            self._retry[(chat_id, task_id)] = (
                now + float(retry_after or 5.0), int(self._retry.get((chat_id, task_id), (0, 0))[1]) + 1
            )
            return "rate_limited"
        self._retry[(chat_id, task_id)] = (
            now + 2.0, int(self._retry.get((chat_id, task_id), (0, 0))[1]) + 1
        )
        return "error"

    def _task_hash(self, chat_id: int, task_id: str) -> str | None:
        return self.store.task_hash(chat_id, task_id)

    def _edit_or_send(
        self, chat_id: int, message_id: int | None, text: str, keyboard: dict[str, Any],
    ) -> tuple[str, int | None, float | None]:
        if message_id is not None:
            try:
                self.api.edit(chat_id, message_id, text, keyboard)
                return _EditOutcome.EDITED, message_id, None
            except RuntimeError as exc:
                outcome, retry_after = _classify_edit_error(exc)
                if outcome == _EditOutcome.NOT_FOUND:
                    # The message was deleted/cleaned up: replace it with a new
                    # card instead of leaving the user without a live card.
                    pass
                elif outcome == _EditOutcome.RATE_LIMIT:
                    return outcome, None, retry_after
                else:
                    return outcome, None, retry_after
        try:
            result = self.api.send(chat_id, text, keyboard)
        except RuntimeError:
            return _EditOutcome.ERROR, None, None
        if not isinstance(result, dict):
            return _EditOutcome.ERROR, None, None
        message_id = result.get("message_id")
        if isinstance(message_id, bool) or not isinstance(message_id, int):
            nested = result.get("result")
            if isinstance(nested, dict):
                message_id = nested.get("message_id")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            return _EditOutcome.ERROR, None, None
        return _EditOutcome.SENT, message_id, None

    def _render_overview(self, chat_id: int, *, message_id: int | None = None,
                        force: bool = False) -> str:
        now = self.clock()
        tasks = self._tasks()
        runtime, locks = self._runtime_snapshot()
        progresses = [
            self._progress(task_id, now=now, runtime=runtime, lock_held=locks.get(task_id))
            for task_id in tasks
        ]
        progresses = [item for item in progresses if item is not None]
        visible = [
            item for item in progresses
            if item.outcome in {"running", "partial", "paused", "error"}
        ]
        visible.sort(key=lambda item: item.last_activity_at or 0, reverse=True)
        text = render_overview(
            progresses, now=now, scope="active",
            limit=self.max_overview_tasks,
        )
        if len(text) > MAX_OVERVIEW_CHARS:
            text = text[:MAX_OVERVIEW_CHARS - 1] + "…"
        keyboard = progress_overview_keyboard(visible, limit=self.max_overview_tasks)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        target = message_id or self.store.overview_message_id(chat_id)
        if target and not force and self.store.overview_hash(chat_id) == digest:
            return "unchanged"
        outcome, new_id, retry_after = self._edit_or_send(chat_id, target, text, keyboard)
        if outcome in {_EditOutcome.EDITED, _EditOutcome.SENT}:
            self.store.set_overview_message_id(chat_id, new_id)
            self.store.set_overview_hash(chat_id, digest)
            self.store.set_list_message_id(chat_id, None)
            if self.store.current_task_id(chat_id) == target:
                self.store.set_current_task_id(chat_id, None)
            self._last_render[(chat_id, "__overview__")] = now
            self._pending_overview.pop(chat_id, None)
            self._retry.pop((chat_id, "__overview__"), None)
            return outcome.lower()
        if outcome == _EditOutcome.RATE_LIMIT:
            self._pending_overview[chat_id] = now + float(retry_after or 5.0)
            return "rate_limited"
        self._pending_overview[chat_id] = now + 2.0
        return "error"

    def _overview_hash(self, chat_id: int) -> str | None:
        with self.store._lock:  # noqa: SLF001
            chats = self.store._data.get("chats", {}).get(str(chat_id), {})  # noqa: SLF001
            entry = chats.get("overview") if isinstance(chats, dict) else None
        return entry.get("hash") if isinstance(entry, dict) else None

    def _render_task_list(self, chat_id: int, *, scope: str = "all",
                         message_id: int | None = None, force: bool = False) -> str:
        now = self.clock()
        tasks = self._tasks()
        runtime, locks = self._runtime_snapshot()
        progresses = [
            self._progress(task_id, now=now, runtime=runtime, lock_held=locks.get(task_id))
            for task_id in tasks
        ]
        progresses = [item for item in progresses if item is not None]
        text = render_task_list(
            progresses, now=now, scope=scope, limit=self.max_task_list,
        )
        if len(text) > MAX_OVERVIEW_CHARS:
            text = text[:MAX_OVERVIEW_CHARS - 1] + "…"
        keyboard = progress_task_list_keyboard(
            [item for item in progresses if item is not None], limit=self.max_task_list,
        )
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        target = message_id or self.store.list_message_id(chat_id)
        if target and not force and self.store.list_hash(chat_id) == digest:
            return "unchanged"
        outcome, new_id, retry_after = self._edit_or_send(chat_id, target, text, keyboard)
        if outcome in {_EditOutcome.EDITED, _EditOutcome.SENT}:
            self.store.set_list_message_id(chat_id, new_id)
            self.store.set_list_hash(chat_id, digest)
            self.store.set_overview_message_id(chat_id, None)
            self._last_render[(chat_id, "__list__")] = now
            self._pending_overview.pop(chat_id, None)
            return outcome.lower()
        if outcome == _EditOutcome.RATE_LIMIT:
            self._pending_overview[chat_id] = now + float(retry_after or 5.0)
            return "rate_limited"
        self._pending_overview[chat_id] = now + 2.0
        return "error"

    def _list_hash(self, chat_id: int) -> str | None:
        with self.store._lock:  # noqa: SLF001
            chats = self.store._data.get("chats", {}).get(str(chat_id), {})  # noqa: SLF001
            entry = chats.get("list") if isinstance(chats, dict) else None
        return entry.get("hash") if isinstance(entry, dict) else None

    # -- public API --------------------------------------------------------
    def show_task(
        self, chat_id: int, message_id: int | None, task_id: str,
        section: str = "card", *, force: bool = True,
    ) -> str:
        if not self.enabled:
            return "disabled"
        if task_id not in self._tasks():
            text = "Задача не найдена. Проверьте ID или используйте /progress."
            if message_id is not None:
                try:
                    self.api.edit(chat_id, message_id, text)
                    return "missing"
                except RuntimeError:
                    pass
            self.api.send(chat_id, text)
            return "missing"
        with self._lock:
            # Replacing the overview/list message with a task card: remember that
            # the old overview/list slot is no longer that view.
            if message_id is not None:
                if self.store.overview_message_id(chat_id) == message_id:
                    self.store.set_overview_message_id(chat_id, None)
                if self.store.list_message_id(chat_id) == message_id:
                    self.store.set_list_message_id(chat_id, None)
            return self._render_task(
                chat_id, task_id, section=section, message_id=message_id, force=force,
            )

    def show_overview(self, chat_id: int, message_id: int | None = None) -> str:
        if not self.enabled:
            return "disabled"
        with self._lock:
            if message_id is not None:
                # Editing a task card into the overview: clear that task's card
                # pointer so the next refresh does not edit the overview.
                current = self.store.current_task_id(chat_id)
                if current and self.store.task_message(chat_id, current) == message_id:
                    self.store.set_task_message(chat_id, current, None)
                if self.store.list_message_id(chat_id) == message_id:
                    self.store.set_list_message_id(chat_id, None)
            return self._render_overview(chat_id, message_id=message_id, force=True)

    def show_task_list(self, chat_id: int, message_id: int | None = None,
                      scope: str = "all") -> str:
        if not self.enabled:
            return "disabled"
        with self._lock:
            if message_id is not None:
                if self.store.overview_message_id(chat_id) == message_id:
                    self.store.set_overview_message_id(chat_id, None)
                current = self.store.current_task_id(chat_id)
                if current and self.store.task_message(chat_id, current) == message_id:
                    self.store.set_task_message(chat_id, current, None)
            return self._render_task_list(chat_id, scope=scope, message_id=message_id, force=True)

    def refresh_task(self, task_id: str, chat_id: int | None = None) -> int:
        if not self.enabled:
            return 0
        chats = [chat_id] if chat_id is not None else self._chats_for_task(task_id)
        rendered = 0
        with self._lock:
            for chat in chats:
                outcome = self._render_task(chat, task_id, force=True)
                if outcome in {"edited", "sent"}:
                    rendered += 1
        return rendered

    def tick(self, now: float | None = None) -> int:
        """Render due cards/overviews. Safe to call often; throttling is internal."""
        if not self.enabled:
            return 0
        now = self.clock() if now is None else float(now)
        rendered = 0
        with self._lock:
            self._drain()
            tasks = self._tasks()
            runtime, locks = self._runtime_snapshot()
            # Retry failed deliveries first (without rendering new content).
            for key in list(self._retry):
                chat_id, task_id = key
                next_at, attempts = self._retry[key]
                if now < next_at:
                    continue
                self._retry.pop(key, None)
                if task_id == "__overview__":
                    self._pending_overview[chat_id] = now
                    continue
                if task_id == "__list__":
                    self._pending_overview[chat_id] = now
                    continue
                if attempts > 20:
                    continue
                self._pending[(chat_id, task_id)] = now
            # Timer-only updates: enough for a live clock, not spam.
            for task_id, task in tasks.items():
                if task.get("status") not in ACTIVE_STATUSES:
                    continue
                for chat_id in self._chats_for_task(task_id):
                    key = (chat_id, task_id)
                    last = self._last_render.get(key)
                    if last is None or now - last >= self.timer_interval:
                        self._pending[key] = min(self._pending.get(key, now), now)
            # Build per-chat progress snapshots once per tick.
            chat_ids = set(self._data_chats()) | {self.owner_id}
            for chat_id in chat_ids:
                for task_id, task in tasks.items():
                    key = (chat_id, task_id)
                    next_at = self._pending.get(key)
                    if next_at is None or now < next_at:
                        continue
                    last = self._last_render.get(key)
                    if last is not None and now - last < self.min_task_interval:
                        continue
                    outcome = self._render_task(chat_id, task_id, force=False)
                    if outcome in {"edited", "sent"}:
                        rendered += 1
                # Overview only when an overview was posted for this chat and it is
                # overdue; a task card alone must not spawn a second message.
                if self.store.overview_message_id(chat_id) is not None:
                    overview_next = self._pending_overview.get(chat_id)
                    last_overview = self._last_render.get((chat_id, "__overview__"))
                    due = (
                        (overview_next is not None and now >= overview_next)
                        or (last_overview is not None and now - last_overview >= 30.0)
                    )
                    if due:
                        outcome = self._render_overview(chat_id)
                        if outcome in {"edited", "sent"}:
                            rendered += 1
            # Deliver queued retries whose time came up.
            for key, (next_at, attempts) in list(self._retry.items()):
                if now >= next_at and attempts <= 20:
                    self._retry.pop(key, None)
                    chat_id, task_id = key
                    if task_id == "__overview__":
                        self._pending_overview[chat_id] = now
                    elif task_id == "__list__":
                        self._pending_overview[chat_id] = now
                    else:
                        self._pending[(chat_id, task_id)] = now
        return rendered

    def resume(self) -> int:
        """Restore cards after a controller restart (edit, or send once if lost)."""
        if not self.enabled:
            return 0
        rendered = 0
        with self._lock:
            self._drain()
            tasks = self._tasks()
            runtime, locks = self._runtime_snapshot()
            active = [
                task_id for task_id, task in tasks.items()
                if task.get("status") in ACTIVE_STATUSES
                or task.get("status") in {"planned", "patch_ready", "executed"}
            ]
            for chat_id in set(self._data_chats()) | {self.owner_id}:
                # Restore the overview if it existed or there is something to show.
                has_overview = self.store.overview_message_id(chat_id) is not None
                # Do not invent a new overview after a restart; only refresh
                # an existing one (or restore its task cards below).
                if has_overview:
                    if self._render_overview(chat_id, force=True) in {"edited", "sent"}:
                        rendered += 1
                for task_id in active[:5]:
                    message_id = self.store.task_message(chat_id, task_id)
                    outcome = self._render_task(
                        chat_id, task_id, message_id=message_id, force=True,
                    )
                    if outcome in {"edited", "sent"}:
                        rendered += 1
        return rendered

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ai-team-progress", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 — dashboard must not kill the controller
                pass
            self._stop.wait(1.0)

    def stop(self) -> None:
        self._stop.set()


def _lock_held(path: Path) -> bool | None:
    """True/False if the task lock can be probed; None when unavailable."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        descriptor = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        import fcntl
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        else:
            return False
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass