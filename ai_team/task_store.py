"""Transactional, project-scoped persistence for AI Team tasks."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ai_team.secret_scan import contains_secret_like_text

SCHEMA_VERSION = 1
MAX_TASK_CHARS = 50_000
MAX_TASK_FILE_BYTES = 2 * 1024 * 1024
MAX_HISTORY_EVENTS = 100
TASK_ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")
TASK_STATUSES = frozenset({
    "created", "planning", "planned", "executing", "executed", "reviewing",
    "reviewed", "changes_required", "review_incomplete", "execution_failed",
    "review_failed", "plan_failed", "quota_paused", "router_paused",
    "interrupted", "patch_ready", "cancelled",
})
TASK_MODES = frozenset({"auto", "codex", "router"})
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"(?i)\b(?:[A-Z0-9_-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|SECRET|PASSWORD|PRIVATE[_-]?KEY|COOKIE)[A-Z0-9_-]*)\s*[:=]\s*['\"]?[^\s'\"]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


class TaskStoreError(RuntimeError):
    """Base error for invalid or unavailable task state."""


class TaskConflictError(TaskStoreError):
    """The task was updated by another process after it was loaded."""


class TaskCorruptError(TaskStoreError):
    """The persisted record failed schema or identity validation."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _state_directory(root: Path) -> Path:
    project = root.expanduser().resolve()
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    team = base / "ai-team"
    orchestrator = team / "orchestrator"
    digest = hashlib.sha256(str(project).encode("utf-8")).hexdigest()[:20]
    directory = orchestrator / digest
    for path in (team, orchestrator, directory):
        if path.is_symlink():
            raise TaskStoreError("Каталог состояния задач не должен быть symlink.")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
    return directory


