from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from ai_team.provider_platform import (
    AdapterError, MappingSecretResolver, ModelSpec, OpenAICompatibleAdapter,
    ProviderAdapter, ProviderRegistry, ProviderRequest, ProviderResponse,
)


class FakeResponse:
    def __init__(self, raw: bytes):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.raw


def fake_opener(raw: bytes):
    def open_request(_request, timeout=None):
        return FakeResponse(raw)
    return open_request


class FailingAdapter(ProviderAdapter):
    protocol = "test-failure"
    supported_request_capabilities = frozenset({"chat"})

    def list_models(self, provider, api_key, opener, timeout):
        return ["model-a"]

    def complete(self, provider, api_key, request, opener, model):
        raise AdapterError(
            "safe provider failure",
            category="rate_limit", status=429, transient=True,
            retry_after=9, provider_code="rate_limit_exceeded",
            generation_id="generation-123",
        )


class ProviderDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config"
        self.state = Path(self.temp.name) / "state"
        self.env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_STATE_HOME": str(self.state),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_provider_registry_attaches_provider_model_and_phase_to_all_adapter_errors(self):
        adapter = FailingAdapter()
        registry = ProviderRegistry(
            catalog_path=self.config / "ai-team" / "providers.json",
            adapters={adapter.protocol: adapter},
            secret_resolver=MappingSecretResolver({"TEST_PROVIDER_KEY": "dummy-only"}),
            load_entry_points=False,
        )
        registry.add_provider(
            "test-provider", "Test provider", protocol=adapter.protocol,
            base_url="https://provider.invalid/v1", api_key_env="TEST_PROVIDER_KEY",
            billing_type="free",
        )
        registry.add_model("test-provider", "model-a", capabilities=("chat",))
        with self.assertRaises(AdapterError) as caught:
            registry.complete(
                "test-provider",
                ProviderRequest(model="model-a", prompt="stub", max_output_tokens=8),
            )
        self.assertEqual(caught.exception.provider, "test-provider")
        self.assertEqual(caught.exception.model, "model-a")
        self.assertEqual(caught.exception.phase, "adapter_complete")
        self.assertEqual(caught.exception.provider_code, "rate_limit_exceeded")
        self.assertEqual(caught.exception.generation_id, "generation-123")

    def test_openai_compatible_malformed_json_and_invalid_encoding_are_distinct(self):
        for raw, expected, expected_type in (
            (b"{", "malformed_json", "JSONDecodeError"),
            (b"\xff", "encoding_error", "UnicodeDecodeError"),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(AdapterError) as caught:
                    OpenAICompatibleAdapter._request(
                        fake_opener(raw), "https://provider.invalid/v1/chat/completions",
                        "POST", {"Authorization": "Bearer dummy"}, {"model": "m"},
                        1, sent=True,
                    )
                self.assertEqual(caught.exception.category, expected)
                self.assertEqual(caught.exception.error_type, expected_type)
                self.assertTrue(caught.exception.uncertain_result)

    def test_http_status_and_retry_metadata_are_preserved_without_body_storage(self):
        cases = [
            (401, b'{"error":{"code":"invalid_api_key"}}', "auth"),
            (403, b'{"error":{"code":"insufficient_permissions"}}', "permission"),
            (402, b'{"error":{"code":"billing_required"}}', "billing"),
            (429, b'{"error":{"code":"rate_limit_exceeded"}}', "rate_limit"),
            (404, b'{"error":{"code":"model_not_found"}}', "not_found"),
            (503, b'{"error":{"code":"server_error"}}', "transient"),
        ]
        for status, body, expected in cases:
            with self.subTest(status=status):
                headers = Message()
                headers["Retry-After"] = "5"
                error = urllib.error.HTTPError(
                    "https://provider.invalid/v1/chat/completions",
                    status, "stub", headers, io.BytesIO(body),
                )
                def opener(_request, timeout=None):
                    raise error
                with self.assertRaises(AdapterError) as caught:
                    OpenAICompatibleAdapter._request(
                        opener, "https://provider.invalid/v1/chat/completions",
                        "POST", {}, {"model": "m"}, 1, sent=True,
                    )
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.category, expected)
                self.assertEqual(caught.exception.retry_after, 5.0)
                self.assertNotIn(body.decode("utf-8"), str(caught.exception))

    def test_openai_compatible_missing_choices_is_not_a_generic_invalid_response(self):
        adapter = OpenAICompatibleAdapter()
        model = ModelSpec(
            "provider", "model-a", "Model A", "openai-compatible",
            capabilities=frozenset({"chat"}),
        )
        with self.assertRaises(AdapterError) as caught:
            adapter.complete(
                {"id": "provider", "base_url": "https://provider.invalid/v1"},
                "dummy-only",
                ProviderRequest(model="model-a", prompt="stub", max_output_tokens=8),
                fake_opener(b'{"id":"response-1","choices":[]}'),
                model,
            )
        self.assertEqual(caught.exception.category, "missing_choices")
        self.assertTrue(caught.exception.uncertain_result)

    def test_legacy_gemini_prompt_feedback_is_classified_as_content_safety_block(self):
        from llm_router import ModelRouter, ProviderError, default_config

        payload = json.dumps({
            "candidates": [],
            "promptFeedback": {"blockReason": "SAFETY"},
        }).encode("utf-8")
        router = ModelRouter(
            config=default_config(),
            keys={"GEMINI_API_KEY": "dummy-only"},
            opener=fake_opener(payload),
        )
        with self.assertRaises(ProviderError) as caught:
            router._call_legacy(
                "gemini", "gemini-test-model", "stub prompt", "", 16, 1,
            )
        self.assertEqual(caught.exception.category, "content_safety_block")
        self.assertTrue(caught.exception.uncertain_result)

    def test_legacy_openrouter_missing_choices_has_specific_category(self):
        from llm_router import ModelRouter, ProviderError, default_config

        router = ModelRouter(
            config=default_config(),
            keys={"OPENROUTER_API_KEY": "dummy-only"},
            opener=fake_opener(b'{"choices":[]}'),
        )
        with self.assertRaises(ProviderError) as caught:
            router._call_legacy(
                "openrouter", "free-model", "stub prompt", "", 16, 1,
            )
        self.assertEqual(caught.exception.category, "missing_choices")
        self.assertTrue(caught.exception.uncertain_result)

    def test_openai_compatible_empty_answer_is_distinct_from_missing_choices(self):
        adapter = OpenAICompatibleAdapter()
        model = ModelSpec(
            "provider", "model-a", "Model A", "openai-compatible",
            capabilities=frozenset({"chat"}),
        )
        with self.assertRaises(AdapterError) as caught:
            adapter.complete(
                {"id": "provider", "base_url": "https://provider.invalid/v1"},
                "dummy-only",
                ProviderRequest(model="model-a", prompt="stub", max_output_tokens=8),
                fake_opener(b'{"choices":[{"message":{"role":"assistant","content":""},"finish_reason":"stop"}]}'),
                model,
            )
        self.assertEqual(caught.exception.category, "empty_response")
        self.assertTrue(caught.exception.uncertain_result)

    def test_openai_compatible_content_safety_refusal_keeps_finish_reason(self):
        adapter = OpenAICompatibleAdapter()
        model = ModelSpec(
            "provider", "model-a", "Model A", "openai-compatible",
            capabilities=frozenset({"chat"}),
        )
        with self.assertRaises(AdapterError) as caught:
            adapter.complete(
                {"id": "provider", "base_url": "https://provider.invalid/v1"},
                "dummy-only",
                ProviderRequest(model="model-a", prompt="stub", max_output_tokens=8),
                fake_opener(json.dumps({
                    "id": "response-2",
                    "choices": [{
                        "message": {"role": "assistant", "content": "", "refusal": "policy"},
                        "finish_reason": "content_filter",
                    }],
                }).encode()),
                model,
            )
        self.assertEqual(caught.exception.category, "content_safety_block")
        self.assertEqual(caught.exception.finish_reason, "content_filter")
        self.assertTrue(caught.exception.uncertain_result)


if __name__ == "__main__":
    unittest.main()
