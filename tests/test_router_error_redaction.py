"""Regression test: router errors must not leak raw provider/exception text.

A provider exception (or any unexpected router error) may contain credentials,
request bodies or other sensitive text.  The Orchestrator must raise a bounded
message with the error class and a safe summary, never the raw text.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
ORCHESTRATOR = REPO / ".codex/tools/ai_team_orchestrator.py"
SECRET = "SYNTHETIC_SECRET_ABC123"


def _load_orchestrator():
    spec = importlib.util.spec_from_file_location("ai_team_orchestrator_under_test", ORCHESTRATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestRouterErrorRedaction(unittest.TestCase):
    def _prepare_config(self, root: Path) -> tuple[Path, Path]:
        config_home = root / "config"
        state_home = root / "state"
        policy_dir = config_home / "ai-team"
        policy_dir.mkdir(parents=True)
        (policy_dir / "ai-team-policy.json").write_text(
            json.dumps({
                "schema_version": 1,
                "router_free_routes": {
                    "planner": [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
                },
            }),
            encoding="utf-8",
        )
        import llm_router

        cfg = llm_router.default_config()
        cfg["roles"]["planner"] = [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}]
        llm_router.save_config(cfg, policy_dir / "router.json")
        return config_home, state_home

    def test_unknown_provider_exception_does_not_leak_raw_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config_home, state_home = self._prepare_config(root)
            project = root / "repo"
            project.mkdir()

            class FakeRouter:
                def __init__(self, **_kwargs) -> None:
                    pass

                def generate(self, *args, **kwargs):
                    raise RuntimeError(f"upstream response leaked: {SECRET}")

            import llm_router

            with patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": str(config_home), "XDG_STATE_HOME": str(state_home)},
            ), patch.object(llm_router, "ModelRouter", FakeRouter):
                orchestrator = _load_orchestrator()
                with self.assertRaises(orchestrator.RouterPausedError) as ctx:
                    orchestrator._router_generate_ex(
                        project, "planner", "hi", "sys", 100,
                        task_id="0123456789abcdef",
                    )

            message = str(ctx.exception)
            self.assertNotIn(SECRET, message)
            self.assertIn("RuntimeError", message)

    def test_classified_router_error_does_not_leak_raw_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config_home, state_home = self._prepare_config(root)
            project = root / "repo"
            project.mkdir()

            class FakeRouter:
                def __init__(self, **_kwargs) -> None:
                    pass

                def generate(self, *args, **kwargs):
                    raise RuntimeError(f"401 invalid token for {SECRET}")

            import llm_router

            with patch.dict(
                os.environ,
                {"XDG_CONFIG_HOME": str(config_home), "XDG_STATE_HOME": str(state_home)},
            ), patch.object(llm_router, "ModelRouter", FakeRouter):
                orchestrator = _load_orchestrator()
                with self.assertRaises(orchestrator.RouterPausedError) as ctx:
                    orchestrator._router_generate_ex(
                        project, "planner", "hi", "sys", 100,
                        task_id="0123456789abcdef",
                    )

            message = str(ctx.exception)
            self.assertNotIn(SECRET, message)


if __name__ == "__main__":
    unittest.main()