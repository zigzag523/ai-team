"""Tests for the Task Control seam (ticket #131, S1 of #116).

The module must own the seven task actions, return structured results, keep the
process boundary for CLI-backed actions through an injectable runner, and
preserve the controller's lock ordering for cancel/delete. No Telegram types,
no printing, no live/CLI side effects in these tests.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ai_team.task_control import (
    Completed,
    SubprocessRunner,
    TaskControl,
)
from ai_team.task_store import TaskStore


class FakeRunner:
    """Records payloads and returns canned process-like results."""

    def __init__(self, results=None, error=None):
        self.calls: list[dict[str, Any]] = []
        self._results = list(results or [])
        self._error = error

    def run(self, payload):
        self.calls.append(dict(payload))
        if self._error is not None:
            raise self._error
        if self._results:
            item = self._results.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        return Completed(0, "", "")


def _make_task(
    store: TaskStore,
    *,
    status: str = "created",
    auto_pipeline: bool = False,
    auto_pipeline_complete: bool = False,
) -> dict:
    item = store.create("Test task", "Do the thing", [], auto_pipeline=auto_pipeline)
    if status != "created" or auto_pipeline_complete:
        item["status"] = status
        item["auto_pipeline_complete"] = auto_pipeline_complete
        store.save(item)
    return store.load(item["id"])


class CallableRunner:
    """Adapts a plain function to the Runner protocol and records payloads."""

    def __init__(self, function):
        self.function = function
        self.calls: list[dict[str, Any]] = []

    def run(self, payload):
        self.calls.append(dict(payload))
        return self.function(payload)


def _argv_value(argv: list[str], flag: str) -> str:
    assert flag in argv, f"{flag} missing from {argv}"
    return argv[argv.index(flag) + 1]


# ---------------------------------------------------------------------------
# CLI-backed actions: payload contract, parsing, errors, timeouts
# ---------------------------------------------------------------------------


def test_submit_builds_cli_payload_and_parses_task_id(tmp_path: Path):
    runner = FakeRunner([Completed(0, "Создана задача AI Team: abcdef0123\nПлан составлен.\n", "")])
    result = TaskControl(tmp_path, runner=runner).submit(
        "Fix the thing", title="Fix thing", planner="router", reviewer="codex", timeout=95
    )

    assert result.ok is True
    assert result.exit_code == 0
    assert result.task_id == "abcdef0123"
    assert len(runner.calls) == 1

    payload = runner.calls[0]
    assert payload["kind"] == "cli"
    argv = payload["argv"]
    assert argv[0] == "run"
    assert argv[1] == "Fix the thing"
    assert _argv_value(argv, "--timeout") == "95"
    assert _argv_value(argv, "--planner") == "router"
    assert _argv_value(argv, "--reviewer") == "codex"


def test_submit_includes_optional_flags(tmp_path: Path):
    runner = FakeRunner([Completed(0, "Создана задача AI Team: abcdef0123\n", "")])
    TaskControl(tmp_path, runner=runner).submit(
        "Do it",
        title="T",
        planner="codex",
        reviewer="router",
        isolate=False,
        codex_bin="codex-custom",
        timeout=42,
    )

    argv = runner.calls[0]["argv"]
    assert _argv_value(argv, "--title") == "T"
    assert _argv_value(argv, "--planner") == "codex"
    assert _argv_value(argv, "--reviewer") == "router"
    assert _argv_value(argv, "--codex-bin") == "codex-custom"
    assert _argv_value(argv, "--timeout") == "42"
    assert "--isolate" not in argv


def test_submit_nonzero_exit_reports_stderr(tmp_path: Path):
    runner = FakeRunner([Completed(2, "", "Ошибка: boom")])
    result = TaskControl(tmp_path, runner=runner).submit("Do it")

    assert result.ok is False
    assert result.exit_code == 2
    assert result.error == "Ошибка: boom"
    assert result.output == ""


def test_timeout_is_structured_result(tmp_path: Path):
    runner = FakeRunner(
        [Completed(124, "", "Операция превысила установленный лимит времени (1s).")]
    )
    result = TaskControl(tmp_path, runner=runner).submit("Do it", timeout=1)

    assert result.ok is False
    assert result.exit_code == 124
    assert "лимит" in (result.error or "")


def test_submit_enriches_task_record_from_store(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="created")
    runner = FakeRunner([Completed(0, f"Создана задача AI Team: {item['id']}\n", "")])

    result = TaskControl(tmp_path, runner=runner).submit("Do it")

    assert result.ok is True
    assert result.task is not None
    assert result.task["id"] == item["id"]


def test_plan_writes_request_to_temp_file_and_cleans_up(tmp_path: Path):
    captured: dict[str, Any] = {}

    def runner(payload):
        captured["payload"] = payload
        argv = payload["argv"]
        task_file = Path(_argv_value(argv, "--task-file"))
        captured["path"] = task_file
        captured["content"] = task_file.read_text(encoding="utf-8")
        captured["exists"] = task_file.exists()
        return Completed(0, "План готов. ID задачи: abcdef0123\n", "")

    fake = CallableRunner(runner)
    result = TaskControl(tmp_path, runner=fake).plan(request="Do the thing", title="T")

    assert result.ok is True
    assert result.task_id == "abcdef0123"
    assert captured["content"] == "Do the thing"
    assert captured["exists"] is True
    assert not captured["path"].exists()


def test_plan_uses_explicit_task_file(tmp_path: Path):
    task_file = tmp_path / "request.txt"
    task_file.write_text("From file", encoding="utf-8")
    captured: dict[str, Any] = {}

    def runner(payload):
        captured["payload"] = payload
        return Completed(0, "План готов. ID задачи: abcdef0123\n", "")

    fake = CallableRunner(runner)
    result = TaskControl(tmp_path, runner=fake).plan(task_file=task_file, title="T")

    assert result.ok is True
    argv = fake.calls[0]["argv"]
    assert _argv_value(argv, "--task-file") == str(task_file)
    assert task_file.read_text(encoding="utf-8") == "From file"


def test_plan_requires_request_or_task_file(tmp_path: Path):
    result = TaskControl(tmp_path, runner=FakeRunner()).plan()

    assert result.ok is False
    assert result.exit_code == 2
    assert "task_file" in (result.error or "") or "request" in (result.error or "")


def test_plan_analysis_only_flag(tmp_path: Path):
    runner = FakeRunner([Completed(0, "План готов. ID задачи: abcdef0123\n", "")])
    TaskControl(tmp_path, runner=runner).plan(request="x", title="T", analysis_only=True)

    assert "--analysis-only" in runner.calls[0]["argv"]


def test_plan_missing_task_file_is_invalid(tmp_path: Path):
    result = TaskControl(tmp_path, runner=FakeRunner()).plan(
        task_file=tmp_path / "missing.txt", title="T"
    )

    assert result.ok is False
    assert result.exit_code == 2
    assert "не найден" in (result.error or "")


def test_resume_builds_cli_payload(tmp_path: Path):
    runner = FakeRunner([Completed(0, "Продолжено\n", "")])
    result = TaskControl(tmp_path, runner=runner).resume("abcdef0123", timeout=77)

    assert result.ok is True
    assert result.task_id == "abcdef0123"
    argv = runner.calls[0]["argv"]
    assert argv[:2] == ["resume", "abcdef0123"]
    assert _argv_value(argv, "--timeout") == "77"


def test_status_returns_cli_output(tmp_path: Path):
    runner = FakeRunner([Completed(0, "abcdef0123  [created]  Test task\n", "")])
    result = TaskControl(tmp_path, runner=runner).status()

    assert result.ok is True
    assert result.output.startswith("abcdef0123")
    assert runner.calls[0]["argv"] == ["status"]


def test_actions_do_not_print(tmp_path: Path, capsys):
    runner = FakeRunner([Completed(0, "Создана задача AI Team: abcdef0123\n", "")])
    TaskControl(tmp_path, runner=runner).submit("Do it")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


# ---------------------------------------------------------------------------
# Store-backed actions: real transactional behavior and lock ordering
# ---------------------------------------------------------------------------


def test_pause_sets_pause_requested(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="planning")

    result = TaskControl(tmp_path).pause(item["id"])

    assert result.ok is True
    assert result.exit_code == 0
    assert result.task_id == item["id"]
    latest = store.load(item["id"])
    assert latest["pause_requested"] is True
    assert latest["revision"] > item["revision"]


def test_pause_rejects_non_pausable_status(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="cancelled")

    result = TaskControl(tmp_path).pause(item["id"])

    assert result.ok is False
    assert result.exit_code == 1
    assert "Пауза" in (result.error or "")
    assert store.load(item["id"])["pause_requested"] is False


def test_pause_rejects_completed_auto_pipeline(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="executing", auto_pipeline_complete=True)

    result = TaskControl(tmp_path).pause(item["id"])

    assert result.ok is False
    assert "Пауза" in (result.error or "")
    assert store.load(item["id"])["pause_requested"] is False


def test_cancel_marks_cancelled_and_keeps_project_files(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="planned")
    (tmp_path / "keep.txt").write_text("keep", encoding="utf-8")

    result = TaskControl(tmp_path).cancel(item["id"])

    assert result.ok is True
    latest = store.load(item["id"])
    assert latest["status"] == "cancelled"
    assert "Отменена" in latest["error"]
    assert (tmp_path / "keep.txt").exists()
    assert result.task is not None
    assert result.task["status"] == "cancelled"


def test_cancel_rejects_active_status(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="executing")

    result = TaskControl(tmp_path).cancel(item["id"])

    assert result.ok is False
    assert "Нельзя отменить" in (result.error or "")
    assert store.load(item["id"])["status"] == "executing"


def test_cancel_rejects_when_task_lock_held(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="planned")
    lock_path = store.directory / f"task-{item['id']}.lock"

    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = TaskControl(tmp_path).cancel(item["id"])
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    assert result.ok is False
    assert "выполняется" in (result.error or "")
    assert store.load(item["id"])["status"] == "planned"


def test_delete_removes_record_and_keeps_lock_file(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="planned")

    result = TaskControl(tmp_path).delete(item["id"])

    assert result.ok is True
    assert result.task is not None
    assert result.task["id"] == item["id"]
    assert not store.task_path(item["id"]).exists()
    # The per-task lock is intentionally retained (unlinking a flocked inode
    # could let another process create a new, unlocked inode).
    assert (store.directory / f"task-{item['id']}.lock").exists()


def test_delete_rejects_active_status(tmp_path: Path):
    store = TaskStore(tmp_path)
    item = _make_task(store, status="planning")

    result = TaskControl(tmp_path).delete(item["id"])

    assert result.ok is False
    assert "активном" in (result.error or "")
    assert store.task_path(item["id"]).exists()


@pytest.mark.parametrize("action", ["pause", "cancel", "delete"])
def test_invalid_task_id_is_rejected_without_dispatch(action: str, tmp_path: Path):
    runner = FakeRunner()
    control = TaskControl(tmp_path, runner=runner)

    result = getattr(control, action)("BAD")

    assert result.ok is False
    assert result.exit_code == 2
    assert "ID" in (result.error or "")
    assert runner.calls == []


def test_store_actions_use_store_payload(tmp_path: Path):
    runner = FakeRunner(
        [Completed(0, json.dumps({"task": {"id": "abcdef0123", "status": "cancelled"}}), "")]
    )
    result = TaskControl(tmp_path, runner=runner).cancel("abcdef0123")

    assert result.ok is True
    assert result.task is not None
    assert result.task["status"] == "cancelled"
    payload = runner.calls[0]
    assert payload["kind"] == "store"
    assert payload["op"] == "cancel"
    assert payload["task_id"] == "abcdef0123"


def test_store_error_via_fake_runner(tmp_path: Path):
    runner = FakeRunner(
        [Completed(1, "", "Нельзя отменить задачу: статус изменился или уже завершён.")]
    )
    result = TaskControl(tmp_path, runner=runner).cancel("abcdef0123")

    assert result.ok is False
    assert result.exit_code == 1
    assert "Нельзя отменить" in (result.error or "")


# ---------------------------------------------------------------------------
# Default subprocess runner: timeouts and launch failures stay structured
# ---------------------------------------------------------------------------


def test_subprocess_runner_timeout(monkeypatch, tmp_path: Path):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout"))

    monkeypatch.setattr("ai_team.task_control.subprocess.run", fake_run)

    completed = SubprocessRunner(tmp_path).run(
        {"kind": "cli", "argv": ["status"], "timeout": 0.5}
    )

    assert completed.returncode == 124
    assert "лимит" in completed.stderr


def test_subprocess_runner_launch_failure(monkeypatch, tmp_path: Path):
    def fake_run(*args, **kwargs):
        raise OSError("no such file")

    monkeypatch.setattr("ai_team.task_control.subprocess.run", fake_run)

    completed = SubprocessRunner(tmp_path).run(
        {"kind": "cli", "argv": ["status"], "timeout": 1}
    )

    assert completed.returncode == 127
    assert "оркестратор" in completed.stderr


def test_subprocess_runner_spawns_cli_with_root(tmp_path: Path):
    script = tmp_path / "fake_cli.py"
    script.write_text("import sys\nprint(' '.join(sys.argv[1:]))\n", encoding="utf-8")

    completed = SubprocessRunner(tmp_path, orchestrator=script).run(
        {"kind": "cli", "argv": ["status"], "timeout": 5}
    )

    assert completed.returncode == 0
    tokens = completed.stdout.split()
    assert "--root" in tokens
    assert str(tmp_path) in tokens
    assert "status" in tokens