"""Regression tests for model-change / free-route fallback workability.

Confirmed defects pinned here:
- disabling a registered free model (or provider) invalidated the whole
  Router policy → every approved free route died instead of skipping just the
  disabled pair;
- a certain HTTP 4xx client rejection (400 invalid_request, 404 model not
  found, 413, 422, ...) or a locally ineligible route on one approved free
  route aborted the Orchestrator request instead of advancing to the next
  approved free route (unlike ModelRouter.generate over a multi-route list);
- `ai-team run --analysis-only` was rejected by argparse while run_full_task
  already supported analysis_only.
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

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_team():
    spec = importlib.util.spec_from_file_location(
        "_t_model_change_team", ROOT / ".codex" / "tools" / "ai_team_orchestrator.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


team = load_team()


class _RouterEnv(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.config_home = self.root / "config"
        self.state_home = self.root / "state"
        self.policy_dir = self.config_home / "ai-team"
        self.policy_dir.mkdir(parents=True)
        self.policy_path = self.policy_dir / "ai-team-policy.json"
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
            "GEMINI_API_KEY": "test-key",
            "OPENROUTER_API_KEY": "test-key",
            "FAKELLM_API_KEY": "test-key",
        })
        env.start()
        self.addCleanup(env.stop)
        import llm_router as router
        self.router = router
        self.cfg = router.default_config()
        self.builtin_routes = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "openrouter/free"},
        ]
        self.cfg["roles"]["planner"] = list(self.builtin_routes)
        self.cfg["limits"].update(
            max_fallbacks=2, max_output_tokens=4000, timeout_seconds=180, retry_attempts=0)
        self._write_policy(self.builtin_routes)

    def _write_policy(self, routes):
        self.policy_path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": routes},
        }), encoding="utf-8")


class DisabledFreeModelPolicyTests(_RouterEnv):
    def _register(self):
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
        registry.add_provider("fakellm", "FakeLLM", base_url="https://example.invalid/v1",
                              api_key_env="FAKELLM_API_KEY", billing_type="free")
        registry.add_model("fakellm", "m-a", capabilities=("chat",))
        registry.add_model("fakellm", "m-b", capabilities=("chat",))
        return registry

    def test_disabled_model_keeps_policy_valid_but_dispatch_still_refuses_it(self):
        from ai_team.provider_platform import ProviderPlatformError, ProviderRequest
        from ai_team.router_policy import approved_routes, load_policy
        registry = self._register()
        routes = [
            {"provider": "fakellm", "model": "m-a"},
            {"provider": "fakellm", "model": "m-b"},
        ]
        self._write_policy(routes)
        self.assertEqual(len(approved_routes("planner", self.policy_path)), 2)

        registry.set_model_enabled("fakellm", "m-a", False)
        loaded = load_policy(self.policy_path)
        self.assertEqual(len(loaded["router_free_routes"]["planner"]), 2)
        self.assertEqual(len(approved_routes("planner", self.policy_path)), 2)
        # Dispatch remains fail-closed for the disabled pair.
        with self.assertRaises(ProviderPlatformError):
            registry.complete("fakellm", ProviderRequest(model="m-a", prompt="p"))

    def test_disabled_provider_keeps_policy_valid_but_dispatch_refuses_it(self):
        from ai_team.provider_platform import ProviderPlatformError, ProviderRequest
        from ai_team.router_policy import approved_routes, load_policy
        registry = self._register()
        routes = [
            {"provider": "fakellm", "model": "m-a"},
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
        ]
        self._write_policy(routes)
        registry.set_provider_enabled("fakellm", False)
        load_policy(self.policy_path)
        self.assertEqual(len(approved_routes("planner", self.policy_path)), 2)
        with self.assertRaises(ProviderPlatformError):
            registry.complete("fakellm", ProviderRequest(model="m-a", prompt="p"))

    def test_orchestrator_skips_disabled_route_and_uses_next_approved_free_route(self):
        registry = self._register()
        routes = [
            {"provider": "fakellm", "model": "m-a"},
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
        ]
        self._write_policy(routes)
        self.cfg["roles"]["planner"] = list(routes)
        registry.set_model_enabled("fakellm", "m-a", False)
        with patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "_call",
                             return_value=("plan", 1, 1, 2, ())) as call:
            text, identity = team._router_generate(
                self.root, "planner", "Plan it", "Sys", 4000)
        self.assertEqual(text, "plan")
        self.assertEqual(identity.split(";")[0], "gemini/gemini-3.5-flash-lite")
        self.assertEqual([c.args[:2] for c in call.call_args_list],
                         [("gemini", "gemini-3.5-flash-lite")])


class CertainFreeRouteRejectionFallbackTests(_RouterEnv):
    def _generate_with_errors(self, first_error):
        with patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "_call",
                             side_effect=[first_error, ("plan", 1, 1, 2, ())]) as call:
            text, identity = team._router_generate(
                self.root, "planner", "Plan it", "Sys", 4000)
        return text, identity, call

    def test_single_route_404_surfaces_route_rejected_error(self):
        error = self.router.ProviderError(
            "gemini", "private detail", status=404, category="model_or_endpoint_not_found")
        one = json.loads(json.dumps(self.cfg))
        one["roles"]["planner"] = [self.builtin_routes[0]]
        with patch.object(self.router.ModelRouter, "_call", side_effect=error):
            with self.assertRaises(self.router.RouteRejectedError) as ctx:
                self.router.ModelRouter(config=one).generate(
                    "planner", "Plan it", system="Sys", max_output_tokens=100)
        self.assertIsInstance(ctx.exception, RuntimeError)  # backward compatible
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(ctx.exception.category, "model_or_endpoint_not_found")
        self.assertIn("Все маршруты исчерпаны", str(ctx.exception))
        self.assertIn("HTTP 404", str(ctx.exception))

    def test_http_404_falls_through_to_next_approved_free_route(self):
        error = self.router.ProviderError(
            "gemini", "model not found", status=404, category="model_or_endpoint_not_found")
        text, identity, call = self._generate_with_errors(error)
        self.assertEqual(text, "plan")
        self.assertEqual(identity.split(";")[0], "openrouter/openrouter/free")
        self.assertEqual([[a for a in c.args[:2]] for c in call.call_args_list],
                         [["gemini", "gemini-3.5-flash-lite"],
                          ["openrouter", "openrouter/free"]])

    def test_http_400_invalid_request_falls_through_to_next_approved_free_route(self):
        error = self.router.ProviderError(
            "gemini", "unsupported parameter", status=400, category="invalid_request")
        text, identity, call = self._generate_with_errors(error)
        self.assertEqual(text, "plan")
        self.assertEqual(identity.split(";")[0], "openrouter/openrouter/free")
        self.assertEqual(call.call_count, 2)

    def test_uncertain_500_is_still_terminal(self):
        error = self.router.ProviderError(
            "gemini", "bad gateway", True, 500, None, "provider_unavailable",
            uncertain_result=True)
        with patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "_call",
                             side_effect=[error, ("plan", 1, 1, 2, ())]) as call:
            with self.assertRaises(team.RouterPausedError) as ctx:
                team._router_generate(self.root, "planner", "Plan it", "Sys", 4000)
        self.assertIn("uncertain_result", str(ctx.exception))
        self.assertEqual(call.call_count, 1)

    def test_permission_denied_400_is_not_skipped_as_certain_rejection(self):
        error = self.router.ProviderError(
            "gemini", "permission denied", status=400, category="permission_denied")
        with patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "_call",
                             side_effect=[error, ("plan", 1, 1, 2, ())]) as call:
            with self.assertRaises(team.RouterPausedError):
                team._router_generate(self.root, "planner", "Plan it", "Sys", 4000)
        self.assertEqual(call.call_count, 1)


if __name__ == "__main__":
    unittest.main()
