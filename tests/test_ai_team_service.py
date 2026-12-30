from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_team import service
from ai_team.runtime_monitor import RuntimeMonitor, _process_start_token
from ai_team.task_store import TaskStore


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.config = Path(self.temp.name) / "config"
        self.home = Path(self.temp.name) / "home"
        self.project = Path(self.temp.name) / "project"
        self.project.mkdir(parents=True, exist_ok=True)
        self.env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.state),
            "XDG_CONFIG_HOME": str(self.config),
            "HOME": str(self.home),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _pid_record(self, component: str, pid: int, project_root: Path | None = None) -> Path:
        path = service.pid_path(component)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(json.dumps({
            "pid": pid,
            "start_token": _process_start_token(pid),
            "component": component,
            "project_root": str(project_root or self.project),
            "started_at": "2026-01-01T00:00:00+00:00",
            "log": str(service.logs_dir() / f"{component}.log"),
        }), encoding="utf-8")
        os.chmod(path, 0o600)
        return path


class ServiceStartStopTests(ServiceTestBase):
    def test_start_spawns_both_components_once_and_skips_running(self):
        spawned: list[dict] = []

        def fake_spawn(command, **kwargs):
            spawned.append({"command": command, **kwargs})
            return SimpleNamespace(pid=os.getpid())

        with patch.object(service.subprocess, "Popen", side_effect=fake_spawn):
            service.start(self.project)
            service.start(self.project)  # second call must not duplicate
        self.assertEqual(len(spawned), 2)
        commands = [" ".join(item["command"]) for item in spawned]
        self.assertTrue(any("telegram_controller.py" in cmd for cmd in commands))
        self.assertTrue(any("watch-all" in cmd for cmd in commands))
        for item in spawned:
            self.assertTrue(item["start_new_session"])
            self.assertIn("--root", item["command"])
            self.assertIn(str(self.project), item["command"])
        for component in service.COMPONENTS:
            self.assertIsNotNone(service.component_pid(component))
            self.assertTrue(service.pid_path(component).is_file())

    def test_start_resurrects_stale_dead_pid_record(self):
        # A pid that no longer exists must not block a fresh start.
        self._pid_record("telegram", 0x7FFFFFF0)
        self.assertIsNone(service.component_pid("telegram"))
        spawned = []

        def fake_spawn(command, **kwargs):
            spawned.append(command)
            return SimpleNamespace(pid=os.getpid())

        with patch.object(service.subprocess, "Popen", side_effect=fake_spawn):
            service.start(self.project, components=("telegram",))
        self.assertEqual(len(spawned), 1)

    def test_start_clears_stale_stop_flag_and_dispatcher_stop_request(self):
        flag = service.telegram_stop_flag()
        flag.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flag.write_text("", encoding="utf-8")
        monitor = RuntimeMonitor(TaskStore(self.project).directory)
        monitor.update_control(stop_requested=True)

        def fake_spawn(command, **kwargs):
            return SimpleNamespace(pid=os.getpid())

        with patch.object(service.subprocess, "Popen", side_effect=fake_spawn):
            service.start(self.project)
        self.assertFalse(flag.exists())
        self.assertFalse(monitor.read_control()["stop_requested"])

    def test_stop_writes_cooperative_signals_and_times_out_cleanly(self):
        self._pid_record("telegram", os.getpid())
        self._pid_record("dispatcher", os.getpid())
        with patch.object(service.time, "sleep", lambda _s: None):
            code = service.stop(timeout=1)
        self.assertEqual(code, 1)  # own pid cannot exit; must not SIGKILL
        self.assertTrue(service.telegram_stop_flag().is_file())
        monitor = RuntimeMonitor(TaskStore(self.project).directory)
        self.assertTrue(monitor.read_control()["stop_requested"])

    def test_stop_without_running_processes_is_a_noop(self):
        code = service.stop()
        self.assertEqual(code, 0)
        self.assertFalse(service.telegram_stop_flag().exists())


class ServiceStatusAndLogsTests(ServiceTestBase):
    def test_status_reports_stopped_components(self):
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = service.status(self.project)
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("telegram: остановлен", output)
        self.assertIn("dispatcher: остановлен", output)

    def test_status_reports_running_component_from_pid_record(self):
        self._pid_record("telegram", os.getpid())
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            service.status(self.project)
        self.assertIn("telegram: запущен", buffer.getvalue())

    def test_logs_tail_and_unknown_component(self):
        service.logs_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
        log = service.logs_dir() / "telegram.log"
        log.write_text("line1\nline2\nline3\n", encoding="utf-8")
        os.chmod(log, 0o600)
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = service.logs("telegram", lines=2)
        self.assertEqual(code, 0)
        self.assertEqual(buffer.getvalue().splitlines(), ["line2", "line3"])
        self.assertEqual(service.logs("nope"), 2)

    def test_doctor_checks_environment(self):
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = service.doctor(self.project)
        output = buffer.getvalue()
        self.assertIn("Python", output)
        self.assertIn("git", output)
        self.assertIn("Telegram-конфиг", output)
        self.assertIn(code, (0, 1))  # codex/gh presence varies by machine


