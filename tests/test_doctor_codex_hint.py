"""`ai-team doctor` must explain the Codex CLI miss and name the next step.

Historical output (2026-12-27, clean Termux-like checkout):

    [MISSING] Codex CLI: не найден
    ...
    API-ключи и сетевые проверки не выполнялись.
    (exit 1)

No hint about what Codex is needed for, how to install it, or that the rest of
the toolchain still works.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
_spec = importlib.util.spec_from_file_location("ai_team_orchestrator_doctor", MODULE)
team = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(team)


class TestDoctorCodexHint(unittest.TestCase):
    def test_missing_codex_reports_reason_and_next_step(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td, "XDG_CONFIG_HOME": td}):
            target = Path(td) / "target"
            target.mkdir()
            subprocess.run(["git", "init", "-q", str(target)], check=True)
            args = SimpleNamespace(root=str(target), codex_bin="definitely-not-installed-codex")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = team.doctor(args)
            text = output.getvalue()
            self.assertEqual(code, 1)
            self.assertIn("[MISSING] Codex CLI:", text)
            self.assertIn("нужен для `run`/`execute`", text)
            self.assertIn("README", text)
            self.assertIn("Не найдено: Codex CLI", text)
            self.assertIn("проверки не выполнялись", text)

    def test_present_codex_exits_zero_without_missing_hint(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td, "XDG_CONFIG_HOME": td}):
            target = Path(td) / "target"
            target.mkdir()
            subprocess.run(["git", "init", "-q", str(target)], check=True)
            args = SimpleNamespace(root=str(target), codex_bin="python3")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = team.doctor(args)
            text = output.getvalue()
            self.assertEqual(code, 0, text)
            self.assertNotIn("[MISSING]", text)
            self.assertNotIn("Не найдено:", text)


if __name__ == "__main__":
    unittest.main()
