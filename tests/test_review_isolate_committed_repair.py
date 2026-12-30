"""Isolated review-failed retry must adopt a clean, in-scope owner commit.

Regression: after `review_failed` in an isolated task the owner commits a fix
inside the isolated worktree and runs `retry`. The strict default refuses
isolated worktrees, but #278 already accepts the same scope-checked commit for
`changes_required`; leaving review_failed on the strict side stranded the task
("Worktree задачи не прошёл проверку (head_mismatch)").

The review-failed retry opts in with `allow_isolate=True` only for a clean
tree whose commits since the baseline are all inside allowed_paths. The default
stays strict, and out-of-scope commits / uncommitted edits are still refused.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TEAM_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR = TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"


def load_orchestrator():
    spec = importlib.util.spec_from_file_location(
        "ai_team_orchestrator_isolate_review_repair", ORCHESTRATOR)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                         capture_output=True, text=True).stdout.strip()


def _init_repo(root: Path) -> str:
    (root / "app.py").write_text("def multiply(a, b):\n    return a * b\n", encoding="utf-8")
    (root / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "T")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return _git(root, "rev-parse", "HEAD")


def _item(base: str, **overrides) -> dict:
    item = {
        "status": "review_failed",
        "baseline_commit": base,
        "allowed_paths": ["app.py"],
        "isolate": True,
        "after_paths": ["app.py"],
        "after_hashes": {"app.py": "stale-digest"},
        "retry_base_commit": None,
    }
    item.update(overrides)
    return item


def _state(root: Path):
    return _git(root, "status", "--porcelain").splitlines()


class AdoptIsolatedReviewRepairTests(unittest.TestCase):
    def _adopt(self, root: Path, item: dict, allow_isolate: bool) -> bool:
        o = load_orchestrator()
        current_paths = o.git_status_paths(root)
        current_hashes = o.hash_dirty_paths(root, current_paths)
        return o.adopt_committed_review_repair(
            item, root, current_paths, current_hashes, allow_isolate=allow_isolate
        )

    def test_clean_in_scope_commit_adopted_when_opted_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text(
                "def multiply(a, b):\n    return a * b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n",
                encoding="utf-8",
            )
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner allowed fix in isolated worktree")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            self.assertTrue(self._adopt(root, item, allow_isolate=True))
            self.assertEqual(item["after_paths"], [])
            self.assertEqual(item["after_hashes"], {})

    def test_out_of_scope_commit_refused_when_opted_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner fix\n", encoding="utf-8")
            (root / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "fix plus out-of-scope file")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            self.assertFalse(self._adopt(root, item, allow_isolate=True))
            self.assertEqual(item["after_paths"], ["app.py"])
            self.assertEqual(item["after_hashes"], {"app.py": "stale-digest"})

    def test_uncommitted_allowed_edit_refused_when_opted_in(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner uncommitted fix\n", encoding="utf-8")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            self.assertFalse(self._adopt(root, item, allow_isolate=True))
            self.assertEqual(item["after_paths"], ["app.py"])

    def test_default_still_refuses_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner fix\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner fix")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            self.assertFalse(self._adopt(root, item, allow_isolate=False))
            self.assertEqual(item["after_paths"], ["app.py"])


class ReviewSnapshotGuardTests(unittest.TestCase):
    """The review gate must refuse an owner commit hidden behind a dirty snapshot.

    bug-hunter 2026-12-30: after review_failed the old code ignored the adoption
    result and only compared after_paths/after_hashes with the working tree. A
    dirty tree that happened to equal the snapshot (uncommitted edit to a file
    already in the snapshot, plus an in-scope commit) was reviewed anyway.

    Legitimate case kept working: the executor's own uncommitted work is the
    post-execute snapshot and HEAD is still the plan baseline (no commits).
    """

    def _state(self, root: Path):
        o = load_orchestrator()
        paths = o.git_status_paths(root)
        hashes = o.hash_dirty_paths(root, paths)
        return o, paths, hashes

    def _check(self, o, root: Path, item: dict, adopted: bool) -> bool:
        return o.review_snapshot_matches(
            item, o.git_status_paths(root), o.hash_dirty_paths(root, o.git_status_paths(root)),
            adopted, o.git_head_commit(root), item.get("baseline_commit"),
        )

    def test_dirty_tree_equal_to_snapshot_with_owner_commit_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner fix\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner allowed fix")
            (root / "other.py").write_text("VALUE = 99\n", encoding="utf-8")
            o, paths, hashes = self._state(root)
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"),
                         after_paths=paths, after_hashes=hashes)
            adopted = o.adopt_committed_review_repair(
                item, root, paths, hashes, allow_isolate=True)
            self.assertFalse(adopted)  # a dirty tree is never adopted
            self.assertFalse(self._check(o, root, item, adopted))

    def test_dirty_equal_snapshot_without_commits_allowed(self):
        # Executor's uncommitted work is exactly the post-execute snapshot and
        # HEAD is still the baseline: normal review must proceed.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# uncommitted executor work\n", encoding="utf-8")
            o, paths, hashes = self._state(root)
            item = _item(base, after_paths=paths, after_hashes=hashes)
            self.assertTrue(self._check(o, root, item, False))

    def test_clean_equal_snapshot_allowed_without_commit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            o, paths, hashes = self._state(root)
            item = _item(base, after_paths=paths, after_hashes=hashes)
            self.assertTrue(self._check(o, root, item, False))

    def test_clean_differs_without_commit_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "out-of-scope commit")
            o, paths, hashes = self._state(root)
            item = _item(base, after_paths=["app.py"], after_hashes={"app.py": "stale"})
            self.assertFalse(self._check(o, root, item, False))

    def test_clean_differs_adopted_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            o, paths, hashes = self._state(root)
            item = _item(base, after_paths=["app.py"], after_hashes={"app.py": "stale"})
            self.assertTrue(self._check(o, root, item, True))

    def test_dirty_never_allowed_even_if_adopted_flag_true(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# dirty\n", encoding="utf-8")
            o, paths, hashes = self._state(root)
            item = _item(base, after_paths=paths, after_hashes=hashes)
            self.assertFalse(self._check(o, root, item, True))


class ReviewEvidenceCommittedNewFileTests(unittest.TestCase):
    """bug-hunter 2026-12-30: after `review_failed` + retry with an owner-committed
    isolated repair, a NEW file must reach the review evidence. The strict
    default skips isolated commits, so a file added by the owner was invisible
    to the reviewer (false-approve risk).

    The fresh-review default stays strict: without a retry base the same commit
    is not treated as a repair base.
    """

    def _repo(self, td: Path):
        root = Path(td) / "repo"
        root.mkdir()
        base = _init_repo(root)
        (root / "feature.py").write_text("def feature():\n    return 1\n", encoding="utf-8")
        (root / "app.py").write_text("def multiply(a, b):\n    return a * b + 1\n", encoding="utf-8")
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "owner adds feature.py and fixes app.py")
        head = _git(root, "rev-parse", "HEAD")
        item = _item(base, allowed_paths=["app.py", "feature.py"],
                     new_or_changed_paths=["app.py"], retry_base_commit=head)
        return root, item

    def test_retry_evidence_includes_committed_new_file(self):
        with tempfile.TemporaryDirectory() as td:
            root, item = self._repo(Path(td))
            o = load_orchestrator()
            evidence = o.collect_router_review_evidence(root, item)
            self.assertIn("feature.py", evidence)
            self.assertIn("def feature()", evidence)

    def test_fresh_review_keeps_isolated_commits_out_of_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root, item = self._repo(Path(td))
            item["retry_base_commit"] = None
            o = load_orchestrator()
            evidence = o.collect_router_review_evidence(root, item)
            self.assertNotIn("feature.py", evidence)


class CleanSnapshotOwnerCommitRetryTests(unittest.TestCase):
    """End-to-end retry with a CLEAN post-execute snapshot (the #293 gap).

    When the executor left the worktree clean at `review_failed` (it committed
    its work, or had no changes), the owner's commit does not change the dirty
    snapshot. The old retry wiring therefore never set `retry_base_commit`, and
    the Reviewer saw no evidence for the owner's new file (false approve).
    """

    def _setup(self, td: Path, owner_files: dict[str, str],
               executor_commit: bool = False):
        root = Path(td) / "repo"
        root.mkdir()
        _init_repo(root)
        team = load_orchestrator()
        store = team.TaskStore(root)
        item = store.create(
            "Clean snapshot retry probe",
            "Add a new allowed file after review failure",
            [],
            auto_pipeline=False,
            isolate=True,
        )
        item["status"] = "planned"
        item["plan"] = (
            "1. Understanding\n2. Design\n"
            "3. Разрешённые к изменению файлы\n- app.py\n- feature.py\n"
            "4. Этапы реализации\n"
        )
        item["allowed_paths"] = ["app.py", "feature.py"]
        store.save(item)
        item = team.prepare_task_worktree(root, store, item)
        worktree = Path(item["worktree"]["path"])
        if executor_commit:
            # Executor committed its work in the isolated worktree before review:
            # the snapshot is clean, but HEAD != baseline with in-scope commits.
            (worktree / "app.py").write_text("def multiply(a, b):\n    return a * b + 1\n", encoding="utf-8")
            _git(worktree, "add", "-A")
            _git(worktree, "commit", "-qm", "executor committed app.py")
        # Clean post-execute snapshot; review_failed.
        item["after_paths"] = []
        item["after_hashes"] = {}
        item["status"] = "review_failed"
        item["repair_cycles"] = 1
        store.save(item)
        # Owner commits the fix in the worktree.
        for rel, content in owner_files.items():
            target = worktree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git(worktree, "add", "-A")
        _git(worktree, "commit", "-qm", "owner commit")
        head = _git(worktree, "rev-parse", "HEAD")
        return team, root, store, item, worktree, head

    def _retry_and_capture(self, team, root, item, worktree):
        captured = {}

        def fake_review(root_, store_, item_, workspace_root_, current_,
                        reviewer_mode_, codex_bin_, timeout_, stage_checkpoint_):
            captured["item"] = dict(item_)
            captured["evidence"] = team.collect_router_review_evidence(workspace_root_, item_)
            captured["retry_base_commit"] = item_.get("retry_base_commit")
            return "PASS: stub", "stub", stage_checkpoint_

        args = SimpleNamespace(root=str(root), id=item["id"],
                               codex_bin="unused", timeout=10)
        with mock.patch.object(team, "perform_review_with_tester",
                              side_effect=fake_review):
            team.retry_task(args)
        return captured

    def test_clean_snapshot_retry_includes_owner_new_file_in_evidence(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            team, root, store, item, worktree, head = self._setup(
                Path(td), {"feature.py": "def feature():\n    return 1\n"})
            captured = self._retry_and_capture(team, root, item, worktree)
            self.assertEqual(captured.get("retry_base_commit"), head)
            self.assertIn("feature.py", captured.get("evidence", ""))
            self.assertIn("def feature()", captured.get("evidence", ""))

    def test_clean_snapshot_with_executor_commit_includes_owner_new_file(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            team, root, store, item, worktree, head = self._setup(
                Path(td), {"feature.py": "def feature():\n    return 1\n"},
                executor_commit=True)
            captured = self._retry_and_capture(team, root, item, worktree)
            self.assertEqual(captured.get("retry_base_commit"), head)
            self.assertIn("feature.py", captured.get("evidence", ""))
            self.assertIn("def feature()", captured.get("evidence", ""))
            self.assertIn("app.py", captured.get("evidence", ""))

    def test_clean_snapshot_out_of_scope_commit_is_refused(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            team, root, store, item, worktree, head = self._setup(
                Path(td), {"out.py": "SECRET = 'x'\n"})
            with self.assertRaises(RuntimeError):
                self._retry_and_capture(team, root, item, worktree)

    def test_dirty_snapshot_equal_to_after_does_not_set_retry_base(self):
        """A dirty tree equal to the snapshot is not a clean committed-repair base."""
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            team, root, store, item, worktree, head = self._setup(
                Path(td), {"feature.py": "def feature():\n    return 1\n"})
            # Executor leaves app.py dirty; the snapshot includes that dirty state.
            (worktree / "app.py").write_text(
                "def multiply(a, b):\n    return a * b + 1\n", encoding="utf-8")
            item["after_paths"] = team.git_status_paths(worktree)
            item["after_hashes"] = team.hash_dirty_paths(worktree, item["after_paths"])
            store.save(item)
            # Owner commits a new file but leaves app.py dirty: current == after,
            # HEAD != baseline. The retry must not adopt this as a clean base.
            with self.assertRaises(RuntimeError):
                self._retry_and_capture(team, root, item, worktree)
            saved = team.TaskStore(root).load(item["id"])
            self.assertIsNone(saved.get("retry_base_commit"))


if __name__ == "__main__":
    unittest.main()