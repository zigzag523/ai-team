"""Owner-committed manual repair as a valid retry base (non-isolated tasks).

Regression: after `execution_failed`/`review_failed` the owner may commit the
work (or a fix) with an ordinary git workflow. `retry` used to refuse with a
drift error because the committed HEAD differed from the task baseline and the
worktree was clean instead of matching the post-failure snapshot. The fix treats
a clean HEAD whose commits since the baseline stay inside `allowed_paths` as a
valid manual-repair base, while keeping the guard strict for uncommitted edits,
out-of-scope commits and isolated worktrees.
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
        "ai_team_orchestrator_manual_repair", ORCHESTRATOR)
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


class OwnerCommittedRepairAllowedTests(unittest.TestCase):
    def test_scoped_commit_non_isolated_allowed(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("def multiply(a, b):\n    return a * b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner fix")
            item = {"status": "review_failed", "baseline_commit": base,
                    "allowed_paths": ["app.py"], "isolate": False}
            self.assertTrue(orchestrator.owner_committed_repair_allowed(root, item),
                            "коммит в allowed_paths — легитимная ручная база")

    def test_out_of_scope_or_isolated_or_empty_not_allowed(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "out of scope")
            item = {"status": "execution_failed", "baseline_commit": base,
                    "allowed_paths": ["app.py"], "isolate": False}
            self.assertFalse(orchestrator.owner_committed_repair_allowed(root, item),
                            "коммит вне allowed_paths не разрешает")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("# owner fix\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "isolated fix")
            item = {"status": "review_failed", "baseline_commit": base,
                    "allowed_paths": ["app.py"], "isolate": True}
            self.assertFalse(orchestrator.owner_committed_repair_allowed(root, item),
                            "изолированная задача остаётся строгой")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            item = {"status": "review_failed", "baseline_commit": base,
                    "allowed_paths": ["app.py"], "isolate": False}
            self.assertFalse(orchestrator.owner_committed_repair_allowed(root, item),
                            "без коммитов с baseline не разрешает")


class ValidatePlanBaselineCommittedBaseTests(unittest.TestCase):
    def _item(self, root: Path, base: str, **extra) -> dict:
        item = {"status": "review_failed", "baseline_commit": base,
                "allowed_paths": ["app.py"], "isolate": False,
                "baseline_paths": [], "baseline_hashes": {}}
        item.update(extra)
        return item

    def test_clean_committed_retry_base_accepted(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("def multiply(a, b):\n    return a * b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner fix")
            head = _git(root, "rev-parse", "HEAD")
            item = self._item(root, base, retry_base_commit=head)
            orchestrator.validate_plan_baseline(item, root)  # чистый закоммиченный фикс — ок

    def test_rename_from_out_of_scope_not_allowed(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            _git(root, "mv", "other.py", "new_allowed.py")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "rename out-of-scope into allowed")
            item = {"status": "changes_required", "baseline_commit": base,
                    "allowed_paths": ["new_allowed.py"], "isolate": False}
            self.assertFalse(
                orchestrator.owner_committed_repair_allowed(root, item),
                "rename of an out-of-scope file must not satisfy allowed_paths "
                "(regression: diff --name-only hides the old path)",
            )

    def test_rename_within_allowed_allowed(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            _git(root, "mv", "app.py", "app2.py")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "rename in-scope")
            item = {"status": "changes_required", "baseline_commit": base,
                    "allowed_paths": ["app.py", "app2.py"], "isolate": False}
            self.assertTrue(orchestrator.owner_committed_repair_allowed(root, item))

    def test_uncommitted_edit_still_refused(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("def multiply(a, b):\n    return a * b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner fix")
            head = _git(root, "rev-parse", "HEAD")
            (root / "app.py").write_text("# uncommitted owner edit\n", encoding="utf-8")
            item = self._item(root, base, retry_base_commit=head)
            with self.assertRaises(RuntimeError):
                orchestrator.validate_plan_baseline(item, root)

    def test_out_of_scope_commit_still_refused(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = _init_repo(root)
            (root / "app.py").write_text("def multiply(a, b):\n    return a * b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n", encoding="utf-8")
            _git(root, "add", "-A")
            _git(root, "commit", "-qm", "owner fix")
            (root / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(root, "add", "other.py")
            _git(root, "commit", "-qm", "out of scope")
            item = self._item(root, base, retry_base_commit=_git(root, "rev-parse", "HEAD"))
            with self.assertRaises(RuntimeError):
                orchestrator.validate_plan_baseline(item, root)


if __name__ == "__main__":
    unittest.main()