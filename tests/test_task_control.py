"""Tests for the Task Control seam (ticket #131, S1).

The module is the seam between task actions and either the existing CLI
(``submit``/``plan``/``resume``) or the module's own state-mutating subprocess
(``status``/``pause``/``cancel``/``delete``). All tests here use an injectable
fake runner; a few offline integration tests exercise the real subprocess with
an isolated ``XDG_STATE_HOME``.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from ai_team.task_control import ProcessResult, TaskControl
from ai_team.task_store import TaskStore


class FakeRunner:
    """Records calls and returns a canned process result."""

    def __init__(self, result: ProcessResult | None = None) -> None:
        self.result = result or ProcessResult(0, "", "")
        self.calls: list[dict[str, Any]] = []

    def run(self, argv: list[str], *, timeout: float | None, cwd: str | None) -> ProcessResult:
        self.calls.append({"argv": list(argv), "timeout": timeout, "cwd": cwd})
        return self.result


def _fake(result: ProcessResult | None = None) -> FakeRunner:
    return FakeRunner(result)


def _arg_value(argv: list[str], name: str) -> str | None:
    """Return ``--name value`` or ``--name=value`` from an argv list."""

    prefix = f"{name}="
    for index, arg in enumerate(argv):
        if arg == name:
            return argv[index + 1] if index + 1 < len(argv) else None
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    return None


def _json_result(payload: dict[str, Any]) -> ProcessResult:
    return ProcessResult(0, json.dumps(payload, ensure_ascii=False), "")


def _planned_task(
    root: Path,
    store: TaskStore,
    *,
    status: str = "planned",
    auto_pipeline: bool = True,
) -> dict[str, Any]:
    item = store.create(
        "Integration task",
        "Do the thing",
        [],
        auto_pipeline=auto_pipeline,
    )
    item["status"] = status
    store.save(item)
    return store.load(item["id"])


def _isolated_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, TaskStore]:
    root = tmp_path / "project"
    root.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return root, TaskStore(root)


# ---------------------------------------------------------------------------
# CLI-backed actions: submit / plan / resume
# ---------------------------------------------------------------------------


def test_submit_builds_existing_cli_command(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(0, "submitted", ""))
    result = TaskControl(root=tmp_path, runner=fake).submit(
        "Fix the parser",
        title="Parser fix",
        planner="router",
        reviewer="router",
        timeout=120,
    )

    assert result.ok and result.exit_code == 0
    assert len(fake.calls) == 1
    call = fake.calls[0]
    argv = call["argv"]
    assert argv[:7] == [sys.executable, "-P", "-m", "ai_team", "--root", str(tmp_path), "run"]
    assert argv[-1] == "Fix the parser"
    assert _arg_value(argv, "--title") == "Parser fix"
    assert _arg_value(argv, "--planner") == "router"
    assert _arg_value(argv, "--reviewer") == "router"
    assert call["timeout"] == 120
    assert call["cwd"] == str(tmp_path)


def test_submit_accepts_dash_leading_request(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(0, "submitted", ""))

    result = TaskControl(root=tmp_path, runner=fake).submit("-do not start")

    assert result.ok
    argv = fake.calls[0]["argv"]
    assert argv[-2] == "--"
    assert argv[-1] == "-do not start"


def test_submit_accepts_dash_leading_title(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(0, "submitted", ""))

    result = TaskControl(root=tmp_path, runner=fake).submit(
        "Do it", title="-weird title"
    )

    assert result.ok
    assert _arg_value(fake.calls[0]["argv"], "--title") == "-weird title"


def test_submit_rejects_empty_title(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(0, "ok", ""))

    result = TaskControl(root=tmp_path, runner=fake).submit("Do it", title="   ")

    assert not result.ok and result.exit_code == 2
    assert not fake.calls


def test_plan_rejects_empty_title(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(0, "ok", ""))

    result = TaskControl(root=tmp_path, runner=fake).plan("   ", "Do it")

    assert not result.ok and result.exit_code == 2
    assert not fake.calls


@pytest.mark.parametrize(
    "action,kwargs",
    [
        ("submit", {"planner": "bad"}),
        ("submit", {"reviewer": "bad"}),
        ("plan", {"planner": "bad"}),
        ("plan", {"reviewer": "bad"}),
    ],
)
def test_submit_plan_rejects_invalid_router(
    tmp_path: Path, action: str, kwargs: dict[str, str]
) -> None:
    fake = _fake(ProcessResult(0, "ok", ""))
    control = TaskControl(root=tmp_path, runner=fake)

    if action == "submit":
        result = control.submit("Do it", **kwargs)
    else:
        result = control.plan("T", "Do it", **kwargs)

    assert not result.ok and result.exit_code == 2
    assert not fake.calls


def test_submit_uses_default_timeout(tmp_path: Path) -> None:
    fake = _fake()
    TaskControl(root=tmp_path, runner=fake).submit("Do the thing")

    assert fake.calls[0]["timeout"] == 3600


def test_submit_rejects_empty_request(tmp_path: Path) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).submit("   ")

    assert not result.ok
    assert result.exit_code == 2
    assert "request" in result.diagnostic.lower()
    assert fake.calls == []


def test_plan_writes_request_to_temp_task_file(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def runner(argv: list[str], *, timeout: float | None, cwd: str | None) -> ProcessResult:
        captured["argv"] = list(argv)
        captured["timeout"] = timeout
        value = next(arg for arg in argv if arg.startswith("--task-file="))
        path = Path(value.split("=", 1)[1])
        captured["path"] = path
        captured["content"] = path.read_text(encoding="utf-8")
        return ProcessResult(0, "planned", "")

    result = TaskControl(root=tmp_path, runner=runner).plan(
        "My task", "Do the thing", timeout=60
    )

    assert result.ok
    assert captured["content"] == "Do the thing"
    assert "plan" in captured["argv"]
    assert "--title=My task" in captured["argv"]
    assert captured["timeout"] == 60
    assert not captured["path"].exists()


def test_plan_uses_existing_task_file(tmp_path: Path) -> None:
    task_file = tmp_path / "task.txt"
    task_file.write_text("provided request", encoding="utf-8")
    seen: dict[str, str] = {}

    def runner(argv: list[str], *, timeout: float | None, cwd: str | None) -> ProcessResult:
        value = next(arg for arg in argv if arg.startswith("--task-file="))
        seen["path"] = value.split("=", 1)[1]
        return ProcessResult(0, "ok", "")

    result = TaskControl(root=tmp_path, runner=runner).plan(
        "T", "ignored", task_file=task_file
    )

    assert result.ok
    assert Path(seen["path"]) == task_file
    assert task_file.exists()


def test_plan_rejects_empty_request(tmp_path: Path) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).plan("T", "  ")

    assert not result.ok and result.exit_code == 2
    assert fake.calls == []


def test_resume_builds_cli_with_id_and_timeout(tmp_path: Path) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).resume("abcdef0123", timeout=900)

    assert result.ok
    argv = fake.calls[0]["argv"]
    assert argv[:7] == [sys.executable, "-P", "-m", "ai_team", "--root", str(tmp_path), "resume"]
    assert argv[7] == "abcdef0123"
    assert argv[argv.index("--timeout") + 1] == "900"


def test_resume_rejects_invalid_task_id(tmp_path: Path) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).resume("not-an-id")

    assert not result.ok and result.exit_code == 2
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Structured status
# ---------------------------------------------------------------------------


def test_status_parses_task_records(tmp_path: Path) -> None:
    tasks = [{"id": "abcdef0123", "revision": 2, "status": "planned"}]
    fake = _fake(_json_result({"ok": True, "exit_code": 0, "tasks": tasks}))

    result = TaskControl(root=tmp_path, runner=fake).status()

    assert result.ok and result.exit_code == 0
    assert result.tasks == tuple(tasks)
    argv = fake.calls[0]["argv"]
    assert argv[:5] == [sys.executable, "-P", "-m", "ai_team.task_control", "status"]
    assert argv[5] == "--root"


def test_status_uses_default_timeout(tmp_path: Path) -> None:
    fake = _fake()

    TaskControl(root=tmp_path, runner=fake).status()

    assert fake.calls[0]["timeout"] == 30


def test_status_parses_empty_task_list(tmp_path: Path) -> None:
    fake = _fake(_json_result({"ok": True, "exit_code": 0, "tasks": []}))

    result = TaskControl(root=tmp_path, runner=fake).status()

    assert result.ok and result.tasks == ()


def test_status_maps_module_envelope_failure(tmp_path: Path) -> None:
    fake = _fake(
        _json_result({"ok": False, "exit_code": 2, "diagnostic": "storage unavailable"})
    )

    result = TaskControl(root=tmp_path, runner=fake).status()

    assert not result.ok
    assert result.exit_code == 2
    assert result.diagnostic == "storage unavailable"


# ---------------------------------------------------------------------------
# State-mutating actions: pause / cancel / delete
# ---------------------------------------------------------------------------


def test_pause_requires_expected_revision(tmp_path: Path) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).pause("abcdef0123")

    assert not result.ok and result.exit_code == 2
    assert "revision" in result.diagnostic.lower()
    assert fake.calls == []


def test_pause_passes_revision_and_parses_task(tmp_path: Path) -> None:
    task = {"id": "abcdef0123", "revision": 8, "pause_requested": True}
    fake = _fake(_json_result({"ok": True, "exit_code": 0, "task": task}))

    result = TaskControl(root=tmp_path, runner=fake).pause("abcdef0123", revision=7)

    assert result.ok and result.task == task
    argv = fake.calls[0]["argv"]
    assert argv[4] == "pause"
    assert argv[5] == "abcdef0123"
    assert argv[argv.index("--revision") + 1] == "7"


def test_cancel_passes_revision_and_parses_task(tmp_path: Path) -> None:
    task = {"id": "abcdef0123", "revision": 9, "status": "cancelled"}
    fake = _fake(_json_result({"ok": True, "exit_code": 0, "task": task}))

    result = TaskControl(root=tmp_path, runner=fake).cancel("abcdef0123", revision=8)

    assert result.ok and result.task == task
    argv = fake.calls[0]["argv"]
    assert argv[4] == "cancel"
    assert argv[argv.index("--revision") + 1] == "8"


def test_delete_passes_revision_and_parses_task(tmp_path: Path) -> None:
    task = {"id": "abcdef0123", "revision": 10, "deleted": True}
    fake = _fake(_json_result({"ok": True, "exit_code": 0, "task": task}))

    result = TaskControl(root=tmp_path, runner=fake).delete("abcdef0123", revision=9)

    assert result.ok and result.task == task
    argv = fake.calls[0]["argv"]
    assert argv[4] == "delete"
    assert argv[argv.index("--revision") + 1] == "9"


@pytest.mark.parametrize("revision", [True, False, -1, "7", 1.5])
def test_pause_rejects_invalid_revision(tmp_path: Path, revision: Any) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).pause("abcdef0123", revision=revision)

    assert not result.ok and result.exit_code == 2
    assert "revision" in result.diagnostic.lower()
    assert fake.calls == []


@pytest.mark.parametrize("task_id", ["ABC", "abcdef012", "abcdef01234", "abcdef012g"])
def test_state_actions_reject_invalid_task_ids(tmp_path: Path, task_id: str) -> None:
    fake = _fake()
    control = TaskControl(root=tmp_path, runner=fake)

    pause = control.pause(task_id, revision=1)
    cancel = control.cancel(task_id, revision=1)
    delete = control.delete(task_id, revision=1)
    resume = control.resume(task_id)

    for result in (pause, cancel, delete, resume):
        assert not result.ok and result.exit_code == 2
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Timeouts, exit codes, invalid root
# ---------------------------------------------------------------------------


def test_timeout_is_reported_as_timed_out(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(124, "", "", True))

    result = TaskControl(root=tmp_path, runner=fake).status(timeout=5)

    assert not result.ok
    assert result.timed_out
    assert result.exit_code == 124
    assert "timed out" in result.diagnostic.lower()


@pytest.mark.parametrize("bad", [0, -1, True, "5", float("nan"), float("inf")])
def test_invalid_timeout_returns_structured_error(tmp_path: Path, bad: Any) -> None:
    fake = _fake()

    result = TaskControl(root=tmp_path, runner=fake).status(timeout=bad)

    assert not result.ok and result.exit_code == 2
    assert "timeout" in result.diagnostic.lower()
    assert fake.calls == []


def test_nonzero_exit_uses_stderr_diagnostic(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(3, "", "boom"))

    result = TaskControl(root=tmp_path, runner=fake).status()

    assert not result.ok and result.exit_code == 3 and result.diagnostic == "boom"


def test_cli_error_falls_back_to_stdout(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(1, "line1\nline2", ""))

    result = TaskControl(root=tmp_path, runner=fake).status()

    assert not result.ok and result.exit_code == 1 and result.diagnostic == "line2"


def test_invalid_root_returns_structured_error(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_text("x", encoding="utf-8")
    fake = _fake()

    result = TaskControl(root=file, runner=fake).status()

    assert not result.ok and result.exit_code == 2
    assert "root" in result.diagnostic.lower()
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Task records returned by CLI-backed actions
# ---------------------------------------------------------------------------


def test_submit_returns_task_record_from_cli_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)
    fake = _fake(ProcessResult(0, f"Создана задача AI Team: {item['id']}\n", ""))

    result = TaskControl(root=root, runner=fake).submit("Do it")

    assert result.ok
    assert result.task_id == item["id"]
    assert result.task is not None and result.task["id"] == item["id"]


def test_plan_returns_task_record_from_cli_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)
    fake = _fake(
        ProcessResult(0, f"План готов. ID задачи: {item['id']} (источник: router)\n", "")
    )

    result = TaskControl(root=root, runner=fake).plan("T", "Do it")

    assert result.ok
    assert result.task_id == item["id"]
    assert result.task is not None and result.task["id"] == item["id"]


def test_resume_returns_task_record_from_cli_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)
    fake = _fake(
        ProcessResult(
            0,
            f"Задача {item['id']} продолжена на этапе execute; статус: executing.\n",
            "",
        )
    )

    result = TaskControl(root=root, runner=fake).resume(item["id"])

    assert result.ok
    assert result.task_id == item["id"]
    assert result.task is not None and result.task["id"] == item["id"]


def test_plan_accepts_dash_leading_title(tmp_path: Path) -> None:
    fake = _fake(ProcessResult(0, "ok", ""))

    result = TaskControl(root=tmp_path, runner=fake).plan("-weird title", "Do it")

    assert result.ok
    assert "--title=-weird title" in fake.calls[0]["argv"]


def test_plan_resolves_relative_task_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = tmp_path / "caller"
    caller.mkdir()
    task_file = caller / "task.txt"
    task_file.write_text("relative request", encoding="utf-8")
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(caller)
    seen: dict[str, str] = {}

    def runner(argv: list[str], *, timeout: float | None, cwd: str | None) -> ProcessResult:
        value = next(arg for arg in argv if arg.startswith("--task-file="))
        seen["path"] = value.split("=", 1)[1]
        return ProcessResult(0, "ok", "")

    result = TaskControl(root=root, runner=runner).plan(
        "T", "ignored", task_file="task.txt"
    )

    assert result.ok
    assert Path(seen["path"]).is_absolute()
    assert Path(seen["path"]) == task_file.resolve()


def test_default_subprocess_status_reports_list_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)
    (store.directory / "broken.json").write_text("{not json", encoding="utf-8")

    result = TaskControl(root=root).status()

    assert not result.ok
    assert result.exit_code == 2
    assert result.diagnostic.startswith("Task list incomplete")
    assert any(task["id"] == item["id"] for task in result.tasks)


def test_default_subprocess_pause_rejects_manual_action_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = store.create("Manual task", "Do the thing", [], auto_pipeline=False)
    item["status"] = "planned"
    store.save(item)

    result = TaskControl(root=root).pause(item["id"], revision=item["revision"])

    assert not result.ok and result.exit_code == 2
    assert "manual action" in result.diagnostic.lower()
    assert store.load(item["id"])["pause_requested"] is False


def test_default_subprocess_cancel_rejects_stale_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = store.create("Stale task", "Do the thing", [], auto_pipeline=False)
    item["status"] = "planned"
    store.save(item)
    stale = item["revision"]

    bumped = store.load(item["id"])
    bumped["pause_requested"] = True
    store.save(bumped)

    result = TaskControl(root=root).cancel(item["id"], revision=stale)

    assert not result.ok and result.exit_code == 2
    assert "revision" in result.diagnostic.lower()
    assert store.load(item["id"])["status"] == "planned"


def test_default_subprocess_pause_rejects_stale_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store, auto_pipeline=True)
    stale = item["revision"]

    bumped = store.load(item["id"])
    bumped["error"] = "externally updated"
    store.save(bumped)

    result = TaskControl(root=root).pause(item["id"], revision=stale)

    assert not result.ok and result.exit_code == 2
    assert "revision" in result.diagnostic.lower()
    assert store.load(item["id"])["pause_requested"] is False


def test_default_subprocess_delete_rejects_stale_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store, auto_pipeline=False)
    stale = item["revision"]

    bumped = store.load(item["id"])
    bumped["error"] = "externally updated"
    store.save(bumped)

    result = TaskControl(root=root).delete(item["id"], revision=stale)

    assert not result.ok and result.exit_code == 2
    assert "revision" in result.diagnostic.lower()
    assert store.task_path(item["id"]).exists()


def test_default_subprocess_pause_allows_auto_pipeline_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = store.create("Auto task", "Do the thing", [], auto_pipeline=True)
    item["status"] = "executed"
    store.save(item)

    result = TaskControl(root=root).pause(item["id"], revision=item["revision"])

    assert result.ok
    assert store.load(item["id"])["pause_requested"] is True


# ---------------------------------------------------------------------------
# Real subprocess integration (offline, isolated state)
# ---------------------------------------------------------------------------


def test_default_subprocess_status_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)

    result = TaskControl(root=root).status()

    assert result.ok
    assert any(task["id"] == item["id"] for task in result.tasks)


def test_default_subprocess_pause_cancel_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)
    control = TaskControl(root=root)

    paused = control.pause(item["id"], revision=item["revision"])
    assert paused.ok
    assert paused.task is not None and paused.task["pause_requested"] is True
    assert store.load(item["id"])["pause_requested"] is True

    loaded = store.load(item["id"])
    cancelled = control.cancel(item["id"], revision=loaded["revision"])
    assert cancelled.ok
    assert cancelled.task is not None and cancelled.task["status"] == "cancelled"
    # #160: cancel clears pause/resume intent in the same update.
    assert cancelled.task["pause_requested"] is False
    assert store.load(item["id"])["pause_requested"] is False

    deleted = control.delete(item["id"], revision=store.load(item["id"])["revision"])
    assert deleted.ok
    assert not store.task_path(item["id"]).exists()


def test_default_subprocess_pause_rejects_created_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = store.create("Created task", "Do the thing", [])
    control = TaskControl(root=root)

    result = control.pause(item["id"], revision=item["revision"])

    assert not result.ok and result.exit_code == 2
    assert "pause" in result.diagnostic.lower()
    assert store.load(item["id"])["pause_requested"] is False


def test_default_subprocess_cancel_rejects_reviewed_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store, status="reviewed")
    control = TaskControl(root=root)

    result = control.cancel(item["id"], revision=item["revision"])

    assert not result.ok and result.exit_code == 2
    assert "cancel" in result.diagnostic.lower()


def test_default_subprocess_delete_rejects_active_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store, status="executing")
    control = TaskControl(root=root)

    result = control.delete(item["id"], revision=item["revision"])

    assert not result.ok and result.exit_code == 2
    assert "active" in result.diagnostic.lower()
    assert store.task_path(item["id"]).exists()


def test_default_subprocess_rejects_busy_task_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, store = _isolated_project(tmp_path, monkeypatch)
    item = _planned_task(root, store)
    lock_path = store.directory / f"task-{item['id']}.lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = TaskControl(root=root).pause(item["id"], revision=item["revision"])
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    assert not result.ok and result.exit_code == 2
    assert "running" in result.diagnostic.lower() or "locked" in result.diagnostic.lower()
    assert store.load(item["id"])["pause_requested"] is False
