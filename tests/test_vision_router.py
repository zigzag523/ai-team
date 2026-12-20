from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import llm_router
from ai_team.provider_platform import (
    AdapterError,
    MappingSecretResolver,
    ProviderPlatformError,
    ProviderRegistry,
    ProviderRequest,
)


PNG_DATA_URI = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="
IMAGE_PART = {"type": "image_url", "image_url": {"url": PNG_DATA_URI}}


class MockResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self.body = body
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return self.body

    def close(self):
        pass


OK_JSON = (b'{"id":"r1","choices":[{"message":{"content":"analysis ok"},'
           b'"finish_reason":"stop"}],'
           b'"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}')


class VisionMessageContractTests(unittest.TestCase):
    """Content-part validation happens BEFORE any routing decision."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(self.temp.name) / "config"),
            "XDG_STATE_HOME": str(Path(self.temp.name) / "state"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.router = llm_router.ModelRouter(
            config=llm_router.default_config(), keys={})

    def test_rejects_unknown_part_type_and_shapes(self):
        bad_payloads = [
            [{"role": "user", "content": [{"type": "video", "url": "x"}]}],
            [{"role": "user", "content": [{"type": "image_url"}]}],
            [{"role": "user", "content": [{"type": "image_url",
                                           "image_url": {"url": "nope"}}]}],
            [{"role": "user", "content": [{"type": "image_url",
                                           "image_url": {"url": "http://x/y"}}]}],
            [{"role": "user", "content": [{"type": "text"}]}],
            [{"role": "user", "content": []}],
            [{"role": "user", "content": 42}],
        ]
        for messages in bad_payloads:
            with self.subTest(messages=messages):
                with self.assertRaises(ValueError):
                    self.router.generate("general", "noop", messages=messages)

    def test_accepts_https_and_data_uri_images(self):
        # Validation passes; routing then fails honestly (no configured
        # routes in this bare config) — no crash inside message parsing.
        for url in (PNG_DATA_URI, "https://example.com/a.png"):
            messages = [{"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": url}},
            ]}]
            with self.subTest(url=url):
                with self.assertRaises(RuntimeError):
                    self.router.generate("general", "noop", messages=messages)


class VisionRoutingTests(unittest.TestCase):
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

    def _registry(self, opener, capabilities, *, key="CUSTOM_API_KEY"):
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({key: "private-key"}),
            opener=opener,
            load_entry_points=False,
        )
        registry.add_provider(
            "custom-api", "Custom API",
            protocol="openai-compatible",
            base_url="https://mock.example/v1",
            api_key_env=key,
            billing_type="free",
            allow_paid=False,
        )
        registry.add_model(
            "custom-api", "model-a",
            display_name="Model A",
            capabilities=capabilities,
            context_window=8192,
            max_output_tokens=1024,
        )
        return registry

    def _router(self, registry, *, tools: bool = False):
        config = llm_router.default_config()
        config["roles"]["planner"] = [
            {"provider": "custom-api", "model": "model-a"}]
        config["limits"].update({
            "max_output_tokens": 128,
            "timeout_seconds": 2,
            "retry_attempts": 0,
            "max_fallbacks": 0,
        })
        return llm_router.ModelRouter(
            config=config,
            keys={},
            provider_registry=registry,
            ledger=llm_router.BudgetLedger(self.usage_path),
        )

    def _messages(self):
        return [{"role": "user", "content": [
            {"type": "text", "text": "Найди ошибку на скриншоте"},
            dict(IMAGE_PART),
        ]}]

    def test_image_forces_vision_capability_and_refuses_without_it(self):
        calls = []
        registry = self._registry(
            lambda *a, **k: calls.append(a) or MockResponse(b"{}"),
            capabilities=("chat", "tools"),
        )
        router = self._router(registry)
        with self.assertRaises(RuntimeError) as ctx:
            router.generate("planner", "noop", messages=self._messages())
        # Refusal happens before any HTTP request and names the capability.
        self.assertEqual(calls, [])
        self.assertIn("vision", str(ctx.exception))
        self.assertIn("missing capabilities", str(ctx.exception))

    def test_image_request_reaches_the_wire_with_parts_intact(self):
        captured = {}

        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["auth"] = request.get_header("Authorization")
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return MockResponse(OK_JSON)

        registry = self._registry(opener, capabilities=("chat", "vision"))
        router = self._router(registry)
        result = router.generate("planner", "noop", messages=self._messages())
        self.assertEqual(result.text, "analysis ok")
        content = captured["body"]["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image_url")
        self.assertEqual(content[1]["image_url"]["url"], PNG_DATA_URI)
        self.assertTrue(captured["auth"].startswith("Bearer "))

    def test_vision_and_tool_calling_coexist_in_one_request(self):
        captured = {}

        def opener(request, timeout):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return MockResponse(OK_JSON)

        registry = self._registry(
            opener, capabilities=("chat", "vision", "tools"))
        router = self._router(registry)
        tools = [{
            "type": "function",
            "function": {
                "name": "repo_read_file",
                "description": "read",
                "parameters": {"type": "object", "properties": {},
                               "additionalProperties": False},
            },
        }]
        router.generate("planner", "noop", messages=self._messages(),
                        tools=tools)
        self.assertIn("tools", captured["body"])
        content = captured["body"]["messages"][0]["content"]
        self.assertTrue(any(part.get("type") == "image_url" for part in content))

    def test_legacy_provider_image_request_is_rejected_without_network(self):
        # Legacy catalogue models have no verified capability flags: an
        # image request must be refused explicitly, never sent as text.
        config = llm_router.default_config()
        config["roles"]["planner"] = [
            {"provider": "openrouter", "model": "some/free-model"}]
        config["limits"].update({"retry_attempts": 0, "max_fallbacks": 0})
        router = llm_router.ModelRouter(
            config=config, keys={"OPENROUTER_API_KEY": "k"},
            ledger=llm_router.BudgetLedger(self.usage_path),
        )
        with self.assertRaises(RuntimeError) as ctx:
            router.generate("planner", "noop", messages=self._messages())
        self.assertIn("legacy catalogue", str(ctx.exception))

    def test_text_only_route_still_works_without_vision_capability(self):
        registry = self._registry(
            lambda *a, **k: MockResponse(OK_JSON),
            capabilities=("chat",),
        )
        router = self._router(registry)
        result = router.generate("planner", "just text please")
        self.assertEqual(result.text, "analysis ok")

    def test_legacy_text_route_unchanged_when_no_image(self):
        config = llm_router.default_config()
        config["roles"]["planner"] = [
            {"provider": "openrouter", "model": "openrouter/free"}]
        config["limits"].update({"retry_attempts": 0, "max_fallbacks": 0})
        # Without images the legacy catalogue check stays as before
        # (chat-only requests are allowed through to confirmation checks).
        with self.assertRaises(RuntimeError) as ctx:
            llm_router.ModelRouter(
                config=config, keys={}, ledger=llm_router.BudgetLedger(
                    self.usage_path)).generate("planner", "hi")
        self.assertNotIn("vision", str(ctx.exception))


class AdapterVisionGuardTests(unittest.TestCase):
    """The adapter itself re-checks vision support (defence in depth)."""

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

    def _registry(self, opener, capabilities):
        registry = ProviderRegistry(
            catalog_path=self.catalog,
            secret_resolver=MappingSecretResolver({"UNIT_API_KEY": "v"}),
            opener=opener,
            load_entry_points=False,
        )
        registry.add_provider(
            "unit", "Unit", protocol="openai-compatible",
            base_url="https://mock.example/v1", api_key_env="UNIT_API_KEY",
            billing_type="free", allow_paid=False)
        registry.add_model(
            "unit", "m", display_name="M", capabilities=capabilities,
            context_window=8192, max_output_tokens=1024)
        return registry

    def _request(self, *, required=("chat", "vision")):
        return ProviderRequest(
            model="m",
            prompt="опиши",
            messages=[{"role": "user", "content": [
                {"type": "text", "text": "опиши"},
                dict(IMAGE_PART),
            ]}],
            required_capabilities=frozenset(required),
        )

    def test_adapter_declares_vision_capability(self):
        registry = self._registry(
            lambda *a, **k: MockResponse(b"{}"), ("chat",))
        self.assertTrue(
            registry.supports_request_capabilities("unit", {"vision"}))

    def test_image_without_model_vision_is_rejected_before_any_network(self):
        # Platform-level guard: the concrete model must declare vision.
        calls = []

        def opener(request, timeout):
            calls.append(request)
            return MockResponse(b"{}")

        registry = self._registry(opener, ("chat",))
        with self.assertRaises(ProviderPlatformError) as ctx:
            registry.complete("unit", self._request())
        self.assertIn("vision", str(ctx.exception))
        self.assertEqual(calls, [])

    def test_image_without_required_vision_is_invalid_request(self):
        registry = self._registry(
            lambda *a, **k: MockResponse(b"{}"), ("chat", "vision"))
        with self.assertRaises(AdapterError) as ctx:
            registry.complete("unit", self._request(required=("chat",)))
        self.assertEqual(ctx.exception.category, "invalid_request")

    def test_valid_vision_request_passes_image_parts_through(self):
        captured = {}

        def opener(request, timeout):
            captured["body"] = json.loads(request.data.decode("utf-8"))
            return MockResponse(OK_JSON)

        registry = self._registry(opener, ("chat", "vision"))
        response = registry.complete("unit", self._request())
        self.assertEqual(response.text, "analysis ok")
        parts = captured["body"]["messages"][0]["content"]
        image = next(p for p in parts if p["type"] == "image_url")
        self.assertEqual(image["image_url"]["url"], PNG_DATA_URI)

    def test_disallowed_image_scheme_is_rejected(self):
        registry = self._registry(
            lambda *a, **k: MockResponse(b"{}"), ("chat", "vision"))
        request = ProviderRequest(
            model="m",
            prompt="опиши",
            messages=[{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "ftp://host/x.png"}}]}],
            required_capabilities=frozenset({"chat", "vision"}),
        )
        with self.assertRaises(AdapterError) as ctx:
            registry.complete("unit", request)
        self.assertEqual(ctx.exception.category, "invalid_request")


if __name__ == "__main__":
    unittest.main()
