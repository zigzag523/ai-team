from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from ai_team.task_store import TaskConflictError, TaskCorruptError, TaskStore, TaskStoreError


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.state_home = Path(self.temp.name) / "state"
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.store = TaskStore(self.root)

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        self.temp.cleanup()

    def _create(self):
        return self.store.create("Task", "Fix a bounded local bug", [])

    def test_create_writes_revision_and_initial_history_atomically(self):
        item = self._create()
        loaded = self.store.load(item["id"])
        self.assertEqual(item["revision"], 1)
        self.assertEqual(loaded["revision"], 1)
        self.assertEqual(loaded["history"][0]["revision"], 1)
        self.assertIsNone(loaded["history"][0]["from"])
        self.assertEqual(loaded["history"][0]["to"], "created")
        self.assertFalse(loaded["auto_pipeline_complete"])
        self.assertEqual(self.store.task_path(item["id"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.directory.stat().st_mode & 0o777, 0o700)

    def test_create_persists_dispatch_configuration_in_the_initial_revision(self):
        item = self.store.create(
            "Isolated automatic task",
            "Implement a bounded change",
            [],
            auto_pipeline=True,
            planner_mode="router",
            reviewer_mode="router",
            isolate=True,
        )
        loaded = self.store.load(item["id"])
        self.assertEqual(item["revision"], 1)
        self.assertEqual(loaded["revision"], 1)
        self.assertTrue(loaded["auto_pipeline"])
        self.assertTrue(loaded["isolate"])
        self.assertEqual(loaded["planner_mode"], "router")
        self.assertEqual(loaded["reviewer_mode"], "router")
        self.assertEqual(loaded["repair_cycles"], 0)
        self.assertEqual(loaded["status"], "created")

    def test_invalid_dispatch_configuration_is_rejected(self):
        with self.assertRaises(TaskStoreError):
            self.store.create(
                "Invalid mode", "Request", [], auto_pipeline=True, planner_mode="unknown",
            )
        item = self._create()
        item["isolate"] = "yes"
        with self.assertRaises(TaskCorruptError):
            self.store.save(item)

    def test_create_pins_current_git_head_commit(self):
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "AI Team Tests"], check=True)
        (self.root / "README.md").write_text("baseline\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "baseline"], check=True)
        expected = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            text=True, capture_output=True, check=True,
        ).stdout.strip()
        item = self._create()
        self.assertEqual(item["baseline_commit"], expected)
        self.assertEqual(self.store.load(item["id"])["baseline_commit"], expected)

    def test_saved_baseline_commit_cannot_be_changed(self):
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "AI Team Tests"], check=True)
        (self.root / "README.md").write_text("baseline\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "baseline"], check=True)
        item = self._create()
        pinned = item["baseline_commit"]
        item["baseline_commit"] = "a" * 40 if pinned != "a" * 40 else "b" * 40
        with self.assertRaisesRegex(TaskStoreError, "неизменяем"):
            self.store.save(item)
        self.assertEqual(self.store.load(item["id"])["baseline_commit"], pinned)

    def test_baseline_commit_cannot_be_attached_or_cleared_after_creation(self):
        # A task created outside a Git repository has no baseline commit.
        item = self._create()
        self.assertIsNone(item["baseline_commit"])
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "tests@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "AI Team Tests"], check=True)
        (self.root / "README.md").write_text("baseline\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-qm", "baseline"], check=True)
        head = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            text=True, capture_output=True, check=True,
        ).stdout.strip()

        # Attaching a commit that did not exist at creation must be rejected:
        # a re-pointed baseline can hide changes made after the task started.
        item["baseline_commit"] = head
        with self.assertRaisesRegex(TaskStoreError, "неизменяем"):
            self.store.save(item)
        reloaded = self.store.load(item["id"])
        self.assertIsNone(reloaded["baseline_commit"])
        self.assertEqual(reloaded["revision"], 1)

        # Clearing an existing baseline must be rejected just as hard.
        pinned = self._create()
        self.assertIsNotNone(pinned["baseline_commit"])
        original = pinned["baseline_commit"]
        pinned["baseline_commit"] = None
        with self.assertRaisesRegex(TaskStoreError, "неизменяем"):
            self.store.save(pinned)
        self.assertEqual(self.store.load(pinned["id"])["baseline_commit"], original)

    def test_invalid_baseline_commit_is_rejected(self):
        item = self._create()
        item["baseline_commit"] = "not-a-full-sha"
        with self.assertRaises(TaskCorruptError):
            self.store.save(item)

    def test_status_changes_append_bounded_data_minimal_history(self):
        item = self._create()
        item["status"] = "planning"
        item["plan"] = "A plan that is not copied into the audit event."
        self.store.save(item)
        loaded = self.store.load(item["id"])
        self.assertEqual(loaded["revision"], 2)
        self.assertEqual([(e["from"], e["to"]) for e in loaded["history"]],
                         [(None, "created"), ("created", "planning")])
        self.assertNotIn("plan", loaded["history"][-1])

    def test_stale_snapshot_cannot_overwrite_newer_task_state(self):
        created = self._create()
        current, stale = self.store.load(created["id"]), self.store.load(created["id"])
        current["title"] = "Newer title"
        current["status"] = "planned"
        self.store.save(current)
        stale["title"] = "Stale overwrite"
        with self.assertRaises(TaskConflictError):
            self.store.save(stale)
        persisted = self.store.load(created["id"])
        self.assertEqual(persisted["title"], "Newer title")
        self.assertEqual(persisted["status"], "planned")
        self.assertEqual(persisted["revision"], 2)

    def test_concurrent_writers_cannot_both_commit_same_revision(self):
        created = self._create()
        snapshots = [self.store.load(created["id"]), self.store.load(created["id"])]
        barrier = threading.Barrier(2)
        outcomes = []
        outcomes_lock = threading.Lock()

        def write(index):
            snapshots[index]["title"] = f"writer-{index}"
            barrier.wait()
            try:
                self.store.save(snapshots[index])
                result = "saved"
            except TaskConflictError:
                result = "conflict"
            with outcomes_lock:
                outcomes.append(result)

        workers = [threading.Thread(target=write, args=(i,)) for i in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertCountEqual(outcomes, ["saved", "conflict"])
        self.assertEqual(self.store.load(created["id"])["revision"], 2)

    def test_legacy_schema_v1_without_revision_is_read_and_upgraded_on_save(self):
        item = self._create()
        path = self.store.task_path(item["id"])
        legacy = self.store.load(item["id"])
        legacy.pop("revision")
        legacy.pop("history")
        path.write_text(json.dumps(legacy), encoding="utf-8")
        os.chmod(path, 0o600)
        loaded = self.store.load(item["id"])
        self.assertEqual(loaded["revision"], 0)
        self.assertEqual(loaded["history"], [])
        loaded["status"] = "planned"
        self.store.save(loaded)
        upgraded = self.store.load(item["id"])
        self.assertEqual(upgraded["revision"], 1)
        self.assertEqual(upgraded["history"][0]["to"], "planned")

    def test_legacy_record_defaults_auto_pipeline_completion_to_false(self):
        item = self._create()
        path = self.store.task_path(item["id"])
        payload = self.store.load(item["id"])
        payload.pop("auto_pipeline_complete")
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        loaded = self.store.load(item["id"])
        self.assertFalse(loaded["auto_pipeline_complete"])

    def test_invalid_auto_pipeline_completion_flag_is_rejected(self):
        item = self._create()
        path = self.store.task_path(item["id"])
        payload = self.store.load(item["id"])
        payload["auto_pipeline_complete"] = "yes"
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        with self.assertRaises(TaskCorruptError):
            self.store.load(item["id"])

    def test_cross_project_record_is_rejected(self):
        item = self._create()
        other = Path(self.temp.name) / "other-project"
        other.mkdir()
        with self.assertRaises(TaskCorruptError):
            TaskStore(other).save(item)

    def test_file_identity_must_match_filename(self):
        item = self._create()
        path = self.store.task_path(item["id"])
        payload = self.store.load(item["id"])
        payload["id"] = "f" * 10
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        with self.assertRaises(TaskCorruptError):
            self.store.load(item["id"])

    def test_unknown_status_and_invalid_revision_are_rejected(self):
        item = self._create()
        path = self.store.task_path(item["id"])
        payload = self.store.load(item["id"])
        payload["status"] = "mystery"
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        with self.assertRaises(TaskCorruptError):
            self.store.load(item["id"])
        payload["status"] = "created"
        payload["revision"] = True
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(TaskCorruptError):
            self.store.load(item["id"])

    def test_list_skips_corrupt_records_but_reports_them(self):
        item = self._create()
        bad = self.store.directory / ("a" * 10 + ".json")
        bad.write_text("{broken", encoding="utf-8")
        os.chmod(bad, 0o600)
        listed = self.store.list()
        self.assertEqual([record["id"] for record in listed], [item["id"]])
        self.assertEqual(len(self.store.last_list_errors), 1)
        self.assertEqual(self.store.last_list_errors[0][0], bad.name)

    def test_legacy_stale_snapshot_cannot_overwrite_a_new_revision(self):
        item = self._create()
        stale = self.store.load(item["id"])
        stale.pop("revision")
        current = self.store.load(item["id"])
        current["title"] = "Newer"
        self.store.save(current)
        stale["title"] = "Legacy stale"
        with self.assertRaises(TaskConflictError):
            self.store.save(stale)

    def test_secret_like_request_is_rejected_before_persistence(self):
        with self.assertRaises(TaskStoreError):
            self.store.create("Unsafe", "API_KEY=sk-12345678901234567890", [])

    def test_task_path_rejects_traversal(self):
        with self.assertRaises(TaskStoreError):
            self.store.task_path("../outside")


    def test_task_store_drops_deferred_stage_metrics(self):
        item = self._create()
        path = self.store.task_path(item["id"])
        payload = self.store.load(item["id"])
        payload["stage_metrics"] = [{
            "stage": "plan",
            "mode": "router",
            "started_at": "2026-12-19T00:00:00+00:00",
            "finished_at": "2026-12-19T00:00:01+00:00",
            "duration_ms": 1000,
            "outcome": "success",
        }]
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        loaded = self.store.load(item["id"])
        self.assertNotIn("stage_metrics", loaded)
        self.store.save(loaded)
        persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("stage_metrics", persisted)



    def test_delete_requires_the_current_revision(self):
        created = self._create()
        current = self.store.load(created["id"])
        current["title"] = "Updated title"
        self.store.save(current)
        with self.assertRaises(TaskConflictError):
            self.store.delete(created["id"], expected_revision=created["revision"])
        self.assertEqual(self.store.load(created["id"])["title"], "Updated title")

    def test_delete_removes_only_the_record_and_returns_the_deleted_snapshot(self):
        created = self._create()
        deleted = self.store.delete(created["id"], expected_revision=created["revision"])
        self.assertEqual(deleted["id"], created["id"])
        self.assertFalse(self.store.task_path(created["id"]).exists())


    def test_pause_request_uses_revision_checks_and_preserves_stage_status(self):
        created = self._create()
        active = self.store.load(created["id"])
        active["status"] = "executing"
        self.store.save(active)
        paused = self.store.set_pause_requested(
            created["id"], True, expected_revision=active["revision"],
        )
        self.assertTrue(paused["pause_requested"])
        self.assertEqual(paused["status"], "executing")
        self.assertEqual(paused["revision"], active["revision"] + 1)

        cleared = self.store.set_pause_requested(
            created["id"], False, expected_revision=paused["revision"],
        )
        self.assertFalse(cleared["pause_requested"])
        self.assertEqual(cleared["status"], "executing")

    def test_save_checkpoint_merges_only_a_concurrent_pause_flag(self):
        created = self._create()
        active = self.store.load(created["id"])
        active["status"] = "executing"
        active["active_stage"] = "execute"
        self.store.save(active)
        checkpoint = self.store.load(created["id"])
        result = dict(checkpoint)
        result["status"] = "executed"
        result["active_stage"] = ""
        result["execution_report"] = "completed"
        self.store.set_pause_requested(
            created["id"], True, expected_revision=checkpoint["revision"],
        )

        self.store.save_checkpoint(result, checkpoint=checkpoint)
        saved = self.store.load(created["id"])
        self.assertEqual(saved["status"], "executed")
        self.assertEqual(saved["execution_report"], "completed")
        self.assertTrue(saved["pause_requested"])
        self.assertEqual((saved["history"][-1]["from"], saved["history"][-1]["to"]),
                         ("executing", "executed"))

    def test_save_checkpoint_rejects_unrelated_concurrent_update(self):
        created = self._create()
        active = self.store.load(created["id"])
        active["status"] = "executing"
        self.store.save(active)
        checkpoint = self.store.load(created["id"])
        result = dict(checkpoint)
        result["status"] = "executed"
        other_writer = self.store.load(created["id"])
        other_writer["title"] = "Changed by another writer"
        self.store.save(other_writer)

        with self.assertRaises(TaskConflictError):
            self.store.save_checkpoint(result, checkpoint=checkpoint)
        saved = self.store.load(created["id"])
        self.assertEqual(saved["title"], "Changed by another writer")
        self.assertEqual(saved["status"], "executing")

    def _journal_kinds(self) -> list[str]:
        journal = self.store.directory / "runtime" / "events.jsonl"
        if not journal.exists():
            return []
        return [
            json.loads(line)["type"]
            for line in journal.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_save_checkpoint_publishes_stage_lifecycle_events(self):
        """События стадий публикуются и через save_checkpoint, не только save."""
        created = self._create()
        active = self.store.load(created["id"])
        active["status"] = "executing"
        active["active_stage"] = "execute"
        self.store.save(active)
        kinds = self._journal_kinds()
        self.assertIn("task.stage_started", kinds)
        self.assertIn("agent.started", kinds)

        checkpoint = self.store.load(created["id"])
        result = dict(checkpoint)
        result["status"] = "executed"
        result["active_stage"] = ""
        result["execution_report"] = "done"
        self.store.save_checkpoint(result, checkpoint=checkpoint)
        kinds = self._journal_kinds()
        self.assertIn("task.stage_completed", kinds)
        self.assertIn("agent.stopped", kinds)
        self.assertNotIn("task.failed", kinds)

    def test_save_checkpoint_reviewed_publishes_task_completed(self):
        """Завершение ревью через checkpoint даёт task.completed в журнале."""
        created = self._create()
        active = self.store.load(created["id"])
        active["status"] = "reviewing"
        active["active_stage"] = "review"
        self.store.save(active)
        checkpoint = self.store.load(created["id"])
        result = dict(checkpoint)
        result["status"] = "reviewed"
        result["active_stage"] = ""
        self.store.save_checkpoint(result, checkpoint=checkpoint)
        kinds = self._journal_kinds()
        self.assertIn("task.stage_completed", kinds)
        self.assertIn("task.completed", kinds)

    def test_save_checkpoint_pause_merge_does_not_duplicate_paused_event(self):
        """Merge-путь pause_only не переиздаёт task.paused (он уже в save)."""
        created = self._create()
        active = self.store.load(created["id"])
        active["status"] = "executing"
        active["active_stage"] = "execute"
        self.store.save(active)
        checkpoint = self.store.load(created["id"])
        result = dict(checkpoint)
        result["status"] = "executed"
        result["active_stage"] = ""
        result["execution_report"] = "completed"
        self.store.set_pause_requested(
            created["id"], True, expected_revision=checkpoint["revision"],
        )
        before = self._journal_kinds().count("task.paused")
        self.assertGreaterEqual(before, 1)
        self.store.save_checkpoint(result, checkpoint=checkpoint)
        kinds = self._journal_kinds()
        self.assertEqual(kinds.count("task.paused"), before)
        self.assertIn("task.stage_completed", kinds)

if __name__ == "__main__":
    unittest.main()
