from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.project_memory import ProjectMemoryStore

ORCHESTRATOR_PATH = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_project_memory_test", ORCHESTRATOR_PATH)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


class ProjectMemoryPlannerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.base / "state")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.memory = ProjectMemoryStore(self.root)

    def _records(self) -> None:
        approved, _ = self.memory.add(
            "architecture", "Payments are isolated behind app/payments/gateway.py.",
            source="owner:cli", confidence=1.0,
        )
        self.memory.approve(approved["id"])
        self.memory.add(
            "known_issues", "PENDING ONLY: dashboard cache can become stale.",
            source="ai:reviewer", confidence=0.7,
        )

    def _patch_index(self, **extra):
        profile = {"generated_at": "2026-12-19T00:00:00+00:00", "schema_version": 1}
        stack = [
            patch.object(team, "analyze_project", return_value=profile),
            patch.object(team, "save_profile", return_value=self.base / "profile.json"),
            patch.object(team, "format_profile", return_value="A small project profile."),
        ]
        for context in stack:
            context.start()
            self.addCleanup(context.stop)
        for target, value in extra.items():
            context = patch.object(team, target, value)
            context.start()
            self.addCleanup(context.stop)

    def test_router_planner_receives_only_relevant_approved_memory(self):
        self._records()
        captured = {}

        def fake_router_plan(root, item, **kwargs):
            captured.update(item)
            return ("Read-only research; no files for modification.",
                    {"mode": kwargs.get("research", "auto"), "status": "off"})

        self._patch_index(
            use_router_mode=lambda *a, **k: True,
            router_plan=fake_router_plan,
            validate_execution_scope=lambda *_: [],
        )
        item = {"request": "Review payments integration", "baseline_paths": []}
        plan, source = team.generate_plan_for_item(self.root, item, "auto", "codex", 10)
        self.assertEqual(source, "router")
        self.assertIn("app/payments/gateway.py", captured["project_memory_context"])
        self.assertNotIn("PENDING ONLY", captured["project_memory_context"])
        self.assertNotIn("project_memory_context", item)

    def test_codex_planner_receives_memory_in_prompt_without_persisting_it(self):
        self._records()
        captured = {}

        def fake_codex(prompt, *_args, **_kwargs):
            captured["prompt"] = prompt
            return "Read-only research; no files for modification."

        self._patch_index(
            use_router_mode=lambda *a, **k: False,
            run_codex=fake_codex,
            validate_execution_scope=lambda *_: [],
        )
        item = {"request": "Review payments integration", "baseline_paths": []}
        plan, source = team.generate_plan_for_item(self.root, item, "codex", "codex", 10)
        self.assertEqual(source, "codex-explicit")
        self.assertIn("app/payments/gateway.py", captured["prompt"])
        self.assertNotIn("PENDING ONLY", captured["prompt"])
        self.assertNotIn("project_memory_context", item)

    def test_reviewer_ai_proposals_are_saved_pending_not_approved(self):
        report = (
            "Блокирующих замечаний нет.\n"
            "PROJECT_MEMORY_PROPOSALS_JSON:\n"
            '[{"category":"conventions","content":"Service clients are created through the adapter layer.","confidence":0.88}]\n'
            "Вердикт: APPROVE"
        )
        self._patch_index(use_router_mode=lambda *a, **k: True, router_review=lambda *a, **k: report)
        returned, source = team.generate_review_for_item(
            self.root, {"id": "0123456789", "request": "Review adapters"}, [], "auto", "codex", 10
        )
        self.assertEqual(returned, report)
        self.assertEqual(source, "router")
        pending = self.memory.list_pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["status"], "pending")
        self.assertEqual(pending[0]["source"], "ai:reviewer:router")
        self.assertNotIn("adapter layer", self.memory.get_context("service clients"))


if __name__ == "__main__":
    unittest.main()