"""Router-paused error must name the policy file and the exact next command.

Historical output (2026-12-27, fresh project without keys):

    Ошибка: Для роли planner нет доступного разрешённого бесплатного маршрута
    Router. Codex не будет вызван автоматически. Проверь тариф и добавь
    проверенный маршрут в AI Team policy либо явно выбери --planner codex/...

No file path and no command: the owner cannot tell which file to create or how.
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
_spec = importlib.util.spec_from_file_location("ai_team_orchestrator_pausehint", MODULE)
team = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(team)


class TestRouterPausedPolicyHint(unittest.TestCase):
    def test_message_names_policy_file_and_allow_route_command(self):
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            config_home.mkdir()
            project = Path(td) / "proj"
            project.mkdir()
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(Path(td) / "state"),
            }):
                with self.assertRaises(team.RouterPausedError) as caught:
                    team.use_router_mode("auto", "planner", root=project)
            message = str(caught.exception)
            self.assertIn("Для роли planner", message)
            self.assertIn(str(config_home / "ai-team" / "ai-team-policy.json"), message)
            self.assertIn("scripts/ai-team-router diagnose", message)
            self.assertIn("scripts/ai-team-router allow-route --role planner --provider", message)
            self.assertIn("scripts/ai-team-router sync-routes", message)
            self.assertIn("--planner codex", message)


if __name__ == "__main__":
    unittest.main()
