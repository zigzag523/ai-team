from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ROUTER_SPEC = importlib.util.spec_from_file_location("llm_router_audit_under_test", ROOT / "llm_router.py")
ROUTER = importlib.util.module_from_spec(ROUTER_SPEC)
assert ROUTER_SPEC and ROUTER_SPEC.loader
sys.modules[ROUTER_SPEC.name] = ROUTER
ROUTER_SPEC.loader.exec_module(ROUTER)

ORCH_SPEC = importlib.util.spec_from_file_location(
    "ai_team_orchestrator_paid_isolation_test", ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"
)
ORCH = importlib.util.module_from_spec(ORCH_SPEC)
assert ORCH_SPEC and ORCH_SPEC.loader
ORCH_SPEC.loader.exec_module(ORCH)

TELEGRAM_SPEC = importlib.util.spec_from_file_location(
    "ai_team_telegram_audit_test", ROOT / "ai_team" / "telegram_controller.py"
)
TELEGRAM = importlib.util.module_from_spec(TELEGRAM_SPEC)
assert TELEGRAM_SPEC and TELEGRAM_SPEC.loader
sys.modules[TELEGRAM_SPEC.name] = TELEGRAM
TELEGRAM_SPEC.loader.exec_module(TELEGRAM)


class RouteAuditTests(unittest.TestCase):
    def test_route_mutations_write_private_bounded_audit_without_secrets(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(td) / "config"),
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            path = ROUTER.config_path()
            cfg = ROUTER.default_config()
            cfg["roles"]["planner"] = [{"provider": "gemini", "model": "flash-a"}]
            ROUTER.save_config(cfg, path)
            ROUTER.add_route("planner", "openrouter", "free-b", path)
            ROUTER.set_primary_route("planner", "openrouter", "free-b", path)
            ROUTER.move_route("planner", 1, "down", path)
            ROUTER.remove_route("planner", 2, path)

            audit_path = ROUTER.route_audit_path()
            self.assertEqual(audit_path, Path(td) / "state" / "ai-team" / "router-audit.json")
            self.assertEqual(audit_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(audit_path.parent.stat().st_mode & 0o777, 0o700)
            events = ROUTER.recent_route_audit(10)
            self.assertEqual([event["action"] for event in events],
                             ["remove-route", "move-route", "set-primary", "add-route"])
            self.assertEqual(events[0]["provider"], "openrouter")
            self.assertEqual(events[1]["provider"], "openrouter")
            self.assertEqual(events[1]["direction"], "down")
            self.assertEqual(events[2]["new_index"], 1)
            self.assertEqual(events[3]["provider"], "openrouter")
            raw = audit_path.read_text(encoding="utf-8")
            self.assertNotIn("API_KEY", raw)
            self.assertNotIn("secret", raw.lower())
            self.assertEqual(json.loads(raw)["schema_version"], 1)

    def test_corrupt_audit_file_is_not_rewritten_and_reads_empty(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(td) / "config"),
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            audit_path = ROUTER.route_audit_path()
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(audit_path.parent, 0o700)
            audit_path.write_text("{broken", encoding="utf-8")
            os.chmod(audit_path, 0o600)
            self.assertEqual(ROUTER.recent_route_audit(5), [])
            path = ROUTER.config_path()
            cfg = ROUTER.default_config()
            cfg["roles"]["planner"] = [{"provider": "gemini", "model": "flash-a"}]
            ROUTER.save_config(cfg, path)
            ROUTER.set_primary_route("planner", "gemini", "flash-a", path)
            self.assertEqual(audit_path.read_text(encoding="utf-8"), "{broken")


class PaidFallbackIsolationTests(unittest.TestCase):
    def test_free_router_never_falls_back_to_paid_route(self):
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {
                    "planner": [{"provider": "gemini", "model": "flash-a"}],
                },
                "router_paid_routes": {
                    "planner": [{"provider": "tookenclub", "model": "gpt-5.5"}],
                },
            }), encoding="utf-8")
            cfg = {
                "roles": {"planner": [
                    {"provider": "gemini", "model": "flash-a"},
                    {"provider": "tookenclub", "model": "gpt-5.5"},
                ]},
                "limits": {"max_output_tokens": 1200, "timeout_seconds": 60},
            }
            calls = []

            class FakeRouter:
                def __init__(self, config=None, **_kwargs):
                    self.config = config

                def generate(self, role, prompt, system=None, max_output_tokens=None):
                    route = self.config["roles"][role][0]
                    calls.append(route)
                    if route["provider"] == "tookenclub":
                        raise AssertionError("Paid route must never be used by free Router")
                    raise RuntimeError("Gemini HTTP 429: rate limit")

            fake_module = types.ModuleType("llm_router")
            fake_module.ModelRouter = FakeRouter
            fake_module.load_config = lambda: cfg
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.dict(sys.modules, {"llm_router": fake_module}):
                with self.assertRaises(ORCH.RouterPausedError):
                    ORCH._router_generate(Path(td), "planner", "Plan", "System", 100)
            self.assertEqual(calls, [{"provider": "gemini", "model": "flash-a"}])

    def test_paid_router_has_single_attempt_and_no_fallback(self):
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
            calls = []

            class FakeLedger:
                def __init__(self, path):
                    self.path = path

            class FakeRouter:
                def __init__(self, config, ledger):
                    self.config = config

                def generate(self, role, prompt, system="", max_output_tokens=None):
                    calls.append(self.config)
                    raise RuntimeError("Tooken Club HTTP 500: provider unavailable")

            fake_module = types.ModuleType("llm_router")
            fake_module.BudgetLedger = FakeLedger
            fake_module.ModelRouter = FakeRouter
            fake_module.load_config = lambda: {
                "roles": {},
                "limits": {"max_output_tokens": 1200, "timeout_seconds": 60},
            }
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.dict(sys.modules, {"llm_router": fake_module}):
                with self.assertRaises(ORCH.RouterPausedError):
                    ORCH._router_generate_paid(Path(td), "planner", "Plan", "System", 100)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["roles"]["planner"],
                             [{"provider": "tookenclub", "model": "gpt-5.5"}])
            self.assertEqual(calls[0]["limits"]["max_fallbacks"], 0)
            self.assertEqual(calls[0]["limits"]["retry_attempts"], 0)


