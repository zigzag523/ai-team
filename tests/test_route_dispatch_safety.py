"""#144 — pre-dispatch route safety: connection_state + positive not_sent proof.

Offline only: fake registries/transports, no network and no live provider.
The tests fail on main and pass with the #144 slice.
"""
from __future__ import annotations

import os
import tempfile
import unittest
import urllib.error
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import llm_router
from ai_team import router_budget as budget
from ai_team.provider_platform import AdapterError, OpenAICompatibleAdapter, ProviderPlatformError


class _EnvCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
        })
        env.start()
        self.addCleanup(env.stop)

    def router(self, routes, *, keys=None, opener=None, max_fallbacks=0, retry_attempts=0):
        config = llm_router.default_config()
        config["roles"]["general"] = list(routes)
        config["limits"].update({
            "max_output_tokens": 32,
            "retry_attempts": retry_attempts,
            "max_fallbacks": max_fallbacks,
        })
        return llm_router.ModelRouter(
            config=config,
            keys=keys if keys is not None else {
                "OPENROUTER_API_KEY": "unit-key",
                "GEMINI_API_KEY": "unit-key",
            },
            opener=opener,
            ledger=llm_router.BudgetLedger(self.root / "usage.json"),
        )


class RouterBudgetReleaseProofTests(_EnvCase):
    def test_router_budget_release_requires_explicit_not_sent_proof(self):
        ticket = budget.reserve_router_budget(100, 50, 2)
        with self.assertRaises(ValueError):
            budget.release_router_budget(ticket, reason="not_sent")
        with self.assertRaises(ValueError):
            budget.release_router_budget(ticket, not_sent="yes")
        self.assertIn("токенов: 300/", budget.router_budget_status())

    def test_settle_after_release_is_noop(self):
        ticket = budget.reserve_router_budget(100, 50, 2)
        budget.release_router_budget(ticket, not_sent=True)
        before = budget.router_budget_status()
        budget.settle_router_budget(ticket, 10, 1)
        self.assertEqual(budget.router_budget_status(), before)