def _git_head_commit(root: Path) -> str | None:
    """Return the immutable current commit, or None for non-Git/unborn projects."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"],
            text=True, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    commit = proc.stdout.strip().lower()
    return commit if re.fullmatch(r"[0-9a-f]{40,64}", commit) else None


def _secret_like(value: str) -> bool:
    # Shared canonical detector (#165) plus the local legacy patterns.
    return contains_secret_like_text(value) or any(
        pattern.search(value) for pattern in _SECRET_PATTERNS
    )


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and TASK_ID_PATTERN.fullmatch(value) is not None


class TaskStore:
    """Single source of truth shared by the CLI orchestrator and Telegram."""

    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        if not self.root.is_dir():
            raise TaskStoreError("Корень проекта для хранилища задач недоступен.")
        self.directory = _state_directory(self.root)
        self.last_list_errors: list[tuple[str, str]] = []

    def task_path(self, task_id: str) -> Path:
        if not _valid_id(task_id):
            raise TaskStoreError("Некорректный ID задачи.")
        return self.directory / f"{task_id}.json"

    def _validate(self, value: Any, expected_id: str | None = None) -> dict[str, Any]:
        if not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION:
            raise TaskCorruptError("Неизвестная схема файла задачи; файл не изменён.")
        task_id = value.get("id")
        if not _valid_id(task_id) or (expected_id is not None and task_id != expected_id):
            raise TaskCorruptError("ID задачи не совпадает с именем файла.")
        title, request, status = value.get("title"), value.get("request"), value.get("status")
        if not isinstance(title, str) or not 1 <= len(title) <= 200:
            raise TaskCorruptError("В записи задачи некорректное название.")
        if not isinstance(request, str) or not request.strip() or len(request) > MAX_TASK_CHARS:
            raise TaskCorruptError("В записи задачи некорректный текст запроса.")
        if not isinstance(status, str) or status not in TASK_STATUSES:
            raise TaskCorruptError("В записи задачи неизвестный статус.")
        pipeline_complete = value.get("auto_pipeline_complete", False)
        auto_pipeline = value.get("auto_pipeline", False)
        isolate = value.get("isolate", False)
        planner_mode = value.get("planner_mode", "auto")
        reviewer_mode = value.get("reviewer_mode", "auto")
        repair_cycles = value.get("repair_cycles", 0)
        pause_requested = value.get("pause_requested", False)
        if type(pipeline_complete) is not bool or type(auto_pipeline) is not bool or type(isolate) is not bool:
            raise TaskCorruptError("В записи задачи некорректные флаги автопроцесса/изоляции.")
        if type(pause_requested) is not bool:
            raise TaskCorruptError("В записи задачи некорректный флаг запроса паузы.")
        if (
            not isinstance(planner_mode, str) or planner_mode not in TASK_MODES
            or not isinstance(reviewer_mode, str) or reviewer_mode not in TASK_MODES
        ):
            raise TaskCorruptError("В записи задачи указан неизвестный режим planner/reviewer.")
        if type(repair_cycles) is not int or not 0 <= repair_cycles <= 100:
            raise TaskCorruptError("В записи задачи некорректное число циклов исправления.")
        # AUTONOMY 2.0 (O3): bounded, optional instrumental-context metadata.
        for field_name in ("plan_research", "execution_research"):
            meta = value.get(field_name)
            if meta is None:
                continue
            if not isinstance(meta, dict) or not isinstance(meta.get("status", ""), str):
                raise TaskCorruptError(
                    f"В записи задачи некорректные метаданные {field_name}.")
            try:
                encoded = json.dumps(meta, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise TaskCorruptError(
                    f"В записи задачи несериализуемые метаданные {field_name}.") from exc
            if len(encoded) > 40_000:
                raise TaskCorruptError(
                    f"Слишком большие метаданные {field_name} в записи задачи.")
            text = meta.get("text")
            if text is not None and (not isinstance(text, str) or len(text) > 20_000):
                raise TaskCorruptError(
                    f"В записи задачи некорректный текст {field_name}.")
        # AUTONOMOUS QUALITY ENGINE (A4): bounded quality-stage metadata.
        tester_status = value.get("tester_status")
        if tester_status is not None and tester_status not in (
            "pass", "fail", "unavailable", "error", "incomplete"
        ):
            raise TaskCorruptError("В записи задачи неизвестный tester_status.")
        for field_name, limit in (
            ("tester_report", 12_000), ("tester_reason", 600),
            ("review_reason", 600),
        ):
            field_value = value.get(field_name)
            if field_value is not None and (
                not isinstance(field_value, str) or len(field_value) > limit
            ):
                raise TaskCorruptError(
                    f"В записи задачи некорректное поле {field_name}.")
        tester_checks = value.get("tester_checks")
        if tester_checks is not None:
            if not isinstance(tester_checks, list) or len(tester_checks) > 50:
                raise TaskCorruptError(
                    "В записи задачи некорректный tester_checks.")
            for entry in tester_checks:
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("name", ""), str)
                    or len(str(entry.get("name", ""))) > 300
                    or len(str(entry.get("result", ""))) > 30
                ):
                    raise TaskCorruptError(
                        "В записи задачи некорректный элемент tester_checks.")
        tester_findings = value.get("tester_findings")
        if tester_findings is not None:
            if not isinstance(tester_findings, list) or len(tester_findings) > 20:
                raise TaskCorruptError(
                    "В записи задачи некорректный tester_findings.")
            try:
                encoded = json.dumps(tester_findings, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise TaskCorruptError(
                    "В записи задачи несериализуемые tester_findings.") from exc
            if len(encoded) > 30_000:
                raise TaskCorruptError(
                    "Слишком большие tester_findings в записи задачи.")
            for entry in tester_findings:
                if not isinstance(entry, dict):
                    raise TaskCorruptError(
                        "В записи задачи элемент tester_findings не объект.")
                for key in ("file", "location", "error", "check", "expected"):
                    if key in entry and (
                        not isinstance(entry[key], str) or len(entry[key]) > 1000
                    ):
                        raise TaskCorruptError(
                            f"В записи задачи некорректное поле {key} в tester_findings.")
        tester_files = value.get("tester_files")
        if tester_files is not None and (
            not isinstance(tester_files, list) or len(tester_files) > 200
            or any(not isinstance(p, str) or len(p) > 400 for p in tester_files)
        ):
            raise TaskCorruptError("В записи задачи некорректный tester_files.")
        for field_name in ("tester_snapshot", "review_snapshot"):
            snapshot = value.get(field_name)
            if snapshot is None:
                continue
            if not isinstance(snapshot, dict):
                raise TaskCorruptError(
                    f"В записи задачи некорректный {field_name}.")
            try:
                encoded = json.dumps(snapshot, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise TaskCorruptError(
                    f"В записи задачи несериализуемый {field_name}.") from exc
            if len(encoded) > 30_000:
                raise TaskCorruptError(
                    f"Слишком больший {field_name} в записи задачи.")
        revision = value.get("revision", 0)
        if type(revision) is not int or revision < 0:
            raise TaskCorruptError("В записи задачи некорректная ревизия.")
        recorded_root = value.get("project_root")
        if recorded_root is not None:
            if not isinstance(recorded_root, str):
                raise TaskCorruptError("В записи задачи некорректный корень проекта.")
            try:
                if Path(recorded_root).expanduser().resolve() != self.root:
                    raise TaskCorruptError("Задача принадлежит другому Git-проекту.")
            except (OSError, RuntimeError):
                raise TaskCorruptError("В записи задачи некорректный корень проекта.") from None
        baseline_commit = value.get("baseline_commit")
        if baseline_commit is not None and (
            not isinstance(baseline_commit, str)
            or re.fullmatch(r"[0-9a-f]{40,64}", baseline_commit) is None
        ):
            raise TaskCorruptError("В записи задачи некорректный baseline commit.")
        attachments = value.get("attachments", [])
        if not isinstance(attachments, list) or len(attachments) > 6:
            raise TaskCorruptError("В записи задачи повреждён список вложений.")
        for attachment in attachments:
            path_value = attachment.get("path") if isinstance(attachment, dict) else None
            if (
                not isinstance(attachment, dict)
                or not isinstance(attachment.get("id"), str)
                or re.fullmatch(r"[0-9a-f]{16}", attachment.get("id") or "") is None
                or not isinstance(path_value, str)
                or not path_value
                or Path(path_value).is_absolute()
                or ".." in Path(path_value).parts
                or not isinstance(attachment.get("mime"), str)
                or not 1 <= len(attachment.get("mime") or "") <= 40
                or (attachment.get("bytes") is not None
                    and (isinstance(attachment.get("bytes"), bool)
                         or not isinstance(attachment.get("bytes"), int)
                         or attachment.get("bytes") < 0))
            ):
                raise TaskCorruptError("В записи задачи некорректное вложение.")
        history = value.get("history", [])
        if not isinstance(history, list) or len(history) > MAX_HISTORY_EVENTS:
            raise TaskCorruptError("В записи задачи повреждена история переходов.")
        for event in history:
            if not isinstance(event, dict):
                raise TaskCorruptError("В записи задачи повреждена история переходов.")
            previous, following = event.get("from"), event.get("to")
            if (type(event.get("revision")) is not int or event["revision"] < 1
                    or not isinstance(following, str) or following not in TASK_STATUSES
                    or (previous is not None and (not isinstance(previous, str) or previous not in TASK_STATUSES))
                    or not isinstance(event.get("at"), str)):
                raise TaskCorruptError("В записи задачи повреждена история переходов.")
        worktree = value.get("worktree")
        if worktree is not None:
            required_worktree_fields = {
                "schema_version", "state", "task_id", "project_root", "path",
                "branch", "base_commit", "updated_at", "issue",
            }
            if not isinstance(worktree, dict) or set(worktree) != required_worktree_fields:
                raise TaskCorruptError("В записи задачи повреждено состояние Git worktree.")
            if (
                type(worktree.get("schema_version")) is not int
                or worktree["schema_version"] != 1
                or worktree.get("task_id") != task_id
                or worktree.get("project_root") != str(self.root)
                or not isinstance(worktree.get("state"), str)
                or worktree["state"] not in {"creating", "ready", "needs_review"}
                or worktree.get("branch") != "ai-team/task-" + task_id
                or not isinstance(worktree.get("base_commit"), str)
                or re.fullmatch(r"[0-9a-f]{40,64}", worktree["base_commit"]) is None
                or not isinstance(worktree.get("path"), str)
                or not Path(worktree["path"]).is_absolute()
                or chr(0) in worktree["path"]
                or os.path.normpath(worktree["path"]) != worktree["path"]
                or not isinstance(worktree.get("updated_at"), str)
                or not 1 <= len(worktree["updated_at"]) <= 64
                or (
                    worktree.get("issue") is not None
                    and (
                        not isinstance(worktree.get("issue"), str)
                        or worktree["issue"] not in {
                            "worktree_unverifiable", "identity_mismatch", "head_mismatch",
                            "unexpected_changes", "unexpected_task_state",
                        }
                    )
                )
                or (worktree["state"] == "needs_review" and worktree.get("issue") is None)
                or (worktree["state"] != "needs_review" and worktree.get("issue") is not None)
            ):
                raise TaskCorruptError("В записи задачи некорректны идентификаторы Git worktree.")
            try:
                recorded_at = datetime.fromisoformat(worktree["updated_at"].replace("Z", "+00:00"))
                if recorded_at.tzinfo is None:
                    raise ValueError("timezone required")
            except ValueError:
                raise TaskCorruptError("В записи задачи некорректное время состояния Git worktree.") from None
        result = dict(value)
        # Discard legacy performance telemetry; it is outside the autonomous core.
        result.pop("stage_metrics", None)
        result["revision"] = revision
        result["history"] = list(history)
        result["auto_pipeline_complete"] = pipeline_complete
        result["pause_requested"] = pause_requested
        result["auto_pipeline"] = auto_pipeline
        result["isolate"] = isolate
        result["planner_mode"] = planner_mode
        result["reviewer_mode"] = reviewer_mode
        result["repair_cycles"] = repair_cycles
        return result

    def _read_path(self, path: Path, expected_id: str) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file():
            raise TaskStoreError("Задача не найдена или её файл недоступен.")
        try:
            if path.stat().st_size > MAX_TASK_FILE_BYTES:
                raise TaskStoreError("Файл задачи превышает допустимый размер.")
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raise TaskCorruptError("Файл задачи повреждён или недоступен.") from None
        return self._validate(value, expected_id)

    @contextmanager
    def _write_lock(self, task_id: str) -> Iterator[None]:
        path = self.directory / f".task-{task_id}.write.lock"
        if path.is_symlink():
            raise TaskStoreError("Файл блокировки записи задачи не должен быть symlink.")
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError:
            raise TaskStoreError("Не удалось открыть блокировку записи задачи.") from None
        stream = os.fdopen(descriptor, "a+", encoding="utf-8")
        try:
            os.fchmod(stream.fileno(), 0o600)
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()

    def _atomic_save(self, path: Path, value: dict[str, Any]) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise TaskStoreError("Отказ от записи задачи через symlink.")
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.stem}.", dir=str(path.parent))
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # Some Android filesystems do not support directory fsync.
                pass
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def load(self, task_id: str) -> dict[str, Any]:
        return self._read_path(self.task_path(task_id), task_id)

    def _emit_transition_events(
        self, previous: dict[str, Any] | None, current: dict[str, Any],
    ) -> None:
        """Publish durable lifecycle events from the authoritative TaskStore transition."""
        try:
            from ai_team.runtime_monitor import EventStore

            journal = EventStore(self.directory / "runtime")
            task_id = str(current.get("id", ""))
            before = str((previous or {}).get("status", ""))
            after = str(current.get("status", ""))
            stage = str(
                current.get("active_stage")
                or (previous or {}).get("active_stage")
                or current.get("interrupted_stage")
                or current.get("pause_stage")
                or ""
            )
            role = {"plan": "planner", "execute": "coder", "review": "reviewer"}.get(stage)
            base = {
                "title": str(current.get("title") or "")[:180],
                "status": after,
                "stage": stage,
                "agent": role or "",
            }

            def emit(kind: str, **extra: Any) -> None:
                journal.emit(kind, task_id=task_id, payload={**base, **extra})

            if previous is None:
                emit("task.created")
                return

            active = {"planning", "executing", "reviewing"}
            failed = {"plan_failed", "execution_failed", "review_failed"}
            paused = {"interrupted", "quota_paused", "router_paused"}
            if before != after:
                if after in active:
                    if before == "created":
                        emit("task.started")
                    elif before in paused:
                        emit("task.resumed")
                    emit("task.stage_started")
                    if role:
                        emit("agent.started")
                elif before in active:
                    if after in {"planned", "executed", "reviewed", "changes_required", "review_incomplete"}:
                        emit("task.stage_completed")
                    if role:
                        emit("agent.stopped")
                    if after in failed:
                        emit("task.failed", error=str(current.get("error") or "")[:700])
                    elif after in paused:
                        emit("task.paused", reason=after)
                elif after in failed:
                    emit("task.failed", error=str(current.get("error") or "")[:700])
                elif after in paused:
                    emit("task.paused", reason=after)

                if before in failed and after == "interrupted" and "повтор" in str(current.get("error") or "").casefold():
                    emit("task.retrying")

            old_pause = bool(previous.get("pause_requested", False))
            new_pause = bool(current.get("pause_requested", False))
            if old_pause != new_pause:
                if new_pause:
                    emit("task.paused", requested=True)
                else:
                    emit("task.resumed", pause_cleared=True)

            completed_now = (
                (
                    current.get("auto_pipeline_complete") is True
                    and (previous or {}).get("auto_pipeline_complete") is not True
                )
                or (
                    after == "reviewed"
                    and current.get("auto_pipeline") is not True
                    and before != "reviewed"
                )
            )
            if completed_now:
                emit("task.completed")
        except (OSError, RuntimeError, ValueError, TypeError):
            # Observability must not roll back or corrupt an already committed task record.
            return

    def save(self, item: dict[str, Any]) -> None:
        task_id = item.get("id") if isinstance(item, dict) else None
        if not _valid_id(task_id):
            raise TaskStoreError("Некорректный ID задачи.")
        path = self.task_path(task_id)
        validated_input = self._validate(item, task_id)
        expected = validated_input["revision"]
        with self._write_lock(task_id):
            existing = self._read_path(path, task_id) if path.exists() else None
            actual = existing["revision"] if existing else 0
            if existing is not None:
                # The baseline is immutable from the first persisted value:
                # a task created without a commit (non-Git project) must not
                # later inherit one, and an existing commit must not be
                # replaced or cleared.  Both directions are integrity checks:
                # a re-pointed baseline can hide post-baseline changes.
                if existing.get("baseline_commit") != validated_input.get("baseline_commit"):
                    raise TaskStoreError("Baseline commit задачи неизменяем; создай новую задачу для другого состояния проекта.")
            if actual != expected:
                raise TaskConflictError(
                    f"Задача {task_id} уже обновлена другим процессом "
                    f"(ожидалась ревизия {expected}, текущая {actual}). "
                    "Перечитай задачу и повтори действие после проверки."
                )
            payload = dict(validated_input)
            previous = existing.get("status") if existing else None
            current = payload.get("status")
            next_revision = actual + 1
            history = list(existing.get("history", [])) if existing else []
            if previous != current:
                history.append({
                    "revision": next_revision,
                    "from": previous,
                    "to": current,
                    "at": _now(),
                })
            payload["revision"] = next_revision
            payload["history"] = history[-MAX_HISTORY_EVENTS:]
            payload["updated_at"] = _now()
            normalized = self._validate(payload, task_id)
            previous_item = dict(existing) if existing else None
            self._atomic_save(path, normalized)
            item.clear()
            item.update(normalized)
        self._emit_transition_events(previous_item, normalized)

    def save_checkpoint(
        self,
        item: dict[str, Any],
        *,
        checkpoint: dict[str, Any],
    ) -> None:
        """Commit a stage result, merging only a concurrent cooperative pause request."""
        task_id = item.get("id") if isinstance(item, dict) else None
        if not _valid_id(task_id) or checkpoint.get("id") != task_id:
            raise TaskStoreError("Некорректная привязка checkpoint к задаче.")
        validated_input = self._validate(item, task_id)
        validated_checkpoint = self._validate(checkpoint, task_id)
        path = self.task_path(task_id)
        ignored = {"revision", "history", "updated_at", "pause_requested"}

        with self._write_lock(task_id):
            existing = self._read_path(path, task_id)
            checkpoint_revision = validated_checkpoint["revision"]
            if existing["revision"] != checkpoint_revision:
                current_comparison = {key: value for key, value in existing.items() if key not in ignored}
                checkpoint_comparison = {
                    key: value for key, value in validated_checkpoint.items() if key not in ignored
                }
                pause_only = (
                    current_comparison == checkpoint_comparison
                    and existing.get("pause_requested") is True
                    and validated_checkpoint.get("pause_requested", False) is False
                    and existing["revision"] > checkpoint_revision
                )
                if not pause_only:
                    raise TaskConflictError(
                        f"Задача {task_id} изменилась во время этапа "
                        f"(checkpoint {checkpoint_revision}, текущая ревизия {existing['revision']}). "
                        "Результат этапа не перезаписал чужие изменения."
                    )
                validated_input["pause_requested"] = True
                validated_input["revision"] = existing["revision"]
                validated_input["history"] = list(existing["history"])
                validated_input["updated_at"] = existing["updated_at"]
            elif validated_input["revision"] != checkpoint_revision:
                raise TaskConflictError(
                    f"В памяти задачи {task_id} обнаружена неожиданная ревизия "
                    f"{validated_input['revision']} для checkpoint {checkpoint_revision}."
                )

            # The baseline is immutable from the first persisted value (see save):
            # both a later attachment and a replacement/clearance are rejected.
            if existing.get("baseline_commit") != validated_input.get("baseline_commit"):
                raise TaskStoreError(
                    "Baseline commit задачи неизменяем; создай новую задачу для другого состояния проекта."
                )
            actual = existing["revision"]
            payload = dict(validated_input)
            previous = existing.get("status")
            current = payload.get("status")
            next_revision = actual + 1
            history = list(existing.get("history", []))
            if previous != current:
                history.append({
                    "revision": next_revision,
                    "from": previous,
                    "to": current,
                    "at": _now(),
                })
            payload["revision"] = next_revision
            payload["history"] = history[-MAX_HISTORY_EVENTS:]
            payload["updated_at"] = _now()
            normalized = self._validate(payload, task_id)
            previous_item = dict(existing)
            self._atomic_save(path, normalized)
            item.clear()
            item.update(normalized)
        # Stage completions (planning->planned, executing->executed,
        # reviewing->reviewed/...) commit through save_checkpoint, so the
        # lifecycle journal must be published from here too — otherwise
        # task.stage_completed/agent.stopped/task.completed never appear
        # in the runtime journal and Telegram/system stats stay blind.
        self._emit_transition_events(previous_item, normalized)

    def set_pause_requested(
        self,
        task_id: str,
        requested: bool,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Set or clear a safe-boundary pause request with normal revision checks."""
        if type(requested) is not bool:
            raise TaskStoreError("Флаг запроса паузы должен быть bool.")
        item = self.load(task_id)
        if expected_revision is not None and item["revision"] != expected_revision:
            raise TaskConflictError(
                f"Задача {task_id} уже обновлена другим процессом "
                f"(ожидалась ревизия {expected_revision}, текущая {item['revision']})."
            )
        if item.get("pause_requested", False) == requested:
            return item
        if requested and (
            item.get("status") not in {
                "planning", "planned", "executing", "executed", "reviewing", "reviewed",
            }
            or item.get("auto_pipeline_complete") is True
        ):
            raise TaskStoreError("Пауза недоступна для задачи в текущем состоянии.")
        item["pause_requested"] = requested
        self.save(item)
        return item

    def delete(self, task_id: str, *, expected_revision: int) -> dict[str, Any]:
        """Delete a task only when the caller still owns the revision it reviewed."""
        if type(expected_revision) is not int or expected_revision < 0:
            raise TaskStoreError("Для удаления задачи нужна корректная ожидаемая ревизия.")
        path = self.task_path(task_id)
        with self._write_lock(task_id):
            current = self._read_path(path, task_id)
            actual = current["revision"]
            if actual != expected_revision:
                raise TaskConflictError(
                    f"Задача {task_id} уже обновлена другим процессом "
                    f"(ожидалась ревизия {expected_revision}, текущая {actual}). "
                    "Повторно открой задачу перед удалением."
                )
            if path.is_symlink():
                raise TaskStoreError("Отказ от удаления задачи через symlink.")
            try:
                path.unlink()
                try:
                    directory_fd = os.open(self.directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    # Some Android filesystems do not support directory fsync.
                    pass
            except OSError:
                raise TaskStoreError("Не удалось удалить запись задачи.") from None
        return current

    def create(
        self,
        title: str,
        request: str,
        baseline_paths: list[str],
        baseline_hashes: dict[str, str] | None = None,
        baseline_commit: str | None = None,
        *,
        auto_pipeline: bool = False,
        planner_mode: str = "auto",
        reviewer_mode: str = "auto",
        isolate: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(title, str) or not isinstance(request, str):
            raise TaskStoreError("Название и текст задачи должны быть строками.")
        title, request = title.strip(), request.strip()
        if not title or len(title) > 200:
            raise TaskStoreError("Название должно содержать от 1 до 200 символов.")
        if not request or len(request) > MAX_TASK_CHARS:
            raise TaskStoreError(f"Задача должна содержать от 1 до {MAX_TASK_CHARS} символов.")
        if _secret_like(title + "\n" + request):
            raise TaskStoreError("В задаче обнаружен текст, похожий на секрет. Удали ключи/токены и повтори.")
        if not isinstance(baseline_paths, list) or any(
            not isinstance(path, str) or not path or len(path) > 500 for path in baseline_paths
        ):
            raise TaskStoreError("Некорректный список исходных изменений проекта.")
        if baseline_hashes is not None and not isinstance(baseline_hashes, dict):
            raise TaskStoreError("Некорректная карта исходных хешей проекта.")
        if type(auto_pipeline) is not bool or type(isolate) is not bool:
            raise TaskStoreError("Флаги auto_pipeline и isolate должны быть bool.")
        if (
            not isinstance(planner_mode, str) or planner_mode not in TASK_MODES
            or not isinstance(reviewer_mode, str) or reviewer_mode not in TASK_MODES
        ):
            raise TaskStoreError("Неизвестный режим planner/reviewer.")
        if baseline_commit is None:
            baseline_commit = _git_head_commit(self.root)
        if baseline_commit is not None and (
            not isinstance(baseline_commit, str)
            or re.fullmatch(r"[0-9a-fA-F]{40,64}", baseline_commit) is None
        ):
            raise TaskStoreError("Нужен полный SHA commit для фиксации исходной версии задачи.")
        baseline_commit = baseline_commit.lower() if baseline_commit else None
        task_id = os.urandom(16).hex()[:10]
        stamp = _now()
        item: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION, "id": task_id, "title": title,
            "request": request, "status": "created", "created_at": stamp,
            "updated_at": stamp, "project_root": str(self.root), "project_name": self.root.name,
            "baseline_paths": list(baseline_paths), "baseline_hashes": dict(baseline_hashes or {}),
            "baseline_commit": baseline_commit,
            "planner_advice": "", "plan": "", "execution_report": "", "review_report": "",
            "after_hashes": {}, "allowed_paths": [], "unexpected_paths": [], "error": "",
            "revision": 0, "history": [],
            "attachments": [],
            "auto_pipeline_complete": False,
            "auto_pipeline": auto_pipeline,
            "planner_mode": planner_mode,
            "reviewer_mode": reviewer_mode,
            "isolate": isolate,
            "repair_cycles": 0,
            "pause_requested": False,
        }
        self.save(item)
        return item

    def list(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        errors: list[tuple[str, str]] = []
        for path in sorted(self.directory.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                items.append(self._read_path(path, path.stem))
            except TaskStoreError as exc:
                errors.append((path.name, str(exc)))
        self.last_list_errors = errors
        return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)
