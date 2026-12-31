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
        # Telegram is supervised only when it is configured (2026-12-27): an
        # absent config file is the `not_configured` state, not a crash loop.
        # These lifecycle tests exercise the managed Telegram process, so give
        # the fixture a valid controller config inside the isolated XDG root.
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        config_home = Path(self.temp.name) / "config"
        os.environ["XDG_CONFIG_HOME"] = str(config_home)
        def restore_config():
            if self.old_config is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.addCleanup(restore_config)
        telegram_dir = config_home / "ai-team"
        telegram_dir.mkdir(parents=True, exist_ok=True)
        telegram_config = telegram_dir / "telegram-controller.json"
        telegram_config.write_text(json.dumps({
            "schema_version": 1,
            "bot_token": "123456:" + "A" * 30,
            "owner_telegram_id": 42,
        }), encoding="utf-8")
        os.chmod(telegram_config, 0o600)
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

    def _mark_supervisor_alive(self) -> None:
        """The fixture supervisor runs in-process; cmd_status must see it alive."""
        with self.store.update() as state:
            state["supervisor"]["pid"] = os.getpid()
            state["supervisor"]["identity"] = sup.pid_identity(os.getpid())
            state["desired"] = "running"

    def test_status_cli_exit_codes_heartbeat_fresh_and_stale(self):
        self._mark_supervisor_alive()
        self.supervisor.tick()
        parser = sup_mod.build_parser()
        args = parser.parse_args(["--root", str(self.root), "status"])
        self.assertEqual(sup_mod.cmd_status(args), 0,
                         "свежий heartbeat у живого диспетчера = здоров")
        self.set_heartbeat_age("dispatcher", 120)
        self.assertEqual(sup_mod.cmd_status(args), 1,
                         "живой, но молчащий диспетчер = НЕЗДОРОВЬЕ (exit 1)")

    def test_doctor_flags_stale_heartbeat(self):
        self._mark_supervisor_alive()
        self.supervisor.tick()
        parser = sup_mod.build_parser()
        args = parser.parse_args(["--root", str(self.root), "doctor"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sup_mod.cmd_doctor(args)
        self.assertIn("[OK] Компонент dispatcher", buf.getvalue())
        self.set_heartbeat_age("dispatcher", 120)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sup_mod.cmd_doctor(args)
        out = buf.getvalue()
        self.assertIn("[ISSUE] Компонент dispatcher", out)
        self.assertIn("heartbeat устарел", out)


class SupervisorCheckCommandTests(unittest.TestCase):
    """Documented `check-supervisor` / `check-dispatcher` / `recover` must work."""

    @staticmethod
    def _args(root: Path, command: str):
        return sup_mod.build_parser().parse_args(["--root", str(root), command])

    def test_parser_exposes_documented_commands(self):
        parser = sup_mod.build_parser()
        for command in ("check-supervisor", "check-dispatcher", "recover"):
            args = parser.parse_args(["--root", "/tmp/project", command])
            self.assertTrue(callable(args.func), command)

    def test_check_supervisor_delegates_to_doctor(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            args = self._args(root, "check-supervisor")
            with patch.object(sup_mod, "cmd_doctor", return_value=0) as doctor:
                self.assertEqual(sup_mod.cmd_check_supervisor(args), 0)
            doctor.assert_called_once_with(args)

    def test_check_dispatcher_delegates_to_dispatcher_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            args = self._args(root, "check-dispatcher")
            with patch("ai_team.dispatcher._cmd_check", return_value=0) as check:
                self.assertEqual(sup_mod.cmd_check_dispatcher(args), 0)
            check.assert_called_once_with(args)

    def test_recover_marks_lock_free_task_interrupted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            subprocess.run(["git", "-C", str(root), "init"], check=True,
                           capture_output=True)
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.email=ai-team@test",
                 "-c", "user.name=ai-team", "commit", "--allow-empty", "-m", "base"],
                check=True, capture_output=True,
            )
            from ai_team.task_store import TaskStore

            env = {
                "XDG_STATE_HOME": str(Path(td) / "state"),
                "XDG_CONFIG_HOME": str(Path(td) / "config"),
            }
            args = self._args(root, "recover")
            with patch.dict(os.environ, env, clear=False):
                store = TaskStore(root)
                item = store.create("Recover me", "Do the thing", [])
                item_id = item["id"]
                self.assertEqual(store.load(item_id)["status"], "created")
                code = sup_mod.cmd_recover(args)
                self.assertEqual(code, 0)
                recovered = store.load(item_id)
            self.assertEqual(recovered["status"], "interrupted")
            self.assertEqual(recovered["interrupted_stage"], "plan")
            self.assertEqual(recovered["worker_recovery"]["reason"],
                             "task_lock_free_owner_dead")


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


class StoppedDesiredLabelTests(unittest.TestCase):
    def test_status_report_uses_full_word_for_stopped_desired(self):
        status = {
            "desired": "stopped",
            "supervisor": {"alive": False, "pid": None},
            "components": {},
            "tasks": {"queue": 0, "running": 0, "paused": 0, "attention": 0},
            "active_processes": 0,
            "intervention_required": False,
        }
        with patch("ai_team.router_diagnostics.provider_status_snapshot", return_value=[]):
            report = sup_mod.format_autonomy_report(status)
        self.assertIn("Желаемое состояние: остановлен", report)
        self.assertNotIn("Желаемое состояние: останов\n", report)


class TestRecoverGitWorkTreeGuard(unittest.TestCase):
    """`recover` must reject a non-Git project with a message naming the root.

    Historical defect (2026-12-29): `scripts/ai-team-service recover --root <non-git>`
    delegated to the orchestrator, whose error was
    "Текущий каталог не находится внутри Git-репозитория" although the
    offending path was the project root, not the caller's cwd.
    """

    def _run_recover(self, root: Path) -> tuple[int, str, str]:
        args = sup_mod.build_parser().parse_args(["--root", str(root), "recover"])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sup_mod.cmd_recover(args)
        return code, out.getvalue(), err.getvalue()

    def test_is_git_work_tree_true_inside_repo_and_subdir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True,
                           capture_output=True)
            self.assertTrue(sup_mod._is_git_work_tree(root))
            nested = root / "a" / "b"
            nested.mkdir(parents=True)
            self.assertTrue(sup_mod._is_git_work_tree(nested))

    def test_is_git_work_tree_false_outside_repo(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertFalse(sup_mod._is_git_work_tree(Path(td)))

    def test_recover_on_non_git_root_exits_2_with_clear_message(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            with patch.dict(os.environ, {"XDG_STATE_HOME": td}):
                code, out, err = self._run_recover(root)
        self.assertEqual(code, 2)
        self.assertIn(str(root), err)
        self.assertIn("Git", err)
        self.assertNotIn("Текущий каталог", err)
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
