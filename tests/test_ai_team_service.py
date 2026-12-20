from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time as _stdlib_time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai_team import service
from ai_team.runtime_monitor import RuntimeMonitor, _process_start_token
from ai_team.task_store import TaskStore


_ORIGINAL_TIME_SLEEP = _stdlib_time.sleep


class _FakeServiceClock:
    """Virtual monotonic clock for ai_team.service only (never global time.sleep)."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))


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
    def test_legacy_service_cli_delegates_to_supervisor_when_available(self):
        supervisor = SimpleNamespace(main=Mock(return_value=7))
        with patch.dict("sys.modules", {"ai_team.supervisor": supervisor}), \
                patch.object(service.subprocess, "Popen") as spawn:
            result = service.main(["--project-root", str(self.project), "start"])
        self.assertEqual(result, 7)
        supervisor.main.assert_called_once_with([
            "--root", str(self.project), "start", "--timeout", str(service.STOP_WAIT_SECONDS),
        ])
        spawn.assert_not_called()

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

    def test_start_terminates_new_process_if_pid_record_cannot_be_saved(self):
        process = SimpleNamespace(pid=os.getpid())
        process.terminate = Mock()
        process.wait = Mock(return_value=0)
        with patch.object(service.subprocess, "Popen", return_value=process), \
                patch.object(service, "_write_json", side_effect=OSError("disk full")):
            code = service.start(self.project, components=("telegram",))
        self.assertEqual(code, 1)
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=5)
        self.assertFalse(service.pid_path("telegram").exists())

    def test_start_fails_closed_on_corrupt_pid_record_without_overwriting_it(self):
        path = service.pid_path("telegram")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text("{broken", encoding="utf-8")
        os.chmod(path, 0o600)
        with patch.object(service.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(RuntimeError, "повреждён"):
                service.start(self.project, components=("telegram",))
        spawn.assert_not_called()
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_service_refuses_symlinked_pid_state(self):
        path = service.pid_path("telegram")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = Path(self.temp.name) / "outside-pid.json"
        target.write_text("{}", encoding="utf-8")
        os.chmod(target, 0o600)
        path.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "не должен быть symlink"):
            service.component_pid("telegram")
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")

    def test_live_pid_record_without_start_token_is_not_trusted_on_linux(self):
        if _process_start_token(os.getpid()) is None:
            self.skipTest("process identity is unavailable on this platform")
        path = self._pid_record("telegram", os.getpid())
        record = json.loads(path.read_text(encoding="utf-8"))
        record.pop("start_token")
        path.write_text(json.dumps(record), encoding="utf-8")
        os.chmod(path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "отсутствует start_token"):
            service.component_pid("telegram")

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
        with patch.object(service, "time", _FakeServiceClock()):
            code = service.stop(timeout=1)
        self.assertEqual(code, 1)  # own pid cannot exit; must not SIGKILL
        self.assertTrue(service.telegram_stop_flag().is_file())
        monitor = RuntimeMonitor(TaskStore(self.project).directory)
        self.assertTrue(monitor.read_control()["stop_requested"])

    def test_module_clock_patch_never_mutates_global_time_sleep(self):
        clock = _FakeServiceClock()
        with patch.object(service, "time", clock):
            clock.sleep(0.5)
            self.assertEqual(clock.monotonic(), 0.5)
            self.assertIs(_stdlib_time.sleep, _ORIGINAL_TIME_SLEEP)
            # Real subprocess sleep path is unaffected by service clock mock.
            proc = subprocess.run(
                ["python3", "-c", "import time; time.sleep(0.01)"],
                capture_output=True, timeout=5, check=False,
            )
            self.assertEqual(proc.returncode, 0)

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


if __name__ == "__main__":
    unittest.main()
