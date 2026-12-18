from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_team.router_policy import (
    RouterPolicyError, load_policy, restrict_router_config,
)

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("llm_router_safety_under_test", ROOT / "llm_router.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class PaidRouteIsolationTests(unittest.TestCase):
    def test_free_policy_rejects_paid_provider(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {
                    "planner": [{"provider": "tookenclub", "model": "gpt-5.5"}],
                },
            }), encoding="utf-8")
            with self.assertRaisesRegex(RouterPolicyError, "tookenclub"):
                load_policy(path)

    def test_restrict_rejects_paid_provider_allowlist(self):
        config = {"roles": {"planner": [{"provider": "tookenclub", "model": "gpt-5.5"}]}}
        with self.assertRaisesRegex(RouterPolicyError, "бесплатный allowlist"):
            restrict_router_config(config, "planner", [{"provider": "tookenclub", "model": "gpt-5.5"}])

    def test_router_config_mutation_rejects_paid_provider(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "router.json"
            with self.assertRaisesRegex(RuntimeError, "Tooken Club"):
                MODULE.add_route("planner", "tookenclub", "gpt-5.5", path)
            with self.assertRaisesRegex(RuntimeError, "Tooken Club"):
                MODULE.set_primary_route("planner", "tookenclub", "gpt-5.5", path)
            self.assertFalse(path.exists())

    def test_ask_filters_to_free_allowlist_and_never_uses_paid_route(self):
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {
                    "planner": [{"provider": "gemini", "model": "flash-free"}],
                },
                "router_paid_routes": {
                    "planner": [{"provider": "tookenclub", "model": "gpt-5.5"}],
                },
            }), encoding="utf-8")
            cfg = MODULE.default_config()
            cfg["roles"]["planner"] = [
                {"provider": "tookenclub", "model": "gpt-5.5"},
                {"provider": "gemini", "model": "flash-free"},
                {"provider": "openrouter", "model": "unapproved"},
            ]
            MODULE.save_config(cfg, policy_dir / "router.json")

            captured = {}
            class FakeRouter:
                def __init__(self, config=None, **_kwargs):
                    captured["config"] = config

                def generate(self, role, prompt, system="", max_output_tokens=None):
                    captured["call"] = (role, prompt, system, max_output_tokens)
                    return SimpleNamespace(
                        text="ok", provider="gemini", model="flash-free",
                        attempts=1, total_tokens=7,
                    )

            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.object(MODULE, "ModelRouter", FakeRouter), \
                 patch.object(sys, "argv", ["llm_router.py", "ask", "--role", "planner", "--prompt", "hello"]):
                code = MODULE.main()
            self.assertEqual(code, 0)
            self.assertEqual(captured["config"]["roles"]["planner"], [
                {"provider": "gemini", "model": "flash-free"},
            ])
            self.assertEqual(captured["call"], ("planner", "hello", "", None))

    def test_ask_fails_closed_without_free_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {},
                "router_paid_routes": {
                    "planner": [{"provider": "tookenclub", "model": "gpt-5.5"}],
                },
            }), encoding="utf-8")
            cfg = MODULE.default_config()
            cfg["roles"]["planner"] = [{"provider": "tookenclub", "model": "gpt-5.5"}]
            MODULE.save_config(cfg, policy_dir / "router.json")
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.object(MODULE.ModelRouter, "generate", side_effect=AssertionError("paid route must not run")), \
                 patch.object(sys, "argv", ["llm_router.py", "ask", "--role", "planner", "--prompt", "hello"]):
                with self.assertRaises(RouterPolicyError):
                    MODULE.main()


if __name__ == "__main__":
    unittest.main()
