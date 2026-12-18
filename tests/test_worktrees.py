"""Integration tests for safe task worktree lifecycle."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_team.worktrees import WorktreeError, WorktreeHeadMismatchError, WorktreeManager


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


class WorktreeManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "AI Team Tests")
        git(self.repo, "config", "user.email", "ai-team-tests@example.invalid")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("generated/\n", encoding="utf-8")
        git(self.repo, "add", "README.md", ".gitignore")
        git(self.repo, "commit", "-qm", "initial")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        self.state = base / "state"
        self.manager = WorktreeManager(self.repo, self.state)

    def test_create_isolates_changes_from_source_checkout(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        self.assertTrue(tree.is_dir())
        self.assertEqual(git(tree, "branch", "--show-current"), "ai-team/task-0123456789")
        (tree / "README.md").write_text("task change\n", encoding="utf-8")
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "base\n")
        self.assertTrue(self.manager.inspect("0123456789")["dirty"])

    def _create_second_commit(self) -> str:
        (self.repo / "later.txt").write_text("later commit\n", encoding="utf-8")
        git(self.repo, "add", "later.txt")
        git(self.repo, "commit", "-qm", "later commit")
        return git(self.repo, "rev-parse", "HEAD")

    def test_inspect_accepts_clean_worktree_with_pinned_head(self):
        self.manager.create("0123456789", self.commit)
        inspected = self.manager.inspect("0123456789", expected_commit=self.commit)
        self.assertEqual(inspected["head_commit"], self.commit)
        self.assertFalse(inspected["dirty"])

    def test_clean_reset_hard_to_another_commit_is_rejected_and_preserved(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        other_commit = self._create_second_commit()
        git(tree, "reset", "--hard", other_commit)
        self.assertEqual(git(tree, "status", "--porcelain=v1"), "")

        with self.assertRaises(WorktreeHeadMismatchError):
            self.manager.inspect("0123456789", expected_commit=self.commit)
        with self.assertRaises(WorktreeHeadMismatchError):
            self.manager.remove("0123456789", expected_commit=self.commit)

        self.assertTrue(tree.is_dir())
        self.assertEqual(
            git(self.repo, "show-ref", "--verify", "refs/heads/ai-team/task-0123456789")
            != "",
            True,
        )
        self.assertEqual((tree / "later.txt").read_text(encoding="utf-8"), "later commit\n")

    def test_metadata_and_head_tampering_cannot_override_trusted_commit(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        other_commit = self._create_second_commit()
        git(tree, "reset", "--hard", other_commit)

        metadata_path = self.manager.directory / "0123456789.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["base_commit"] = other_commit
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        with self.assertRaises(WorktreeHeadMismatchError):
            self.manager.inspect("0123456789", expected_commit=self.commit)
        self.assertTrue(tree.is_dir())

    def test_branch_change_is_rejected_without_removing_worktree(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        git(tree, "switch", "-c", "unexpected-task-branch")
        owner_note = tree / "owner-note.txt"
        owner_note.write_text("preserve branch-check data\n", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            self.manager.inspect("0123456789", expected_commit=self.commit)
        with self.assertRaises(WorktreeError):
            self.manager.remove("0123456789", expected_commit=self.commit)
        self.assertTrue(tree.is_dir())
        self.assertEqual(owner_note.read_text(encoding="utf-8"), "preserve branch-check data\n")
        self.assertEqual(git(tree, "branch", "--show-current"), "unexpected-task-branch")
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.repo), "show-ref", "--verify", "refs/heads/ai-team/task-0123456789"],
                text=True, capture_output=True, check=False,
            ).returncode,
            0,
        )

    def test_create_refuses_dirty_source_checkout(self):
        (self.repo / "README.md").write_text("owner edit\n", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            self.manager.create("0123456789", self.commit)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "owner edit\n")

    def test_create_refuses_existing_task_branch(self):
        git(self.repo, "branch", "ai-team/task-0123456789")
        with self.assertRaises(WorktreeError):
            self.manager.create("0123456789", self.commit)

    def test_create_refuses_short_or_invalid_commit_and_task_id(self):
        with self.assertRaises(WorktreeError):
            self.manager.create("0123456789", self.commit[:8])
        with self.assertRaises(WorktreeError):
            self.manager.create("../escape", self.commit)

    def test_remove_refuses_dirty_worktree_without_losing_changes(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        (tree / "new.txt").write_text("preserve me\n", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            self.manager.remove("0123456789", expected_commit=self.commit)
        self.assertEqual((tree / "new.txt").read_text(encoding="utf-8"), "preserve me\n")
        self.assertTrue(tree.is_dir())
        self.assertTrue((self.manager.directory / "0123456789.json").is_file())
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.repo), "show-ref", "--verify", "refs/heads/ai-team/task-0123456789"],
                text=True, capture_output=True, check=False,
            ).returncode,
            0,
        )

    def test_remove_requires_explicit_trusted_baseline(self):
        self.manager.create("0123456789", self.commit)
        with self.assertRaises(TypeError):
            self.manager.remove("0123456789")
        with self.assertRaises(WorktreeError):
            self.manager.remove("0123456789", expected_commit="not-a-full-sha")
        self.assertTrue((self.manager.worktrees_directory / "0123456789").is_dir())
        self.assertTrue((self.manager.directory / "0123456789.json").is_file())

    def test_remove_rejects_metadata_spoof_after_head_moves_from_a_to_b(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        commit_a = self.commit
        commit_b = self._create_second_commit()
        git(tree, "reset", "--hard", commit_b)
        self.assertEqual(git(tree, "rev-parse", "HEAD"), commit_b)

        metadata_path = self.manager.directory / "0123456789.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["base_commit"] = commit_b
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        with self.assertRaises(WorktreeHeadMismatchError):
            self.manager.remove("0123456789", expected_commit=commit_a)

        self.assertTrue(tree.is_dir())
        self.assertEqual(git(tree, "rev-parse", "HEAD"), commit_b)
        self.assertEqual(git(tree, "branch", "--show-current"), "ai-team/task-0123456789")
        self.assertEqual((tree / "later.txt").read_text(encoding="utf-8"), "later commit\n")
        self.assertTrue(metadata_path.is_file())
        self.assertEqual(json.loads(metadata_path.read_text(encoding="utf-8"))["base_commit"], commit_b)
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.repo), "show-ref", "--verify", "refs/heads/ai-team/task-0123456789"],
                text=True, capture_output=True, check=False,
            ).returncode,
            0,
        )

    def test_remove_clean_worktree_preserves_branch_for_review(self):
        self.manager.create("0123456789", self.commit)
        self.manager.remove("0123456789", expected_commit=self.commit)
        self.assertFalse((self.manager.worktrees_directory / "0123456789").exists())
        self.assertEqual(git(self.repo, "show-ref", "--verify", "refs/heads/ai-team/task-0123456789") != "", True)
        with self.assertRaises(WorktreeError):
            self.manager.inspect("0123456789")


    def test_remove_refuses_ignored_files_that_git_would_otherwise_discard(self):
        item = self.manager.create("0123456789", self.commit)
        tree = Path(item["path"])
        ignored_file = tree / "generated" / "important.txt"
        ignored_file.parent.mkdir()
        ignored_file.write_text("keep me\n", encoding="utf-8")
        check = subprocess.run(
            ["git", "-C", str(tree), "check-ignore", "-q", "generated/important.txt"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(check.returncode, 0, "fixture must be ignored by baseline .gitignore")
        with self.assertRaisesRegex(WorktreeError, "изменения без потери данных запрещено"):
            self.manager.remove("0123456789", expected_commit=self.commit)
        self.assertTrue(tree.is_dir())
        self.assertEqual(ignored_file.read_text(encoding="utf-8"), "keep me\n")
        self.assertTrue((self.manager.directory / "0123456789.json").is_file())
        self.assertEqual(
            subprocess.run(
                ["git", "-C", str(self.repo), "show-ref", "--verify", "refs/heads/ai-team/task-0123456789"],
                text=True, capture_output=True, check=False,
            ).returncode,
            0,
        )

    def test_metadata_and_directories_are_private(self):
        item = self.manager.create("0123456789", self.commit)
        metadata = self.manager.directory / "0123456789.json"
        self.assertEqual(metadata.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.manager.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(Path(item["path"]).parent, self.manager.worktrees_directory)

    def test_manager_lock_refuses_symlink_without_touching_target(self):
        target = Path(self.temp.name) / "lock-target"
        target.write_text("sentinel", encoding="utf-8")
        self.manager.lock_path.symlink_to(target)
        with self.assertRaises(WorktreeError):
            self.manager.create("0123456789", self.commit)
        self.assertEqual(target.read_text(encoding="utf-8"), "sentinel")

    def test_manager_rejects_symlinked_state_directory(self):
        link = Path(self.temp.name) / "linked-state"
        target = Path(self.temp.name) / "real-state"
        target.mkdir()
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaises(WorktreeError):
            WorktreeManager(self.repo, link)


if __name__ == "__main__":
    unittest.main()
