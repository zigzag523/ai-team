"""AUTONOMY 3.0 — Telegram control-panel autonomy monitoring (Stage F)."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import supervision as sup

SOURCE = Path(__file__).resolve().parents[1] / "ai_team" / "telegram_controller.py"
SPEC = importlib.util.spec_from_file_location("ai_team_telegram_controller_autonomy3",
                                              SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class FakeAPI:
    def __init__(self):
        self.messages = []

    def send(self, chat_id, text, keyboard=None):
        self.messages.append((chat_id, text, keyboard))
        return {"message_id": len(self.messages)}

    def edit(self, chat_id, message_id, text, keyboard=None):
        self.messages.append((chat_id, text, keyboard))

    def answer_callback(self, callback_id, text=""):
        pass


class TelegramAutonomyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._old = {name: os.environ.get(name)
                     for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME")}
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")

        def restore():
            for name, value in self._old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_supervisor_command_reports_autonomy_state(self):
        self.controller.handle_message({"text": "/supervisor"}, 12345)
        chat_id, text, _ = self.controller.api.messages[-1]
        self.assertEqual(chat_id, 12345)
        self.assertIn("Автономия AI Team", text)
        self.assertIn("Supervisor", text)
        self.assertIn("вмешательство", text.lower())

    def test_status_includes_autonomy_block(self):
        self.controller._show_status(12345)
        _, text, _ = self.controller.api.messages[-1]
        self.assertIn("Автономия AI Team", text)
        self.assertIn("Задачи:", text)

    def test_main_keyboard_offers_autonomy_button(self):
        labels = {button["text"]: button["callback_data"]
                  for row in MODULE.main_keyboard()["inline_keyboard"]
                  for button in row}
        self.assertIn("🛰 Автономия", labels)
        self.assertEqual(labels["🛰 Автономия"], "home:supervisor")

    def test_autonomy_callback_dispatches(self):
        with patch.object(self.controller, "_show_supervisor") as show:
            self.controller.handle_callback(
                {"id": "cb", "data": "home:supervisor",
                 "message": {"message_id": 7}}, 12345)
        show.assert_called_once_with(12345, 7)

    def test_help_documents_supervisor_command(self):
        self.controller.handle_message({"text": "/help"}, 12345)
        _, text, _ = self.controller.api.messages[-1]
        self.assertIn("/supervisor", text)

    def test_heartbeat_is_written_for_supervisor_monitoring(self):
        self.addCleanup(self.controller._stop_heartbeat)
        self.controller._start_heartbeat()
        beat = sup.read_heartbeat(self.root, "telegram")
        self.assertIsNotNone(beat)
        self.assertEqual(beat["pid"], os.getpid())
        self.assertIsNotNone(sup.heartbeat_age(self.root, "telegram"))

    def test_stop_heartbeat_joins_thread_before_teardown(self):
        # FLAKE-2026-12-24-01 (#124): no heartbeat writer may outlive the test
        # temp directory.
        self.controller._start_heartbeat()
        thread = self.controller._heartbeat_thread
        self.assertIsNotNone(thread)
        self.assertTrue(thread.is_alive())
        self.controller._stop_heartbeat()
        self.assertFalse(thread.is_alive())
        self.assertIsNone(self.controller._heartbeat_thread)

    def test_changes_required_offers_manual_resume_button(self):
        task = {"id": "0123456789", "status": "changes_required"}
        actions = [button["callback_data"]
                   for row in MODULE.task_keyboard(task)["inline_keyboard"]
                   for button in row]
        self.assertIn("resume:0123456789", actions)

    def test_status_autonomy_block_never_raises_without_state(self):
        # No supervisor state at all: the panel must still render.
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._show_supervisor(12345)
        self.assertTrue(controller.api.messages)


if __name__ == "__main__":
    unittest.main()
