"""OpenRouter -> Gemini reliability: 429 diagnostics, cooldowns, fallback budget.

All provider/network behaviour is mocked; no real API requests are made and
no real keys are used (dummy values only, asserted absent from diagnostics).
"""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
import socket
import ssl
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error

import llm_router as ROUTER
from ai_team import router_cooldowns as cooldowns
from ai_team.provider_platform import (
    AdapterError, OpenAICompatibleAdapter, extract_http_diagnostics,
)
from ai_team.router_errors import (
    RouterRateLimitError, RouterTransientError, classify_router_error,
    is_uncertain_router_error,
)

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "openrouter_gemini_orchestrator", ROOT / ".codex/tools/ai_team_orchestrator.py"
)
ORCH = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = ORCH
SPEC.loader.exec_module(ORCH)

GEMINI_MODEL = "gemini-3.5-flash-lite"
OR_FREE = "openrouter/free"
BODY_SECRET_MARKER = "BODY-SECRET-MARKER-12345"
FAKE_KEY = "unit-test-fake-key"

UPSTREAM_429_BODY = json.dumps({
    "error": {
        "message": f"Provider returned error; {BODY_SECRET_MARKER}",
        "code": 429,
        "metadata": {
            "provider_name": "Google AI Studio",
            "provider_code": "upstream_429",
            "error_type": "upstreamRateLimit",
        },
    }
}).encode("utf-8")


def _http_error(status=429, body=UPSTREAM_429_BODY, extra_headers=None):
    headers = {
        "X-Generation-Id": "gen-test-123",
        "X-RateLimit-Limit": "10",
        "X-RateLimit-Remaining": "0",
    }
    if extra_headers:
        headers.update(extra_headers)
    return urllib.error.HTTPError(
        "https://provider.invalid/v1/chat/completions", status,
        "mock provider error", headers, io.BytesIO(body),
    )


