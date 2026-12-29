"""AUTONOMY 2.0 / O6 (Part B): stuck-worker detection & recovery.

B6 acceptance coverage:
- dead worker → task marked interrupted (kernel lock truth) with
  worker_recovery metadata and a single `worker.recovered` event;
- stale heartbeat → `worker.hung` notified once per hour, task NEVER failed
  for running long and never killed;
- pid + start_token anti-reuse (PID reuse never reads as alive);
- busy task lock → skipped, no double execution;
- restart reconciliation with exclude set (dispatcher live tasks untouched);
- worker registry lifecycle (cli slot register/drop, dispatcher refresh);
- dispatcher stall detection with durable once-per-hour dedup.
"""
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_worker_rec", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)

from ai_team import leases  # noqa: E402
from ai_team.runtime_monitor import EventStore, RuntimeMonitor  # noqa: E402
from ai_team.task_store import TaskStore  # noqa: E402

ACTIVE = {"planning", "executing", "reviewing"}


def _backdate(root: Path, task_id: str, seconds: float) -> None:
    path = TaskStore(root).task_path(task_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    stamp = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    data["updated_at"] = stamp.isoformat(timespec="seconds")
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o600)


def _event_types(root: Path) -> list[str]:
    events = EventStore(TaskStore(root).directory / "runtime").tail(50)
    return [event.get("type") for event in events]


class WorkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.store = TaskStore(self.root)
        self.monitor = RuntimeMonitor(self.store.directory)

    def _active_task(self, status="executing", stage="execute"):
        item = self.store.create("Worker task", "Check worker recovery.", [])
        item["status"] = status
        item["active_stage"] = stage
        self.store.save(item)
        return item

    # ── B3/B4: dead worker (lock free) → interrupted + event ──────────
    def test_dead_owner_is_recovered_once_with_metadata(self):
        item = self._active_task()
        _backdate(self.root, item["id"], 120)
        result = team.reconcile_task_workers(self.root)
        self.assertEqual(result["recovered"], 1)
        recovered = self.store.load(item["id"])
        self.assertEqual(recovered["status"], "interrupted")
        self.assertEqual(recovered["interrupted_stage"], "execute")
        self.assertIn("recovery_paths", recovered)
        self.assertIn("recovery_hashes", recovered)
        self.assertEqual(recovered["worker_recovery"]["reason"],
                         "task_lock_free_owner_dead")
        self.assertIn("worker.recovered", _event_types(self.root))
        # second run: nothing left to recover, no duplicate event
        again = team.reconcile_task_workers(self.root)
        self.assertEqual(again["recovered"], 0)
        self.assertEqual(_event_types(self.root).count("worker.recovered"), 1)

    # ── #272: live lease owner with a free task lock must NOT be interrupted ──
    def test_live_lease_owner_with_free_lock_is_not_interrupted(self):
        item = self._active_task()
        holder = subprocess.Popen(["sleep", "60"])
        self.addCleanup(holder.terminate)
        self.addCleanup(holder.wait)
        identity = leases.pid_identity(holder.pid)
        leases.acquire_lease(self.root, item["id"], stage="execute",
                             pid=holder.pid, identity=identity)
        self.assertTrue(leases.lease_owner_alive(leases.read_lease(self.root, item["id"])))
        result = team.reconcile_task_workers(self.root)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(result["skipped"], 1)
        still = self.store.load(item["id"])
        self.assertEqual(still["status"], "executing")  # never interrupted
        self.assertNotIn("worker_recovery", still)

    # ── #272 control: dead lease owner with a free lock is still recovered ──
    def test_dead_lease_owner_with_free_lock_is_interrupted(self):
        item = self._active_task()
        dead = subprocess.Popen(["sleep", "5"])
        dead.wait(timeout=10)
        leases.acquire_lease(self.root, item["id"], stage="execute",
                             pid=dead.pid, identity=leases.pid_identity(dead.pid))
        result = team.reconcile_task_workers(self.root)
        self.assertEqual(result["recovered"], 1)
        self.assertEqual(self.store.load(item["id"])["status"], "interrupted")

    # ── B2/B5: long live task → hung notify, never failed ─────────────
    def test_long_running_locked_task_is_notified_but_never_failed(self):
        item = self._active_task()
        _backdate(self.root, item["id"], 1200)
        with team.task_lock(self.root, item["id"]):
            result = team.reconcile_task_workers(self.root)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(result["hung_notified"], 1)
        still = self.store.load(item["id"])
        self.assertEqual(still["status"], "executing")  # never failed for age
        self.assertEqual(_event_types(self.root).count("worker.hung"), 1)
        # dedup: within the hour no second notification
        with team.task_lock(self.root, item["id"]):
            result2 = team.reconcile_task_workers(self.root)
        self.assertEqual(result2["hung_notified"], 0)
        self.assertEqual(_event_types(self.root).count("worker.hung"), 1)

    # ── B5: hung re-emit after the1-hour window ───────────────────────
    def test_hung_notification_reemits_after_one_hour(self):
        item = self._active_task()
        _backdate(self.root, item["id"], 1200)
        with team.task_lock(self.root, item["id"]):
            team.reconcile_task_workers(self.root)
        runtime_path = self.monitor.runtime_path
        data = json.loads(runtime_path.read_text(encoding="utf-8"))
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(
            timespec="seconds")
        data["hung_notified"] = {item["id"]: old}
        runtime_path.write_text(json.dumps(data, ensure_ascii=False),
                                encoding="utf-8")
        os.chmod(runtime_path, 0o600)
        with team.task_lock(self.root, item["id"]):
            result = team.reconcile_task_workers(self.root)
        self.assertEqual(result["hung_notified"], 1)
        self.assertEqual(_event_types(self.root).count("worker.hung"), 2)

    # ── B6: busy task lock → skipped, no double execution ─────────────
    def test_busy_task_lock_skips_recovery(self):
        item = self._active_task()
        _backdate(self.root, item["id"], 120)
        # Classification sees "free" but the claim hits a live lock holder.
        with team.task_lock(self.root, item["id"]), \
                patch.object(team, "_task_lock_held", return_value=False):
            result = team.reconcile_task_workers(self.root)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.store.load(item["id"])["status"], "executing")

    # ── B4: dispatcher live set is never touched (exclude) ────────────
    def test_excluded_live_tasks_are_never_reconciled(self):
        item = self._active_task()
        _backdate(self.root, item["id"], 120)
        result = team.reconcile_task_workers(
            self.root, exclude_task_ids={item["id"]})
        self.assertEqual(result["excluded"], 1)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(self.store.load(item["id"])["status"], "executing")

    # ── B4: include_created keeps the manual recover contract ─────────
    def test_manual_recover_keeps_created_handling(self):
        item = self.store.create("Created only", "New task.", [])
        self.assertEqual(item["status"], "created")
        result = team.reconcile_task_workers(self.root, include_created=True)
        self.assertEqual(result["recovered"], 1)
        self.assertEqual(self.store.load(item["id"])["status"], "interrupted")
        # automatic reconcile (dispatcher) ignores created
        item2 = self.store.create("Created auto", "New task 2.", [])
        auto = team.reconcile_task_workers(self.root)
        self.assertEqual(auto["recovered"], 0)
        self.assertEqual(self.store.load(item2["id"])["status"], "created")

    # ── B6: recover_tasks CLI is a working wrapper ────────────────────
    def test_recover_cli_wraps_reconcile(self):
        item = self._active_task()
        args = type("Args", (), {"root": str(self.root)})()
        self.assertEqual(team.recover_tasks(args), 0)
        self.assertEqual(self.store.load(item["id"])["status"], "interrupted")

    # ── B1: pid + start_token anti-reuse ──────────────────────────────
    def test_pid_reuse_is_detected_by_start_token(self):
        pid = os.getpid()
        good_token = team._process_start_token(pid)
        self.monitor.upsert_worker({
            "kind": "cli", "task_id": "0123456789", "pid": pid,
            "start_token": "wrong-token-abc", "heartbeat_at": team.utc_now(),
            "started_at": team.utc_now(), "stage": "execute",
            "lock_held": True,
        })
        workers = self.monitor.read_workers()
        self.assertEqual(len(workers), 1)
        self.assertFalse(workers[0]["alive"])
        self.assertEqual(workers[0]["status"], "dead")

        self.monitor.upsert_worker({
            "kind": "cli", "task_id": "0123456789", "pid": pid,
            "start_token": good_token, "heartbeat_at": team.utc_now(),
            "started_at": team.utc_now(), "stage": "execute",
            "lock_held": True,
        })
        workers = self.monitor.read_workers()
        self.assertTrue(workers[0]["alive"])
        self.assertEqual(workers[0]["status"], "working")

    # ── B1: dead pid record reads as dead ─────────────────────────────
    def test_dead_pid_record_reads_as_dead(self):
        self.monitor.upsert_worker({
            "kind": "cli", "task_id": "0123456789", "pid": 4194000,
            "start_token": "12345", "heartbeat_at": team.utc_now(),
            "started_at": team.utc_now(), "stage": "plan", "lock_held": False,
        })
        workers = self.monitor.read_workers()
        self.assertFalse(workers[0]["alive"])
        self.assertEqual(workers[0]["status"], "dead")
        self.monitor.drop_worker("cli", "0123456789")
        self.assertEqual(self.monitor.read_workers(), [])

    # ── B1: started_at preserved across heartbeats of same process ────
    def test_worker_started_at_is_stable_for_same_process(self):
        pid = os.getpid()
        token = team._process_start_token(pid)
        first = self.monitor.upsert_worker({
            "kind": "cli", "task_id": "0123456789", "pid": pid,
            "start_token": token, "heartbeat_at": team.utc_now(),
            "started_at": "2026-01-01T00:00:00+00:00", "stage": "plan",
            "lock_held": True,
        })
        second = self.monitor.upsert_worker({
            "kind": "cli", "task_id": "0123456789", "pid": pid,
            "start_token": token, "heartbeat_at": team.utc_now(),
            "started_at": team.utc_now(), "stage": "plan", "lock_held": True,
        })
        self.assertEqual(first["started_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(second["started_at"], "2026-01-01T00:00:00+00:00")
        self.monitor.drop_worker("cli", "0123456789")

    # ── B1: worker_slot registers and drops around a stage ────────────
    def test_worker_slot_registers_and_drops_cli_worker(self):
        observed = {}

        def fake_plan(root, item, planner_mode, codex_bin, timeout,
                      research="auto"):
            workers = RuntimeMonitor(TaskStore(root).directory).read_workers()
            observed["during"] = workers
            return "1. ok\n3. Разрешённые к изменению файлы\n- `x.py`\n", {
                "mode": research, "status": "off"}

        task_file = self.root / "task.txt"
        task_file.write_text("slot check", encoding="utf-8")
        args = type("Args", (), {
            "root": str(self.root), "task_file": str(task_file),
            "title": "Slot", "planner": "codex", "reviewer": "codex",
            "allow_router": False, "codex_bin": "codex", "timeout": 10,
            "research": "auto", "isolate": True,
        })()
        with patch.object(team, "generate_plan_for_item", side_effect=fake_plan):
            self.assertEqual(team.create_plan(args), 0)
        during = observed["during"]
        self.assertEqual(len(during), 1)
        self.assertEqual(during[0]["kind"], "cli")
        self.assertEqual(during[0]["stage"], "plan")
        self.assertTrue(during[0]["alive"])
        self.assertTrue(during[0]["lock_held"])
        # after the stage the slot is gone
        self.assertEqual(self.monitor.read_workers(), [])

    # ── B1: dispatcher worker refresh keeps only current slots ────────
    def test_dispatcher_worker_refresh_tracks_active_set(self):
        runtime_base = {"pid": os.getpid(),
                        "pid_start_token": team._process_start_token(os.getpid())}
        team._refresh_dispatcher_workers(
            self.monitor, runtime_base, ["0123456789"], "2026-01-01T00:00:00+00:00")
        workers = self.monitor.read_workers()
        self.assertEqual([w["task_id"] for w in workers], ["0123456789"])
        self.assertEqual(workers[0]["kind"], "dispatcher")
        # task finishes → idle slot replaces it
        team._refresh_dispatcher_workers(
            self.monitor, runtime_base, [], "2026-01-01T00:00:00+00:00")
        workers = self.monitor.read_workers()
        self.assertEqual(len(workers), 1)
        self.assertIsNone(workers[0]["task_id"])
        self.monitor.drop_worker("dispatcher", None)

    # ── B5: dispatcher stall detection, once per hour ─────────────────
    def test_dispatcher_stall_emits_once_per_hour(self):
        runtime_path = self.monitor.runtime_path
        old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(
            timespec="seconds")
        runtime_path.write_text(json.dumps({
            "schema_version": 1, "state": "running", "pid": 4194000,
            "pid_start_token": "1", "heartbeat_at": old,
        }, ensure_ascii=False), encoding="utf-8")
        os.chmod(runtime_path, 0o600)
        self.assertTrue(self.monitor.note_dispatcher_stall())
        self.assertFalse(self.monitor.note_dispatcher_stall())
        self.assertEqual(_event_types(self.root).count("dispatcher.stalled"), 1)
        # healthy dispatcher → no event
        runtime_path.write_text(json.dumps({
            "schema_version": 1, "state": "running", "pid": os.getpid(),
            "pid_start_token": team._process_start_token(os.getpid()),
            "heartbeat_at": team.utc_now(),
        }, ensure_ascii=False), encoding="utf-8")
        os.chmod(runtime_path, 0o600)
        self.assertFalse(self.monitor.note_dispatcher_stall())

    # ── B6: snapshot exposes worker/recovery blocks for Telegram ──────
    def test_snapshot_exposes_workers_and_pending_recovery(self):
        item = self._active_task()
        self.monitor.upsert_worker({
            "kind": "cli", "task_id": item["id"], "pid": os.getpid(),
            "start_token": team._process_start_token(os.getpid()),
            "heartbeat_at": team.utc_now(), "started_at": team.utc_now(),
            "stage": "execute", "lock_held": True,
        })
        with team.task_lock(self.root, item["id"]):
            snapshot = self.monitor.snapshot(self.store.list())
            self.assertEqual(len(snapshot["workers_detail"]), 1)
            self.assertEqual(snapshot["workers_detail"][0]["status"], "working")
            # real lock held → not pending recovery
            self.assertEqual(snapshot["pending_recovery"], [])
        # after the lock is released the active task is pending recovery
        self.monitor.drop_worker("cli", item["id"])
        snapshot = self.monitor.snapshot(self.store.list())
        self.assertEqual([entry["id"] for entry in snapshot["pending_recovery"]],
                         [item["id"]])
        self.assertTrue(snapshot["workers_detail"] == [])


if __name__ == "__main__":
    unittest.main()
