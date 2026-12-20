from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class AgentPolicyDocsTests(unittest.TestCase):
    """AGENTS.md и профили агентов не должны противоречить модели назначения."""

    def _read(self, relative: str) -> str:
        return (REPO_ROOT / relative).read_text(encoding="utf-8")

    def test_agents_md_keeps_secret_and_danger_bans(self):
        text = self._read("AGENTS.md")
        self.assertIn("Никогда не добавляй `.env`, токены", text)
        self.assertIn("Не меняй `origin`, Git-историю или рабочее дерево другого проекта", text)
        self.assertIn("Release и deploy запрещены всегда", text)

    def test_agents_md_scopes_git_writes_to_this_repo_only(self):
        text = self._read("AGENTS.md")
        self.assertIn("для репозитория `zigzag523/ai-team`", text)
        self.assertIn("явного задания владельца", text)
        self.assertIn("force push", text)
        self.assertIn("Part-7 §10", text)
        # The blanket ban must be replaced by the scoped rule, not duplicated.
        self.assertNotIn(
            "Не выполняй commit, push, release или deploy в рамках задач разработки агента.",
            text,
        )

    def test_engineer_profile_scopes_git_writes_to_this_repo_only(self):
        text = self._read(".codex/agents/python_engineer.toml")
        # Scoped allowance instead of the old blanket ban.
        self.assertNotIn(
            "Не выполняй reset, restore, checkout, clean, commit, push, deploy, release",
            text,
        )
        self.assertIn("только для репозитория zigzag523/ai-team", text)
        self.assertIn("явного задания владельца", text)
        self.assertIn("Part-7 §10", text)
        # Other profiles must not contradict with their own blanket bans.
        for path in sorted((REPO_ROOT / ".codex" / "agents").glob("*.toml")):
            other = path.read_text(encoding="utf-8")
            if re.search(r"Не выполняй[^.]*\bcommit\b[^.]*\bpush\b", other):
                self.assertIn(
                    "zigzag523/ai-team", other,
                    f"{path.name}: blanket commit/push ban without the scoped exception",
                )

    def test_profiles_keep_read_only_and_secret_rules(self):
        analyst = self._read(".codex/agents/bug_analyst.toml")
        self.assertIn("только на чтение", analyst)
        self.assertIn("секреты", analyst)
        security = self._read(".codex/agents/security_reviewer.toml")
        self.assertIn("секрет", security)


if __name__ == "__main__":
    unittest.main()
