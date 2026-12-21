from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import unittest
from unittest.mock import patch
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SPEC = importlib.util.spec_from_file_location("llm_router_under_test", ROOT / "llm_router.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class TestRouterHTTPDiagnostics(unittest.TestCase):
    def test_http_404_is_classified_as_model_or_endpoint_not_found(self):
        category, message = MODULE._http_error_category(404, b'{"error":{"message":"not found"}}')
        self.assertEqual(category, "model_or_endpoint_not_found")
        self.assertIn("точный ID модели", message)

    def test_http_429_distinguishes_quota_from_rate_limit(self):
        quota_category, _ = MODULE._http_error_category(429, b'{"error":{"message":"insufficient_quota"}}')
        rate_category, _ = MODULE._http_error_category(429, b'{"error":{"message":"rate limit exceeded"}}')
        self.assertEqual(quota_category, "quota_exhausted")
        self.assertEqual(rate_category, "rate_limited")

    def test_http_body_is_not_exposed_in_provider_error(self):
        secret_marker = "PRIVATE-BODY-SECRET-MARKER"
        body = json.dumps({"error": {"message": f"Model not found; {secret_marker}"}}).encode()

        def opener(_request, timeout=None):
            raise urllib.error.HTTPError("https://provider.invalid", 400, "Bad Request", {}, io.BytesIO(body))

        router = MODULE.ModelRouter(config={}, keys={}, opener=opener)
        with self.assertRaises(MODULE.ProviderError) as caught:
            router._post_json("https://provider.invalid", {}, {}, 1, "TestProvider")
        rendered = str(caught.exception)
        self.assertIn("model_not_supported", rendered)
        self.assertNotIn(secret_marker, rendered)

    def test_local_diagnostics_match_policy_config_and_key_without_leaking_value(self):
        cfg = MODULE.default_config()
        cfg["roles"]["general"] = [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}]
        cfg["roles"]["coder"] = [{"provider": "openrouter", "model": "openrouter/free"}]
        policy = {
            "schema_version": 1,
            "router_free_routes": {
                "general": [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
                "coder": [{"provider": "openrouter", "model": "different-model"}],
            },
        }
        key_secret = "NEVER-DISPLAY-THIS-KEY"
        output = MODULE.render_diagnostics(
            config=cfg,
            keys={"GEMINI_API_KEY": key_secret},
            policy=policy,
        )
        self.assertIn("готов: gemini/gemini-3.5-flash-lite", output)
        self.assertIn("нет совпадающего разрешённого бесплатного маршрута", output)
        self.assertIn("API-запросы не выполнялись", output)
        self.assertNotIn(key_secret, output)
    def test_missing_policy_is_fail_closed(self):
        cfg = MODULE.default_config()
        cfg["roles"]["planner"] = [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}]
        output = MODULE.render_diagnostics(config=cfg, keys={}, policy={"router_free_routes": {}})
        self.assertIn("нет совпадающего разрешённого бесплатного маршрута", output)
        self.assertIn("API-запросы не выполнялись", output)
    def test_discover_models_uses_authorization_header_not_query_string(self):
        seen = {}
        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, _limit):
                return b'{"data":[{"id":"model-a"}]}'
        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["headers"] = dict(request.header_items())
            seen["timeout"] = timeout
            return FakeResponse()
        # Не загружать пользовательский ~/.config/ai-team/.env:
        # тест проверяет исключительно OpenRouter-заголовок.
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "dummy-test-key"}, clear=True), \
                patch("ai_team.config_health.load_local_env", return_value=[]):
            status = MODULE.discover_models(opener=opener)
        self.assertEqual(status, 0)
        self.assertNotIn("dummy-test-key", seen["url"])
        self.assertIn("Authorization", seen["headers"])
        self.assertEqual(seen["timeout"], 15)
class TestPermissionDeniedClassification(unittest.TestCase):
    """Мёртвая ветка permission_words: классификация и пауза владельца."""

    def test_permission_body_on_400_is_permission_denied(self):
        category, message = MODULE._http_error_category(
            400, b'{"error":{"message":"Permission denied for model X"}}')
        self.assertEqual(category, "permission_denied")
        self.assertIn("запрещён", message)

    def test_permission_body_on_unlisted_status_is_permission_denied(self):
        category, _ = MODULE._http_error_category(
            451, b'{"error":{"message":"access denied by org policy"}}')
        self.assertEqual(category, "permission_denied")

    def test_status_specific_categories_still_win(self):
        # 5xx и 429 не перехватываются hint-проверкой (статус авторитетен).
        self.assertEqual(
            MODULE._http_error_category(
                503, b'{"error":{"message":"permission denied"}}')[0],
            "provider_unavailable")
        self.assertEqual(
            MODULE._http_error_category(
                429, b'{"error":{"message":"permission denied"}}')[0],
            "rate_limited_or_quota")
        self.assertEqual(
            MODULE._http_error_category(
                403, b'{"error":{"message":"permission denied"}}')[0],
            "permission_denied")

    def test_permission_category_maps_to_router_auth_pause(self):
        from ai_team.router_errors import RouterAuthError, classify_router_error

        class FakeProviderError(Exception):
            status = 400
            category = "permission_denied"
            provider = "gemini"
            model = "gemini-3.5-flash-lite"
            retry_after = None

        classified = classify_router_error(FakeProviderError("denied"))
        self.assertIsInstance(classified, RouterAuthError)


if __name__ == "__main__":
    unittest.main()
