"""Bounded reaper for a live-but-stalled (non-child) lease/lock holder (#166/#182)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from ai_team import leases, process_reaper
from ai_team.dispatcher import Dispatcher
from ai_team.task_store import TaskStore

REPO = Path(__file__).resolve().parents[1]


def _holder_script(tmp_path: Path) -> Path:
    script = tmp_path / "holder.py"
    script.write_text(
        "import pathlib, sys, time\n"
        "from ai_team import leases\n"
        "mode, root, task_id, marker = sys.argv[1], pathlib.Path(sys.argv[2]), sys.argv[3], pathlib.Path(sys.argv[4])\n"
        "stream = None\n"
        "if mode in {'both', 'lock'}:\n"
        "    lock_path = leases.task_lock_path(root, task_id)\n"
        "    stream = open(lock_path, 'a+')\n"
        "    import fcntl\n"
        "    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)\n"
        "if mode in {'both', 'lease'}:\n"
        "    leases.acquire_lease(root, task_id, stage='execute')\n"
        "marker.write_text(str(__import__('os').getpid()))\n"
        "time.sleep(300)\n",
        encoding="utf-8",
    )
    return script


def _make_project(tmp_path: Path) -> tuple[Path, TaskStore, str]:
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    store = TaskStore(project)
    item = store.create("hung holder", "task with a stalled holder", [])
    item["status"] = "executing"
    item["active_stage"] = "execute"
    store.save(item)
    return project, store, item["id"]


def _wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _spawn_holder(script: Path, mode: str, project: Path, task_id: str, marker: Path,
                  tmp_path: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env.get("PYTHONPATH", "") if env.get("PYTHONPATH") else "")
    env["XDG_STATE_HOME"] = str(tmp_path / "state")
    return subprocess.Popen(
        [sys.executable, str(script), mode, str(project), task_id, str(marker)],
        env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _alive(pid: int) -> bool:
    stat = process_reaper.read_stat(pid)
    return stat is not None and stat.state != "Z"


def test_stopped_lease_holder_is_reaped_and_task_recovers(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, store, task_id = _make_project(tmp_path)
    script = _holder_script(tmp_path)
    marker = tmp_path / "holder.pid"
    holder = _spawn_holder(script, "both", project, task_id, marker, tmp_path)
    try:
        assert _wait_for(marker.exists)
        pid = int(marker.read_text())
        assert leases.lease_active(project, task_id)
        assert leases.task_lock_busy(project, task_id)
        os.kill(pid, signal.SIGSTOP)
        assert _wait_for(lambda: (process_reaper.read_stat(pid) or process_reaper.ProcStat(0, "", 0, 0, "")).state in {"T", "t"})

        dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
        status, item = dispatcher._handle_active_stage(store.load(task_id))

        assert status == "ready", (status, item)
        assert item["status"] == "interrupted"
        assert not _alive(pid), "stopped holder survived the reaper"
        assert leases.read_lease(project, task_id) is None
        assert not leases.task_lock_busy(project, task_id)
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_live_running_holder_is_not_reaped(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, store, task_id = _make_project(tmp_path)
    script = _holder_script(tmp_path)
    marker = tmp_path / "holder.pid"
    holder = _spawn_holder(script, "both", project, task_id, marker, tmp_path)
    try:
        assert _wait_for(marker.exists)
        pid = int(marker.read_text())
        dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
        status, _item = dispatcher._handle_active_stage(store.load(task_id))
        assert status == "busy"
        assert _alive(pid), "a healthy live holder must never be signalled"
        assert leases.read_lease(project, task_id) is not None
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_lease_holder_is_not_reaped_when_another_process_holds_the_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, store, task_id = _make_project(tmp_path)
    script = _holder_script(tmp_path)
    lock_marker = tmp_path / "lock.pid"
    lease_marker = tmp_path / "lease.pid"
    lock_holder = _spawn_holder(script, "lock", project, task_id, lock_marker, tmp_path)
    lease_holder = _spawn_holder(script, "lease", project, task_id, lease_marker, tmp_path)
    try:
        assert _wait_for(lock_marker.exists) and _wait_for(lease_marker.exists)
        lease_pid = int(lease_marker.read_text())
        os.kill(lease_pid, signal.SIGSTOP)
        assert _wait_for(lambda: (process_reaper.read_stat(lease_pid) or process_reaper.ProcStat(0, "", 0, 0, "")).state in {"T", "t"})

        dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
        outcome = dispatcher._reap_hung_lease_holder(task_id)

        assert outcome is not None and outcome.outcome == "intervention_required", outcome
        assert _alive(lease_pid), "ambiguous holder must not be signalled"
        assert leases.read_lease(project, task_id) is not None
        status, _item = dispatcher._handle_active_stage(store.load(task_id))
        assert status == "busy"
    finally:
        for proc in (lock_holder, lease_holder):
            proc.kill()
            proc.wait(timeout=5)
        leases.release_lease(project, task_id, pid=int(lease_marker.read_text()) if lease_marker.exists() else os.getpid())
