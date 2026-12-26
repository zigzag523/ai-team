"""Tests for the attribution-first process-tree reaping primitive (#178)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

import ai_team.process_reaper as pr


def _spawn(code: str, **kwargs) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs,
    )


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@pytest.fixture
def cleanup():
    procs: list[subprocess.Popen] = []

    def track(proc: subprocess.Popen) -> subprocess.Popen:
        procs.append(proc)
        return proc

    yield track
    for proc in procs:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass


def test_identity_reads_current_process():
    stat = pr.read_stat(os.getpid())
    assert stat is not None
    assert stat.pid == os.getpid()
    assert stat.starttime == pr.starttime_of(os.getpid())
    assert stat.pgrp == os.getpgrp()


def test_guards_never_signal_self_parent_or_low_pids():
    assert pr.reap_process(os.getpid()).outcome == "forbidden"
    assert pr.reap_process(os.getppid()).outcome == "forbidden"
    assert pr.reap_process(1).outcome == "forbidden"
    assert pr.reap_group(0).outcome == "forbidden"
    assert pr.reap_group(1).outcome == "forbidden"
    assert pr.reap_group(os.getpgrp()).outcome == "forbidden"
    assert pr.reap_tree(os.getpid()).outcome == "forbidden"


def test_starttime_mismatch_refuses_reused_pid(cleanup):
    child = cleanup(_spawn("import time; time.sleep(30)"))
    outcome = pr.reap_process(child.pid, expected_starttime="0")
    assert outcome.outcome == "forbidden"
    assert child.poll() is None


def test_foreign_group_and_forbidden_pgid(cleanup):
    child = cleanup(_spawn("import time; time.sleep(30)", start_new_session=True))
    own_group = os.getpgid(child.pid)
    outcome = pr.reap_group(own_group, leader_pid=child.pid, leader_identity="0")
    assert outcome.outcome == "forbidden"
    assert child.poll() is None
    outcome = pr.reap_process(child.pid, expected_pgrp=os.getpgrp() + 12345)
    assert outcome.outcome == "forbidden"
    assert child.poll() is None


def test_dead_leader_without_permission_is_intervention_required(cleanup):
    child = cleanup(_spawn(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "time.sleep(0.4)\n"
        "time.sleep(30)\n",
        start_new_session=True,
    ))
    pgid = os.getpgid(child.pid)
    grandchild_deadline = time.monotonic() + 5
    while time.monotonic() < grandchild_deadline:
        members = [m for m in pr.group_members(pgid) if m.pid != child.pid]
        if members:
            break
        time.sleep(0.05)
    # Kill the leader only; its descendant keeps the group alive.
    os.kill(child.pid, signal.SIGKILL)
    child.wait(timeout=5)
    outcome = pr.reap_group(pgid, leader_pid=child.pid, dead_leader_ok=False)
    assert outcome.outcome == "intervention_required"
    assert pr.group_members(pgid), "member must not be signalled without permission"
    # With explicit permission the recorded group is reaped.
    outcome = pr.reap_group(pgid, leader_pid=child.pid, dead_leader_ok=True, grace=0.5, kill_grace=2.0)
    assert outcome.success
    assert pr.group_members(pgid) == []


def test_stopped_process_is_reaped(cleanup):
    child = cleanup(_spawn("import time; time.sleep(30)"))
    assert _wait_for(lambda: child.poll() is None)
    os.kill(child.pid, signal.SIGSTOP)
    assert _wait_for(lambda: (pr.read_stat(child.pid) or pr.ProcStat(0, "", 0, 0, "")).state in {"T", "t"})
    outcome = pr.reap_process(child.pid, expected_starttime=pr.starttime_of(child.pid), grace=2.0)
    assert outcome.outcome in {"terminated", "killed"}
    assert not pr._still_same(child.pid, pr.starttime_of(child.pid) or "")


def test_term_ignoring_process_is_killed(cleanup, tmp_path):
    marker = tmp_path / "ready"
    child = cleanup(_spawn(
        "import signal, time, pathlib\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(marker)!r}).write_text('ready')\n"
        "time.sleep(30)\n",
    ))
    assert _wait_for(marker.exists)
    outcome = pr.reap_process(child.pid, expected_starttime=pr.starttime_of(child.pid),
                              grace=0.3, kill_grace=2.0)
    assert outcome.outcome == "killed"
    child.wait(timeout=5)


def test_tree_reaps_descendants_and_leaves_sibling(cleanup):
    sibling = cleanup(_spawn("import time; time.sleep(30)"))
    parent = cleanup(_spawn(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "time.sleep(30)\n",
    ))
    assert _wait_for(lambda: len(pr.descendants(parent.pid)) >= 1)
    child_pid = pr.descendants(parent.pid)[0].pid
    outcome = pr.reap_tree(parent.pid, expected_starttime=pr.starttime_of(parent.pid), grace=2.0)
    assert outcome.success
    assert pr.read_stat(parent.pid) is None or not pr._is_live(pr.read_stat(parent.pid))
    assert pr.read_stat(child_pid) is None or not pr._is_live(pr.read_stat(child_pid))
    assert sibling.poll() is None, "unrelated sibling must not be signalled"


def test_already_dead_outcome(cleanup):
    child = _spawn("pass")
    child.wait(timeout=5)
    assert pr.reap_process(child.pid).outcome == "already-dead"
    assert pr.reap_tree(child.pid).outcome == "already-dead"
    assert pr.reap_group(child.pid + 1000).outcome in {"already-dead", "forbidden"}


def test_find_processes_enumerates_live_holder(cleanup):
    child = cleanup(_spawn("import time; time.sleep(30)"))
    found = pr.find_processes(lambda stat: stat.pid == child.pid)
    assert len(found) == 1
    assert found[0].starttime == pr.starttime_of(child.pid)
