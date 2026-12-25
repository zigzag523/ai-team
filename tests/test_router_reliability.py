from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error

import llm_router as ROUTER
import ai_team.router_cooldowns as cooldowns
from ai_team.router_errors import (
    RouterAuthError,
    RouterBillingError,
    RouterRateLimitError,
    classify_router_error,
    retry_after_of,
)
from ai_team.router_selection import rank_free_routes


def _http_error(status: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    body = json.dumps({"error": {"message": "provider test response"}}).encode("utf-8")
    return urllib.error.HTTPError(
        "https://provider.invalid/test", status, "mock provider error", headers, io.BytesIO(body)
    )


class RouterReliabilityTests(unittest.TestCase):
    def test_auth_and_billing_statuses_are_typed_and_never_fallback(self):
        cases = (
            (401, RouterAuthError, "auth_required"),
            (403, RouterAuthError, "auth_required"),
            (402, RouterBillingError, "billing_required"),
        )
        for status, error_type, error_code in cases:
            with self.subTest(status=status):
                calls = []

                def opener(_request, timeout=None):
                    calls.append(timeout)
                    raise _http_error(status)

                with tempfile.TemporaryDirectory() as td:
                    config_home = Path(td) / "config"
                    state_home = Path(td) / "state"
                    policy_path = config_home / "ai-team" / "ai-team-policy.json"
                    policy_path.parent.mkdir(parents=True)
                    policy_path.write_text(json.dumps({
                        "schema_version": 1,
                        "router_free_routes": {"general": [
                            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                            {"provider": "openrouter", "model": "openrouter/free"},
                        ]},
                    }), encoding="utf-8")
                    config = ROUTER.default_config()
                    config["roles"]["general"] = [
                        {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                        {"provider": "openrouter", "model": "openrouter/free"},
                    ]
                    keys = {
                        ROUTER.PROVIDERS["gemini"]["key"]: "mock-gemini-key",
                        ROUTER.PROVIDERS["openrouter"]["key"]: "mock-openrouter-key",
                    }
                    with patch.dict(os.environ, {
                        "XDG_CONFIG_HOME": str(config_home),
                        "XDG_STATE_HOME": str(state_home),
                    }):
                        router = ROUTER.ModelRouter(config=config, keys=keys, opener=opener)
                        with self.assertRaises(error_type) as caught:
                            router.generate("general", "Summarize this short note.")

                        self.assertEqual(len(calls), 1, "401/403/402 must stop before another route is called")
                        record = caught.exception.to_record()
                        self.assertEqual(record["code"], error_code)
                        self.assertEqual(record["status"], status)
                        self.assertFalse(record["retryable"])
                        self.assertTrue(record["requires_user_action"])
                        self.assertNotIn("provider test response", json.dumps(record))

    def test_classification_uses_status_not_error_message(self):
        self.assertIsNone(classify_router_error(RuntimeError("HTTP 401 unauthorized")))
        denied = SimpleNamespace(status=403, category="quota_or_billing", provider="gemini")
        classified = classify_router_error(RuntimeError("safe diagnostic"))
        self.assertIsNone(classified)
        # A typed status-bearing error wins over a body category, even when the
        # provider body incorrectly describes HTTP 403 as a quota/billing issue.
        class ProviderFailure(Exception):
            status = 403
            category = "quota_or_billing"
            provider = "gemini"
        result = classify_router_error(ProviderFailure("message is deliberately irrelevant"))
        self.assertIsInstance(result, RouterAuthError)
        self.assertEqual(result.to_record()["status"], 403)

    def test_router_error_record_is_versioned_bounded_and_serializable(self):
        error = RouterAuthError(
            "owner action required",
            status=403,
            provider="gemini" + "\nignored",
            model="x" * 500,
        )
        record = error.to_record()
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(record["code"], "auth_required")
        self.assertEqual(record["provider"], None)
        self.assertEqual(len(record["model"]), 120)
        self.assertEqual(json.loads(json.dumps(record)), record)

    def _read_retry_after(self, header: str | None):
        router = ROUTER.ModelRouter(opener=lambda _request, timeout=None: (_ for _ in ()).throw(
            _http_error(429, header)
        ))
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router._post_json("https://provider.invalid/test", {}, {}, 5, "gemini")
        return caught.exception

    def test_retry_after_supports_numeric_and_http_date(self):
        numeric = self._read_retry_after("37")
        self.assertEqual(numeric.retry_after, 37.0)
        target = datetime.now(timezone.utc) + timedelta(seconds=180)
        http_date = format_datetime(target, usegmt=True)
        parsed = self._read_retry_after(http_date)
        self.assertIsNotNone(parsed.retry_after)
        self.assertGreater(parsed.retry_after, 150)
        self.assertLessEqual(parsed.retry_after, 180)

    def test_retry_after_invalid_or_missing_header_uses_local_backoff(self):
        for header in ("tomorrow", "", None):
            with self.subTest(header=header):
                parsed = self._read_retry_after(header)
                self.assertIsNone(parsed.retry_after)
                self.assertIsInstance(classify_router_error(parsed), RouterRateLimitError)

    def test_retry_after_is_bounded_to_24_hours(self):
        self.assertEqual(retry_after_of(SimpleNamespace(retry_after=10**12)), 24 * 60 * 60)
        for value in (-1, float("nan"), float("inf"), True, "120"):
            with self.subTest(value=value):
                self.assertIsNone(retry_after_of(SimpleNamespace(retry_after=value)))

    def test_cooldown_survives_module_reload_and_caps_retry_after(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            retry_at = cooldowns.mark_route_failed(
                "gemini", "gemini-3.5-flash-lite", 429, retry_after=10**12
            )
            self.assertLessEqual(retry_at - datetime.now(timezone.utc).timestamp(), 24 * 60 * 60 + 1)
            reloaded = importlib.reload(cooldowns)
            self.assertEqual(
                reloaded.route_retry_at("gemini", "gemini-3.5-flash-lite"),
                retry_at,
            )

    def test_orchestrator_does_not_call_a_route_still_in_cooldown(self):
        orchestrator_path = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
        spec = importlib.util.spec_from_file_location("router_reliability_orchestrator", orchestrator_path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(td) / "config"),
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            config_home = Path(td) / "config" / "ai-team"
            config_home.mkdir(parents=True)
            (config_home / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "openrouter", "model": "openrouter/free"},
                ]},
            }), encoding="utf-8")
            cooldowns.mark_route_failed("gemini", "gemini-3.5-flash-lite", 429, retry_after=300)

            attempted = []
            class FakeModelRouter:
                def __init__(self, config):
                    self.route = dict(config["roles"]["planner"][0])
                def generate(self, role, prompt, system="", max_output_tokens=None, *, allow_paid=False):
                    attempted.append(self.route)
                    return SimpleNamespace(
                        text="mock response", provider=self.route["provider"],
                        model=self.route["model"], attempts=1, total_tokens=3,
                    )

            keys = {
                ROUTER.PROVIDERS["gemini"]["key"]: "mock-gemini-key",
                ROUTER.PROVIDERS["openrouter"]["key"]: "mock-openrouter-key",
            }
            with patch.object(ROUTER, "load_config", return_value=ROUTER.default_config()), \
                 patch.object(ROUTER, "available_keys", return_value=keys), \
                 patch.object(ROUTER, "ModelRouter", FakeModelRouter), \
                 patch.dict(sys.modules, {"llm_router": ROUTER}):
                config = ROUTER.default_config()
                config["roles"]["planner"] = [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "openrouter", "model": "openrouter/free"},
                ]
                with patch.object(ROUTER, "load_config", return_value=config):
                    result, identity = module._router_generate(
                        Path(td), "planner", "Summarize this note.", "", 128
                    )

            self.assertEqual(result, "mock response")
            self.assertIn("openrouter/openrouter/free", identity)
            self.assertEqual(attempted, [
                {"provider": "openrouter", "model": "openrouter/free"}
            ])


if __name__ == "__main__":
    unittest.main()
