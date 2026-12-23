"""Model selection events and a small JSONL event bus.

Events are deliberately provider-agnostic and contain no credentials, prompts
or raw provider bodies.  The Progress Dashboard (or any Telegram bridge) can
subscribe with a callback; the same events are also appended to a JSONL file
for durable auditing and replay.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

SCHEMA_VERSION = 1

EVENT_CATALOG_UPDATED = "catalog.updated"
EVENT_MODEL_SELECTED = "model.selected"
EVENT_MODEL_SWITCHED = "model.switched"
EVENT_QUOTA_EXHAUSTED = "quota.exhausted"
EVENT_ROUTE_BLOCKED = "route.blocked"
EVENT_ROUTE_RECOVERED = "route.recovered"
EVENT_COMPLETION = "completion.completed"

MODEL_EVENT_TYPES = frozenset(
    {
        EVENT_CATALOG_UPDATED,
        EVENT_MODEL_SELECTED,
        EVENT_MODEL_SWITCHED,
        EVENT_QUOTA_EXHAUSTED,
        EVENT_ROUTE_BLOCKED,
        EVENT_ROUTE_RECOVERED,
        EVENT_COMPLETION,
    }
)


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _safe(value: Any, limit: int = 500) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return None
    return value[:limit]


@dataclass(frozen=True)
class ModelEvent:
    type: str
    ts: float
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    agent_id: str | None = None
    task_id: str | None = None
    role: str | None = None
    provider_id: str | None = None
    model_id: str | None = None
    from_provider_id: str | None = None
    from_model_id: str | None = None
    to_provider_id: str | None = None
    to_model_id: str | None = None
    reason: str | None = None
    reason_code: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "event_id": self.event_id,
            "type": self.type,
            "ts": self.ts,
            "timestamp": _utc_iso(self.ts),
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "role": self.role,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "from_provider_id": self.from_provider_id,
            "from_model_id": self.from_model_id,
            "to_provider_id": self.to_provider_id,
            "to_model_id": self.to_model_id,
            "reason": _safe(self.reason, 1000),
            "reason_code": _safe(self.reason_code, 120),
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ModelEvent":
        data = raw.get("data") if isinstance(raw.get("data"), Mapping) else {}
        return cls(
            type=str(raw.get("type") or ""),
            ts=float(raw.get("ts") or time.time()),
            event_id=str(raw.get("event_id") or uuid.uuid4().hex),
            agent_id=_safe(raw.get("agent_id"), 120),
            task_id=_safe(raw.get("task_id"), 120),
            role=_safe(raw.get("role"), 40),
            provider_id=_safe(raw.get("provider_id"), 120),
            model_id=_safe(raw.get("model_id"), 200),
            from_provider_id=_safe(raw.get("from_provider_id"), 120),
            from_model_id=_safe(raw.get("from_model_id"), 200),
            to_provider_id=_safe(raw.get("to_provider_id"), 120),
            to_model_id=_safe(raw.get("to_model_id"), 200),
            reason=_safe(raw.get("reason"), 1000),
            reason_code=_safe(raw.get("reason_code"), 120),
            data=data,
        )


class EventSink(Protocol):
    def __call__(self, event: ModelEvent) -> None:
        ...


class ModelEventBus:
    """JSONL log + in-process callbacks.

    Writes are append-only and best-effort: a full/unwritable log must not
    break an execution, but callbacks still run.  Callbacks are invoked in
    registration order and exceptions are contained.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._callbacks: list[EventSink] = []

    def subscribe(self, callback: EventSink) -> Callable[[], None]:
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

        return unsubscribe

    def emit(self, event: ModelEvent) -> ModelEvent:
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                if self.path.is_symlink():
                    raise OSError("event log must not be a symlink")
                line = json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, line.encode("utf-8"))
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass
        for callback in list(self._callbacks):
            try:
                callback(event)
            except Exception:
                # A broken observer must not fail the model execution.
                continue
        return event


def progress_event(event: ModelEvent) -> dict[str, Any]:
    """Map a model event to the neutral Progress Dashboard contract.

    GPT-2 can pass this dict to its existing dashboard event sink.  The
    contract intentionally does not import the dashboard implementation, so
    the two components stay independently testable.
    """
    base = {
        "source": "ai-team-model-manager",
        "event_id": event.event_id,
        "timestamp": _utc_iso(event.ts),
        "agent_id": event.agent_id,
        "task_id": event.task_id,
        "role": event.role,
    }
    if event.type == EVENT_MODEL_SWITCHED:
        return {
            **base,
            "event": "model_switched",
            "from_provider": event.from_provider_id,
            "from_model": event.from_model_id,
            "to_provider": event.to_provider_id,
            "to_model": event.to_model_id,
            "reason": event.reason,
            "reason_code": event.reason_code,
            "data": dict(event.data),
        }
    if event.type == EVENT_MODEL_SELECTED:
        return {
            **base,
            "event": "model_selected",
            "provider": event.provider_id,
            "model": event.model_id,
            "reason": event.reason,
            "reason_code": event.reason_code,
            "data": dict(event.data),
        }
    if event.type == EVENT_QUOTA_EXHAUSTED:
        return {
            **base,
            "event": "quota_exhausted",
            "provider": event.provider_id,
            "model": event.model_id,
            "reason": event.reason,
            "reason_code": event.reason_code,
            "data": dict(event.data),
        }
    if event.type == EVENT_ROUTE_BLOCKED:
        return {
            **base,
            "event": "route_blocked",
            "provider": event.provider_id,
            "model": event.model_id,
            "reason": event.reason,
            "reason_code": event.reason_code,
            "data": dict(event.data),
        }
    if event.type == EVENT_ROUTE_RECOVERED:
        return {
            **base,
            "event": "route_recovered",
            "provider": event.provider_id,
            "model": event.model_id,
            "reason": event.reason,
            "reason_code": event.reason_code,
            "data": dict(event.data),
        }
    if event.type == EVENT_CATALOG_UPDATED:
        return {
            **base,
            "event": "catalog_updated",
            "provider": event.provider_id,
            "reason": event.reason,
            "reason_code": event.reason_code,
            "data": dict(event.data),
        }
    return {
        **base,
        "event": event.type,
        "provider": event.provider_id,
        "model": event.model_id,
        "reason": event.reason,
        "reason_code": event.reason_code,
        "data": dict(event.data),
    }


def make_event(
    event_type: str,
    *,
    ts: float,
    agent_id: str | None = None,
    task_id: str | None = None,
    role: str | None = None,
    provider_id: str | None = None,
    model_id: str | None = None,
    from_provider_id: str | None = None,
    from_model_id: str | None = None,
    to_provider_id: str | None = None,
    to_model_id: str | None = None,
    reason: str | None = None,
    reason_code: str | None = None,
    data: Mapping[str, Any] | None = None,
) -> ModelEvent:
    return ModelEvent(
        type=event_type,
        ts=ts,
        agent_id=agent_id,
        task_id=task_id,
        role=role,
        provider_id=provider_id,
        model_id=model_id,
        from_provider_id=from_provider_id,
        from_model_id=from_model_id,
        to_provider_id=to_provider_id,
        to_model_id=to_model_id,
        reason=reason,
        reason_code=reason_code,
        data=data or {},
    )