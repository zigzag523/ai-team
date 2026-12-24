"""GPT-3 NIGHT-GPT3-ROUTER-001 regression tests (Issue #77).

Offline only: fake transports/fixtures, no network, no provider calls.
These tests cover reproducible Router defects fixed in:
  llm_router.py, ai_team/router_budget.py, ai_team/router_cooldowns.py,
  ai_team/router_errors.py (ai_team/router_policy.py is exercised read-only).
New file; existing GPT-4 test files are intentionally not modified.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.error
import io
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import llm_router
from ai_team import router_budget as budget
from ai_team import router_cooldowns as cooldowns
from ai_team import router_errors
from ai_team.provider_platform import ProviderRegistry
from ai_team.router_policy import (
    RouterPolicyError, confirmed_free_route, restrict_router_config,
)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode("utf-8")

    def read(self, _limit=-1):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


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


class RouterBudgetRegressionTests(_EnvCase):
    def test_repeated_settle_does_not_change_budget_twice(self):
        ticket = budget.reserve_router_budget(100, 50, 2)
        budget.settle_router_budget(ticket, 120, 1)
        first = budget.router_budget_status()
        budget.settle_router_budget(ticket, 120, 1)
        self.assertEqual(budget.router_budget_status(), first)
        self.assertIn("токенов: 120/", first)
        self.assertIn("Попытки: 1/", first)

    def test_repeated_release_is_idempotent_and_preserves_other_reservation(self):
        first = budget.reserve_router_budget(100, 50, 1)
        budget.reserve_router_budget(100, 50, 1)
        budget.release_router_budget(first, not_sent=True)
        after_once = budget.router_budget_status()
        budget.release_router_budget(first, not_sent=True)
        self.assertEqual(budget.router_budget_status(), after_once)
        self.assertIn("Попытки: 1/", after_once)
        self.assertIn("токенов: 150/", after_once)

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

    def test_unknown_usage_settle_retains_reservation_and_closes_ticket(self):
        ticket = budget.reserve_router_budget(100, 50, 2)
        budget.settle_router_budget(ticket, None, 2)
        self.assertIn("токенов: 300/", budget.router_budget_status())
        budget.settle_router_budget(ticket, 10, 1)
        self.assertIn("токенов: 300/", budget.router_budget_status())

    def test_reserve_rejects_bool_float_nonfinite_and_negative(self):
        bad_values = (True, 1.5, float("nan"), float("inf"), -1, 0, "10", None)
        for bad in bad_values:
            with self.subTest(value=repr(bad)):
                with self.assertRaises(ValueError):
                    budget.reserve_router_budget(bad, 10, 1)
                with self.assertRaises(ValueError):
                    budget.reserve_router_budget(10, bad, 1)
                with self.assertRaises(ValueError):
                    budget.reserve_router_budget(10, 10, bad)
        with self.assertRaises(ValueError):
            budget.reserve_router_budget(10, 10, 10_000)

    def test_settle_rejects_bool_float_nonfinite_and_negative(self):
        ticket = budget.reserve_router_budget(100, 50, 2)
        for bad in (True, 1.5, float("nan"), float("inf"), -5, "7", None):
            if bad is None:
                budget.settle_router_budget(ticket, None, 2)
                continue
            with self.subTest(value=repr(bad)):
                with self.assertRaises(ValueError):
                    budget.settle_router_budget(ticket, bad, 1)
        self.assertIn("токенов: 300/", budget.router_budget_status())

    def test_ticket_without_id_or_inconsistent_totals_is_rejected(self):
        with self.assertRaises(ValueError):
            budget.settle_router_budget(
                {"day": "2026-01-01", "reserved_tokens": 10,
                 "per_attempt_tokens": 10, "reserved_attempts": 1}, 5, 1)
        forged = {
            "id": "a" * 32, "day": "2026-01-01", "reserved_tokens": 1_000_000,
            "per_attempt_tokens": 10, "reserved_attempts": 1,
        }
        with self.assertRaises(ValueError):
            budget.settle_router_budget(forged, 5, 1)

    def test_corrupt_or_nonfinite_state_fails_closed(self):
        target = self.root / "state" / "ai-team" / "ai-team-router-budget.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        for content in (
            '{"schema_version":1,"days":{"2026-01-01":{"requests":1,"tokens":NaN}}}',
            '{"schema_version":1,"days":{"2026-01-01":{"requests":1,"tokens":Infinity}}}',
            '{"schema_version":1,"days":{"2026-01-01":{"requests":-5,"tokens":10}}}',
            '{"schema_version":1,"days":{"2026-01-01":{"requests":true,"tokens":10}}}',
            '{"schema_version":1,"days":{"2026-01-01":{"requests":1,"tokens":"10"}}}',
        ):
            with self.subTest(content=content):
                target.write_text(content, encoding="utf-8")
                with self.assertRaises(budget.RouterBudgetError):
                    budget.reserve_router_budget(1, 1, 1)
                with self.assertRaises(budget.RouterBudgetError):
                    budget.router_budget_status()


class BudgetLedgerRegressionTests(_EnvCase):
    def _ledger(self):
        return llm_router.BudgetLedger(self.root / "usage.json")

    def test_state_directory_symlink_fails_closed(self):
        state_dir = self.root / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        real = self.root / "elsewhere"
        real.mkdir()
        (state_dir / "ai-team").symlink_to(real, target_is_directory=True)
        ledger = llm_router.BudgetLedger(state_dir / "ai-team" / "usage.json")
        with self.assertRaises(RuntimeError):
            ledger.reserve(10, llm_router.default_config()["limits"])
        self.assertEqual(list(real.iterdir()), [])

    def test_settle_rejects_negative_oversized_and_nonfinite_cost(self):
        ledger = self._ledger()
        limits = llm_router.default_config()["limits"]
        ticket = ledger.reserve(10, limits, cost_estimate_usd=1.0, daily_budget_usd=100.0)
        for bad in (-50.0, 1_000_001.0, float("nan"), float("inf"), True, "1.0", 1e30):
            with self.subTest(value=repr(bad)):
                with self.assertRaises(ValueError):
                    ledger.settle(ticket, 5, "success", actual_cost_usd=bad)
        summary = ledger.summary()
        self.assertEqual(summary["used_cost_usd"], 0.0)
        self.assertEqual(summary["reserved_cost_usd"], 1.0)
        self.assertEqual(summary["used_tokens"], 0)

    def test_settle_rejects_bool_float_nonfinite_and_negative_tokens(self):
        ledger = self._ledger()
        limits = llm_router.default_config()["limits"]
        ticket = ledger.reserve(10, limits)
        for bad in (True, -1, 1.9, float("nan"), float("inf")):
            with self.subTest(value=repr(bad)):
                with self.assertRaises(ValueError):
                    ledger.settle(ticket, bad, "success")
        summary = ledger.summary()
        self.assertEqual(summary["used_tokens"], 0)
        self.assertEqual(summary["reserved_tokens"], 10)

    def test_ledger_prunes_old_days_to_bound_file_growth(self):
        from datetime import datetime, timedelta, timezone

        today = datetime.now(timezone.utc).date()
        days = {}
        for offset in range(12, 0, -1):
            days[(today - timedelta(days=offset)).isoformat()] = {
                "requests": 1, "used_tokens": 0, "reserved_tokens": 0,
                "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": [],
            }
        target = self.root / "usage.json"
        target.write_text(json.dumps(days), encoding="utf-8")
        ledger = self._ledger()
        ledger.reserve(5, llm_router.default_config()["limits"])
        stored = json.loads(target.read_text(encoding="utf-8"))
        self.assertLessEqual(len(stored), 7)
        self.assertIn(llm_router.today_key(), stored)

    def test_ledger_release_requires_explicit_not_sent_proof(self):
        ledger = self._ledger()
        limits = llm_router.default_config()["limits"]
        ticket = ledger.reserve(10, limits)
        with self.assertRaises(ValueError):
            ledger.release(ticket)
        with self.assertRaises(ValueError):
            ledger.release(ticket, "failed")
        self.assertEqual(ledger.summary()["reserved_tokens"], 10)
        ledger.release(ticket, "not_sent")
        self.assertEqual(ledger.summary()["reserved_tokens"], 0)

    def test_reserve_rejects_bool_float_negative_and_nonfinite_estimate(self):
        ledger = self._ledger()
        limits = llm_router.default_config()["limits"]
        for bad in (True, -5, 0, 1.5, float("nan"), float("inf"), 10**15):
            with self.subTest(value=repr(bad)):
                with self.assertRaises(ValueError):
                    ledger.reserve(bad, limits)
        self.assertEqual(ledger.summary()["reserved_tokens"], 0)

    def test_corrupt_persisted_ledger_fails_closed(self):
        day = llm_router.today_key()
        target = self.root / "usage.json"
        payloads = (
            {day: {"requests": 0, "used_tokens": -1_000_000, "reserved_tokens": 0,
                   "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": []}},
            {day: {"requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                   "used_cost_usd": float("nan"), "reserved_cost_usd": 0.0, "events": []}},
            {day: {"requests": 0, "used_tokens": 5.0, "reserved_tokens": 0,
                   "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": []}},
            {day: {"requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                   "used_cost_usd": 0.0, "reserved_cost_usd": 0.0,
                   "events": [{"id": "x", "reserved_tokens": -10}]}},
        )
        limits = dict(llm_router.default_config()["limits"], daily_token_limit=100)
        for index, payload in enumerate(payloads):
            with self.subTest(index=index):
                target.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    self._ledger().reserve(5, limits)


class RouterConstructionRegressionTests(_EnvCase):
    def test_explicit_empty_config_does_not_fall_back_to_disk_config(self):
        config_dir = self.root / "config" / "ai-team"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "router.json").write_text(json.dumps({
            "schema_version": 1,
            "roles": {"general": [{"provider": "openrouter", "model": "openrouter/free"}]},
            "paid_roles": [],
        }), encoding="utf-8")
        router = llm_router.ModelRouter(
            config={}, keys={}, ledger=llm_router.BudgetLedger(self.root / "usage.json"))
        self.assertEqual(router.config, {})


class ProviderErrorRetryAfterRegressionTests(unittest.TestCase):
    def test_provider_error_retry_after_is_sanitized(self):
        cases = {
            float("inf"): None,
            float("nan"): None,
            -5: None,
            True: None,
            "12": None,
            10**9: cooldowns.MAX_BACKOFF_SECONDS * 1.0,
            5: 5.0,
        }
        for value, expected in cases.items():
            with self.subTest(value=repr(value)):
                error = llm_router.ProviderError(
                    "OpenRouter", "rate limited", True, 429, value, "rate_limited")
                self.assertEqual(error.retry_after, expected)


class RetryAfterTransportRegressionTests(_EnvCase):
    def test_infinite_retry_after_header_still_records_cooldown(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            raise urllib.error.HTTPError(
                request.full_url, 429, "Too Many Requests",
                {"Retry-After": "inf"}, io.BytesIO(b'{"error":"rate limit"}'),
            )

        router = self.router(
            [{"provider": "openrouter", "model": "openrouter/free"}],
            opener=opener,
        )
        with self.assertRaises(llm_router.RouterRateLimitError) as caught:
            router.generate("general", "hello")
        self.assertEqual(caught.exception.status, 429)
        retry_at = cooldowns.route_retry_at("openrouter", "openrouter/free")
        self.assertIsNotNone(retry_at)
        self.assertIn("openrouter/openrouter/free", cooldowns.cooldown_status())

        # Second call must be blocked by the recorded cooldown, not sent again.
        calls.clear()
        router.opener = lambda request, timeout=None: calls.append(request) or _FakeResponse({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
        with self.assertRaises(llm_router.RouterRateLimitError):
            router.generate("general", "hello")
        self.assertEqual(calls, [])


class LegacyMessageContractRegressionTests(_EnvCase):
    def _openrouter_opener(self, captured):
        def opener(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return _FakeResponse({
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            })
        return opener

    def _gemini_opener(self, captured):
        def opener(request, timeout=None):
            captured.append(json.loads(request.data.decode("utf-8")))
            return _FakeResponse({
                "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2,
                                  "totalTokenCount": 7},
            })
        return opener

    def test_openrouter_legacy_route_receives_unified_messages(self):
        captured = []
        router = self.router(
            [{"provider": "openrouter", "model": "openrouter/free"}],
            opener=self._openrouter_opener(captured),
        )
        messages = [
            {"role": "developer", "content": "system rule"},
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "follow up"},
        ]
        result = router.generate("general", "", messages=messages)
        self.assertEqual(result.text, "ok")
        self.assertEqual(captured[0]["messages"], [
            {"role": "system", "content": "system rule"},
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "follow up"},
        ])

    def test_gemini_legacy_route_receives_contents_and_system_instruction(self):
        captured = []
        router = self.router(
            [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
            opener=self._gemini_opener(captured),
        )
        messages = [
            {"role": "developer", "content": "system rule"},
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "follow up"},
        ]
        result = router.generate("general", "", system="ignored when messages given",
                                  messages=messages)
        self.assertEqual(result.text, "ok")
        body = captured[0]
        self.assertEqual(body["contents"], [
            {"role": "user", "parts": [{"text": "first question"}]},
            {"role": "model", "parts": [{"text": "first answer"}]},
            {"role": "user", "parts": [{"text": "follow up"}]},
        ])
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "system rule"}]})

    def test_prompt_secret_is_scanned_even_when_messages_are_present(self):
        captured = []
        router = self.router(
            [{"provider": "openrouter", "model": "openrouter/free"}],
            opener=self._openrouter_opener(captured),
        )
        secret = "sk-" + "A" * 32
        with self.assertRaises(ValueError):
            router.generate(
                "general", secret,
                messages=[{"role": "user", "content": "benign"}],
            )
        self.assertEqual(captured, [])

    def test_tool_message_is_rejected_for_legacy_routes_before_send(self):
        captured = []
        router = self.router(
            [{"provider": "openrouter", "model": "openrouter/free"}],
            opener=self._openrouter_opener(captured),
        )
        with self.assertRaises(router_errors.RouterConfigError):
            router.generate("general", "", messages=[
                {"role": "user", "content": "hi"},
                {"role": "tool", "content": "tool output"},
            ])
        self.assertEqual(captured, [])

    def test_system_only_messages_are_rejected_for_legacy_routes(self):
        captured = []
        router = self.router(
            [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
            opener=self._gemini_opener(captured),
        )
        with self.assertRaises(router_errors.RouterConfigError):
            router.generate("general", "", messages=[
                {"role": "system", "content": "only system"},
            ])
        self.assertEqual(captured, [])

    def test_prompt_shortcut_still_uses_system_and_user_message(self):
        captured = []
        router = self.router(
            [{"provider": "openrouter", "model": "openrouter/free"}],
            opener=self._openrouter_opener(captured),
        )
        router.generate("general", "hello", system="rules")
        self.assertEqual(captured[0]["messages"], [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "hello"},
        ])


class UncertainAndBillingRegressionTests(_EnvCase):
    def test_timeout_is_uncertain_holds_reservation_and_never_falls_back(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            raise TimeoutError("timed out")

        router = self.router(
            [
                {"provider": "openrouter", "model": "openrouter/free"},
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            ],
            opener=opener, max_fallbacks=1, retry_attempts=1,
        )
        with self.assertRaises(llm_router.ProviderError) as caught:
            router.generate("general", "hello")
        self.assertTrue(caught.exception.uncertain_result)
        self.assertEqual(len(calls), 1, "uncertain result must not retry/fallback")
        summary = router.ledger.summary()
        self.assertEqual(summary["used_tokens"], 0)
        self.assertGreater(summary["reserved_tokens"], 0)
        self.assertTrue(summary["events"][0].get("reservation_retained"))

    def test_uncertain_error_record_is_not_marked_retryable(self):
        uncertain = router_errors.RouterTransientError(
            provider="router", status=503, uncertain_result=True)
        record = uncertain.to_record()
        self.assertTrue(record["uncertain_result"])
        self.assertFalse(record["retryable"])
        definite = router_errors.RouterRateLimitError(
            provider="openrouter", retry_after=30.0, status=429)
        self.assertTrue(definite.to_record()["retryable"])

    def test_unknown_or_trial_billing_provider_is_excluded(self):
        calls = []

        class _Spec:
            capabilities = frozenset({"chat"})
            context_window = None
            max_output_tokens = None
            requests_per_minute = None
            tokens_per_minute = None

            def cost_usd(self, _inp, _out):
                return None

        class _Registry:
            provider_ids = {"weird"}

            def __init__(self, billing):
                self.billing = billing

            def provider(self, provider_id):
                return {"id": provider_id, "enabled": True,
                        "billing_type": self.billing, "allow_paid": False}

            def model(self, _provider_id, _model_id):
                return _Spec()

            def supports_request_capabilities(self, _provider_id, _required):
                return True

            def complete(self, *args, **kwargs):
                calls.append((args, kwargs))
                raise AssertionError("must not dispatch a non-free/trial provider")

            def _api_key(self, _definition):
                return "unused"

        for billing in ("trial_credits", "unknown"):
            with self.subTest(billing=billing):
                router = llm_router.ModelRouter(
                    config=self._config_for([{"provider": "weird", "model": "m"}]),
                    keys={},
                    provider_registry=_Registry(billing),
                    ledger=llm_router.BudgetLedger(self.root / f"usage-{billing}.json"),
                )
                with self.assertRaises(router_errors.RouterConfigError) as caught:
                    router.generate("general", "hello")
                self.assertIn("billing type is unknown or unsupported", str(caught.exception))
                self.assertEqual(calls, [])

    def _config_for(self, routes):
        config = llm_router.default_config()
        config["roles"]["general"] = list(routes)
        config["limits"].update({"max_output_tokens": 32, "max_fallbacks": 0,
                                 "retry_attempts": 0})
        return config

    def test_pre_send_configuration_failure_is_typed_and_not_uncertain(self):
        router = self.router(
            [{"provider": "openrouter", "model": "openrouter/free"}],
            keys={},
        )
        with self.assertRaises(router_errors.RouterConfigError) as caught:
            router.generate("general", "hello")
        classified = router_errors.classify_router_error(caught.exception)
        self.assertEqual(getattr(classified, "code", None), "router_configuration")
        self.assertFalse(router_errors.is_uncertain_router_error(caught.exception))
        self.assertEqual(router.ledger.summary()["events"], [])


class CooldownCorruptionRegressionTests(_EnvCase):
    def _write(self, content):
        base = self.root / "state" / "ai-team"
        base.mkdir(parents=True, exist_ok=True)
        (base / "router-cooldowns.json").write_text(content, encoding="utf-8")

    def test_far_future_retry_at_is_bounded_and_status_does_not_crash(self):
        self._write(json.dumps({
            "schema_version": 1,
            "routes": {"gemini/m": {"failures": 1, "status": 429,
                                    "retry_at": 1e300, "updated_at": "x"}},
        }))
        retry_at = cooldowns.route_retry_at("gemini", "m")
        self.assertIsNotNone(retry_at)
        self.assertLessEqual(retry_at, time.time() + cooldowns.MAX_BACKOFF_SECONDS + 5)
        status = cooldowns.cooldown_status()
        self.assertIn("gemini/m", status)
        self.assertIn("HTTP 429", status)

    def test_nonfinite_and_boolean_entries_are_ignored(self):
        self._write(
            '{"schema_version":1,"routes":{"a/b":{"retry_at":NaN},'
            '"c/d":{"retry_at":true},"e/f":{"retry_at":"1e300"}}}'
        )
        self.assertIsNone(cooldowns.route_retry_at("a", "b"))
        self.assertIsNone(cooldowns.route_retry_at("c", "d"))
        self.assertIsNone(cooldowns.route_retry_at("e", "f"))
        self.assertIn("Нет активных cooldown", cooldowns.cooldown_status())


class FreePolicyBoundaryRegressionTests(_EnvCase):
    def _registry(self):
        catalog = self.root / "config" / "ai-team" / "providers.json"
        registry = ProviderRegistry(
            catalog_path=catalog, load_entry_points=False)
        registry.add_provider(
            "qfree", "Q Free", protocol="openai-compatible",
            base_url="https://qfree.example/v1", api_key_env="QFREE_KEY",
            billing_type="free", allow_paid=False)
        registry.add_model("qfree", "m1", capabilities=("chat",))
        registry.add_provider(
            "qpaid", "Q Paid", protocol="openai-compatible",
            base_url="https://qpaid.example/v1", api_key_env="QPAID_KEY",
            billing_type="paid", allow_paid=True)
        registry.add_model("qpaid", "p1", capabilities=("chat",))
        return registry

    def test_free_is_confirmed_only_by_explicit_free_billing(self):
        self._registry()
        self.assertTrue(confirmed_free_route("qfree", "m1"))
        self.assertFalse(confirmed_free_route("qfree", "not-listed"))
        self.assertFalse(confirmed_free_route("qpaid", "p1"))

    def test_billing_change_to_unknown_revokes_free_confirmation(self):
        registry = self._registry()
        self.assertTrue(confirmed_free_route("qfree", "m1"))
        registry.update_provider("qfree", billing_type="unknown")
        self.assertFalse(confirmed_free_route("qfree", "m1"))

    def test_paid_route_requires_role_approval_and_cannot_enter_free_policy(self):
        registry = self._registry()  # noqa: F841 - ensures catalog is readable
        config = llm_router.default_config()
        config["paid_roles"] = ["planner"]
        config["roles"]["planner"] = [{"provider": "qpaid", "model": "p1"}]
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(
                config, "planner", [{"provider": "qpaid", "model": "p1"}],
                allow_paid=False,
            )
        safe = restrict_router_config(
            config, "planner", [{"provider": "qpaid", "model": "p1"}],
            allow_paid=True,
        )
        self.assertEqual(safe["roles"]["planner"],
                         [{"provider": "qpaid", "model": "p1"}])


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
                    from ai_team.provider_platform import AdapterError
                    raise AdapterError("generic adapter network failure", category="network")
                if self.error == "opener_then_platform_error":
                    self.opener(None, timeout=1)
                    from ai_team.provider_platform import ProviderPlatformError
                    raise ProviderPlatformError("custom adapter failed after opener")
                if self.error == "explicit_platform_not_sent":
                    from ai_team.provider_platform import ProviderPlatformError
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
        from ai_team.provider_platform import AdapterError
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
        from ai_team.provider_platform import ProviderPlatformError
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

    def test_builtin_transport_marks_only_proven_preconnect_failure_not_sent(self):
        from ai_team.provider_platform import AdapterError, OpenAICompatibleAdapter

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
            ModelSpec, ProviderPlatformError, ProviderRegistry, ProviderRequest,
        )

        class GuardedRegistry(ProviderRegistry):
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
                    connection_state=(
                        "unavailable" if self.after_key else "configured"
                    ),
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

        registry = GuardedRegistry()
        with self.assertRaises(ProviderPlatformError) as caught:
            ProviderRegistry.complete(registry, "dynamic", ProviderRequest(model="m1", prompt="hello"))
        self.assertTrue(caught.exception.not_sent)
        self.assertEqual(registry.adapter_calls, 0)

    def test_adapter_pre_dispatch_guards_carry_positive_not_sent_proof(self):
        from ai_team.provider_platform import (
            AdapterError, ModelSpec, OpenAICompatibleAdapter, ProviderRequest,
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
        from ai_team.provider_platform import AdapterError
        error = AdapterError("generic network failure", category="network")
        self.assertFalse(error.not_sent)
        router_error = llm_router.ProviderError("dynamic", "network", category="network")
        self.assertFalse(router_error.not_sent)


if __name__ == "__main__":
    unittest.main()
