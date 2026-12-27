"""Structured task actions over the AI Team CLI/TaskStore seam.

This module implements the S1 seam from ticket #131 (parent #116). It exposes
seven actions — ``submit``, ``plan``, ``resume``, ``pause``, ``cancel``,
``delete`` and ``status`` — and returns a :class:`TaskActionResult` instead of
printing or raising for expected failures.

The default runner is a subprocess, preserving the process boundary:

* ``submit``/``plan``/``resume`` delegate to the existing CLI
  (``python -m ai_team``), which keeps the current process boundary and CLI
  behavior untouched.
* ``status``/``pause``/``cancel``/``delete`` delegate to this module's own
  subprocess entry point (``python -m ai_team.task_control``). The state-mutating
  actions use the same per-task lock as the orchestrator, so the ARENA-2-owned
  orchestrator file is not modified while the seam becomes operational.

Tests inject a fake runner; no test calls Codex/Router, Telegram, the network
or production state.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

from ai_team.task_store import TaskStore

TASK_ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")

# Mirror of telegram_controller.py's task-state sets so the seam stays
# import-light and does not depend on the Telegram controller (ARENA-2-owned,
# heavy imports).
PAUSABLE_STATUSES = frozenset(
    {"planning", "planned", "executing", "executed", "reviewing", "reviewed"}
)
ACTIVE_STATUSES = frozenset({"planning", "executing", "reviewing"})
CANCELLABLE_STATUSES = frozenset(
    {
        "created",
        "planned",
        "patch_ready",
        "executed",
        "changes_required",
        "review_incomplete",
        "interrupted",
        "quota_paused",
        "router_paused",
        "plan_failed",
        "execution_failed",
        "review_failed",
    }
)
DELETABLE_BLOCKED_STATUSES = frozenset({"created", "planning", "executing", "reviewing"})

DEFAULT_TIMEOUTS: dict[str, float] = {
    "submit": 3600.0,
    "plan": 1800.0,
    "resume": 3600.0,
    "status": 30.0,
    "pause": 30.0,
    "cancel": 30.0,
    "delete": 30.0,
}


@dataclass(frozen=True)
class ProcessResult:
    """Normalized result of one runner invocation."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


@dataclass(frozen=True)
class TaskActionResult:
    """Structured outcome of a task action."""

    action: str
    ok: bool
    exit_code: int
    task: dict[str, Any] | None = None
    task_id: str | None = None
    tasks: tuple[dict[str, Any], ...] = ()
    diagnostic: str = ""
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    argv: tuple[str, ...] = ()


class Runner(Protocol):
    """Injection point for command execution (tests use a fake runner)."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None,
        cwd: str | None,
    ) -> ProcessResult:
        ...


def _decode_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _last_meaningful_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped[:500]
    return ""


def _extract_task_id(text: str) -> str | None:
    """Extract the task ID printed by the existing CLI on success."""

    patterns = (
        re.compile(r"Создана задача AI Team:\s*([a-f0-9]{10})"),
        re.compile(r"ID задачи:\s*([a-f0-9]{10})"),
        re.compile(r"Задача\s+([a-f0-9]{10})\s+продолжена"),
    )
    for pattern in patterns:
        match = pattern.search(text)
        if match is not None:
            return match.group(1)
    return None


def _parse_envelope(text: str) -> dict[str, Any] | None:
    """Parse a JSON envelope printed by the module's subprocess entry point."""

    stripped = text.strip()
    if not stripped:
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "ok" not in data:
        return None
    if not any(key in data for key in ("task", "tasks", "exit_code")):
        return None
    return data


