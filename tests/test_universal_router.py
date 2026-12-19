from __future__ import annotations

import io
import json
import os
import tempfile
import urllib.error
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import llm_router
from ai_team.provider_platform import (
    MappingSecretResolver,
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
    def _enable_paid_dispatch(registry: ProviderRegistry, seen: list[bool]) -> None:
        original = registry.complete

        def complete(provider_id, request, *, allow_paid=False):
            seen.append(allow_paid)
            return original(provider_id, request)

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
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"FREE_API_KEY": "f"}),
            opener=lambda request, timeout: MockResponse(
                b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'
            ),
            load_entry_points=False,
        )
        self._provider(registry, "free-api", "https://free.example/v1",
                       key_name="FREE_API_KEY", billing_type="free")
        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        router = llm_router.ModelRouter(
            config=self._config(("free-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        router.generate("planner", "Free route is still functional")
        self.assertEqual(allow_values, [False])

    def test_temporary_http_error_cools_down_route_and_uses_configured_fallback(self):
        calls = []

        def opener(request, timeout):
            calls.append(request.full_url)
            if "first.example" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url, 503, "Unavailable", {}, io.BytesIO(b'{"error":"temporary"}')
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
        requests = []

        def opener(request, timeout):
            requests.append(request.full_url)
            return MockResponse(
                b'{"choices":[{"message":{"content":"paid but approved"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}'
            )

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_API_KEY": "paid-secret"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(
            registry, "paid-api", "https://paid.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_API_KEY",
            input_price=1.0, output_price=2.0,
        )
        config = self._config(("paid-api", "model-a"))
        config["paid_roles"] = ["planner"]
        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        ledger = llm_router.BudgetLedger(self.usage_path)
        router = llm_router.ModelRouter(config=config, provider_registry=registry, ledger=ledger)
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Paid calls need explicit role permission and dispatch approval")
        self.assertEqual(requests, [])
        result = router.generate("planner", "Owner explicitly approved this paid request", allow_paid=True)
        self.assertEqual(result.provider, "paid-api")
        event = ledger.summary()["events"][-1]
        self.assertEqual(event["status"], "success")
        self.assertEqual(event["cost_usd"], 0.002)
        self.assertAlmostEqual(ledger.summary()["used_cost_usd"], 0.002)
        self.assertEqual(allow_values, [True])

    def test_paid_timeout_with_uncertain_result_is_never_retried_or_fallback(self):
        calls = []

        def timeout_opener(request, timeout):
            calls.append(request.full_url)
            raise TimeoutError("socket timed out after request send")

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_API_KEY": "paid-secret", "FREE_API_KEY": "free-secret"}),
            opener=timeout_opener, load_entry_points=False,
        )
        self._provider(
            registry, "paid-api", "https://paid.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_API_KEY",
            input_price=1.0, output_price=1.0,
        )
        self._provider(registry, "free-api", "https://free.example/v1", key_name="FREE_API_KEY")
        config = self._config(("paid-api", "model-a"), ("free-api", "model-a"))
        config["paid_roles"] = ["planner"]
        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        router = llm_router.ModelRouter(
            config=config,
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError) as caught:
            router.generate("planner", "Do not duplicate this paid request", allow_paid=True)
        self.assertEqual(caught.exception.category, "timeout_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(len(calls), 1)
        self.assertIn("paid.example", calls[0])
        self.assertEqual(allow_values, [True])

    def test_paid_role_requires_explicit_role_level_approval(self):
        requests = []
        def opener(request, timeout):
            requests.append(request.full_url)
            return MockResponse(
                b'{"choices":[{"message":{"content":"role-approved paid route"},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}'
            )
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_ROLE_API_KEY": "role-secret"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(
            registry, "paid-role-api", "https://paid-role.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_ROLE_API_KEY",
        )
        config = self._config(("paid-role-api", "model-a"))
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Owner has not enabled paid access for Planner")
        self.assertEqual(requests, [])
        config["paid_roles"] = ["planner"]
        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate(
            "planner", "Owner enabled paid access specifically for Planner", allow_paid=True,
        )
        self.assertEqual(result.provider, "paid-role-api")
        self.assertEqual(len(requests), 1)
        self.assertEqual(allow_values, [True])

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
        requests = []

        def opener(request, timeout):
            requests.append(request.full_url)
            return MockResponse(b'{"choices":[{"message":{"content":"should not reach provider"}}]}')

        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_API_KEY": "paid-secret"}),
            opener=opener, load_entry_points=False,
        )
        self._provider(
            registry, "paid-api", "https://paid.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_API_KEY",
        )
        config_path = llm_router.config_path()
        config = self._config(("paid-api", "model-a"))
        config["paid_roles"] = ["planner"]
        llm_router.save_config(config, config_path)
        real_ledger = llm_router.BudgetLedger(self.usage_path)

        class RevokingLedger:
            def reserve(self, *args, **kwargs):
                ticket = real_ledger.reserve(*args, **kwargs)
                latest = llm_router.load_config(config_path)
                latest["paid_roles"] = []
                llm_router.save_config(latest, config_path)
                return ticket
            def settle(self, *args, **kwargs):
                return real_ledger.settle(*args, **kwargs)

        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry, ledger=RevokingLedger(),
        )
        with self.assertRaises(RouterAuthError):
            router.generate("planner", "Role permission revoked before provider dispatch", allow_paid=True)
        self.assertEqual(requests, [])
        self.assertEqual(allow_values, [])

    def test_provider_paid_approval_revoked_before_complete_stops_dispatch(self):
        requests = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_API_KEY": "paid-secret"}),
            opener=lambda request, timeout: requests.append(request.full_url) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(
            registry, "paid-api", "https://paid.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_API_KEY",
        )
        config = self._config(("paid-api", "model-a"))
        config["paid_roles"] = ["planner"]
        original_provider = registry.provider
        provider_reads = {"count": 0}

        def revoked_provider(provider_id):
            provider_reads["count"] += 1
            definition = dict(original_provider(provider_id))
            if provider_reads["count"] >= 3:
                definition["allow_paid"] = False
            return definition

        registry.provider = revoked_provider
        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RouterAuthError):
            router.generate("planner", "Provider paid approval revoked before dispatch", allow_paid=True)
        self.assertEqual(requests, [])
        self.assertEqual(allow_values, [])

    def test_provider_billing_changed_to_unknown_before_complete_stops_dispatch(self):
        requests = []
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"PAID_API_KEY": "paid-secret"}),
            opener=lambda request, timeout: requests.append(request.full_url) or MockResponse(b"{}"),
            load_entry_points=False,
        )
        self._provider(
            registry, "paid-api", "https://paid.example/v1",
            billing_type="paid", allow_paid=True, key_name="PAID_API_KEY",
        )
        config = self._config(("paid-api", "model-a"))
        config["paid_roles"] = ["planner"]
        original_provider = registry.provider
        provider_reads = {"count": 0}

        def unknown_billing(provider_id):
            provider_reads["count"] += 1
            definition = dict(original_provider(provider_id))
            if provider_reads["count"] >= 3:
                definition["billing_type"] = "unknown"
            return definition

        registry.provider = unknown_billing
        allow_values = []
        self._enable_paid_dispatch(registry, allow_values)
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Stop if billing changes to unknown", allow_paid=True)
        self.assertEqual(requests, [])
        self.assertEqual(allow_values, [])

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
        self._enable_paid_dispatch(registry, [])
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "A paid request exceeding the budget", allow_paid=True)


if __name__ == "__main__":
    unittest.main()
