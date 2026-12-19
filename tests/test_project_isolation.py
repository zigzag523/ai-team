from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import llm_router
from ai_team import agent_registry
from ai_team import telegram_controller
from ai_team import router_policy


class ProjectIsolationTests(unittest.TestCase):
    def test_router_config_and_state_use_ai_team_namespace(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(td) / "config"),
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            self.assertEqual(llm_router.config_path(), Path(td) / "config" / "ai-team" / "router.json")
            self.assertEqual(llm_router.usage_path(), Path(td) / "state" / "ai-team" / "router-usage.json")
            self.assertEqual(router_policy.policy_path(), Path(td) / "config" / "ai-team" / "ai-team-policy.json")
            self.assertEqual(agent_registry.agent_state_path(), Path(td) / "config" / "ai-team" / "agent-state.json")
            self.assertEqual(telegram_controller.config_path(), Path(td) / "config" / "ai-team" / "telegram-controller.json")

    def test_router_reads_provider_keys_from_environment(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key-not-a-real-credential"}, clear=False):
            self.assertEqual(llm_router.available_keys()["OPENROUTER_API_KEY"], "test-key-not-a-real-credential")

    def test_python_module_entrypoint_has_help(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, "-m", "ai_team", "--help"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("doctor", result.stdout)
        self.assertIn("inspect", result.stdout)


if __name__ == "__main__":
    unittest.main()
