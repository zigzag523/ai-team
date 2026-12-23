"""Telegram-safe projection of model events and status cards.

The bridge does not contain a Telegram bot token and does not perform network
I/O.  The owner injects a sender (for example, the existing Telegram controller
or a test double).  ``progress_event`` keeps this module aligned with the
neutral Progress Dashboard contract instead of reimplementing it.
"""
from __future__ import annotations

import html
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
        if key in {"cooldown_seconds", "retry_after"} and isinstance(value, (int, float)):
            value = f"{float(value):.1f}s"
        elif key == "cost_usd" and isinstance(value, (int, float)):
            value = f"${float(value):.6f}"
        parts.append(f"{key}={_escape(value)}")
    return "; ".join(parts) if parts else None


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
    else:
        lines.append(
            f"• {_escape(agent)}: {_escape(kind)} — "
            f"{_escape(payload.get('reason') or '')}"
        )
    detail = _data_line(payload.get("data") or {})
    if detail:
        lines.append(f"  {detail}")
    text = "\n".join(line for line in lines if line)
    return text[:4000]


class TelegramModelEventBridge:
    """Forward model events (and optional status cards) to an injected sender."""

    def __init__(
        self,
        sender: Callable[[str], None],
        *,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._sender = sender
        self._on_error = on_error
        self._unsubscribe = None
        self.errors = 0

    def start(self, bus: Any) -> "TelegramModelEventBridge":
        def callback(event: ModelEvent) -> None:
            try:
                self._sender(format_model_event(event))
            except Exception as exc:  # noqa: BLE001 — observer must not break runs
                self.errors += 1
                if self._on_error is not None:
                    try:
                        self._on_error(exc)
                    except Exception:
                        pass

        self._unsubscribe = bus.subscribe(callback)
        return self

    def stop(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def send_status(
        self,
        catalog: Any,
        assignments: Mapping[str, Any] | Sequence[Any] = (),
        switches: Iterable[ModelEvent] = (),
    ) -> None:
        self._sender(render_status(catalog, assignments, switches))


__all__ = ["format_model_event", "TelegramModelEventBridge"]