"""AUTONOMY 3.0 — supervision primitives (backoff, budget, PID identity, state)."""
from __future__ import annotations

import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import supervision as sup


class BackoffPolicyTests(unittest.TestCase):
    """Сценарий 9: backoff работает правильно."""

    def test_backoff_grows_exponentially_without_jitter(self):
        policy = sup.BackoffPolicy(base=5.0, factor=2.0, max_delay=300.0, jitter=0.0)
        self.assertEqual(policy.delay(1), 5.0)
        self.assertEqual(policy.delay(2), 10.0)
        self.assertEqual(policy.delay(3), 20.0)
        self.assertEqual(policy.delay(4), 40.0)

    def test_backoff_is_capped_at_max_delay(self):
        policy = sup.BackoffPolicy(base=5.0, factor=2.0, max_delay=60.0, jitter=0.0)
        self.assertEqual(policy.delay(50), 60.0)

    def test_backoff_jitter_stays_within_bounds_and_never_exceeds_max(self):
        policy = sup.BackoffPolicy(base=8.0, factor=2.0, max_delay=100.0, jitter=0.25)
        rng = random.Random(1234)
        for attempt in range(1, 40):
            delay = policy.delay(attempt, rng)
            self.assertGreaterEqual(delay, 0.0)
            self.assertLessEqual(delay, 100.0)

    def test_backoff_rejects_invalid_configuration(self):
        with self.assertRaises(sup.SupervisionError):
            sup.BackoffPolicy(base=0)
        with self.assertRaises(sup.SupervisionError):
            sup.BackoffPolicy(jitter=1.5)

    def test_backoff_env_overrides_fail_safe(self):
        with patch.dict(os.environ, {"AI_TEAM_BACKOFF_BASE": "abc"}):
            policy = sup.backoff_policy_from_env()
            self.assertEqual(policy.base, sup.DEFAULT_BACKOFF_BASE_SECONDS)
        with patch.dict(os.environ, {"AI_TEAM_BACKOFF_BASE": "3"}):
            policy = sup.backoff_policy_from_env()
            self.assertEqual(policy.base, 3.0)


class RestartBudgetTests(unittest.TestCase):
    def test_budget_allows_until_limit_then_blocks_with_release_time(self):
        budget = sup.RestartBudget(max_restarts=3, window_seconds=100.0)
        now = 1_000.0
        times = [now - 90.0, now - 50.0, now - 10.0]
        allowed, frees_at = budget.allow(times, now)
        self.assertFalse(allowed)
        self.assertAlmostEqual(frees_at, times[0] + 100.0)
        # After the oldest restart leaves the window the budget frees up.
        allowed, _ = budget.allow(times, now + 20.0)
        self.assertTrue(allowed)

    def test_budget_counts_only_inside_window(self):
        budget = sup.RestartBudget(max_restarts=2, window_seconds=60.0)
        # Both restarts inside the window at now=210 → blocked.
        self.assertFalse(budget.allow([160.0, 170.0], 210.0)[0])
        # The older one has left the window → allowed again.
        self.assertTrue(budget.allow([100.0, 200.0], 210.0)[0])


class PidIdentityTests(unittest.TestCase):
    """Сценарий 7 (база): PID identity защищает от PID reuse."""

    def test_current_process_has_identity_on_linux(self):
        identity = sup.pid_identity(os.getpid())
        self.assertTrue(identity is None or identity.isdigit())

    def test_dead_process_does_not_match(self):
        # Spawn a short-lived child, wait for its death, then check matching.
        import subprocess
        proc = subprocess.Popen(["true"])
        identity = sup.pid_identity(proc.pid)
        proc.wait()
        self.assertFalse(sup.process_matches(proc.pid, identity))

    def test_invalid_pids_are_not_alive(self):
        self.assertFalse(sup.pid_is_alive(-1))
        self.assertFalse(sup.pid_is_alive(0))
        self.assertFalse(sup.pid_is_alive(None))
        self.assertFalse(sup.process_matches(None, None))

    def test_identity_mismatch_reports_not_matching(self):
        with patch.object(sup, "pid_is_alive", return_value=True), \
                patch.object(sup, "pid_identity", side_effect=lambda pid: "111"):
            self.assertFalse(sup.process_matches(424242, "999"))
            self.assertTrue(sup.process_matches(424242, "111"))


