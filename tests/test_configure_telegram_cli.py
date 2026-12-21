"""CLI-поведение scripts/configure_telegram.py: --help и закрытый stdin."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "configure_telegram.py"


class ConfigureTelegramCliTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(REPO_ROOT),
            env={**os.environ, "XDG_CONFIG_HOME": "/nonexistent-ai-team-test"},
        )

    def test_help_flag_prints_usage_and_exits_zero(self):
        result = self._run("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Использование", result.stdout)
        self.assertNotIn("Bot API token", result.stdout)

    def test_closed_stdin_gives_clean_error_without_traceback(self):
        """Закрытый stdin должен завершать мастер до открытия управляющего TTY."""
        result = self._run()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("закрыт stdin", result.stderr)
        self.assertNotIn("Bot API token", result.stdout + result.stderr)
        self.assertNotIn("bot_token", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
