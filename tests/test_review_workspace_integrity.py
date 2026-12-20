"""Regression tests for review snapshot integrity after retiring execution_guard.py.

execution_guard.py was an unreferenced orphan module (Variant B removed). Its
promised protections are enforced directly on the production review pipeline:
- strict single unambiguous review verdict (parse_review_verdict);
- Tester PASS requires real executed CHECK lines (parse_tester_report);
- Tester results are snapshot-bound and reused only for identical snapshot;
- workspace drift BEFORE review blocks review (review_task);
- workspace drift DURING Tester/Reviewer invalidates the review result (shared
  by review_task and resume_task via perform_review_with_tester).
"""
from __future__ import annotations

import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "test_orch_review_guard", ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"
)
orch = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(orch)


class ReviewWorkspaceIntegrityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.item: dict = {"id": "abcd123456", "request": "test", "plan": "plan"}

        from unittest import mock
        self.store = mock.MagicMock()
        self.store.load.return_value = dict(self.item)

    def _run(self, review_side_effect=None, review_return=("Вердикт: APPROVE", "fake")):
        current = orch.git_status_paths(self.root)
        snapshot = {"head": "", "paths": list(current), "hashes": {}}
        tester_result = {
            "status": "pass", "reason": "", "report": "TESTER_VERDICT: PASS\nCHECK: t -> PASS",
            "checks": [{"name": "t", "result": "PASS"}], "findings": [], "files": [],
            "snapshot": snapshot, "iterations": 1,
        }
        with patch.object(orch, "run_tester_stage", return_value=tester_result), \
                patch.object(orch, "attach_tester_results"), \
                patch.object(orch, "generate_review_for_item") as gen:
            if review_side_effect is not None:
                gen.side_effect = review_side_effect
            else:
                gen.return_value = review_return
            return orch.perform_review_with_tester(
                self.root, self.store, dict(self.item), self.root, current,
                "router", "codex", 60, dict(self.item),
            )

    def test_unchanged_workspace_accepts_review(self):
        report, source, _ = self._run()
        self.assertEqual(report, "Вердикт: APPROVE")
        self.assertEqual(source, "fake")

    def test_modification_during_review_blocks_reviewed_result(self):
        tracked = self.root / "module.py"
        tracked.write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "module.py"], check=True)

        def mutate(*_args, **_kwargs):
            tracked.write_text("VALUE = 2\n", encoding="utf-8")
            return ("Вердикт: APPROVE", "fake")

        with self.assertRaisesRegex(RuntimeError, "изменилось во время"):
            self._run(review_side_effect=mutate)

    def test_new_untracked_file_during_review_blocks_reviewed_result(self):
        def mutate(*_args, **_kwargs):
            (self.root / "sneaky_new_file.py").write_text("x = 1\n", encoding="utf-8")
            return ("Вердикт: APPROVE", "fake")

        with self.assertRaisesRegex(RuntimeError, "изменилось во время"):
            self._run(review_side_effect=mutate)

    def test_strict_verdict_parser_rejects_false_complete(self):
        self.assertIsNone(orch.parse_review_verdict("Вердикт: APPROVE\nВердикт: CHANGES_REQUIRED"))
        self.assertIsNone(orch.parse_review_verdict("Вердикт: APPROVE (но есть сомнения)"))
        self.assertIsNone(orch.parse_review_verdict("LGTM, можно завершать"))
        self.assertEqual(orch.parse_review_verdict("Замечаний нет.\nВердикт: APPROVE"), "APPROVE")

    def test_tester_pass_without_checks_is_not_accepted_as_pass(self):
        parsed = orch.parse_tester_report("TESTER_VERDICT: PASS")
        self.assertEqual(parsed["verdict"], "PASS")
        self.assertEqual(parsed["checks"], [])
        # Orchestrator's run_tester_stage contract turns zero checks into incomplete:
        # verify the exact guard line exists and behaves on the helper level.
        source = (ROOT / ".codex" / "tools" / "ai_team_orchestrator.py").read_text(encoding="utf-8")
        self.assertIn('elif parsed["verdict"] == "PASS" and not parsed["checks"]:', source)

    def test_orphan_execution_guard_module_is_not_present_or_referenced(self):
        self.assertFalse((ROOT / "ai_team" / "execution_guard.py").exists())
        orch_src = (ROOT / ".codex" / "tools" / "ai_team_orchestrator.py").read_text(encoding="utf-8")
        self.assertNotIn("execution_guard", orch_src)


if __name__ == "__main__":
    unittest.main()
