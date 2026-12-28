"""Regression: static warnings must not leak credentials.

The static-warning scanner reads documentation files and embeds the matching
line into the warning title/detail.  The redactor must mask assignment-shaped
secrets even when the key name is prefixed (``MY_API_KEY``) or the value is a
passphrase inside a JSON container; otherwise the warning - and everything
rendered from it (inspect output, planner context/Telegram) - leaks the secret.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ai_team.project_intelligence import analyze_project


class StaticWarningSecretRedactionTests(unittest.TestCase):
    def _warnings(self, line: str) -> list[dict]:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            (root / "README.md").write_text(f"# Demo\n\n{line}", encoding="utf-8")
            (root / "app.py").write_text("print(1)\n", encoding="utf-8")
            return analyze_project(root).get("warnings") or []

    def _assert_no_secret(self, warnings: list[dict], secret: str) -> None:
        blob = json.dumps(warnings, ensure_ascii=False)
        self.assertNotIn(secret, blob)
        self.assertTrue(warnings, "expected a security warning for the line")

    def test_prefixed_key_assignment_is_masked(self):
        warnings = self._warnings(
            '# password policy: MY_API_KEY="abc123def456ghi"'
        )
        self._assert_no_secret(warnings, "abc123def456ghi")
        self.assertTrue(
            any(w.get("kind") == "security_constraint" for w in warnings)
        )

    def test_json_passphrase_is_masked(self):
        warnings = self._warnings('# api_key: "super secret value"')
        self._assert_no_secret(warnings, "super secret value")

    def test_json_container_passphrase_is_masked(self):
        warnings = self._warnings('# cfg={"api_key": "super secret value"}')
        self._assert_no_secret(warnings, "super secret value")

    def test_benign_security_line_is_kept(self):
        warnings = self._warnings("# Never commit access tokens.")
        self.assertTrue(
            any("Never commit access tokens." in (w.get("detail") or "")
                for w in warnings)
        )


if __name__ == "__main__":
    unittest.main()