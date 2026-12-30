"""Regression: model-not-found / provider 400-404-422 errors fall back to the
next approved free route, and provider bodies never leak into the surfaced
error or the result.

Covers the statuses that C1-C23 did not exercise (422) plus the invariant
that a secret-looking fragment in the provider error body is not propagated.
No network and no real keys: a fake opener answers from a script.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import llm_router as ROUTER

SECRET = "sk-live-SECRETMARKER12345"
OK_BODY = {
    "id": "mock-response-1",
    "choices": [{"message": {"role": "assistant", "content": "mock answer"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
}
ROUTES = [
    ("openrouter", "google/gemma-4-31b-it:free"),
    ("gemini", "gemini-3.5-flash-lite"),
]
MODEL_RE = re.compile(r"/([^/]+):(generateContent|chat/completions)")


class _FakeResp(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode("utf-8"))


def _build_config():
    config = ROUTER.default_config()
    config["roles"]["general"] = [{"provider": p, "model": m} for p, m in ROUTES]
    config["limits"].update({
        "max_output_tokens": 64,
        "timeout_seconds": 30,
        "retry_attempts": 0,
        "max_fallbacks": 2,
        "daily_request_limit": 0,
        "daily_token_limit": 0,
    })
    return config


def _run(script):
    """Run one generate() with a scripted opener; return (result, error, calls)."""
    calls = []

    def opener(request, timeout=None):
        url = getattr(request, "full_url", None) or str(request)
        match = MODEL_RE.search(url)
        calls.append({"model": match.group(1) if match else url[-60:], "status": None})
        index = len(calls) - 1
        status, payload = script[index] if index < len(script) else (200, OK_BODY)
        calls[-1]["status"] = status
        if status >= 400:
            # Real openers raise HTTPError; returning it would enter the
            # success path (HTTPError is a context manager).
            raise urllib.error.HTTPError(
                url, status, "mock provider error", {},
                io.BytesIO(json.dumps(payload).encode("utf-8")),
            )
        return _FakeResp(payload)

    with tempfile.TemporaryDirectory() as tmp:
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": os.path.join(tmp, "config"),
            "XDG_STATE_HOME": os.path.join(tmp, "state"),
        })
        env.start()
        try:
            router = ROUTER.ModelRouter(
                config=_build_config(),
                keys={"OPENROUTER_API_KEY": "fake-openrouter-key",
                      "GEMINI_API_KEY": "fake-gemini-key"},
                opener=opener,
            )
            try:
                return router.generate("general", "hello"), None, calls
            except Exception as exc:  # noqa: BLE001 - test asserts the type/message
                return None, exc, calls
        finally:
            env.stop()


class ModelNotFoundErrorFallbackTests(unittest.TestCase):
    def test_model_not_found_statuses_fall_back_without_leaking_body(self):
        cases = (
            ("400", 400, "model not found"),
            ("422", 422, "model not found"),
            ("404", 404, "no such model"),
            ("400 invalid_request", 400, "invalid request parameters"),
        )
        for label, status, message in cases:
            with self.subTest(case=label):
                result, error, calls = _run([
                    (status, {"error": {"message": f"{message}: {SECRET}"}}),
                    (200, OK_BODY),
                ])
                self.assertIsNone(error, f"unexpected error: {error}")
                self.assertIsNotNone(result)
                self.assertEqual(len(calls), 2, calls)
                self.assertGreaterEqual(calls[0]["status"], 400)
                self.assertEqual(calls[1]["status"], 200)
                # The result must not be the errored route, and the provider
                # body (with the secret marker) must not leak anywhere.
                self.assertNotEqual(result.model, calls[0]["model"])
                self.assertNotIn(SECRET, result.text)
                self.assertNotIn(SECRET, json.dumps({
                    "provider": result.provider, "model": result.model,
                }, ensure_ascii=False))

    def test_all_routes_reject_cleanly_without_loop_or_leak(self):
        for status in (400, 422):
            with self.subTest(status=status):
                result, error, calls = _run([
                    (status, {"error": {"message": f"unsupported model: {SECRET}"}}),
                    (status, {"error": {"message": f"unsupported model: {SECRET}"}}),
                ])
                self.assertIsNone(result)
                self.assertIsNotNone(error)
                self.assertIsInstance(error, RuntimeError)
                self.assertEqual(len(calls), 2, calls)
                self.assertNotIn(SECRET, str(error))
                # Bounded, human-readable summary: no raw provider body.
                self.assertNotIn("unsupported model", str(error))


if __name__ == "__main__":
    unittest.main()