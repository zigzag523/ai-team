from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ai_team import router_diagnostics as diagnostics


class FakeProviderError(Exception):
    def __init__(self, *, category=None, status=None, provider_code=None,
                 error_type=None, uncertain_result=False, retry_after=None,
                 finish_reason=None, request_id=None, generation_id=None,
                 not_sent=False, transient=False):
        super().__init__("MESSAGE-MUST-NEVER-BE-PERSISTED")
        self.category = category
        self.status = status
        self.provider_code = provider_code
        self.error_type = error_type
        self.uncertain_result = uncertain_result
        self.retry_after = retry_after
        self.finish_reason = finish_reason
        self.request_id = request_id
        self.generation_id = generation_id
        self.not_sent = not_sent
        self.transient = transient


class UniversalRouterDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": self.temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_classifies_provider_failures_without_collapsing_known_causes(self):
        cases = [
            (FakeProviderError(status=401), "invalid_api_key"),
            (FakeProviderError(status=403), "insufficient_permissions"),
            (FakeProviderError(status=403, provider_code="billing_required"), "billing_required"),
            (FakeProviderError(status=404), "model_not_found"),
            (FakeProviderError(status=402), "billing_required"),
            (FakeProviderError(status=429), "rate_limit"),
            (FakeProviderError(status=429, category="billing"), "billing_required"),
            (FakeProviderError(status=429, category="quota"), "quota_exhausted"),
            (FakeProviderError(status=429, provider_code="insufficient_quota"), "quota_exhausted"),
            (FakeProviderError(status=503), "provider_5xx"),
            (FakeProviderError(category="network"), "network_error"),
            (FakeProviderError(error_type="TimeoutError"), "timeout"),
            (FakeProviderError(error_type="SSLError"), "tls_ssl_error"),
            (FakeProviderError(category="malformed_json"), "malformed_json"),
            (FakeProviderError(category="empty_response"), "empty_response"),
            (FakeProviderError(category="missing_choices"), "missing_choices"),
            (FakeProviderError(category="encoding_error"), "encoding_error"),
            (FakeProviderError(category="incompatible_model"), "unsupported_format"),
            (FakeProviderError(category="content_filter"), "content_safety_block"),
            (FakeProviderError(provider_code="model_unavailable"), "model_unavailable"),
            (FakeProviderError(category="vendor_specific_unmapped"), "unknown_error"),
        ]
        for error, expected in cases:
            with self.subTest(expected=expected):
                record = diagnostics.normalize_error(
                    error, provider="mock", model="mock-model",
                    role="tester", task_id="0123456789", phase="complete",
                )
                self.assertEqual(record["error_category"], expected)
                self.assertTrue(record["description"])

    def test_all_router_roles_are_retained_as_supplied_metadata(self):
        from llm_router import ROLES

        for role in ROLES:
            with self.subTest(role=role):
                record = diagnostics.normalize_error(
                    FakeProviderError(category="unknown_error"), role=role,
                )
                self.assertEqual(record["role"], role)

    def test_quota_exhaustion_is_not_marked_as_retryable_rate_limit(self):
        record = diagnostics.normalize_error(
            FakeProviderError(
                status=429, category="quota_exhausted",
                provider_code="insufficient_quota",
            ),
        )
        self.assertEqual(record["error_category"], "quota_exhausted")
        self.assertFalse(record["retry_allowed"])

    def test_cli_keeps_legacy_budget_ledger_errors_readable(self):
        import llm_router

        class LegacyLedger:
            def summary(self):
                return {"errors": [{
                    "at": "2026-12-22T12:00:00Z",
                    "provider": "gemini",
                    "model": "legacy-model",
                    "status": 401,
                    "role": "planner",
                    "project_id": "old-project",
                    "task_id": "old-task",
                    "category": "auth_failed",
                }]}

        output = io.StringIO()
        args = argparse.Namespace(
            provider=None, model=None, role="planner",
            task_id="old-task", limit=10,
        )
        with patch.object(llm_router, "BudgetLedger", return_value=LegacyLedger()):
            with redirect_stdout(output):
                self.assertEqual(llm_router.show_errors(args), 0)
        self.assertIn("Legacy budget-ledger errors", output.getvalue())
        self.assertIn("gemini/legacy-model", output.getvalue())
        self.assertIn("HTTP 401", output.getvalue())

    def test_missing_provider_metadata_is_null_not_invented(self):
        record = diagnostics.normalize_error(
            FakeProviderError(), role="general", task_id="0123456789",
        )
        for field in (
            "provider", "model", "request_id", "generation_id", "phase",
            "http_status", "provider_code", "error_type", "retry_after",
            "finish_reason",
        ):
            self.assertIsNone(record[field], field)
        self.assertEqual(record["certainty"], "unknown")
        self.assertFalse(record["retry_allowed"])

    def test_request_id_and_generation_id_are_not_inferred_from_each_other(self):
        request_only = diagnostics.normalize_error(
            FakeProviderError(request_id="request-abc"),
        )
        generation_only = diagnostics.normalize_error(
            FakeProviderError(generation_id="generation-xyz"),
        )
        self.assertEqual(request_only["request_id"], "request-abc")
        self.assertIsNone(request_only["generation_id"])
        self.assertEqual(generation_only["generation_id"], "generation-xyz")
        self.assertIsNone(generation_only["request_id"])

    def test_proven_pre_send_network_failure_is_certain_without_status(self):
        error = FakeProviderError(
            category="network", transient=True, uncertain_result=False,
        )
        record = diagnostics.normalize_error(error)
        self.assertIsNone(record["http_status"])
        self.assertEqual(record["certainty"], "certain")
        self.assertTrue(record["retry_allowed"])

    def test_invalid_filter_does_not_fall_back_to_unfiltered_history(self):
        diagnostics.record_router_error(
            FakeProviderError(status=429), provider="gemini",
            model="model-a", role="coder", task_id="0011223344",
        )
        self.assertEqual(
            diagnostics.read_errors(task_id="x" * 200),
            [],
        )

    def test_explicit_safety_block_is_certain_but_non_retryable(self):
        record = diagnostics.normalize_error(
            FakeProviderError(
                category="content_filter", uncertain_result=True,
                finish_reason="content_filter",
            ),
        )
        self.assertEqual(record["error_category"], "content_safety_block")
        self.assertEqual(record["certainty"], "certain")
        self.assertFalse(record["retry_allowed"])

    def test_uncertain_result_is_never_marked_retryable(self):
        record = diagnostics.normalize_error(
            FakeProviderError(status=503, uncertain_result=True, retry_after=3),
        )
        self.assertEqual(record["certainty"], "uncertain")
        self.assertFalse(record["retry_allowed"])
        self.assertEqual(record["retry_after"], 3.0)

    def test_certain_429_preserves_retry_after_and_retry_permission(self):
        record = diagnostics.normalize_error(
            FakeProviderError(status=429, category="rate_limit", retry_after=12),
        )
        self.assertEqual(record["certainty"], "certain")
        self.assertEqual(record["retry_after"], 12.0)
        self.assertTrue(record["retry_allowed"])

    def test_record_is_allowlisted_and_does_not_store_message_prompt_or_secret(self):
        error = FakeProviderError(
            status=401, provider_code="AIza123456789012345678901234567890123456",
            error_type="AuthenticationError",
        )
        record = diagnostics.record_router_error(
            error, provider="gemini", model="mock-model",
            role="planner", task_id="0123456789", phase="provider_completion",
        )
        path = diagnostics.diagnostics_path()
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn("MESSAGE-MUST-NEVER-BE-PERSISTED", raw)
        self.assertNotIn("AIza123456789012345678901234567890123456", raw)
        self.assertNotIn("prompt", raw.lower())
        self.assertEqual(record["error_category"], "invalid_api_key")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)

    def test_filters_and_bounds_history_by_provider_model_role_task(self):
        for index in range(5):
            diagnostics.record_router_error(
                FakeProviderError(status=429, category="rate_limit"),
                provider="gemini" if index % 2 == 0 else "openrouter",
                model=f"model-{index % 2}",
                role="coder", task_id=f"000000000{index}",
            )
        filtered = diagnostics.read_errors(
            provider="gemini", role="coder", limit=2,
        )
        self.assertEqual(len(filtered), 2)
        self.assertTrue(all(item["provider"] == "gemini" for item in filtered))
        task = diagnostics.read_errors(task_id="0000000003")
        self.assertEqual(len(task), 1)
        self.assertEqual(task[0]["provider"], "openrouter")

    def test_record_sanitizer_drops_unknown_sensitive_fields_and_rejects_retry_claim(self):
        item = diagnostics.normalize_error(FakeProviderError(status=503, uncertain_result=True))
        item.update({
            "prompt": "private prompt",
            "response_body": "raw provider payload",
            "authorization": "Bearer do-not-store",
            "retry_allowed": True,
        })
        safe = diagnostics.sanitize_record(item)
        self.assertNotIn("prompt", safe)
        self.assertNotIn("response_body", safe)
        self.assertNotIn("authorization", safe)
        self.assertFalse(safe["retry_allowed"])

    def test_corrupt_or_oversized_history_is_not_overwritten(self):
        path = diagnostics.diagnostics_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(diagnostics.read_errors(), [])
        record = diagnostics.normalize_error(FakeProviderError())
        self.assertFalse(diagnostics.record_error(record))
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_old_router_task_records_need_no_new_task_schema_fields(self):
        # Diagnostics are stored out-of-band and keyed by task_id, so schema-v1
        # TaskStore records from earlier releases remain unchanged/readable.
        from ai_team.task_store import TaskStore

        root = Path(self.temp.name) / "project"
        root.mkdir()
        store = TaskStore(root)
        old = store.create("Legacy task", "A safe task", [])
        self.assertNotIn("router_diagnostics", old)
        self.assertEqual(store.load(old["id"])["id"], old["id"])


if __name__ == "__main__":
    unittest.main()
