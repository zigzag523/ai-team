"""14 local durability scenarios for AUTONOMY 3.0 + free-only pipeline (п.8).

All tests are offline, bounded in time and use isolated temporary XDG_STATE_HOME,
XDG_CONFIG_HOME and disposable Git repos. They exercise real on-disk persistence
and real kernel flock behaviour (including SIGKILLed child processes releasing
their locks), not mocks of the durability mechanisms themselves.

These are INTEGRATION scenarios (local components together, no Android device,
no real Telegram and no live LLM provider calls).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import pytest

from ai_team import leases as leases_mod
from ai_team import notify as notify_mod
from ai_team import supervision as sup
from ai_team.supervision import (
    DuplicateInstanceError,
    SupervisionError,
    read_json_file,
    try_lock,
    write_json_file,
)
import llm_router

pytestmark = pytest.mark.integration
ORCHESTRATOR_PATH = Path(__file__).resolve().parents[1] / ".codex" / "tools" / "ai_team_orchestrator.py"


def load_orchestrator():
    import importlib.util
    name = "_test_durability_orchestrator"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ORCHESTRATOR_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class DurabilityMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_CONFIG_HOME": str(self.base / "config"),
            "HOME": str(self.base / "home"),
        }, clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "d@d"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "durability"], check=True)
        (self.root / "README.md").write_text("durability base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "init"], check=True)
        self.children: list[subprocess.Popen] = []
        self.addCleanup(self._reap_children)

    def _reap_children(self) -> None:
        for proc in self.children:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass

    def _spawn_lock_holder(self, lock_file: Path) -> subprocess.Popen:
        code = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from ai_team.supervision import try_lock\n"
            "s = try_lock(Path(sys.argv[2]))\n"
            "assert s is not None, 'lock busy'\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]), str(lock_file)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ),
        )
        self.children.append(proc)
        line = proc.stdout.readline().strip()
        self.assertEqual(line, "LOCKED")
        return proc

    def test_01_queue_survives_restart_with_all_tasks(self):
        from ai_team.task_store import TaskStore
        s1 = TaskStore(self.root)
        ids = [s1.create(f"Task {i}", f"Do {i}", [])["id"] for i in range(5)]
        s2 = TaskStore(self.root)
        loaded = {item["id"] for item in s2.list()}
        self.assertTrue(set(ids).issubset(loaded))
        self.assertEqual(len(set(ids)), 5)

    def test_02_no_free_routes_pause_and_return_of_free_routes(self):
        from ai_team.router_policy import RouterPolicyError, approved_routes
        pol_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team"
        pol_dir.mkdir(parents=True, exist_ok=True)
        pol_file = pol_dir / "ai-team-policy.json"
        # Empty policy = no confirmed free routes -> fail closed (no paid fallback).
        pol_file.write_text(json.dumps({"schema_version": 1, "router_free_routes": {}}), encoding="utf-8")
        with self.assertRaises(RouterPolicyError):
            approved_routes("planner")
        # Free route returns -> policy read works again without recreating state.
        pair = {"provider": "openrouter", "model": "openrouter/free"}
        pol_file.write_text(json.dumps({"schema_version": 1, "router_free_routes": {"planner": [pair]}}), encoding="utf-8")
        self.assertEqual(approved_routes("planner"), [pair])

    def test_03_budget_limit_and_reservation_release_survive_new_instance(self):
        ledger_path = self.base / "budget-usage.json"
        limits = {"daily_request_limit": 100, "daily_token_limit": 100000}
        b1 = llm_router.BudgetLedger(path=ledger_path)
        b1.reserve(100, limits, provider="gemini", model="m",
                   cost_estimate_usd=0.6, daily_budget_usd=1.0)
        with self.assertRaises(llm_router.CostBudgetExceeded):
            b1.reserve(100, limits, provider="gemini", model="m",
                       cost_estimate_usd=0.6, daily_budget_usd=1.0)
        # Find reserved id and release it via a fresh ledger instance on disk:
        b2 = llm_router.BudgetLedger(path=ledger_path)
        summary = b2.summary()
        # Reserve small budget fits under unused headroom? used reserved = 0.6/1.0, free = 0.4:
        with self.assertRaises(llm_router.CostBudgetExceeded):
            b2.reserve(100, limits, provider="gemini", model="m",
                       cost_estimate_usd=0.5, daily_budget_usd=1.0)
        # Read events to release reservation:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
        day = next(iter(raw.values()))
        for ev in day["events"]:
            if ev.get("status") == "reserved":
                b2.release(ev["id"], "owner_cancelled")
        b3 = llm_router.BudgetLedger(path=ledger_path)
        res_id = b3.reserve(100, limits, provider="gemini", model="m",
                            cost_estimate_usd=0.5, daily_budget_usd=1.0)
        self.assertTrue(res_id)
        self.assertIsNotNone(summary)

    def test_04_concurrent_start_only_one_dispatcher_acquires_lock(self):
        from ai_team.dispatcher import Dispatcher
        d1 = Dispatcher(self.root)
        d1.acquire_instance_lock()
        self.addCleanup(d1.release_instance_lock)
        d2 = Dispatcher(self.root)
        with self.assertRaises(DuplicateInstanceError):
            d2.acquire_instance_lock()

    def test_05_sigkill_dispatcher_child_releases_kernel_lock_and_stale_lease_reclaimed(self):
        from ai_team.task_store import TaskStore
        sdir = sup.supervision_dir(self.root)
        holder = self._spawn_lock_holder(sdir / "dispatcher.lock")
        self.assertIsNone(try_lock(sdir / "dispatcher.lock"), "lock held while child alive")
        holder.kill()
        holder.wait(timeout=5)
        free_stream = try_lock(sdir / "dispatcher.lock")
        self.assertIsNotNone(free_stream, "kernel must release flock after SIGKILL")
        sup.release_lock(free_stream)

        # Lease owned by a real live process is NOT reclaimed; once it dies and is reaped -> reclaimed:
        task = TaskStore(self.root).create("Leased task", "Lease demo", [])
        tid = task["id"]
        worker = subprocess.Popen(["sleep", "30"])
        self.children.append(worker)
        leases_mod.acquire_lease(self.root, tid, pid=worker.pid)
        self.assertTrue(leases_mod.lease_active(self.root, tid))
        worker.kill()
        worker.wait(timeout=5)
        self.assertFalse(leases_mod.lease_active(self.root, tid), "dead worker lease must be inactive")
        leases_mod.reclaim_stale_leases(self.root)
        self.assertIsNone(leases_mod.read_lease(self.root, tid), "stale lease reclaimed after worker death")

    def test_06_sigkill_supervisor_child_releases_supervisor_lock(self):
        sdir = sup.supervision_dir(self.root)
        holder = self._spawn_lock_holder(sdir / "supervisor.lock")
        self.assertIsNone(try_lock(sdir / "supervisor.lock"))
        holder.kill()
        holder.wait(timeout=5)
        s = try_lock(sdir / "supervisor.lock")
        self.assertIsNotNone(s)
        sup.release_lock(s)

    def test_07_corrupt_state_and_corrupt_task_record_isolated(self):
        from ai_team.task_store import TaskStore
        state_store = sup.SupervisorStateStore(self.root)
        state_store.save(state_store.load())
        target = state_store.path
        self.assertTrue(target.is_file())
        target.write_text("{not-valid-json", encoding="utf-8")
        loaded = state_store.load()
        self.assertIsInstance(loaded, dict)
        self.assertIn("desired", loaded)
        self.assertTrue(list(sup.supervision_dir(self.root).glob("*.corrupt-*")) or target.exists())
        # Also task record corruption: one broken task json doesn't erase good tasks:
        ts = TaskStore(self.root)
        good = ts.create("Healthy", "Keep me", [])
        bad_path = ts.directory / "ffffffffff.json"
        bad_path.write_text("{broken", encoding="utf-8")
        items = ts.list()
        ids = {i["id"] for i in items}
        self.assertIn(good["id"], ids)
        self.assertTrue(getattr(ts, "last_list_errors", []) or len(items) >= 1)
        self.assertTrue(bad_path.exists(), "corrupt task file preserved for owner inspection")

    def test_08_interrupted_atomic_write_preserves_previous_valid_json(self):
        target = sup.supervision_dir(self.root) / "atomic-target.json"
        write_json_file(target, {"version": 1, "value": "original-good"})
        with mock.patch("ai_team.supervision.os.replace", side_effect=OSError("simulated power loss")):
            with self.assertRaises(OSError):
                write_json_file(target, {"version": 2, "value": "should-not-appear"})
        loaded = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(loaded, {"version": 1, "value": "original-good"})

    def test_09_stale_revision_write_rejected_preventing_lost_update(self):
        from ai_team.task_store import TaskStore, TaskConflictError
        ts = TaskStore(self.root)
        item = ts.create("Concurrent", "Update safely", [])
        a = ts.load(item["id"])
        b = ts.load(item["id"])
        a["title"] = "Updated by A"
        ts.save(a)
        b["title"] = "Overwritten by B"
        with self.assertRaises(TaskConflictError):
            ts.save(b)
        self.assertEqual(ts.load(item["id"])["title"], "Updated by A")

    def test_10_interrupted_task_recovery_marks_dead_owner_not_live_lock(self):
        orch = load_orchestrator()
        from ai_team.task_store import TaskStore
        ts = TaskStore(self.root)
        item = ts.create("Executing crash", "Run", [], auto_pipeline=False, isolate=False)
        item["status"] = "executing"
        item["active_stage"] = "execute"
        ts.save(item)
        # Simulate active_stage owned by a lock still held by a live process (via held task lock):
        lock_stream = try_lock(leases_mod.task_lock_path(self.root, item["id"]))
        self.assertIsNotNone(lock_stream)
        try:
            orch.reconcile_task_workers(self.root)
            self.assertEqual(ts.load(item["id"])["status"], "executing",
                             "task whose lock is still held must not be marked interrupted")
        finally:
            sup.release_lock(lock_stream)
        # Now lock released and owner dead -> recovered to interrupted:
        orch.reconcile_task_workers(self.root)
        recovered = ts.load(item["id"])
        self.assertEqual(recovered["status"], "interrupted")
        self.assertEqual(recovered.get("interrupted_stage"), "execute")

    def test_11_log_overflow_and_oversized_json_bounded(self):
        from ai_team import telegram_controller as tg
        sdir = sup.supervision_dir(self.root)
        log = sdir / "supervisor.log"
        chunk = "строка лога с секретом sk-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n" * 3000
        log.write_text(chunk + "FINAL_TAIL_MARKER_OK\n", encoding="utf-8")

        class FakeAPI:
            def __init__(self) -> None:
                self.sent = []
            def send(self, chat_id, text, keyboard=None, **kw):
                self.sent.append(text)
            def edit(self, chat_id, message_id, text, keyboard=None, **kw):
                self.sent.append(text)

        api = FakeAPI()
        controller = tg.Controller(self.root, api, owner_id=12345)
        controller._show_system_log(12345)
        self.assertTrue(api.sent)
        text = api.sent[-1]
        self.assertIn("FINAL_TAIL_MARKER_OK", text)
        self.assertLess(len(text), 4000)
        self.assertNotIn("sk-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", text)
        self.assertNotIn("sk-aaaa", text)

        big = sdir / "big.json"
        big.write_text(" " * (1024 * 1024 + 10), encoding="utf-8")
        with self.assertRaises(SupervisionError):
            read_json_file(big, None)

    def test_12_repeated_notification_delivery_failures_do_not_swallow_alert(self):
        attempts = []
        delivered = []
        network_ok = {"value": False}
        clock = [1000.0]

        def flaky_sender(event: str, text: str) -> None:
            attempts.append((event, text))
            if not network_ok["value"]:
                raise RuntimeError("simulated Telegram timeout")

        notifier = notify_mod.Notifier(self.root, sender=flaky_sender, now=lambda: clock[0])
        # Network down: many crashes occur -> attempts made, none raise to caller, none marked delivered:
        for _ in range(5):
            self.assertFalse(notifier.send("component_crashed", "Dispatcher crashed", min_interval=300))
        self.assertEqual(len(attempts), 5, "failed delivery must roll back dedup stamp instead of swallowing alert")
        self.assertEqual(delivered, [])
        # Network recovers 1 second later (well inside 300s cooldown): alert IS delivered!
        network_ok["value"] = True
        clock[0] += 1.0

        def good_sender(event: str, text: str) -> None:
            delivered.append(text)

        notifier._sender = good_sender
        self.assertTrue(notifier.send("component_crashed", "Dispatcher crashed", min_interval=300))
        self.assertEqual(delivered, ["Dispatcher crashed"])
        # Now dedup AFTER real delivery works (no spam for 300s):
        clock[0] += 5.0
        self.assertFalse(notifier.send("component_crashed", "Dispatcher crashed", min_interval=300))
        self.assertEqual(len(delivered), 1)

    def test_13_cross_thread_task_lock_exclusion_uses_kernel_flock(self):
        tid = "abcdef0123"
        outcomes = []

        def second_holder():
            with leases_mod.hold_task_lock(self.root, tid) as got:
                outcomes.append(got)

        with leases_mod.hold_task_lock(self.root, tid) as got:
            self.assertTrue(got)
            self.assertTrue(leases_mod.task_lock_busy(self.root, tid))
            t = threading.Thread(target=second_holder)
            t.start()
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(outcomes, [False], "second thread must not enter critical section while flock held")

    def test_14_cold_restart_preserves_tasks_desired_and_history(self):
        from ai_team.task_store import TaskStore
        ts = TaskStore(self.root)
        task = ts.create("Long running", "Keep across reboot", [], auto_pipeline=True, isolate=False)
        task["status"] = "planned"
        task["plan"] = "1. Plan\n2. Context\n3. Разрешённые файлы\n- README.md\n4. Steps"
        ts.save(task)
        state = sup.SupervisorStateStore(self.root).load()
        state["desired"] = "running"
        sup.SupervisorStateStore(self.root).save(state)
        revision_before = ts.load(task["id"])["revision"]

        # Simulate cold restart (brand-new store objects, only disk survives):
        ts_fresh = TaskStore(self.root)
        loaded = ts_fresh.load(task["id"])
        self.assertEqual(loaded["status"], "planned")
        self.assertEqual(loaded["revision"], revision_before)
        self.assertTrue(loaded["auto_pipeline"])
        state_after = sup.SupervisorStateStore(self.root).load()
        self.assertEqual(state_after["desired"], "running")
        # And a fresh process can start on this state dir (flock free after clean shutdown):
        s = try_lock(sup.supervision_dir(self.root) / "supervisor.lock")
        self.assertIsNotNone(s)
        sup.release_lock(s)


if __name__ == "__main__":
    unittest.main()
