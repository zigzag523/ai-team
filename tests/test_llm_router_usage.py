from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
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
        # Cooldowns are intentionally persistent in production. Give each test
        # an isolated state directory so a previous test's 429 cannot suppress
        # a later successful mock response for the same provider/model pair.
        self._state_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._state_directory.cleanup)
        environment = patch.dict(
            os.environ, {"XDG_STATE_HOME": self._state_directory.name},
        )
        environment.start()
        self.addCleanup(environment.stop)

    def _make_router(self, provider, payload, directory):
        config = MODULE.default_config()
        # Legacy providers only execute owner-confirmed free model pairs.
        confirmed_model = (
            "openrouter/free" if provider == "openrouter" else "gemini-3.5-flash-lite"
        )
        config["roles"]["general"] = [{"provider": provider, "model": confirmed_model}]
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


    def test_openai_cached_tokens_are_reported_and_recorded_in_ledger(self):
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
                    "prompt_tokens_details": {"cached_tokens": 4},
                },
            }, directory)

            result = router.generate("general", "test")
            event = ledger.summary()["events"][0]
            self.assertEqual(result.cached_tokens, 4)
            self.assertEqual(event["cached_tokens"], 4)

    def test_gemini_cached_tokens_are_reported_and_invalid_values_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            router, ledger = self._make_router("gemini", {
                "candidates": [{
                    "content": {"parts": [{"text": "hello"}]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 2,
                    "totalTokenCount": 12,
                    "cachedContentTokenCount": 3,
                },
            }, directory)

            result = router.generate("general", "test")
            event = ledger.summary()["events"][0]
            self.assertEqual(result.cached_tokens, 3)
            self.assertEqual(event["cached_tokens"], 3)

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
                    "prompt_tokens_details": {"cached_tokens": 99},
                },
            }, directory)
            result = router.generate("general", "test")
            self.assertIsNone(result.cached_tokens)
            self.assertNotIn("cached_tokens", ledger.summary()["events"][0])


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

            with self.assertRaises(MODULE.ProviderError) as caught:
                router.generate("general", "test")

            summary = ledger.summary()
            event = summary["events"][0]
            self.assertTrue(caught.exception.uncertain_result)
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

            with self.assertRaises(MODULE.ProviderError):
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

            with self.assertRaises(MODULE.ProviderError) as caught:
                router.generate("general", "test")

            summary = ledger.summary()
            event = summary["events"][0]
            self.assertTrue(caught.exception.uncertain_result)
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
                "OpenRouter", "rate limited", True, 429, 120, "rate_limited"
            )
            with patch.object(
                router, "_call",
                side_effect=[rate_limit, ("fallback response", 5, 2, 7, ())],
            ) as call:
                # A complex prompt keeps the configured route order stable in
                # the deterministic ranking: openrouter primary, gemini fallback.
                result = router.generate("general", "plan the architecture refactor")
            self.assertEqual(result.provider, "gemini")
            self.assertEqual(result.text, "fallback response")
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args_list[0].args[0], "openrouter")
            self.assertEqual(call.call_args_list[1].args[0], "gemini")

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


    def test_settlement_rejects_all_invalid_usd_boundaries_without_mutating_reservation(self):
        invalid_values = (
            True,
            -0.01,
            float("nan"),
            float("inf"),
            MODULE.MAX_USD_VALUE + 0.01,
        )
        limits = MODULE.default_config()["limits"]
        for value in invalid_values:
            with self.subTest(actual_cost_usd=value):
                with tempfile.TemporaryDirectory() as directory:
                    ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
                    ticket = ledger.reserve(
                        8, limits, provider="openrouter", model="openrouter/free",
                        cost_estimate_usd=0.25, daily_budget_usd=1.0,
                    )

                    with self.assertRaises(ValueError):
                        ledger.settle(ticket, 3, "success", actual_cost_usd=value)

                    summary = ledger.summary()
                    event = summary["events"][0]
                    self.assertEqual(event["status"], "reserved")
                    self.assertEqual(summary["requests"], 1)
                    self.assertEqual(summary["reserved_tokens"], 8)
                    self.assertEqual(summary["used_tokens"], 0)
                    self.assertEqual(summary["reserved_cost_usd"], 0.25)
                    self.assertEqual(summary["used_cost_usd"], 0.0)


    def test_settlement_accepts_zero_and_maximum_supported_usd_values(self):
        accepted_values = (0.0, MODULE.MAX_USD_VALUE)
        for value in accepted_values:
            with self.subTest(actual_cost_usd=value), tempfile.TemporaryDirectory() as directory:
                ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
                ticket = ledger.reserve(
                    4, MODULE.default_config()["limits"], provider="openrouter",
                    model="openrouter/free", cost_estimate_usd=0.10,
                    daily_budget_usd=MODULE.MAX_USD_VALUE,
                )

                ledger.settle(ticket, 2, "success", actual_cost_usd=value)

                summary = ledger.summary()
                self.assertEqual(summary["requests"], 1)
                self.assertEqual(summary["used_tokens"], 2)
                self.assertEqual(summary["reserved_tokens"], 0)
                self.assertEqual(summary["reserved_cost_usd"], 0.0)
                self.assertEqual(summary["used_cost_usd"], value)
                self.assertEqual(summary["events"][0]["status"], "success")


    def test_ledger_release_is_idempotent_and_restores_tokens_money_and_request_count(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            limits = MODULE.default_config()["limits"]
            ticket = ledger.reserve(
                15, limits, provider="openrouter", model="openrouter/free",
                cost_estimate_usd=0.35, daily_budget_usd=1.0,
            )

            before = ledger.summary()
            self.assertEqual(before["requests"], 1)
            self.assertEqual(before["reserved_tokens"], 15)
            self.assertEqual(before["reserved_cost_usd"], 0.35)

            ledger.release(ticket, reason="not_sent")
            ledger.release(ticket, reason="not_sent")

            after = ledger.summary()
            event = after["events"][0]
            self.assertEqual(after["requests"], 0)
            self.assertEqual(after["reserved_tokens"], 0)
            self.assertEqual(after["used_tokens"], 0)
            self.assertEqual(after["reserved_cost_usd"], 0.0)
            self.assertEqual(after["used_cost_usd"], 0.0)
            self.assertEqual(event["status"], "released")
            self.assertEqual(event["release_reason"], "not_sent")

    def test_router_releases_only_explicit_not_sent_failure_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            config = MODULE.default_config()
            config["roles"]["general"] = [
                {"provider": "openrouter", "model": "openrouter/free"},
            ]
            config["limits"].update({
                "max_output_tokens": 16,
                "retry_attempts": 0,
                "max_fallbacks": 0,
            })
            ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
            router = MODULE.ModelRouter(
                config=config,
                keys={"OPENROUTER_API_KEY": "unit-test-key"},
                ledger=ledger,
            )
            error = MODULE.ProviderError(
                "OpenRouter", "synthetic failure before any request bytes were sent",
                category="connection_not_sent", uncertain_result=False,
            )
            # This positive signal is deliberately distinct from
            # uncertain_result=False. The Router must release only when it is
            # explicitly true; a false/absent uncertainty flag is not proof.
            error.not_sent = True
            release_calls = []
            original_release = ledger.release

            def record_release(*args, **kwargs):
                release_calls.append((args, kwargs))
                return original_release(*args, **kwargs)

            ledger.release = record_release
            with patch.object(router, "_call", side_effect=error):
                with self.assertRaises((RuntimeError, MODULE.ProviderError)):
                    router.generate("general", "Synthetic pre-send failure")

            summary = ledger.summary()
            self.assertEqual(len(release_calls), 1, "one not-sent request must release exactly once")
            self.assertEqual(summary["requests"], 0)
            self.assertEqual(summary["reserved_tokens"], 0)
            self.assertEqual(summary["used_tokens"], 0)
            self.assertEqual(summary["events"][0]["status"], "released")

    def test_router_retains_reservations_without_explicit_not_sent_proof(self):
        cases = (
            ("uncertain", True),
            ("possibly_sent_without_marker", False),
        )
        for name, uncertain in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as directory:
                    with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(directory) / "state")}):
                        config = MODULE.default_config()
                        config["roles"]["general"] = [
                            {"provider": "openrouter", "model": "openrouter/free"},
                        ]
                        config["limits"].update({
                            "max_output_tokens": 16,
                            "retry_attempts": 0,
                            "max_fallbacks": 0,
                        })
                        ledger = MODULE.BudgetLedger(Path(directory) / "usage.json")
                        router = MODULE.ModelRouter(
                            config=config,
                            keys={"OPENROUTER_API_KEY": "unit-test-key"},
                            ledger=ledger,
                        )
                        error = MODULE.ProviderError(
                            "OpenRouter", "synthetic request may have reached provider",
                            category="network_uncertain" if uncertain else "provider_error",
                            uncertain_result=uncertain,
                        )
                        with patch.object(router, "_call", side_effect=error):
                            with self.assertRaises((RuntimeError, MODULE.ProviderError)):
                                router.generate("general", "Synthetic possibly-sent failure")

                    summary = ledger.summary()
                    self.assertEqual(summary["requests"], 1)
                    self.assertGreater(summary["reserved_tokens"], 0)
                    self.assertEqual(summary["used_tokens"], 0)
                    self.assertTrue(summary["events"][0]["reservation_retained"])


if __name__ == "__main__":
    unittest.main()
