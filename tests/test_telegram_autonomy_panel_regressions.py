"""Regression tests for unified AUTONOMY 3.0 Telegram status and Supervisor log.

Covers defects confirmed during PR #34 hardening:
- dashboard/supervisor/autonomy screens failing on symlinked supervisor state;
- green 🟢 marker on alive-but-stuck or stale-heartbeat processes;
- needs_attention missing the failed-to-stop (`stuck`) component state;
- Supervisor log depending on collect_autonomy_status or exposing symlinks.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_team import supervision as sup
from ai_team import supervisor as sup_mod
from ai_team import telegram_controller as tg


class FakeAPI:
    def __init__(self) -> None:
        self.messages: list[tuple] = []

    def send(self, chat_id, text, keyboard=None, **kwargs):
        self.messages.append((chat_id, text, keyboard))
        return {"message_id": len(self.messages)}

    def edit(self, chat_id, message_id, text, keyboard=None, **kwargs):
        self.messages.append((chat_id, text, keyboard))

    def answer_callback(self, callback_id, text=""):
        return None

    def call(self, *args, **kwargs):
        return {}


class AutonomyPanelRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(base / "state"),
            "XDG_CONFIG_HOME": str(base / "config"),
            "HOME": str(base / "home"),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.root = base / "project"
        self.root.mkdir()
        self.controller = tg.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_collect_status_survives_symlinked_state_dir(self):
        real_dir = sup.supervision_dir(self.root)
        target = Path(self._tmp.name) / "outside-target"
        target.mkdir()
        real_dir.rmdir()
        os.symlink(target, real_dir)

        status = sup.collect_autonomy_status(self.root)
        self.assertTrue(status["state_error"])
        report = sup_mod.format_autonomy_report(status)
        self.assertEqual(status["supervisor"]["alive"], False)
        self.assertNotIn("🟢 работает (PID", report)
        self.assertIn("Состояние Supervisor не читается", report)
        self.assertIn("Требуется вмешательство владельца", report)

        # And all three Telegram views render cleanly with the real collector.
        self.controller._show_dashboard(12345)
        self.assertIn("Состояние Supervisor не читается", self.controller.api.messages[-1][1])
        self.controller._show_autonomy(12345)
        self.assertIn("Состояние Supervisor не читается", self.controller.api.messages[-1][1])
        self.controller._show_supervisor(12345)
        self.assertIn("Состояние Supervisor не читается", self.controller.api.messages[-1][1])

    def test_collect_status_survives_symlinked_supervisor_lock(self):
        directory = sup.supervision_dir(self.root)
        target = Path(self._tmp.name) / "lock-target"
        target.write_text("", encoding="utf-8")
        lock_path = directory / sup.SUPERVISOR_LOCK
        os.symlink(target, lock_path)

        status = sup.collect_autonomy_status(self.root)
        self.assertFalse(status["supervisor"]["lock_free"])
        self.assertEqual(status["state_error"], "")

    def test_needs_attention_covers_stuck_even_when_stopping(self):
        with sup.SupervisorStateStore(self.root).update() as state:
            state["desired"] = "stopped"
            record = sup.fresh_component()
            record["status"] = "stuck"
            state["components"]["dispatcher"] = record
        status = sup.collect_autonomy_status(self.root)
        self.assertTrue(status["components"]["dispatcher"]["needs_attention"])
        self.assertTrue(status["intervention_required"])

    def test_formatter_never_greens_hung_stuck_or_dead_running(self):
        status = {
            "desired": "running",
            "supervisor": {"alive": True, "pid": 777},
            "components": {
                "good": {"alive": True, "status": "running", "heartbeat_age_seconds": 2.0},
                "hung": {"alive": True, "status": "running",
                         "heartbeat_age_seconds": 400.0, "heartbeat_stale": True},
                "stuck_one": {"alive": True, "status": "stuck"},
                "dead_running": {"alive": False, "status": "running"},
                "stopped_one": {"alive": False, "status": "stopped"},
                "backoff_alive": {"alive": True, "status": "backoff"},
            },
            "tasks": {"queue": 0, "running": 0, "paused": 0, "attention": 1},
            "active_processes": 5,
            "intervention_required": True,
        }
        sup_mod.format_autonomy_report(status)
        found = {}
        for key, item in status["components"].items():
            one = {**status, "components": {"dispatcher": item}}
            found[key] = next(
                l for l in sup_mod.format_autonomy_report(one).splitlines()
                if l.startswith("Диспетчер:")
            )
        self.assertIn("🟢", found["good"])
        self.assertNotIn("🟢", found["hung"])
        self.assertIn("heartbeat 400 с назад", found["hung"])
        self.assertNotIn("🟢", found["stuck_one"])
        self.assertIn("🔴", found["stuck_one"])
        self.assertNotIn("🟢", found["dead_running"])
        self.assertNotIn("🟢", found["stopped_one"])
        self.assertIn("⚪", found["stopped_one"])
        self.assertNotIn("🟢", found["backoff_alive"])
        self.assertIn("🟠", found["backoff_alive"])

    def test_dashboard_autonomy_and_supervisor_share_one_source(self):
        status = {
            "desired": "stopped",
            "supervisor": {"alive": False, "pid": None},
            "components": {
                "dispatcher": {"alive": False, "status": "stopped", "restart_count": 0},
                "telegram": {"alive": False, "status": "stopped", "restart_count": 0},
            },
            "tasks": {"queue": 0, "running": 0, "paused": 0, "attention": 0},
            "active_processes": 0,
            "intervention_required": False,
            "state_error": "",
        }
        with mock.patch.object(tg, "collect_autonomy_status", return_value=status) as collect:
            self.controller._show_dashboard(12345)
            self.controller._show_autonomy(12345)
            self.controller._show_supervisor(12345)
        self.assertEqual(collect.call_count, 3)
        for msg in self.controller.api.messages[-3:]:
            self.assertIn("Диспетчер: ⚪ stopped", msg[1])
            self.assertIn("Telegram: ⚪ stopped", msg[1])
        self.assertIn("не источник статуса AUTONOMY 3.0", self.controller.api.messages[-3][1])

        # Defense in depth: if collector itself raises, panels still open honestly.
        with mock.patch.object(tg, "collect_autonomy_status",
                               side_effect=sup.SupervisionError("boom")):
            self.controller._show_dashboard(12345)
            self.controller._show_autonomy(12345)
            self.controller._show_supervisor(12345)
        for msg in self.controller.api.messages[-3:]:
            self.assertIn("Состояние автономии временно недоступно", msg[1])
            self.assertNotIn("Диспетчер: 🟢", msg[1])

    def test_system_log_reads_supervisor_log_redacts_and_blocks_symlink(self):
        directory = sup.supervision_dir(self.root)
        (directory / "supervisor.log").write_text(
            "supervisor-entry-ok token=sk-abcdefghijklmnop1234567890\n", encoding="utf-8")
        watch_log = self.controller.monitor.runtime_directory / "watch-all.log"
        watch_log.parent.mkdir(parents=True, exist_ok=True)
        watch_log.write_text("OLD_WATCH_ALL_MARKER\n", encoding="utf-8")

        with mock.patch.object(tg, "collect_autonomy_status", side_effect=AssertionError("no need")):
            self.controller._show_system_log(12345)
        text = self.controller.api.messages[-1][1]
        self.assertIn("ЖУРНАЛ SUPERVISOR", text)
        self.assertIn("supervisor-entry-ok", text)
        self.assertNotIn("sk-abcdefghijklmnop1234567890", text)
        self.assertNotIn("OLD_WATCH_ALL_MARKER", text)

        (directory / "supervisor.log").unlink()
        secret_target = Path(self._tmp.name) / "secret-log"
        secret_target.write_text("SYMLINK_SECRET_BODY", encoding="utf-8")
        os.symlink(secret_target, directory / "supervisor.log")
        self.controller._show_system_log(12345)
        text = self.controller.api.messages[-1][1]
        self.assertIn("недоступен", text)
        self.assertNotIn("SYMLINK_SECRET_BODY", text)


if __name__ == "__main__":
    unittest.main()
