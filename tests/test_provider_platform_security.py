from __future__ import annotations

import json
import math
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock

from ai_team.provider_platform import (
    AdapterError, OpenAICompatibleAdapter, ProviderAdapter,
    ProviderPlatformError, ProviderRegistry, ProviderRequest,
)


class _Response:
    def __init__(self, body: bytes):
        self.body = body
    def __enter__(self):
        return self
    def __exit__(self, *_args):
        return False
    def read(self, _limit=-1):
        return self.body


class ProviderPlatformSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "providers.json"
        self.registry = ProviderRegistry(
            catalog_path=self.path, keys={"UNIT_API_KEY": "test-secret"},
            load_entry_points=False,
        )
        self.provider = {
            "id": "unit-provider", "base_url": "https://provider.example/v1",
            "api_key_env": "UNIT_API_KEY", "protocol": "openai-compatible",
        }
        self.adapter = OpenAICompatibleAdapter()

    def test_transmitted_post_http_500_502_503_504_and_408_are_uncertain(self):
        for status in (500, 502, 503, 504, 408):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    "https://provider.example", status, "failed", {}, None,
                )
                with self.assertRaises(AdapterError) as caught:
                    self.adapter._request(
                        Mock(side_effect=error), "https://provider.example", "POST",
                        {}, {"x": 1}, 2, sent=True,
                    )
                self.assertTrue(caught.exception.uncertain_result)
                self.assertEqual(caught.exception.status, status)

    def test_transmitted_post_timeout_is_uncertain(self):
        with self.assertRaises(AdapterError) as caught:
            self.adapter._request(
                Mock(side_effect=TimeoutError("late response")),
                "https://provider.example", "POST", {}, {"x": 1}, 2, sent=True,
            )
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(caught.exception.category, "timeout_uncertain")

    def test_auth_and_billing_http_errors_keep_classification_and_stop(self):
        expected = {401: "auth", 403: "permission", 402: "billing"}
        for status, category in expected.items():
            with self.subTest(status=status):
                error = urllib.error.HTTPError("https://provider.example", status, "failed", {}, None)
                with self.assertRaises(AdapterError) as caught:
                    self.adapter._request(
                        Mock(side_effect=error), "https://provider.example", "POST",
                        {}, {"x": 1}, 2, sent=True,
                    )
                self.assertEqual(caught.exception.category, category)
                self.assertFalse(caught.exception.uncertain_result)

    def test_get_discovery_http_failure_is_not_paid_completion_uncertainty(self):
        error = urllib.error.HTTPError("https://provider.example", 503, "failed", {}, None)
        with self.assertRaises(AdapterError) as caught:
            self.adapter._request(
                Mock(side_effect=error), "https://provider.example", "GET",
                {}, None, 2, sent=False,
            )
        self.assertFalse(caught.exception.uncertain_result)

    def test_post_malformed_and_oversized_success_are_uncertain(self):
        for body in (b"{not-json", b"x" * (8 * 1024 * 1024 + 1)):
            with self.subTest(body_length=len(body)):
                with self.assertRaises(AdapterError) as caught:
                    self.adapter._request(
                        lambda *_args, **_kwargs: _Response(body),
                        "https://provider.example", "POST", {}, {"x": 1}, 2, sent=True,
                    )
                self.assertTrue(caught.exception.uncertain_result)

    def test_completion_structure_and_empty_content_are_uncertain(self):
        model = self.registry._to_model_spec(
            {"id": "unit-provider", "connection_state": "configured"},
            {"model_id": "m", "display_name": "M", "protocol": "openai-compatible",
             "capabilities": ["chat"], "enabled": True},
        )
        for payload in (
            {"choices": []},
            {"choices": [{"message": {"content": ""}}]},
            {"choices": [{"message": {"content": [{"text": 9}]}}]},
        ):
            with self.subTest(payload=payload):
                self.adapter._request = Mock(return_value=payload)
                with self.assertRaises(AdapterError) as caught:
                    self.adapter.complete(
                        self.provider, "test-secret",
                        ProviderRequest(model="m", prompt="p"), Mock(), model,
                    )
                self.assertTrue(caught.exception.uncertain_result)

    def test_paid_completion_requires_explicit_call_authorization_and_current_approval(self):
        self.registry.add_provider(
            "paid-provider", "Paid", base_url="https://provider.example/v1",
            api_key_env="UNIT_API_KEY", billing_type="paid", allow_paid=True,
        )
        self.registry.add_model("paid-provider", "m")
        request = ProviderRequest(model="m", prompt="p")
        with self.assertRaises(ProviderPlatformError):
            self.registry.complete("paid-provider", request)
        self.registry.update_provider("paid-provider", allow_paid=False)
        with self.assertRaises(ProviderPlatformError):
            self.registry.complete("paid-provider", request, allow_paid=True)

    def test_revoked_approval_is_rechecked_before_dispatch(self):
        self.registry.add_provider(
            "paid-provider", "Paid", base_url="https://provider.example/v1",
            api_key_env="UNIT_API_KEY", billing_type="paid", allow_paid=True,
        )
        self.registry.add_model("paid-provider", "m")
        approved = self.registry.provider("paid-provider")
        revoked = dict(approved, allow_paid=False)
        original_provider = self.registry.provider
        calls = [approved, revoked]
        def changed_metadata(provider_id):
            if provider_id == "paid-provider" and calls:
                return calls.pop(0)
            return original_provider(provider_id)
        self.registry.provider = changed_metadata
        with self.assertRaises(ProviderPlatformError):
            self.registry.complete(
                "paid-provider", ProviderRequest(model="m", prompt="p"), allow_paid=True,
            )

    def test_unknown_billing_is_blocked(self):
        self.registry.add_provider(
            "unknown-provider", "Unknown", base_url="https://provider.example/v1",
            api_key_env="UNIT_API_KEY", billing_type="unknown",
        )
        self.registry.add_model("unknown-provider", "m")
        with self.assertRaises(ProviderPlatformError):
            self.registry.complete("unknown-provider", ProviderRequest(model="m", prompt="p"))

    def test_non_finite_negative_boolean_and_excessive_prices_are_rejected(self):
        self.registry.add_provider(
            "unit-provider", "Unit", base_url="https://provider.example/v1",
            api_key_env="UNIT_API_KEY", billing_type="free",
        )
        for index, price in enumerate((math.nan, math.inf, -math.inf, -1, True, 1_000_001)):
            with self.subTest(price=price):
                with self.assertRaises(ProviderPlatformError):
                    self.registry.add_model(
                        "unit-provider", f"m-{index}", input_price_per_million=price,
                        pricing_source="https://provider.example/pricing",
                    )

    def test_catalogue_rejects_unknown_root_fields_and_reserved_ids(self):
        with self.assertRaises(ProviderPlatformError):
            self.registry.add_provider(
                "gemini", "Gemini", base_url="https://provider.example/v1",
                api_key_env="UNIT_API_KEY", billing_type="free",
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "schema_version": 1, "providers": {}, "unexpected": True,
        }), encoding="utf-8")
        self.path.chmod(0o600)
        with self.assertRaises(ProviderPlatformError):
            self.registry.providers()

    def test_false_health_check_records_unavailable(self):
        class FalseHealthAdapter(ProviderAdapter):
            protocol = "false-health"
            def list_models(self, provider, api_key, opener, timeout):
                return []
            def complete(self, provider, api_key, request, opener, model):
                raise AssertionError("completion must not run")
            def health_check(self, provider, api_key, opener, timeout):
                return False
        registry = ProviderRegistry(
            catalog_path=self.path, keys={"UNIT_API_KEY": "test-secret"},
            adapters={"false-health": FalseHealthAdapter()}, load_entry_points=False,
        )
        registry.add_provider(
            "health-provider", "Health", protocol="false-health",
            base_url="https://provider.example/v1", api_key_env="UNIT_API_KEY",
            billing_type="free",
        )
        self.assertFalse(registry.health_check("health-provider"))
        self.assertEqual(registry.provider("health-provider")["connection_state"], "unavailable")

    def test_custom_adapter_error_message_is_redacted(self):
        error = AdapterError("credential sk-abcdefghijklmnopqrstuvwxyz0123456789 leaked")
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz", str(error))


if __name__ == "__main__":
    unittest.main()
