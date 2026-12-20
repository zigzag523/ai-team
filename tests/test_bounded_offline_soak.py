"""Bounded offline soak test selectable via `pytest -m soak`.

Invokes the repository's own offline persistence soak harness with FakeAPI that
raises on any network call (`scripts/telegram_controller_soak.py --run`). Uses an
isolated temporary HOME and XDG_* state/config for the subprocess so it cannot
touch real router cooldowns, budgets or tasks. Bounded to 400 updates (~1s), no
Telegram, no LLM, no Android device — NOT device or live-service verification.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.soak

TEAM_ROOT = Path(__file__).resolve().parents[1]
SOAK_SCRIPT = TEAM_ROOT / "scripts" / "telegram_controller_soak.py"


def test_offline_telegram_persistence_soak_400_updates(tmp_path):
    home = tmp_path / "home"
    state = tmp_path / "state"
    cfg = tmp_path / "config"
    for p in (home, state, cfg):
        p.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHON": sys.executable,
        "PYTHONPATH": str(TEAM_ROOT),
        "HOME": str(home),
        "XDG_STATE_HOME": str(state),
        "XDG_CONFIG_HOME": str(cfg),
    }
    proc = subprocess.run(
        [sys.executable, str(SOAK_SCRIPT), "--run", "--iterations", "400"],
        cwd=str(TEAM_ROOT), env=env, capture_output=True, text=True, timeout=90,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OFFLINE SOAK PASSED" in proc.stdout
    # Subprocess received isolated HOME/XDG; it must not touch <fake_home>/.local/state:
    assert not (home / ".local" / "state").exists()
