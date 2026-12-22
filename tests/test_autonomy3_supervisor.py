"""AUTONOMY 3.0 — Supervisor lifecycle tests (scenarios 1–11 of the task).

Real ``sleep`` processes back every fake launcher call so PID identity and
liveness checks run against the actual kernel — nothing is mocked away for the
crash/hang/duplicate paths.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import notify as notify_mod
from ai_team import supervision as sup
from ai_team import supervisor as sup_mod


class SleepingLauncher(sup_mod.Launcher):
    """Launcher that owns real ``sleep`` processes (one per component)."""

    def __init__(self):
        self.spawned: list[subprocess.Popen] = []
        self.procs: dict[str, subprocess.Popen] = {}
        self.start_calls = 0
        self.terminate_calls: list[int] = []

    def start(self, root, name, log_path):
        self.start_calls += 1
        process = subprocess.Popen(["sleep", "300"])
        self.spawned.append(process)
        self.procs[name] = process
        return {"pid": process.pid, "identity": sup.pid_identity(process.pid)}

    def poll(self, name):
        process = self.procs.get(name)
        if process is None:
            return None
        code = process.poll()
        if code is not None:
            self.procs.pop(name, None)
        return code

    def _owned(self, pid):
        for process in self.spawned:
            if process.pid == pid:
                return process
        return None

    def terminate(self, pid, identity, grace=5.0):
        self.terminate_calls.append(pid)
        for name, process in list(self.procs.items()):
            if process.pid == pid:
                self.procs.pop(name, None)
        owned = self._owned(pid)
        if not sup.process_matches(pid, identity):
            if owned is not None and owned.poll() is None:
                pass  # zombie below is reaped by poll anyway
            if owned is not None:
                owned.poll()
            return "already-dead"
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            if owned is not None:
                owned.poll()
            return "already-dead"
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if owned is not None:
                if owned.poll() is not None:
                    return "terminated"
            elif not sup.process_matches(pid, identity):
                return "terminated"
            time.sleep(0.02)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        if owned is not None:
            try:
                owned.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            return "killed"
        return "killed"

    def forget(self, name):
        self.procs.pop(name, None)

    def cleanup(self):
        for process in self.spawned:
            if process.poll() is None:
                process.kill()
        for process in self.spawned:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


class SilentPollLauncher(SleepingLauncher):
    """Never reports exits via poll(); forces the supervisor down the PID path."""

    def poll(self, name):
        return None


class CapturingSender:
    """Captures production Notifier output (dedup runs inside Notifier)."""

    def __init__(self):
        self.records: list[tuple[str, str]] = []

    def __call__(self, event, text):
        self.records.append((event, text))


class SupervisorFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        def restore_state():
            if self.old_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = self.old_state
        self.addCleanup(restore_state)
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        def restore_config():
            if self.old_config is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.addCleanup(restore_config)
        # A valid Telegram config keeps the existing crash/restart scenarios
        # meaningful; the optional-component tests remove it explicitly.
        self.write_telegram_config()
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.launcher = SleepingLauncher()
        self.addCleanup(self.launcher.cleanup)
        self.sender = CapturingSender()
        self.notifier = notify_mod.Notifier(self.root, sender=self.sender)
        self.fast_backoff = sup.BackoffPolicy(base=0.01, factor=1.0,
                                              max_delay=0.05, jitter=0.0)
        self.supervisor = self.make_supervisor()
        self.store = sup.SupervisorStateStore(self.root)

    def make_supervisor(self, launcher=None, hang_threshold=5.0):
        return sup_mod.Supervisor(
            self.root,
            launcher=launcher if launcher is not None else self.launcher,
            interval=0.05,
            hang_threshold=hang_threshold,
            backoff=self.fast_backoff,
            budget=sup.RestartBudget(max_restarts=50, window_seconds=3600.0),
            notifier=self.notifier,
        )

    def force_retry_now(self, name):
        with self.store.update() as state:
            record = state["components"][name]
            record["next_retry_at"] = sup.iso_from_ts(time.time() - 1)

    def telegram_config_path(self) -> Path:
        from ai_team.telegram_controller import config_path
        return Path(config_path())

    def write_telegram_config(self, token: str = "123456789:" + "A" * 32,
                              owner: int = 123456789) -> Path:
        path = self.telegram_config_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text(
            json.dumps({
                "schema_version": 1,
                "bot_token": token,
                "owner_telegram_id": owner,
            }),
            encoding="utf-8",
        )
        os.chmod(path, 0o600)
        return path

    def remove_telegram_config(self) -> None:
        path = self.telegram_config_path()
        if path.is_symlink() or path.exists():
            path.unlink()

    def components(self) -> dict:
        return self.store.load()["components"]

    def mark_supervisor_alive(self):
        """Simulate a running Supervisor without spawning a real process."""
        with self.store.update() as state:
            state["supervisor"]["pid"] = os.getpid()
            state["supervisor"]["identity"] = sup.pid_identity(os.getpid())

    def set_heartbeat_age(self, name, age_seconds):
        path = sup.heartbeat_path(self.root, name)
        beat = sup.read_heartbeat(self.root, name) or {
            "schema_version": 1, "component": name, "pid": os.getpid(),
        }
        beat["at"] = sup.iso_from_ts(time.time() - age_seconds)
        sup.write_json_file(path, beat)


class SupervisorStartArgumentTests(unittest.TestCase):
    def test_cmd_start_rejects_missing_project_root_without_spawning(self):
        import argparse
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does-not-exist"
            args = argparse.Namespace(root=str(missing), timeout=1.0)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), patch.object(
                sup_mod, "_spawn_detached_supervisor"
            ) as spawn:
                code = sup_mod.cmd_start(args)

        self.assertEqual(code, 2)
        self.assertIn("Каталог целевого проекта не существует", stderr.getvalue())
        spawn.assert_not_called()


class SupervisorCrashTests(SupervisorFixture):
    """Сценарии 1–2: аварийное завершение Dispatcher / Telegram."""

    def test_scenario1_dispatcher_crash_is_detected_and_restart_scheduled(self):
        self.supervisor.tick()  # launches both components
        state = self.store.load()
        self.assertEqual(state["components"]["dispatcher"]["status"], "running")
        dispatcher_pid = state["components"]["dispatcher"]["pid"]

        # Kill the dispatcher process the way a real crash would.
        self.launcher.procs["dispatcher"].kill()
        self.launcher.procs["dispatcher"].wait(timeout=5)

        events = self.supervisor.tick()
        crashed = [e for e in events if e["event"] == "crashed"
                   and e["component"] == "dispatcher"]
        self.assertEqual(len(crashed), 1)
        self.assertTrue(
            "сигналом" in crashed[0]["reason"] or "кодом" in crashed[0]["reason"],
            crashed[0]["reason"],
        )
        state = self.store.load()
        record = state["components"]["dispatcher"]
        self.assertEqual(record["status"], "crashed")
        self.assertEqual(record["restart_count"], 1)
        self.assertIsNotNone(record["next_retry_at"])
        self.assertNotEqual(record["pid"], dispatcher_pid)
        # Notification sent once for the crash.
        self.assertEqual([e for e, _ in self.sender.records if e == "component_crashed"],
                         ["component_crashed"])

    def test_scenario2_telegram_crash_is_detected_and_restart_scheduled(self):
        self.supervisor.tick()
        self.launcher.procs["telegram"].kill()
        self.launcher.procs["telegram"].wait(timeout=5)
        events = self.supervisor.tick()
        crashed = [e for e in events if e["event"] == "crashed"
                   and e["component"] == "telegram"]
        self.assertEqual(len(crashed), 1)
        record = self.store.load()["components"]["telegram"]
        self.assertEqual(record["status"], "crashed")
        self.assertEqual(record["restart_count"], 1)

    def test_crash_notification_is_deduplicated(self):
        self.supervisor.tick()
        self.launcher.procs["dispatcher"].kill()
        self.launcher.procs["dispatcher"].wait(timeout=5)
        self.supervisor.tick()
        # Simulate another crash immediately: notifications must not spam.
        self.force_retry_now("dispatcher")
        self.supervisor.tick()  # relaunch
        self.launcher.procs["dispatcher"].kill()
        self.launcher.procs["dispatcher"].wait(timeout=5)
        self.supervisor.tick()
        crash_notes = [e for e, _ in self.sender.records if e == "component_crashed"]
        self.assertEqual(len(crash_notes), 1, "нельзя слать падение на каждую попытку")


class SupervisorHangTests(SupervisorFixture):
    """Сценарии 3–5: устаревший heartbeat, зависший процесс, восстановление."""

    def test_scenario3_stale_heartbeat_marks_process_hung(self):
        self.supervisor.tick()
        state = self.store.load()
        pid = state["components"]["dispatcher"]["pid"]
        self.set_heartbeat_age("dispatcher", age_seconds=30)  # > hang_threshold(5)
        events = self.supervisor.tick()
        reasons = [e for e in events if e["event"] == "crashed"
                   and e["component"] == "dispatcher"]
        self.assertEqual(len(reasons), 1)
        self.assertIn("зависший", reasons[0]["reason"])
        self.assertIn("heartbeat", reasons[0]["reason"])
        self.assertIn(pid, self.launcher.terminate_calls)

    def test_scenario4_hung_process_is_actually_killed(self):
        self.supervisor.tick()
        state = self.store.load()
        pid = state["components"]["dispatcher"]["pid"]
        self.assertTrue(sup.process_matches(pid, state["components"]["dispatcher"]["identity"]))
        self.set_heartbeat_age("dispatcher", age_seconds=30)
        self.supervisor.tick()
        self.assertFalse(sup.process_matches(pid, None),
                         "зависший процесс должен быть остановлен")

    def test_scenario5_supervisor_restores_dispatcher_after_hang(self):
        self.supervisor.tick()
        old_pid = self.store.load()["components"]["dispatcher"]["pid"]
        self.set_heartbeat_age("dispatcher", age_seconds=30)
        self.supervisor.tick()  # hang → crash → scheduled retry
        self.force_retry_now("dispatcher")
        events = self.supervisor.tick()
        started = [e for e in events if e["event"] == "started"
                   and e["component"] == "dispatcher"]
        self.assertEqual(len(started), 1)
        record = self.store.load()["components"]["dispatcher"]
        self.assertEqual(record["status"], "running")
        self.assertNotEqual(record["pid"], old_pid)
        self.assertTrue(sup.process_matches(record["pid"], record["identity"]))
        self.assertEqual(record["restart_count"], 1)


class SupervisorPidReuseTests(SupervisorFixture):
    """Сценарий 7: PID был повторно использован другой системой."""

    def test_scenario7_pid_reuse_is_detected_as_crash_not_adopted(self):
        self.supervisor.tick()
        with self.store.update() as state:
            record = state["components"]["dispatcher"]
            record["status"] = "running"
            record["pid"] = 999_999
            record["identity"] = "12345"
            record["started_at"] = sup.iso_from_ts(time.time() - 60)
        # Same PID is alive but belongs to a different process (identity mismatch).
        with patch.object(sup_mod, "process_matches", side_effect=lambda pid, ident: False), \
                patch.object(sup_mod, "_pid_exists", return_value=True):
            events = self.supervisor.tick()
        crashed = [e for e in events if e["event"] == "crashed"
                   and e["component"] == "dispatcher"]
        self.assertEqual(len(crashed), 1)
        self.assertIn("PID повторно использован", crashed[0]["reason"])
        record = self.store.load()["components"]["dispatcher"]
        self.assertEqual(record["status"], "crashed")
        self.assertEqual(record["restart_count"], 1)


class SupervisorDuplicateTests(SupervisorFixture):
    """Сценарий 6: Supervisor не создаёт дубликат процесса."""

    def test_scenario6_running_component_is_not_relaunched(self):
        self.supervisor.tick()
        first_pid = self.store.load()["components"]["dispatcher"]["pid"]
        start_calls = self.launcher.start_calls
        for _ in range(3):
            self.supervisor.tick()
        self.assertEqual(self.launcher.start_calls, start_calls,
                         "живой компонент не должен запускаться повторно")
        self.assertEqual(self.store.load()["components"]["dispatcher"]["pid"], first_pid)

    def test_scenario6_second_supervisor_instance_is_rejected(self):
        self.supervisor.acquire_instance_lock()
        try:
            second = self.make_supervisor()
            with self.assertRaises(sup.DuplicateInstanceError):
                second.acquire_instance_lock()
        finally:
            self.supervisor.release_instance_lock()

    def test_scenario6_launch_race_does_not_duplicate_live_process(self):
        self.supervisor.tick()
        # A record claims the process died but it is actually alive: the launch
        # path must adopt the live process instead of spawning a duplicate.
        with self.store.update() as state:
            record = state["components"]["dispatcher"]
            record["status"] = "crashed"
            record["next_retry_at"] = sup.iso_from_ts(time.time() - 1)
        start_calls = self.launcher.start_calls
        self.supervisor.tick()
        record = self.store.load()["components"]["dispatcher"]
        self.assertEqual(record["status"], "running")
        self.assertEqual(self.launcher.start_calls, start_calls,
                         "нельзя запустить второй экземпляр над живым процессом")


class SupervisorGracefulStopTests(SupervisorFixture):
    """Сценарий 8: штатная остановка не вызывает автоматический рестарт."""

    def test_scenario8_graceful_stop_does_not_restart(self):
        self.supervisor.tick()
        start_calls = self.launcher.start_calls
        with self.store.update() as state:
            state["desired"] = "stopped"
        events = self.supervisor.tick()
        self.assertTrue(any(e["event"] == "stopped" for e in events))
        self.assertEqual(self.launcher.start_calls, start_calls)
        restart_counts = {name: rec.get("restart_count")
                          for name, rec in self.store.load()["components"].items()}
        # Further ticks keep it stopped.
        self.supervisor.tick()
        self.assertEqual(self.launcher.start_calls, start_calls)
        for record in self.store.load()["components"].values():
            self.assertEqual(record["status"], "graceful")
            self.assertIsNone(record["pid"])
        self.assertEqual(
            restart_counts,
            {name: rec.get("restart_count")
             for name, rec in self.store.load()["components"].items()},
            "штатная остановка не увеличивает счётчик аварий",
        )

    def test_stopped_desired_state_prevents_any_launch(self):
        with self.store.update() as state:
            state["desired"] = "stopped"
        events = self.supervisor.tick()
        self.assertEqual(self.launcher.start_calls, 0)
        self.assertEqual(events, [])

    def test_shutdown_terminates_children_and_persists_state(self):
        self.supervisor.tick()
        pids = [rec["pid"] for rec in self.store.load()["components"].values()]
        self.assertTrue(all(sup.process_matches(pid, None) for pid in pids))
        self.supervisor.shutdown()
        for pid in pids:
            self.assertFalse(sup.process_matches(pid, None))
        for record in self.store.load()["components"].values():
            self.assertEqual(record["status"], "graceful")


class SupervisorBackoffBudgetTests(SupervisorFixture):
    """Сценарии 9–10: backoff и сохранение бюджета перезапусков."""

    def test_scenario9_backoff_delay_scheduled_after_crash(self):
        self.supervisor.tick()
        now = time.time()
        self.launcher.procs["dispatcher"].kill()
        self.launcher.procs["dispatcher"].wait(timeout=5)
        self.supervisor.tick()
        record = self.store.load()["components"]["dispatcher"]
        retry_at = sup.ts_from_iso(record["next_retry_at"])
        self.assertIsNotNone(retry_at)
        self.assertGreaterEqual(retry_at, now)
        # fast_backoff max is 0.05 s; iso timestamps are ceil'd to whole
        # seconds so allow up to one second of granularity on top.
        self.assertLessEqual(retry_at, now + 1.1)

    def test_scenario10_restart_budget_persists_and_blocks(self):
        # Start both components, then simulate a dispatcher that has already
        # burned the whole restart budget.
        self.supervisor.tick()
        with self.store.update() as state:
            record = state["components"]["dispatcher"]
            record.update({
                "status": "crashed",
                "pid": None,
                "identity": None,
                "restart_count": 7,
                "restart_times": [time.time() - 5] * 7,
                "next_retry_at": sup.iso_from_ts(time.time() - 1),
                "last_exit_reason": "падает при старте",
            })
        supervisor = self.make_supervisor()
        supervisor.budget = sup.RestartBudget(max_restarts=5, window_seconds=3600.0)
        start_calls = self.launcher.start_calls
        events = supervisor.tick()
        record = self.store.load()["components"]["dispatcher"]
        self.assertEqual(record["status"], "waiting_budget")
        self.assertEqual(self.launcher.start_calls, start_calls,
                         "при исчерпанном бюджете новый процесс не запускается")
        self.assertIsNotNone(record["next_retry_at"])
        self.assertEqual([e["event"] for e in events], ["retry_budget_exhausted"])
        # Budget state survived in the state file (restart_count preserved).
        self.assertEqual(record["restart_count"], 7)
        # Second tick must not repeat the notification (dedup).
        supervisor.tick()
        self.assertEqual(
            [e for e, _ in self.sender.records if e == "retry_budget_exhausted"],
            ["retry_budget_exhausted"],
        )
        # After the budget window frees up the component is allowed again.
        with self.store.update() as state:
            record = state["components"]["dispatcher"]
            record["restart_times"] = [time.time() - 7200] * 7
            record["next_retry_at"] = sup.iso_from_ts(time.time() - 1)
        events = supervisor.tick()
        self.assertIn("started", [e["event"] for e in events])
        self.assertEqual(self.launcher.start_calls, start_calls + 1)


class SupervisorStateRestoreTests(SupervisorFixture):
    """Сценарий 11: Supervisor восстанавливает сохранённое состояние."""

    def test_scenario11_new_supervisor_instance_restores_state(self):
        # First instance records a crash and shuts down.
        self.supervisor.tick()
        self.launcher.procs["telegram"].kill()
        self.launcher.procs["telegram"].wait(timeout=5)
        self.supervisor.tick()
        self.supervisor.shutdown()
        saved = self.store.load()
        self.assertEqual(saved["components"]["telegram"]["status"], "crashed")
        saved_count = saved["components"]["telegram"]["restart_count"]
        self.assertEqual(saved_count, 1)

        # A brand-new instance (fresh process simulation) restores from disk.
        fresh_launcher = SleepingLauncher()
        self.addCleanup(fresh_launcher.cleanup)
        fresh = self.make_supervisor(launcher=fresh_launcher)
        with self.store.update() as state:
            state["components"]["telegram"]["next_retry_at"] = sup.iso_from_ts(
                time.time() - 1)
        events = fresh.tick()
        self.assertIn("started", [e["event"] for e in events])
        record = self.store.load()["components"]["telegram"]
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["restart_count"], saved_count,
                         "счётчик рестартов должен переживать перезапуск Supervisor")
        # Both components are restored after the supervisor restart.
        self.assertEqual(fresh_launcher.start_calls, 2)
        self.assertEqual(self.store.load()["components"]["dispatcher"]["status"], "running")

    def test_desired_state_survives_restart(self):
        with self.store.update() as state:
            state["desired"] = "stopped"
        fresh = self.make_supervisor()
        fresh.tick()
        self.assertEqual(self.launcher.start_calls, 0)
        self.assertEqual(fresh.store.load()["desired"], "stopped")


class SupervisorReportingTests(SupervisorFixture):
    def test_status_report_exposes_required_autonomy_fields(self):
        self.supervisor.tick()
        self.launcher.procs["dispatcher"].kill()
        self.launcher.procs["dispatcher"].wait(timeout=5)
        self.supervisor.tick()
        status = sup.collect_autonomy_status(self.root)
        report = sup_mod.format_autonomy_report(status)
        self.assertIn("Supervisor", report)
        self.assertIn("перезапусков", report)
        self.assertIn("последнее падение", report)
        self.assertIn("следующая попытка", report)
        self.assertIn("вмешательство", report.lower())
        self.assertEqual(status["components"]["dispatcher"]["restart_count"], 1)
        self.assertIn("dispatcher", status["components"])

    def test_status_cli_exit_codes(self):
        with self.store.update() as state:
            state["desired"] = "stopped"
        parser = sup_mod.build_parser()
        args = parser.parse_args(["--root", str(self.root), "status"])
        self.assertEqual(sup_mod.cmd_status(args), 0)
        with self.store.update() as state:
            state["desired"] = "running"
        # desired=running but nothing is actually running → unhealthy exit 1.
        self.assertEqual(sup_mod.cmd_status(args), 1)


class FailingStartLauncher(sup_mod.Launcher):
    """start() всегда падает — компонент запустить невозможно."""

    def start(self, root, name, log_path):
        raise FileNotFoundError("нет бинаря")

    def poll(self, name):
        return None

    def terminate(self, pid, identity, grace=5.0):
        return "already-dead"

    def forget(self, name):
        pass


class SupervisorStartFailureTests(SupervisorFixture):
    """Сбой spawn — та же дисциплина, что и авария: счётчик, растущий
    backoff, уведомления и rolling-бюджет (без вечных молчаливых повторов)."""

    def _make(self, backoff, budget):
        return sup_mod.Supervisor(
            self.root, launcher=FailingStartLauncher(), interval=0.05,
            hang_threshold=5.0, backoff=backoff, budget=budget,
            notifier=self.notifier,
        )

    def test_start_failure_increments_restart_count_and_schedules_backoff(self):
        supervisor = self._make(
            sup.BackoffPolicy(base=60.0, factor=3.0, max_delay=3600.0, jitter=0.0),
            sup.RestartBudget(max_restarts=50, window_seconds=3600.0),
        )
        events = supervisor.tick()
        record = self.store.load()["components"]["dispatcher"]
        self.assertEqual(record["status"], "crashed")
        self.assertEqual(record["restart_count"], 1)
        start_events = [e for e in events if e["event"] == "start_failed"]
        self.assertTrue(start_events)
        self.assertEqual(start_events[0]["restart_count"], 1)
        self.assertIsNotNone(record.get("next_retry_at"))
        self.assertIsNotNone(record.get("last_error"))

    def test_start_failure_backoff_escalates_between_attempts(self):
        supervisor = self._make(
            sup.BackoffPolicy(base=60.0, factor=3.0, max_delay=3600.0, jitter=0.0),
            sup.RestartBudget(max_restarts=50, window_seconds=3600.0),
        )
        supervisor.tick()
        first = sup.ts_from_iso(
            self.store.load()["components"]["dispatcher"]["next_retry_at"])
        self.force_retry_now("dispatcher")
        supervisor.tick()
        second = sup.ts_from_iso(
            self.store.load()["components"]["dispatcher"]["next_retry_at"])
        # Попытка №2 планируется заметно дальше, чем №1 (exponential backoff).
        self.assertGreater(second, first + 50)

    def test_start_failure_notifies_owner(self):
        supervisor = self._make(
            sup.BackoffPolicy(base=60.0, factor=3.0, max_delay=3600.0, jitter=0.0),
            sup.RestartBudget(max_restarts=50, window_seconds=3600.0),
        )
        supervisor.tick()
        events = [e for e, _ in self.sender.records]
        self.assertIn("component_start_failed", events)

    def test_start_failure_escalates_to_restart_budget(self):
        supervisor = self._make(
            sup.BackoffPolicy(base=1.0, factor=1.0, max_delay=1.0, jitter=0.0),
            sup.RestartBudget(max_restarts=3, window_seconds=3600.0),
        )
        supervisor.tick()
        for _ in range(4):
            self.force_retry_now("dispatcher")
            supervisor.tick()
        record = self.store.load()["components"]["dispatcher"]
        self.assertEqual(record["status"], "waiting_budget")
        self.assertGreaterEqual(record["restart_count"], 3)
        events = [e for e, _ in self.sender.records]
        self.assertIn("retry_budget_exhausted", events)


class SupervisorTelegramOptionalTests(SupervisorFixture):
    """Telegram is optional: absence must not crash-loop, invalidity must be loud."""

    def test_telegram_not_configured_dispatcher_runs_without_restarts(self):
        self.remove_telegram_config()
        events: list[dict] = []
        for _ in range(5):
            events.extend(self.supervisor.tick())
        state = self.components()
        self.assertEqual(state["dispatcher"]["status"], "running")
        self.assertEqual(state["telegram"]["status"], "not_configured")
        self.assertEqual(state["telegram"]["restart_count"], 0)
        self.assertEqual(self.launcher.start_calls, 1,
                         "без конфига Telegram не должен запускаться")
        telegram_events = [e for e in events if e["component"] == "telegram"]
        self.assertFalse([e for e in telegram_events
                          if e["event"] in {"crashed", "started"}],
                         "отсутствие конфига не должно выглядеть как падение")
        self.assertTrue(all(e["event"] == "telegram_not_configured"
                            for e in telegram_events))
        # Stable after more ticks: no hidden restart loop.
        self.supervisor.tick()
        state = self.components()
        self.assertEqual(state["telegram"]["status"], "not_configured")
        self.assertEqual(state["telegram"]["restart_count"], 0)
        self.assertEqual(self.launcher.start_calls, 1)

    def test_telegram_configured_starts_both_components(self):
        self.remove_telegram_config()
        self.supervisor.tick()
        dispatcher_pid = self.components()["dispatcher"]["pid"]
        self.assertEqual(self.components()["telegram"]["status"], "not_configured")
        self.write_telegram_config()
        events = self.supervisor.tick()
        self.assertIn("started", [e["event"] for e in events
                                 if e["component"] == "telegram"])
        state = self.components()
        self.assertEqual(state["telegram"]["status"], "running")
        self.assertEqual(state["dispatcher"]["status"], "running")
        self.assertEqual(state["dispatcher"]["pid"], dispatcher_pid,
                         "добавление конфига не должно пересоздавать Dispatcher")
        self.assertEqual(state["telegram"]["restart_count"], 0)
        self.assertTrue(sup.process_matches(
            state["telegram"]["pid"], state["telegram"]["identity"]))

    def test_telegram_valid_config_starts_both_from_fresh_state(self):
        events = self.supervisor.tick()
        started = [e["component"] for e in events if e["event"] == "started"]
        self.assertIn("dispatcher", started)
        self.assertIn("telegram", started)
        state = self.components()
        self.assertEqual(state["dispatcher"]["status"], "running")
        self.assertEqual(state["telegram"]["status"], "running")
        self.assertTrue(sup.process_matches(
            state["telegram"]["pid"], state["telegram"]["identity"]))

    def test_telegram_invalid_config_is_explicit_and_not_retried(self):
        self.remove_telegram_config()
        self.supervisor.tick()
        self.write_telegram_config(token="not-a-token")
        events = self.supervisor.tick()
        telegram = self.components()["telegram"]
        self.assertEqual(telegram["status"], "misconfigured")
        self.assertEqual(telegram["restart_count"], 0)
        self.assertEqual(self.launcher.start_calls, 1)
        self.assertFalse([e for e in events if e["component"] == "telegram"
                          and e["event"] in {"crashed", "started"}])
        for _ in range(5):
            self.supervisor.tick()
        telegram = self.components()["telegram"]
        self.assertEqual(telegram["status"], "misconfigured")
        self.assertEqual(telegram["restart_count"], 0)
        self.assertEqual(self.launcher.start_calls, 1)
        self.assertIn("некорректный", telegram["last_error"].lower())
        self.assertEqual(self.components()["dispatcher"]["status"], "running",
                         "Dispatcher не должен останавливаться из-за Telegram")

    def test_telegram_unsafe_permissions_are_misconfigured_not_absent(self):
        self.remove_telegram_config()
        self.supervisor.tick()
        self.write_telegram_config()
        os.chmod(self.telegram_config_path(), 0o644)
        events = self.supervisor.tick()
        telegram = self.components()["telegram"]
        self.assertEqual(telegram["status"], "misconfigured")
        self.assertEqual(telegram["restart_count"], 0)
        self.assertEqual(self.launcher.start_calls, 1)
        self.assertIn("права", telegram["last_error"].lower())
        self.assertFalse([e for e in events if e["component"] == "telegram"
                          and e["event"] in {"crashed", "started"}])

    def test_telegram_recovers_after_fix_without_reset(self):
        self.remove_telegram_config()
        self.supervisor.tick()
        self.write_telegram_config(token="bad")
        self.supervisor.tick()
        self.assertEqual(self.components()["telegram"]["status"], "misconfigured")
        self.write_telegram_config()
        events = self.supervisor.tick()
        self.assertEqual(self.components()["telegram"]["status"], "running")
        self.assertIn("started", [e["event"] for e in events
                                 if e["component"] == "telegram"])
        self.assertEqual(self.components()["dispatcher"]["status"], "running")

    def test_telegram_config_removed_while_running_is_stopped_not_restarted(self):
        self.supervisor.tick()
        self.assertEqual(self.components()["telegram"]["status"], "running")
        self.remove_telegram_config()
        self.supervisor.tick()
        telegram = self.components()["telegram"]
        self.assertEqual(telegram["status"], "not_configured")
        self.assertEqual(telegram["restart_count"], 0)
        self.assertEqual(self.launcher.start_calls, 2)  # dispatcher + one telegram
        self.assertEqual(self.components()["dispatcher"]["status"], "running")

    def test_status_and_doctor_report_telegram_absence_as_ok(self):
        self.remove_telegram_config()
        self.supervisor.tick()
        self.mark_supervisor_alive()
        parser = sup_mod.build_parser()
        args = parser.parse_args(["--root", str(self.root), "status"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sup_mod.cmd_status(args)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Telegram: ⚪ NOT_CONFIGURED", text)
        self.assertIn("локальное использование доступно", text)
        doctor = parser.parse_args(["--root", str(self.root), "doctor"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sup_mod.cmd_doctor(doctor)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("not_configured", text)
        self.assertIn("локальное использование доступно", text)

    def test_status_and_doctor_fail_loudly_for_invalid_telegram_config(self):
        self.remove_telegram_config()
        self.supervisor.tick()
        self.write_telegram_config(token="bad-token")
        self.supervisor.tick()
        self.mark_supervisor_alive()
        parser = sup_mod.build_parser()
        args = parser.parse_args(["--root", str(self.root), "status"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sup_mod.cmd_status(args)
        self.assertEqual(code, 1)
        self.assertIn("MISCONFIGURED", out.getvalue())
        doctor = parser.parse_args(["--root", str(self.root), "doctor"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sup_mod.cmd_doctor(doctor)
        self.assertEqual(code, 1)
        text = out.getvalue()
        self.assertIn("misconfigured", text)
        self.assertIn("недействительна", text)


if __name__ == "__main__":
    unittest.main()
