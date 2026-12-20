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
        with self.assertRaisesRegex(RouterPolicyError, "бесплатной policy"):
            restrict_router_config(config, "planner", [{"provider": "tookenclub", "model": "gpt-5.5"}])

    def test_router_config_mutation_rejects_paid_provider(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "router.json"
            with self.assertRaisesRegex(RuntimeError, "Неизвестный provider"):
                MODULE.add_route("planner", "tookenclub", "gpt-5.5", path)
            with self.assertRaisesRegex(RuntimeError, "Неизвестный provider"):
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
                    "planner": [
                        {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    ],
                },
            }), encoding="utf-8")
            cfg = MODULE.default_config()
            cfg["roles"]["planner"] = [
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                {"provider": "tookenclub", "model": "gpt-5.5"},
                {"provider": "openrouter", "model": "unapproved"},
            ]
            MODULE.save_config(cfg, policy_dir / "router.json")

            captured = {}

            class FakeRouter:
                def __init__(self, config=None, **_kwargs):
                    captured["config"] = config

                def generate(self, role, prompt, system="", max_output_tokens=None, *,
                             required_capabilities=None, allow_paid=False, **_kwargs):
                    captured["call"] = (role, prompt, system, max_output_tokens)
                    captured["allow_paid"] = allow_paid
                    return SimpleNamespace(
                        text="ok", provider="gemini", model="gemini-3.5-flash-lite",
                        attempts=1, total_tokens=7,
                    )

            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.object(MODULE, "ModelRouter", FakeRouter), \
                 patch.object(sys, "argv", ["llm_router.py", "ask", "--role", "planner", "--prompt", "hello"]):
                code = MODULE.main()
            self.assertEqual(code, 0)
            # The owner allow-list filters out the paid and unapproved routes.
            self.assertEqual(captured["config"]["roles"]["planner"], [
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            ])
            self.assertEqual(captured["call"], ("planner", "hello", "", None))
            self.assertFalse(captured["allow_paid"])

    def test_ask_does_not_reappend_unapproved_custom_free_route_after_policy_failure(self):
        config = MODULE.default_config()
        config["roles"]["planner"] = [{
            "provider": "custom-free", "model": "no-policy-approval",
        }]
        captured = {}

        class FakeRegistry:
            provider_ids = {"custom-free"}

            def __init__(self, **_kwargs):
                pass

            @staticmethod
            def provider(_provider):
                return {"billing_type": "free", "enabled": True}

        class FakeRouter:
            def __init__(self, config=None, **_kwargs):
                captured["config"] = config

            def generate(self, role, *_args, **_kwargs):
                captured["routes"] = list(captured["config"]["roles"].get(role, []))
                if not captured["routes"]:
                    raise RouterPolicyError("Для роли нет разрешённых маршрутов.")
                raise AssertionError("unapproved route reached request dispatch")

        with (
            patch.object(MODULE, "load_config", return_value=config),
            patch.object(MODULE, "ProviderRegistry", FakeRegistry),
            patch.object(MODULE, "available_keys", return_value={}),
            patch.object(MODULE, "ModelRouter", FakeRouter),
            patch.object(
                MODULE, "free_route_decision",
                side_effect=RouterPolicyError("invalid policy"),
            ),
            patch.object(
                sys, "argv",
                ["llm_router.py", "ask", "--role", "planner", "--prompt", "hello"],
            ),
        ):
            with self.assertRaisesRegex(RouterPolicyError, "нет разрешённых маршрутов"):
                MODULE.main()

        # The legacy CLI used to append this configured route after the
        # fail-closed policy decision. No custom free route may bypass it.
        self.assertEqual(captured["routes"], [])

    def test_ask_fails_closed_without_free_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {},
            }), encoding="utf-8")
            cfg = MODULE.default_config()
            cfg["roles"]["planner"] = [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}]
            MODULE.save_config(cfg, policy_dir / "router.json")

            captured = {}

            class FakeRouter:
                def __init__(self, config=None, **_kwargs):
                    captured["config"] = config

                def generate(self, role, prompt, system="", max_output_tokens=None, **_kwargs):
                    captured["routes"] = list(captured["config"]["roles"].get(role, []))
                    raise RouterPolicyError("Для роли нет разрешённых маршрутов.")

            # Without an owner-approved free allow-list ask must fail closed
            # before any provider request is attempted.
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.object(MODULE, "ModelRouter", FakeRouter), \
                 patch.object(sys, "argv", ["llm_router.py", "ask", "--role", "planner", "--prompt", "hello"]):
                with self.assertRaises(RouterPolicyError):
                    MODULE.main()
            self.assertEqual(captured.get("routes"), [])


if __name__ == "__main__":
    unittest.main()
