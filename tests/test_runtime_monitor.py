from __future__ import annotations

import fcntl
import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from ai_team.runtime_monitor import (
    EventStore,
    InstanceLease,
    RuntimeMonitor,
    _process_start_token,
    event_metrics,
)
from ai_team.task_store import TaskStore


class RuntimeMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / "state"
        self.directory.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_event_ids_are_durable_and_cursor_resumes_after_reopen(self) -> None:
        first = EventStore(self.directory)
        one = first.emit("task.created", task_id="0123456789", payload={"title": "Demo"})
        two = first.emit("task.started", task_id="0123456789", payload={"stage": "plan"})
        reopened = EventStore(self.directory)
        self.assertEqual([one["id"], two["id"]], [1, 2])
        self.assertEqual([2], [event["id"] for event in reopened.read_events(after_id=1)])
        self.assertEqual(2, reopened.tail(1)[0]["id"])
        reopened.save_cursor(2)
        self.assertEqual(2, EventStore(self.directory).load_cursor())

    def test_concurrent_event_writers_get_unique_monotonic_ids(self) -> None:
        journal = EventStore(self.directory)
        errors: list[Exception] = []

        def write_events() -> None:
            try:
                for _ in range(15):
                    journal.emit("worker.heartbeat", payload={"workers": 1})
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=write_events) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual([], errors)
        events = journal.tail(100)
        self.assertEqual(90, len(events))
        self.assertEqual(list(range(1, 91)), [event["id"] for event in events])

    def test_event_payload_redacts_secrets_before_persistence(self) -> None:
        journal = EventStore(self.directory)
        journal.emit(
            "task.failed",
            payload={"error": "provider rejected token sk-12345678901234567890"},
        )
        raw = (self.directory / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("sk-12345678901234567890", raw)
        self.assertIn("[секрет скрыт]", raw)

    def test_control_channel_is_atomic_validated_and_persistent(self) -> None:
        monitor = RuntimeMonitor(self.directory)
        saved = monitor.update_control(enabled=False, paused=True, workers=3, notifications=False)
        reopened = RuntimeMonitor(self.directory)
        loaded = reopened.read_control()
        self.assertEqual(saved["updated_at"], loaded["updated_at"])
        self.assertFalse(loaded["enabled"])
        self.assertTrue(loaded["paused"])
        self.assertEqual(3, loaded["workers"])
        self.assertFalse(loaded["notifications"])
        with self.assertRaisesRegex(ValueError, "1 до 4"):
            reopened.update_control(workers=5)
        with self.assertRaisesRegex(ValueError, "bool"):
            reopened.update_control(enabled=1)

    def test_snapshot_reports_real_pid_heartbeat_workers_and_waiting_tasks(self) -> None:
        monitor = RuntimeMonitor(self.directory)
        pid = os.getpid()
        monitor.update_runtime(
            state="running",
            pid=pid,
            pid_start_token=_process_start_token(pid),
            started_at=datetime.now(timezone.utc).isoformat(),
            worker_count=1,
            active_task_ids=["0123456789"],
        )
        tasks = [
            {"id": "0123456789", "status": "executing", "auto_pipeline": True,
             "auto_pipeline_complete": False, "isolate": True},
            {"id": "1123456789", "status": "planned", "auto_pipeline": True,
             "auto_pipeline_complete": False, "isolate": True},
            {"id": "2123456789", "status": "planned", "auto_pipeline": True,
             "auto_pipeline_complete": False, "isolate": True},
        ]
        snapshot = monitor.snapshot(tasks)
        self.assertEqual("running", snapshot["state"])
        self.assertEqual(pid, snapshot["pid"])
        self.assertEqual(1, snapshot["workers"])
        self.assertEqual(2, snapshot["queued"])
        self.assertEqual(1, len(snapshot["active_tasks"]))
        self.assertIsNotNone(snapshot["heartbeat_at"])

    def test_heartbeat_is_marked_stale_when_timestamp_is_old(self) -> None:
        monitor = RuntimeMonitor(self.directory)
        pid = os.getpid()
        monitor.update_runtime(
            state="running", pid=pid, pid_start_token=_process_start_token(pid),
            worker_count=1,
        )
        runtime = monitor.read_runtime()
        runtime["heartbeat_at"] = "2020-01-01T00:00:00+00:00"
        (monitor.runtime_directory / "dispatcher-runtime.json").write_text(
            __import__("json").dumps(runtime), encoding="utf-8",
        )
        snapshot = monitor.snapshot([])
        self.assertEqual("stale", snapshot["state"])

    def test_long_running_stage_distinguishes_held_and_free_task_locks(self) -> None:
        monitor = RuntimeMonitor(self.directory)
        task = {
            "id": "0123456789",
            "status": "executing",
            "active_stage": "execute",
            "updated_at": "2020-01-01T00:00:00+00:00",
        }
        lock_path = self.directory / "task-0123456789.lock"
        with lock_path.open("a+") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            snapshot = monitor.snapshot([task])
            self.assertEqual(1, len(snapshot["long_running_tasks"]))
            self.assertTrue(snapshot["long_running_tasks"][0]["lock_held"])
            self.assertEqual([], snapshot["stale_tasks"])
            self.assertEqual(1, snapshot["external_workers"])
            self.assertEqual(1, snapshot["workers"])
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

        snapshot = monitor.snapshot([task])
        self.assertFalse(snapshot["long_running_tasks"][0]["lock_held"])
        self.assertEqual(1, len(snapshot["stale_tasks"]))

    def test_runtime_rejects_pid_reuse_using_process_start_token(self) -> None:
        monitor = RuntimeMonitor(self.directory)
        monitor.update_runtime(
            state="running",
            pid=os.getpid(),
            pid_start_token="not-the-current-process-start-time",
            worker_count=1,
        )
        snapshot = monitor.snapshot([])
        self.assertEqual("stopped", snapshot["state"])
        self.assertIsNone(snapshot["pid"])

    def test_instance_lease_rejects_second_dispatcher(self) -> None:
        path = self.directory / "watch-all.instance.lock"
        with InstanceLease(path):
            with self.assertRaisesRegex(RuntimeError, "уже запущен"):
                with InstanceLease(path):
                    self.fail("second instance must never acquire the lease")

    def test_metrics_use_only_recorded_stage_event_pairs(self) -> None:
        events = [
            {"id": 1, "type": "task.created", "task_id": "0123456789",
             "at": "2026-12-19T09:59:50+00:00", "payload": {}},
            {"id": 2, "type": "task.started", "task_id": "0123456789",
             "at": "2026-12-19T10:00:00+00:00", "payload": {}},
            {"id": 3, "type": "task.stage_started", "task_id": "0123456789",
             "at": "2026-12-19T10:00:00+00:00", "payload": {"stage": "execute", "agent": "coder"}},
            {"id": 4, "type": "task.stage_completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:30+00:00", "payload": {"stage": "execute", "agent": "coder"}},
            {"id": 5, "type": "task.retrying", "task_id": "0123456789",
             "at": "2026-12-19T10:00:30+00:00", "payload": {}},
            {"id": 6, "type": "router.requested", "task_id": "0123456789",
             "at": "2026-12-19T10:00:31+00:00", "payload": {"agent": "coder"}},
            {"id": 7, "type": "router.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:33+00:00",
             "payload": {"agent": "coder", "provider": "test", "model": "model", "total_tokens": 10}},
            {"id": 8, "type": "router.failed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:34+00:00", "payload": {"agent": "reviewer"}},
            {"id": 9, "type": "task.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:01:00+00:00", "payload": {}},
        ]
        metrics = event_metrics(events)
        self.assertEqual(30, metrics["stage_durations"]["execute"]["average_seconds"])
        self.assertEqual(1, metrics["retries"])
        self.assertEqual(1, metrics["router_requests"])
        self.assertEqual(1, metrics["router_failures"])
        self.assertEqual(2, metrics["average_router_latency_seconds"])
        self.assertEqual(70, metrics["average_task_seconds"])
        self.assertEqual(10, metrics["average_queue_wait_seconds"])
        self.assertEqual(10, metrics["measured_router_tokens"])
        self.assertEqual(1, metrics["worker_performance"]["coder"]["completed_stages"])

    def test_event_metrics_by_task_includes_tokens_cached_and_stages(self) -> None:
        events = [
            {"id": 1, "type": "task.created", "task_id": "0123456789",
             "at": "2026-12-19T10:00:00+00:00", "payload": {}},
            {"id": 2, "type": "task.started", "task_id": "0123456789",
             "at": "2026-12-19T10:00:05+00:00", "payload": {}},
            {"id": 3, "type": "task.stage_started", "task_id": "0123456789",
             "at": "2026-12-19T10:00:10+00:00", "payload": {"stage": "execute", "agent": "coder"}},
            {"id": 4, "type": "task.stage_completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:40+00:00", "payload": {"stage": "execute", "agent": "coder"}},
            {"id": 5, "type": "router.requested", "task_id": "0123456789",
             "at": "2026-12-19T10:00:41+00:00", "payload": {"agent": "coder"}},
            {"id": 6, "type": "router.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:43+00:00",
             "payload": {"agent": "coder", "provider": "test", "model": "model",
                         "total_tokens": 100, "cached_tokens": 40}},
            {"id": 7, "type": "task.retrying", "task_id": "0123456789",
             "at": "2026-12-19T10:00:44+00:00", "payload": {}},
            {"id": 8, "type": "task.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:01:00+00:00", "payload": {}},
        ]
        metrics = event_metrics(events)
        task = metrics["by_task"]["0123456789"]
        self.assertEqual("completed", task["status"])
        self.assertEqual(1, task["retries"])
        self.assertEqual(1, task["router_requests"])
        self.assertEqual(100, task["router_tokens"])
        self.assertEqual(40, task["router_cached_tokens"])
        self.assertEqual(1, task["stages"]["execute"]["count"])
        self.assertEqual(30.0, task["stages"]["execute"]["total_seconds"])
        self.assertEqual(100, metrics["measured_router_tokens"])
        self.assertEqual(40, metrics["measured_router_cached_tokens"])
        detail = metrics["router_model_detail"]["test/model|coder"]
        self.assertEqual(1, detail["calls"])
        self.assertEqual(0, detail["failures"])
        self.assertEqual(2.0, detail["average_latency_seconds"])

    def test_event_metrics_ignores_invalid_cached_tokens_and_sums_per_model(self):
        events = [
            {"id": 1, "type": "task.created", "task_id": "0123456789",
             "at": "2026-12-19T10:00:00+00:00", "payload": {}},
            {"id": 2, "type": "router.requested", "task_id": "0123456789",
             "at": "2026-12-19T10:00:01+00:00", "payload": {"agent": "coder"}},
            {"id": 3, "type": "router.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:02+00:00",
             "payload": {"agent": "coder", "provider": "test", "model": "model-a",
                         "total_tokens": 100, "cached_tokens": 40}},
            {"id": 4, "type": "router.requested", "task_id": "0123456789",
             "at": "2026-12-19T10:00:03+00:00", "payload": {"agent": "coder"}},
            {"id": 5, "type": "router.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:04+00:00",
             "payload": {"agent": "coder", "provider": "test", "model": "model-b",
                         "total_tokens": 50, "cached_tokens": True}},
            {"id": 6, "type": "router.requested", "task_id": "0123456789",
             "at": "2026-12-19T10:00:05+00:00", "payload": {"agent": "coder"}},
            {"id": 7, "type": "router.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:06+00:00",
             "payload": {"agent": "coder", "provider": "test", "model": "model-b",
                         "total_tokens": 25, "cached_tokens": "30"}},
            {"id": 8, "type": "task.completed", "task_id": "0123456789",
             "at": "2026-12-19T10:00:10+00:00", "payload": {}},
        ]
        metrics = event_metrics(events)
        self.assertEqual(175, metrics["measured_router_tokens"])
        self.assertEqual(40, metrics["measured_router_cached_tokens"])
        self.assertEqual(40, metrics["router_models"]["test/model-a"]["cached_tokens"])
        self.assertEqual(0, metrics["router_models"]["test/model-b"]["cached_tokens"])

    def test_task_store_publishes_stage_transitions_to_shared_journal(self) -> None:
        old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.directory / "xdg")
        try:
            root = self.directory / "project"
            root.mkdir()
            store = TaskStore(root)
            item = store.create(
                "Event test", "Record task lifecycle", [], planner_mode="router",
            )
            item["status"] = "planning"
            item["active_stage"] = "plan"
            store.save(item)
            item["status"] = "planned"
            item["active_stage"] = ""
            store.save(item)
            events = EventStore(store.directory / "runtime").tail(20)
            kinds = [event["type"] for event in events]
            self.assertIn("task.created", kinds)
            self.assertIn("task.started", kinds)
            self.assertIn("task.stage_started", kinds)
            self.assertIn("agent.started", kinds)
            self.assertIn("task.stage_completed", kinds)
            self.assertIn("agent.stopped", kinds)
        finally:
            if old_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_state

    def test_measurement_fields_survive_redaction_but_credentials_do_not(self) -> None:
        journal = EventStore(self.directory)
        journal.emit(
            "router.completed",
            payload={
                "total_tokens": 321,
                "pid_start_token": "987654",
                "api_token": "do-not-store-this-secret",
            },
        )
        payload = journal.tail(1)[0]["payload"]
        self.assertEqual(321, payload["total_tokens"])
        self.assertEqual("987654", payload["pid_start_token"])
        self.assertEqual("[секрет скрыт]", payload["api_token"])

    def test_runtime_files_do_not_pollute_task_store_listing(self) -> None:
        root = self.directory / "project-list"
        root.mkdir()
        store = TaskStore(root)
        monitor = RuntimeMonitor(store.directory)
        monitor.update_control(workers=3, paused=True)
        monitor.update_runtime(state="running", pid=os.getpid(), worker_count=1)
        task = store.create("One real task", "Keep listing clean", [])
        listed = store.list()
        self.assertEqual([task["id"]], [item["id"] for item in listed])
        self.assertEqual([], store.last_list_errors)
        self.assertTrue((monitor.runtime_directory / "dispatcher-control.json").is_file())
        self.assertTrue((monitor.runtime_directory / "dispatcher-runtime.json").is_file())

    def test_read_only_auto_pipeline_completion_is_recorded(self) -> None:
        old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.directory / "xdg")
        try:
            root = self.directory / "readonly-project"
            root.mkdir()
            store = TaskStore(root)
            item = store.create(
                "Read-only", "Research only", [], auto_pipeline=True, isolate=True,
            )
            item["status"] = "planned"
            item["auto_pipeline_complete"] = True
            store.save(item)
            events = EventStore(store.directory / "runtime").tail(20)
            self.assertIn("task.completed", [event["type"] for event in events])
        finally:
            if old_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_state



if __name__ == "__main__":
    unittest.main()
