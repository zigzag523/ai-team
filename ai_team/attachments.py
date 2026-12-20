#!/usr/bin/env python3
"""Private per-project image attachment store (Vision 1.0).

Design rules:
- attachments live OUTSIDE the Git worktree, under the project's XDG state
  directory (same digest isolation as TaskStore): different projects never
  share files;
- every file is sniffed by magic bytes (never trusted by declared MIME),
  size- and count-limited, written atomically with mode 600 into 700 dirs;
- symlinked parents, path traversal in ids, oversized or corrupt payloads
  are rejected (fail closed) — corrupt records are never rewritten;
- binary content and file bytes are never logged: only ids, sizes and
  sha256 leave this module;
- pending (not yet attached to a task) records are persisted so a restart
  does not lose received images;
- cleanup removes only stale attachments of tasks that are NOT active.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ai_team.task_store import TaskStore

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_ATTACHMENTS_PER_TASK = 6
MAX_ATTACHMENTS_PER_PROJECT = 300
MAX_PENDING = 6
MAX_RECORDS_FILE_BYTES = 256 * 1024
PENDING_SCHEMA_VERSION = 1
DEFAULT_RETENTION_DAYS = 14
DATA_URI_IMAGE_BYTES = 6 * 1024 * 1024  # cap for data: URIs sent to providers

ALLOWED_MIME_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{16}$")

_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


class AttachmentError(RuntimeError):
    """Attachment storage cannot honour the request; nothing is corrupted."""


def sniff_image(data: bytes) -> str | None:
    """Return the real MIME from magic bytes, or None if not an image."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    head = bytes(data[:16])
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def store_dir(root: Path) -> Path:
    base = Path(TaskStore(root).directory)
    directory = base / "attachments"
    for path in (base, directory):
        if path.is_symlink():
            raise AttachmentError("Каталог вложений не должен быть symlink.")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and stat.S_IMODE(directory.stat().st_mode) & 0o077:
        os.chmod(directory, 0o700)
    return directory


def pending_path(root: Path) -> Path:
    return store_dir(root) / "pending.json"


def _task_dir(root: Path, task_id: str) -> Path:
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise AttachmentError("Некорректный идентификатор задачи для вложений.")
    directory = store_dir(root) / task_id
    if directory.is_symlink():
        raise AttachmentError("Каталог вложений задачи не должен быть symlink.")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and stat.S_IMODE(directory.stat().st_mode) & 0o077:
        os.chmod(directory, 0o700)
    return directory


def _validate_payload(data: bytes, declared_mime: str | None) -> str:
    if not isinstance(data, (bytes, bytearray)):
        raise AttachmentError("Ожидались бинарные данные изображения.")
    data = bytes(data)
    if not data:
        raise AttachmentError("Пустое изображение.")
    if len(data) > MAX_IMAGE_BYTES:
        raise AttachmentError(
            f"Изображение больше {MAX_IMAGE_BYTES // (1024 * 1024)} МБ.")
    mime = sniff_image(data)
    if mime is None:
        raise AttachmentError("Файл не распознан как изображение (jpeg/png/webp/gif).")
    if declared_mime and declared_mime in ALLOWED_MIME_EXT and declared_mime != mime:
        raise AttachmentError(
            "Заявленный MIME-тип не совпадает с реальным содержимым файла.")
    return mime


def _count_project_attachments(root: Path) -> int:
    total = 0
    base = store_dir(root)
    for path in base.glob("*/*"):
        if path.is_file() and not path.is_symlink():
            total += 1
    return total