class SubprocessRunner:
    """Run actions in a child process with a hard timeout.

    ``argv`` is the full command (including the interpreter). ``PYTHONPATH``
    includes the repository root; child commands also pass ``-P`` so a
    same-named ``ai_team`` package inside the target project's working
    directory can never shadow the installed one (``-m`` would otherwise put
    cwd before ``PYTHONPATH``).
    """

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None,
        cwd: str | None,
    ) -> ProcessResult:
        env = os.environ.copy()
        package_root = str(Path(__file__).resolve().parents[1])
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            package_root
            if not existing_pythonpath
            else package_root + os.pathsep + existing_pythonpath
        )
        try:
            completed = subprocess.run(
                list(argv),
                cwd=cwd,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return ProcessResult(
                returncode=124,
                stdout=_decode_text(exc.stdout),
                stderr=_decode_text(exc.stderr),
                timed_out=True,
            )
        except OSError as exc:
            return ProcessResult(127, "", f"{type(exc).__name__}: {exc}")
        return ProcessResult(completed.returncode, completed.stdout, completed.stderr)


class _CallableRunner:
    """Adapt a plain callable to the :class:`Runner` protocol."""

    def __init__(self, fn: Callable[..., ProcessResult]) -> None:
        self._fn = fn

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None,
        cwd: str | None,
    ) -> ProcessResult:
        return self._fn(list(argv), timeout=timeout, cwd=cwd)


