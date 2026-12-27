"""Supervisor behaviour for the optional Telegram controller.

Historical defect (2026-12-27 smoke test in a clean project): the Supervisor
always launched ``ai_team/telegram_controller.py``.  Without
``~/.config/ai-team/telegram-controller.json`` the child exited with code 2
("Не найден файл настроек … Сначала запусти scripts/configure_telegram.py"),
so a fresh install without Telegram (documented as optional in README) reported
``НЕЗДОРОВЬЕ`` and burned restart budget in an endless crash loop.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import supervision as sup
from ai_team import supervisor as sup_mod


class CountingLauncher(sup_mod.Launcher):
    def __init__(self):
        self.started: list[str] = []
        self.procs: list[subprocess.Popen] = []

    def start(self, root, name, log_path):
        process = subprocess.Popen(["sleep", "30"])
        self.procs.append(process)
        self.started.append(name)
        return {"pid": process.pid, "identity": sup.pid_identity(process.pid)}

    def poll(self, name):
        return None

    def terminate(self, pid, identity, grace=2.0):
        for process in self.procs:
            if process.pid == pid and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
        return "terminated"

    def forget(self, name):
        pass

    def cleanup(self):
        for process in self.procs:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


class TestTelegramNotConfigured(unittest.TestCase):
    def _write_config(self, config_home: Path) -> None:
        directory = config_home / "ai-team"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "telegram-controller.json"
        path.write_text(json.dumps({
            "schema_version": 1,
            "bot_token": "123456:" + "A" * 30,
            "owner_telegram_id": 42,
        }), encoding="utf-8")
        os.chmod(path, 0o600)

    def test_missing_telegram_config_is_not_configured_not_a_crash_loop(self):
        with tempfile.TemporaryDirectory() as td:
            state_home = Path(td) / "state"
            config_home = Path(td) / "config"
            env = {"XDG_STATE_HOME": str(state_home), "XDG_CONFIG_HOME": str(config_home)}
            with patch.dict(os.environ, env):
                root = Path(td) / "proj"
                root.mkdir()
                launcher = CountingLauncher()
                self.addCleanup(launcher.cleanup)
                supervisor = sup_mod.Supervisor(root, launcher=launcher, interval=0.05)

                events = supervisor.tick()
                self.assertIn("dispatcher", launcher.started)
                self.assertNotIn("telegram", launcher.started)
                self.assertIn({"event": "not_configured", "component": "telegram"}, events)

                record = supervisor.store.load()["components"]["telegram"]
                self.assertEqual(record["status"], "not_configured")
                self.assertEqual(record["restart_count"], 0)
                self.assertEqual(record["next_retry_at"], None)
                self.assertIn("scripts/configure_telegram.py", record["last_error"])
                self.assertIn("telegram-controller.json", record["last_error"])

                # Repeated ticks do not retry/alert and do not emit new events.
                self.assertEqual(supervisor.tick(), [])
                self.assertEqual(supervisor.tick(), [])

                status = sup.collect_autonomy_status(root)
                tg = status["components"]["telegram"]
                self.assertFalse(tg["needs_attention"])
                self.assertFalse(status["intervention_required"])
                report = sup_mod.format_autonomy_report(status)
                self.assertIn("Telegram: ⚪ не настроен", report)
                self.assertIn("scripts/configure_telegram.py", report)
                self.assertNotIn("лог: scripts/ai-team-service logs telegram", report)

                # Configuring Telegram later starts the controller automatically.
                self._write_config(config_home)
                event_names = [e["event"] for e in supervisor.tick()]
                self.assertIn("started", event_names)
                self.assertIn("telegram", launcher.started)
                record = supervisor.store.load()["components"]["telegram"]
                self.assertEqual(record["status"], "running")

    def test_status_cli_ignores_not_configured_when_deciding_health(self):
        # cmd_status treats not_configured as acceptable; verify via a status
        # payload rendered by format_autonomy_report and the unhealthy rule.
        status = {
            "desired": "running",
            "supervisor": {"alive": True, "pid": 1},
            "components": {
                "dispatcher": {"status": "running", "alive": True, "heartbeat_age_seconds": 1.0,
                               "restart_count": 0, "needs_attention": False},
                "telegram": {"status": "not_configured", "alive": False,
                             "restart_count": 0, "needs_attention": False,
                             "last_error": "Telegram не настроен: нет файла /x/telegram-controller.json. "
                                           "Настройка: scripts/configure_telegram.py"},
            },
            "tasks": {"queue": 0, "running": 0, "paused": 0, "attention": 0},
            "active_processes": 2,
            "intervention_required": False,
        }
        with patch("ai_team.router_diagnostics.provider_status_snapshot", return_value=[]):
            report = sup_mod.format_autonomy_report(status)
        self.assertIn("Telegram: ⚪ не настроен", report)
        self.assertIn("Вмешательство не требуется.", report)


if __name__ == "__main__":
    unittest.main()
