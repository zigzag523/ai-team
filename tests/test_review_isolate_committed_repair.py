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
import subprocess
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()