class TaskControl:
    """Task actions with a structured result and injectable runner."""

    def __init__(
        self,
        root: str | Path,
        *,
        runner: Runner | None = None,
    ) -> None:
        self.root = Path(root).expanduser()
        if runner is None:
            self.runner: Runner = SubprocessRunner()
        elif hasattr(runner, "run"):
            self.runner = runner
        elif callable(runner):
            self.runner = _CallableRunner(runner)
        else:
            raise TypeError("runner must be callable or expose a run() method")

    # -- public actions ---------------------------------------------------

    def submit(
        self,
        request: str,
        *,
        title: str | None = None,
        planner: str = "auto",
        reviewer: str = "auto",
        timeout: float | None = None,
    ) -> TaskActionResult:
        """Submit a new request for the full plan/execute/review cycle."""

        action = "submit"
        if not isinstance(request, str) or not request.strip():
            return self._invalid(action, "Task request must be a non-empty string.")
        if title is not None and (not isinstance(title, str) or not title.strip()):
            return self._invalid(action, "Title must be a non-empty string when provided.")
        if planner not in {"auto", "codex", "router"}:
            return self._invalid(action, "Planner must be one of: auto, codex, router.")
        if reviewer not in {"auto", "codex", "router"}:
            return self._invalid(action, "Reviewer must be one of: auto, codex, router.")
        value, error = self._timeout(timeout, action)
        if error:
            return self._invalid(action, error)
        if not self.root.is_dir():
            return self._invalid(action, f"Project root is not a directory: {self.root}")
        argv = [
            sys.executable,
            "-P",
            "-m",
            "ai_team",
            "--root",
            str(self.root),
            "run",
        ]
        if title is not None:
            argv.append("--title=" + title.strip())
        argv.extend(
            ["--planner", planner, "--reviewer", reviewer, "--", request.strip()]
        )
        return self._run(action, argv, value)

    def plan(
        self,
        title: str,
        request: str,
        *,
        planner: str = "auto",
        reviewer: str = "auto",
        timeout: float | None = None,
        task_file: str | Path | None = None,
    ) -> TaskActionResult:
        """Create a plan from ``request`` without changing the project.

        When ``task_file`` is not supplied, the request is written to a private
        temporary file and passed to the existing CLI (the CLI requires a task
        file). The temporary file is removed even when the action fails or times
        out.
        """

        action = "plan"
        if not isinstance(title, str) or not title.strip():
            return self._invalid(action, "Title must be a non-empty string.")
        if not isinstance(request, str) or not request.strip():
            return self._invalid(action, "Task request must be a non-empty string.")
        if planner not in {"auto", "codex", "router"}:
            return self._invalid(action, "Planner must be one of: auto, codex, router.")
        if reviewer not in {"auto", "codex", "router"}:
            return self._invalid(action, "Reviewer must be one of: auto, codex, router.")
        value, error = self._timeout(timeout, action)
        if error:
            return self._invalid(action, error)
        if not self.root.is_dir():
            return self._invalid(action, f"Project root is not a directory: {self.root}")

        cleanup_temp = False
        temporary: Path | None = None
        if task_file is None:
            descriptor, name = tempfile.mkstemp(prefix="task-control-", suffix=".txt")
            temporary = Path(name)
            cleanup_temp = True
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(request)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        else:
            candidate = Path(task_file).expanduser()
            if candidate.is_symlink() or not candidate.is_file():
                return self._invalid(
                    action, f"Task file does not exist or is a symlink: {candidate}"
                )
            temporary = candidate.resolve()

        assert temporary is not None
        argv = [
            sys.executable,
            "-P",
            "-m",
            "ai_team",
            "--root",
            str(self.root),
            "plan",
            "--title=" + title.strip(),
            "--task-file=" + str(temporary),
            "--planner",
            planner,
            "--reviewer",
            reviewer,
        ]
        try:
            return self._run(action, argv, value)
        finally:
            if cleanup_temp and temporary is not None:
                temporary.unlink(missing_ok=True)

    def resume(
        self,
        task_id: str,
        *,
        timeout: float | None = None,
    ) -> TaskActionResult:
        """Resume a paused/interrupted/changes-required task through the CLI."""

        action = "resume"
        invalid = self._validate_task_id(action, task_id)
        if invalid is not None:
            return invalid
        value, error = self._timeout(timeout, action)
        if error:
            return self._invalid(action, error)
        if not self.root.is_dir():
            return self._invalid(action, f"Project root is not a directory: {self.root}")
        argv = [
            sys.executable,
            "-P",
            "-m",
            "ai_team",
            "--root",
            str(self.root),
            "resume",
            task_id,
            "--timeout",
            str(int(value)),
        ]
        return self._run(action, argv, value)

    def status(
        self,
        *,
        timeout: float | None = None,
    ) -> TaskActionResult:
        """Return task records as structured data."""

        action = "status"
        value, error = self._timeout(timeout, action)
        if error:
            return self._invalid(action, error)
        if not self.root.is_dir():
            return self._invalid(action, f"Project root is not a directory: {self.root}")
        argv = [
            sys.executable,
            "-P",
            "-m",
            "ai_team.task_control",
            "status",
            "--root",
            str(self.root),
        ]
        return self._run(action, argv, value)

    def pause(
        self,
        task_id: str,
        *,
        revision: int | None = None,
        timeout: float | None = None,
    ) -> TaskActionResult:
        """Request a safe-boundary pause for a task."""

        return self._run_state_action("pause", task_id, revision, timeout)

    def cancel(
        self,
        task_id: str,
        *,
        revision: int | None = None,
        timeout: float | None = None,
    ) -> TaskActionResult:
        """Cancel a task in a cancellable state."""

        return self._run_state_action("cancel", task_id, revision, timeout)

    def delete(
        self,
        task_id: str,
        *,
        revision: int | None = None,
        timeout: float | None = None,
    ) -> TaskActionResult:
        """Delete a task that is not in an active state."""

        return self._run_state_action("delete", task_id, revision, timeout)

    # -- internals --------------------------------------------------------

    def _state_action(
        self,
        action: str,
        task_id: str,
        revision: int | None,
        timeout: float | None,
    ) -> tuple[list[str], float] | TaskActionResult:
        """Validate and build the argv for pause/cancel/delete."""

        invalid = self._validate_task_id(action, task_id)
        if invalid is not None:
            return invalid
        revision_error = self._validate_revision(action, revision)
        if revision_error is not None:
            return revision_error
        value, error = self._timeout(timeout, action)
        if error:
            return self._invalid(action, error)
        if not self.root.is_dir():
            return self._invalid(action, f"Project root is not a directory: {self.root}")
        argv = [
            sys.executable,
            "-P",
            "-m",
            "ai_team.task_control",
            action,
            task_id,
            "--root",
            str(self.root),
            "--revision",
            str(revision),
        ]
        return argv, value

    def _run_state_action(
        self,
        action: str,
        task_id: str,
        revision: int | None,
        timeout: float | None,
    ) -> TaskActionResult:
        prepared = self._state_action(action, task_id, revision, timeout)
        if isinstance(prepared, TaskActionResult):
            return prepared
        argv, value = prepared
        return self._run(action, argv, value)

    def _run(
        self,
        action: str,
        argv: list[str],
        timeout: float,
    ) -> TaskActionResult:
        try:
            result = self.runner.run(argv, timeout=timeout, cwd=str(self.root))
        except Exception as exc:  # noqa: BLE001 — runner failures are actionable
            return TaskActionResult(
                action=action,
                ok=False,
                exit_code=127,
                diagnostic=f"{type(exc).__name__}: {exc}",
                argv=tuple(argv),
            )
        if result.timed_out:
            return TaskActionResult(
                action=action,
                ok=False,
                exit_code=124,
                diagnostic=f"Command timed out after {timeout:g} seconds.",
                timed_out=True,
                stdout=result.stdout,
                stderr=result.stderr,
                argv=tuple(argv),
            )
        envelope = _parse_envelope(result.stdout)
        if envelope is None:
            ok = result.returncode == 0
            diagnostic = ""
            if not ok:
                diagnostic = (
                    result.stderr.strip()
                    or _last_meaningful_line(result.stdout)
                    or f"exit code {result.returncode}"
                )
            return self._with_task_record(
                action,
                TaskActionResult(
                    action=action,
                    ok=ok,
                    exit_code=result.returncode,
                    diagnostic=diagnostic,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    argv=tuple(argv),
                ),
            )

        ok = envelope.get("ok") is True and result.returncode == 0
        raw_task = envelope.get("task")
        task = raw_task if isinstance(raw_task, dict) else None
        raw_tasks = envelope.get("tasks")
        tasks = (
            tuple(item for item in raw_tasks if isinstance(item, dict))
            if isinstance(raw_tasks, list)
            else ()
        )
        raw_exit = envelope.get("exit_code")
        try:
            exit_code = int(raw_exit) if raw_exit is not None else result.returncode
        except (TypeError, ValueError):
            exit_code = result.returncode
        diagnostic = str(envelope.get("diagnostic") or "")
        if not ok and not diagnostic:
            diagnostic = (
                result.stderr.strip()
                or _last_meaningful_line(result.stdout)
                or f"exit code {result.returncode}"
            )
        return self._with_task_record(
            action,
            TaskActionResult(
                action=action,
                ok=ok,
                exit_code=exit_code,
                task=task,
                tasks=tasks,
                diagnostic=diagnostic,
                stdout=result.stdout,
                stderr=result.stderr,
                argv=tuple(argv),
            ),
        )

    def _with_task_record(
        self,
        action: str,
        result: TaskActionResult,
    ) -> TaskActionResult:
        """Attach the task record when a CLI-backed action reported an ID.

        ``ok`` mirrors the CLI exit status; a record-read problem is reported
        in ``diagnostic`` without turning a successful action into a failure.
        """

        if action not in {"submit", "plan", "resume"} or not result.ok:
            return result
        task_id = _extract_task_id(result.stdout)
        if task_id is None:
            return result
        try:
            task = TaskStore(self.root).load(task_id)
        except Exception as exc:  # noqa: BLE001 — report, do not hide success
            return replace(
                result,
                task_id=task_id,
                diagnostic=(
                    f"Task {task_id} was created/updated, but its record could "
                    f"not be read: {type(exc).__name__}: {exc}"
                ),
            )
        return replace(result, task_id=task_id, task=task, diagnostic="")

    @staticmethod
    def _invalid(action: str, diagnostic: str) -> TaskActionResult:
        return TaskActionResult(
            action=action,
            ok=False,
            exit_code=2,
            diagnostic=diagnostic,
        )

    @staticmethod
    def _validate_task_id(action: str, task_id: str) -> TaskActionResult | None:
        if not isinstance(task_id, str) or TASK_ID_PATTERN.fullmatch(task_id) is None:
            return TaskControl._invalid(
                action,
                "Task ID must be 10 lowercase hexadecimal characters.",
            )
        return None

    @staticmethod
    def _validate_revision(action: str, revision: int) -> TaskActionResult | None:
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            return TaskControl._invalid(
                action,
                "Expected revision must be a non-negative integer.",
            )
        return None

    @staticmethod
    def _timeout(
        timeout: float | None,
        action: str,
    ) -> tuple[float | None, str | None]:
        if timeout is None:
            return DEFAULT_TIMEOUTS[action], None
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            return None, "Timeout must be a number of seconds or None."
        value = float(timeout)
        if not math.isfinite(value):
            return None, "Timeout must be a finite number of seconds."
        if value <= 0:
            return None, "Timeout must be greater than zero."
        return value, None


