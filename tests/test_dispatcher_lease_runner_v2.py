"""Lease v2: runner ownership, pre-lock ambiguity and busy exit 75.

Regression tests for N-4/N-4b (RECOVERY DELTA #42): a live runner must never
be reclaimed/interrupted when its dispatcher died, a fresh spawn window must
hold instead of duplicating, a provably dead runner may be reclaimed, and a
lock-busy exit (75) must not be recorded as a task failure.
"""
from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ai_team import leases, process_reaper
from ai_team.dispatcher import Dispatcher, _load_dispatcher_state
from ai_team.task_store import TaskStore

REPO = Path(__file__).resolve().parents[1]
ORCHESTRATOR = REPO / ".codex" / "tools" / "ai_team_orchestrator.py"


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return root


def make_task(root: Path, status: str = "executing") -> str:
    store = TaskStore(root)
    item = store.create("lease test", "do the thing", [])
    item["status"] = status
    item["active_stage"] = "execute"
    store.save(item)
    return str(item["id"])


def spawn_sleep() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def identity(proc: subprocess.Popen) -> tuple[str, int]:
    return process_reaper.starttime_of(proc.pid), os.getpgid(proc.pid)


def acquire(root: Path, task_id: str, *, parent, runner,
            runner_pgid: int | None = None):
    """Spawn-owned lease; parent/runner are Popen objects or None."""
    p_pid, p_start = (parent.pid, process_reaper.starttime_of(parent.pid)) if parent else (None, None)
    r_pid, r_start = (runner.pid, process_reaper.starttime_of(runner.pid)) if runner else (None, None)
    r_pgid = runner_pgid if runner_pgid is not None else (os.getpgid(runner.pid) if runner else None)
    return leases.acquire_lease(
        root, task_id, stage="execute",
        pid=p_pid, identity=p_start,
        runner_pid=r_pid, runner_starttime=r_start, runner_pgid=r_pgid,
        owner="spawn",
    )


class Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    def send(self, event: str, text: str, min_interval: float | None = None) -> bool:
        self.events.append((event, text))
        return True


def test_live_runner_with_dead_parent_holds_task(project):
    task = make_task(project, "executing")
    parent = spawn_sleep()
    parent_start, _ = identity(parent)
    parent.kill()
    parent.wait(timeout=5)
    runner = spawn_sleep()
    try:
        acquire(project, task, parent=parent, runner=runner)
        assert leases.lease_state(project, task) == "active"
        dispatcher = Dispatcher(project, runner=lambda args, timeout: 0,
                               notifier=Recorder())
        state, item = dispatcher._handle_active_stage(dispatcher.store.load(task))
        assert state == "busy"
        assert dispatcher.store.load(task)["status"] == "executing"
        assert leases.read_lease(project, task) is not None
        # No duplicate execution while the live runner owns the task.
        assert dispatcher._lease_task is None
    finally:
        runner.kill()
        runner.wait(timeout=5)


def test_fresh_spawn_window_with_live_group_is_ambiguous(project):
    task = make_task(project, "executing")
    parent = spawn_sleep()
    parent_start, _ = identity(parent)
    parent.kill()
    parent.wait(timeout=5)
    live_group = spawn_sleep()
    try:
        lease = leases.acquire_lease(
            project, task, stage="execute",
            pid=parent.pid, identity=parent_start, owner="spawn",
        )
        # Spawn window: no runner recorded, but a live process in the group.
        lease["runner_pgid"] = os.getpgid(live_group.pid)
        leases.write_json_file(leases.lease_path(project, task), lease)
        assert leases.lease_state(project, task) == "ambiguous"
        recorder = Recorder()
        dispatcher = Dispatcher(project, runner=lambda args, timeout: 0,
                               notifier=recorder)
        state, item = dispatcher._handle_active_stage(dispatcher.store.load(task))
        assert state == "busy"
        assert dispatcher.store.load(task)["status"] == "executing"
        assert leases.read_lease(project, task) is not None
        assert any(event == "ambiguous_lease" for event, _ in recorder.events)
    finally:
        live_group.kill()
        live_group.wait(timeout=5)


