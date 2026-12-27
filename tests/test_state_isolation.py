"""Regression tests for test-run isolation (see tests/conftest.py).

Historical defect: the suite ran against the developer's real
``$XDG_STATE_HOME/ai-team`` (or ``~/.local/state/ai-team``), creating tens of
thousands of throw-away project/supervisor directories and fake provider errors
(``paidp``) that then surfaced in ``scripts/ai-team-service status``.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ai_team import router_diagnostics, supervisor, task_store


class TestXdgStateIsolation(unittest.TestCase):
    def test_xdg_roots_point_at_session_temp_dir(self) -> None:
        temp_root = Path(tempfile.gettempdir()).resolve()
        for variable in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            value = os.environ.get(variable)
            self.assertTrue(value, f"{variable} must be set by tests/conftest.py")
            path = Path(value).resolve()
            self.assertTrue(
                path.is_relative_to(temp_root),
                f"{variable}={value} escapes the temp dir; tests would pollute real user state",
            )
            # Never the real user's ~/.local/state or ~/.config tree.
            self.assertNotEqual(path, (Path.home() / ".local" / "state").resolve())
            self.assertNotEqual(path, (Path.home() / ".config").resolve())

    def test_default_state_paths_resolve_under_isolated_root(self) -> None:
        state_home = Path(os.environ["XDG_STATE_HOME"])
        self.assertTrue(router_diagnostics.diagnostics_path().is_relative_to(state_home))
        with tempfile.TemporaryDirectory() as raw:
            project = Path(raw)
            self.assertTrue(
                str(task_store._state_directory(project)).startswith(str(state_home)),
                "task store state must stay inside the isolated XDG state root",
            )
            self.assertTrue(
                str(supervisor.supervision_dir(project)).startswith(str(state_home)),
                "supervisor state must stay inside the isolated XDG state root",
            )

    def test_recording_router_error_writes_only_into_isolated_root(self) -> None:
        real_state_file = Path.home() / ".local" / "state" / "ai-team" / "router-errors.json"
        before = real_state_file.stat().st_mtime_ns if real_state_file.exists() else None

        recorded = router_diagnostics.record_error(
            {
                "provider": "paidp",
                "model": "m",
                "category": "unsupported_format",
                "at": "2026-12-27T00:00:00+00:00",
            }
        )
        self.assertTrue(recorded)

        isolated_file = router_diagnostics.diagnostics_path()
        self.assertTrue(isolated_file.is_file())
        self.assertTrue(isolated_file.is_relative_to(Path(os.environ["XDG_STATE_HOME"])))

        after = real_state_file.stat().st_mtime_ns if real_state_file.exists() else None
        self.assertEqual(before, after, "a test wrote into the user's real router-errors.json")


if __name__ == "__main__":
    unittest.main()