def _envelope(
    ok: bool,
    exit_code: int,
    *,
    task: dict[str, Any] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    diagnostic: str = "",
) -> int:
    payload: dict[str, Any] = {
        "ok": ok,
        "exit_code": exit_code,
        "diagnostic": diagnostic,
    }
    if task is not None:
        payload["task"] = task
    if tasks is not None:
        payload["tasks"] = tasks
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if ok else exit_code


def _revision_conflict(item: dict[str, Any], revision: int) -> int:
    """Structured stale-revision conflict, identical for every state action."""

    return _envelope(
        False,
        2,
        task=item,
        diagnostic=(
            f"TaskConflictError: expected revision {revision}, "
            f"found {item.get('revision')}"
        ),
    )


def _module_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ai_team.task_control")
    parser.add_argument("action", choices=("status", "pause", "cancel", "delete"))
    parser.add_argument("task_id", nargs="?")
    parser.add_argument("--root", default=".")
    parser.add_argument("--revision", type=int)
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser()
    if args.action == "status":
        try:
            store = TaskStore(root)
            tasks = store.list()
            errors = store.last_list_errors
        except Exception as exc:  # noqa: BLE001 — reported as structured JSON
            return _envelope(False, 2, diagnostic=f"{type(exc).__name__}: {exc}")
        if errors:
            detail = "; ".join(f"{name}: {error}" for name, error in errors)
            return _envelope(
                False,
                2,
                tasks=tasks,
                diagnostic=f"Task list incomplete: {detail}",
            )
        return _envelope(True, 0, tasks=tasks)

    task_id = args.task_id or ""
    if TASK_ID_PATTERN.fullmatch(task_id) is None:
        return _envelope(
            False,
            2,
            diagnostic="Task ID must be 10 lowercase hexadecimal characters.",
        )
    revision = args.revision
    if revision is None or isinstance(revision, bool) or revision < 0:
        return _envelope(False, 2, diagnostic="A non-negative integer --revision is required.")

    try:
        store = TaskStore(root)
        lock_path = store.directory / f"task-{task_id}.lock"
        if lock_path.is_symlink():
            return _envelope(False, 2, diagnostic="Task lock path must not be a symlink.")
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "a+", encoding="utf-8") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return _envelope(
                    False,
                    2,
                    diagnostic="Task is running in another process; action not applied.",
                )
            try:
                item = store.load(task_id)
                if int(item.get("revision", 0)) != revision:
                    return _revision_conflict(item, revision)
                if args.action == "pause":
                    if (
                        item.get("status") not in PAUSABLE_STATUSES
                        or item.get("auto_pipeline_complete") is True
                    ):
                        return _envelope(
                            False,
                            2,
                            task=item,
                            diagnostic="Pause is unavailable for this task state.",
                        )
                    if (
                        item.get("status") not in ACTIVE_STATUSES
                        and not item.get("auto_pipeline")
                    ):
                        return _envelope(
                            False,
                            2,
                            task=item,
                            diagnostic=(
                                "This task is waiting for manual action and has no "
                                "next automatic stage."
                            ),
                        )
                    updated = store.set_pause_requested(
                        task_id,
                        True,
                        expected_revision=revision,
                    )
                    return _envelope(True, 0, task=updated)

                if args.action == "cancel":
                    if item.get("status") not in CANCELLABLE_STATUSES:
                        return _envelope(
                            False,
                            2,
                            task=item,
                            diagnostic=(
                                "This task cannot be cancelled in its current state."
                            ),
                        )
                    item["status"] = "cancelled"
                    # Cancel is terminal (#160): clear resume/pause intent in the
                    # same revision-checked update so the task is never treated
                    # as "pause saved".
                    item["pause_requested"] = False
                    item["error"] = "Cancelled by the owner via Task Control."
                    store.save(item)
                    return _envelope(True, 0, task=item)

                # delete
                if item.get("status") in DELETABLE_BLOCKED_STATUSES:
                    return _envelope(
                        False,
                        2,
                        task=item,
                        diagnostic="This task is active and cannot be deleted.",
                    )
                updated = store.delete(task_id, expected_revision=revision)
                return _envelope(True, 0, task=updated)
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except Exception as exc:  # noqa: BLE001 — reported as structured JSON
        return _envelope(False, 2, diagnostic=f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(_module_main())
