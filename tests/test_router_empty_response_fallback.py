import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "llm_router_empty_under_test", ROOT / "llm_router.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self, _limit):
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def _empty_openrouter():
    return {
        "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }


def _empty_gemini():
    return {
        "candidates": [
            {"content": {"parts": [{"text": ""}], "role": "model"},
             "finishReason": "MAX_TOKENS"}
        ],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1,
                          "totalTokenCount": 4},
    }


def _ok_openrouter():
    return {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }


def _ok_gemini():
    return {
        "candidates": [
            {"content": {"parts": [{"text": "ok"}], "role": "model"},
             "finishReason": "STOP"}
        ],
        "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1,
                          "totalTokenCount": 4},
    }


class _SequenceOpener:
    """First request returns an empty completion, second returns a usable one."""

    def __init__(self):
        self.calls = 0

    def __call__(self, request, timeout=None):
        self.calls += 1
        url = request.full_url
        if "generateContent" in url:
            payload = _empty_gemini() if self.calls == 1 else _ok_gemini()
        else:
            payload = _empty_openrouter() if self.calls == 1 else _ok_openrouter()
        return _FakeResponse(payload)


class TestEmptyResponseRouting(unittest.TestCase):
    def setUp(self):
        self._state_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._state_directory.cleanup)
        environment = mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": self._state_directory.name}
        )
        environment.start()
        self.addCleanup(environment.stop)

    def _make_router(self, routes, retry_attempts=0, max_fallbacks=1):
        config = MODULE.default_config()
        config["roles"]["general"] = routes
        config["limits"]["max_output_tokens"] = 64
        config["limits"]["retry_attempts"] = retry_attempts
        config["limits"]["max_fallbacks"] = max_fallbacks
        ledger = MODULE.BudgetLedger(
            Path(self._state_directory.name) / "usage.json"
        )
        return MODULE.ModelRouter(
            config=config,
            keys={
                "GEMINI_API_KEY": "unit-test-key",
                "OPENROUTER_API_KEY": "unit-test-key",
            },
            opener=_SequenceOpener(),
            ledger=ledger,
        )

    def test_empty_response_retries_same_route(self):
        from pathlib import Path

        config = MODULE.default_config()
        config["roles"]["general"] = [
            {"provider": "openrouter", "model": "openrouter/free"}
        ]
        config["limits"]["max_output_tokens"] = 64
        config["limits"]["retry_attempts"] = 1
        config["limits"]["max_fallbacks"] = 0
        ledger = MODULE.BudgetLedger(Path(self._state_directory.name) / "u1.json")
        opener = _SequenceOpener()
        router = MODULE.ModelRouter(
            config=config,
            keys={"OPENROUTER_API_KEY": "unit-test-key"},
            opener=opener,
            ledger=ledger,
        )

        result = router.generate("general", "test")

        self.assertEqual(result.text, "ok")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(result.attempts, 2)

    def test_empty_response_falls_through_to_next_route(self):
        from pathlib import Path

        config = MODULE.default_config()
        config["roles"]["general"] = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "openrouter/free"},
        ]
        config["limits"]["max_output_tokens"] = 64
        config["limits"]["retry_attempts"] = 0
        config["limits"]["max_fallbacks"] = 1
        ledger = MODULE.BudgetLedger(Path(self._state_directory.name) / "u2.json")
        opener = _SequenceOpener()
        router = MODULE.ModelRouter(
            config=config,
            keys={
                "GEMINI_API_KEY": "unit-test-key",
                "OPENROUTER_API_KEY": "unit-test-key",
            },
            opener=opener,
            ledger=ledger,
        )

        result = router.generate("general", "test")

        self.assertEqual(result.text, "ok")
        self.assertEqual(opener.calls, 2)
        self.assertEqual(result.attempts, 2)


if __name__ == "__main__":
    unittest.main()