class HeartbeatTests(unittest.TestCase):
    def test_heartbeat_write_read_and_age(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            self.assertIsNone(sup.heartbeat_age(root, "dispatcher"))
            sup.write_heartbeat(root, "dispatcher", os.getpid())
            beat = sup.read_heartbeat(root, "dispatcher")
            self.assertEqual(beat["pid"], os.getpid())
            age = sup.heartbeat_age(root, "dispatcher", now=sup.time_now() + 5)
            self.assertGreaterEqual(age, 4.0)
            self.assertLess(age, 7.0)

    def test_corrupt_heartbeat_is_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            path = sup.heartbeat_path(root, "telegram")
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(sup.read_heartbeat(root, "telegram"))
            self.assertIsNone(sup.heartbeat_age(root, "telegram"))

    def test_component_name_is_validated(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            with self.assertRaises(sup.SupervisionError):
                sup.write_heartbeat(root, "../evil", os.getpid())


class StateStoreTests(unittest.TestCase):
    def test_state_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            store = sup.SupervisorStateStore(root)
            state = sup.default_state()
            state["components"]["dispatcher"] = sup.fresh_component()
            store.save(state)
            loaded = store.load()
            self.assertEqual(loaded["desired"], "running")
            self.assertIn("dispatcher", loaded["components"])
            if os.name == "posix":
                self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)

    def test_corrupt_state_is_quarantined_not_fatal(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            store = sup.SupervisorStateStore(root)
            store.path.write_text("{definitely broken", encoding="utf-8")
            state = store.load()
            self.assertEqual(state["desired"], "running")
            quarantined = list(store.directory.glob("state.json.corrupt-*"))
            self.assertEqual(len(quarantined), 1)

    def test_update_lock_produces_single_writer(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            store = sup.SupervisorStateStore(root)
            with store.update() as state:
                state["desired"] = "stopped"
            self.assertEqual(store.load()["desired"], "stopped")


class NotificationDedupTests(unittest.TestCase):
    """Дедупликация уведомлений: без спама при циклах перезапуска."""

    def test_same_event_is_deduplicated_within_interval(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            now = 1_000.0
            self.assertTrue(sup.should_notify(root, "component_crashed", now))
            self.assertFalse(sup.should_notify(root, "component_crashed", now + 10))
            self.assertTrue(sup.should_notify(root, "component_crashed", now + 301))

    def test_different_events_have_independent_dedup(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            now = 5_000.0
            self.assertTrue(sup.should_notify(root, "component_crashed", now))
            self.assertTrue(sup.should_notify(root, "component_recovered", now))

    def test_unknown_event_uses_default_interval(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            self.assertTrue(sup.should_notify(root, "custom", 100.0))
            self.assertFalse(sup.should_notify(root, "custom", 200.0))
            self.assertTrue(sup.should_notify(root, "custom", 100.0 + 300.0))


class SingleInstanceLockTests(unittest.TestCase):
    def test_second_lock_attempt_fails_while_held(self):
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "x.lock"
            first = sup.try_lock(lock_path)
            self.assertIsNotNone(first)
            second = sup.try_lock(lock_path)
            self.assertIsNone(second)
            sup.release_lock(first)
            third = sup.try_lock(lock_path)
            self.assertIsNotNone(third)
            sup.release_lock(third)

    def test_lock_file_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "target"
            target.write_text("", encoding="utf-8")
            link = Path(td) / "x.lock"
            link.symlink_to(target)
            with self.assertRaises(sup.SupervisionError):
                sup.try_lock(link)


class AutonomyStatusTests(unittest.TestCase):
    def test_collect_autonomy_status_defaults_without_state(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            status = sup.collect_autonomy_status(root)
            self.assertEqual(status["desired"], "running")
            self.assertFalse(status["supervisor"]["alive"])
            self.assertEqual(status["tasks"]["total"], 0)
            self.assertFalse(status["intervention_required"])

    def test_status_counts_tasks_by_bucket(self):
        from ai_team.task_store import TaskStore
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "proj"
            root.mkdir()
            store = TaskStore(root)
            queued = store.create("Q", "queued task", [])
            paused = store.create("P", "paused task", [])
            attention = store.create("A", "attention task", [])
            item = store.load(paused["id"]); item["status"] = "router_paused"; store.save(item)
            item = store.load(attention["id"]); item["status"] = "changes_required"; store.save(item)
            status = sup.collect_autonomy_status(root)
            self.assertEqual(status["tasks"]["queue"], 1)
            self.assertEqual(status["tasks"]["paused"], 1)
            self.assertEqual(status["tasks"]["attention"], 1)
            self.assertTrue(status["intervention_required"])
            self.assertEqual(status["tasks"]["total"], 3)
            self.assertNotEqual(queued["id"], "")


if __name__ == "__main__":
    unittest.main()
