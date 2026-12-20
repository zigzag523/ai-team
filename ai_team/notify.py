"""Deduplicated Telegram notifications for AI Team autonomy events.

Design rules (AUTONOMY 3.0 §8):

- never spam: every event type has a persistent minimum interval, and callers
  that need per-item precision can pass ``min_interval=0`` and deduplicate by
  item themselves (the Dispatcher does this for task alerts);
- never fail the caller: delivery problems are logged locally and swallowed;
- never leak secrets: texts are built by callers from status data only, and the
  Telegram layer redacts before sending.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

from ai_team.supervision import SupervisionError, should_notify, time_now

Sender = Callable[[str, str], None]  # (event, text)


class Notifier:
    """Sends autonomy events to the configured Telegram owner (or stdout)."""

    def __init__(self, root: Path, sender: Sender | None = None,
                 now: Callable[[], float] | None = None):
        self.root = root.expanduser().resolve()
        self._sender = sender
        self._now = now if now is not None else time_now
        self._default_sender: Sender | None = None
        self._default_resolved = False

    def _resolve_sender(self) -> Sender | None:
        if self._sender is not None:
            return self._sender
        if self._default_resolved:
            return self._default_sender
        self._default_resolved = True
        try:
            from ai_team.telegram_controller import TelegramAPI, load_config
            token, owner_id = load_config()
            api = TelegramAPI(token)

            def _send(event: str, text: str) -> None:  # noqa: ARG001
                api.send(owner_id, text, None)

            self._default_sender = _send
        except Exception:  # noqa: BLE001 — no config / no network: stay offline-safe
            self._default_sender = None
        return self._default_sender

    def send(self, event: str, text: str,
             min_interval: float | None = None) -> bool:
        """Send *event* unless deduplicated; returns True only when delivered.

        Deduplication stamps written by ``should_notify`` are rolled back when
        delivery raises so a Telegram/network outage does not silently suppress
        a crash alert once connectivity returns.
        """
        stamp_now = self._now()
        reserved = False
        try:
            if not should_notify(self.root, event, stamp_now, min_interval):
                return False
            reserved = True
        except SupervisionError:
            # Broken dedup state must not swallow a critical alert.
            pass
        sender = self._resolve_sender()
        if sender is None:
            if reserved:
                try:
                    from ai_team.supervision import _rollback_undelivered_notification
                    _rollback_undelivered_notification(self.root, event, stamp_now)
                except Exception:  # noqa: BLE001
                    pass
            print(f"[уведомление:{event}] {text}", file=sys.stderr)
            return False
        try:
            sender(event, text)
            return True
        except Exception as exc:  # noqa: BLE001
            if reserved:
                try:
                    from ai_team.supervision import _rollback_undelivered_notification
                    _rollback_undelivered_notification(self.root, event, stamp_now)
                except Exception:  # noqa: BLE001
                    pass
            print(f"[уведомление:{event}] не доставлено: {type(exc).__name__}",
                  file=sys.stderr)
            return False


def default_notifier(root: Path) -> Notifier:
    return Notifier(root)


__all__ = ["Notifier", "default_notifier", "Sender", "Any"]