def test_dead_runner_is_reclaimed_and_task_interrupted(project):
    task = make_task(project, "executing")
    orphan = spawn_sleep()
    orphan_start, orphan_pgid = identity(orphan)
    orphan.kill()
    orphan.wait(timeout=5)
    acquire(project, task, parent=orphan, runner=orphan, runner_pgid=orphan_pgid)
    assert leases.lease_state(project, task) == "stale"
    assert len(leases.reclaim_stale_leases(project)) == 1
    assert leases.read_lease(project, task) is None

    calls: list[list[str]] = []

    def fake_runner(args, timeout):
        calls.append(list(args))
        return 0

    dispatcher = Dispatcher(project, runner=fake_runner)
    state, item = dispatcher._handle_active_stage(dispatcher.store.load(task))
    assert state == "ready"
    assert item["status"] == "interrupted"
    assert item["interrupted_stage"] == "execute"
    # The task is not run twice while the orphan is still the recorded owner.
    assert calls == []
    result = dispatcher.step()
    assert result["action"] == "ran"
    assert result["task"] == task


def test_busy_exit_75_is_not_a_task_failure(project):
    task = make_task(project, "executing")
    dispatcher = Dispatcher(project, runner=lambda args, timeout: 0)
    dispatcher._after_run(task, "executing", 75, time.time())
    state = _load_dispatcher_state(project)
    assert state["task_failures"] == {}, "lock contention must not backoff the task"
    # Contrast: a real failure still records backoff.
    dispatcher._after_run(task, "executing", 1, time.time())
    state = _load_dispatcher_state(project)
    assert state["task_failures"][task]["count"] == 1


def test_v1_fresh_dead_lease_is_ambiguous_then_stale(project):
    task = make_task(project, "executing")
    dead = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    start = process_reaper.starttime_of(dead.pid)
    dead.kill()
    dead.wait(timeout=5)
    # Legacy v1 record (no recorded group), fresh heartbeat.
    lease = {
        "schema_version": 1,
        "task_id": task,
        "pid": dead.pid,
        "identity": start,
        "stage": "execute",
        "acquired_at": leases.iso_from_ts(time.time()),
        "heartbeat_at": leases.iso_from_ts(time.time()),
    }
    leases.write_json_file(leases.lease_path(project, task), lease)
    assert leases.lease_state(project, task) == "ambiguous"
    assert leases.reclaim_stale_leases(project) == []
    # Aged past the legacy grace: a real orphan.
    lease["heartbeat_at"] = leases.iso_from_ts(time.time() - 120)
    leases.write_json_file(leases.lease_path(project, task), lease)
    assert leases.lease_state(project, task) == "stale"
    assert len(leases.reclaim_stale_leases(project)) == 1


def test_dispatcher_treats_lock_busy_exit_2_as_contention(project):
    task = make_task(project, "executing")
    lock_path = leases.task_lock_path(project, task)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    dispatcher = Dispatcher(project, runner=lambda args, timeout: 2)
    with open(lock_path, "a+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        dispatcher._after_run(task, "executing", 2, time.time())
        assert _load_dispatcher_state(project)["task_failures"] == {}, (
            "orchestrator could not acquire the lock: contention, not failure")
    # With the lock free the same exit 2 is a real failure.
    dispatcher._after_run(task, "executing", 2, time.time())
    state = _load_dispatcher_state(project)
    assert state["task_failures"][task]["count"] == 1


def test_orchestrator_lock_busy_returns_2(project):
    task = make_task(project, "interrupted")
    lock_path = leases.task_lock_path(project, task)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        result = subprocess.run(
            [sys.executable, str(ORCHESTRATOR), "--root", str(project),
             "resume", task],
            env=env, capture_output=True, text=True, timeout=120,
        )
        # The orchestrator reports lock contention as its generic error exit 2;
        # the Dispatcher maps "exit 2 while the lock is still held" to
        # contention (no task failure/backoff).
        assert result.returncode == 2, result.stderr
        assert "уже выполняется другим процессом" in result.stderr