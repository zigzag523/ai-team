from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import router_diagnostics as diagnostics
from ai_team.supervisor import format_autonomy_report


class SafeError(Exception):
    category = "quota_exhausted"
    status = 429
    provider_code = "insufficient_quota"
    uncertain_result = False
    retry_after = 120


class TaskRouterDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {
            "XDG_STATE_HOME": self.temp.name,
            "XDG_CONFIG_HOME": str(Path(self.temp.name) / "config"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_task_specific_router_error_history_is_preserved_and_filterable(self):
        diagnostics.record_router_error(
            SafeError(), provider="gemini", model="flash-model",
            role="planner", task_id="0123456789", phase="plan",
        )
        diagnostics.record_router_error(
            SafeError(), provider="openrouter", model="free-model",
            role="coder", task_id="9876543210", phase="execute",
        )
        rows = diagnostics.read_errors(task_id="0123456789")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["provider"], "gemini")
        self.assertEqual(rows[0]["model"], "flash-model")
        self.assertEqual(rows[0]["role"], "planner")
        self.assertEqual(rows[0]["phase"], "plan")
        self.assertEqual(rows[0]["error_category"], "quota_exhausted")

    def test_task_id_reaches_error_journal_from_model_router_generation(self):
        from llm_router import BudgetLedger, ModelRouter, default_config
        from ai_team.provider_platform import (
            AdapterError, MappingSecretResolver, ProviderAdapter, ProviderRegistry,
        )

        class FailingFreeAdapter(ProviderAdapter):
            protocol = "test-router-failure"

            def list_models(self, provider, api_key, opener, timeout):
                return ["mock-model"]

            def complete(self, provider, api_key, request, opener, model):
                raise AdapterError(
                    "private provider message is not stored",
                    category="invalid_request", status=400,
                    provider_code="invalid_request",
                )

        adapter = FailingFreeAdapter()
        registry = ProviderRegistry(
            catalog_path=Path(self.temp.name) / "providers.json",
            adapters={adapter.protocol: adapter},
            secret_resolver=MappingSecretResolver({"TEST_ROUTER_KEY": "dummy-only"}),
            load_entry_points=False,
        )
        registry.add_provider(
            "diag-test", "Diagnostics test", protocol=adapter.protocol,
            base_url="https://provider.invalid/v1", api_key_env="TEST_ROUTER_KEY",
            billing_type="free",
        )
        registry.add_model("diag-test", "mock-model", capabilities=("chat",))
        config = default_config()
        config["roles"]["general"] = [
            {"provider": "diag-test", "model": "mock-model"},
        ]
        router = ModelRouter(
            config=config, keys={}, provider_registry=registry,
            ledger=BudgetLedger(Path(self.temp.name) / "ledger.json"),
        )
        with self.assertRaises(RuntimeError):
            router.generate("general", "safe stub prompt", task_id="112233aabb")
        records = diagnostics.read_errors(task_id="112233aabb")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["provider"], "diag-test")
        self.assertEqual(records[0]["model"], "mock-model")
        self.assertEqual(records[0]["role"], "general")
        self.assertEqual(records[0]["task_id"], "112233aabb")
        self.assertEqual(records[0]["phase"], "provider_completion")

    def test_uncertain_completion_never_falls_back_to_the_next_configured_route(self):
        from llm_router import BudgetLedger, ModelRouter, default_config
        from ai_team.provider_platform import (
            AdapterError, MappingSecretResolver, ProviderAdapter, ProviderRegistry,
            ProviderResponse,
        )

        class UncertainAdapter(ProviderAdapter):
            protocol = "test-uncertain"

            def __init__(self):
                self.calls = 0

            def list_models(self, provider, api_key, opener, timeout):
                return ["uncertain-model"]

            def complete(self, provider, api_key, request, opener, model):
                self.calls += 1
                raise AdapterError(
                    "ambiguous remote result",
                    category="transient", status=503, transient=True,
                    uncertain_result=True,
                )

        class SuccessAdapter(ProviderAdapter):
            protocol = "test-must-not-run"

            def __init__(self):
                self.calls = 0

            def list_models(self, provider, api_key, opener, timeout):
                return ["success-model"]

            def complete(self, provider, api_key, request, opener, model):
                self.calls += 1
                return ProviderResponse("should not be reached")

        first, second = UncertainAdapter(), SuccessAdapter()
        registry = ProviderRegistry(
            catalog_path=Path(self.temp.name) / "uncertain-providers.json",
            adapters={
                first.protocol: first,
                second.protocol: second,
            },
            secret_resolver=MappingSecretResolver({
                "UNCERTAIN_KEY": "dummy-only",
                "SUCCESS_KEY": "dummy-only",
            }),
            load_entry_points=False,
        )
        registry.add_provider(
            "uncertain-provider", "Uncertain", protocol=first.protocol,
            base_url="https://uncertain.invalid/v1", api_key_env="UNCERTAIN_KEY",
            billing_type="free",
        )
        registry.add_model("uncertain-provider", "uncertain-model", capabilities=("chat",))
        registry.add_provider(
            "backup-provider", "Backup", protocol=second.protocol,
            base_url="https://backup.invalid/v1", api_key_env="SUCCESS_KEY",
            billing_type="free",
        )
        registry.add_model("backup-provider", "success-model", capabilities=("chat",))
        config = default_config()
        config["roles"]["general"] = [
            {"provider": "uncertain-provider", "model": "uncertain-model"},
            {"provider": "backup-provider", "model": "success-model"},
        ]
        router = ModelRouter(
            config=config, keys={}, provider_registry=registry,
            ledger=BudgetLedger(Path(self.temp.name) / "uncertain-ledger.json"),
        )
        with self.assertRaises(Exception):
            router.generate("general", "stub prompt", task_id="aabbcc1122")
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 0)
        rows = diagnostics.read_errors(task_id="aabbcc1122")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["certainty"], "uncertain")
        self.assertFalse(rows[0]["retry_allowed"])

    def test_supervisor_distinguishes_unprobed_and_failed_provider_without_live_probe(self):
        providers = [
            {"provider": "gemini", "state": "not_probed", "last_error": None},
            {
                "provider": "openrouter", "state": "failed_recently",
                "last_error": "rate_limit", "last_error_model": "free-model",
            },
        ]
        with patch(
            "ai_team.router_diagnostics.provider_status_snapshot",
            return_value=providers,
        ):
            report = format_autonomy_report({
                "supervisor": {"alive": True, "pid": 123},
                "desired": "running",
                "components": {},
                "tasks": {},
                "active_processes": 1,
                "intervention_required": False,
            })
        self.assertIn("gemini: не проверялся", report)
        self.assertIn("openrouter: недавний отказ", report)
        self.assertIn("rate_limit", report)
        self.assertIn("Наличие API-ключа", report)


if __name__ == "__main__":
    unittest.main()
