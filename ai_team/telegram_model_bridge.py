"""Telegram-safe projection of model events and status cards.

The bridge does not contain a Telegram bot token and does not perform network
I/O.  The owner injects a sender (for example, the existing Telegram controller
or a test double).  ``progress_event`` keeps this module aligned with the
neutral Progress Dashboard contract instead of reimplementing it.
"""
from __future__ import annotations

import html
import threading
from collections import deque
from typing import Any, Callable, Iterable, Mapping, Sequence

from ai_team.model_events import ModelEvent, progress_event
from ai_team.model_report import render_status


def _escape(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _data_line(data: Mapping[str, Any]) -> str | None:
    # Only non-sensitive diagnostics are exposed.  Never dump arbitrary keys:
    # a caller must not be able to smuggle a credential through "data".
    allowed = {
        "score",
        "cost_class",
        "quota_known",
        "unverified",
        "attempts",
        "cooldown_seconds",
        "retry_after",
        "reason_code",
        "total_tokens",
        "cost_usd",
    }
    parts: list[str] = []
    for key in sorted(allowed):
        if key not in data:
            continue
        value = data[key]
        # Only scalar diagnostics are exposed; a nested mapping could smuggle
        # credentials through an otherwise allowed key.
        if not isinstance(value, (str, int, float, bool)):
            continue
        if key in {"cooldown_seconds", "retry_after"} and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = f"{float(value):.1f}s"
        elif key == "cost_usd" and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = f"${float(value):.6f}"
        parts.append(f"{key}={_escape(value)}")
    return "; ".join(parts) if parts else None


def _redact_text(text: str) -> str:
    try:
        from ai_team.secret_scan import SECRET_PATTERNS, redact_json_text

        # JSON containers and embedded JSON are not covered by SECRET_PATTERNS
        # (scalar values only), so mask the JSON shape first (#251 gap).
        text = redact_json_text(text)
        for pattern in SECRET_PATTERNS:
            text = pattern.sub("[redacted]", text)
    except Exception:
        return text
    return text


def format_model_event(event: ModelEvent) -> str:
    """Render one ModelEvent as bounded, secret-free plain text.

    The text is intentionally neutral (no raw Telegram HTML tags) so the owner's
    existing bot can choose its parse mode.
    """
    payload = progress_event(event)
    lines: list[str] = []
    kind = payload.get("event")
    agent = payload.get("agent_id") or "agent"
    if kind == "model_switched":
        lines.append(
            f"🔀 Смена модели ({_escape(agent)}): "
            f"`{_escape(payload.get('from_provider'))}/{_escape(payload.get('from_model'))}` "
            f"→ `{_escape(payload.get('to_provider'))}/{_escape(payload.get('to_model'))}`"
        )
        lines.append(
            f"Причина: {_escape(payload.get('reason') or payload.get('reason_code') or '—')}"
        )
    elif kind == "model_selected":
        lines.append(
            f"✅ Выбор модели ({_escape(agent)}): "
            f"`{_escape(payload.get('provider'))}/{_escape(payload.get('model'))}`"
        )
        lines.append(f"Причина: {_escape(payload.get('reason') or '—')}")
    elif kind == "quota_exhausted":
        lines.append(
            f"⚠ Квота исчерпана ({_escape(agent)}): "
            f"`{_escape(payload.get('provider'))}/{_escape(payload.get('model'))}`"
        )
        lines.append(f"Причина: {_escape(payload.get('reason') or '—')}")
    elif kind == "route_blocked":
        lines.append(
            f"⛔ Маршрут заблокирован ({_escape(agent)}): "
            f"`{_escape(payload.get('provider'))}/{_escape(payload.get('model'))}`"
        )
        lines.append(f"Причина: {_escape(payload.get('reason') or '—')}")
    elif kind == "route_recovered":
        lines.append(
            f"🔄 Маршрут восстановлен ({_escape(agent)}): "
            f"`{_escape(payload.get('provider'))}/{_escape(payload.get('model'))}`"
        )
    elif kind == "catalog_updated":
        lines.append(
            f"🧩 Каталог обновлён ({_escape(payload.get('provider') or '—')})"
        )
        lines.append(f"Причина: {_escape(payload.get('reason') or '—')}")
    elif kind == "completion_completed":
        lines.append(f"✅ Задача завершена ({_escape(agent)})")
        provider = payload.get("provider")
        model = payload.get("model")
        if provider or model:
            lines.append(f"Модель: `{_escape(provider)}/{_escape(model)}`")
    else:
        lines.append(
            f"• {_escape(agent)}: {_escape(kind)} — "
            f"{_escape(payload.get('reason') or '')}"
        )
    detail = _data_line(payload.get("data") or {})
    if detail:
        lines.append(f"  {detail}")
    text = _redact_text("\n".join(line for line in lines if line))
    return text[:4000]


class TelegramModelEventBridge:
    """Forward model events (and optional status cards) to an injected sender."""

    def __init__(
        self,
        sender: Callable[[str], None],
        *,
        on_error: Callable[[Exception], None] | None = None,
        max_seen_events: int = 512,
    ) -> None:
        self._sender = sender
        self._on_error = on_error
        self._unsubscribe = None
        self._lock = threading.RLock()
        self._seen: deque[str] = deque()
        self._seen_set: set[str] = set()
        self._max_seen = max(1, int(max_seen_events))
        self.errors = 0

    def _already_seen(self, event: ModelEvent) -> bool:
        event_id = str(getattr(event, "event_id", "") or "")
        if not event_id:
            return False
        with self._lock:
            if event_id in self._seen_set:
                return True
            self._seen.append(event_id)
            self._seen_set.add(event_id)
            while len(self._seen) > self._max_seen:
                old = self._seen.popleft()
                self._seen_set.discard(old)
            return False

    def _dispatch(self, text: str) -> None:
        try:
            self._sender(text)
        except Exception as exc:  # noqa: BLE001 — observer must not break runs
            with self._lock:
                self.errors += 1
            if self._on_error is not None:
                try:
                    self._on_error(exc)
                except Exception:
                    pass

    def start(self, bus: Any) -> "TelegramModelEventBridge":
        if self._unsubscribe is not None:
            self.stop()

        def callback(event: ModelEvent) -> None:
            if self._already_seen(event):
                return
            self._dispatch(format_model_event(event))

        self._unsubscribe = bus.subscribe(callback)
        return self

    def stop(self) -> None:
        with self._lock:
            unsubscribe = self._unsubscribe
            self._unsubscribe = None
        if unsubscribe is not None:
            unsubscribe()

    def send_status(
        self,
        catalog: Any,
        assignments: Mapping[str, Any] | Sequence[Any] = (),
        switches: Iterable[ModelEvent] = (),
    ) -> None:
        text = render_status(catalog, assignments, switches)
        self._dispatch(html.escape(_redact_text(text), quote=True))


__all__ = ["format_model_event", "TelegramModelEventBridge"]