class _MockResponse:
    """Minimal context-manager response for the legacy transport tests."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, _size=-1):
        return self._payload


def _config(routes, *, role="general", max_fallbacks=2, retry_attempts=1):
    config = ROUTER.default_config()
    config["roles"][role] = [
        {"provider": provider, "model": model} for provider, model in routes
    ]
    config["limits"].update({
        "max_output_tokens": 16,
        "timeout_seconds": 60,
        "retry_attempts": retry_attempts,
        "max_fallbacks": max_fallbacks,
        "daily_request_limit": 0,
        "daily_token_limit": 0,
    })
    return config


class OpenRouterGeminiReliabilityTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(self._td.name) / "config"),
            "XDG_STATE_HOME": str(Path(self._td.name) / "state"),
        })
        env.start()
        self.addCleanup(env.stop)

    def _router(self, config, opener=None):
        return ROUTER.ModelRouter(
            config=config,
            keys={
                "OPENROUTER_API_KEY": FAKE_KEY,
                "GEMINI_API_KEY": FAKE_KEY,
            },
            opener=opener or (lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("unexpected network call in mock test")
            )),
        )

    # -- Scenario 1+2+13: upstream 429 metadata through the whole chain ----

    def test_legacy_http429_preserves_upstream_diagnostics_without_body_or_key(self):
        config = _config([("openrouter", OR_FREE)])

        def opener(_request, timeout=None):
            raise _http_error()

        router = self._router(config, opener=opener)
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router._post_json(
                "https://openrouter.ai/api/v1/chat/completions", {}, {}, 5, "OpenRouter",
            )
        exc = caught.exception
        self.assertEqual(exc.status, 429)
        self.assertTrue(exc.transient)
        self.assertIsNone(exc.retry_after)  # provider sent no Retry-After
        self.assertEqual(exc.provider_name, "Google AI Studio")
        self.assertEqual(exc.provider_code, "upstream_429")
        self.assertEqual(exc.error_type, "upstreamRateLimit")
        self.assertEqual(exc.generation_id, "gen-test-123")
        self.assertEqual(exc.request_id, "gen-test-123")
        self.assertEqual(exc.rate_limits.get("x-ratelimit-remaining"), "0")
        rendered = str(exc)
        self.assertIn("provider_name=Google AI Studio", rendered)
        self.assertIn("generation_id=gen-test-123", rendered)
        self.assertNotIn(BODY_SECRET_MARKER, rendered)
        self.assertNotIn(FAKE_KEY, rendered)
        self.assertNotIn(BODY_SECRET_MARKER, json.dumps(exc.rate_limits))

    def test_adapter_http429_preserves_diagnostics_and_router_conversion_keeps_them(self):
        adapter = OpenAICompatibleAdapter()

        def opener(_request, timeout=None):
            raise _http_error()

        with self.assertRaises(AdapterError) as caught:
            adapter._request(
                opener, "https://provider.invalid/chat/completions", "POST",
                {}, {}, 5, sent=True,
            )
        adapter_error = caught.exception
        self.assertEqual(adapter_error.status, 429)
        self.assertTrue(adapter_error.transient)
        self.assertEqual(adapter_error.provider_name, "Google AI Studio")
        self.assertEqual(adapter_error.provider_code, "upstream_429")
        self.assertEqual(adapter_error.error_type, "upstreamRateLimit")
        self.assertEqual(adapter_error.generation_id, "gen-test-123")
        self.assertEqual(adapter_error.rate_limits.get("x-ratelimit-limit"), "10")

        router = self._router(_config([("customprov", "vendor/model:free")]))
        router.provider_registry = SimpleNamespace(
            provider_ids={"customprov"},
            complete=lambda *a, **k: (_ for _ in ()).throw(adapter_error),
        )
        with self.assertRaises(ROUTER.ProviderError) as converted:
            router._call("customprov", "vendor/model:free", "hello", "", 16, 5)
        exc = converted.exception
        self.assertEqual(exc.provider_name, "Google AI Studio")
        self.assertEqual(exc.provider_code, "upstream_429")
        self.assertEqual(exc.error_type, "upstreamRateLimit")
        self.assertEqual(exc.generation_id, "gen-test-123")
        self.assertEqual(exc.model, "vendor/model:free")
        self.assertNotIn(BODY_SECRET_MARKER, str(exc))

    def test_classification_preserves_model_and_metadata_in_record(self):
        exc = ROUTER.ProviderError(
            "OpenRouter", f"Provider returned error; {BODY_SECRET_MARKER}",
            True, 429, 120, "quota_exhausted",
            provider_name="Google AI Studio", provider_code=429,
            error_type="upstreamRateLimit", generation_id="gen-test-123",
            rate_limits={"x-ratelimit-remaining": "0"},
            model="google/gemma-4-31b-it:free",
        )
        classified = classify_router_error(exc)
        self.assertIsInstance(classified, RouterRateLimitError)
        self.assertEqual(classified.model, "google/gemma-4-31b-it:free")
        self.assertEqual(classified.provider_name, "Google AI Studio")
        self.assertEqual(classified.provider_code, "429")
        self.assertEqual(classified.error_type, "upstreamRateLimit")
        self.assertEqual(classified.generation_id, "gen-test-123")
        self.assertEqual(classified.retry_after, 120)
        record = classified.to_record()
        self.assertEqual(record["provider_name"], "Google AI Studio")
        self.assertEqual(record["generation_id"], "gen-test-123")
        self.assertEqual(record["model"], "google/gemma-4-31b-it:free")
        self.assertEqual(record["rate_limits"], {"x-ratelimit-remaining": "0"})
        encoded = json.dumps(record)
        self.assertNotIn(BODY_SECRET_MARKER, encoded)
        self.assertNotIn(FAKE_KEY, encoded)
        self.assertIn("provider_name=Google AI Studio", str(classified))

    def test_secret_shaped_diagnostics_are_dropped(self):
        secret_like = "sk-" + "a" * 24
        exc = ROUTER.ProviderError(
            "OpenRouter", "rate limited", True, 429,
            generation_id=secret_like, provider_name=secret_like,
        )
        self.assertIsNone(exc.generation_id)
        self.assertIsNone(exc.provider_name)
        classified = classify_router_error(exc)
        self.assertNotIn(secret_like, json.dumps(classified.to_record()))

    def test_absent_upstream_fields_are_not_invented(self):
        body = json.dumps({
            "error": {"message": "Provider returned error", "code": 429}
        }).encode("utf-8")
        diagnostics = extract_http_diagnostics(
            {"X-Generation-Id": "gen-only-id"}, body,
        )
        self.assertIsNone(diagnostics["provider_name"])
        self.assertIsNone(diagnostics["provider_code"])
        self.assertIsNone(diagnostics["error_type"])
        self.assertEqual(diagnostics["generation_id"], "gen-only-id")

    # -- Scenarios 3+4+5: cooldown behaviour --------------------------------

    def test_missing_retry_after_uses_safe_local_cooldown_and_no_same_route_retry(self):
        router = self._router(_config(
            [("openrouter", OR_FREE)], max_fallbacks=0, retry_attempts=3,
        ))
        error = ROUTER.ProviderError(
            "OpenRouter", "rate limited", True, 429, None, "rate_limited",
            model=OR_FREE,
        )
        with patch.object(router, "_call", side_effect=error) as call:
            with self.assertRaises(RouterRateLimitError):
                router.generate("general", "hello")
        self.assertEqual(call.call_count, 1)
        retry_at = cooldowns.route_retry_at("openrouter", OR_FREE)
        self.assertIsNotNone(retry_at)
        delay = retry_at - time.time()
        self.assertGreaterEqual(delay, 30)
        self.assertLessEqual(delay, 120)  # initial bounded backoff, not endless

    def test_retry_after_is_reflected_in_cooldown(self):
        router = self._router(_config(
            [("openrouter", OR_FREE)], max_fallbacks=0, retry_attempts=3,
        ))
        error = ROUTER.ProviderError(
            "OpenRouter", "rate limited", True, 429, 900, "rate_limited",
        )
        with patch.object(router, "_call", side_effect=error):
            with self.assertRaises(RouterRateLimitError):
                router.generate("general", "hello")
        retry_at = cooldowns.route_retry_at("openrouter", OR_FREE)
        self.assertIsNotNone(retry_at)
        self.assertGreaterEqual(retry_at - time.time(), 800)

    def test_active_cooldown_prevents_network_call_to_same_model(self):
        cooldowns.mark_route_failed("openrouter", OR_FREE, 429, retry_after=600)
        router = self._router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            return ("gemini ok", 5, 2, 7, ())

        with patch.object(router, "_call", side_effect=fake_call):
            # Complex prompt keeps the configured OpenRouter-first order.
            result = router.generate("general", "plan the architecture refactor")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(calls, [("gemini", GEMINI_MODEL)])

    def test_success_clears_cooldown(self):
        cooldowns.mark_route_failed("gemini", GEMINI_MODEL, 429, retry_after=600)
        self.assertIsNotNone(cooldowns.route_retry_at("gemini", GEMINI_MODEL))
        router = self._router(_config([("gemini", GEMINI_MODEL)], max_fallbacks=0))
        # Bypass only the pre-dispatch cooldown *check* so the mocked success
        # path runs; the real mark_route_success clearing is under test.
        with patch.object(cooldowns, "route_retry_at", return_value=None), \
             patch.object(router, "_call", return_value=("ok", 1, 1, 2, ())):
            result = router.generate("general", "hello")
        self.assertEqual(result.text, "ok")
        self.assertIsNone(cooldowns.route_retry_at("gemini", GEMINI_MODEL))

    def test_cooldown_is_per_provider_model_pair_not_whole_provider(self):
        cooldowns.mark_route_failed("openrouter", "shared-model:free", 429)
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", "shared-model:free"))
        self.assertIsNone(cooldowns.route_retry_at("gemini", "shared-model:free"))
        self.assertIsNone(cooldowns.route_retry_at("openrouter", "other-model:free"))

    def test_gemini_models_prefix_shares_one_cooldown(self):
        cooldowns.mark_route_failed("gemini", f"models/{GEMINI_MODEL}", 429)
        self.assertIsNotNone(cooldowns.route_retry_at("gemini", GEMINI_MODEL))
        self.assertIsNotNone(cooldowns.route_retry_at("gemini", f"models/{GEMINI_MODEL}"))

    # -- Scenarios 6+7+9(D6)+10: fallback routing ---------------------------

    def test_openrouter_429_falls_back_to_direct_gemini(self):
        router = self._router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []
        rate_limited = ROUTER.ProviderError(
            "OpenRouter", "rate limited", True, 429, 300, "rate_limited",
            provider_name="Google AI Studio", generation_id="gen-test-123",
        )

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            if provider == "openrouter":
                raise rate_limited
            return ("gemini fallback response", 5, 2, 7, ())

        with patch.object(router, "_call", side_effect=fake_call):
            result = router.generate("general", "plan the architecture refactor")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(result.model, GEMINI_MODEL)
        self.assertEqual(calls, [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)])
        # The rejected OpenRouter route (only) is now in cooldown.
        retry_at = cooldowns.route_retry_at("openrouter", OR_FREE)
        self.assertIsNotNone(retry_at)
        self.assertGreaterEqual(retry_at - time.time(), 250)
        self.assertIsNone(cooldowns.route_retry_at("gemini", GEMINI_MODEL))

    def test_transient_503_is_terminal_uncertain_without_fallback(self):
        # Definite HTTP 429 is the only HTTP response that may fall back.
        # A transmitted 503 is terminal even when a stub _call omits the
        # uncertain flag; the route still cools down and is not retried.
        router = self._router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            if provider == "openrouter":
                raise ROUTER.ProviderError(
                    "OpenRouter", "temporarily unavailable", True, 503, None,
                    "provider_unavailable",
                )
            return ("gemini ok", 5, 2, 7, ())

        with patch.object(router, "_call", side_effect=fake_call):
            with self.assertRaises(ROUTER.ProviderError) as caught:
                router.generate("general", "plan the architecture refactor")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(calls, [("openrouter", OR_FREE)])
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_all_routes_429_terminates_within_max_fallbacks_and_keeps_gemini(self):
        routes = [
            ("openrouter", "vendor/a:free"),
            ("openrouter", "vendor/b:free"),
            ("openrouter", "vendor/c:free"),
            ("openrouter", "vendor/d:free"),
            ("gemini", GEMINI_MODEL),
        ]
        router = self._router(_config(
            routes, max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            raise ROUTER.ProviderError(
                "provider", "rate limited", True, 429, 60, "rate_limited",
            )

        with patch.object(router, "_call", side_effect=fake_call):
            with self.assertRaises(RouterRateLimitError):
                router.generate("general", "hello")
        # max_fallbacks=2 => at most three routes, none repeated, and the
        # direct Gemini route stayed reachable within that budget.
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 3)
        self.assertIn(("gemini", GEMINI_MODEL), calls)

    def test_default_limits_preserve_owner_values(self):
        limits = ROUTER.default_config()["limits"]
        self.assertEqual(limits["max_fallbacks"], 2)
        self.assertEqual(limits["max_output_tokens"], 1200)
        self.assertEqual(limits["timeout_seconds"], 60)
        self.assertEqual(limits["retry_attempts"], 1)
        self.assertEqual(limits["daily_request_limit"], 0)
        self.assertEqual(limits["daily_token_limit"], 0)

    # -- Scenarios 8+9: fail-closed allow-list / no paid fallback -----------

    def test_unconfirmed_models_are_blocked_before_any_network_call(self):
        for routes in (
            [("openrouter", "vendor/paid-model")],          # no :free suffix
            [("gemini", "gemini-3.1-pro")],                 # not owner-confirmed
        ):
            with self.subTest(routes=routes):
                router = self._router(_config(routes, max_fallbacks=2))
                with patch.object(router, "_call") as call:
                    with self.assertRaises(RuntimeError):
                        router.generate("general", "hello")
                call.assert_not_called()

    def test_paid_model_is_never_used_as_fallback(self):
        router = self._router(_config(
            [("openrouter", OR_FREE), ("openrouter", "vendor/paid-model")],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            raise ROUTER.ProviderError(
                "OpenRouter", "rate limited", True, 429, 120, "rate_limited",
            )

        with patch.object(router, "_call", side_effect=fake_call):
            with self.assertRaises(RouterRateLimitError):
                router.generate("general", "plan the architecture refactor")
        self.assertEqual(calls, [("openrouter", OR_FREE)])


class OrchestratorRouteSelectionTests(unittest.TestCase):
    """Orchestrator layer: configured fallback budget + no double cooldown."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.config_home = Path(self._td.name) / "config"
        self.state_home = Path(self._td.name) / "state"
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
        })
        env.start()
        self.addCleanup(env.stop)

    def _run(self, policy_routes, cfg_routes, fake_router):
        policy_dir = self.config_home / "ai-team"
        policy_dir.mkdir(parents=True, exist_ok=True)
        (policy_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": policy_routes},
        }), encoding="utf-8")
        cfg = {
            "roles": {"planner": cfg_routes},
            # Deliberately no max_fallbacks: orchestrator must use the safe
            # default of 2 (at most three routes), not a hardcoded slice.
            "limits": {"max_output_tokens": 1200, "timeout_seconds": 60},
        }
        fake_module = SimpleNamespace(
            ModelRouter=fake_router, load_config=lambda: cfg,
        )
        with patch.dict(sys.modules, {"llm_router": fake_module}):
            return ORCH._router_generate(Path(self._td.name), "planner", "Plan this", "System", 100)

    def test_orchestrator_keeps_gemini_within_three_route_budget(self):
        policy_routes = [
            {"provider": "openrouter", "model": "vendor/a:free"},
            {"provider": "openrouter", "model": "vendor/b:free"},
            {"provider": "openrouter", "model": "vendor/c:free"},
            {"provider": "gemini", "model": GEMINI_MODEL},
        ]
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                route = dict(self.config["roles"][role][0])
                calls.append(route)
                if route["provider"] == "openrouter":
                    raise RouterRateLimitError(provider="openrouter", retry_after=35.0, status=429)
                return SimpleNamespace(
                    text="plan", provider=route["provider"], model=route["model"],
                    attempts=1, total_tokens=18,
                )

        text, identity = self._run(policy_routes, list(policy_routes), FakeRouter)
        self.assertEqual(text, "plan")
        self.assertTrue(identity.startswith(f"gemini/{GEMINI_MODEL}"))
        self.assertEqual(calls, [
            {"provider": "openrouter", "model": "vendor/a:free"},
            {"provider": "openrouter", "model": "vendor/b:free"},
            {"provider": "gemini", "model": GEMINI_MODEL},
        ])

    def test_orchestrator_does_not_double_mark_cooldown(self):
        policy_routes = [
            {"provider": "gemini", "model": GEMINI_MODEL},
            {"provider": "openrouter", "model": OR_FREE},
        ]
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                route = dict(self.config["roles"][role][0])
                calls.append(route)
                if route["provider"] == "gemini":
                    # Simulate ModelRouter: it already cooled the route down.
                    cooldowns.mark_route_failed("gemini", GEMINI_MODEL, 429, retry_after=35)
                    raise RouterRateLimitError(provider="gemini", retry_after=35.0, status=429)
                return SimpleNamespace(
                    text="plan", provider=route["provider"], model=route["model"],
                    attempts=1, total_tokens=18,
                )

        text, _identity = self._run(policy_routes, list(policy_routes), FakeRouter)
        self.assertEqual(text, "plan")
        self.assertEqual(len(calls), 2)
        data = json.loads(
            (self.state_home / "ai-team" / "router-cooldowns.json").read_text(encoding="utf-8")
        )
        entry = data["routes"][f"gemini/{GEMINI_MODEL}"]
        self.assertEqual(entry["failures"], 1)


# ---------------------------------------------------------------------------
# Final adversarial review: real route order, corrupt cooldown store,
# uncertain timeouts and diagnostics sanitization.
# ---------------------------------------------------------------------------

REAL_ROUTES = [
    ("openrouter", "google/gemma-4-31b-it:free"),
    ("openrouter", OR_FREE),
    ("gemini", "gemini-3.6-flash"),        # NOT owner-confirmed in FREE_GEMINI_MODELS
    ("gemini", GEMINI_MODEL),              # owner-confirmed direct Gemini route
]
NORMAL_PROMPT = "x " * 900  # >1200 chars, no complexity markers => "normal"


def _make_router(config, opener=None):
    return ROUTER.ModelRouter(
        config=config,
        keys={"OPENROUTER_API_KEY": FAKE_KEY, "GEMINI_API_KEY": FAKE_KEY},
        opener=opener or (lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("unexpected network call in mock test")
        )),
    )


class _EnvTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.config_home = Path(self._td.name) / "config"
        self.state_home = Path(self._td.name) / "state"
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
        })
        env.start()
        self.addCleanup(env.stop)

    def _cooldown_file(self, text):
        path = self.state_home / "ai-team" / "router-cooldowns.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class RealOrderFallbackTests(_EnvTestCase):
    """Fixture matching the previously verified 'general' route order:

    1. openrouter/google/gemma-4-31b-it:free
    2. openrouter/openrouter/free
    3. gemini/gemini-3.6-flash        (unconfirmed -> must never reach network)
    4. gemini/gemini-3.5-flash-lite   (confirmed direct Gemini)
    """

    def _fake_call(self, calls, *, gemini_fails=False):
        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            if model == "gemini-3.6-flash":
                raise AssertionError("unconfirmed gemini-3.6-flash reached the network layer")
            if provider == "openrouter":
                raise ROUTER.ProviderError(
                    "OpenRouter", "rate limited", True, 429, 120, "rate_limited",
                )
            if gemini_fails:
                raise ROUTER.ProviderError(
                    "Gemini", "rate limited", True, 429, 120, "rate_limited",
                )
            return ("gemini lite ok", 5, 2, 7, ())
        return fake_call

    def test_normal_order_or429_or429_then_gemini_lite_within_budget(self):
        router = _make_router(_config(REAL_ROUTES, max_fallbacks=2, retry_attempts=3))
        calls = []
        with patch.object(router, "_call", side_effect=self._fake_call(calls)):
            result = router.generate("general", NORMAL_PROMPT)
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(result.model, GEMINI_MODEL)
        self.assertEqual(calls, [
            ("openrouter", "google/gemma-4-31b-it:free"),
            ("openrouter", OR_FREE),
            ("gemini", GEMINI_MODEL),
        ])
        self.assertLessEqual(len(calls), 3)

    def test_complex_prompt_keeps_same_reachable_gemini_within_budget(self):
        router = _make_router(_config(REAL_ROUTES, max_fallbacks=2, retry_attempts=3))
        calls = []
        with patch.object(router, "_call", side_effect=self._fake_call(calls)):
            result = router.generate("general", "plan the architecture refactor")
        self.assertEqual(result.model, GEMINI_MODEL)
        self.assertEqual(calls, [
            ("openrouter", "google/gemma-4-31b-it:free"),
            ("openrouter", OR_FREE),
            ("gemini", GEMINI_MODEL),
        ])

    def test_simple_prompt_respects_budget_and_allowlist(self):
        router = _make_router(_config(REAL_ROUTES, max_fallbacks=2, retry_attempts=3))
        calls = []
        with patch.object(router, "_call", side_effect=self._fake_call(calls)):
            result = router.generate("general", "hello")
        self.assertEqual(result.model, GEMINI_MODEL)
        self.assertLessEqual(len(calls), 3)
        self.assertNotIn(("gemini", "gemini-3.6-flash"), calls)
        self.assertIn(("gemini", GEMINI_MODEL), calls)

    def test_all_real_routes_fail_stops_at_three_calls_without_unconfirmed_gemini(self):
        router = _make_router(_config(REAL_ROUTES, max_fallbacks=2, retry_attempts=3))
        calls = []
        with patch.object(
            router, "_call", side_effect=self._fake_call(calls, gemini_fails=True),
        ):
            with self.assertRaises(RouterRateLimitError):
                router.generate("general", NORMAL_PROMPT)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 3)
        self.assertNotIn("gemini-3.6-flash", [model for _p, model in calls])

    def test_gemini_36_flash_alone_is_rejected_before_network(self):
        router = _make_router(_config(
            [("gemini", "gemini-3.6-flash")], max_fallbacks=2,
        ))
        with patch.object(router, "_call") as call:
            with self.assertRaises(RuntimeError):
                router.generate("general", "hello")
        call.assert_not_called()


class RealOrderOrchestratorTests(_EnvTestCase):
    def _run(self, policy_routes, cfg_routes, fake_router):
        policy_dir = self.config_home / "ai-team"
        policy_dir.mkdir(parents=True, exist_ok=True)
        (policy_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": policy_routes},
        }), encoding="utf-8")
        cfg = {
            "roles": {"planner": cfg_routes},
            "limits": {"max_output_tokens": 1200, "timeout_seconds": 60,
                       "retry_attempts": 1, "max_fallbacks": 2},
        }
        fake_module = SimpleNamespace(ModelRouter=fake_router, load_config=lambda: cfg)
        with patch.dict(sys.modules, {"llm_router": fake_module}):
            return ORCH._router_generate(Path(self._td.name), "planner", "Plan this", "System", 100)

    def _policy_routes(self):
        return [
            {"provider": "openrouter", "model": "google/gemma-4-31b-it:free"},
            {"provider": "openrouter", "model": OR_FREE},
            {"provider": "gemini", "model": GEMINI_MODEL},
        ]

    def _cfg_routes(self):
        return [
            {"provider": "openrouter", "model": "google/gemma-4-31b-it:free"},
            {"provider": "openrouter", "model": OR_FREE},
            {"provider": "gemini", "model": "gemini-3.6-flash"},
            {"provider": "gemini", "model": GEMINI_MODEL},
        ]

    def test_orchestrator_real_order_filters_unconfirmed_and_reaches_gemini(self):
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                route = dict(self.config["roles"][role][0])
                calls.append(route)
                if route["model"] == "gemini-3.6-flash":
                    raise AssertionError("unconfirmed gemini-3.6-flash reached generate()")
                if route["provider"] == "openrouter":
                    raise RouterRateLimitError(provider="openrouter", retry_after=60.0, status=429)
                return SimpleNamespace(
                    text="plan", provider=route["provider"], model=route["model"],
                    attempts=1, total_tokens=18,
                )

        text, identity = self._run(self._policy_routes(), self._cfg_routes(), FakeRouter)
        self.assertEqual(text, "plan")
        self.assertTrue(identity.startswith(f"gemini/{GEMINI_MODEL}"))
        self.assertEqual(calls, [
            {"provider": "openrouter", "model": "google/gemma-4-31b-it:free"},
            {"provider": "openrouter", "model": OR_FREE},
            {"provider": "gemini", "model": GEMINI_MODEL},
        ])
        self.assertLessEqual(len(calls), 3)

    def test_orchestrator_real_order_all_fail_within_budget(self):
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                route = dict(self.config["roles"][role][0])
                calls.append(route)
                if route["model"] == "gemini-3.6-flash":
                    raise AssertionError("unconfirmed gemini-3.6-flash reached generate()")
                raise RouterRateLimitError(
                    provider=route["provider"], retry_after=60.0, status=429,
                )

        with self.assertRaises(ORCH.RouterPausedError):
            self._run(self._policy_routes(), self._cfg_routes(), FakeRouter)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("gemini-3.6-flash", [route["model"] for route in calls])

    def test_orchestrator_uncertain_result_never_reaches_gemini(self):
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                route = dict(self.config["roles"][role][0])
                calls.append(route)
                if route["model"] == "gemini-3.6-flash":
                    raise AssertionError("unconfirmed gemini-3.6-flash reached generate()")
                raise ROUTER.ProviderError(
                    "OpenRouter", "temporarily unavailable outcome unknown",
                    True, 503, None, "provider_unavailable", uncertain_result=True,
                )

        with self.assertRaises(ORCH.RouterPausedError) as caught:
            self._run(self._policy_routes(), self._cfg_routes(), FakeRouter)
        self.assertIn("uncertain_result", str(caught.exception))
        # Terminal at the Orchestrator layer too: no second route, and in
        # particular no OpenRouter -> direct Gemini fallback.
        self.assertEqual(calls, [
            {"provider": "openrouter", "model": "google/gemma-4-31b-it:free"},
        ])

    def test_orchestrator_409_and_425_never_reach_next_route(self):
        for status in (409, 425):
            with self.subTest(status=status):
                calls = []

                class FakeRouter:
                    def __init__(self, config):
                        self.config = config

                    def generate(self, role, prompt, system=None, max_output_tokens=None,
                                 *, allow_paid=False, messages=None, tools=None):
                        route = dict(self.config["roles"][role][0])
                        calls.append(route)
                        if route["model"] == "gemini-3.6-flash":
                            raise AssertionError("unconfirmed gemini-3.6-flash reached generate()")
                        # Deliberately omit uncertain_result: HTTP 409/425
                        # after a transmitted POST are terminal by status.
                        raise ROUTER.ProviderError(
                            "OpenRouter", "transient HTTP outcome unknown",
                            True, status, None, "provider_transient",
                        )

                with self.assertRaises(ORCH.RouterPausedError) as caught:
                    self._run(self._policy_routes(), self._cfg_routes(), FakeRouter)
                self.assertIn("uncertain_result", str(caught.exception))
                self.assertEqual(calls, [
                    {"provider": "openrouter", "model": "google/gemma-4-31b-it:free"},
                ])

    def test_orchestrator_policy_containing_unconfirmed_gemini_fails_closed(self):
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                calls.append(dict(self.config["roles"][role][0]))
                return SimpleNamespace(text="plan", provider="gemini", model=GEMINI_MODEL,
                                       attempts=1, total_tokens=18)

        policy_routes = self._policy_routes() + [
            {"provider": "gemini", "model": "gemini-3.6-flash"},
        ]
        with self.assertRaises(ORCH.RouterPausedError):
            self._run(policy_routes, self._cfg_routes(), FakeRouter)
        self.assertEqual(calls, [])

    def test_orchestrator_with_corrupt_cooldown_file_is_not_blocked(self):
        self._cooldown_file("{corrupt json")
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(self, role, prompt, system=None, max_output_tokens=None,
                         *, allow_paid=False, messages=None, tools=None):
                route = dict(self.config["roles"][role][0])
                calls.append(route)
                if route["provider"] == "openrouter":
                    raise RouterRateLimitError(provider="openrouter", retry_after=35.0, status=429)
                return SimpleNamespace(
                    text="plan", provider=route["provider"], model=route["model"],
                    attempts=1, total_tokens=18,
                )

        policy_routes = [
            {"provider": "openrouter", "model": OR_FREE},
            {"provider": "gemini", "model": GEMINI_MODEL},
        ]
        text, _identity = self._run(policy_routes, list(policy_routes), FakeRouter)
        self.assertEqual(text, "plan")
        self.assertEqual([route["provider"] for route in calls], ["openrouter", "gemini"])


class CorruptCooldownStoreTests(_EnvTestCase):
    def test_missing_cooldown_file_means_route_ready(self):
        self.assertIsNone(cooldowns.route_retry_at("gemini", "never-marked-model"))

    def test_corrupt_cooldown_file_does_not_raise_or_block_other_routes(self):
        self._cooldown_file("{broken json")
        self.assertIsNone(cooldowns.route_retry_at("gemini", "corrupt-model"))
        retry_at = cooldowns.mark_route_failed("gemini", "corrupt-model", 429, retry_after=300)
        self.assertGreaterEqual(retry_at - time.time(), 240)
        self.assertAlmostEqual(cooldowns.route_retry_at("gemini", "corrupt-model"), retry_at, places=3)
        # Unrelated routes are not blocked by the corrupt store.
        self.assertIsNone(cooldowns.route_retry_at("gemini", "other-model"))
        self.assertIsNone(cooldowns.route_retry_at("openrouter", "corrupt-model"))
        self.assertIn("gemini/corrupt-model", cooldowns.cooldown_status())

    def test_partially_written_cooldown_file_behaves_like_corrupt(self):
        self._cooldown_file('{"schema_version":1,"routes":{"gemini/partial-model":{"retry_at":')
        retry_at = cooldowns.mark_route_failed("gemini", "partial-model", 429, retry_after=300)
        self.assertAlmostEqual(cooldowns.route_retry_at("gemini", "partial-model"), retry_at, places=3)

    def test_cooldown_marked_before_corruption_is_still_honoured(self):
        retry_at = cooldowns.mark_route_failed("gemini", "pre-corrupt-model", 429, retry_after=600)
        self.assertAlmostEqual(cooldowns.route_retry_at("gemini", "pre-corrupt-model"), retry_at, places=3)
        self._cooldown_file("{now corrupt")
        self.assertAlmostEqual(cooldowns.route_retry_at("gemini", "pre-corrupt-model"), retry_at, places=3)
        cooldowns.mark_route_success("gemini", "pre-corrupt-model")
        self.assertIsNone(cooldowns.route_retry_at("gemini", "pre-corrupt-model"))

    def test_unavailable_state_directory_uses_fallback_without_blocking_others(self):
        # State base path exists as a regular file: every persistent
        # read/write fails with OSError (same handling class as PermissionError).
        self.state_home.mkdir(parents=True, exist_ok=True)
        (self.state_home / "ai-team").write_text("not a directory", encoding="utf-8")
        self.assertIsNone(cooldowns.route_retry_at("gemini", "sentinel-model-xyz"))
        retry_at = cooldowns.mark_route_failed("gemini", "sentinel-model-xyz", 429, retry_after=300)
        self.assertGreaterEqual(retry_at - time.time(), 240)
        self.assertAlmostEqual(cooldowns.route_retry_at("gemini", "sentinel-model-xyz"), retry_at, places=3)
        self.assertIsNone(cooldowns.route_retry_at("gemini", "unrelated-model"))
        cooldowns.mark_route_success("gemini", "sentinel-model-xyz")
        self.assertIsNone(cooldowns.route_retry_at("gemini", "sentinel-model-xyz"))

    def test_router_with_corrupt_cooldown_remembers_limit_and_falls_back(self):
        self._cooldown_file("{corrupt")
        router = _make_router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            if provider == "openrouter":
                raise ROUTER.ProviderError(
                    "OpenRouter", "rate limited", True, 429, 300, "rate_limited",
                )
            return ("gemini ok", 5, 2, 7, ())

        with patch.object(router, "_call", side_effect=fake_call):
            result = router.generate("general", "plan the architecture refactor")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(calls, [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)])

        calls.clear()
        with patch.object(router, "_call", side_effect=fake_call):
            result = router.generate("general", "plan the architecture refactor")
        self.assertEqual(result.provider, "gemini")
        # Limited OpenRouter route was remembered despite the corrupt file.
        self.assertEqual(calls, [("gemini", GEMINI_MODEL)])


