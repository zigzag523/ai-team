from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ai_team.provider_platform import (
    AdapterError,
    CallableSecretResolver,
    EnvironmentSecretResolver,
    MappingSecretResolver,
    ProviderAdapter,
    ProviderPlatformError,
    ProviderRegistry,
    ProviderRequest,
    ProviderResponse,
)


class MockProviderServer:
    def __init__(self) -> None:
        owner = self
        self.requests: list[dict[str, Any]] = []
        self.responses: dict[str, tuple[int, dict[str, str], dict[str, Any]]] = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                return

            def _respond(self, method: str) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else None
                except ValueError:
                    body = None
                owner.requests.append({
                    "method": method,
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": body,
                })
                status, headers, payload = owner.responses.get(
                    self.path,
                    (200, {}, {
                        "id": "mock-response-1",
                        "choices": [{
                            "message": {"role": "assistant", "content": "mock answer"},
                            "finish_reason": "stop",
                        }],
                        "usage": {
                            "prompt_tokens": 7,
                            "completion_tokens": 3,
                            "total_tokens": 10,
                            "prompt_tokens_details": {"cached_tokens": 2},
                        },
                    }) if method == "POST" else (200, {}, {
                        "data": [{"id": "mock-chat-model"}, {"id": "mock-reasoner"}],
                    }),
                )
                payload_bytes = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload_bytes)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload_bytes)

            def do_GET(self) -> None:
                self._respond("GET")

            def do_POST(self) -> None:
                self._respond("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class ProtocolAdapterStub(ProviderAdapter):
    protocol = "test-protocol"
    supports_cancellation = True
    supported_request_capabilities = frozenset({"chat", "reasoning"})

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def list_models(self, provider, api_key, opener, timeout):
        self.calls.append(("list_models", provider["id"]))
        return ["test-reasoner"]

    def complete(self, provider, api_key, request, opener, model):
        self.calls.append(("complete", request.model))
        return ProviderResponse("custom protocol answer", 4, 2, 6, "stop", "req-custom")

    def cancel(self, provider, request_id):
        self.calls.append(("cancel", request_id))
        return True


class ProviderPlatformTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.config = self.base / "config"
        self.state = self.base / "state"
        self.environment = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_STATE_HOME": str(self.state),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.catalogue = self.config / "ai-team" / "providers.json"

    def _registry(self, **kwargs) -> ProviderRegistry:
        return ProviderRegistry(catalog_path=self.catalogue, load_entry_points=False, **kwargs)

    def _add_provider(self, registry: ProviderRegistry, server: MockProviderServer, provider_id="unit-openai", **kwargs):
        registry.add_provider(
            provider_id,
            provider_id.title(),
            protocol="openai-compatible",
            base_url=server.base_url,
            api_key_env=f"{provider_id.upper().replace('-', '_')}_API_KEY",
            billing_type=kwargs.pop("billing_type", "free"),
            allow_paid=kwargs.pop("allow_paid", False),
        )
        return registry.add_model(
            provider_id,
            "mock-chat-model",
            display_name="Mock Chat Model",
            capabilities=kwargs.pop("capabilities", ("chat", "reasoning", "structured_output")),
            context_window=8192,
            max_output_tokens=1024,
            **kwargs,
        )

    def test_catalog_is_project_independent_private_and_never_stores_secret_value(self):
        registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "mock-secret-value"})
        with MockProviderServer() as server:
            model = self._add_provider(registry, server)
        raw = self.catalogue.read_text(encoding="utf-8")
        payload = json.loads(raw)
        provider = payload["providers"]["unit-openai"]
        self.assertEqual(provider["api_key_env"], "UNIT_OPENAI_API_KEY")
        self.assertNotIn("mock-secret-value", raw)
        self.assertNotIn("api_key", provider)
        self.assertEqual(self.catalogue.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.catalogue.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(model["provider"], "unit-openai")

        # Loading the persisted catalogue must retain the reference verbatim.
        reloaded = self._registry(keys={"UNIT_OPENAI_API_KEY": "mock-secret-value"})
        self.assertEqual(
            reloaded.provider("unit-openai")["api_key_env"],
            "UNIT_OPENAI_API_KEY",
        )
        self.assertNotIn("mock-secret-value", self.catalogue.read_text(encoding="utf-8"))

    def test_openai_compatible_discovery_health_check_and_completion(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "local-secret"})
            self._add_provider(registry, server)
            discovered = registry.discover_models("unit-openai")
            self.assertEqual(discovered, ["mock-chat-model", "mock-reasoner"])
            self.assertTrue(registry.health_check("unit-openai"))
            self.assertEqual(registry.provider("unit-openai")["connection_state"], "available")
            response = registry.complete("unit-openai", ProviderRequest(
                model="mock-chat-model",
                prompt="hello",
                system="Be helpful",
                max_output_tokens=64,
            ))
            self.assertEqual(response.text, "mock answer")
            self.assertEqual(response.input_tokens, 7)
            self.assertEqual(response.output_tokens, 3)
            self.assertEqual(response.total_tokens, 10)
            self.assertEqual(response.cached_tokens, 2)
            post = [item for item in server.requests if item["method"] == "POST"][-1]
            self.assertEqual(post["authorization"], "Bearer local-secret")
            self.assertEqual(post["body"]["model"], "mock-chat-model")
            self.assertNotIn("local-secret", str(post["body"]))

    def test_price_requires_verification_source_and_is_calculated_only_when_known(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "local-key"})
            registry.add_provider(
                "unit-openai", "Unit", base_url=server.base_url,
                api_key_env="UNIT_OPENAI_API_KEY", billing_type="free",
            )
            with self.assertRaises(ProviderPlatformError):
                registry.add_model(
                    "unit-openai", "model-a",
                    input_price_per_million=1.0, output_price_per_million=2.0,
                )
            registry.add_model(
                "unit-openai", "model-b",
                input_price_per_million=1.0, output_price_per_million=2.0,
                pricing_source="https://provider.example/pricing",
            )
            model = registry.model("unit-openai", "model-b")
            self.assertEqual(model.cost_usd(1000, 500), 0.002)
            unknown = registry.add_model("unit-openai", "model-c")
            self.assertIsNone(unknown.get("input_price_per_million"))
            self.assertIsNone(registry.model("unit-openai", "model-c").cost_usd(100, 20))

    def test_paid_provider_requires_explicit_approval_and_unknown_is_not_free(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "test-key"})
            with self.assertRaises(ProviderPlatformError):
                registry.add_provider(
                    "paid-unit", "Paid Unit", base_url=server.base_url,
                    api_key_env="UNIT_OPENAI_API_KEY", billing_type="paid",
                )
            paid = registry.add_provider(
                "paid-unit", "Paid Unit", base_url=server.base_url,
                api_key_env="UNIT_OPENAI_API_KEY", billing_type="paid", allow_paid=True,
            )
            unknown = registry.add_provider(
                "unknown-unit", "Unknown Unit", base_url=server.base_url,
                api_key_env="UNIT_OPENAI_API_KEY", billing_type="unknown",
            )
            self.assertTrue(paid["allow_paid"])
            self.assertEqual(unknown["billing_type"], "unknown")
            self.assertFalse(unknown["allow_paid"])

    def test_catalog_rejects_arbitrary_secret_fields_and_corruption_is_not_rewritten(self):
        registry = self._registry()
        with MockProviderServer() as server:
            self._add_provider(registry, server)
        data = json.loads(self.catalogue.read_text(encoding="utf-8"))
        data["providers"]["unit-openai"]["api_key"] = "must-not-be-accepted"
        self.catalogue.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(self.catalogue, 0o600)
        before = self.catalogue.read_bytes()
        with self.assertRaises(ProviderPlatformError):
            registry.providers()
        self.assertEqual(self.catalogue.read_bytes(), before)

    def test_missing_secret_is_reported_without_leaking_any_secret(self):
        registry = self._registry(secret_resolver=MappingSecretResolver({}))
        with MockProviderServer() as server:
            self._add_provider(registry, server)
        with self.assertRaises(ProviderPlatformError) as caught:
            registry.health_check("unit-openai")
        self.assertIn("UNIT_OPENAI_API_KEY", str(caught.exception))
        self.assertNotIn("local-secret", str(caught.exception))

    def test_authentication_error_is_normalized_and_response_body_is_not_disclosed(self):
        with MockProviderServer() as server:
            server.responses["/v1/models"] = (
                401, {}, {"error": {"message": "invalid key SECRET-BODY-DO-NOT-LEAK"}},
            )
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "secret-key"})
            self._add_provider(registry, server)
            with self.assertRaises(AdapterError) as caught:
                registry.discover_models("unit-openai")
            self.assertEqual(caught.exception.category, "auth")
            self.assertEqual(caught.exception.status, 401)
            self.assertNotIn("SECRET-BODY-DO-NOT-LEAK", str(caught.exception))
            self.assertNotIn("secret-key", str(caught.exception))

    def test_rate_limit_preserves_retry_after_without_retrying_inside_adapter(self):
        with MockProviderServer() as server:
            server.responses["/v1/chat/completions"] = (
                429, {"Retry-After": "3"}, {"error": {"message": "rate limit exceeded"}},
            )
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "test-key"})
            self._add_provider(registry, server)
            with self.assertRaises(AdapterError) as caught:
                registry.complete("unit-openai", ProviderRequest(
                    model="mock-chat-model", prompt="retry me",
                ))
            self.assertEqual(caught.exception.category, "rate_limit")
            self.assertEqual(caught.exception.status, 429)
            self.assertEqual(caught.exception.retry_after, 3.0)
            self.assertEqual(len([x for x in server.requests if x["method"] == "POST"]), 1)

    def test_incompatible_adapter_and_model_capabilities_are_rejected(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "test-key"})
            self._add_provider(registry, server, capabilities=("chat",))
            with self.assertRaises(ProviderPlatformError):
                registry.complete("unit-openai", ProviderRequest(
                    model="mock-chat-model", prompt="stream this",
                    required_capabilities=frozenset({"chat", "streaming"}),
                ))

    def test_custom_protocol_adapter_registers_lists_models_completes_and_cancels(self):
        adapter = ProtocolAdapterStub()
        registry = self._registry(
            adapters={"test-protocol": adapter},
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "custom-secret"}),
        )
        registry.add_provider(
            "custom-api", "Custom API", protocol="test-protocol",
            base_url="https://custom.example/v1", api_key_env="CUSTOM_API_KEY",
            billing_type="free",
        )
        registry.add_model(
            "custom-api", "test-reasoner", capabilities=("chat", "reasoning"),
        )
        self.assertEqual(registry.discover_models("custom-api"), ["test-reasoner"])
        response = registry.complete("custom-api", ProviderRequest(
            model="test-reasoner", prompt="reason", required_capabilities=frozenset({"chat", "reasoning"}),
        ))
        self.assertEqual(response.text, "custom protocol answer")
        self.assertTrue(registry.can_cancel("custom-api"))
        self.assertTrue(registry.cancel("custom-api", "req-custom"))
        self.assertEqual(adapter.calls, [
            ("list_models", "custom-api"), ("complete", "test-reasoner"), ("cancel", "req-custom"),
        ])

    def test_callable_secret_resolver_bridges_an_external_secret_store(self):
        calls = []
        def secret_store_get(name):
            calls.append(name)
            return "externally-managed-secret" if name == "UNIT_OPENAI_API_KEY" else None
        resolver = CallableSecretResolver(secret_store_get)
        self.assertEqual(resolver.resolve("UNIT_OPENAI_API_KEY"), "externally-managed-secret")
        self.assertEqual(calls, ["UNIT_OPENAI_API_KEY"])
        broken = CallableSecretResolver(
            lambda _name: (_ for _ in ()).throw(RuntimeError("private secret backend detail"))
        )
        self.assertIsNone(broken.resolve("UNIT_OPENAI_API_KEY"))

    def test_unknown_installed_protocol_does_not_break_catalogue_read(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "secret"})
            self._add_provider(registry, server)
            raw = json.loads(self.catalogue.read_text(encoding="utf-8"))
            raw["providers"]["unit-openai"]["protocol"] = "plugin-not-installed"
            for model in raw["providers"]["unit-openai"]["models"]:
                model["protocol"] = "plugin-not-installed"
            self.catalogue.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(self.catalogue, 0o600)
            missing = self._registry(keys={"UNIT_OPENAI_API_KEY": "secret"})
            listed = missing.providers()
            self.assertEqual(listed[0]["id"], "unit-openai")
            self.assertFalse(listed[0]["adapter_available"])
            self.assertEqual(missing.models("unit-openai")[0].model_id, "mock-chat-model")
            with self.assertRaises(ProviderPlatformError):
                missing.complete("unit-openai", ProviderRequest(
                    model="mock-chat-model", prompt="should not connect",
                ))

    def test_provider_and_model_can_be_reconfigured_without_replacing_catalogue(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "secret"})
            self._add_provider(registry, server)
            updated_provider = registry.update_provider(
                "unit-openai", label="Renamed Unit", billing_type="paid", allow_paid=True,
            )
            updated_model = registry.update_model(
                "unit-openai", "mock-chat-model",
                display_name="Renamed Model", context_window=16384,
                requests_per_minute=45, tokens_per_minute=50000,
            )
            self.assertEqual(updated_provider["label"], "Renamed Unit")
            self.assertEqual(updated_provider["billing_type"], "paid")
            self.assertTrue(updated_provider["allow_paid"])
            self.assertEqual(updated_model["display_name"], "Renamed Model")
            self.assertEqual(registry.model("unit-openai", "mock-chat-model").requests_per_minute, 45)

    def test_discovery_does_not_invent_model_capabilities_or_prices(self):
        with MockProviderServer() as server:
            registry = self._registry(keys={"UNIT_OPENAI_API_KEY": "test-key"})
            self._add_provider(registry, server)
            discovered = registry.discover_models("unit-openai")
            self.assertIn("mock-reasoner", discovered)
            self.assertNotIn("mock-reasoner", [m.model_id for m in registry.models("unit-openai")])
            self.assertIsNone(registry.model("unit-openai", "mock-chat-model").input_price_per_million)

    
    def test_environment_secret_resolver_resolves_named_key_and_authenticates_mock_request(self):
        secret_value = "environment-only-test-secret"
        with patch.dict(os.environ, {"UNIT_OPENAI_API_KEY": secret_value}):
            resolver = EnvironmentSecretResolver()
            self.assertEqual(resolver.resolve("UNIT_OPENAI_API_KEY"), secret_value)
            with MockProviderServer() as server:
                registry = self._registry(secret_resolver=resolver)
                self._add_provider(registry, server)
                response = registry.complete(
                    "unit-openai",
                    ProviderRequest(model="mock-chat-model", prompt="environment resolver test"),
                )
                self.assertEqual(response.text, "mock answer")
                post = [item for item in server.requests if item["method"] == "POST"][-1]
                self.assertEqual(post["authorization"], f"Bearer {secret_value}")
                persisted = self.catalogue.read_text(encoding="utf-8")
                self.assertNotIn(secret_value, persisted)
                self.assertEqual(
                    json.loads(persisted)["providers"]["unit-openai"]["api_key_env"],
                    "UNIT_OPENAI_API_KEY",
                )

    def test_callable_secret_resolver_is_used_by_provider_with_existing_store_callback(self):
        calls = []
        secret_value = "existing-secret-store-test-value"

        def secret_store_get(name):
            calls.append(name)
            return secret_value if name == "UNIT_OPENAI_API_KEY" else None

        resolver = CallableSecretResolver(secret_store_get)
        with MockProviderServer() as server:
            registry = self._registry(secret_resolver=resolver)
            self._add_provider(registry, server)
            response = registry.complete(
                "unit-openai",
                ProviderRequest(model="mock-chat-model", prompt="callable resolver test"),
            )
            self.assertEqual(response.text, "mock answer")
            post = [item for item in server.requests if item["method"] == "POST"][-1]
            self.assertEqual(post["authorization"], f"Bearer {secret_value}")
            self.assertEqual(calls, ["UNIT_OPENAI_API_KEY"])
            persisted = self.catalogue.read_text(encoding="utf-8")
            self.assertNotIn(secret_value, persisted)
            self.assertEqual(
                json.loads(persisted)["providers"]["unit-openai"]["api_key_env"],
                "UNIT_OPENAI_API_KEY",
            )

    def test_secret_resolver_exception_is_sanitized_without_leaking_backend_details(self):
        private_detail = "resolver-backend-private-secret-value"

        class BrokenResolver:
            def resolve(self, _secret_name):
                raise RuntimeError(private_detail)

        registry = self._registry(secret_resolver=BrokenResolver())
        with MockProviderServer() as server:
            self._add_provider(registry, server)

        with self.assertRaises(ProviderPlatformError) as caught:
            registry.complete(
                "unit-openai",
                ProviderRequest(model="mock-chat-model", prompt="resolver failure"),
            )
        self.assertIn("UNIT_OPENAI_API_KEY", str(caught.exception))
        self.assertNotIn(private_detail, str(caught.exception))

    def test_catalog_write_uses_private_atomic_replace_and_cleans_failed_temp_file(self):
        registry = self._registry()
        real_replace = os.replace
        replacements = []

        def inspect_replace(source, destination):
            source_path = Path(source)
            destination_path = Path(destination)
            self.assertEqual(destination_path, self.catalogue)
            self.assertEqual(source_path.parent, self.catalogue.parent)
            self.assertEqual(source_path.stat().st_mode & 0o777, 0o600)
            replacements.append((source_path, destination_path))
            real_replace(source, destination)

        with MockProviderServer() as server:
            with patch("ai_team.provider_platform.os.replace", side_effect=inspect_replace):
                self._add_provider(registry, server)
        self.assertEqual(len(replacements), 2)
        self.assertEqual(self.catalogue.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.catalogue.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.catalogue.parent.glob(".providers-*")), [])

        original = self.catalogue.read_bytes()
        with patch(
            "ai_team.provider_platform.os.replace",
            side_effect=OSError("simulated atomic replacement failure"),
        ):
            with self.assertRaises(OSError):
                registry.add_model("unit-openai", "must-not-persist")
        self.assertEqual(self.catalogue.read_bytes(), original)
        self.assertEqual(list(self.catalogue.parent.glob(".providers-*")), [])

    def test_catalog_rejects_missing_or_invalid_api_key_environment_reference(self):
        with MockProviderServer() as server:
            registry = self._registry()
            self._add_provider(registry, server)

        data = json.loads(self.catalogue.read_text(encoding="utf-8"))
        del data["providers"]["unit-openai"]["api_key_env"]
        self.catalogue.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(self.catalogue, 0o600)
        corrupted = self.catalogue.read_bytes()

        with self.assertRaises(ProviderPlatformError):
            self._registry().provider("unit-openai")
        self.assertEqual(self.catalogue.read_bytes(), corrupted)



if __name__ == "__main__":
    unittest.main()
