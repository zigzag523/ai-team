from __future__ import annotations

import copy
import io
import json
import logging
import math
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import llm_router
from ai_team import router_cooldowns
from ai_team.provider_platform import (
    CallableSecretResolver,
    ProviderAdapter,
    ProviderPlatformError,
    ProviderRegistry,
    ProviderRequest,
    ProviderResponse,
)


_SECRET = "sk-RegressionOnlySecretValue0123456789"
_COMPLETION = {
    "id": "regression-response",
    "choices": [{
        "message": {"role": "assistant", "content": "mock completion"},
        "finish_reason": "stop",
    }],
    "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
}


class _MockResponse:
    def __init__(self, body: bytes):
        self.body = body
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False

    def read(self, limit: int = -1) -> bytes:
        return self.body if limit is None or limit < 0 else self.body[:limit]

    def close(self) -> None:
        self.closed = True


class _LocalFreeServer:
    """A real loopback-only HTTP endpoint; tests never contact an external API."""

    def __init__(self):
        owner = self
        self.requests: list[dict[str, Any]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except (UnicodeDecodeError, json.JSONDecodeError):
                    body = None
                owner.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": body,
                    "raw_body": raw,
                })
                encoded = json.dumps(_COMPLETION).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)




class _DispatchGuardAdapter(ProviderAdapter):
    """Synthetic adapter that requires a final guard immediately before opener."""

    protocol = "dispatch-guard"
    supported_request_capabilities = frozenset({"chat"})
    supports_dispatch_guard = True

    def __init__(self, events, before_guard=None):
        self.events = events
        self.before_guard = before_guard
        self.guard_invocations = 0

    def complete(
        self, provider, api_key, request, opener, model, *, dispatch_guard=None,
    ):
        self.events.append("adapter_enter")
        if self.before_guard is not None:
            self.before_guard()
        if not callable(dispatch_guard):
            raise ProviderPlatformError("Paid adapter requires a dispatch guard.")
        self.guard_invocations += 1
        allowed = dispatch_guard()
        if allowed is False:
            raise ProviderPlatformError("Dispatch guard denied the request.")
        self.events.append("adapter_dispatch")
        http_request = urllib.request.Request(
            f"{provider['base_url']}/chat/completions",
            data=b"{}",
            headers={"Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        with opener(http_request, timeout=request.timeout_seconds) as response:
            response.read()
        self.events.append("adapter_return")
        return ProviderResponse("guarded synthetic completion")

    def list_models(self, provider, api_key, opener, timeout):
        return []

    def health_check(self, provider, api_key, opener, timeout):
        return True


class _LegacyPaidAdapter(ProviderAdapter):
    """Adapter deliberately lacking the paid-dispatch guard interface."""

    protocol = "legacy-no-dispatch-guard"
    supported_request_capabilities = frozenset({"chat"})

    def __init__(self):
        self.complete_calls = []

    def complete(self, provider, api_key, request, opener, model):
        self.complete_calls.append(model.model_id)
        return ProviderResponse("unsafe adapter must never run")

    def list_models(self, provider, api_key, opener, timeout):
        return []

class _FalseHealthAdapter(ProviderAdapter):
    protocol = "false-health"
    supported_request_capabilities = frozenset({"chat"})

    def complete(self, provider, api_key, request, opener, model):
        raise AssertionError("health-only adapter must not complete requests")

    def list_models(self, provider, api_key, opener, timeout):
        return []

    def health_check(self, provider, api_key, opener, timeout):
        return False


class ReleaseSecurityRegressionTests(unittest.TestCase):
    """Independent adversarial tests for Router/Provider Platform boundaries."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_home = self.root / "config"
        self.state_home = self.root / "state"
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
        })
        env.start()
        self.addCleanup(env.stop)

        self.catalog_path = self.config_home / "ai-team" / "providers.json"
        self.router_config_path = self.config_home / "ai-team" / "router.json"
        self.policy_path = self.config_home / "ai-team" / "ai-team-policy.json"
        self.usage_path = self.state_home / "ai-team" / "router-usage.json"

    @staticmethod
    def _key_name(provider_id: str) -> str:
        return provider_id.upper().replace("-", "_") + "_API_KEY"

    def _registry(self, providers=(), *, opener=None, resolver=None, adapters=None):
        keys = {
            self._key_name(provider_id): _SECRET
            for provider_id, _billing, _allow_paid, _base_url in providers
        }
        kwargs = {
            "catalog_path": self.catalog_path,
            "opener": opener,
            "load_entry_points": False,
        }
        if resolver is not None:
            kwargs["secret_resolver"] = resolver
        else:
            kwargs["keys"] = keys
        if adapters is not None:
            kwargs["adapters"] = adapters
        registry = ProviderRegistry(**kwargs)
        for provider_id, billing, allow_paid, base_url in providers:
            self._add_provider(
                registry, provider_id, base_url=base_url,
                billing_type=billing, allow_paid=allow_paid,
            )
        return registry

    def _add_provider(
        self, registry: ProviderRegistry, provider_id: str, *,
        base_url: str = "https://provider.example/v1",
        billing_type: str = "free", allow_paid: bool = False,
        model_id: str = "model-a", display_name: str | None = None,
        capabilities=("chat", "reasoning"),
        input_price: float | None = None, output_price: float | None = None,
    ):
        registry.add_provider(
            provider_id, provider_id.title(),
            protocol="openai-compatible",
            base_url=base_url,
            api_key_env=self._key_name(provider_id),
            billing_type=billing_type,
            allow_paid=allow_paid,
        )
        pricing = {}
        if input_price is not None or output_price is not None:
            pricing = {
                "input_price_per_million": input_price,
                "output_price_per_million": output_price,
                "pricing_source": "https://provider.example/pricing",
            }
        return registry.add_model(
            provider_id, model_id,
            display_name=display_name or f"{provider_id} model",
            capabilities=capabilities,
            context_window=8192,
            max_output_tokens=1024,
            **pricing,
        )

    def _config(self, routes, *, paid_roles=(), max_fallbacks=1, output_tokens=64):
        config = llm_router.default_config()
        config["roles"]["planner"] = [
            {"provider": provider, "model": model}
            for provider, model in routes
        ]
        config["paid_roles"] = list(paid_roles)
        config["limits"].update({
            "max_output_tokens": output_tokens,
            "timeout_seconds": 2,
            "retry_attempts": 2,
            "max_fallbacks": max_fallbacks,
            "daily_request_limit": 0,
            "daily_token_limit": 0,
            "daily_budget_usd": 0.0,
        })
        llm_router.save_config(config, self.router_config_path)
        return config

    def _router(self, config, registry, opener=None):
        return llm_router.ModelRouter(
            config=config,
            keys={},
            opener=opener,
            ledger=llm_router.BudgetLedger(self.usage_path),
            provider_registry=registry,
        )

    def _request(self):
        return ProviderRequest(
            model="model-a",
            prompt="synthetic test prompt",
            max_output_tokens=64,
            timeout_seconds=2,
            required_capabilities=frozenset({"chat"}),
        )

    def _write_legacy_policy(self, routes):
        self.policy_path.parent.mkdir(parents=True, exist_ok=True)
        self.policy_path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {
                "planner": [
                    {"provider": provider, "model": model}
                    for provider, model in routes
                ],
            },
        }), encoding="utf-8")

    def _legacy_router(self, provider, model, body):
        calls = []

        def opener(request, timeout):
            calls.append(request)
            return _MockResponse(body)

        config = self._config([(provider, model)], max_fallbacks=0)
        router = llm_router.ModelRouter(
            config=config,
            keys={
                "GEMINI_API_KEY": _SECRET,
                "OPENROUTER_API_KEY": _SECRET,
            },
            opener=opener,
            ledger=llm_router.BudgetLedger(self.usage_path),
            provider_registry=ProviderRegistry(
                catalog_path=self.catalog_path,
                keys={},
                opener=opener,
                load_entry_points=False,
            ),
        )
        return router, calls

    def _paid_router(self, suffix: str, opener):
        paid_id = f"paid-{suffix}"
        free_id = f"free-{suffix}"
        registry = self._registry((
            (paid_id, "paid", True, f"https://{paid_id}.example/v1"),
            (free_id, "free", False, f"https://{free_id}.example/v1"),
        ), opener=opener)
        config = self._config(
            [(paid_id, "model-a"), (free_id, "model-a")],
            paid_roles=("planner",), max_fallbacks=1,
        )
        return self._router(config, registry, opener), paid_id, free_id

    # Legacy route policy: direct ModelRouter callers must use the exact
    # owner-approved provider/model pair, not merely a familiar provider ID.

    def test_direct_unapproved_gemini_model_is_rejected_without_http(self):
        router, calls = self._legacy_router(
            "gemini", "gemini-2.0-pro",
            b'{"candidates":[{"content":{"parts":[{"text":"should not run"}]}}]}',
        )
        error = None
        try:
            router.generate("planner", "safe local test prompt")
        except Exception as exc:
            error = exc
        self.assertEqual(calls, [])
        self.assertIsInstance(error, RuntimeError)

    def test_direct_unapproved_openrouter_model_is_rejected_without_http(self):
        router, calls = self._legacy_router(
            "openrouter", "openai/gpt-4o",
            json.dumps(_COMPLETION).encode("utf-8"),
        )
        error = None
        try:
            router.generate("planner", "safe local test prompt")
        except Exception as exc:
            error = exc
        self.assertEqual(calls, [])
        self.assertIsInstance(error, RuntimeError)

    def test_approved_free_legacy_gemini_route_still_works(self):
        model = "gemini-3.5-flash-lite"
        self._write_legacy_policy([("gemini", model)])
        body = json.dumps({
            "candidates": [{
                "content": {"parts": [{"text": "approved Gemini response"}]},
                "finishReason": "STOP",
            }],
            "usageMetadata": {
                "promptTokenCount": 2,
                "candidatesTokenCount": 3,
                "totalTokenCount": 5,
            },
        }).encode("utf-8")
        router, calls = self._legacy_router("gemini", model, body)
        result = router.generate("planner", "safe local test prompt")
        self.assertEqual(result.text, "approved Gemini response")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].get_method(), "POST")
        self.assertNotIn(_SECRET, calls[0].data.decode("utf-8"))

    def test_approved_free_legacy_openrouter_route_still_works(self):
        model = "openrouter/free"
        self._write_legacy_policy([("openrouter", model)])
        router, calls = self._legacy_router(
            "openrouter", model, json.dumps(_COMPLETION).encode("utf-8"),
        )
        result = router.generate("planner", "safe local test prompt")
        self.assertEqual(result.text, "mock completion")
        self.assertEqual(result.provider, "openrouter")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].get_method(), "POST")
        self.assertNotIn(_SECRET, calls[0].data.decode("utf-8"))

    # Paid request uncertainty: a transmitted POST with an unknown outcome
    # must stop immediately, with exactly one request and no fallback.

    def test_paid_transient_http_except_429_never_retry_or_fallback(self):
        for status in (408, 409, 425, 500, 502, 503, 504):
            with self.subTest(status=status):
                calls = []

                def opener(request, timeout):
                    calls.append(request.full_url)
                    raise urllib.error.HTTPError(
                        request.full_url, status, "mock server failure", {},
                        io.BytesIO(b'{"error":{"message":"mock failure"}}'),
                    )

                router, paid_id, free_id = self._paid_router(f"http{status}", opener)
                caught = None
                with patch("llm_router.time.sleep", lambda _seconds: None):
                    try:
                        router.generate(
                            "planner", "synthetic paid-route test", allow_paid=True,
                        )
                    except Exception as exc:
                        caught = exc
                self.assertEqual(len(calls), 1)
                self.assertIn(paid_id, calls[0])
                self.assertNotIn(free_id, " ".join(calls))
                self.assertIsInstance(caught, llm_router.ProviderError)
                self.assertTrue(caught.uncertain_result)
                self.assertNotIn(_SECRET, str(caught))

    def test_paid_post_timeout_never_retry_or_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            raise TimeoutError("synthetic timeout")

        router, paid_id, free_id = self._paid_router("timeout", opener)
        caught = None
        with patch("llm_router.time.sleep", lambda _seconds: None):
            try:
                router.generate("planner", "synthetic paid-route test", allow_paid=True)
            except Exception as exc:
                caught = exc
        self.assertEqual(len(calls), 1)
        self.assertIn(paid_id, calls[0])
        self.assertNotIn(free_id, " ".join(calls))
        self.assertIsInstance(caught, llm_router.ProviderError)
        self.assertTrue(caught.uncertain_result)
        self.assertNotIn(_SECRET, str(caught))

    def test_paid_post_malformed_json_never_retry_or_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            return _MockResponse(b'{"incomplete":')

        router, paid_id, free_id = self._paid_router("malformed", opener)
        caught = None
        with patch("llm_router.time.sleep", lambda _seconds: None):
            try:
                router.generate("planner", "synthetic paid-route test", allow_paid=True)
            except Exception as exc:
                caught = exc
        self.assertEqual(len(calls), 1)
        self.assertIn(paid_id, calls[0])
        self.assertNotIn(free_id, " ".join(calls))
        self.assertIsInstance(caught, llm_router.ProviderError)
        self.assertTrue(caught.uncertain_result)

    def test_paid_post_invalid_completion_never_retry_or_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            return _MockResponse(b'{"choices":[{"message":{"content":42}}]}')

        router, paid_id, free_id = self._paid_router("invalid-completion", opener)
        caught = None
        with patch("llm_router.time.sleep", lambda _seconds: None):
            try:
                router.generate("planner", "synthetic paid-route test", allow_paid=True)
            except Exception as exc:
                caught = exc
        self.assertEqual(len(calls), 1)
        self.assertIn(paid_id, calls[0])
        self.assertNotIn(free_id, " ".join(calls))
        self.assertIsInstance(caught, llm_router.ProviderError)
        self.assertTrue(caught.uncertain_result)

    def test_paid_post_oversized_response_never_retry_or_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            return _MockResponse(b"x" * (8 * 1024 * 1024 + 1))

        router, paid_id, free_id = self._paid_router("oversized", opener)
        caught = None
        with patch("llm_router.time.sleep", lambda _seconds: None):
            try:
                router.generate("planner", "synthetic paid-route test", allow_paid=True)
            except Exception as exc:
                caught = exc
        self.assertEqual(len(calls), 1)
        self.assertIn(paid_id, calls[0])
        self.assertNotIn(free_id, " ".join(calls))
        self.assertIsInstance(caught, llm_router.ProviderError)
        self.assertTrue(caught.uncertain_result)

    # Billing authorization boundary: both the Router and Registry must
    # re-check the current owner approval before any adapter/network dispatch.

    def test_unknown_billing_provider_is_not_called_directly(self):
        calls = []
        registry = self._registry((
            ("unknown-billing", "unknown", False, "https://unknown.example/v1"),
        ), opener=lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        ))
        error = None
        try:
            registry.complete("unknown-billing", self._request())
        except Exception as exc:
            error = exc
        self.assertEqual(calls, [])
        self.assertIsInstance(error, ProviderPlatformError)

    def test_paid_provider_approval_revoked_during_secret_resolution_is_rejected(self):
        holder = {}
        revoked = []

        def resolve(_name):
            if not revoked:
                holder["registry"].update_provider("paid-approval", allow_paid=False)
                revoked.append(True)
            return _SECRET

        calls = []
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            opener=lambda request, timeout: calls.append(request) or _MockResponse(
                json.dumps(_COMPLETION).encode("utf-8")
            ),
            load_entry_points=False,
        )
        self._add_provider(
            registry, "paid-approval", billing_type="paid", allow_paid=True,
        )
        holder["registry"] = registry
        error = None
        try:
            registry.complete("paid-approval", self._request(), allow_paid=True)
        except Exception as exc:
            error = exc
        self.assertEqual(calls, [])
        self.assertEqual(len(revoked), 1)
        self.assertIsInstance(error, ProviderPlatformError)

    def test_role_paid_permission_revoked_before_dispatch_is_rejected(self):
        calls = []
        opener = lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        )
        registry = self._registry((
            ("paid-role", "paid", True, "https://paid-role.example/v1"),
        ), opener=opener)
        config = self._config(
            [("paid-role", "model-a")], paid_roles=("planner",), max_fallbacks=0,
        )
        router = self._router(config, registry, opener)
        authorized = copy.deepcopy(config)
        revoked = copy.deepcopy(config)
        revoked["paid_roles"] = []
        reads = []

        def current_config():
            reads.append(True)
            return authorized if len(reads) == 1 else revoked

        router._current_config = current_config
        error = None
        try:
            router.generate("planner", "synthetic role revocation", allow_paid=True)
        except Exception as exc:
            error = exc
        self.assertEqual(calls, [])
        self.assertGreaterEqual(len(reads), 2)
        self.assertIsInstance(error, llm_router.ProviderError)

    def test_role_paid_permission_revoked_during_secret_resolution_is_rejected(self):
        calls = []
        resolutions = []

        def resolve(_name):
            resolutions.append(True)
            # The first resolution is Router's pre-dispatch key availability
            # check. Revoke the role after Router's final permission read,
            # during Registry's own credential resolution and before HTTP.
            if len(resolutions) == 2:
                current = llm_router.load_config(self.router_config_path)
                current["paid_roles"] = []
                llm_router.save_config(current, self.router_config_path)
            return _SECRET

        opener = lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        )
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            opener=opener,
            load_entry_points=False,
        )
        self._add_provider(
            registry, "paid-role-race", billing_type="paid", allow_paid=True,
        )
        config = self._config(
            [("paid-role-race", "model-a")],
            paid_roles=("planner",), max_fallbacks=0,
        )
        router = self._router(config, registry, opener)

        error = None
        try:
            router.generate(
                "planner", "synthetic role revocation during key resolution",
                allow_paid=True,
            )
        except Exception as exc:
            error = exc
        self.assertEqual(len(resolutions), 2)
        self.assertEqual(calls, [])
        self.assertIsInstance(error, llm_router.ProviderError)

    def test_direct_registry_paid_completion_defaults_to_deny(self):
        calls = []
        registry = self._registry((
            ("paid-direct", "paid", True, "https://paid-direct.example/v1"),
        ), opener=lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        ))
        error = None
        try:
            registry.complete("paid-direct", self._request())
        except Exception as exc:
            error = exc
        self.assertEqual(calls, [])
        self.assertIsInstance(error, ProviderPlatformError)



    def test_paid_registry_requires_allow_paid_true_even_with_authorizer(self):
        calls = []
        registry = self._registry((
            ("paid-flag", "paid", True, "https://paid-flag.example/v1"),
        ), opener=lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        ))
        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-flag", self._request(),
                allow_paid=False, authorize_paid=lambda: True,
            )
        self.assertEqual(calls, [])

    def test_paid_registry_requires_authorize_paid_callback(self):
        calls = []
        registry = self._registry((
            ("paid-no-callback", "paid", True, "https://paid-no-callback.example/v1"),
        ), opener=lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        ))
        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-no-callback", self._request(), allow_paid=True,
            )
        self.assertEqual(calls, [])

    def test_paid_authorize_callback_runs_after_secret_resolution(self):
        events = []
        secret_seen = False

        def resolve(_name):
            nonlocal secret_seen
            events.append("secret_resolution")
            secret_seen = True
            return _SECRET

        adapter = _DispatchGuardAdapter(events)
        opener_calls = []

        def opener(request, timeout):
            events.append("http_opener")
            opener_calls.append(request)
            return _MockResponse(b"{}")

        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            adapters={adapter.protocol: adapter},
            opener=opener,
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-trace", "Paid Trace",
            protocol=adapter.protocol,
            base_url="https://paid-trace.example/v1",
            api_key_env="PAID_TRACE_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model("paid-trace", "model-a", display_name="Paid Trace Model")

        original_provider = registry.provider

        def tracked_provider(provider_id):
            value = original_provider(provider_id)
            if secret_seen:
                events.append("final_provider_validation")
            return value

        registry.provider = tracked_provider

        def authorize_paid():
            events.append("final_role_validation")
            return True

        events.append("router_authorization")
        result = registry.complete(
            "paid-trace", self._request(),
            allow_paid=True, authorize_paid=authorize_paid,
        )
        self.assertEqual(result.text, "guarded synthetic completion")
        self.assertTrue(opener_calls)
        router_auth = events.index("router_authorization")
        last_secret = max(i for i, event in enumerate(events) if event == "secret_resolution")
        last_role_validation = max(
            i for i, event in enumerate(events) if event == "final_role_validation"
        )
        provider_validation_after_role = next(
            (i for i, event in enumerate(events)
             if event == "final_provider_validation" and i > last_role_validation),
            None,
        )
        adapter_dispatch = events.index("adapter_dispatch")
        http_opener = events.index("http_opener")
        self.assertLess(router_auth, last_secret)
        self.assertLess(last_secret, last_role_validation)
        self.assertIsNotNone(provider_validation_after_role, events)
        self.assertLess(last_role_validation, provider_validation_after_role)
        self.assertLess(provider_validation_after_role, adapter_dispatch)
        self.assertLess(adapter_dispatch, http_opener)
        self.assertGreaterEqual(adapter.guard_invocations, 1)

    def test_paid_authorize_callback_exception_fails_closed(self):
        events = []
        opener_calls = []

        secret_seen = False

        def resolve(_name):
            nonlocal secret_seen
            events.append("secret_resolution")
            secret_seen = True
            return _SECRET

        adapter = _DispatchGuardAdapter(events)
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            adapters={adapter.protocol: adapter},
            opener=lambda request, timeout: opener_calls.append(request) or _MockResponse(b"{}"),
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-callback-error", "Paid Callback Error",
            protocol=adapter.protocol,
            base_url="https://paid-callback-error.example/v1",
            api_key_env="PAID_CALLBACK_ERROR_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-callback-error", "model-a", display_name="Paid Callback Error Model",
        )

        def broken_authorizer():
            events.append("final_role_validation")
            if secret_seen:
                raise RuntimeError("synthetic authorization backend failure after key resolution")
            return True

        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-callback-error", self._request(),
                allow_paid=True, authorize_paid=broken_authorizer,
            )
        self.assertIn("secret_resolution", events)
        self.assertIn("final_role_validation", events)
        self.assertGreater(
            max(i for i, event in enumerate(events) if event == "final_role_validation"),
            max(i for i, event in enumerate(events) if event == "secret_resolution"),
        )
        self.assertNotIn("adapter_dispatch", events)
        self.assertEqual(opener_calls, [])

    def test_unknown_billing_stays_denied_with_positive_paid_authorizer(self):
        calls = []
        registry = self._registry((
            ("unknown-authorized", "unknown", False, "https://unknown-authorized.example/v1"),
        ), opener=lambda request, timeout: calls.append(request) or _MockResponse(
            json.dumps(_COMPLETION).encode("utf-8")
        ))
        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "unknown-authorized", self._request(),
                allow_paid=True, authorize_paid=lambda: True,
            )
        self.assertEqual(calls, [])

    def test_role_revocation_inside_adapter_dispatch_guard_blocks_http_opener(self):
        events = []
        opener_calls = []
        self.policy_path.parent.mkdir(parents=True, exist_ok=True)
        self.router_config_path.parent.mkdir(parents=True, exist_ok=True)
        config = self._config(
            [("paid-role-guard", "model-a")],
            paid_roles=("planner",), max_fallbacks=0,
        )

        def revoke_role():
            current = llm_router.load_config(self.router_config_path)
            current["paid_roles"] = []
            llm_router.save_config(current, self.router_config_path)

        adapter = _DispatchGuardAdapter(events, before_guard=revoke_role)
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(
                lambda _name: events.append("secret_resolution") or _SECRET
            ),
            adapters={adapter.protocol: adapter},
            opener=lambda request, timeout: (
                events.append("http_opener"),
                opener_calls.append(request),
                _MockResponse(b"{}"),
            )[-1],
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-role-guard", "Paid Role Guard",
            protocol=adapter.protocol,
            base_url="https://paid-role-guard.example/v1",
            api_key_env="PAID_ROLE_GUARD_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model("paid-role-guard", "model-a", display_name="Paid Role Guard Model")

        def authorize_paid():
            events.append("final_role_validation")
            current = llm_router.load_config(self.router_config_path)
            return "planner" in current.get("paid_roles", [])

        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-role-guard", self._request(),
                allow_paid=True, authorize_paid=authorize_paid,
            )
        self.assertEqual(adapter.guard_invocations, 1)
        self.assertIn("adapter_enter", events)
        self.assertNotIn("adapter_dispatch", events)
        self.assertEqual(opener_calls, [])
        self.assertNotIn("http_opener", events)

    def test_provider_approval_revocation_inside_dispatch_guard_blocks_http_opener(self):
        events = []
        opener_calls = []
        adapter = _DispatchGuardAdapter(events)

        def revoke_provider():
            registry.update_provider("paid-provider-guard", allow_paid=False)

        adapter.before_guard = revoke_provider
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(
                lambda _name: events.append("secret_resolution") or _SECRET
            ),
            adapters={adapter.protocol: adapter},
            opener=lambda request, timeout: (
                events.append("http_opener"),
                opener_calls.append(request),
                _MockResponse(b"{}"),
            )[-1],
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-provider-guard", "Paid Provider Guard",
            protocol=adapter.protocol,
            base_url="https://paid-provider-guard.example/v1",
            api_key_env="PAID_PROVIDER_GUARD_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-provider-guard", "model-a", display_name="Paid Provider Guard Model",
        )

        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-provider-guard", self._request(),
                allow_paid=True, authorize_paid=lambda: True,
            )
        self.assertEqual(adapter.guard_invocations, 1)
        self.assertIn("adapter_enter", events)
        self.assertNotIn("adapter_dispatch", events)
        self.assertEqual(opener_calls, [])
        self.assertNotIn("http_opener", events)



    def test_final_role_callback_provider_revocation_blocks_http_opener(self):
        events = []
        opener_calls = []
        secret_seen = False
        authorizer_calls = 0
        adapter = _DispatchGuardAdapter(events)

        def resolve(_name):
            nonlocal secret_seen
            secret_seen = True
            events.append("secret_resolution")
            return _SECRET

        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            adapters={adapter.protocol: adapter},
            opener=lambda request, timeout: (
                events.append("http_opener"),
                opener_calls.append(request),
                _MockResponse(b"{}"),
            )[-1],
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-final-provider-revoke", "Paid Final Provider Revoke",
            protocol=adapter.protocol,
            base_url="https://paid-final-provider-revoke.example/v1",
            api_key_env="PAID_FINAL_PROVIDER_REVOKE_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-final-provider-revoke", "model-a",
            display_name="Paid Final Provider Revoke Model",
        )

        def authorize_paid():
            nonlocal authorizer_calls
            authorizer_calls += 1
            events.append("final_role_validation")
            if secret_seen:
                # Simulate a concurrent provider-policy revocation after the
                # callback starts its final role check but before HTTP dispatch.
                registry.update_provider(
                    "paid-final-provider-revoke", allow_paid=False,
                )
            return True

        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-final-provider-revoke", self._request(),
                allow_paid=True, authorize_paid=authorize_paid,
            )
        self.assertGreaterEqual(authorizer_calls, 1)
        self.assertIn("secret_resolution", events)
        self.assertEqual(adapter.guard_invocations, 1)
        self.assertIn("adapter_enter", events)
        self.assertNotIn("adapter_dispatch", events)
        self.assertEqual(opener_calls, [])
        self.assertNotIn("http_opener", events)



    def test_builtin_openai_adapter_revalidates_provider_after_final_role_callback(self):
        events = []
        opener_calls = []
        secret_seen = False
        callback_calls = 0

        def resolve(_name):
            nonlocal secret_seen
            secret_seen = True
            events.append("secret_resolution")
            return _SECRET

        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            opener=lambda request, timeout: (
                events.append("http_opener"),
                opener_calls.append(request),
                _MockResponse(json.dumps(_COMPLETION).encode("utf-8")),
            )[-1],
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-openai-race", "Paid OpenAI Race",
            protocol="openai-compatible",
            base_url="https://paid-openai-race.example/v1",
            api_key_env="PAID_OPENAI_RACE_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-openai-race", "model-a", display_name="Paid OpenAI Race Model",
        )

        original_provider = registry.provider

        def tracked_provider(provider_id):
            value = original_provider(provider_id)
            if secret_seen:
                events.append("final_provider_validation")
            return value

        registry.provider = tracked_provider
        events.append("router_authorization")

        def authorize_paid():
            nonlocal callback_calls
            callback_calls += 1
            if secret_seen:
                events.append("final_role_validation")
                # Revoke provider permission at the last role-validation hook.
                registry.update_provider("paid-openai-race", allow_paid=False)
            else:
                events.append("pre_secret_role_validation")
            return True

        error = None
        try:
            registry.complete(
                "paid-openai-race", self._request(),
                allow_paid=True, authorize_paid=authorize_paid,
            )
        except Exception as exc:
            error = exc

        self.assertGreaterEqual(callback_calls, 2)
        self.assertIn("secret_resolution", events)
        self.assertIn("final_role_validation", events)
        self.assertGreater(
            events.index("final_role_validation"),
            events.index("secret_resolution"),
        )
        self.assertIsInstance(error, ProviderPlatformError)
        self.assertEqual(opener_calls, [])
        self.assertNotIn("http_opener", events)

    def test_paid_adapter_without_dispatch_guard_is_rejected_before_adapter_call(self):
        adapter = _LegacyPaidAdapter()
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(lambda _name: _SECRET),
            adapters={adapter.protocol: adapter},
            opener=lambda *_args, **_kwargs: self.fail("paid adapter must not open HTTP"),
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-legacy-adapter", "Paid Legacy Adapter",
            protocol=adapter.protocol,
            base_url="https://paid-legacy-adapter.example/v1",
            api_key_env="PAID_LEGACY_ADAPTER_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-legacy-adapter", "model-a", display_name="Paid Legacy Adapter Model",
        )
        with self.assertRaises(ProviderPlatformError):
            registry.complete(
                "paid-legacy-adapter", self._request(),
                allow_paid=True, authorize_paid=lambda: True,
            )
        self.assertEqual(adapter.complete_calls, [])

    def test_router_event_order_revalidates_role_after_final_secret_resolution(self):
        events = []
        opener_calls = []
        secret_resolutions = 0
        adapter = _DispatchGuardAdapter(events)

        def resolve(_name):
            nonlocal secret_resolutions
            secret_resolutions += 1
            events.append("secret_resolution")
            return _SECRET

        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(resolve),
            adapters={adapter.protocol: adapter},
            opener=lambda request, timeout: (
                events.append("http_opener"),
                opener_calls.append(request),
                _MockResponse(b"{}"),
            )[-1],
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-router-trace", "Paid Router Trace",
            protocol=adapter.protocol,
            base_url="https://paid-router-trace.example/v1",
            api_key_env="PAID_ROUTER_TRACE_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-router-trace", "model-a", display_name="Paid Router Trace Model",
        )
        config = self._config(
            [("paid-router-trace", "model-a")],
            paid_roles=("planner",), max_fallbacks=0,
        )
        router = self._router(config, registry)
        original_current_config = router._current_config
        role_reads_after_secret = 0

        def tracked_current_config():
            nonlocal role_reads_after_secret
            value = original_current_config()
            if "secret_resolution" in events:
                role_reads_after_secret += 1
                events.append("final_role_validation")
            else:
                events.append("router_authorization")
            return value

        router._current_config = tracked_current_config
        original_provider = registry.provider

        def tracked_provider(provider_id):
            value = original_provider(provider_id)
            if secret_resolutions:
                events.append("final_provider_validation")
            return value

        registry.provider = tracked_provider
        result = router.generate(
            "planner", "synthetic paid router trace",
            allow_paid=True,
        )
        self.assertEqual(result.text, "guarded synthetic completion")
        self.assertGreaterEqual(secret_resolutions, 1)
        self.assertGreaterEqual(role_reads_after_secret, 1)
        last_secret = max(i for i, event in enumerate(events) if event == "secret_resolution")
        role_after_secret = next(
            (i for i, event in enumerate(events) if event == "final_role_validation" and i > last_secret),
            None,
        )
        provider_after_role = next(
            (i for i, event in enumerate(events) if event == "final_provider_validation"
             and role_after_secret is not None and i > role_after_secret),
            None,
        )
        adapter_dispatch = events.index("adapter_dispatch")
        http_opener = events.index("http_opener")
        self.assertIsNotNone(role_after_secret, events)
        self.assertIsNotNone(provider_after_role, events)
        self.assertLess(events.index("router_authorization"), last_secret)
        self.assertLess(role_after_secret, provider_after_role)
        self.assertLess(provider_after_role, adapter_dispatch)
        self.assertLess(adapter_dispatch, http_opener)
        self.assertEqual(len(opener_calls), 1)

    def test_free_registry_route_remains_functional_with_explicit_deny(self):
        server = _LocalFreeServer()
        self.addCleanup(server.close)
        registry = self._registry((
            ("free-local", "free", False, server.base_url),
        ))
        config = self._config(
            [("free-local", "model-a")], max_fallbacks=0, output_tokens=64,
        )
        router = self._router(config, registry)
        result = router.generate("planner", "safe prompt")
        self.assertEqual(result.text, "mock completion")
        self.assertEqual(len(server.requests), 1)
        request = server.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(
            set(request["body"]),
            {"model", "messages", "max_tokens", "stream"},
        )
        self.assertEqual(request["body"]["model"], "model-a")
        self.assertEqual(
            request["body"]["messages"],
            [{"role": "user", "content": "safe prompt"}],
        )
        self.assertEqual(request["body"]["max_tokens"], 64)
        self.assertIs(request["body"]["stream"], False)
        self.assertEqual(request["authorization"], f"Bearer {_SECRET}")
        self.assertNotIn(_SECRET, request["raw_body"].decode("utf-8"))
        self.assertNotIn("api_key", request["body"])
        self.assertNotIn("secret", request["body"])

    # Financial controls: JSON's non-standard NaN/Infinity constants must
    # be rejected at every money boundary, not silently ignored by comparisons.

    def test_daily_budget_rejects_nan_and_both_infinities(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=repr(value)):
                self.router_config_path.parent.mkdir(parents=True, exist_ok=True)
                self.router_config_path.write_text(json.dumps({
                    "schema_version": 1,
                    "roles": {},
                    "limits": {"daily_budget_usd": value},
                }, allow_nan=True), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    llm_router.load_config(self.router_config_path)

    def test_input_and_output_nan_prices_are_rejected(self):
        registry = self._registry((
            ("price-check", "free", False, "https://price.example/v1"),
        ))
        for field in ("input_price_per_million", "output_price_per_million"):
            with self.subTest(field=field):
                with self.assertRaises(ProviderPlatformError):
                    registry.add_model(
                        "price-check", f"nan-{field}",
                        display_name="Synthetic model",
                        **{
                            field: math.nan,
                            "pricing_source": "https://provider.example/pricing",
                        },
                    )

    def test_nan_reservation_cost_estimate_is_rejected(self):
        ledger = llm_router.BudgetLedger(self.usage_path)
        with self.assertRaises(ValueError):
            ledger.reserve(
                10, llm_router.default_config()["limits"],
                provider="free-unit", model="model-a",
                cost_estimate_usd=math.nan, daily_budget_usd=1.0,
                catalog_provider=True,
            )

    def test_actual_settlement_cost_must_be_finite(self):
        ledger = llm_router.BudgetLedger(self.usage_path)
        reservation = ledger.reserve(
            10, llm_router.default_config()["limits"],
            provider="paid-unit", model="model-a",
            cost_estimate_usd=0.01, daily_budget_usd=1.0,
            catalog_provider=True,
        )
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=repr(value)):
                with self.assertRaises(ValueError):
                    ledger.settle(
                        reservation, 5, "success", actual_cost_usd=value,
                    )

    def test_nonfinite_json_financial_configuration_fails_closed(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=repr(value)):
                path = self.root / f"router-{repr(value)}.json"
                path.write_text(json.dumps({
                    "schema_version": 1,
                    "roles": {},
                    "limits": {"daily_budget_usd": value},
                }, allow_nan=True), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    llm_router.load_config(path)

    # RPM/TPM is a rolling 60-second window and must span UTC date boundaries.

    def _frozen_router_clock(self, moment):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return moment.replace(tzinfo=None)
                return moment.astimezone(tz)
        return patch.object(llm_router, "datetime", FrozenDateTime)

    def test_requests_immediately_before_utc_midnight_remain_counted(self):
        ledger = llm_router.BudgetLedger(self.usage_path)
        before_midnight = datetime(2026, 12, 18, 23, 59, 50, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 12, 19, 0, 0, 10, tzinfo=timezone.utc)
        with self._frozen_router_clock(before_midnight):
            reservation = ledger.reserve(
                5, llm_router.default_config()["limits"],
                provider="custom-unit", model="model-a", catalog_provider=True,
            )
            ledger.settle(reservation, 5, "success")
        with self._frozen_router_clock(after_midnight):
            with self.assertRaises(llm_router.ProviderRateLimitExceeded):
                ledger.reserve(
                    1, llm_router.default_config()["limits"],
                    provider="custom-unit", model="model-a",
                    catalog_provider=True, requests_per_minute=1,
                )

    def test_tokens_used_before_utc_midnight_remain_counted(self):
        ledger = llm_router.BudgetLedger(self.usage_path)
        before_midnight = datetime(2026, 12, 18, 23, 59, 50, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 12, 19, 0, 0, 10, tzinfo=timezone.utc)
        with self._frozen_router_clock(before_midnight):
            reservation = ledger.reserve(
                10, llm_router.default_config()["limits"],
                provider="custom-unit", model="model-a", catalog_provider=True,
            )
            ledger.settle(reservation, 9, "success")
        with self._frozen_router_clock(after_midnight):
            with self.assertRaises(llm_router.ProviderRateLimitExceeded):
                ledger.reserve(
                    5, llm_router.default_config()["limits"],
                    provider="custom-unit", model="model-a",
                    catalog_provider=True, tokens_per_minute=13,
                )

    def test_released_reservations_do_not_count_as_completed_usage(self):
        ledger = llm_router.BudgetLedger(self.usage_path)
        current = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
        with self._frozen_router_clock(current):
            reservation = ledger.reserve(
                10, llm_router.default_config()["limits"],
                provider="custom-unit", model="model-a", catalog_provider=True,
            )
            ledger.release(reservation, "not_sent")
            next_reservation = ledger.reserve(
                5, llm_router.default_config()["limits"],
                provider="custom-unit", model="model-a",
                catalog_provider=True, requests_per_minute=1,
                tokens_per_minute=10,
            )
            self.assertTrue(next_reservation)

    # Provider metadata is untrusted catalogue input and must fail closed.

    def test_legacy_provider_ids_are_reserved(self):
        for provider_id in ("gemini", "openrouter"):
            with self.subTest(provider=provider_id):
                registry = ProviderRegistry(
                    catalog_path=self.root / f"{provider_id}.json",
                    keys={}, load_entry_points=False,
                )
                with self.assertRaises(ProviderPlatformError):
                    registry.add_provider(
                        provider_id, "Legacy collision",
                        base_url="https://provider.example/v1",
                        api_key_env="LEGACY_API_KEY",
                        billing_type="free",
                    )

    def test_secret_like_model_id_is_rejected(self):
        registry = self._registry((
            ("model-secret", "free", False, "https://model-secret.example/v1"),
        ))
        with self.assertRaises(ProviderPlatformError):
            registry.add_model(
                "model-secret", "sk-0123456789abcdef0123456789abcdef",
                display_name="Synthetic model",
            )

    def test_secret_like_model_display_name_is_rejected(self):
        registry = self._registry((
            ("display-secret", "free", False, "https://display-secret.example/v1"),
        ))
        with self.assertRaises(ProviderPlatformError):
            registry.add_model(
                "display-secret", "safe-model-id",
                display_name="sk-0123456789abcdef0123456789abcdef",
            )

    def test_unknown_catalogue_root_fields_fail_safely(self):
        registry = self._registry((
            ("root-extra", "free", False, "https://root-extra.example/v1"),
        ))
        data = json.loads(self.catalog_path.read_text(encoding="utf-8"))
        data["unexpected_secret_field"] = _SECRET
        self.catalog_path.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(self.catalog_path, 0o600)
        with self.assertRaises(ProviderPlatformError) as caught:
            registry.providers()
        self.assertNotIn(_SECRET, str(caught.exception))

    def test_failed_health_check_records_unavailable(self):
        adapter = _FalseHealthAdapter()
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            keys={"HEALTH_UNIT_API_KEY": _SECRET},
            adapters={"false-health": adapter},
            load_entry_points=False,
        )
        registry.add_provider(
            "health-unit", "Health Unit",
            protocol="false-health",
            base_url="https://health.example/v1",
            api_key_env="HEALTH_UNIT_API_KEY",
            billing_type="free",
        )
        registry.add_model("health-unit", "health-model", display_name="Health Model")
        self.assertFalse(registry.health_check("health-unit"))
        self.assertEqual(
            registry.provider("health-unit").get("connection_state"),
            "unavailable",
        )

    # Transient network errors create bounded route cooldowns; authentication
    # failures remain permanent configuration/auth errors, not transient state.

    def _assert_network_cooldown(self, suffix, failure):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            raise failure(request) if callable(failure) else failure

        provider_id = f"network-{suffix}"
        registry = self._registry((
            (provider_id, "free", False, f"https://{provider_id}.example/v1"),
        ), opener=opener)
        config = self._config([(provider_id, "model-a")], max_fallbacks=0)
        router = self._router(config, registry, opener)
        with patch("llm_router.time.sleep", lambda _seconds: None), patch(
            "ai_team.router_cooldowns.time.time", return_value=1000.0,
        ):
            with self.assertRaises(Exception):
                router.generate("planner", "synthetic transient network failure")
            retry_at = router_cooldowns.route_retry_at(provider_id, "model-a", now=1000.0)
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(retry_at)
        self.assertGreater(retry_at, 1000.0)
        self.assertLessEqual(
            retry_at - 1000.0, router_cooldowns.MAX_BACKOFF_SECONDS,
        )

    def test_dns_failure_creates_bounded_cooldown(self):
        self._assert_network_cooldown(
            "dns",
            lambda request: urllib.error.URLError(
                socket.gaierror(-2, "synthetic DNS failure")
            ),
        )

    def test_connection_refusal_creates_bounded_cooldown(self):
        self._assert_network_cooldown(
            "refused",
            lambda request: urllib.error.URLError(
                ConnectionRefusedError("synthetic connection refusal")
            ),
        )

    def test_config_timeout_is_clamped_by_role(self):
        """cap_timeout_seconds был не подключён: set-limit timeout_seconds=3600
        уходил в HTTP-запрос как есть, MAX_TIMEOUT_SECONDS=60 не применялся."""
        seen: list[float] = []

        def opener(request, timeout):
            seen.append(timeout)
            raise urllib.error.URLError(ConnectionRefusedError("synthetic refusal"))

        provider_id = "timeout-clamp-unit"
        registry = self._registry((
            (provider_id, "free", False, f"https://{provider_id}.example/v1"),
        ), opener=opener)
        config = self._config([(provider_id, "model-a")], max_fallbacks=0)
        config["limits"]["timeout_seconds"] = 3600  # как после set-limit
        router = self._router(config, registry, opener)
        with patch("llm_router.time.sleep", lambda _seconds: None), patch(
            "ai_team.router_cooldowns.time.time", return_value=1000.0
        ):
            with self.assertRaises(Exception):
                router.generate("planner", "timeout clamp probe")
        self.assertTrue(seen, "opener должен был получить таймаут запроса")
        self.assertTrue(all(value <= 180 for value in seen), seen)
        self.assertEqual(seen[0], 180)
        from ai_team.router_limits import cap_output_tokens, cap_timeout_seconds
        self.assertEqual(cap_timeout_seconds(3600, role="reviewer"), 60)
        self.assertEqual(cap_timeout_seconds(180, 60, role="planner"), 60)
        self.assertEqual(cap_timeout_seconds(5, 180, role="planner"), 5)
        self.assertEqual(cap_output_tokens("planner", 5000, configured=4000), 4000)
        self.assertEqual(cap_output_tokens("planner", 4000, configured=1200), 1200)

    def test_network_cooldown_expires_without_sleeping(self):
        provider = "expiry-unit"
        model = "model-a"
        with patch("ai_team.router_cooldowns.time.time", return_value=1234.0):
            retry_at = router_cooldowns.mark_route_network_failed(provider, model)
            self.assertEqual(
                router_cooldowns.route_retry_at(provider, model, now=1234.0),
                retry_at,
            )
            self.assertIsNone(
                router_cooldowns.route_retry_at(provider, model, now=retry_at),
            )
        self.assertGreater(retry_at, 1234.0)
        self.assertLessEqual(
            retry_at - 1234.0, router_cooldowns.MAX_BACKOFF_SECONDS,
        )

    def test_authentication_errors_do_not_create_transient_cooldown(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {},
                io.BytesIO(b'{"error":{"message":"invalid credentials"}}'),
            )

        registry = self._registry((
            ("auth-unit", "free", False, "https://auth-unit.example/v1"),
        ), opener=opener)
        config = self._config([("auth-unit", "model-a")], max_fallbacks=0)
        router = self._router(config, registry, opener)
        with self.assertRaises(Exception):
            router.generate("planner", "synthetic authentication failure")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(
            router_cooldowns.route_retry_at("auth-unit", "model-a"),
        )

    def test_secret_values_never_escape_provider_diagnostics_or_logs(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        self.addCleanup(root_logger.removeHandler, handler)

        def broken_resolver(_name):
            raise RuntimeError(_SECRET)

        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            secret_resolver=CallableSecretResolver(broken_resolver),
            opener=lambda *_args, **_kwargs: self.fail("network must not be called"),
            load_entry_points=False,
        )
        self._add_provider(registry, "diagnostic-unit")
        with self.assertRaises(ProviderPlatformError) as caught:
            registry.complete("diagnostic-unit", self._request())
        self.assertNotIn(_SECRET, str(caught.exception))
        self.assertNotIn(_SECRET, stream.getvalue())


if __name__ == "__main__":
    unittest.main()
