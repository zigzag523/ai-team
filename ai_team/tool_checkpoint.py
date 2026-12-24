"""Durable, secret-scrubbed checkpoints for tool-loop iterations.

The checkpoint is intentionally small and partial: it stores the conversation
needed to continue, completed tool-call metadata, counters and a digest. It is
not a general-purpose event log and never writes secrets in clear text.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ai_team.secret_scan import SECRET_PATTERNS

CHECKPOINT_SCHEMA_VERSION = 1
MAX_MESSAGE_CONTENT_CHARS = 200_000
MAX_CHECKPOINT_BYTES = 1_500_000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def scrub_text(value: str) -> str:
    """Redact obvious credential-shaped text without truncating content."""
    if not isinstance(value, str):
        return value
    for pattern in SECRET_PATTERNS:
        value = pattern.sub("[секрет скрыт]", value)
    return value


def _scrub_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        return "[обрезано: глубина]"
    if isinstance(value, str):
        return scrub_text(value)[:MAX_MESSAGE_CONTENT_CHARS]
    if isinstance(value, dict):
        return {
            str(key): _scrub_value(item, depth=depth + 1)
            for key, item in list(value.items())[:200]
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item, depth=depth + 1) for item in list(value)[:200]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_text(str(value))[:MAX_MESSAGE_CONTENT_CHARS]


def _digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _safe_key(key: Mapping[str, Any] | None) -> str:
    if not key:
        return "nocheckpoint"
    raw = json.dumps(dict(key), ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


class CheckpointTooLarge(OSError):
    """Checkpoint payload exceeds the configured hard limit."""


class ToolCheckpointStore:
    """One atomic checkpoint per task/snapshot/role/stage key."""

    def __init__(self, runtime_dir: Path, *, task_id: str, snapshot_id: str,
                 role: str, stage: str) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.key = {
            "task_id": str(task_id),
            "snapshot_id": str(snapshot_id),
            "role": str(role),
            "stage": str(stage),
        }
        self.path = self.runtime_dir / "tool-checkpoints" / f"{_safe_key(self.key)}.json"

    def _base(self) -> dict[str, Any]:
        return {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "key": dict(self.key),
            "created_at": _now(),
            "updated_at": _now(),
        }

    def save(self, *, iteration: int, status: str, messages: Sequence[Mapping[str, Any]],
             completed_calls: Sequence[Mapping[str, Any]], input_tokens: int,
             output_tokens: int, tool_calls_made: int, final_text: str = "",
             reason: str = "") -> dict[str, Any]:
        if status not in {"executing", "in_flight", "final", "limit", "cancelled"}:
            raise ValueError(f"Недопустимый статус checkpoint: {status}")
        payload = self._base()
        payload.update({
            "iteration": int(iteration),
            "status": status,
            "messages": [_scrub_value(dict(item)) for item in messages],
            "completed_calls": [_scrub_value(dict(item)) for item in completed_calls],
            "input_tokens": max(0, int(input_tokens)),
            "output_tokens": max(0, int(output_tokens)),
            "tool_calls_made": max(0, int(tool_calls_made)),
            "final_text": scrub_text(final_text)[:MAX_MESSAGE_CONTENT_CHARS],
            "reason": scrub_text(reason)[:500],
        })
        payload["digest"] = _digest(payload)
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) > MAX_CHECKPOINT_BYTES:
            raise CheckpointTooLarge(
                f"Checkpoint exceeds MAX_CHECKPOINT_BYTES={MAX_CHECKPOINT_BYTES}: "
                f"{len(encoded)} bytes"
            )
        self.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(prefix=".checkpoint-", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(encoded.decode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        return payload

    def load(self) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        try:
            if self.path.stat().st_size > MAX_CHECKPOINT_BYTES:
                return None
            raw = self.path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("schema_version") != CHECKPOINT_SCHEMA_VERSION:
            return None
        if payload.get("key") != self.key:
            return None
        digest = payload.pop("digest", None)
        if not isinstance(digest, str) or _digest(payload) != digest:
            return None
        if not isinstance(payload.get("messages"), list):
            return None
        if not isinstance(payload.get("completed_calls"), list):
            return None
        if payload.get("status") not in {"executing", "in_flight", "final", "limit", "cancelled"}:
            return None
        return payload

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass