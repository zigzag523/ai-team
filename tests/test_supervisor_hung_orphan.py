"""Regression: hung-teardown must reap the whole dispatcher process group.

The supervisor escalates SIGTERM→SIGKILL on a hung component, but
``DefaultLauncher.terminate`` signals only the dispatcher PID. The dispatcher is
started in its own session and runs the orchestrator as an untracked child in
the same process group, so the escalation left the orchestrator alive: it kept
the task lock and a restarted dispatcher saw the task as busy (stranded until
manual cleanup, restart budget burned).

The test uses the production launcher (``DefaultLauncher``) and the real
dispatcher/orchestrator with a fake ``codex`` that never returns, so the lock
is genuinely held by the orchestrator; the dispatcher is SIGSTOPped (SIGTERM
unhandleable) and the supervisor escalation must leave no lock holder. On the
buggy code the orchestrator survives and the lock stays held.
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
from ai_team.supervisor import DefaultLauncher, Supervisor, pid_identity, process_matches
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
    """PIDs with an open file description on the task lock (flock holder)."""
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
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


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
    item = store.create("hung teardown orphan", "task with a hung orchestrator", [],
                        baseline_commit=baseline)
    item["plan"] = "Do the work.\n\n## Разрешённые к изменению файлы\n- `base.txt`\n"
    item["status"] = "executing"
    item["active_stage"] = "execute"
    store.save(item)
    return project, store, item["id"]


def test_hung_teardown_reaps_dispatcher_process_group(tmp_path, monkeypatch):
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
    identity: str | None = None
    orchestrator_pid: int | None = None
    try:
        started = launcher.start(project, "dispatcher",
                                tmp_path / "state" / "dispatcher.log")
        dispatcher_pid = int(started["pid"])
        identity = started["identity"]

        # Wait until the orchestrator (not the dispatcher itself) holds the
        # task lock — that is the process the escalation must reap.
        def orchestrator_holds_lock() -> bool:
            return any(pid != dispatcher_pid for pid in _lock_holders(project, task_id))

        assert _wait_for(orchestrator_holds_lock), \
            "orchestrator did not take over the task lock"
        orchestrator_pid = next(pid for pid in _lock_holders(project, task_id)
                               if pid != dispatcher_pid)
        assert process_matches(dispatcher_pid, identity)
        assert os.path.exists(f"/proc/{orchestrator_pid}")

        # SIGSTOP: the dispatcher cannot handle SIGTERM, so escalation is the
        # only teardown path (the production hang scenario).
        os.kill(dispatcher_pid, signal.SIGSTOP)
        assert task_lock_busy(project, task_id)

        supervisor = Supervisor(project, launcher=launcher,
                                hang_threshold=5.0, interval=1.0)
        record = {"status": "running", "pid": dispatcher_pid,
                  "identity": identity, "restart_count": 0,
                  "restart_times": [], "next_retry_at": None}
        events: list[dict] = []
        supervisor._handle_hung(record, "dispatcher", 9999.0,
                                time.time(), events)

        assert not process_matches(dispatcher_pid, identity), \
            "dispatcher survived the escalation"
        assert not task_lock_busy(project, task_id), \
            "orphaned orchestrator still holds the task lock"
        if orchestrator_pid is not None:
            assert _wait_for(lambda: not _pid_alive(orchestrator_pid), timeout=5.0), \
                f"orphaned orchestrator {orchestrator_pid} survived the escalation"

        # Recovery: a fresh dispatcher must see a recoverable task, not "busy".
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


def test_default_launcher_terminate_keeps_single_pid_path_for_foreign_pids():
    """A PID this launcher did not start must use the single-PID path.

    Guards against killing an unrelated process group after PID reuse: the
    launcher has no group mapping for foreign PIDs, so it signals the leader
    only (and only when the identity still matches).
    """
    launcher = DefaultLauncher()
    foreign = subprocess.Popen(["sleep", "300"])
    try:
        outcome = launcher.terminate(foreign.pid, pid_identity(foreign.pid),
                                    grace=2.0)
        assert outcome in ("terminated", "killed")
        assert foreign.wait(timeout=5) is not None
    finally:
        if foreign.poll() is None:
            foreign.kill()
            foreign.wait(timeout=5)