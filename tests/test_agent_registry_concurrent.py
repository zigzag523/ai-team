from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_WORKER = """
import sys
import time

sys.path.insert(0, {repo!r})
from ai_team import agent_registry as ar

original = ar.save_agent_state


def slow_save(state):
    # Widen the read-modify-write window so two processes overlap it.
    time.sleep(0.4)
    original(state)


ar.save_agent_state = slow_save
for _ in range(10):
    ar.record_agent_result("coder", True)
"""


@pytest.mark.skipif(os.name != "posix", reason="cross-process fix uses flock (POSIX)")
def test_concurrent_agent_result_updates_are_not_lost(tmp_path: Path) -> None:
    """Two processes incrementing the same counter must not lose an update.

    Regression test for the missing inter-process lock in
    ai_team/agent_registry.record_agent_result: both readers can observe the
    same old counter and the last writer wins, losing the other increment.
    """
    config_home = tmp_path / "config"
    env = dict(os.environ, XDG_CONFIG_HOME=str(config_home))
    code = _WORKER.format(repo=str(REPO_ROOT))

    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(2)
    ]
    for process in processes:
        output = process.communicate(timeout=30)[0]
        assert process.returncode == 0, output

    from ai_team.agent_registry import load_agent_state

    previous = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = str(config_home)
    try:
        state = load_agent_state()
    finally:
        if previous is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = previous

    # 2 processes x 10 increments = 20; a lost update leaves 10 here.
    assert state["agents"]["coder"]["successes"] == 20