class TelegramAuditViewTests(unittest.TestCase):
    def test_models_menu_shows_audit_button_and_recent_events(self):
        class FakeAPI:
            def __init__(self):
                self.messages = []
            def send(self, chat_id, text, keyboard=None):
                self.messages.append((chat_id, text, keyboard))
                return {"message_id": len(self.messages)}
            def edit(self, chat_id, message_id, text, keyboard=None):
                self.messages.append((chat_id, text, keyboard))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            api = FakeAPI()
            controller = TELEGRAM.Controller(root, api, owner_id=12345)
            router = SimpleNamespace(
                ROLES=("planner",),
                PROVIDERS={"gemini": {"key": "GEMINI_API_KEY", "label": "Gemini"}},
                recent_route_audit=lambda limit: [{
                    "at": "2026-12-18T00:00:00+00:00",
                    "action": "set-primary",
                    "role": "planner",
                    "provider": "gemini",
                    "model": "flash-free",
                }][:limit],
            )
            with patch.object(controller, "_load_model_context", return_value=(
                router,
                {"roles": {"planner": [{"provider": "gemini", "model": "flash-free"}]}},
                {"router_free_routes": {"planner": [{"provider": "gemini", "model": "flash-free"}]}},
                {"GEMINI_API_KEY": "dummy-secret"},
            )):
                controller._show_models(12345)
                self.assertIn("set-primary", api.messages[-1][1])
                self.assertNotIn("dummy-secret", api.messages[-1][1])
                callbacks = {button["callback_data"] for row in api.messages[-1][2]["inline_keyboard"] for button in row}
                self.assertIn("home:models-audit", callbacks)
                controller._show_route_audit(12345)
                self.assertIn("ИСТОРИЯ ИЗМЕНЕНИЙ МАРШРУТОВ", api.messages[-1][1])
                self.assertIn("gemini/flash-free", api.messages[-1][1])
                self.assertNotIn("dummy-secret", api.messages[-1][1])


if __name__ == "__main__":
    unittest.main()
