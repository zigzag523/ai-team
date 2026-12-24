from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_team.task_store import TaskStore
from ai_team.worktrees import WorktreeManager
from ai_team.worktree_result import (
    WorktreeResultError,
    apply_result,
    cleanup_task,
    record_task_result,
    result_status,
    validate_apply_result,
)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], text=True,
                          capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "AI Team Tests")
    _git(root, "config", "user.email", "ai-team-tests@example.invalid")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    (root / "old.txt").write_text("old\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    return _git(root, "rev-parse", "HEAD^{commit}")


class WorktreeResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.base = _init_repo(self.repo)
        self.state = self.tmp / "state"
        self._old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.state)
        self.manager = WorktreeManager(self.repo, state_home=self.state)

    def tearDown(self):
        if self._old_xdg is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._old_xdg

    def _reviewed_task(self, worktree: bool = True) -> dict:
        store = TaskStore(self.repo)
        item = store.create("Result lifecycle", "Add a file", [])
        item["status"] = "reviewed"
        item["plan"] = "3. Разрешённые к изменению файлы\n- new.txt\n4. Этапы"
        item["baseline_commit"] = self.base
        item["baseline_paths"] = []
        item["new_or_changed_paths"] = ["new.txt"]
        item["unexpected_paths"] = []
        item["preexisting_paths_modified_during_task"] = []
        item["disappeared_from_status_paths"] = []
        if worktree:
            record = self.manager.create(item["id"], self.base)
            record.update({"state": "ready", "updated_at": "2026-12-23T00:00:00+00:00", "issue": None})
            item["worktree"] = record
            (Path(record["path"]) / "new.txt").write_text("hello\n", encoding="utf-8")
        store.save(item)
        return item

    def test_record_validate_apply_and_cleanup(self):
        item = self._reviewed_task()
        saved = record_task_result(self.repo, item, Path(item["worktree"]["path"]))
        self.assertEqual(saved["result_state"], "ready_to_apply")
        patch = Path(saved["result_patch"])
        self.assertTrue(patch.is_file())
        self.assertTrue(patch.stat().st_mode & 0o400)
        self.assertEqual(saved["result_paths"], ["new.txt"])

        target = self.tmp / "target"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        checked = validate_apply_result(self.repo, item["id"], target)
        self.assertTrue(checked["ok"])
        self.assertEqual(checked["paths"], ["new.txt"])

        applied = apply_result(self.repo, item["id"], target, confirmed=True)
        self.assertEqual(applied["result_state"], "applied")
        self.assertEqual((target / "new.txt").read_text(encoding="utf-8"), "hello\n")
        self.assertEqual(_git(target, "status", "--porcelain"), "?? new.txt")

        # Source still has the same verified diff; explicit cleanup may remove it.
        cleaned = cleanup_task(self.repo, item["id"])
        self.assertEqual(cleaned["result_state"], "cleaned")
        self.assertTrue(Path(cleaned["result_patch"]).is_file())
        self.assertFalse(Path(cleaned["worktree"]["path"]).exists())
        again = cleanup_task(self.repo, item["id"])
        self.assertEqual(again["result_state"], "cleaned")

    def test_apply_requires_confirmation_and_clean_target(self):
        item = self._reviewed_task()
        record_task_result(self.repo, item, Path(item["worktree"]["path"]))
        target = self.tmp / "target"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        with self.assertRaises(WorktreeResultError):
            apply_result(self.repo, item["id"], target, confirmed=False)
        (target / "user.txt").write_text("user\n", encoding="utf-8")
        with self.assertRaises(WorktreeResultError):
            apply_result(self.repo, item["id"], target, confirmed=True)

    def test_apply_handles_new_deleted_renamed_binary_and_dry_run_is_non_destructive(self):
        item = self._reviewed_task()
        worktree = Path(item["worktree"]["path"])
        (worktree / "old.txt").unlink()
        (worktree / "base.txt").rename(worktree / "renamed.txt")
        (worktree / "blob.bin").write_bytes(bytes(range(256)))
        item["new_or_changed_paths"] = [
            "new.txt", "old.txt", "base.txt", "renamed.txt", "blob.bin",
        ]
        TaskStore(self.repo).save(item)
        recorded = record_task_result(self.repo, item, worktree)
        self.assertEqual(recorded["result_state"], "ready_to_apply")

        target = self.tmp / "target"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        checked = validate_apply_result(self.repo, item["id"], target)
        self.assertTrue(checked["ok"])
        self.assertEqual(
            set(checked["paths"]),
            {"new.txt", "old.txt", "base.txt", "renamed.txt", "blob.bin"},
        )
        # Dry-run must not touch the target.
        self.assertFalse((target / "new.txt").exists())
        self.assertFalse((target / "renamed.txt").exists())

        applied = apply_result(self.repo, item["id"], target, confirmed=True)
        self.assertEqual(applied["result_state"], "applied")
        self.assertFalse((target / "old.txt").exists())
        self.assertEqual((target / "renamed.txt").read_text(encoding="utf-8"), "base\n")
        self.assertEqual((target / "blob.bin").read_bytes(), bytes(range(256)))
        self.assertEqual((target / "new.txt").read_text(encoding="utf-8"), "hello\n")

    def test_apply_rejects_tracked_dirty_target(self):
        item = self._reviewed_task()
        record_task_result(self.repo, item, Path(item["worktree"]["path"]))
        target = self.tmp / "target"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        (target / "base.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(WorktreeResultError):
            validate_apply_result(self.repo, item["id"], target)
        with self.assertRaises(WorktreeResultError):
            apply_result(self.repo, item["id"], target, confirmed=True)

    def test_apply_rejects_changed_baseline(self):
        item = self._reviewed_task()
        record_task_result(self.repo, item, Path(item["worktree"]["path"]))
        target = self.tmp / "target"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], check=True)
        (target / "extra.txt").write_text("x\n", encoding="utf-8")
        _git(target, "config", "user.name", "AI Team Tests")
        _git(target, "config", "user.email", "ai-team-tests@example.invalid")
        _git(target, "add", "extra.txt")
        _git(target, "commit", "-qm", "changed baseline")
        with self.assertRaises(WorktreeResultError):
            validate_apply_result(self.repo, item["id"], target)

    def test_cleanup_refuses_when_worktree_changed_after_record(self):
        item = self._reviewed_task()
        record_task_result(self.repo, item, Path(item["worktree"]["path"]))
        extra = Path(item["worktree"]["path"]) / "extra.txt"
        extra.write_text("not in patch\n", encoding="utf-8")
        with self.assertRaises(WorktreeResultError):
            cleanup_task(self.repo, item["id"])
        self.assertTrue(extra.exists())
        self.assertEqual(result_status(self.repo, item["id"])["result_state"], "ready_to_apply")


if __name__ == "__main__":
    unittest.main()