class ServiceAutostartTests(ServiceTestBase):
    def test_install_autostart_quotes_project_paths_and_passes_root(self):
        project = Path(self.temp.name) / "project with spaces"
        project.mkdir(parents=True)
        boot_dir = Path(self.temp.name) / "boot hooks"
        self.assertEqual(service.install_autostart(project, boot_dir=boot_dir), 0)

        env_path = service.service_env_path()
        env_content = env_path.read_text(encoding="utf-8")
        self.assertIn("AI_TEAM_PROJECT_ROOT='", env_content)
        self.assertIn(str(project), env_content)
        if os.name == "posix":
            self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)

        script = (boot_dir / "ai-team-service").read_text(encoding="utf-8")
        self.assertIn('CONFIG_FILE="$HOME/.config/ai-team/service.env"', script)
        self.assertIn('--project-root "$AI_TEAM_PROJECT_ROOT" start', script)

    def test_install_autostart_writes_boot_script_and_env_without_secrets(self):
        boot_dir = Path(self.temp.name) / "boot"
        code = service.install_autostart(self.project, boot_dir=boot_dir)
        self.assertEqual(code, 0)
        script = boot_dir / "ai-team-service"
        self.assertTrue(script.is_file())
        if os.name == "posix":
            self.assertEqual(script.stat().st_mode & 0o777, 0o700)
        content = script.read_text(encoding="utf-8")
        self.assertIn("termux-wake-lock", content)
        self.assertIn("Termux:Boot", content)
        self.assertIn("service.env", content)
        env_content = service.service_env_path().read_text(encoding="utf-8")
        self.assertIn(str(self.project), env_content)
        # No secrets may be stored in service files.
        self.assertNotIn("token", env_content.lower())
        self.assertNotIn("TOKEN", content)
        # Idempotent re-run.
        service.install_autostart(self.project, boot_dir=boot_dir)
        self.assertTrue(script.is_file())


class ServiceProjectRootTests(ServiceTestBase):
    def test_root_resolution_prefers_explicit_then_env_then_registry(self):
        from ai_team.project_registry import add_project
        record = add_project("https://github.com/a/b", self.project)
        # Explicit wins.
        explicit = Path(self.temp.name) / "explicit"
        self.assertEqual(service._resolve_project_root(str(explicit)),
                         explicit.resolve())
        # Registry active project is the fallback when nothing is explicit.
        resolved = service._resolve_project_root(None)
        self.assertEqual(resolved, Path(record["local_path"]).resolve())
        # Environment beats the registry.
        with patch.dict(os.environ, {"AI_TEAM_PROJECT_ROOT": str(self.project)}):
            self.assertEqual(service._resolve_project_root(None),
                             self.project.resolve())


class TelegramStopFlagTests(ServiceTestBase):
    def _assert_no_heartbeat_leftover(self):
        """Regression (#124/#249): run() must stop the heartbeat writer."""
        alive = [t.name for t in threading.enumerate()
                 if t.name == "ai-team-telegram-heartbeat" and t.is_alive()]
        self.assertEqual(
            alive, [],
            "TelegramController.run() must stop its heartbeat thread before returning",
        )

    def test_run_consumes_service_stop_flag_and_exits(self):
        from ai_team.telegram_controller import Controller

        class Api:
            def __init__(self):
                self.calls = []

            def call(self, method, payload=None, timeout=45):
                self.calls.append(method)
                if method == "getUpdates":
                    # Simulate ai-team service stop arriving during polling.
                    flag = service.telegram_stop_flag()
                    flag.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    flag.write_text("", encoding="utf-8")
                    return []
                return True

            def send(self, *args, **kwargs):
                return None

        api = Api()
        controller = Controller(self.project, api, owner_id=12345)
        # Must return instead of hanging: the flag written during the first
        # poll is consumed on the next loop iteration.
        controller.run()
        self.assertIn("setMyCommands", api.calls)
        self.assertFalse(service.telegram_stop_flag().exists())
        self._assert_no_heartbeat_leftover()

    def test_stale_stop_flag_is_cleared_on_startup(self):
        from ai_team.telegram_controller import Controller

        flag = service.telegram_stop_flag()
        flag.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        flag.write_text("", encoding="utf-8")

        class Api:
            def __init__(self):
                self.updates = 0

            def call(self, method, payload=None, timeout=45):
                if method == "getUpdates":
                    self.updates += 1
                    if self.updates >= 3:
                        raise KeyboardInterrupt
                    return []
                return True

        api = Api()
        controller = Controller(self.project, api, owner_id=12345)
        # KeyboardInterrupt inside the poll loop is handled as a clean return.
        controller.run()
        # The stale flag was consumed at start, so polling actually happened.
        self.assertGreaterEqual(api.updates, 3)
        self.assertFalse(flag.exists())
        self._assert_no_heartbeat_leftover()


if __name__ == "__main__":
    unittest.main()
