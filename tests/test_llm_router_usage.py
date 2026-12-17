from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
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
    def _make_router(self, provider, payload, directory):
        config = MODULE.default_config()
        config["roles"]["general"] = [{"provider": provider, "model": "unit-test-model"}]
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
