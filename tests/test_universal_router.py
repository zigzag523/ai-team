from __future__ import annotations

import inspect
import io
import json
import os
import tempfile
import urllib.error
import urllib.request
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import llm_router
from ai_team.provider_platform import (
    AdapterError,
    ProviderAdapter,
    MappingSecretResolver,
    ProviderPlatformError,
    ProviderRegistry,
)
from ai_team.router_errors import RouterAuthError


class MockResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self.body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False

    def read(self, _limit=-1):
        if getattr(self, "closed", False):
            return b""
        return self.body

    def close(self):
        # urllib.error.HTTPError closes its fp; model that ownership contract
        # rather than leaving a temporary response object open.
        self.closed = True
        self.body = b""


class _SyntheticModel:
    def __init__(self, input_price=None, output_price=None):
        self.capabilities = frozenset({"chat", "reasoning", "structured_output"})
        self.context_window = 8192
        self.max_output_tokens = 1024
        self.requests_per_minute = None
        self.tokens_per_minute = None
        self.input_price_per_million = input_price
        self.output_price_per_million = output_price

    def cost_usd(self, input_tokens, output_tokens):
        if (
            self.input_price_per_million is None
            or self.output_price_per_million is None
            or input_tokens is None or output_tokens is None
        ):
            return None
        return (
            input_tokens * self.input_price_per_million
            + output_tokens * self.output_price_per_million
        ) / 1_000_000


class _DispatchGuardRegistry:
    """Synthetic Registry whose dispatch guard runs after secret resolution."""

    def __init__(self, providers, *, input_price=None, output_price=None):
        self.providers = {
            name: {
                "id": name, "enabled": True,
                "billing_type": values.get("billing_type", "free"),
                "allow_paid": values.get("allow_paid", False),
            }
            for name, values in providers.items()
        }
        self.spec = _SyntheticModel(input_price, output_price)
        self.resolutions = []
        self.complete_calls = []
        self.post_attempts = []
        self.on_secret_resolution = None
        self.after_guard = None
        self.usage = (1000, 500, 1500)

    @property
    def provider_ids(self):
        return set(self.providers)

    def provider(self, provider_id):
        return dict(self.providers[provider_id])

    def model(self, provider_id, model_id):
        if model_id != "model-a":
            raise ProviderPlatformError("unknown synthetic model")
        return self.spec

    def supports_request_capabilities(self, provider_id, required):
        return set(required).issubset(self.spec.capabilities)

    def _api_key(self, provider):
        self.resolutions.append(provider["id"])
        if self.on_secret_resolution is not None:
            self.on_secret_resolution(provider["id"], len(self.resolutions))
        return "synthetic-secret"

    def dispatch_guard(self, provider_id, *, allow_paid, authorize_paid):
        current = self.provider(provider_id)
        billing = current.get("billing_type")
        if billing == "free":
            if allow_paid is not False:
                raise ProviderPlatformError("free dispatch must explicitly deny paid access")
            return True
        if billing != "paid" or current.get("allow_paid") is not True:
            raise ProviderPlatformError("current provider approval is absent")
        if type(allow_paid) is not bool or allow_paid is not True:
            raise ProviderPlatformError("per-call paid consent is absent")
        if not callable(authorize_paid) or authorize_paid() is not True:
            raise ProviderPlatformError("current role permission is absent")
        return True

    def complete(self, provider_id, request, *, allow_paid=False, authorize_paid=None):
        self.complete_calls.append({
            "provider_id": provider_id,
            "allow_paid": allow_paid,
            "authorize_paid": authorize_paid,
        })
        provider = self.provider(provider_id)
        self._api_key(provider)
        # Final synthetic HTTP boundary: guard executes after secret resolution.
        self.dispatch_guard(
            provider_id, allow_paid=allow_paid, authorize_paid=authorize_paid,
        )
        self.post_attempts.append(provider_id)
        if self.after_guard is not None:
            return self.after_guard(provider_id, request)
        input_tokens, output_tokens, total_tokens = self.usage
        return SimpleNamespace(
            text="synthetic guarded completion",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        )


class UniversalRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.catalog = self.root / "config" / "ai-team" / "providers.json"
        self.usage_path = self.root / "state" / "router-usage.json"

    def _provider(
        self,
        registry: ProviderRegistry,
        provider_id: str,
        base_url: str,
        *,
        billing_type: str = "free",
        allow_paid: bool = False,
        key_name: str | None = None,
        capabilities: tuple[str, ...] = ("chat", "reasoning", "structured_output"),
        input_price: float | None = None,
        output_price: float | None = None,
    ) -> None:
        env_name = key_name or f"{provider_id.upper().replace('-', '_')}_API_KEY"
        registry.add_provider(
            provider_id, provider_id.title(),
            protocol="openai-compatible",
            base_url=base_url,
            api_key_env=env_name,
            billing_type=billing_type,
            allow_paid=allow_paid,
        )
        model_kwargs = {}
        if input_price is not None or output_price is not None:
            model_kwargs = {
                "input_price_per_million": input_price,
                "output_price_per_million": output_price,
                "pricing_source": "https://provider.example/pricing",
            }
        registry.add_model(
            provider_id, "model-a",
            display_name=f"{provider_id} model A",
            capabilities=capabilities,
            context_window=8192,
            max_output_tokens=1024,
            **model_kwargs,
        )

    def _config(self, *routes: tuple[str, str], max_fallbacks: int = 2):
        config = llm_router.default_config()
        config["roles"]["planner"] = [
            {"provider": provider, "model": model} for provider, model in routes
        ]
        config["limits"].update({
            "max_output_tokens": 128,
            "timeout_seconds": 2,
            "retry_attempts": 2,
            "max_fallbacks": max_fallbacks,
            "daily_request_limit": 0,
            "daily_token_limit": 0,
            "daily_budget_usd": 0.0,
        })
        return config

    def _write_policy(self, role: str, routes: list[tuple[str, str]]) -> None:
        path = self.root / "config" / "ai-team" / "ai-team-policy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {
                role: [{"provider": provider, "model": model} for provider, model in routes]
            },
        }), encoding="utf-8")

    @staticmethod
    def _enable_paid_dispatch(registry, seen) -> None:
        original = registry.complete

        def complete(provider_id, request, *, allow_paid=False, authorize_paid=None):
            seen.append((allow_paid, authorize_paid))
            # Forward every authorization argument. Never call the original
            # method through a legacy signature that silently drops consent.
            return original(
                provider_id, request,
                allow_paid=allow_paid,
                authorize_paid=authorize_paid,
            )

        registry.complete = complete

    def test_router_uses_custom_provider_for_planner_and_logs_scope(self):
        requests = []

        def opener(request, timeout):
            requests.append((request.full_url, request.get_header("Authorization")))
            return MockResponse(
                b'{"id":"r1","choices":[{"message":{"content":"plan from custom api"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "private-custom-key"}),
            opener=opener,
            load_entry_points=False,
        )
        self._provider(registry, "custom-api", "https://mock.example/v1", key_name="CUSTOM_API_KEY")
        router = llm_router.ModelRouter(
            config=self._config(("custom-api", "model-a")),
            keys={},
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate(
            "planner", "Review the payment module",
            required_capabilities={"chat", "reasoning"},
            project_id="project-42", task_id="task-abc",
        )
        self.assertEqual(result.provider, "custom-api")
        self.assertEqual(result.text, "plan from custom api")
        self.assertEqual(requests[0][1], "Bearer private-custom-key")
        event = llm_router.BudgetLedger(self.usage_path).summary()["events"][0]
        self.assertEqual(event["provider"], "custom-api")
        self.assertEqual(event["role"], "planner")
        self.assertEqual(event["project_id"], "project-42")
        self.assertEqual(event["task_id"], "task-abc")
        self.assertEqual(event["status"], "success")

    def test_router_rejects_model_without_required_capability_before_http(self):
        calls = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "private"}),
            opener=lambda *args, **kwargs: calls.append(args) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(
            registry, "custom-api", "https://mock.example/v1",
            key_name="CUSTOM_API_KEY", capabilities=("chat",),
        )
        router = llm_router.ModelRouter(
            config=self._config(("custom-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Explain the architecture", required_capabilities={"chat", "reasoning"})
        self.assertEqual(calls, [])

    def test_unapproved_gemini_legacy_model_is_rejected_before_http(self):
        calls = []
        config = self._config(("gemini", "gemini-2.0-pro"))
        router = llm_router.ModelRouter(
            config=config,
            keys={"GEMINI_API_KEY": "mock-key"},
            opener=lambda *args, **kwargs: calls.append(args) or MockResponse(b"{}"),
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Do not call an unapproved Gemini model")
        self.assertEqual(calls, [])

    def test_unapproved_openrouter_legacy_model_is_rejected_before_http(self):
        calls = []
        config = self._config(("openrouter", "vendor/paid-model"))
        router = llm_router.ModelRouter(
            config=config,
            keys={"OPENROUTER_API_KEY": "mock-key"},
            opener=lambda *args, **kwargs: calls.append(args) or MockResponse(b"{}"),
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Do not call an unapproved OpenRouter model")
        self.assertEqual(calls, [])

    def test_exactly_approved_legacy_free_models_still_work(self):
        cases = (
            ("gemini", "gemini-3.5-flash-lite", "GEMINI_API_KEY",
             b'{"candidates":[{"content":{"parts":[{"text":"gemini approved"}]}}]}'),
            ("openrouter", "openrouter/free", "OPENROUTER_API_KEY",
             b'{"choices":[{"message":{"content":"openrouter approved"},"finish_reason":"stop"}]}'),
        )
        for provider, model, key_name, payload in cases:
            with self.subTest(provider=provider):
                self._write_policy("planner", [(provider, model)])
                calls = []
                router = llm_router.ModelRouter(
                    config=self._config((provider, model)),
                    keys={key_name: "mock-key"},
                    opener=lambda *args, **kwargs: calls.append(args) or MockResponse(payload),
                    ledger=llm_router.BudgetLedger(self.usage_path),
                )
                result = router.generate("planner", "Use an explicitly approved free model")
                self.assertIn("approved", result.text)
                self.assertEqual(len(calls), 1)

    def test_unknown_dynamic_provider_is_skipped_for_approved_free_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            return MockResponse(
                b'{"choices":[{"message":{"content":"free fallback"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":2,"total_tokens":4}}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"UNKNOWN_API_KEY": "u", "FREE_API_KEY": "f"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(registry, "unknown-api", "https://unknown.example/v1",
                       key_name="UNKNOWN_API_KEY", billing_type="unknown")
        self._provider(registry, "free-api", "https://free.example/v1",
                       key_name="FREE_API_KEY", billing_type="free")
        router = llm_router.ModelRouter(
            config=self._config(("unknown-api", "model-a"), ("free-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate("planner", "Use an explicitly configured free fallback")
        self.assertEqual(result.provider, "free-api")
        self.assertEqual(result.text, "free fallback")
        self.assertEqual(len(calls), 1)
        self.assertIn("free.example", calls[0])

    def test_unknown_dynamic_provider_alone_is_never_called(self):
        calls = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"UNKNOWN_API_KEY": "u"}),
            opener=lambda request, timeout: calls.append(request.full_url) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(registry, "unknown-api", "https://unknown.example/v1",
                       key_name="UNKNOWN_API_KEY", billing_type="unknown")
        router = llm_router.ModelRouter(
            config=self._config(("unknown-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Unknown billing cannot be used automatically")
        self.assertEqual(calls, [])

    def test_free_dispatch_passes_explicit_false_to_paid_aware_registry(self):
        config = self._config(("free-api", "model-a"), max_fallbacks=0)
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "free-api": {"billing_type": "free", "allow_paid": False},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate("planner", "Free route remains available")
        self.assertEqual(result.provider, "free-api")
        self.assertIs(registry.complete_calls[0]["allow_paid"], False)
        self.assertTrue(callable(registry.complete_calls[0]["authorize_paid"]))
        self.assertEqual(registry.post_attempts, ["free-api"])

    def test_temporary_http_error_cools_down_route_and_uses_configured_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if "first.example" in request.full_url:
                # Definite HTTP 429 is the certain transient response that
                # may cool this route down and use the configured fallback.
                # (A transmitted 503 is uncertain and terminal; see the P0
                # regression tests in test_openrouter_gemini_reliability.py.)
                raise urllib.error.HTTPError(
                    request.full_url, 429, "Too Many Requests", {}, io.BytesIO(b'{"error":"temporary"}')
                )
            return MockResponse(
                b'{"choices":[{"message":{"content":"temporary fallback"},"finish_reason":"stop"}]}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"FIRST_API_KEY": "1", "SECOND_API_KEY": "2"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(registry, "first-api", "https://first.example/v1", key_name="FIRST_API_KEY")
        self._provider(registry, "second-api", "https://second.example/v1", key_name="SECOND_API_KEY")
        config = self._config(("first-api", "model-a"), ("second-api", "model-a"))
        config["limits"]["retry_attempts"] = 0
        router = llm_router.ModelRouter(
            config=config,
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate("planner", "Try an explicitly configured transient fallback")
        self.assertEqual(result.provider, "second-api")
        self.assertEqual(result.text, "temporary fallback")
        self.assertEqual(len(calls), 2)
        state = __import__("ai_team.router_cooldowns", fromlist=["cooldown_status"]).cooldown_status()
        self.assertIn("first-api/model-a", state)

    def test_network_error_establishes_bounded_route_cooldown_and_uses_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if "network.example" in request.full_url:
                raise urllib.error.URLError("temporary DNS failure")
            return MockResponse(
                b'{"choices":[{"message":{"content":"network fallback"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"NETWORK_API_KEY": "n", "FALLBACK_API_KEY": "f"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(registry, "network-api", "https://network.example/v1",
                       key_name="NETWORK_API_KEY", billing_type="free")
        self._provider(registry, "fallback-api", "https://fallback.example/v1",
                       key_name="FALLBACK_API_KEY", billing_type="free")
        router = llm_router.ModelRouter(
            config=self._config(
                ("network-api", "model-a"), ("fallback-api", "model-a"),
                max_fallbacks=1,
            ),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate("planner", "A temporary network failure must cool down this route")
        self.assertEqual(result.provider, "fallback-api")
        self.assertEqual(result.text, "network fallback")
        self.assertEqual(len(calls), 2)
        from ai_team.router_cooldowns import route_retry_at, cooldown_status
        retry_at = route_retry_at("network-api", "model-a")
        self.assertIsNotNone(retry_at)
        self.assertGreater(retry_at, __import__("time").time())
        self.assertLessEqual(retry_at - __import__("time").time(), 24 * 60 * 60)
        self.assertIn("network error", cooldown_status())

    def test_free_provider_rate_limit_falls_back_to_another_registered_provider(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if "first.example" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "Too Many Requests",
                    {"Retry-After": "2"}, MockResponse(b'{"error":{"message":"rate limit exceeded"}}'),
                )
            return MockResponse(
                b'{"choices":[{"message":{"content":"served by fallback"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({
                "FIRST_API_KEY": "first-key", "SECOND_API_KEY": "second-key",
            }),
            opener=opener, load_entry_points=False,
        )
        self._provider(registry, "first-api", "https://first.example/v1", key_name="FIRST_API_KEY")
        self._provider(registry, "second-api", "https://second.example/v1", key_name="SECOND_API_KEY")
        router = llm_router.ModelRouter(
            config=self._config(("first-api", "model-a"), ("second-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate("planner", "Write an implementation plan")
        self.assertEqual(result.provider, "second-api")
        self.assertEqual(result.text, "served by fallback")
        self.assertEqual(len(calls), 2)
        cooldown_text = __import__("ai_team.router_cooldowns", fromlist=["cooldown_status"]).cooldown_status()
        self.assertIn("first-api/model-a", cooldown_text)

    def test_auth_failure_stops_entire_request_without_retry_or_fallback(self):
        from ai_team.router_errors import RouterAuthError

        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if "first.example" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url, 401, "Unauthorized", {}, MockResponse(b'{"error":{"message":"invalid api key"}}')
                )
            return MockResponse(
                b'{"choices":[{"message":{"content":"must not be requested"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"FIRST_API_KEY": "bad-key", "SECOND_API_KEY": "valid-key"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(registry, "first-api", "https://first.example/v1", key_name="FIRST_API_KEY")
        self._provider(registry, "second-api", "https://second.example/v1", key_name="SECOND_API_KEY")
        # Both another model on the rejected provider and another provider are
        # configured, but a credential failure must terminate the whole request.
        registry.add_model("first-api", "model-b", capabilities=("chat", "reasoning"))
        router = llm_router.ModelRouter(
            config=self._config(
                ("first-api", "model-a"), ("first-api", "model-b"), ("second-api", "model-a"),
            ),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RouterAuthError) as caught:
            router.generate("planner", "Plan the API integration")
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(len(calls), 1)
        self.assertIn("first.example", calls[0])

    def test_paid_provider_requires_per_call_consent_and_accounts_cost(self):
        config = self._config(("paid-api", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-api": {"billing_type": "paid", "allow_paid": True},
        }, input_price=1.0, output_price=2.0)
        ledger = llm_router.BudgetLedger(self.usage_path)
        router = llm_router.ModelRouter(config=config, provider_registry=registry, ledger=ledger)

        with self.assertRaises(RuntimeError):
            router.generate("planner", "Paid routes need explicit per-call consent")
        self.assertEqual(registry.post_attempts, [])

        result = router.generate(
            "planner", "Owner explicitly approved this paid request", allow_paid=True,
        )
        self.assertEqual(result.provider, "paid-api")
        event = ledger.summary()["events"][-1]
        self.assertEqual(event["status"], "success")
        self.assertEqual(event["cost_usd"], 0.002)
        self.assertAlmostEqual(ledger.summary()["used_cost_usd"], 0.002)
        self.assertIs(registry.complete_calls[0]["allow_paid"], True)
        self.assertTrue(callable(registry.complete_calls[0]["authorize_paid"]))

    def test_paid_timeout_with_uncertain_result_is_never_retried_or_fallback(self):
        config = self._config(
            ("paid-api", "model-a"), ("free-api", "model-a"), max_fallbacks=1,
        )
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-api": {"billing_type": "paid", "allow_paid": True},
            "free-api": {"billing_type": "free", "allow_paid": False},
        })
        registry.after_guard = lambda *_args: (_ for _ in ()).throw(
            AdapterError(
                "synthetic timeout after paid POST",
                category="timeout_uncertain", status=503,
                transient=True, uncertain_result=True,
            )
        )
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError) as caught:
            router.generate(
                "planner", "Do not duplicate this paid request", allow_paid=True,
            )
        self.assertEqual(caught.exception.category, "timeout_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(registry.post_attempts, ["paid-api"])
        self.assertEqual([item["provider_id"] for item in registry.complete_calls], ["paid-api"])

    def test_paid_connection_reset_after_send_is_never_retried_or_fallback(self):
        config = self._config(
            ("paid-api", "model-a"), ("free-api", "model-a"), max_fallbacks=1,
        )
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-api": {"billing_type": "paid", "allow_paid": True},
            "free-api": {"billing_type": "free", "allow_paid": False},
        })
        registry.after_guard = lambda *_args: (_ for _ in ()).throw(
            AdapterError(
                "synthetic connection reset after paid POST",
                category="network_uncertain", status=503,
                transient=True, uncertain_result=True,
            )
        )
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError) as caught:
            router.generate(
                "planner", "Do not duplicate this paid request", allow_paid=True,
            )
        self.assertEqual(caught.exception.category, "network_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(registry.post_attempts, ["paid-api"])
        self.assertEqual([item["provider_id"] for item in registry.complete_calls], ["paid-api"])

    def test_paid_role_requires_explicit_role_level_approval(self):
        config = self._config(("paid-role-api", "model-a"), max_fallbacks=0)
        registry = _DispatchGuardRegistry({
            "paid-role-api": {"billing_type": "paid", "allow_paid": True},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate(
                "planner", "Owner has not enabled paid access for Planner",
                allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        result = router.generate(
            "planner", "Owner enabled paid access specifically for Planner",
            allow_paid=True,
        )
        self.assertEqual(result.provider, "paid-role-api")
        self.assertEqual(registry.post_attempts, ["paid-role-api"])


    def test_paid_dispatch_test_adapter_forwards_both_authorization_arguments(self):
        config = self._config(("paid-adapter", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-adapter": {"billing_type": "paid", "allow_paid": True},
        })
        seen = []
        self._enable_paid_dispatch(registry, seen)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router._call(
            "paid-adapter", "model-a", "synthetic prompt", "", 64, 2,
            role="planner", allow_paid=True,
        )
        self.assertEqual(result[0], "synthetic guarded completion")
        self.assertEqual(len(seen), 1)
        self.assertIs(seen[0][0], True)
        self.assertTrue(callable(seen[0][1]))
        self.assertIs(registry.complete_calls[0]["authorize_paid"], seen[0][1])

    def test_role_paid_permission_revoked_during_secret_resolution_is_rejected(self):
        config = self._config(("paid-race", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-race": {"billing_type": "paid", "allow_paid": True},
        })

        def revoke_during_registry_secret_resolution(_provider_id, count):
            if count == 2:
                current = llm_router.load_config(llm_router.config_path())
                current["paid_roles"] = []
                llm_router.save_config(current, llm_router.config_path())

        registry.on_secret_resolution = revoke_during_registry_secret_resolution
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "synthetic role revocation during secret resolution",
                allow_paid=True,
            )
        self.assertEqual(registry.resolutions, ["paid-race", "paid-race"])
        self.assertEqual(registry.post_attempts, [])

    def test_role_paid_permission_revoked_before_dispatch_is_rejected(self):
        config = self._config(("paid-before", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-before": {"billing_type": "paid", "allow_paid": True},
        })
        real_ledger = llm_router.BudgetLedger(self.usage_path)

        class RevokingLedger:
            def reserve(self, *args, **kwargs):
                ticket = real_ledger.reserve(*args, **kwargs)
                current = llm_router.load_config(llm_router.config_path())
                current["paid_roles"] = []
                llm_router.save_config(current, llm_router.config_path())
                return ticket

            def settle(self, *args, **kwargs):
                return real_ledger.settle(*args, **kwargs)

        router = llm_router.ModelRouter(
            config=config, provider_registry=registry, ledger=RevokingLedger(),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "synthetic role revocation before dispatch",
                allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

    def test_damaged_router_config_immediately_before_dispatch_denies_paid(self):
        config = self._config(("paid-damaged", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-damaged": {"billing_type": "paid", "allow_paid": True},
        })

        def damage_during_secret_resolution(_provider_id, count):
            if count == 1:
                llm_router.config_path().write_text("{ invalid", encoding="utf-8")

        registry.on_secret_resolution = damage_during_secret_resolution
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router._call(
                "paid-damaged", "model-a", "synthetic prompt", "", 64, 2,
                role="planner", allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

    def test_paid_authorization_callback_false_denies_dispatch(self):
        config = self._config(("paid-false", "model-a"), max_fallbacks=0)
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-false": {"billing_type": "paid", "allow_paid": True},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router._call(
                "paid-false", "model-a", "synthetic prompt", "", 64, 2,
                role="planner", allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

    def test_paid_authorization_callback_read_exception_denies_dispatch(self):
        config = self._config(("paid-callback-error", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-callback-error": {"billing_type": "paid", "allow_paid": True},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )

        with patch.object(
            llm_router, "load_config",
            side_effect=OSError("synthetic config read failure"),
        ):
            with self.assertRaises(llm_router.ProviderError):
                router._call(
                    "paid-callback-error", "model-a", "synthetic prompt", "", 64, 2,
                    role="planner", allow_paid=True,
                )
        self.assertEqual(registry.post_attempts, [])

    def test_old_registry_without_authorize_paid_interface_blocks_paid(self):
        # PR #26-era semantics: a Registry whose complete() lacks the
        # authorize_paid interface must fail closed for paid routes. The
        # current ProviderRegistry HAS the interface (has_final_callback
        # branch in test_real_provider_registry_*), so simulate the old
        # registry with a kwargs-only complete() wrapper instead.
        config = self._config(("old-paid", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())

        class OldStyleRegistry(_DispatchGuardRegistry):
            def complete(self, provider_id, request, **kwargs):
                raise AssertionError("old-style Registry must not dispatch paid")

        registry = OldStyleRegistry({
            "old-paid": {"billing_type": "paid", "allow_paid": True},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "old registry must fail closed", allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])
        self.assertEqual(registry.complete_calls, [])


    def test_registry_with_kwargs_only_signature_is_not_paid_aware(self):
        config = self._config(("paid-kwargs", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())

        class KwargsOnlyRegistry(_DispatchGuardRegistry):
            def complete(self, provider_id, request, **kwargs):
                raise AssertionError("kwargs-only Registry must not be dispatched as paid-aware")

        registry = KwargsOnlyRegistry({
            "paid-kwargs": {"billing_type": "paid", "allow_paid": True},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "kwargs-only is not the agreed dispatch interface",
                allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])
        self.assertEqual(registry.complete_calls, [])

    def test_new_dispatch_guard_registry_accepts_currently_authorized_paid(self):
        config = self._config(("paid-new", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-new": {"billing_type": "paid", "allow_paid": True},
        })
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate(
            "planner", "new registry final guard accepts current role",
            allow_paid=True,
        )
        self.assertEqual(result.provider, "paid-new")
        self.assertEqual(registry.post_attempts, ["paid-new"])
        self.assertIs(registry.complete_calls[0]["allow_paid"], True)
        self.assertTrue(callable(registry.complete_calls[0]["authorize_paid"]))


    def test_real_provider_registry_paid_completion_uses_final_dispatch_guard(self):
        calls = []
        config = self._config(("real-paid", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"REAL_PAID_API_KEY": "synthetic-secret"}),
            opener=lambda request, timeout: calls.append(request.full_url) or MockResponse(
                b'{"choices":[{"message":{"content":"real registry paid response"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":3,"total_tokens":7}}'
            ),
            load_entry_points=False,
        )
        self._provider(
            registry, "real-paid", "https://real-paid.example/v1",
            billing_type="paid", allow_paid=True, key_name="REAL_PAID_API_KEY",
        )
        has_final_callback = {
            "allow_paid", "authorize_paid",
        }.issubset(inspect.signature(registry.complete).parameters)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )

        if has_final_callback:
            result = router.generate(
                "planner", "mocked paid request through the real Registry",
                allow_paid=True,
            )
            self.assertEqual(result.provider, "real-paid")
            self.assertEqual(result.text, "real registry paid response")
            self.assertEqual(len(calls), 1)
        else:
            # The PR #26 base has the old Registry API. It must deny rather
            # than silently route a paid request through a legacy completion.
            with self.assertRaises(llm_router.ProviderError):
                router.generate(
                    "planner", "old Registry must fail closed", allow_paid=True,
                )
            self.assertEqual(calls, [])

    def test_real_provider_registry_rechecks_role_after_secret_resolution(self):
        calls = []
        resolutions = []
        config_path = llm_router.config_path()
        config = self._config(("real-paid-race", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, config_path)

        resolver = MappingSecretResolver({"REAL_PAID_RACE_KEY": "synthetic-secret"})
        original_resolve = resolver.resolve

        def revoke_during_resolution(secret_name):
            resolutions.append(secret_name)
            if len(resolutions) == 2:
                latest = llm_router.load_config(config_path)
                latest["paid_roles"] = []
                llm_router.save_config(latest, config_path)
            return original_resolve(secret_name)

        resolver.resolve = revoke_during_resolution
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=resolver,
            opener=lambda request, timeout: calls.append(request.full_url) or MockResponse(
                b'{"choices":[{"message":{"content":"must not dispatch"}}]}'
            ),
            load_entry_points=False,
        )
        self._provider(
            registry, "real-paid-race", "https://real-paid-race.example/v1",
            billing_type="paid", allow_paid=True, key_name="REAL_PAID_RACE_KEY",
        )
        has_final_callback = {
            "allow_paid", "authorize_paid",
        }.issubset(inspect.signature(registry.complete).parameters)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )

        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "mocked role revocation during Registry secret resolution",
                allow_paid=True,
            )
        self.assertEqual(calls, [])
        # New GPT-1 ProviderRegistry resolves once during Router's availability
        # check and once inside complete(), then must deny at dispatch_guard.
        # The older base fails closed before entering complete().
        self.assertEqual(len(resolutions), 2 if has_final_callback else 1)

    def test_paid_role_policy_requires_both_provider_and_role_approval(self):
        from ai_team.router_policy import (
            approved_routes_for_role, restrict_router_config, RouterPolicyError,
        )
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_ROLE_API_KEY": "role-secret"}),
            load_entry_points=False,
        )
        self._provider(
            registry, "paid-role-api", "https://paid-role.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_ROLE_API_KEY",
        )
        config = self._config(("paid-role-api", "model-a"))
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner", config)
        config["paid_roles"] = ["planner"]
        routes = approved_routes_for_role("planner", config)
        self.assertEqual(routes, [{"provider": "paid-role-api", "model": "model-a"}])
        restricted = restrict_router_config(config, "planner", routes, allow_paid=True)
        self.assertEqual(restricted["roles"]["planner"], routes)
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(config, "planner", routes, allow_paid=False)

    def test_per_model_requests_per_minute_limit_is_enforced_before_http(self):
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            return MockResponse(
                b'{"choices":[{"message":{"content":"limited model"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}'
            )
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"RPM_API_KEY": "rpm-secret"}),
            opener=opener, load_entry_points=False,
        )
        registry.add_provider(
            "rpm-api", "RPM", base_url="https://rpm.example/v1",
            api_key_env="RPM_API_KEY", billing_type="free",
        )
        registry.add_model(
            "rpm-api", "model-a", capabilities=("chat",),
            requests_per_minute=1, tokens_per_minute=1000,
        )
        router = llm_router.ModelRouter(
            config=self._config(("rpm-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        self.assertEqual(router.generate("planner", "first request").text, "limited model")
        with self.assertRaises(RuntimeError):
            router.generate("planner", "second request inside the same minute")
        self.assertEqual(len(calls), 1)

    def test_per_model_tokens_per_minute_limit_is_enforced_with_usage(self):
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            return MockResponse(
                b'{"choices":[{"message":{"content":"token limited model"},"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}'
            )
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"TPM_API_KEY": "tpm-secret"}),
            opener=opener, load_entry_points=False,
        )
        registry.add_provider(
            "tpm-api", "TPM", base_url="https://tpm.example/v1",
            api_key_env="TPM_API_KEY", billing_type="free",
        )
        registry.add_model(
            "tpm-api", "model-a", capabilities=("chat",),
            requests_per_minute=20, tokens_per_minute=180,
        )
        router = llm_router.ModelRouter(
            config=self._config(("tpm-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        router.generate("planner", "x" * 100)
        with self.assertRaises(RuntimeError):
            router.generate("planner", "y" * 100)
        self.assertEqual(len(calls), 1)

    def test_paid_permission_revoked_before_dispatch_stops_without_request(self):
        config = self._config(("paid-before", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-before": {"billing_type": "paid", "allow_paid": True},
        })
        real_ledger = llm_router.BudgetLedger(self.usage_path)

        class RevokingLedger:
            def reserve(self, *args, **kwargs):
                ticket = real_ledger.reserve(*args, **kwargs)
                latest = llm_router.load_config(llm_router.config_path())
                latest["paid_roles"] = []
                llm_router.save_config(latest, llm_router.config_path())
                return ticket

            def settle(self, *args, **kwargs):
                return real_ledger.settle(*args, **kwargs)

        router = llm_router.ModelRouter(
            config=config, provider_registry=registry, ledger=RevokingLedger(),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "Role permission revoked before provider dispatch",
                allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

    def test_provider_paid_approval_revoked_before_complete_stops_dispatch(self):
        config = self._config(("paid-api", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-api": {"billing_type": "paid", "allow_paid": True},
        })

        def revoke_provider_after_secret_resolution(_provider_id, count):
            if count == 2:
                registry.providers["paid-api"]["allow_paid"] = False

        registry.on_secret_resolution = revoke_provider_after_secret_resolution
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "Provider paid approval revoked before dispatch",
                allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

    def test_provider_billing_changed_to_unknown_before_complete_stops_dispatch(self):
        config = self._config(("paid-api", "model-a"), max_fallbacks=0)
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, llm_router.config_path())
        registry = _DispatchGuardRegistry({
            "paid-api": {"billing_type": "paid", "allow_paid": True},
        })

        def change_billing_after_secret_resolution(_provider_id, count):
            if count == 2:
                registry.providers["paid-api"]["billing_type"] = "unknown"

        registry.on_secret_resolution = change_billing_after_secret_resolution
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError):
            router.generate(
                "planner", "Stop if billing changes to unknown before dispatch",
                allow_paid=True,
            )
        self.assertEqual(registry.post_attempts, [])

    def test_daily_budget_blocks_paid_calls_without_verified_price_or_over_limit_cost(self):
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_API_KEY": "paid-secret"}),
            opener=lambda *_args, **_kwargs: MockResponse(b"{}"),
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-api", "Paid", base_url="https://paid.example/v1",
            api_key_env="PAID_API_KEY", billing_type="paid", allow_paid=True,
        )
        registry.add_model(
            "paid-api", "model-a", capabilities=("chat",),
            input_price_per_million=1_000_000,
            output_price_per_million=1_000_000,
            pricing_source="https://provider.example/pricing",
        )
        config = self._config(("paid-api", "model-a"))
        config["paid_roles"] = ["planner"]
        config["limits"]["daily_budget_usd"] = 0.001
        llm_router.save_config(config, llm_router.config_path())
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "A paid request exceeding the budget", allow_paid=True)


    def test_custom_adapter_post_send_network_error_keeps_reservation(self):
        calls = []

        class SendThenFailAdapter(ProviderAdapter):
            protocol = "test-network"

            def complete(self, provider, api_key, request, opener, model):
                # Simulate a custom adapter that has already handed a POST to
                # the transport, then reports only a generic network category.
                post = urllib.request.Request(
                    provider["base_url"] + "/chat/completions",
                    data=b"{}",
                    headers={"Authorization": f"Bearer {api_key}"},
                    method="POST",
                )
                with opener(post, timeout=request.timeout_seconds) as response:
                    response.read(1)
                raise AdapterError(
                    "synthetic adapter failure after transport invocation",
                    category="network",
                )

            def list_models(self, provider, api_key, opener, timeout):
                return ["model-a"]

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            adapters={"test-network": SendThenFailAdapter()},
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "private"}),
            opener=lambda request, timeout: (
                calls.append(request.full_url) or MockResponse(b'{"ok":true}')
            ),
            load_entry_points=False,
        )
        registry.add_provider(
            "custom-api", "Custom API", protocol="test-network",
            base_url="https://mock.example/v1",
            api_key_env="CUSTOM_API_KEY", billing_type="free",
        )
        registry.add_model(
            "custom-api", "model-a", capabilities=("chat",),
            context_window=8192, max_output_tokens=1024,
        )
        ledger = llm_router.BudgetLedger(self.usage_path)
        router = llm_router.ModelRouter(
            config=self._config(("custom-api", "model-a"), max_fallbacks=0),
            provider_registry=registry,
            ledger=ledger,
        )

        with self.assertRaises((llm_router.ProviderError, RuntimeError)):
            router.generate("planner", "A custom adapter may fail after sending")

        self.assertEqual(len(calls), 1, "the mock transport must be invoked before failure")
        summary = ledger.summary()
        self.assertEqual(summary["requests"], 1)
        self.assertGreater(summary["reserved_tokens"], 0)
        self.assertEqual(summary["used_tokens"], 0)
        self.assertEqual(summary["events"][0]["status"], "failed")
        self.assertTrue(summary["events"][0]["reservation_retained"])

    def test_unavailable_dynamic_provider_is_rejected_before_transport(self):
        calls = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "private"}),
            opener=lambda request, timeout: calls.append(request.full_url) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(registry, "custom-api", "https://mock.example/v1", key_name="CUSTOM_API_KEY")
        registry._record_health("custom-api", "unavailable")
        ledger = llm_router.BudgetLedger(self.usage_path)
        router = llm_router.ModelRouter(
            config=self._config(("custom-api", "model-a")),
            provider_registry=registry,
            ledger=ledger,
        )

        with self.assertRaises((RuntimeError, llm_router.ProviderError)):
            router.generate("planner", "Do not dispatch an unavailable provider")

        self.assertEqual(calls, [], "an unavailable provider must be rejected before transport open")
        self.assertEqual(ledger.summary()["requests"], 0, "ineligible routes must not reserve budget")

    def test_provider_becoming_unavailable_after_eligibility_is_rejected_before_transport(self):
        calls = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "private"}),
            opener=lambda request, timeout: calls.append(request.full_url) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(registry, "custom-api", "https://mock.example/v1", key_name="CUSTOM_API_KEY")
        original_api_key = registry._api_key
        key_resolutions = []

        def resolve_then_mark_unavailable(provider):
            key = original_api_key(provider)
            key_resolutions.append(provider["id"])
            registry._record_health(provider["id"], "unavailable")
            return key

        # Eligibility sees the configured model. The state changes while the
        # dispatch path resolves credentials; Router must revalidate after that
        # point and still stop before ProviderRegistry opens the transport.
        registry._api_key = resolve_then_mark_unavailable
        ledger = llm_router.BudgetLedger(self.usage_path)
        router = llm_router.ModelRouter(
            config=self._config(("custom-api", "model-a")),
            provider_registry=registry,
            ledger=ledger,
        )

        with self.assertRaises((RuntimeError, llm_router.ProviderError)):
            router.generate("planner", "Revalidate connection state at dispatch")

        self.assertIn("custom-api", key_resolutions)
        self.assertEqual(calls, [], "dispatch-time revalidation must precede transport open")
        self.assertEqual(ledger.summary()["requests"], 0, "dispatch denial must not retain a reservation")

    def test_unknown_role_is_rejected_before_provider_transport(self):
        calls = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "private"}),
            opener=lambda request, timeout: calls.append(request.full_url) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(registry, "custom-api", "https://mock.example/v1", key_name="CUSTOM_API_KEY")
        router = llm_router.ModelRouter(
            config=self._config(("custom-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )

        with self.assertRaises(ValueError):
            router.generate("admin", "Invalid role must be denied")

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
