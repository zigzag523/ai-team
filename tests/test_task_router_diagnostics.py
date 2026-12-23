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

    def test_orchestrator_dispatcher_and_telegram_preserve_structured_task_diagnostic(self):
        import importlib.util
        import json
        import sys
        import types

        from ai_team.dispatcher import Dispatcher
        from ai_team.router_errors import RouterTransientError
        from ai_team.runtime_monitor import EventStore
        from ai_team.task_store import TaskStore
        from ai_team.telegram_controller import (
            _router_event_diagnostic_detail, task_summary,
        )

        root = Path(self.temp.name) / "project"
        root.mkdir()
        config_home = Path(self.temp.name) / "config"
        state_home = Path(self.temp.name) / "state"
        policy_dir = config_home / "ai-team"
        policy_dir.mkdir(parents=True)
        task_id = "a1b2c3d4e5"
        routes = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "openrouter/free"},
        ]
        (policy_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": routes},
        }), encoding="utf-8")
        config = {
            "roles": {"planner": routes},
            "limits": {"max_output_tokens": 1200, "max_fallbacks": 1},
            "paid_roles": [],
        }
        calls = []

        class FakeRouter:
            def __init__(self, config):
                self.config = config

            def generate(
                self, role, prompt, system=None, max_output_tokens=None,
                *, allow_paid=False, messages=None, tools=None, task_id=None,
            ):
                route = self.config["roles"][role][0]
                calls.append(route["provider"])
                error = RouterTransientError(
                    provider=route["provider"], model=route["model"],
                    status=503, uncertain_result=True,
                    provider_code="upstream_unavailable",
                    error_type="ServiceUnavailable",
                )
                diagnostics.record_router_error(
                    error, provider=route["provider"], model=route["model"],
                    role=role, task_id=task_id, phase="provider_completion",
                )
                raise error

        fake_router_module = types.ModuleType("llm_router")
        fake_router_module.ModelRouter = FakeRouter
        fake_router_module.load_config = lambda: config
        orchestrator_path = (
            Path(__file__).resolve().parents[1]
            / ".codex" / "tools" / "ai_team_orchestrator.py"
        )
        spec = importlib.util.spec_from_file_location(
            "diagnostics_test_orchestrator", orchestrator_path,
        )
        orchestrator = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(orchestrator)

        with patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(config_home),
            "XDG_STATE_HOME": str(state_home),
        }), patch.dict(sys.modules, {"llm_router": fake_router_module}), \
             patch("ai_team.router_budget.reserve_router_budget", return_value=object()), \
             patch("ai_team.router_budget.settle_router_budget"):
            with self.assertRaises(orchestrator.RouterPausedError):
                orchestrator._router_generate(
                    root, "planner", "safe test prompt", "system", 256,
                    task_id=task_id,
                )

            self.assertEqual(calls, ["gemini"],
                             "uncertain provider result must never fall back")
            rows = diagnostics.read_errors(task_id=task_id)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["provider"], "gemini")
            self.assertEqual(rows[0]["task_id"], task_id)
            self.assertEqual(rows[0]["error_category"], "provider_5xx")
            self.assertEqual(rows[0]["certainty"], "uncertain")
            self.assertFalse(rows[0]["retry_allowed"])

            journal = EventStore(TaskStore(root).directory / "runtime")
            failed = [
                event for event in journal.tail(20)
                if event.get("type") == "router.failed"
                and event.get("task_id") == task_id
            ]
            self.assertEqual(len(failed), 1)
            diagnostic = failed[0]["payload"]["diagnostic"]
            self.assertEqual(diagnostic["task_id"], task_id)
            self.assertEqual(diagnostic["provider"], "gemini")
            self.assertEqual(diagnostic["error_category"], "provider_5xx")
            self.assertEqual(diagnostic["certainty"], "uncertain")
            self.assertFalse(diagnostic["retry_allowed"])

            summary = task_summary({
                "id": task_id, "title": "Diagnostics task",
                "status": "router_paused",
            })
            self.assertIn("Диагностика Router", summary)
            self.assertIn("[provider_5xx]", summary)

            class CapturingNotifier:
                def __init__(self):
                    self.messages = []

                def send(self, event, message, min_interval=None):
                    self.messages.append((event, message))

            notifier = CapturingNotifier()
            dispatcher = Dispatcher(root, notifier=notifier, runner=lambda args, timeout: 0)
            dispatcher._notify_pause_once({
                "id": task_id, "title": "Diagnostics task",
                "status": "router_paused",
            })
            self.assertEqual(len(notifier.messages), 1)
            self.assertIn("[provider_5xx]", notifier.messages[0][1])
            self.assertIn("certainty=uncertain", notifier.messages[0][1])

            telegram_detail = _router_event_diagnostic_detail(failed[0]["payload"])
            self.assertIn("gemini/gemini-3.5-flash-lite", telegram_detail)
            self.assertIn("[provider_5xx]", telegram_detail)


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
