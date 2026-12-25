"""P1: prompt/payload secrets, redirects, unified routes, budgets and typed 429."""
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from ai_team.router_budget import (
    MAX_DAILY_REQUESTS, MAX_DAILY_TOKENS, release_router_budget,
    reserve_router_budget, router_budget_status,
)
from ai_team.router_cooldowns import (
    MAX_COOLDOWN_ENTRIES, mark_route_failed, route_retry_at,
)
from ai_team.router_errors import (
    RouterRateLimitError, classify_router_error, retry_after_of,
)
from ai_team.router_limits import cap_output_tokens
from ai_team.router_routes import free_route_decision, paid_route_decision

ROUTER_PATH = Path(__file__).resolve().parents[1] / "llm_router.py"
spec = importlib.util.spec_from_file_location("audit_llm_router", ROUTER_PATH)
ROUTER = importlib.util.module_from_spec(spec)
assert spec and spec.loader
sys.modules[spec.name] = ROUTER
spec.loader.exec_module(ROUTER)


class OriginalAuditP1Tests(unittest.TestCase):
    def test_final_prompt_secret_is_rejected_before_any_request(self):
        config = ROUTER.default_config()
        config["roles"]["general"] = [{"provider": "gemini", "model": "free"}]
        def forbidden(*_args, **_kwargs):
            raise AssertionError("Provider request must not be sent")
        router = ROUTER.ModelRouter(config=config, keys={"GEMINI_API_KEY": "x" * 30}, opener=forbidden)
        with self.assertRaisesRegex(ValueError, "финальном prompt"):
            router.generate("general", "Use API_KEY=sk-12345678901234567890")

    def test_serialized_payload_secret_is_rejected_before_request(self):
        def forbidden(*_args, **_kwargs):
            raise AssertionError("Provider request must not be sent")
        router = ROUTER.ModelRouter(opener=forbidden)
        payload = {"messages": [{"role": "user", "content": "Bearer abcdefghijklmnopqrstuvwxyz012345"}]}
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router._post_json("https://provider.example/v1", {}, payload, 5, "Test")
        self.assertIn("payload", str(caught.exception))

    def test_cross_origin_redirect_drops_credentials(self):
        request = urllib.request.Request(
            "https://api.example.com/v1/chat/completions",
            headers={"Authorization": "Bearer secret-token", "x-goog-api-key": "secret-key"},
            method="POST",
        )
        handler = ROUTER.SafeRedirectHandler()
        redirected = handler.redirect_request(
            request, None, 302, "Found", {}, "https://other.example.net/v1/chat/completions"
        )
        self.assertIsNotNone(redirected)
        lowered = {key.lower() for key in redirected.headers}
        self.assertNotIn("authorization", lowered)
        self.assertNotIn("x-goog-api-key", lowered)

    def test_http_429_retry_after_is_preserved_as_typed_error(self):
        body = json.dumps({"error": {"message": "rate limit exceeded"}}).encode("utf-8")
        headers = {"Retry-After": "12"}
        error = urllib.error.HTTPError(
            "https://api.example.com/v1", 429, "Too Many Requests", headers, io.BytesIO(body)
        )
        def opener(_request, timeout=None):
            raise error
        router = ROUTER.ModelRouter(opener=opener)
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router._post_json("https://api.example.com/v1", {}, {}, 5, "Test")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, 12)
        classified = classify_router_error(caught.exception)
        self.assertIsInstance(classified, RouterRateLimitError)
        self.assertEqual(retry_after_of(classified), 12)

    def test_cooldown_honors_retry_after_within_hard_cap(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            retry_at = mark_route_failed("gemini", "flash", 429, retry_after=600)
            self.assertGreaterEqual(retry_at - time.time(), 590)
            self.assertEqual(route_retry_at("gemini", "flash"), retry_at)

    def test_unified_route_decision_separates_local_free_and_paid(self):
        config = ROUTER.default_config()
        config["roles"]["planner"] = [{"provider": "gemini", "model": "free"}]
        policy = {
            "schema_version": 1,
            "router_free_routes": {"planner": [{"provider": "gemini", "model": "free"}]},
            "router_paid_routes": {"planner": [{"provider": "tookenclub", "model": "paid"}]},
        }
        ask = free_route_decision("planner", "ask", config=config, policy=policy)
        self.assertEqual(ask["routes"], [{"provider": "gemini", "model": "free"}])
        watch = free_route_decision("planner", "watch", config=config, policy=policy)
        self.assertEqual(watch["mode"], "local")
        self.assertEqual(watch["routes"], [])
        paid = paid_route_decision("planner", policy=policy)
        self.assertTrue(paid["paid"])
        self.assertEqual(paid["routes"], [{"provider": "tookenclub", "model": "paid"}])
        with self.assertRaises(Exception):
            paid_route_decision("coder", policy=policy)

    def test_output_token_caps_are_consistent(self):
        self.assertEqual(cap_output_tokens("planner", 9999, configured=5000), 1200)
        self.assertEqual(cap_output_tokens("planner", 9999, paid=True), 768)
        self.assertEqual(cap_output_tokens("reviewer", 9999, paid=True), 512)
        self.assertEqual(cap_output_tokens("coder", 500, configured=200), 200)

    def test_unused_budget_reservation_is_released(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            ticket = reserve_router_budget(100, 100, 2)
            self.assertIn("2/", router_budget_status())
            release_router_budget(ticket, "no_provider_request")
            status = router_budget_status()
            self.assertIn("Попытки: 0/", status)
            self.assertIn("токенов: 0/", status)

    def test_failed_audit_restores_router_config(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            path = Path(td) / "router.json"
            original = ROUTER.default_config()
            ROUTER.save_config(original, path)
            before = path.read_bytes()
            with patch.object(ROUTER, "_record_route_audit", side_effect=OSError("audit failed")):
                with self.assertRaises(Exception):
                    ROUTER.add_route("planner", "gemini", "new-model", path)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(ROUTER.load_config(path)["roles"]["planner"], [])

    def test_orchestrator_releases_reservation_when_no_provider_is_called(self):
        import importlib.util
        orchestrator_path = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
        ospec = importlib.util.spec_from_file_location("audit_orchestrator", orchestrator_path)
        team = importlib.util.module_from_spec(ospec)
        assert ospec and ospec.loader
        sys.modules[ospec.name] = team
        ospec.loader.exec_module(team)
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [{"provider": "gemini", "model": "free"}]},
                "router_paid_routes": {},
            }), encoding="utf-8")
            config = ROUTER.default_config()
            config["roles"]["planner"] = [{"provider": "gemini", "model": "free"}]
            ROUTER.save_config(config, policy_dir / "router.json")
            env = {"XDG_CONFIG_HOME": str(config_home), "XDG_STATE_HOME": str(state_home)}
            for key in ROUTER.KEY_NAMES:
                env[key] = ""
            with patch.dict(os.environ, env, clear=False), patch.dict(sys.modules, {"llm_router": ROUTER}):
                with self.assertRaises(Exception):
                    team._router_generate(Path(td), "planner", "hello", "", 100)
                self.assertIn("Попытки: 0/", router_budget_status())

    def test_cooldown_registry_is_bounded(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            data_path = Path(td) / "ai-team" / "router-cooldowns.json"
            data_path.parent.mkdir(parents=True)
            entries = {f"provider/model-{i}": {"failures": 1, "retry_at": 1, "status": 429}
                       for i in range(MAX_COOLDOWN_ENTRIES + 20)}
            data_path.write_text(json.dumps({"schema_version": 1, "routes": entries}), encoding="utf-8")
            mark_route_failed("gemini", "fresh", 429)
            saved = json.loads(data_path.read_text(encoding="utf-8"))
            self.assertLessEqual(len(saved["routes"]), MAX_COOLDOWN_ENTRIES)
            self.assertIn("gemini/fresh", saved["routes"])


if __name__ == "__main__":
    unittest.main()
