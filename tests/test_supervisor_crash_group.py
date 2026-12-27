"""Regression: supervisor crash path must reap the recorded group (#158).

The dispatcher is SIGKILLed while it runs the orchestrator (which holds the task
lock). After one supervisor tick the recorded group must be reaped: no lock
holder remains and a fresh dispatcher must see a recoverable task, not busy.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable

from ai_team.dispatcher import Dispatcher
from ai_team.leases import task_lock_busy
from ai_team.supervisor import DefaultLauncher, Supervisor
from ai_team.task_store import TaskStore


def _wait_for(predicate: Callable[[], bool], timeout: float = 30.0,
              interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _lock_holders(project: Path, task_id: str) -> list[int]:
    from ai_team.leases import task_lock_path

    lock_path = task_lock_path(project, task_id)
    holders: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            for fd in (entry / "fd").iterdir():
                try:
                    if os.path.realpath(fd.readlink()) == os.path.realpath(lock_path):
                        holders.append(int(entry.name))
                except OSError:
                    pass
        except OSError:
            pass
    return holders


def _pid_alive(pid: int) -> bool:
    # A zombie is dead for supervision purposes (same rule as supervision.pid_is_alive).
    from ai_team import process_reaper

    stat = process_reaper.read_stat(pid)
    return stat is not None and stat.state != "Z"


def _make_project(tmp_path: Path) -> tuple[Path, TaskStore, str]:
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"],
                   cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=project, check=True)
    (project / "base.txt").write_text("base\n")
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=project, check=True)
    baseline = subprocess.run(["git", "rev-parse", "HEAD"], cwd=project, check=True,
                             capture_output=True, text=True).stdout.strip()

    store = TaskStore(project)
    item = store.create("crash orphan", "task with an orphaned orchestrator", [],
                        baseline_commit=baseline)
    item["plan"] = "Do the work.\n\n## Разрешённые к изменению файлы\n- `base.txt`\n"
    item["status"] = "executing"
    item["active_stage"] = "execute"
    store.save(item)
    return project, store, item["id"]


def test_crash_path_reaps_dispatcher_group_before_recording_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    project, store, task_id = _make_project(tmp_path)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    codex = fake_bin / "codex"
    codex.write_text("#!/bin/sh\nsleep 3600\n")
    codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    launcher = DefaultLauncher()
    dispatcher_pid: int | None = None
    orchestrator_pid: int | None = None
    try:
        started = launcher.start(project, "dispatcher",
                                 tmp_path / "state" / "dispatcher.log")
        dispatcher_pid = int(started["pid"])
        identity = started["identity"]

        def orchestrator_holds_lock() -> bool:
            return any(pid != dispatcher_pid for pid in _lock_holders(project, task_id))

        assert _wait_for(orchestrator_holds_lock), \
            "orchestrator did not take over the task lock"
        orchestrator_pid = next(pid for pid in _lock_holders(project, task_id)
                               if pid != dispatcher_pid)
        assert os.path.exists(f"/proc/{orchestrator_pid}")

        # SIGKILL: the dispatcher dies abnormally (crash path, not the hang path).
        os.kill(dispatcher_pid, signal.SIGKILL)
        assert _wait_for(lambda: not _pid_alive(dispatcher_pid))
        assert task_lock_busy(project, task_id), "precondition: orphan still holds the lock"

        supervisor = Supervisor(project, launcher=launcher,
                                hang_threshold=5.0, interval=1.0)
        record = {"status": "running", "pid": dispatcher_pid,
                  "identity": identity, "restart_count": 0,
                  "restart_times": [], "next_retry_at": None}
        events: list[dict] = []
        supervisor._supervise(record, "dispatcher", time.time(), events)

        assert record["status"] == "crashed", record
        assert any(e.get("event") == "crashed" for e in events), events
        assert not task_lock_busy(project, task_id), \
            "orphaned orchestrator still holds the task lock after the crash"
        if orchestrator_pid is not None:
            assert _wait_for(lambda: not _pid_alive(orchestrator_pid), timeout=5.0), \
                f"orphaned orchestrator {orchestrator_pid} survived the crash reap"

        fresh_dispatcher = Dispatcher(project, runner=lambda args, timeout: 0,
                                      notifier=None)
        status, _fresh = fresh_dispatcher._handle_active_stage(store.load(task_id))
        assert status != "busy", f"task still blocked behind an orphan: {status}"
    finally:
        if dispatcher_pid is not None:
            try:
                os.killpg(dispatcher_pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def test_live_leader_without_identity_is_never_signalled(tmp_path):
    """A recorded group whose leader is still alive but whose identity is
    unknown (recorded as None) must never be signalled: without a positive
    starttime match we cannot rule out PID reuse, so the reap fails closed.
    """
    from ai_team.supervisor import DefaultLauncher
    from ai_team.supervision import pid_identity

    # Spawn a fresh session leader so pgid == child pid and != our own pgrp.
    child = subprocess.Popen(
        ["sleep", "30"],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert pid_identity(child.pid) is not None, "precondition: live child has an identity"
        launcher = DefaultLauncher()
        launcher._groups[child.pid] = os.getpgid(child.pid)

        outcome = launcher.reap_group_after_crash(child.pid, identity=None)

        assert outcome == "forbidden", outcome
        assert child.poll() is None, \
            "a live process without a positive identity must not be signalled"
    finally:
        child.poll()
        if child.poll() is None:
            try:
                os.killpg(os.getpgid(child.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
