"""Test isolation for AI Team.

AI Team resolves its state, configuration and caches through ``$XDG_STATE_HOME``,
``$XDG_CONFIG_HOME``, ``$XDG_DATA_HOME`` and ``$XDG_CACHE_HOME`` (falling back to
``~/.local/state`` and ``~/.config``).  Without a conftest the test suite wrote
throw-away project directories, supervisor state and fake provider errors into the
developer's real ``~/.local/state/ai-team`` tree; those artifacts then showed up in
``scripts/ai-team-service status`` (for example a bogus ``paidp`` provider with a
recent failure) and the state directory grew without bound.

Redirect all XDG roots to a per-session temporary directory *before* any test
module is imported.  Tests that need their own isolated roots still set the
variables themselves (monkeypatch / patch.dict / unittest.mock.patch) and win.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

_SESSION_XDG_ROOT = Path(tempfile.mkdtemp(prefix="ai-team-tests-xdg-"))

for _variable, _subdir in (
    ("XDG_STATE_HOME", "state"),
    ("XDG_CONFIG_HOME", "config"),
    ("XDG_DATA_HOME", "data"),
    ("XDG_CACHE_HOME", "cache"),
):
    _target = _SESSION_XDG_ROOT / _subdir
    _target.mkdir(parents=True, exist_ok=True)
    os.environ[_variable] = str(_target)


def _cleanup() -> None:
    shutil.rmtree(_SESSION_XDG_ROOT, ignore_errors=True)


atexit.register(_cleanup)
