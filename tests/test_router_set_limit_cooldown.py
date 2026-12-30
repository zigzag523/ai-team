"""Regression: raising a daily limit drops the stale midnight route cooldowns.

Repro (C50u2 / #284): after a daily quota pause every route gets a cooldown
until the next UTC midnight; `router set-limit daily_request_limit 100000`
left those entries in place, so a new task stayed paused with
"Cooldown до <midnight>" even though the exhausted limit was raised.
After the fix, raising daily_request_limit/daily_token_limit clears all route
cooldowns; the same or a lower value keeps them (same rule as configure-model).
"""
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "llm_router_set_limit_cooldown_under_test", ROOT / "llm_router.py")
ROUTER = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = ROUTER
SPEC.loader.exec_module(ROUTER)


def _run_cli(argv, env):
    buffer = io.StringIO()
    with patch.dict(os.environ, env, clear=False), redirect_stdout(buffer):
        with patch.object(sys, "argv", ["llm_router.py"] + argv):
            code = ROUTER.main()
    return code, buffer.getvalue()


class SetLimitCooldownTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = {
            "XDG_STATE_HOME": str(Path(self._tmp.name) / "state"),
            "XDG_CONFIG_HOME": str(Path(self._tmp.name) / "config"),
            "HOME": self._tmp.name,
        }
        self._patcher = patch.dict(os.environ, self.env, clear=False)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        with patch.dict(os.environ, self.env, clear=False):
            code, out = _run_cli([
                "add-provider", "--id", "mockone", "--label", "Mock",
                "--base-url", "http://127.0.0.1:1/v1",
                "--api-key-env", "MOCK_KEY", "--billing-type", "free",
            ], self.env)
            self.assertEqual(code, 0, out)
            code, out = _run_cli([
                "add-model", "--provider", "mockone", "--model", "m",
                "--capabilities", "chat",
            ], self.env)
            self.assertEqual(code, 0, out)

    def _retry_at(self):
        from ai_team.router_cooldowns import route_retry_at
        return route_retry_at("mockone", "m")

    def _set_limit(self, name, value):
        code, out = _run_cli(["set-limit", "--name", name, "--value", str(value)],
                             self.env)
        self.assertEqual(code, 0, out)

    def _cooldown(self):
        from ai_team.router_cooldowns import mark_route_failed
        mark_route_failed("mockone", "m", 429)

    def test_raise_daily_request_limit_clears_cooldowns(self):
        self._set_limit("daily_request_limit", 1)
        self._cooldown()
        self.assertIsNotNone(self._retry_at())
        self._set_limit("daily_request_limit", 100000)
        self.assertIsNone(self._retry_at())

    def test_raise_daily_token_limit_clears_cooldowns(self):
        self._set_limit("daily_token_limit", 1000)
        self._cooldown()
        self.assertIsNotNone(self._retry_at())
        self._set_limit("daily_token_limit", 100000000)
        self.assertIsNone(self._retry_at())

    def test_same_daily_limit_keeps_cooldown(self):
        self._set_limit("daily_request_limit", 1000)
        self._cooldown()
        self.assertIsNotNone(self._retry_at())
        self._set_limit("daily_request_limit", 1000)
        self.assertIsNotNone(self._retry_at())

    def test_lower_daily_limit_keeps_cooldown(self):
        self._set_limit("daily_request_limit", 100000)
        self._cooldown()
        self.assertIsNotNone(self._retry_at())
        self._set_limit("daily_request_limit", 1)
        self.assertIsNotNone(self._retry_at())

    def test_non_daily_limit_raise_keeps_cooldown(self):
        self._set_limit("max_output_tokens", 1000)
        self._cooldown()
        self.assertIsNotNone(self._retry_at())
        self._set_limit("max_output_tokens", 5000)
        self.assertIsNotNone(self._retry_at())


if __name__ == "__main__":
    unittest.main()