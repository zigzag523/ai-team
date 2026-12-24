"""Coordination event contract and idempotent publisher.

The durable append log is the existing ``ai_team.runtime_monitor.EventStore``
(JSONL, monotonic ids, fsync, bounded compaction).  This module adds only:

* the required event envelope and schema validation;
* safe redaction / rejection of secrets, prompts, tool arguments and
  chain-of-thought;
* an idempotency ledger so repeated deliveries of the same ``event_id`` do not
  produce duplicate work or duplicate notifications;
* per-task ``prev_event_id`` chaining and replay/dedupe for consumers.

Delivery is at-least-once with idempotent consumers: if the journal write
succeeds but the ledger update fails, a retry may append a duplicate line; the
ledger/replay layer collapses it by ``event_id``.  This is safer than dropping
an event before it is durable.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from . import leases as leases_mod
from .coordination_contracts import (
    EVENT_TYPES,
    SCHEMA_VERSION,
    SECRET_TEXT_RE,
    ContractError,
    EventEnvelope,
    PlanValidationError,
    redact_text,
)
from .runtime_monitor import EventStore

LEDGER_VERSION = 1
MAX_LEDGER_EVENTS = 20000


class EventPublicationError(RuntimeError):
    pass


def _redact_markers(text: str) -> str:
    if not isinstance(text, str):
        return text
    text = SECRET_TEXT_RE.sub("[REDACTED]", text)
    for marker in ("sk-", "sk-proj-", "ghp_", "gho_", "github_pat_", "AKIA",
                   "xoxb-", "xoxp-", "BEGIN PRIVATE KEY"):
        if marker in text:
            text = text.replace(marker, "[REDACTED]")
    return text


class _Ledger:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _default(self) -> dict[str, Any]:
        return {
            "schema_version": LEDGER_VERSION,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "seen": {},
            "last_by_task": {},
            "last_global": 0,
        }

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._default()
        except (OSError, json.JSONDecodeError):
            # Quarantine rather than erase: a corrupt ledger must not silently
            # disable idempotency.
            stamp = int(time.time())
            quarantine = self.path.with_suffix(f".corrupt-{stamp}")
            try:
                os.replace(self.path, quarantine)
            except OSError:
                pass
            return self._default()
        if not isinstance(raw, dict) or raw.get("schema_version") != LEDGER_VERSION:
            return self._default()
        seen = raw.get("seen")
        last_by_task = raw.get("last_by_task")
        return {
            "schema_version": LEDGER_VERSION,
            "updated_at": str(raw.get("updated_at") or ""),
            "seen": seen if isinstance(seen, dict) else {},
            "last_by_task": last_by_task if isinstance(last_by_task, dict) else {},
            "last_global": int(raw.get("last_global") or 0),
        }

    def _write(self, ledger: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        ledger["schema_version"] = LEDGER_VERSION
        ledger["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        temporary = self.path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(ledger, stream, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def get(self, event_id: str) -> int | None:
        with self._lock:
            ledger = self._read()
            value = ledger.get("seen", {}).get(event_id)
            return int(value) if isinstance(value, (int, str)) and str(value).isdigit() else None

    def last_for_task(self, task_id: str) -> str | None:
        with self._lock:
            ledger = self._read()
            value = ledger.get("last_by_task", {}).get(task_id)
            return str(value) if isinstance(value, str) else None

    def append(self, event_id: str, journal_id: int, *, task_id: str) -> None:
        with self._lock:
            ledger = self._read()
            seen = ledger["seen"]
            if event_id not in seen:
                seen[event_id] = int(journal_id)
                if len(seen) > MAX_LEDGER_EVENTS:
                    # Keep the most recent ids by journal id; bounded memory.
                    kept = sorted(seen.items(), key=lambda item: int(item[1]), reverse=True)
                    seen = dict(kept[:MAX_LEDGER_EVENTS])
            ledger["last_by_task"][task_id] = event_id
            ledger["last_global"] = max(int(ledger.get("last_global") or 0), int(journal_id))
            self._write(ledger)


class EventPublisher:
    """Validated, idempotent event publication over the existing journal."""

    def __init__(self, root: Path, *, directory: Path | None = None):
        self.root = Path(root).expanduser().resolve()
        # Default to the canonical TaskStore runtime journal in XDG state, not
        # inside the project tree (AGENTS.md) and shared with TaskStore events.
        runtime = (
            Path(directory).expanduser().resolve()
            if directory
            else leases_mod.orchestrator_state_dir(self.root) / "runtime"
        )
        runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.journal = EventStore(runtime)
        self.ledger = _Ledger(runtime / "coordination_events.ledger.json")

    def publish(self, envelope: EventEnvelope) -> dict[str, Any]:
        try:
            envelope.validate_or_raise()
        except ContractError as exc:
            raise EventPublicationError(str(exc)) from exc
        existing = self.ledger.get(envelope.event_id)
        if existing is not None:
            return {"event": envelope.to_dict(), "journal_id": existing, "duplicate": True}
        prev = self.ledger.last_for_task(envelope.task_id)
        updated = replace(envelope, prev_event_id=prev)
        # Re-validate after chaining (prev is a UUID string, but keep the check).
        updated.validate_or_raise()
        payload = updated.to_dict()
        try:
            event = self.journal.emit(updated.event_type, task_id=updated.task_id, payload=payload)
        except Exception as exc:  # noqa: BLE001 — surface, never silently drop
            raise EventPublicationError(f"journal write failed: {type(exc).__name__}") from exc
        self.ledger.append(updated.event_id, int(event.get("id", 0)), task_id=updated.task_id)
        return {"event": payload, "journal_id": int(event.get("id", 0)), "duplicate": False}

    def publish_safe(
        self,
        event_type: str,
        *,
        task_id: str,
        status: str,
        message: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Convenience constructor with message redaction before validation."""
        safe_message = _redact_markers(message)[:600]
        envelope = EventEnvelope.create(
            event_type,
            task_id=task_id,
            status=status,
            message=safe_message,
            **kwargs,
        )
        return self.publish(envelope)

    def _iter_journal(self, *, after_id: int = 0) -> Iterator[dict[str, Any]]:
        """Page through the journal beyond EventStore's 1000-row read cap."""
        cursor = max(0, int(after_id))
        while True:
            batch = self.journal.read_events(after_id=cursor, limit=1000)
            if not batch:
                return
            next_cursor = cursor
            for event in batch:
                raw_id = event.get("id")
                if isinstance(raw_id, bool) or not isinstance(raw_id, int):
                    continue
                if raw_id > next_cursor:
                    next_cursor = raw_id
                yield event
            if next_cursor <= cursor:
                return
            cursor = next_cursor
            if len(batch) < 1000:
                return

    def _iter_envelopes(self, *, after_id: int = 0) -> Iterator[tuple[dict[str, Any], EventEnvelope]]:
        for event in self._iter_journal(after_id=after_id):
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            envelope = _envelope_from_payload(payload)
            if envelope is None or envelope.validate():
                continue
            yield event, envelope

    def replay(self, *, after_id: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        for event, envelope in self._iter_envelopes(after_id=after_id):
            if envelope.event_id in seen:
                continue
            seen.add(envelope.event_id)
            result.append({**event, "envelope": envelope.to_dict()})
            if len(result) >= limit:
                break
        return result

    def events_for_task(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1_000_000))
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        for event, envelope in self._iter_envelopes():
            if event.get("task_id") != task_id and envelope.task_id != task_id:
                continue
            if envelope.event_id in seen:
                continue
            seen.add(envelope.event_id)
            result.append({**event, "envelope": envelope.to_dict()})
            if len(result) >= limit:
                break
        return result

    def verify_chain(self, task_id: str) -> list[str]:
        """Return broken prev_event_id links/order for a task (empty = intact)."""
        events = self.events_for_task(task_id, limit=1_000_000)
        problems: list[str] = []
        seen: set[str] = set()
        previous_id: str | None = None
        for event in events:
            envelope = event["envelope"]
            event_id = envelope["event_id"]
            actual = envelope.get("prev_event_id")
            if event_id in seen:
                problems.append(f"duplicate event id {event_id}")
                continue
            seen.add(event_id)
            if actual != previous_id:
                problems.append(
                    f"broken chain at {event_id}: expected prev={previous_id}, got {actual}"
                )
            previous_id = event_id
        return problems


