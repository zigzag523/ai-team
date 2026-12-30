"""Crash diagnostics and status truthfulness for the Supervisor.

Historical defects (2026-12-27 smoke run of `scripts/ai-team-service start` in a
clean project):

* ``Supervisor._record_crash`` stored only the exit code ("процесс завершился с
  кодом 2").  The child's own message stayed buried in ``telegram.log`` and
  ``status`` never said what to fix.
* ``format_autonomy_report`` printed ``Telegram: ⚪ running`` for a dead process,
  and ``⚠️ Требуется вмешательство владельца.`` with no reason and no next step.
"""

from __future__ import annotations

import os
import subprocess
import tempfile

import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import supervision as sup
from ai_team import supervisor as sup_mod


class CrashingLauncher(sup_mod.Launcher):
    """Starts real processes that print an error (with a secret) and exit 2."""

    def __init__(self, message: str):
        self.message = message
        self.procs: dict[str, subprocess.Popen] = {}
        self.pids: dict[str, int] = {}

    def start(self, root, name, log_path):
        stream = open(log_path, "ab")
        try:
            process = subprocess.Popen(
                ["sh", "-c", f"printf '%s\\n' \"$1\" >&2; exit 2", "sh", self.message],
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        finally:
            stream.close()
        self.procs[name] = process
        self.pids[name] = process.pid
        return {"pid": process.pid, "identity": sup.pid_identity(process.pid)}

    def poll(self, name):
        process = self.procs.get(name)
        if process is None:
            return None
        code = process.poll()
        if code is not None:
            self.procs.pop(name, None)
        return code

    def terminate(self, pid, identity, grace=5.0):
        return "already-dead"

    def forget(self, name):
        self.procs.pop(name, None)


class TestCrashDiagnostics(unittest.TestCase):
    # Canary token: the test must fail if redaction ever stops masking it.
    MESSAGE = "RuntimeError: Не найден файл настроек telegram-controller.json token=ghp_supersecret1234567890"

    def test_crash_records_redacted_child_error_line(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            # A configured Telegram controller is supervised (otherwise the
            # supervisor records `not_configured` without launching it).
            import json
            telegram_dir = Path(td) / "config" / "ai-team"
            telegram_dir.mkdir(parents=True, exist_ok=True)
            config_file = telegram_dir / "telegram-controller.json"
            config_file.write_text(json.dumps({
                "schema_version": 1,
                "bot_token": "123456:" + "A" * 30,
                "owner_telegram_id": 42,
            }), encoding="utf-8")
            os.chmod(config_file, 0o600)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(Path(td) / "config")}):
                launcher = CrashingLauncher(self.MESSAGE)
                supervisor = sup_mod.Supervisor(root, launcher=launcher, interval=0.5)

                supervisor.tick()  # launches both components (they exit immediately)
                for process in launcher.procs.values():
                    process.wait(timeout=10)
                supervisor.tick()  # observes exit code 2 → crash recorded

                record = supervisor.store.load()["components"]["telegram"]
                self.assertEqual(record["status"], "crashed")
                self.assertEqual(record["restart_count"], 1)
                self.assertIn("кодом 2", record["last_exit_reason"])
                self.assertIn("RuntimeError: Не найден файл настроек", record["last_error"])
                self.assertNotIn("ghp_su", record["last_error"],
                                 "crash diagnostics must not leak the secret token")
                self.assertIn("[скрыто]", record["last_error"],
                              "redaction marker must be present")

                status = sup.collect_autonomy_status(root)
                report = sup_mod.format_autonomy_report(status)
                self.assertIn("последнее падение", report)
                self.assertIn("причина:", report)
                self.assertIn("RuntimeError: Не найден файл настроек", report)
                self.assertIn("scripts/ai-team-service logs telegram", report)
                self.assertNotIn("ghp_su", report)
                self.assertIn("[скрыто]", report)

    def test_report_explains_dead_running_component_and_intervention_reason(self):
        status = {
            "desired": "running",
            "supervisor": {"alive": True, "pid": 111},
            "components": {
                "dispatcher": {"status": "running", "alive": True, "heartbeat_age_seconds": 1.0,
                               "restart_count": 0, "needs_attention": False},
                "telegram": {
                    "status": "running", "alive": False, "heartbeat_age_seconds": None,
                    "restart_count": 2, "needs_attention": True,
                    "last_exit_reason": "процесс завершился с кодом 2",
                    "last_error": "RuntimeError: Не найден файл настроек telegram-controller.json",
                    "next_retry_at": "2026-12-27T18:00:00+00:00",
                    "next_retry_in_seconds": 3.0,
                },
            },
            "tasks": {"queue": 0, "running": 0, "paused": 0, "attention": 0},
            "active_processes": 2,
            "intervention_required": True,
        }
        with patch("ai_team.router_diagnostics.provider_status_snapshot", return_value=[]):
            report = sup_mod.format_autonomy_report(status)
        self.assertIn("Telegram: ⚪ running, процесс не найден", report)
        self.assertNotIn("Telegram: ⚪ running\n", report)
        self.assertIn("⚠️ Требуется вмешательство владельца:", report)
        self.assertIn("Telegram: running — RuntimeError: Не найден файл настроек", report)
        self.assertIn("scripts/ai-team-service logs telegram", report)


if __name__ == "__main__":
    unittest.main()