class TimeoutUncertaintyTests(_EnvTestCase):
    def _post(self, opener):
        router = _make_router(_config([("openrouter", OR_FREE)]), opener=opener)
        return router._post_json("https://provider.invalid/test", {}, {}, 5, "OpenRouter")

    def test_legacy_timeout_is_uncertain(self):
        def opener(_request, timeout=None):
            raise TimeoutError("timed out")
        with self.assertRaises(ROUTER.ProviderError) as caught:
            self._post(opener)
        exc = caught.exception
        self.assertEqual(exc.category, "timeout_uncertain")
        self.assertTrue(exc.uncertain_result)
        self.assertTrue(exc.transient)
        self.assertIsNone(exc.status)

    def test_legacy_urlerror_timeout_uncertain_connect_refused_network(self):
        def timeout_opener(_request, timeout=None):
            raise urllib.error.URLError(TimeoutError("timed out"))
        with self.assertRaises(ROUTER.ProviderError) as caught:
            self._post(timeout_opener)
        self.assertEqual(caught.exception.category, "timeout_uncertain")
        self.assertTrue(caught.exception.uncertain_result)

        def refused_opener(_request, timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        with self.assertRaises(ROUTER.ProviderError) as caught2:
            self._post(refused_opener)
        self.assertEqual(caught2.exception.category, "network")
        self.assertFalse(caught2.exception.uncertain_result)

    def test_adapter_timeout_sent_uncertain_unsent_network_and_conversion(self):
        adapter = OpenAICompatibleAdapter()

        def opener(_request, timeout=None):
            raise TimeoutError("timed out")

        with self.assertRaises(AdapterError) as sent_caught:
            adapter._request(opener, "https://provider.invalid/x", "POST", {}, {}, 5, sent=True)
        self.assertEqual(sent_caught.exception.category, "timeout_uncertain")
        self.assertTrue(sent_caught.exception.uncertain_result)

        with self.assertRaises(AdapterError) as unsent_caught:
            adapter._request(opener, "https://provider.invalid/x", "GET", {}, None, 5, sent=False)
        self.assertEqual(unsent_caught.exception.category, "network")
        self.assertFalse(unsent_caught.exception.uncertain_result)

        router = _make_router(_config([("customprov", "vendor/model:free")]))
        router.provider_registry = SimpleNamespace(
            provider_ids={"customprov"},
            complete=lambda *a, **k: (_ for _ in ()).throw(sent_caught.exception),
        )
        with self.assertRaises(ROUTER.ProviderError) as converted:
            router._call("customprov", "vendor/model:free", "hello", "", 16, 5)
        self.assertEqual(converted.exception.category, "timeout_uncertain")
        self.assertTrue(converted.exception.uncertain_result)

    def test_generate_uncertain_timeout_never_retries_or_falls_back(self):
        router = _make_router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            raise ROUTER.ProviderError(
                "OpenRouter", "timed out", True, category="timeout_uncertain",
                uncertain_result=True,
            )

        with patch.object(router, "_call", side_effect=fake_call):
            with self.assertRaises(ROUTER.ProviderError) as caught:
                router.generate("general", "plan the architecture refactor")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(calls, [("openrouter", OR_FREE)])
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_generate_network_error_falls_back_without_same_route_retry(self):
        router = _make_router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            if provider == "openrouter":
                raise ROUTER.ProviderError(
                    "OpenRouter", "connection refused", True, category="network",
                )
            return ("gemini ok", 5, 2, 7, ())

        with patch.object(router, "_call", side_effect=fake_call):
            result = router.generate("general", "plan the architecture refactor")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(calls, [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)])

    def test_generate_known_transient_without_status_retries_same_route_bounded(self):
        router = _make_router(_config(
            [("openrouter", OR_FREE)], max_fallbacks=0, retry_attempts=1,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            if len(calls) == 1:
                raise ROUTER.ProviderError(
                    "OpenRouter", "temporary glitch", True, category="provider_error",
                )
            return ("recovered", 5, 2, 7, ())

        with patch.object(router, "_call", side_effect=fake_call), \
             patch("llm_router.time.sleep", lambda _seconds: None):
            result = router.generate("general", "hello")
        self.assertEqual(result.text, "recovered")
        self.assertEqual(calls, [("openrouter", OR_FREE), ("openrouter", OR_FREE)])


class DiagnosticsSanitizationTests(_EnvTestCase):
    def test_extract_never_copies_authorization_or_secret_fields(self):
        headers = {
            "Authorization": "Bearer " + "A" * 30,
            "X-Api-Key": "secretvalue123456",
            "X-Generation-Id": "sk-" + "a" * 24,
            "X-RateLimit-Remaining": "5",
        }
        body = json.dumps({"error": {
            "message": "provider error",
            "provider_name": "Bearer " + "B" * 30,
            "provider_code": {"nested": "x"},
            "error_type": "upstreamRateLimit",
            "generation_id": "sk-" + "c" * 24,
        }}).encode("utf-8")
        diagnostics = extract_http_diagnostics(headers, body)
        self.assertIsNone(diagnostics["provider_name"])
        self.assertIsNone(diagnostics["provider_code"])
        self.assertEqual(diagnostics["error_type"], "upstreamRateLimit")
        self.assertIsNone(diagnostics["generation_id"])
        self.assertEqual(diagnostics["rate_limits"], {"x-ratelimit-remaining": "5"})
        encoded = json.dumps(diagnostics)
        for marker in ("Bearer", "sk-", "secretvalue", "A" * 30, "B" * 30):
            self.assertNotIn(marker, encoded)

    def test_adapter_error_sanitizes_fields_and_rate_limits(self):
        exc = AdapterError(
            "x", category="rate_limit", status=429, transient=True,
            provider_name="x" * 200,
            provider_code="sk-" + "a" * 24,
            generation_id="gen-ok",
            rate_limits={
                "authorization": "Bearer " + "A" * 30,
                "x-ratelimit-remaining": "0",
                5: "non-string-key",
                "bad key!": "value",
                "x-long": "z" * 100,
            },
        )
        self.assertEqual(len(exc.provider_name), 80)
        self.assertIsNone(exc.provider_code)
        self.assertEqual(exc.generation_id, "gen-ok")
        self.assertEqual(set(exc.rate_limits), {"x-ratelimit-remaining", "x-long"})
        self.assertEqual(len(exc.rate_limits["x-long"]), 40)

    def test_provider_error_sanitizes_on_construction_and_render_after_mutation(self):
        exc = ROUTER.ProviderError(
            "OpenRouter", "rate limited", True, 429,
            provider_name="sk-" + "a" * 24,
            error_type="bad\ntype",
            provider_code={"nested": "code"},
            generation_id="g" * 200,
            rate_limits={"authorization": "Bearer " + "A" * 30,
                         "x-ratelimit-limit": "10"},
            model="sk-" + "b" * 24,
        )
        self.assertIsNone(exc.provider_name)
        self.assertIsNone(exc.error_type)
        self.assertIsNone(exc.provider_code)
        self.assertEqual(len(exc.generation_id), 80)
        self.assertEqual(exc.rate_limits, {"x-ratelimit-limit": "10"})
        self.assertIsNone(exc.model)
        exc.provider_name = "sk-" + "d" * 24
        exc.rate_limits = {"authorization": "Bearer " + "C" * 30}
        rendered = str(exc)
        self.assertNotIn("sk-", rendered)
        self.assertNotIn("Bearer", rendered)

    def test_classification_record_never_contains_secrets_from_duck_typed_error(self):
        exc = SimpleNamespace(
            status=429, category="rate_limited", provider="openrouter",
            model="vendor/model:free", retry_after=10,
            provider_name="sk-" + "a" * 24,
            provider_code="sk-" + "b" * 24,
            error_type="Bearer " + "D" * 30,
            generation_id="Bearer " + "E" * 30,
            rate_limits={"authorization": "Bearer " + "F" * 30,
                         "x-ratelimit-remaining": "0"},
        )
        classified = classify_router_error(exc)
        self.assertIsInstance(classified, RouterRateLimitError)
        record = classified.to_record()
        self.assertIsNone(record["provider_name"])
        self.assertIsNone(record["provider_code"])
        self.assertIsNone(record["error_type"])
        self.assertIsNone(record["generation_id"])
        self.assertEqual(record["rate_limits"], {"x-ratelimit-remaining": "0"})
        encoded = json.dumps(record)
        for marker in ("sk-", "Bearer", "A" * 24, "D" * 30, "F" * 30):
            self.assertNotIn(marker, encoded)

    def test_router_rate_limit_error_direct_construction_sanitizes_record(self):
        exc = RouterRateLimitError(
            provider="openrouter", retry_after=5, status=429,
            model="x" * 300,
            provider_name="sk-" + "a" * 24,
            generation_id="g" * 300,
        )
        record = exc.to_record()
        self.assertIsNone(record["provider_name"])
        self.assertEqual(len(record["model"]), 120)
        self.assertEqual(len(record["generation_id"]), 80)
        self.assertNotIn("sk-", json.dumps(record))




class P0UncertainResultRegressionTests(_EnvTestCase):
    """P0: uncertain_result is terminal at the transport, Router and
    classifier layers. Definite HTTP 429 is the sole fallback exception;
    DNS-before-connect is the sole certain network failure."""

    _GEMINI_PAYLOAD = json.dumps({
        "candidates": [{
            "content": {"parts": [{"text": "gemini ok"}]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {
            "promptTokenCount": 5, "completionTokenCount": 2, "totalTokenCount": 7,
        },
    }).encode("utf-8")

    def _generate_with_openrouter_failure(self, failure):
        calls = []

        def opener(request, timeout=None):
            url = request.full_url
            calls.append(url)
            if "generativelanguage" in url:
                return _MockResponse(self._GEMINI_PAYLOAD)
            if callable(failure):
                return failure(request)
            raise failure

        router = _make_router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ), opener=opener)
        return router, calls

    def _assert_only_openrouter_called(self, calls):
        self.assertEqual(len(calls), 1)
        self.assertIn("openrouter", calls[0])
        self.assertFalse(any("generativelanguage" in url for url in calls))

    def test_http429_openrouter_falls_back_to_direct_gemini_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            lambda _req: (_ for _ in ()).throw(_http_error())
        )
        result = router.generate("general", NORMAL_PROMPT)
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(result.model, GEMINI_MODEL)
        self.assertEqual(len(calls), 2)
        self.assertIn("openrouter", calls[0])
        self.assertIn("generativelanguage", calls[1])
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))
        self.assertIsNone(cooldowns.route_retry_at("gemini", GEMINI_MODEL))

    def test_http503_uncertain_never_calls_gemini_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            lambda _req: (_ for _ in ()).throw(
                _http_error(status=503, body=b'{"error":"temporary"}')
            )
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertTrue(caught.exception.uncertain_result)
        self.assertTrue(is_uncertain_router_error(caught.exception))
        self._assert_only_openrouter_called(calls)
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_all_integer_5xx_statuses_are_persisted_as_cooldowns(self):
        with patch("ai_team.router_cooldowns.time.time", return_value=1000):
            for status in range(500, 600):
                model = f"status-{status}"
                retry_at = cooldowns.mark_route_failed("gemini", model, status)
                self.assertEqual(retry_at, 1060)
            stored = json.loads(
                (self.state_home / "ai-team" / "router-cooldowns.json").read_text(encoding="utf-8")
            )
            for status in range(500, 600):
                entry = stored["routes"][f"gemini/status-{status}"]
                self.assertEqual(entry["status"], status)
            self.assertEqual(
                cooldowns.route_retry_at("gemini", "status-501", now=1059), 1060,
            )
            self.assertIsNone(
                cooldowns.route_retry_at("gemini", "status-501", now=1060),
            )
            with self.assertRaises(ValueError):
                cooldowns.mark_route_failed("gemini", "float-status", 501.0)

    def test_http501_cooldown_blocks_next_request_until_expiry(self):
        calls = []
        success_payload = json.dumps({
            "choices": [{
                "message": {"content": "cooldown expired"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode("utf-8")

        def opener(request, timeout=None):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise _http_error(status=501, body=b'{"error":"not implemented"}')
            return _MockResponse(success_payload)

        router = _make_router(_config(
            [("openrouter", OR_FREE)], max_fallbacks=0, retry_attempts=3,
        ), opener=opener)

        with patch("ai_team.router_cooldowns.time.time", return_value=1000):
            with self.assertRaises(ROUTER.ProviderError) as caught:
                router.generate("general", NORMAL_PROMPT)
            self.assertEqual(caught.exception.status, 501)
            self.assertTrue(caught.exception.uncertain_result)
            retry_at = cooldowns.route_retry_at("openrouter", OR_FREE, now=1000)
            self.assertEqual(retry_at, 1060)
            stored = json.loads(
                (self.state_home / "ai-team" / "router-cooldowns.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                stored["routes"][f"openrouter/{OR_FREE}"]["status"], 501,
            )

        with patch("ai_team.router_cooldowns.time.time", return_value=1059):
            with self.assertRaises(ROUTER.RouterRateLimitError):
                router.generate("general", NORMAL_PROMPT)
        self.assertEqual(len(calls), 1)

        with patch("ai_team.router_cooldowns.time.time", return_value=1060):
            result = router.generate("general", NORMAL_PROMPT)
        self.assertEqual(result.text, "cooldown expired")
        self.assertEqual(len(calls), 2)

    def _assert_transient_http_status_terminal(self, status):
        router, calls = self._generate_with_openrouter_failure(
            lambda _req: (_ for _ in ()).throw(
                _http_error(status=status, body=b'{"error":"temporary"}')
            )
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.status, status)
        self.assertTrue(caught.exception.transient)
        self.assertTrue(caught.exception.uncertain_result)
        self.assertTrue(is_uncertain_router_error(caught.exception))
        classified = classify_router_error(caught.exception)
        self.assertIsInstance(classified, RouterTransientError)
        self.assertTrue(classified.uncertain_result)
        self.assertTrue(classified.to_record()["uncertain_result"])
        # retry_attempts=3 in the helper config: exactly one transmitted
        # POST, no same-route retry and no Gemini fallback.
        self._assert_only_openrouter_called(calls)
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_http409_after_send_is_terminal_uncertain(self):
        self._assert_transient_http_status_terminal(409)

    def test_http425_after_send_is_terminal_uncertain(self):
        self._assert_transient_http_status_terminal(425)

    def test_uncertain_http429_never_falls_back(self):
        router = _make_router(_config(
            [("openrouter", OR_FREE), ("gemini", GEMINI_MODEL)],
            max_fallbacks=2, retry_attempts=3,
        ))
        calls = []

        def fake_call(provider, model, *args, **kwargs):
            calls.append((provider, model))
            raise ROUTER.ProviderError(
                "OpenRouter", "rate limited outcome unknown", True, 429, 60,
                "rate_limited", uncertain_result=True,
            )

        with patch.object(router, "_call", side_effect=fake_call):
            with self.assertRaises(ROUTER.ProviderError) as caught:
                router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.status, 429)
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(calls, [("openrouter", OR_FREE)])

    def test_ssl_tls_failure_after_send_never_falls_back_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            urllib.error.URLError(ssl.SSLError("TLS handshake failed"))
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.category, "network_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self._assert_only_openrouter_called(calls)

    def test_broken_pipe_after_send_never_falls_back_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            urllib.error.URLError(BrokenPipeError("Broken pipe"))
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.category, "network_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self._assert_only_openrouter_called(calls)

    def test_disconnect_after_send_never_falls_back_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            http.client.RemoteDisconnected("Remote end closed connection")
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.category, "network_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self._assert_only_openrouter_called(calls)

    def test_timeout_after_send_never_retries_or_falls_back_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(TimeoutError("timed out"))
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.category, "timeout_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self._assert_only_openrouter_called(calls)

    def test_connection_reset_after_send_never_retries_or_falls_back_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            urllib.error.URLError(ConnectionResetError("Connection reset by peer"))
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.category, "network_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self._assert_only_openrouter_called(calls)
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_malformed_response_after_send_never_retries_or_falls_back_via_transport(self):
        router, calls = self._generate_with_openrouter_failure(
            lambda _req: _MockResponse(b"{not-json")
        )
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router.generate("general", NORMAL_PROMPT)
        self.assertEqual(caught.exception.category, "invalid_response")
        self.assertTrue(caught.exception.uncertain_result)
        self._assert_only_openrouter_called(calls)

    def test_dns_failure_before_connect_is_certain_and_may_fallback(self):
        router, calls = self._generate_with_openrouter_failure(
            urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        )
        result = router.generate("general", NORMAL_PROMPT)
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(len(calls), 2)
        self.assertIn("openrouter", calls[0])
        self.assertIn("generativelanguage", calls[1])
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_uncertain_503_cooldown_survives_corrupt_persistent_file(self):
        self._cooldown_file("{corrupt json")
        router, calls = self._generate_with_openrouter_failure(
            lambda _req: (_ for _ in ()).throw(
                _http_error(status=503, body=b'{"error":"temporary"}')
            )
        )
        with self.assertRaises(ROUTER.ProviderError):
            router.generate("general", NORMAL_PROMPT)
        self._assert_only_openrouter_called(calls)
        # The process-local fallback bucket preserves the cooldown even
        # though the persistent cooldown file is corrupt.
        self.assertIsNotNone(cooldowns.route_retry_at("openrouter", OR_FREE))

    def test_adapter_connection_reset_after_send_is_uncertain(self):
        adapter = OpenAICompatibleAdapter()

        def opener(_request, timeout=None):
            raise urllib.error.URLError(ConnectionResetError("Connection reset by peer"))

        with self.assertRaises(AdapterError) as caught:
            adapter._request(opener, "https://provider.invalid/x", "POST", {}, {}, 5, sent=True)
        self.assertEqual(caught.exception.category, "network_uncertain")
        self.assertTrue(caught.exception.uncertain_result)

    def test_adapter_dns_before_connect_is_certain(self):
        adapter = OpenAICompatibleAdapter()

        def opener(_request, timeout=None):
            raise urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))

        with self.assertRaises(AdapterError) as caught:
            adapter._request(opener, "https://provider.invalid/x", "POST", {}, {}, 5, sent=True)
        self.assertEqual(caught.exception.category, "network")
        self.assertFalse(caught.exception.uncertain_result)

    def test_classifier_preserves_uncertainty_and_definite_429(self):
        uncertain_503 = ROUTER.ProviderError(
            "OpenRouter", "temporarily unavailable", True, 503, None,
            "provider_unavailable", uncertain_result=True,
        )
        classified = classify_router_error(uncertain_503)
        self.assertIsInstance(classified, RouterTransientError)
        self.assertTrue(classified.uncertain_result)
        self.assertTrue(is_uncertain_router_error(classified))
        self.assertTrue(classified.to_record()["uncertain_result"])

        definite_429 = ROUTER.ProviderError(
            "OpenRouter", "rate limited", True, 429, 60, "rate_limited",
        )
        classified_429 = classify_router_error(definite_429)
        self.assertIsInstance(classified_429, RouterRateLimitError)
        self.assertFalse(classified_429.uncertain_result)

        uncertain_429 = ROUTER.ProviderError(
            "OpenRouter", "rate limited outcome unknown", True, 429, 60,
            "rate_limited", uncertain_result=True,
        )
        classified_uncertain_429 = classify_router_error(uncertain_429)
        self.assertIsInstance(classified_uncertain_429, RouterTransientError)
        self.assertNotIsInstance(classified_uncertain_429, RouterRateLimitError)
        self.assertTrue(classified_uncertain_429.uncertain_result)

    def test_classifier_marks_409_and_425_uncertain(self):
        for status in (409, 425):
            with self.subTest(status=status):
                exc = ROUTER.ProviderError(
                    "OpenRouter", "transient HTTP", True, status, None,
                    "provider_transient",
                )
                self.assertTrue(is_uncertain_router_error(exc))
                classified = classify_router_error(exc)
                self.assertIsInstance(classified, RouterTransientError)
                self.assertEqual(classified.status, status)
                self.assertTrue(classified.uncertain_result)
                self.assertTrue(classified.to_record()["uncertain_result"])


if __name__ == "__main__":
    unittest.main()
