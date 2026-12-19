from __future__ import annotations

import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import llm_router
from ai_team.provider_platform import (
    MappingSecretResolver,
    ProviderRegistry,
)


class MockResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self.body = body
        self.headers = headers or {}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False

    def read(self, _limit=-1):
        return self.body

    def close(self):
        # File-like contract: production code and temp-file finalizers may
        # call close(); an AttributeError here surfaces as an unraisable
        # warning during garbage collection.
        self.closed = True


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
        ledger = llm_router.BudgetLedger(self.usage_path)
        router = llm_router.ModelRouter(config=config, provider_registry=registry, ledger=ledger)
        with self.assertRaises(RuntimeError):
            router.generate("planner", "Paid calls need explicit consent")
        self.assertEqual(requests, [])
        result = router.generate("planner", "Owner explicitly approved this paid request", allow_paid=True)
        self.assertEqual(result.provider, "paid-api")
        event = ledger.summary()["events"][-1]
        self.assertEqual(event["status"], "success")
        self.assertEqual(event["cost_usd"], 0.002)
        self.assertAlmostEqual(ledger.summary()["used_cost_usd"], 0.002)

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
        router = llm_router.ModelRouter(
            config=self._config(("paid-api", "model-a"), ("free-api", "model-a")),
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(llm_router.ProviderError) as caught:
            router.generate("planner", "Do not duplicate this paid request", allow_paid=True)
        self.assertEqual(caught.exception.category, "timeout_uncertain")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(len(calls), 1)
        self.assertIn("paid.example", calls[0])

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
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        result = router.generate("planner", "Owner enabled paid access specifically for Planner")
        self.assertEqual(result.provider, "paid-role-api")
        self.assertEqual(len(requests), 1)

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
        config["limits"]["daily_budget_usd"] = 0.001
        router = llm_router.ModelRouter(
            config=config, provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError):
            router.generate("planner", "A paid request exceeding the budget", allow_paid=True)


if __name__ == "__main__":
    unittest.main()
