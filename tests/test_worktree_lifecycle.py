from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ai_team.task_store import TaskCorruptError, TaskStore
from ai_team.worktree_lifecycle import WorktreeLifecycle, WorktreeLifecycleError
from ai_team.worktrees import WorktreeError, WorktreeManager


class WorktreeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.state_home = self.base / "state"
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        self.root = self.base / "project"
        self.root.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "tests@example.invalid")
        self._git("config", "user.name", "AI Team Tests")
        (self.root / "README.md").write_text("baseline\n", encoding="utf-8")
        (self.root / ".gitignore").write_text(".env\n", encoding="utf-8")
        self._git("add", "README.md", ".gitignore")
        self._git("commit", "-qm", "baseline")
        self.base_commit = self._git("rev-parse", "HEAD")
        self.store = TaskStore(self.root)
        self.task = self.store.create("Task", "Implement a bounded change", [])
        self.task["status"] = "planned"
        self.task["plan"] = "Approved test plan"
        self.store.save(self.task)
        self.manager = WorktreeManager(self.root, state_home=self.state_home)
        self.lifecycle = WorktreeLifecycle(self.store, self.manager)

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        self.temp.cleanup()

    def _git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.root), *args],
            text=True, capture_output=True, check=True,
        )
        return proc.stdout.strip()

    def test_prepare_persists_intent_then_ready_binding(self):
        binding = self.lifecycle.prepare(self.task["id"], self.base_commit)
        saved = self.store.load(self.task["id"])
        self.assertEqual(binding["state"], "ready")
        self.assertEqual(saved["baseline_commit"], self.base_commit)
        self.assertEqual(saved["worktree"], binding)
        self.assertEqual(Path(binding["path"]).resolve(), (self.manager.worktrees_directory / self.task["id"]).resolve())
        inspected = self.manager.inspect(self.task["id"])
        self.assertEqual(inspected["branch"], binding["branch"])
        self.assertFalse(inspected["dirty"])
        self.assertEqual(saved["status"], "planned")

    def _create_second_commit(self) -> str:
        (self.root / "later.txt").write_text("later commit\n", encoding="utf-8")
        self._git("add", "later.txt")
        self._git("commit", "-qm", "later commit")
        return self._git("rev-parse", "HEAD")

    def test_interruption_between_git_create_and_metadata_save_is_fail_closed(self):
        original_write = self.manager._write_metadata

        def fail_metadata(_path, _value):
            raise OSError("simulated metadata write interruption")

        self.manager._write_metadata = fail_metadata
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)

        tree = self.manager.worktrees_directory / self.task["id"]
        self.assertTrue(tree.is_dir())
        self.assertEqual(
            self._git("show-ref", "--verify", "refs/heads/ai-team/task-" + self.task["id"]) != "",
            True,
        )
        self.assertFalse((self.manager.directory / (self.task["id"] + ".json")).exists())

        self.manager._write_metadata = original_write
        recovered = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(recovered["state"], "needs_review")
        self.assertEqual(recovered["issue"], "worktree_unverifiable")
        self.assertTrue(tree.is_dir())
        self.assertEqual(
            self._git("show-ref", "--verify", "refs/heads/ai-team/task-" + self.task["id"]) != "",
            True,
        )

    def test_reconcile_marks_clean_reset_hard_as_needs_review_without_cleanup(self):
        binding = self.lifecycle.prepare(self.task["id"], self.base_commit)
        tree = Path(binding["path"])
        other_commit = self._create_second_commit()
        subprocess.run(
            ["git", "-C", str(tree), "reset", "--hard", other_commit],
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(tree), "status", "--porcelain=v1"],
                text=True, capture_output=True, check=True,
            ).stdout.strip(),
            "",
        )

        reviewed = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(reviewed["state"], "needs_review")
        self.assertEqual(reviewed["issue"], "head_mismatch")
        self.assertEqual(self.store.load(self.task["id"])["status"], "planned")
        self.assertTrue(tree.is_dir())
        self.assertTrue((tree / "later.txt").is_file())
        self.assertEqual(
            self._git("show-ref", "--verify", "refs/heads/ai-team/task-" + self.task["id"]) != "",
            True,
        )

    def test_reconcile_does_not_trust_tampered_metadata_plus_matching_reset(self):
        binding = self.lifecycle.prepare(self.task["id"], self.base_commit)
        tree = Path(binding["path"])
        other_commit = self._create_second_commit()
        subprocess.run(
            ["git", "-C", str(tree), "reset", "--hard", other_commit],
            text=True, capture_output=True, check=True,
        )
        metadata_path = self.manager.directory / (self.task["id"] + ".json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["base_commit"] = other_commit
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        reviewed = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(reviewed["state"], "needs_review")
        self.assertEqual(reviewed["issue"], "head_mismatch")
        self.assertTrue(tree.is_dir())
        self.assertTrue((tree / "later.txt").is_file())
        self.assertEqual(self.store.load(self.task["id"])["baseline_commit"], self.base_commit)

    def test_execute_and_resume_workspace_resolver_refuses_wrong_head(self):
        binding = self.lifecycle.prepare(self.task["id"], self.base_commit)
        tree = Path(binding["path"])
        other_commit = self._create_second_commit()
        subprocess.run(
            ["git", "-C", str(tree), "reset", "--hard", other_commit],
            text=True, capture_output=True, check=True,
        )

        script = Path(__file__).resolve().parents[1] / ".codex" / "tools" / "ai_team_orchestrator.py"
        name = "_ai_team_orchestrator_worktree_gate_test"
        spec = importlib.util.spec_from_file_location(name, script)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
            with self.assertRaisesRegex(RuntimeError, "ручной проверки"):
                module.resolve_task_workspace(
                    self.root, self.store, self.store.load(self.task["id"])
                )
        finally:
            sys.modules.pop(name, None)

        self.assertEqual(self.store.load(self.task["id"])["worktree"]["state"], "needs_review")
        self.assertTrue(tree.is_dir())

    def test_interrupted_after_git_creation_is_reconciled_without_recreation(self):
        original_inspect = self.manager.inspect

        def simulate_crash(_task_id, **_kwargs):
            raise WorktreeError("simulated process boundary after create")

        self.manager.inspect = simulate_crash
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)
        pending = self.store.load(self.task["id"])["worktree"]
        self.assertEqual(pending["state"], "creating")
        self.manager.inspect = original_inspect

        recovered = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(recovered["state"], "ready")
        self.assertTrue(Path(recovered["path"]).is_dir())
        self.assertEqual(self.store.load(self.task["id"])["worktree"]["state"], "ready")

    def test_missing_worktree_after_interrupted_create_requires_review(self):
        def fail_before_creation(_task_id, _base_commit):
            raise WorktreeError("simulated failure before side effect")

        self.manager.create = fail_before_creation
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)

        recovered = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(recovered["state"], "needs_review")
        self.assertEqual(recovered["issue"], "worktree_unverifiable")
        self.assertEqual(self.store.load(self.task["id"])["status"], "planned")

    def test_dirty_worktree_during_pending_recovery_requires_review(self):
        original_inspect = self.manager.inspect

        def fail_after_create(_task_id, **_kwargs):
            raise WorktreeError("simulated interruption")

        self.manager.inspect = fail_after_create
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)
        self.manager.inspect = original_inspect
        tree = self.manager.worktrees_directory / self.task["id"]
        (tree / "owner-note.txt").write_text("do not overwrite\n", encoding="utf-8")

        recovered = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(recovered["state"], "needs_review")
        self.assertEqual(recovered["issue"], "unexpected_changes")
        self.assertEqual((tree / "owner-note.txt").read_text(encoding="utf-8"), "do not overwrite\n")

    def test_ignored_file_during_pending_recovery_requires_review(self):
        original_inspect = self.manager.inspect

        def fail_after_create(_task_id, **_kwargs):
            raise WorktreeError("simulated interruption")

        self.manager.inspect = fail_after_create
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)
        self.manager.inspect = original_inspect
        tree = self.manager.worktrees_directory / self.task["id"]
        (tree / ".env").write_text("LOCAL_SECRET=do-not-touch\n", encoding="utf-8")

        # Git's ordinary inspect status reports clean because .env is ignored.
        self.assertFalse(self.manager.inspect(self.task["id"])["dirty"])
        recovered = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(recovered["state"], "needs_review")
        self.assertEqual(recovered["issue"], "unexpected_changes")
        self.assertEqual((tree / ".env").read_text(encoding="utf-8"), "LOCAL_SECRET=do-not-touch\n")

    def test_prepare_rejects_commit_different_from_task_planning_baseline(self):
        (self.root / "later.txt").write_text("new baseline\n", encoding="utf-8")
        self._git("add", "later.txt")
        self._git("commit", "-qm", "later baseline")
        later_commit = self._git("rev-parse", "HEAD")
        self.assertNotEqual(later_commit, self.task["baseline_commit"])
        with self.assertRaisesRegex(WorktreeLifecycleError, "не совпадает с commit"):
            self.lifecycle.prepare(self.task["id"], later_commit)
        with self.assertRaisesRegex(WorktreeLifecycleError, "Git HEAD изменился после планирования"):
            self.lifecycle.prepare(self.task["id"], self.task["baseline_commit"])
        self.assertNotIn("worktree", self.store.load(self.task["id"]))

    def test_prepare_refuses_wrong_task_state_and_invalid_commit(self):
        item = self.store.load(self.task["id"])
        item["status"] = "executing"
        self.store.save(item)
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)

        item = self.store.load(self.task["id"])
        item["status"] = "planned"
        self.store.save(item)
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], "deadbeef")

    def test_second_prepare_never_replaces_existing_worktree(self):
        self.lifecycle.prepare(self.task["id"], self.base_commit)
        before = self.store.load(self.task["id"])["worktree"]
        with self.assertRaises(WorktreeLifecycleError):
            self.lifecycle.prepare(self.task["id"], self.base_commit)
        self.assertEqual(self.store.load(self.task["id"])["worktree"], before)
        self.assertTrue(Path(before["path"]).is_dir())

    def test_ready_binding_is_not_relabelled_when_execution_has_dirty_files(self):
        binding = self.lifecycle.prepare(self.task["id"], self.base_commit)
        tree = Path(binding["path"])
        task = self.store.load(self.task["id"])
        task["status"] = "executing"
        self.store.save(task)
        (tree / "result.txt").write_text("task output\n", encoding="utf-8")
        recovered = self.lifecycle.reconcile(self.task["id"])
        self.assertEqual(recovered["state"], "ready")
        self.assertEqual(self.store.load(self.task["id"])["status"], "executing")

    def test_task_store_rejects_unhashable_and_malformed_worktree_fields(self):
        for field, invalid in (("state", []), ("issue", []), ("updated_at", "not-a-time")):
            with self.subTest(field=field):
                item = self.store.load(self.task["id"])
                item["worktree"] = {
                    "schema_version": 1,
                    "state": "ready",
                    "task_id": item["id"],
                    "project_root": str(self.root),
                    "path": str(self.manager.worktrees_directory / self.task["id"]),
                    "branch": "ai-team/task-" + item["id"],
                    "base_commit": self.base_commit,
                    "updated_at": "2026-12-18T00:00:00+00:00",
                    "issue": None,
                }
                item["worktree"][field] = invalid
                with self.assertRaises(TaskCorruptError):
                    self.store.save(item)

    def test_task_store_requires_issue_only_for_needs_review_state(self):
        for state, issue in (("needs_review", None), ("ready", "unexpected_changes")):
            with self.subTest(state=state, issue=issue):
                item = self.store.load(self.task["id"])
                item["worktree"] = {
                    "schema_version": 1,
                    "state": state,
                    "task_id": item["id"],
                    "project_root": str(self.root),
                    "path": str(self.manager.worktrees_directory / self.task["id"]),
                    "branch": "ai-team/task-" + item["id"],
                    "base_commit": self.base_commit,
                    "updated_at": "2026-12-18T00:00:00+00:00",
                    "issue": issue,
                }
                with self.assertRaises(TaskCorruptError):
                    self.store.save(item)

    def test_task_store_rejects_corrupt_worktree_identity(self):
        item = self.store.load(self.task["id"])
        item["worktree"] = {
            "schema_version": 1,
            "state": "ready",
            "task_id": item["id"],
            "project_root": str(self.root),
            "path": str(self.base / "outside"),
            "branch": "ai-team/task-wrong",
            "base_commit": self.base_commit,
            "updated_at": "2026-12-18T00:00:00+00:00",
            "issue": None,
        }
        with self.assertRaises(TaskCorruptError):
            self.store.save(item)


    def test_uncommitted_paths_keeps_unicode_names_raw(self):
        """_uncommitted_paths обязан совпадать с git_status_paths (-z)."""
        from ai_team.worktree_lifecycle import _uncommitted_paths
        (self.root / "новый файл.txt").write_text("data", encoding="utf-8")
        paths = _uncommitted_paths(self.root)
        self.assertIn("новый файл.txt", paths)
        for path in paths:
            self.assertNotIn('"', path, paths)
            self.assertNotIn("\\", path, paths)


if __name__ == "__main__":
    unittest.main()
