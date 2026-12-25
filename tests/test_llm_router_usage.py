from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
import unittest
from unittest.mock import patch
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "llm_router_usage_under_test", ROOT / "llm_router.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.payload


class TestRouterUsageAccounting(unittest.TestCase):
    def setUp(self):
        # Persistent cooldowns and exact legacy policy are isolated per test.
        self._state_directory = tempfile.TemporaryDirectory()
        self._config_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._state_directory.cleanup)
        self.addCleanup(self._config_directory.cleanup)
        environment = patch.dict(os.environ, {
            "XDG_STATE_HOME": self._state_directory.name,
            "XDG_CONFIG_HOME": self._config_directory.name,
        })
        environment.start()
        self.addCleanup(environment.stop)
        policy_path = Path(self._config_directory.name) / "ai-team" / "ai-team-policy.json"
        policy_path.parent.mkdir(parents=True, exist_ok=True)
        policy_path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {
                "general": [
                    {"provider": "openrouter", "model": "openrouter/free"},
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                ],
            },
        }), encoding="utf-8")

    def _make_router(self, provider, payload, directory):
        config = MODULE.default_config()
        model = "openrouter/free" if provider == "openrouter" else "gemini-3.5-flash-lite"
        config["roles"]["general"] = [{"provider": provider, "model": model}]
        config["limits"]["max_output_tokens"] = 16
        config["limits"]["retry_attempts"] = 0
        config["limits"]["max_fallbacks"] = 0
        key_name = MODULE.PROVIDERS[provider]["key"]
        ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
        router = MODULE.ModelRouter(
            config=config,
            keys={key_name: "unit-test-key"},
            opener=lambda *_args, **_kwargs: FakeResponse(payload),
            ledger=ledger,
        )
        return router, ledger

    def test_successful_openai_response_records_reported_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            router, ledger = self._make_router("openrouter", {
                "choices": [{
                    "message": {"content": "hello"},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 3,
                    "total_tokens": 14,
                },
            }, directory)

            result = router.generate("general", "test")

            summary = ledger.summary()
            self.assertEqual(result.text, "hello")
            self.assertEqual(summary["used_tokens"], 14)
            self.assertEqual(summary["reserved_tokens"], 0)
            self.assertEqual(summary["events"][0]["status"], "success")

    def test_empty_openai_response_records_usage_and_finish_reason_as_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            router, ledger = self._make_router("openrouter", {
                "choices": [{
                    "message": {"content": ""},
                    "finish_reason": "length",
                }],
                "usage": {
                    "prompt_tokens": 7,
                    "completion_tokens": 2,
                    "total_tokens": 9,
                },
            }, directory)

            with self.assertRaises(RuntimeError) as caught:
                router.generate("general", "test")

            summary = ledger.summary()
            event = summary["events"][0]
            self.assertIn("finish_reason=length", str(caught.exception))
            self.assertEqual(summary["used_tokens"], 9)
            self.assertEqual(summary["reserved_tokens"], 0)
            self.assertEqual(event["status"], "failed")
            self.assertEqual(event["tokens"], 9)
            self.assertEqual(event["finish_reason"], "length")

    def test_empty_response_without_usage_keeps_reservation_conservatively(self):
        with tempfile.TemporaryDirectory() as directory:
            router, ledger = self._make_router("openrouter", {
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
            }, directory)

            with self.assertRaises(RuntimeError):
                router.generate("general", "test")

            summary = ledger.summary()
            event = summary["events"][0]
            self.assertEqual(summary["used_tokens"], 0)
            self.assertGreater(summary["reserved_tokens"], 0)
            self.assertEqual(event["status"], "failed")
            self.assertIsNone(event["tokens"])
            self.assertTrue(event["reservation_retained"])

    def test_gemini_empty_candidate_records_usage_and_finish_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            router, ledger = self._make_router("gemini", {
                "candidates": [{
                    "content": {"parts": [{"text": ""}]},
                    "finishReason": "MAX_TOKENS",
                }],
                "usageMetadata": {
                    "promptTokenCount": 7,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 9,
                },
            }, directory)

            with self.assertRaises(RuntimeError) as caught:
                router.generate("general", "test")

            summary = ledger.summary()
            event = summary["events"][0]
            self.assertIn("finish_reason=MAX_TOKENS", str(caught.exception))
            self.assertEqual(summary["used_tokens"], 9)
            self.assertEqual(summary["reserved_tokens"], 0)
            self.assertEqual(event["status"], "failed")
            self.assertEqual(event["finish_reason"], "MAX_TOKENS")

    def test_rate_limit_is_not_retried_and_retry_after_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            config = MODULE.default_config()
            config["roles"]["general"] = [
                {"provider": "openrouter", "model": "openrouter/free"},
            ]
            config["limits"].update({
                "max_output_tokens": 16,
                "retry_attempts": 3,
                "max_fallbacks": 0,
            })
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            router = MODULE.ModelRouter(
                config=config,
                keys={"OPENROUTER_API_KEY": "unit-test-key"},
                ledger=ledger,
            )
            rate_limit = MODULE.ProviderError(
                "OpenRouter", "rate limited", True, 429, 900, "quota_exhausted"
            )
            with patch.object(router, "_call", side_effect=rate_limit) as call:
                with self.assertRaises(MODULE.RouterRateLimitError) as caught:
                    router.generate("general", "test")
            self.assertEqual(call.call_count, 1)
            self.assertEqual(caught.exception.status, 429)
            self.assertEqual(caught.exception.retry_after, 900)

    def test_rate_limited_route_moves_to_next_approved_route_without_same_route_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            config = MODULE.default_config()
            config["roles"]["general"] = [
                {"provider": "openrouter", "model": "openrouter/free"},
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            ]
            config["limits"].update({
                "max_output_tokens": 16,
                "retry_attempts": 3,
                "max_fallbacks": 1,
            })
            router = MODULE.ModelRouter(
                config=config,
                keys={
                    "OPENROUTER_API_KEY": "unit-test-key",
                    "GEMINI_API_KEY": "unit-test-key",
                },
                ledger=MODULE.BudgetLedger(Path(directory) / "usage.json"),
            )
            rate_limit = MODULE.ProviderError(
                "Gemini", "rate limited", True, 429, 120, "rate_limited"
            )
            with patch.object(
                router, "_call",
                side_effect=[rate_limit, ("fallback response", 5, 2, 7)],
            ) as call:
                result = router.generate("general", "test")
            # For a simple task, the legacy complexity ranking prefers the
            # lightweight Gemini model even though OpenRouter was configured first.
            self.assertEqual(result.provider, "openrouter")
            self.assertEqual(result.text, "fallback response")
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args_list[0].args[0], "gemini")
            self.assertEqual(call.call_args_list[1].args[0], "openrouter")

    def test_usage_summary_attributes_tokens_to_free_provider_and_model(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            limits = MODULE.default_config()["limits"]
            ticket = ledger.reserve(
                20, limits, provider="gemini", model="gemini-flash-free"
            )
            ledger.settle(ticket, 17, "success")
            summary = ledger.summary()
            route = summary["by_route"]["gemini/gemini-flash-free"]
            self.assertEqual(route["requests"], 1)
            self.assertEqual(route["success"], 1)
            self.assertEqual(route["tokens"], 17)
            self.assertEqual(route["failed"], 0)

    def test_usage_summary_never_attributes_non_free_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            limits = MODULE.default_config()["limits"]
            ticket = ledger.reserve(
                20, limits, provider="groq", model="paid-or-unknown"
            )
            ledger.settle(ticket, 17, "success")
            self.assertEqual(ledger.summary()["by_route"], {})

    def test_daily_budget_rejects_non_finite_and_out_of_range_values_at_all_boundaries(self):
        non_finite = (float("nan"), float("inf"), float("-inf"))
        invalid_numbers = (True, -0.01, 1_000_000.01)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "router.json"
            for value in non_finite + invalid_numbers:
                with self.subTest(boundary="config", value=repr(value)):
                    raw = json.dumps(
                        {"schema_version": 1, "limits": {"daily_budget_usd": value}},
                        allow_nan=True,
                    )
                    path.write_text(raw, encoding="utf-8")
                    with self.assertRaises(RuntimeError):
                        MODULE.load_config(path)

            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            limits = MODULE.default_config()["limits"]
            for value in non_finite + invalid_numbers:
                with self.subTest(boundary="reservation", value=repr(value)):
                    with self.assertRaises(ValueError):
                        ledger.reserve(
                            10, limits, provider="openrouter", model="unit-test-model",
                            daily_budget_usd=value,
                        )
                    with self.assertRaises(ValueError):
                        ledger.reserve(
                            10, limits, provider="openrouter", model="unit-test-model",
                            cost_estimate_usd=value,
                        )

            ticket = ledger.reserve(10, limits, provider="openrouter", model="unit-test-model")
            for value in non_finite + invalid_numbers:
                with self.subTest(boundary="settlement", value=repr(value)):
                    with self.assertRaises(ValueError):
                        ledger.settle(ticket, 10, "success", actual_cost_usd=value)

            for value in ("nan", "inf", "-inf", "-0.01", "1000000.01"):
                with self.subTest(boundary="cli", value=value), patch.object(
                    sys, "argv", ["llm_router.py", "set-budget", f"--usd={value}"],
                ):
                    with self.assertRaises(RuntimeError):
                        MODULE.main()

    def test_stored_non_finite_financial_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "usage.json"
            for value in (float("nan"), float("inf"), float("-inf")):
                path.write_text(json.dumps({
                    "2026-12-19": {
                        "requests": 1, "used_tokens": 0, "reserved_tokens": 0,
                        "used_cost_usd": value, "reserved_cost_usd": 0.0, "events": [],
                    },
                }), encoding="utf-8")
                with self.subTest(value=repr(value)), self.assertRaises(RuntimeError):
                    MODULE.BudgetLedger(path).reserve(1, MODULE.default_config()["limits"])

    def test_zero_daily_budget_keeps_existing_unlimited_semantics(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            ticket = ledger.reserve(
                10, MODULE.default_config()["limits"],
                cost_estimate_usd=12.5, daily_budget_usd=0.0,
            )
            ledger.settle(ticket, 10, "success", actual_cost_usd=12.5)
            self.assertEqual(ledger.summary()["used_cost_usd"], 12.5)

    def test_rpm_window_includes_previous_utc_day_after_midnight(self):
        with tempfile.TemporaryDirectory() as directory:
            class FrozenDateTime(datetime):
                current = datetime(2026, 12, 31, 23, 59, 40, tzinfo=timezone.utc)
                @classmethod
                def now(cls, tz=None):
                    return cls.current if tz is not None else cls.current.replace(tzinfo=None)

            ledger = MODULE.BudgetLedger(Path(directory) / "rpm.json")
            limits = MODULE.default_config()["limits"]
            with patch.object(MODULE, "datetime", FrozenDateTime):
                released = ledger.reserve(
                    5, limits, provider="openrouter", model="unit-test-model",
                    requests_per_minute=1,
                )
                ledger.release(released)
                first = ledger.reserve(
                    10, limits, provider="openrouter", model="unit-test-model",
                    requests_per_minute=1,
                )
                ledger.settle(first, 10, "success")
                FrozenDateTime.current = datetime(2027, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
                with self.assertRaises(MODULE.ProviderRateLimitExceeded):
                    ledger.reserve(
                        1, limits, provider="openrouter", model="unit-test-model",
                        requests_per_minute=1,
                    )

    def test_tpm_window_includes_previous_utc_day_after_midnight(self):
        with tempfile.TemporaryDirectory() as directory:
            class FrozenDateTime(datetime):
                current = datetime(2026, 12, 31, 23, 59, 40, tzinfo=timezone.utc)
                @classmethod
                def now(cls, tz=None):
                    return cls.current if tz is not None else cls.current.replace(tzinfo=None)

            ledger = MODULE.BudgetLedger(Path(directory) / "tpm.json")
            limits = MODULE.default_config()["limits"]
            with patch.object(MODULE, "datetime", FrozenDateTime):
                released = ledger.reserve(
                    80, limits, provider="openrouter", model="unit-test-model",
                    tokens_per_minute=100,
                )
                ledger.release(released)
                first = ledger.reserve(
                    80, limits, provider="openrouter", model="unit-test-model",
                    tokens_per_minute=100,
                )
                ledger.settle(first, 80, "success")
                FrozenDateTime.current = datetime(2027, 1, 1, 0, 0, 10, tzinfo=timezone.utc)
                with self.assertRaises(MODULE.ProviderRateLimitExceeded):
                    ledger.reserve(
                        30, limits, provider="openrouter", model="unit-test-model",
                        tokens_per_minute=100,
                    )

    def test_settlement_is_idempotent_for_known_and_unknown_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            limits = MODULE.default_config()["limits"]

            known = ledger.reserve(10, limits)
            ledger.settle(known, 7, "failed", finish_reason="length")
            ledger.settle(known, 7, "success", finish_reason="stop")

            unknown = ledger.reserve(5, limits)
            ledger.settle(unknown, None, "failed")
            ledger.settle(unknown, 4, "success")

            summary = ledger.summary()
            events = {event["id"]: event for event in summary["events"]}
            self.assertEqual(summary["used_tokens"], 7)
            self.assertEqual(summary["reserved_tokens"], 5)
            self.assertEqual(events[known]["status"], "failed")
            self.assertEqual(events[known]["finish_reason"], "length")
            self.assertEqual(events[unknown]["status"], "failed")
            self.assertTrue(events[unknown]["reservation_retained"])


if __name__ == "__main__":
    unittest.main()
