from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ai_team.telegram_controller as telegram
from ai_team import router_diagnostics as diagnostics


class TelegramRouterDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": self.temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_router_errors_command_is_registered(self):
        self.assertIn("routererrors", {name for name, _description in telegram.BOT_COMMANDS})

    def test_task_summary_includes_structured_error_history(self):
        diagnostics.record_router_error(
            RuntimeError("do not display raw exception text"),
            provider="gemini", model="flash-model", role="planner",
            task_id="0123456789", phase="plan",
        )
        result = telegram.task_summary({
            "id": "0123456789",
            "title": "Task",
            "status": "plan_failed",
        })
        self.assertIn("история задачи", result)
        self.assertIn("gemini/flash-model", result)
        self.assertIn("unknown_error", result)
        self.assertNotIn("do not display raw exception text", result)

    def test_router_errors_command_uses_local_cli_with_task_filter_and_no_network(self):
        controller = telegram.Controller.__new__(telegram.Controller)
        controller.root = Path(self.temp.name)
        controller._reply = Mock()
        fake = SimpleNamespace(
            returncode=0,
            stdout="gemini/model-a [rate_limit]",
            stderr="",
        )
        with patch.object(telegram.subprocess, "run", return_value=fake) as run:
            code = controller._show_router_errors(1234, "0123456789")
        self.assertEqual(code, 0)
        args = run.call_args.args[0]
        self.assertEqual(args[2], "errors")
        self.assertIn("--task-id", args)
        self.assertIn("0123456789", args)
        self.assertEqual(run.call_args.kwargs["timeout"], 30)
        controller._reply.assert_called_once()
        self.assertIn("gemini/model-a", controller._reply.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
