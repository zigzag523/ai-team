"""Обёртка scripts/ai-team-telegram: передача аргументов в контроллер."""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER = REPO_ROOT / "scripts" / "ai-team-telegram"


class AiTeamTelegramWrapperTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        return subprocess.run(
            ["sh", str(WRAPPER), *args],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
        )

    def test_help_is_forwarded_and_does_not_start_controller(self):
        """Раньше аргументы игнорировались: --help молча запускал пульт."""
        result = self._run("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage", result.stdout.lower())
        self.assertNotIn("Ошибка запуска", result.stderr)

    def test_root_flag_still_applied_and_user_args_forwarded(self):
        # --help обрабатывается argparse до запуска контроллера;
        # повторный --root из пользователя перекрывает значение враппера (argparse: последний побеждает).
        result = self._run("--root", "/nonexistent-project-for-test", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