class RouterConnectionAndNotSentTests(_EnvCase):
    class Registry:
        provider_ids = {"dynamic"}

        def __init__(self, opener, *, state="configured", flip_after_key=False, error=None):
            self.opener = opener
            self.state = state
            self.flip_after_key = flip_after_key
            self.error = error
            self.model_calls = 0
            self.complete_calls = 0

        def provider(self, _provider):
            return {"enabled": True, "billing_type": "free"}

        def model(self, _provider, model):
            self.model_calls += 1
            return SimpleNamespace(
                provider="dynamic", model_id=model, display_name=model,
                protocol="openai-compatible", capabilities=frozenset({"chat"}),
                context_window=100000, max_output_tokens=128,
                requests_per_minute=None, tokens_per_minute=None,
                connection_state=self.state,
                cost_usd=lambda _inp, _out: None,
            )

        def supports_request_capabilities(self, _provider, _required):
            return True

        def _api_key(self, _definition):
            if self.flip_after_key:
                self.state = "unavailable"
            return "unit-key"

        def complete(self, _provider, _request, *, allow_paid=False, authorize_paid=None):
            self.complete_calls += 1
            if self.error is not None:
                if self.error == "opener_then_generic_network":
                    self.opener(None, timeout=1)
                    raise AdapterError("generic adapter network failure", category="network")
                if self.error == "opener_then_platform_error":
                    self.opener(None, timeout=1)
                    raise ProviderPlatformError("custom adapter failed after opener")
                if self.error == "explicit_platform_not_sent":
                    raise ProviderPlatformError("registry blocked before dispatch", not_sent=True)
                raise self.error
            from ai_team.provider_platform import ProviderResponse
            return ProviderResponse(text="ok", input_tokens=1, output_tokens=1, total_tokens=2)

    def _dynamic_router(self, registry, opener):
        config = llm_router.default_config()
        config["roles"]["general"] = [{"provider": "dynamic", "model": "model-a"}]
        config["limits"].update({"max_output_tokens": 16, "retry_attempts": 0, "max_fallbacks": 0})
        return llm_router.ModelRouter(
            config=config, keys={}, opener=opener,
            ledger=llm_router.BudgetLedger(self.root / "dynamic-usage.json"),
            provider_registry=registry,
        )

    def test_unavailable_model_is_rejected_before_transport(self):
        opened = []
        opener = lambda *_args, **_kwargs: opened.append(True)
        registry = self.Registry(opener, state="unavailable")
        router = self._dynamic_router(registry, opener)
        with self.assertRaises(RuntimeError):
            router.generate("general", "hello")
        self.assertEqual(opened, [])
        self.assertEqual(registry.complete_calls, 0)

    def test_model_becoming_unavailable_after_key_resolution_is_not_dispatched(self):
        opened = []
        opener = lambda *_args, **_kwargs: opened.append(True)
        registry = self.Registry(opener, flip_after_key=True)
        router = self._dynamic_router(registry, opener)
        with self.assertRaises(RuntimeError):
            router.generate("general", "hello")
        self.assertEqual(opened, [])
        self.assertEqual(registry.complete_calls, 0)

    def test_generic_custom_network_error_after_opener_retains_reservation(self):
        opened = []
        opener = lambda *_args, **_kwargs: opened.append(True)
        registry = self.Registry(opener, error="opener_then_generic_network")
        router = self._dynamic_router(registry, opener)
        with self.assertRaises(RuntimeError):
            router.generate("general", "hello")
        self.assertEqual(opened, [True])
        summary = router.ledger.summary()
        self.assertGreater(summary["reserved_tokens"], 0)
        self.assertEqual(summary["requests"], 1)

    def test_explicit_positive_not_sent_marker_releases_reservation_once(self):
        opened = []
        opener = lambda *_args, **_kwargs: opened.append(True)
        registry = self.Registry(
            opener, error=AdapterError("pre-connect DNS failure", category="network", not_sent=True),
        )
        router = self._dynamic_router(registry, opener)
        with self.assertRaises(RuntimeError):
            router.generate("general", "hello")
        self.assertEqual(opened, [])
        summary = router.ledger.summary()
        self.assertEqual(summary["reserved_tokens"], 0)
        self.assertEqual(summary["requests"], 0)
        self.assertTrue(any(event.get("status") == "released" for event in summary["events"]))

    def test_explicit_provider_platform_not_sent_marker_releases_reservation(self):
        opened = []
        opener = lambda *_args, **_kwargs: opened.append(True)
        registry = self.Registry(opener, error="explicit_platform_not_sent")
        router = self._dynamic_router(registry, opener)
        with self.assertRaises(RuntimeError):
            router.generate("general", "hello")
        self.assertEqual(opened, [])
        summary = router.ledger.summary()
        self.assertEqual(summary["reserved_tokens"], 0)
        self.assertEqual(summary["requests"], 0)

    def test_generic_custom_platform_error_after_opener_retains_reservation(self):
        opened = []
        opener = lambda *_args, **_kwargs: opened.append(True)
        registry = self.Registry(opener, error="opener_then_platform_error")
        router = self._dynamic_router(registry, opener)
        with self.assertRaises(RuntimeError):
            router.generate("general", "hello")
        self.assertEqual(opened, [True])
        summary = router.ledger.summary()
        self.assertGreater(summary["reserved_tokens"], 0)
        self.assertEqual(summary["requests"], 1)

    def test_platform_error_secret_message_not_in_final_error(self):
        registry = self.Registry(
            opener=lambda *_a, **_k: None,
            error=ProviderPlatformError("api_key: super secret value"),
        )
        router = self._dynamic_router(registry, lambda *_a, **_k: None)
        with self.assertRaises(RuntimeError) as ctx:
            router.generate("general", "hello")
        message = str(ctx.exception)
        self.assertNotIn("super secret value", message)
        self.assertNotIn("api_key", message)
        self.assertIn("Все маршруты исчерпаны", message)

    def test_platform_error_non_secret_message_is_preserved(self):
        registry = self.Registry(
            opener=lambda *_a, **_k: None,
            error=ProviderPlatformError("custom adapter failed after opener"),
        )
        router = self._dynamic_router(registry, lambda *_a, **_k: None)
        with self.assertRaises(RuntimeError) as ctx:
            router.generate("general", "hello")
        self.assertIn("custom adapter failed", str(ctx.exception))

    def test_platform_error_secret_message_not_in_no_eligible_route_error(self):
        class SecretValidationRegistry(self.Registry):
            def provider(self, _provider):
                raise ProviderPlatformError("api_key: super secret value")

        router = self._dynamic_router(
            SecretValidationRegistry(lambda *_a, **_k: None),
            lambda *_a, **_k: None,
        )
        with self.assertRaises(RuntimeError) as ctx:
            router.generate("general", "hello")
        message = str(ctx.exception)
        self.assertNotIn("super secret value", message)
        self.assertNotIn("api_key", message)
        self.assertIn("нет совместимых доступных маршрутов", message)

    def test_builtin_transport_marks_only_proven_preconnect_failure_not_sent(self):
        def dns_opener(*_args, **_kwargs):
            raise urllib.error.URLError(socket.gaierror("Name or service not known"))

        with self.assertRaises(AdapterError) as dns_error:
            OpenAICompatibleAdapter._request(
                dns_opener, "https://provider.invalid/chat", "POST", {},
                {"model": "m1", "messages": []}, 1, sent=True,
            )
        self.assertTrue(dns_error.exception.not_sent)
        self.assertFalse(dns_error.exception.uncertain_result)

        def timeout_opener(*_args, **_kwargs):
            raise urllib.error.URLError(TimeoutError("timed out"))

        with self.assertRaises(AdapterError) as timeout_error:
            OpenAICompatibleAdapter._request(
                timeout_opener, "https://provider.invalid/chat", "POST", {},
                {"model": "m1", "messages": []}, 1, sent=True,
            )
        self.assertFalse(timeout_error.exception.not_sent)
        self.assertTrue(timeout_error.exception.uncertain_result)

    def test_provider_registry_unavailable_after_key_resolution_sets_not_sent(self):
        from ai_team.provider_platform import (
            ModelSpec, ProviderRequest, ProviderRegistry,
        )

        class Guarded(ProviderRegistry):
            def __init__(self):
                self.after_key = False
                self.adapter_calls = 0

                def forbidden_opener(*_args, **_kwargs):
                    raise AssertionError("opener must not run")

                self.opener = forbidden_opener

            def provider(self, _provider_id):
                return {
                    "id": "dynamic", "enabled": True, "billing_type": "free",
                    "protocol": "openai-compatible", "base_url": "https://provider.invalid",
                }

            def model(self, _provider_id, model_id):
                return ModelSpec(
                    provider="dynamic", model_id=model_id, display_name=model_id,
                    protocol="openai-compatible", capabilities=frozenset({"chat"}),
                    connection_state=("unavailable" if self.after_key else "configured"),
                )

            def _api_key(self, _definition):
                self.after_key = True
                return "unit-key"

            def _adapter(self, _definition):
                return self

            @property
            def supported_request_capabilities(self):
                return frozenset()

            def complete(self, *_args, **_kwargs):
                self.adapter_calls += 1
                raise AssertionError("adapter must not be dispatched")

        registry = Guarded()
        with self.assertRaises(ProviderPlatformError) as caught:
            ProviderRegistry.complete(registry, "dynamic", ProviderRequest(model="m1", prompt="hello"))
        self.assertTrue(caught.exception.not_sent)
        self.assertEqual(registry.adapter_calls, 0)

    def test_adapter_pre_dispatch_guards_carry_positive_not_sent_proof(self):
        from ai_team.provider_platform import (
            ModelSpec, OpenAICompatibleAdapter, ProviderRequest,
        )

        adapter = OpenAICompatibleAdapter()
        opener_calls = []
        opener = lambda *_args, **_kwargs: opener_calls.append(True)
        request = ProviderRequest(model="m1", prompt="hello")
        provider = {"id": "p1", "base_url": "https://provider.invalid"}

        incompatible = ModelSpec(
            provider="p1", model_id="m1", display_name="m1",
            protocol="openai-compatible", capabilities=frozenset(),
        )
        with self.assertRaises(AdapterError) as capability_error:
            adapter.complete(provider, "unit-key", request, opener, incompatible)
        self.assertTrue(capability_error.exception.not_sent)

        compatible = ModelSpec(
            provider="p1", model_id="m1", display_name="m1",
            protocol="openai-compatible", capabilities=frozenset({"chat"}),
        )
        with self.assertRaises(AdapterError) as guard_error:
            adapter.complete(
                provider, "unit-key", request, opener, compatible,
                dispatch_guard=lambda: False,
            )
        self.assertTrue(guard_error.exception.not_sent)
        self.assertEqual(opener_calls, [])

    def test_adapter_error_network_category_does_not_imply_not_sent(self):
        error = AdapterError("generic network failure", category="network")
        self.assertFalse(error.not_sent)
        router_error = llm_router.ProviderError("dynamic", "network", category="network")
        self.assertFalse(router_error.not_sent)

    def test_pre_send_configuration_failure_is_typed_and_not_uncertain(self):
        from ai_team import router_errors

        router = self.router([{"provider": "openrouter", "model": "openrouter/free"}], keys={})
        with self.assertRaises(router_errors.RouterConfigError) as caught:
            router.generate("general", "hello")
        classified = router_errors.classify_router_error(caught.exception)
        self.assertEqual(getattr(classified, "code", None), "router_configuration")
        self.assertFalse(router_errors.is_uncertain_router_error(caught.exception))
        self.assertEqual(router.ledger.summary()["events"], [])