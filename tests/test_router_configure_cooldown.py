"""Regression: raising a route's RPM/TPM must drop its stale cooldown.

Repro (C50y): a task pauses at review when a free model hits its local TPM
limit; the router stores a 60s cooldown for that route. The owner then raises
the model's TPM and allows/re-syncs the route, but `resume` still reports
"Нет готовых подтверждённых бесплатных маршрутов. Cooldown до ..." because
the old cooldown survived the limit change. After the fix, configuring a
higher TPM/RPM removes the cooldown for that route, so the resume uses it
immediately.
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
    "llm_router_configure_cooldown_under_test", ROOT / "llm_router.py")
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


class ConfigureModelCooldownTests(unittest.TestCase):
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
                "--capabilities", "chat", "--tokens-per-minute", "20",
            ], self.env)
            self.assertEqual(code, 0, out)
            from ai_team.router_cooldowns import mark_route_failed
            mark_route_failed("mockone", "m", 429)

    def _retry_at(self):
        from ai_team.router_cooldowns import route_retry_at
        return route_retry_at("mockone", "m")

    def test_raise_tpm_clears_cooldown(self):
        from ai_team.router_cooldowns import route_retry_at
        self.assertIsNotNone(self._retry_at())
        code, out = _run_cli([
            "configure-model", "--provider", "mockone", "--model", "m",
            "--tokens-per-minute", "1000000",
        ], self.env)
        self.assertEqual(code, 0, out)
        self.assertIsNone(route_retry_at("mockone", "m"))

    def test_raise_rpm_clears_cooldown(self):
        from ai_team.router_cooldowns import route_retry_at
        self.assertIsNotNone(self._retry_at())
        code, out = _run_cli([
            "configure-model", "--provider", "mockone", "--model", "m",
            "--requests-per-minute", "1000000",
        ], self.env)
        self.assertEqual(code, 0, out)
        self.assertIsNone(route_retry_at("mockone", "m"))

    def test_same_or_lower_limit_keeps_cooldown(self):
        from ai_team.router_cooldowns import route_retry_at
        self.assertIsNotNone(self._retry_at())
        code, out = _run_cli([
            "configure-model", "--provider", "mockone", "--model", "m",
            "--tokens-per-minute", "20",
        ], self.env)
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(route_retry_at("mockone", "m"))


if __name__ == "__main__":
    unittest.main()