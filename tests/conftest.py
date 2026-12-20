"""Global test isolation for AI Team.

Every test runs with private temporary HOME and XDG_* directories (via
``monkeypatch`` so per-test overrides and teardown stay consistent) and without
ambient LLM/Telegram credentials. This guarantees unit/integration runs never
read or write real ``~/.local/state/ai-team`` cooldowns, budgets, task queues,
supervisor locks or router config.

Markers:
- ``fast``: default for unmarked unit/regression tests;
- ``integration``: marked explicitly on multi-component scenario tests;
- ``soak``: bounded stress/durability runs.
"""
from __future__ import annotations

import pytest

_SECRET_ENV_VARS = (
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "AI_TEAM_BOT_TOKEN",
)


@pytest.fixture(autouse=True)
def _isolate_home_and_xdg(tmp_path, monkeypatch):
    for sub in ("state", "config", "cache", "data", "home"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    for var in _SECRET_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    # Avoid inheriting a live Telegram/Supervisor poller lock or paid opt-ins.
    monkeypatch.delenv("AI_TEAM_TELEGRAM_SMOKE", raising=False)


def pytest_collection_modifyitems(items):
    for item in items:
        if not (item.get_closest_marker("integration") or item.get_closest_marker("soak")):
            item.add_marker(pytest.mark.fast)