# EventEnvelope has no from_dict in the contract module; add a small adapter so
# replay does not depend on a newer dataclass.
def _envelope_from_payload(payload: Mapping[str, Any]) -> EventEnvelope | None:
    allowed = {
        "schema_version", "event_id", "event_type", "task_id", "parent_task_id",
        "agent_id", "role", "stage", "timestamp", "status", "message",
        "prev_event_id", "correlation_id", "model", "provider", "data",
    }
    if not isinstance(payload, dict) or not allowed <= set(payload):
        return None
    try:
        return EventEnvelope(
            event_id=str(payload["event_id"]),
            event_type=str(payload["event_type"]),
            task_id=str(payload["task_id"]),
            parent_task_id=payload.get("parent_task_id"),
            agent_id=payload.get("agent_id"),
            role=payload.get("role"),
            stage=payload.get("stage"),
            timestamp=str(payload["timestamp"]),
            status=str(payload["status"]),
            message=str(payload.get("message", ""))[:600],
            prev_event_id=payload.get("prev_event_id"),
            correlation_id=payload.get("correlation_id"),
            schema_version=int(payload.get("schema_version", SCHEMA_VERSION)),
            model=payload.get("model"),
            provider=payload.get("provider"),
            data=payload.get("data") if isinstance(payload.get("data"), dict) else {},
        )
    except (TypeError, ValueError):
        return None


def build_event(
    event_type: str,
    *,
    task_id: str,
    parent_task_id: str | None = None,
    agent_id: str | None = None,
    role: str | None = None,
    stage: str | None = None,
    status: str,
    message: str = "",
    correlation_id: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    data: Mapping[str, Any] | None = None,
    prev_event_id: str | None = None,
    event_id: str | None = None,
) -> EventEnvelope:
    return EventEnvelope.create(
        event_type,
        task_id=task_id,
        parent_task_id=parent_task_id,
        agent_id=agent_id,
        role=role,
        stage=stage,
        status=status,
        message=message,
        correlation_id=correlation_id,
        model=model,
        provider=provider,
        data=data,
        prev_event_id=prev_event_id,
        event_id=event_id,
    )