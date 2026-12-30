"""Review stage must adopt a clean, in-scope owner commit as post-execute base.

Regression: after `review_failed` (non-isolated) the owner commits a fix in
allowed_paths and runs `retry`. `retry` accepts the commit as its retry base,
but the review stage still compared the tree with the pre-fix post-execute
snapshot and refused with "Рабочее состояние отличается от состояния после
execute; ревью остановлено" — while the same committed repair works after
`execution_failed`. `adopt_committed_review_repair` must adopt only a clean
tree whose commits since the baseline are entirely inside allowed_paths, and
must never adopt isolated worktrees or out-of-scope/uncommitted changes.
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
        "ai_team_orchestrator_review_repair", ORCHESTRATOR)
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
        "isolate": False,
        "after_paths": ["app.py"],
        "after_hashes": {"app.py": "stale-digest"},
        "retry_base_commit": None,
    }
    item.update(overrides)
    return item


class AdoptCommittedReviewRepairTests(unittest.TestCase):
    def test_in_scope_clean_commit_is_adopted(self):
        o = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("def multiply(a, b):\n    return a * b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner allowed fix")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            current_paths = o.git_status_paths(root)
            current_hashes = o.hash_dirty_paths(root, current_paths)
            self.assertTrue(o.adopt_committed_review_repair(item, root, current_paths, current_hashes))
            self.assertEqual(item["after_paths"], [])
            self.assertEqual(item["after_hashes"], {})

    def test_out_of_scope_commit_not_adopted(self):
        o = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner fix\n", encoding="utf-8")
            (root / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "fix plus out-of-scope file")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            current_paths = o.git_status_paths(root)
            current_hashes = o.hash_dirty_paths(root, current_paths)
            self.assertFalse(o.adopt_committed_review_repair(item, root, current_paths, current_hashes))
            self.assertEqual(item["after_paths"], ["app.py"])
            self.assertEqual(item["after_hashes"], {"app.py": "stale-digest"})

    def test_uncommitted_allowed_edit_not_adopted(self):
        o = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner uncommitted fix\n", encoding="utf-8")
            item = _item(base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            current_paths = o.git_status_paths(root)
            current_hashes = o.hash_dirty_paths(root, current_paths)
            self.assertFalse(o.adopt_committed_review_repair(item, root, current_paths, current_hashes))
            self.assertEqual(item["after_paths"], ["app.py"])

    def test_isolated_task_not_adopted(self):
        o = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner fix\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner fix in isolated-style root")
            item = _item(base, isolate=True, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            current_paths = o.git_status_paths(root)
            current_hashes = o.hash_dirty_paths(root, current_paths)
            self.assertFalse(o.adopt_committed_review_repair(item, root, current_paths, current_hashes))


if __name__ == "__main__":
    unittest.main()