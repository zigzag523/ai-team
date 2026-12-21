from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from ai_team.task_store import TASK_MODES, TaskStore, TaskStoreError
import llm_router

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "free_router_guardrails_orchestrator", ROOT / ".codex/tools/ai_team_orchestrator.py"
)
TEAM = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(TEAM)


class FreeRouterGuardrailTests(unittest.TestCase):
    def test_task_store_and_cli_expose_no_legacy_paid_mode(self):
        self.assertEqual(TASK_MODES, frozenset({"auto", "codex", "router"}))
        blocked_mode = "paid" + "-router"
        with tempfile.TemporaryDirectory() as td:
            store = TaskStore(Path(td))
            with self.assertRaises(TaskStoreError):
                store.create("Bad mode", "Must not be stored", [], planner_mode=blocked_mode)
        parser = TEAM.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["run", "example task", "--planner", blocked_mode])
        with self.assertRaises(SystemExit):
            parser.parse_args(["run", "example task", "--reviewer", blocked_mode])
        with self.assertRaises(SystemExit):
            parser.parse_args(["review", "0123456789", "--reviewer", blocked_mode])

    def test_router_build_contains_only_gemini_and_openrouter_providers(self):
        self.assertEqual(set(llm_router.PROVIDERS), {"gemini", "openrouter"})
        self.assertEqual(set(llm_router.KEY_NAMES), {"GEMINI_API_KEY", "OPENROUTER_API_KEY"})
        invalid_provider = "tooken" + "club"
        with self.assertRaises(RuntimeError):
            llm_router._normalize_route("planner", invalid_provider, "any-model")

    def test_policy_rejects_legacy_paid_policy_key(self):
        from ai_team.router_policy import RouterPolicyError, load_policy
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            legacy_key = "router_" + "paid_routes"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {},
                legacy_key: {},
            }), encoding="utf-8")
            with self.assertRaises(RouterPolicyError):
                load_policy(path)

    def test_watch_execute_pause_uses_coder_and_respects_cooldown(self):
        item = {"status": "router_paused", "pause_stage": "execute", "error": "HTTP 429"}
        route = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
        with patch("ai_team.router_policy.approved_routes", return_value=[route]) as routes, \
             patch("ai_team.router_cooldowns.route_retry_at", return_value=1060), \
             patch.object(TEAM.time, "time", return_value=1000):
            delay, _ = TEAM._watch_delay(Path("."), item, 30, "unused", 5)
        routes.assert_called_once_with("coder")
        self.assertGreater(delay, 0)

    def test_watch_execute_auth_recovery_uses_coder(self):
        item = {"status": "router_paused", "pause_stage": "execute", "error": "HTTP 401"}
        route = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
        with patch("ai_team.config_health.auth_error_recovered", return_value=True) as recovered, \
             patch("ai_team.router_policy.approved_routes", return_value=[route]), \
             patch("ai_team.router_cooldowns.route_retry_at", return_value=None):
            delay, _ = TEAM._watch_delay(Path("."), item, 30, "unused", 5)
        recovered.assert_called_once_with("coder")
        self.assertEqual(delay, 0)

    def test_auth_and_billing_router_pauses_never_auto_retry(self):
        with tempfile.TemporaryDirectory() as td:
            for code in ("auth_required", "billing_required"):
                item = {
                    "status": "router_paused",
                    "pause_stage": "plan",
                    "error": f"RouterPausedError: ROUTER_STOP:{code}:owner action required",
                }
                # Не зависим от личного ~/.config/ai-team/.env разработчика:
                # без подтверждённого восстановления Auth автоповтор запрещён.
                with patch("ai_team.config_health.auth_error_recovered", return_value=False):
                    delay, message = TEAM._watch_delay(Path(td), item, 30, "unused", 5)
                self.assertIsNone(delay)
                self.assertIn("вмешательства", message.lower())


if __name__ == "__main__":
    unittest.main()
