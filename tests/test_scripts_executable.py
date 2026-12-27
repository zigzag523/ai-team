"""User-facing entry-point scripts must be executable.

README instructs users to run ``scripts/ai-team ...``, ``scripts/ai-team-router``,
``scripts/ai-team-telegram`` and friends directly.  Until 2026-12-27 every script
except ``scripts/ai-team-service`` was committed with mode 100644, so those
documented commands failed with "Permission denied" right after checkout.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"


class TestScriptsAreExecutable(unittest.TestCase):
    def test_every_script_with_shebang_is_executable(self) -> None:
        offenders: list[str] = []
        for path in sorted(SCRIPTS_DIR.rglob("*")):
            if not path.is_file():
                continue
            try:
                first_line = path.read_text(encoding="utf-8", errors="ignore").splitlines()[:1]
            except OSError:
                continue
            if not first_line or not first_line[0].startswith("#!"):
                continue
            if not os.access(path, os.X_OK):
                offenders.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [], f"scripts missing executable bit: {offenders}")

    def test_documented_unix_entrypoints_exist_and_are_executable(self) -> None:
        for relative in (
            "scripts/ai-team",
            "scripts/ai-team-service",
            "scripts/ai-team-router",
            "scripts/ai-team-telegram",
            "scripts/ai-sync",
        ):
            path = REPO_ROOT / relative
            self.assertTrue(path.is_file(), f"{relative} missing")
            self.assertTrue(os.access(path, os.X_OK), f"{relative} is not executable")


if __name__ == "__main__":
    unittest.main()