def save_image(
    root: Path,
    task_id: str,
    data: bytes,
    *,
    declared_mime: str | None = None,
    source: str = "telegram",
    origin: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Atomically persist one image and return its metadata record."""
    mime = _validate_payload(data, declared_mime)
    directory = _task_dir(root, task_id)
    existing = [p for p in directory.glob("*") if p.is_file() and not p.is_symlink()]
    if len(existing) >= MAX_ATTACHMENTS_PER_TASK:
        raise AttachmentError(
            f"Достигнут лимит изображений на задачу ({MAX_ATTACHMENTS_PER_TASK}).")
    if task_id != "staging" and _count_project_attachments(root) >= MAX_ATTACHMENTS_PER_PROJECT:
        raise AttachmentError("Достигнут общий лимит вложений проекта.")
    attachment_id = secrets.token_hex(8)
    extension = ALLOWED_MIME_EXT[mime]
    final_path = directory / f"{attachment_id}.{extension}"
    fd, temp_name = tempfile.mkstemp(prefix=".attach-", dir=str(directory))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, final_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    record = {
        "id": attachment_id,
        "task_id": task_id,
        "mime": mime,
        "ext": extension,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "path": f"attachments/{task_id}/{attachment_id}.{extension}",
        "source": str(source)[:40],
        "origin": str(origin)[:120] if origin else None,
        "note": str(note)[:120] if note else None,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    return record


def attachment_file(root: Path, task_id: str, attachment_id: str) -> Path:
    if not ATTACHMENT_ID_RE.fullmatch(str(attachment_id)):
        raise AttachmentError("Некорректный ID вложения.")
    directory = _task_dir(root, task_id)
    matches = list(directory.glob(f"{attachment_id}.*"))
    if len(matches) != 1:
        raise AttachmentError("Вложение не найдено.")
    path = matches[0]
    if path.is_symlink() or not path.is_file():
        raise AttachmentError("Файл вложения недоступен или является ссылкой.")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        os.chmod(path, 0o600)
    return path


def load_image(root: Path, task_id: str, attachment_id: str,
               *, expected: dict[str, Any] | None = None) -> bytes:
    """Read an attachment back with integrity and content re-validation."""
    path = attachment_file(root, task_id, attachment_id)
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise AttachmentError("Файл вложения повреждён (слишком большой).")
    data = path.read_bytes()
    mime = sniff_image(data)
    if mime is None:
        raise AttachmentError("Файл вложения повреждён (не изображение).")
    if expected:
        if expected.get("mime") and expected["mime"] != mime:
            raise AttachmentError("MIME вложения не совпадает с записью.")
        digest = hashlib.sha256(data).hexdigest()
        if expected.get("sha256") and expected["sha256"] != digest:
            raise AttachmentError("Контрольная сумма вложения не совпадает.")
    return data


def list_task_records(root: Path, task_id: str) -> list[dict[str, Any]]:
    directory = _task_dir(root, task_id)
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        mime = sniff_image(path.read_bytes()[:16])
        records.append({
            "id": path.stem,
            "task_id": task_id,
            "mime": mime,
            "ext": path.suffix.lstrip("."),
            "bytes": path.stat().st_size,
            "path": f"attachments/{task_id}/{path.name}",
        })
    return records


def rehome_record(root: Path, record: dict[str, Any], new_task_id: str) -> dict[str, Any]:
    """Move a staging attachment into a real task directory (same volume)."""
    old_id = str(record.get("id") or "")
    if not ATTACHMENT_ID_RE.fullmatch(old_id):
        raise AttachmentError("Некорректный ID вложения при переносе.")
    source = attachment_file(root, str(record.get("task_id") or "staging"), old_id)
    target_dir = _task_dir(root, new_task_id)
    target = target_dir / source.name
    if target.exists():
        raise AttachmentError("Файл вложения уже существует в задаче.")
    os.replace(source, target)
    updated = dict(record)
    updated["task_id"] = new_task_id
    updated["path"] = f"attachments/{new_task_id}/{source.name}"
    return updated


# ── Pending (not yet attached to a task) ───────────────────────────────

def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".attach-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def load_pending(root: Path) -> list[dict[str, Any]]:
    path = pending_path(root)
    if not path.exists():
        return []
    if path.is_symlink():
        raise AttachmentError("Файл отложенных вложений не должен быть symlink.")
    if path.stat().st_size > MAX_RECORDS_FILE_BYTES:
        raise AttachmentError("Файл отложенных вложений подозрительно большой.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AttachmentError("Файл отложенных вложений повреждён.") from exc
    if not isinstance(data, dict) or data.get("schema_version") != PENDING_SCHEMA_VERSION:
        raise AttachmentError("Неизвестная схема отложенных вложений.")
    items = data.get("items")
    if not isinstance(items, list) or len(items) > MAX_PENDING:
        raise AttachmentError("Некорректный список отложенных вложений.")
    for item in items:
        if (not isinstance(item, dict)
                or not ATTACHMENT_ID_RE.fullmatch(str(item.get("id") or ""))
                or not isinstance(item.get("path"), str)
                or ".." in Path(item["path"]).parts
                or Path(item["path"]).is_absolute()):
            raise AttachmentError("Некорректная запись отложенного вложения.")
    return [dict(item) for item in items]


def save_pending(root: Path, items: list[dict[str, Any]]) -> None:
    if not isinstance(items, list) or len(items) > MAX_PENDING:
        raise AttachmentError("Слишком много отложенных вложений.")
    _atomic_write_json(pending_path(root), {
        "schema_version": PENDING_SCHEMA_VERSION,
        "items": [dict(item) for item in items],
    })


def clear_pending(root: Path) -> None:
    path = pending_path(root)
    if path.exists() and not path.is_symlink():
        path.unlink()


# ── Router integration ─────────────────────────────────────────────────

def image_part(root: Path, task_id: str, attachment_id: str) -> dict[str, Any]:
    """Unified-contract content part with a base64 data URI for the Router."""
    data = load_image(root, task_id, attachment_id)
    if len(data) > DATA_URI_IMAGE_BYTES:
        raise AttachmentError("Изображение слишком большое для отправки модели.")
    mime = sniff_image(data)
    encoded = base64.b64encode(data).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{mime};base64,{encoded}"},
    }


# ── Cleanup ────────────────────────────────────────────────────────────

def pending_file(root: Path, record: Mapping[str, Any]) -> Path:
    """Resolve the staging file of a pending record (id + task dir validated)."""
    if not isinstance(record, dict):
        raise AttachmentError("Повреждённая запись отложенного вложения.")
    attachment_id = str(record.get("id") or "")
    task_id = str(record.get("task_id") or "")
    if not ATTACHMENT_ID_RE.fullmatch(attachment_id) or task_id != "staging":
        raise AttachmentError("Повреждённая запись отложенного вложения.")
    path = attachment_file(root, "staging", attachment_id)
    if path.is_symlink():
        raise AttachmentError("Отложенное вложение — symlink; отказ.")
    return path


def discard_pending(root: Path) -> int:
    """Explicitly discard pending images (owner cancelled the instruction).

    Only touches staging files listed in pending.json — never task files.
    Returns the number of deleted files.
    """
    removed = 0
    for record in load_pending(root):
        try:
            pending_file(root, record).unlink()
            removed += 1
        except (OSError, AttachmentError):
            continue
    clear_pending(root)
    return removed


# ── Cleanup ────────────────────────────────────────────────────────────
def cleanup(
    root: Path,
    *,
    keep_task_ids: Iterable[str] = (),
    older_than_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Delete stale attachments; active tasks' files are never touched."""
    keep = {str(item) for item in keep_task_ids}
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=max(0, older_than_days))
    base = store_dir(root)
    removed = 0
    for task_dir in sorted(base.iterdir()):
        if not task_dir.is_dir() or task_dir.is_symlink():
            continue
        # Staging holds images awaiting the owner's instruction; cleanup must
        # never delete them (they are not yet referenced by a task record).
        if task_dir.name == "staging" or task_dir.name in keep:
            continue
        for path in sorted(task_dir.iterdir()):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if mtime >= cutoff:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
        try:
            next(task_dir.iterdir())
        except StopIteration:
            try:
                task_dir.rmdir()
            except OSError:
                pass
            continue
        except OSError:
            continue
    return removed
