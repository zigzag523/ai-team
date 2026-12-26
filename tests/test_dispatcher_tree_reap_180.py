"""Regression: dispatcher timeout/stop reaps the whole runner tree (#159/#180)."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from ai_team import process_reaper
from ai_team.dispatcher import Dispatcher


def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    return project


def _writer_script(tmp_path: Path) -> Path:
    writer = tmp_path / "writer.py"
    writer.write_text(
        "import pathlib, sys, time\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "while True:\n"
        "    p.write_text(str(time.time()))\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    runner = tmp_path / "runner.py"
    runner.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
        "time.sleep(300)\n",
        encoding="utf-8",
    )
    return runner


def _alive(pid: int) -> bool:
    stat = process_reaper.read_stat(pid)
    return stat is not None and stat.state != "Z"


def test_terminate_child_reaps_grandchildren_and_stops_writer(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project = _make_project(tmp_path)
    log = tmp_path / "writes.log"
    runner = _writer_script(tmp_path)
    child = subprocess.Popen([sys.executable, str(runner), str(tmp_path / "writer.py"), str(log)])
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not log.exists():
            time.sleep(0.05)
        assert log.exists(), "grandchild writer never started"
        deadline = time.monotonic() + 10
        grandchild = None
        while time.monotonic() < deadline and grandchild is None:
            desc = process_reaper.descendants(child.pid)
            if desc:
                grandchild = desc[0].pid
            else:
                time.sleep(0.05)
        assert grandchild is not None and _alive(grandchild)

        dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
        dispatcher._child = child
        dispatcher._child_starttime = process_reaper.starttime_of(child.pid)
        dispatcher._terminate_child()

        assert not _alive(child.pid), "direct child survived _terminate_child"
        assert not _alive(grandchild), "grandchild survived _terminate_child"
        size = log.stat().st_size if log.exists() else 0
        time.sleep(0.5)
        assert (log.stat().st_size if log.exists() else 0) == size, \
            "grandchild kept writing after the dispatcher returned"
    finally:
        try:
            child.kill()
        except OSError:
            pass
        child.wait(timeout=5)


def test_default_runner_records_child_starttime(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    project = _make_project(tmp_path)
    dispatcher = Dispatcher(project)
    assert dispatcher._default_runner(["--help"], 30.0) == 0
    assert dispatcher._child_starttime is not None
    assert dispatcher._child_starttime.isdigit()
