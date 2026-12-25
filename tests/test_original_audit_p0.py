"""P0 guarantees: snapshots before execute/resume, single partial replay, bound verdict."""
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_team.execution_guard import (
    make_snapshot, parse_bound_verdict, plan_fingerprint, verdict_binding_line,
)

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_audit", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


class OriginalAuditP0Tests(unittest.TestCase):
    def _repo(self, td):
        root = Path(td) / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        return root

    def _planned_item(self, store, plan="1. Task\n3. Разрешённые к изменению файлы\n- `new.py`\n4. Steps"):
        item = store.create("P0 task", "Implement a safe local change", [])
        item["status"] = "planned"
        item["plan"] = plan
        item["plan_hash"] = plan_fingerprint(plan)
        store.save(item)
        return item

    def test_execute_rejects_plan_changed_after_approval(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(td)
            store = team.TaskStore(root)
            item = self._planned_item(store)
            item["plan"] += "\n- extra.py"
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=1)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "План изменился"):
                    team.execute_task(args)

    def test_execute_rejects_stale_snapshot(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(td)
            (root / "untracked.py").write_text("changed", encoding="utf-8")
            store = team.TaskStore(root)
            item = self._planned_item(store)
            item["execution_snapshot"] = make_snapshot([], {})
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=1)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "Git status изменился"):
                    team.execute_task(args)

    def test_resume_rejects_second_application_of_same_partial_record(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(td)
            store = team.TaskStore(root)
            item = self._planned_item(store)
            snapshot = make_snapshot([], {})
            item["status"] = "interrupted"
            item["interrupted_stage"] = "execute"
            item["recovery_snapshot"] = snapshot
            item["recovery_snapshot_id"] = snapshot["id"]
            item["applied_recovery_ids"] = [snapshot["id"]]
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=1)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "уже была применена"):
                    team.resume_task(args)

    def test_verdict_requires_exact_task_and_snapshot_binding(self):
        digest = "a" * 64
        good = f"Review text\n{verdict_binding_line('0123456789', digest).replace('<APPROVE|CHANGES_REQUIRED|INCOMPLETE>', 'APPROVE')}"
        self.assertEqual(
            parse_bound_verdict(good, task_id="0123456789", snapshot_digest=digest), "APPROVE"
        )
        self.assertIsNone(parse_bound_verdict(good, task_id="9876543210", snapshot_digest=digest))
        self.assertIsNone(parse_bound_verdict(good, task_id="0123456789", snapshot_digest="b" * 64))
        self.assertIsNone(parse_bound_verdict("Вердикт: APPROVE", task_id="0123456789", snapshot_digest=digest))

    def test_auto_pipeline_accepts_only_bound_approve(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(td)
            store = team.TaskStore(root)
            item = self._planned_item(store)
            digest = "c" * 64
            item["status"] = "reviewed"
            item["review_snapshot_digest"] = digest
            line = verdict_binding_line(item["id"], digest).replace(
                "<APPROVE|CHANGES_REQUIRED|INCOMPLETE>", "APPROVE"
            )
            item["review_report"] = f"Reviewed\n{line}"
            store.save(item)
            self.assertEqual(team.continue_auto_pipeline(root, item["id"], "codex", 1), 0)
            self.assertEqual(store.load(item["id"])["status"], "reviewed")


if __name__ == "__main__":
    unittest.main()
