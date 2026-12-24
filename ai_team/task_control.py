"""Task Control seam for AI Team task actions (S1 of #116 / ticket #131).

Owns the seven task actions -- submit/plan/resume/pause/cancel/delete/status --
and returns a structured result instead of printing. The default runner keeps
the process boundary for the CLI-backed actions (submit/plan/resume/status) by
invoking the existing orchestrator CLI; pause/cancel/delete have no CLI verb in
this revision, so the default runner executes them through the transactional
TaskStore path with the controller's per-task non-blocking lock ordering.

No Telegram types, no Telegram imports, no printing. Tests inject a fake runner.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from .task_store import TaskStore, TaskStoreError

TASK_ID_RE = re.compile(r"^[a-f0-9]{10}$")
SUBMIT_ID_RE = re.compile(r"Создана задача AI Team:\s*([0-9a-f]{10})")
PLAN_ID_RE = re.compile(r"План готов\.\s*ID задачи:\s*([0-9a-f]{10})")

TASK_PAUSABLE_STATUSES = frozenset({
    "planning", "planned", "executing", "executed", "reviewing", "reviewed",
})
TASK_ACTIVE_STATUSES = frozenset({"planning", "executing", "reviewing"})
TASK_CANCELLABLE_STATUSES = frozenset({
    "created", "planned", "patch_ready", "executed", "changes_required",
    "review_incomplete", "interrupted", "quota_paused", "router_paused",
    "plan_failed", "execution_failed", "review_failed",
})
ACTIVE_DELETE_STATUSES = frozenset({"created", "planning", "executing", "reviewing"})

STORE_ACTIONS = frozenset({"pause", "cancel", "delete"})


class TaskControlError(RuntimeError):
    """A control request is invalid or a store operation must not be applied."""


@dataclass(frozen=True)
class Completed:
    """Process-like result of one control operation."""

    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class Runner(Protocol):
    def run(self, payload: Mapping[str, Any]) -> Completed:
        """Execute one operation payload and return its process-like result."""
        ...


@dataclass(frozen=True)
class ActionResult:
    """Structured result of one task action."""

    action: str
    ok: bool
    exit_code: int
    task_id: str | None = None
    task: dict[str, Any] | None = None
    output: str = ""
    error: str | None = None


def _submit_argv(
    request: str,
    *,
    title: str | None,
    planner: str,
    reviewer: str,
    isolate: bool,
    codex_bin: str,
    timeout: int,
) -> list[str]:
    argv = ["run", request, "--codex-bin", codex_bin]
    if title:
        argv += ["--title", title]
    argv += ["--planner", planner, "--reviewer", reviewer]
    if isolate:
        argv.append("--isolate")
    argv += ["--timeout", str(timeout)]
    return argv


def _plan_argv(
    task_file: Path,
    *,
    title: str,
    planner: str,
    reviewer: str,
    isolate: bool,
    analysis_only: bool,
    codex_bin: str,
    timeout: int,
) -> list[str]:
    argv = [
        "plan",
        "--title", title,
        "--task-file", str(task_file),
        "--codex-bin", codex_bin,
        "--planner", planner,
        "--reviewer", reviewer,
        "--timeout", str(timeout),
    ]
    if isolate:
        argv.append("--isolate")
    if analysis_only:
        argv.append("--analysis-only")
    return argv


def _resume_argv(task_id: str, *, codex_bin: str, timeout: int) -> list[str]:
    return ["resume", task_id, "--codex-bin", codex_bin, "--timeout", str(timeout)]


def _status_argv() -> list[str]:
    return ["status"]


class SubprocessRunner:
    """Default runner: CLI subprocess for CLI actions, transactional store otherwise."""

    def __init__(
        self,
        root: Path | str,
        *,
        python: str | None = None,
        orchestrator: Path | str | None = None,
        store_factory: Callable[[], TaskStore] | None = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.python = python or sys.executable
        self.orchestrator = (
            Path(orchestrator) if orchestrator is not None
            else self.root / ".codex" / "tools" / "ai_team_orchestrator.py"
        )
        self.store_factory = store_factory or (lambda: TaskStore(self.root))

    def run(self, payload: Mapping[str, Any]) -> Completed:
        if payload.get("kind") == "store":
            return self._run_store(payload)
        argv = list(payload["argv"])
        command = [
            self.python,
            str(self.orchestrator),
            "--root",
            str(self.root),
            *argv,
        ]
        try:
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=payload.get("timeout"),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return Completed(
                124,
                "",
                f"Операция превысила установленный лимит времени ({payload.get('timeout')}s).",
            )
        except OSError:
            return Completed(127, "", "Не удалось запустить локальный оркестратор.")
        return Completed(proc.returncode, proc.stdout, proc.stderr)

    def _run_store(self, payload: Mapping[str, Any]) -> Completed:
        op = payload.get("op")
        task_id = payload.get("task_id")
        try:
            store = self.store_factory()
            if op == "pause":
                record = _pause(store, task_id)
            elif op == "cancel":
                record = _cancel(store, task_id)
            elif op == "delete":
                record = _delete(store, task_id)
            else:
                raise TaskControlError(f"Неизвестная операция хранилища: {op!r}.")
        except TaskControlError as exc:
            return Completed(1, "", str(exc))
        except TaskStoreError as exc:
            return Completed(1, "", str(exc))
        except Exception as exc:  # noqa: BLE001 — control plane must not leak tracebacks
            return Completed(1, "", f"{type(exc).__name__}: {exc}")
        return Completed(0, json.dumps({"task": record}, ensure_ascii=False), "")


def _pause(store: TaskStore, task_id: str) -> dict[str, Any]:
    item = store.load(task_id)
    if item.get("auto_pipeline_complete") is True or item.get("status") not in TASK_PAUSABLE_STATUSES:
        raise TaskControlError("Пауза доступна только до завершения текущего цикла задачи.")
    if item.get("status") not in TASK_ACTIVE_STATUSES and not item.get("auto_pipeline"):
        raise TaskControlError(
            "Эта задача уже ждёт ручного действия и не имеет следующего автоматического этапа."
        )
    return store.set_pause_requested(task_id, True, expected_revision=item["revision"])


def _cancel(store: TaskStore, task_id: str) -> dict[str, Any]:
    with _exclusive_task_lock(store.directory / f"task-{task_id}.lock"):
        item = store.load(task_id)
        if item.get("status") not in TASK_CANCELLABLE_STATUSES:
            raise TaskControlError("Нельзя отменить задачу: статус изменился или уже завершён.")
        item["status"] = "cancelled"
        item["error"] = "Отменена владельцем."
        store.save(item)
        return store.load(task_id)


def _delete(store: TaskStore, task_id: str) -> dict[str, Any]:
    with _exclusive_task_lock(store.directory / f"task-{task_id}.lock"):
        item = store.load(task_id)
        if item.get("status") in ACTIVE_DELETE_STATUSES:
            raise TaskControlError("Нельзя удалить задачу в активном состоянии.")
        store.delete(task_id, expected_revision=item["revision"])
        return item


@contextmanager
def _exclusive_task_lock(lock_path: Path):
    """Non-blocking per-task lock, matching the orchestrator/controller ordering."""
    if lock_path.is_symlink():
        raise TaskControlError("Файл блокировки задачи не должен быть symlink.")
    try:
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError:
        raise TaskControlError("Не удалось открыть блокировку задачи.") from None
    os.fchmod(descriptor, 0o600)
    stream = os.fdopen(descriptor, "a+")
    try:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TaskControlError(
                "Задача сейчас выполняется оркестратором; операция запрещена."
            ) from None
        yield
    finally:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()


class TaskControl:
    """Structured task actions over the existing orchestrator CLI and TaskStore."""

    def __init__(
        self,
        root: Path | str,
        *,
        runner: Runner | None = None,
        timeout: int = 3600,
        store_factory: Callable[[], TaskStore] | None = None,
    ):
        self.root = Path(root).expanduser().resolve()
        self.runner = runner if runner is not None else SubprocessRunner(self.root)
        self.default_timeout = timeout
        self.store_factory = store_factory or (lambda: TaskStore(self.root))

    # -- public actions -----------------------------------------------------

    def submit(
        self,
        request: str,
        *,
        title: str | None = None,
        planner: str = "auto",
        reviewer: str = "auto",
        isolate: bool = True,
        codex_bin: str = "codex",
        timeout: int | None = None,
    ) -> ActionResult:
        request = (request or "").strip()
        if not request:
            return self._invalid("submit", "Задача не может быть пустой.")
        resolved_timeout = self._timeout(timeout, 3600)
        payload = {
            "kind": "cli",
            "argv": _submit_argv(
                request,
                title=title,
                planner=planner,
                reviewer=reviewer,
                isolate=isolate,
                codex_bin=codex_bin,
                timeout=resolved_timeout,
            ),
            "timeout": resolved_timeout,
        }
        return self._run(payload, "submit")

    def plan(
        self,
        task_file: Path | str | None = None,
        *,
        request: str | None = None,
        title: str | None = None,
        planner: str = "auto",
        reviewer: str = "auto",
        isolate: bool = True,
        analysis_only: bool = False,
        codex_bin: str = "codex",
        timeout: int | None = None,
    ) -> ActionResult:
        if task_file is None and request is None:
            return self._invalid("plan", "Нужен task_file или request.")
        if title is None:
            source = ""
            if task_file is not None:
                try:
                    source = Path(task_file).expanduser().read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    source = ""
            else:
                source = request or ""
            first_line = next((line.strip() for line in source.splitlines() if line.strip()), "AI Team task")
            title = first_line[:180] or "AI Team task"

        temporary_path: Path | None = None
        if task_file is not None:
            resolved = Path(task_file).expanduser()
            if not resolved.is_file():
                return self._invalid("plan", f"Файл задачи не найден: {resolved}")
        else:
            handle = tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".txt", delete=False
            )
            try:
                handle.write(request or "")
                handle.flush()
            except Exception:
                handle.close()
                try:
                    Path(handle.name).unlink()
                except OSError:
                    pass
                return self._invalid("plan", "Не удалось создать временный файл задачи.")
            handle.close()
            temporary_path = Path(handle.name)
            resolved = temporary_path

        try:
            resolved_timeout = self._timeout(timeout, 1800)
            payload = {
                "kind": "cli",
                "argv": _plan_argv(
                    resolved,
                    title=title,
                    planner=planner,
                    reviewer=reviewer,
                    isolate=isolate,
                    analysis_only=analysis_only,
                    codex_bin=codex_bin,
                    timeout=resolved_timeout,
                ),
                "timeout": resolved_timeout,
            }
            return self._run(payload, "plan")
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except OSError:
                    pass

    def resume(
        self,
        task_id: str,
        *,
        codex_bin: str = "codex",
        timeout: int | None = None,
    ) -> ActionResult:
        if not self._valid_task_id(task_id):
            return self._invalid("resume", "Некорректный ID задачи.")
        resolved_timeout = self._timeout(timeout, 3600)
        payload = {
            "kind": "cli",
            "argv": _resume_argv(
                task_id, codex_bin=codex_bin, timeout=resolved_timeout
            ),
            "timeout": resolved_timeout,
        }
        return self._run(payload, "resume", task_id)

    def status(self, *, timeout: int | None = None) -> ActionResult:
        resolved_timeout = self._timeout(timeout, 15)
        payload = {
            "kind": "cli",
            "argv": _status_argv(),
            "timeout": resolved_timeout,
        }
        return self._run(payload, "status")

    def pause(self, task_id: str) -> ActionResult:
        if not self._valid_task_id(task_id):
            return self._invalid("pause", "Некорректный ID задачи.")
        return self._run(
            {"kind": "store", "op": "pause", "task_id": task_id}, "pause", task_id
        )

    def cancel(self, task_id: str) -> ActionResult:
        if not self._valid_task_id(task_id):
            return self._invalid("cancel", "Некорректный ID задачи.")
        return self._run(
            {"kind": "store", "op": "cancel", "task_id": task_id}, "cancel", task_id
        )

    def delete(self, task_id: str) -> ActionResult:
        if not self._valid_task_id(task_id):
            return self._invalid("delete", "Некорректный ID задачи.")
        return self._run(
            {"kind": "store", "op": "delete", "task_id": task_id}, "delete", task_id
        )

    # -- internals ----------------------------------------------------------

    def _run(
        self,
        payload: Mapping[str, Any],
        action: str,
        task_id: str | None = None,
    ) -> ActionResult:
        try:
            completed = self.runner.run(payload)
        except subprocess.TimeoutExpired:
            completed = Completed(
                124, "", f"Операция превысила установленный лимит времени ({payload.get('timeout')}s)."
            )
        except OSError as exc:
            completed = Completed(127, "", f"Не удалось выполнить операцию: {type(exc).__name__}.")
        except TaskControlError as exc:
            return ActionResult(
                action=action, ok=False, exit_code=2, task_id=task_id, error=str(exc)
            )
        return self._finalize(action, payload, completed, task_id)

    def _finalize(
        self,
        action: str,
        payload: Mapping[str, Any],
        completed: Completed,
        task_id: str | None,
    ) -> ActionResult:
        output = (completed.stdout or "").strip()
        stderr = (completed.stderr or "").strip()
        ok = completed.ok
        resolved_id = task_id
        task: dict[str, Any] | None = None

        if ok and action in STORE_ACTIONS:
            try:
                data = json.loads(output)
            except ValueError:
                data = None
            if isinstance(data, dict) and isinstance(data.get("task"), dict):
                task = data["task"]
                resolved_id = task.get("id") or resolved_id

        if ok and action == "submit":
            match = SUBMIT_ID_RE.search(output)
            if match:
                resolved_id = match.group(1)
        elif ok and action == "plan":
            match = PLAN_ID_RE.search(output)
            if match:
                resolved_id = match.group(1)

        if ok and resolved_id and action in {"submit", "plan", "resume"}:
            task = task or self._load_task(resolved_id)

        error = None if ok else (
            stderr or output or f"Команда завершилась с кодом {completed.returncode}."
        )
        return ActionResult(
            action=action,
            ok=ok,
            exit_code=completed.returncode,
            task_id=resolved_id,
            task=task,
            output=output,
            error=error,
        )

    def _load_task(self, task_id: str) -> dict[str, Any] | None:
        try:
            return self.store_factory().load(task_id)
        except Exception:  # noqa: BLE001 — enrichment is best-effort, never fatal
            return None

    def _valid_task_id(self, task_id: str) -> bool:
        return isinstance(task_id, str) and TASK_ID_RE.fullmatch(task_id) is not None

    def _invalid(self, action: str, message: str, task_id: str | None = None) -> ActionResult:
        return ActionResult(
            action=action, ok=False, exit_code=2, task_id=task_id, error=message
        )

    @staticmethod
    def _timeout(value: int | None, default: int) -> int:
        return default if value is None else int(value)