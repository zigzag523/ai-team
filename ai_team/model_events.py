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
    try:
        return datetime.fromtimestamp(_safe_ts(epoch), timezone.utc).isoformat(
            timespec="seconds"
        )
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _safe(value: Any, limit: int = 500) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return None
    value = value[:limit]
    if _secret_like(value):
        return "[redacted]"
    return value


_SENSITIVE_KEYS = frozenset({
    "api_key", "apikey", "api_key_env", "authorization", "proxy-authorization",
    "cookie", "set-cookie", "x-api-key", "x-goog-api-key", "password",
    "passwd", "secret", "client_secret", "token", "access_token",
    "refresh_token", "id_token", "private_key", "credentials",
    "prompt", "system_prompt", "messages", "content", "body", "headers",
    "request_body", "response_body", "raw_response",
})


def _secret_like(text: str) -> bool:
    try:
        from ai_team.secret_scan import contains_secret_like_text

        return contains_secret_like_text(text)
    except Exception:
        return False


def _sanitize_key(key: Any) -> str | None:
    if not isinstance(key, str):
        return None
    cleaned = key.strip()
    if not cleaned or len(cleaned) > 80 or any(ord(ch) < 32 for ch in cleaned):
        return None
    lowered = cleaned.lower()
    if lowered in _SENSITIVE_KEYS:
        return None
    if any(part in lowered for part in ("secret", "password", "credential", "private_key")):
        return None
    if lowered.endswith("_key") or lowered.endswith("_token") or lowered.endswith("_prompt"):
        return None
    return cleaned


def _sanitize_data(value: Any, *, depth: int = 0, items: int = 0) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) <= 10**15 else None
    if isinstance(value, float):
        import math

        return round(value, 6) if math.isfinite(value) else None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or any(ord(ch) < 32 for ch in cleaned):
            return None
        if _secret_like(cleaned):
            return "[redacted]"
        return cleaned[:500]
    if depth >= 3 or items >= 40:
        return None
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in list(value.items())[:40]:
            safe_key = _sanitize_key(key)
            if safe_key is None:
                continue
            cleaned = _sanitize_data(item, depth=depth + 1, items=len(result))
            if cleaned is not None:
                result[safe_key] = cleaned
        return result
    if isinstance(value, (list, tuple)):
        result_list = []
        for item in list(value)[:40]:
            cleaned = _sanitize_data(item, depth=depth + 1, items=len(result_list))
            if cleaned is not None:
                result_list.append(cleaned)
        return result_list
    return None


def _safe_ts(value: Any) -> float:
    import math

    try:
        number = float(value)
    except (TypeError, ValueError):
        return time.time()
    if not math.isfinite(number):
        return time.time()
    return number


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

    def safe_data(self) -> dict[str, Any]:
        cleaned = _sanitize_data(self.data)
        return cleaned if isinstance(cleaned, dict) else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "event_id": self.event_id,
            "type": self.type,
            "ts": _safe_ts(self.ts),
            "timestamp": _utc_iso(self.ts),
            "agent_id": _safe(self.agent_id, 120),
            "task_id": _safe(self.task_id, 120),
            "role": _safe(self.role, 40),
            "provider_id": _safe(self.provider_id, 120),
            "model_id": _safe(self.model_id, 200),
            "from_provider_id": _safe(self.from_provider_id, 120),
            "from_model_id": _safe(self.from_model_id, 200),
            "to_provider_id": _safe(self.to_provider_id, 120),
            "to_model_id": _safe(self.to_model_id, 200),
            "reason": _safe(self.reason, 1000),
            "reason_code": _safe(self.reason_code, 120),
            "data": self.safe_data(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ModelEvent":
        if not isinstance(raw, Mapping):
            raw = {}
        raw_data = raw.get("data")
        data = _sanitize_data(raw_data) if isinstance(raw_data, Mapping) else {}
        event_type = _safe(raw.get("type"), 80) or ""
        event_id = _safe(raw.get("event_id"), 80) or uuid.uuid4().hex
        return cls(
            type=event_type,
            ts=_safe_ts(raw.get("ts")),
            event_id=event_id,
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
            data=data if isinstance(data, dict) else {},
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
        with self._lock:
            self._callbacks.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    self._callbacks.remove(callback)
                except ValueError:
                    pass

        return unsubscribe

    def emit(self, event: ModelEvent) -> ModelEvent:
        if self.path is not None:
            try:
                with self._lock:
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
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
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
    reason = _safe(event.reason, 1000)
    reason_code = _safe(event.reason_code, 120)
    provider = _safe(event.provider_id, 120)
    model = _safe(event.model_id, 200)
    from_provider = _safe(event.from_provider_id, 120)
    from_model = _safe(event.from_model_id, 200)
    to_provider = _safe(event.to_provider_id, 120)
    to_model = _safe(event.to_model_id, 200)
    base = {
        "source": "ai-team-model-manager",
        "event_id": event.event_id,
        "timestamp": _utc_iso(event.ts),
        "agent_id": _safe(event.agent_id, 120),
        "task_id": _safe(event.task_id, 120),
        "role": _safe(event.role, 40),
    }
    payload = {
        **base,
        "event": event.type,
        "provider": provider,
        "model": model,
        "reason": reason,
        "reason_code": reason_code,
        "data": event.safe_data(),
    }
    if event.type == EVENT_MODEL_SWITCHED:
        payload.update({
            "event": "model_switched",
            "from_provider": from_provider,
            "from_model": from_model,
            "to_provider": to_provider,
            "to_model": to_model,
        })
    elif event.type == EVENT_MODEL_SELECTED:
        payload.update({"event": "model_selected"})
    elif event.type == EVENT_QUOTA_EXHAUSTED:
        payload.update({"event": "quota_exhausted"})
    elif event.type == EVENT_ROUTE_BLOCKED:
        payload.update({"event": "route_blocked"})
    elif event.type == EVENT_ROUTE_RECOVERED:
        payload.update({"event": "route_recovered"})
    elif event.type == EVENT_CATALOG_UPDATED:
        payload.update({"event": "catalog_updated"})
    elif event.type == EVENT_COMPLETION:
        payload.update({"event": "completion_completed"})
    elif event.type == EVENT_MODEL_SWITCHED:
        payload.update({"event": "model_switched"})
    if event.type == EVENT_CATALOG_UPDATED:
        payload.pop("model", None)
    if event.type == EVENT_MODEL_SWITCHED:
        payload.pop("provider", None)
        payload.pop("model", None)
    return payload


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