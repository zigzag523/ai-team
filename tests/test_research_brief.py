import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.research_brief import (
    build_research_brief,
    brief_handoff,
    brief_is_current,
)

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_research", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


PLAN = (
    "Критерии готовности.\n\n"
    "Разрешённые к изменению файлы\n"
    "- `src/app.py`\n\n"
    "4. Шаги реализации.\n"
    "5. Локальные тесты.\n"
)


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


class ResearchBriefTests(unittest.TestCase):
    def test_brief_detects_plan_scope_and_repo_changes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "config", "user.name", "AI Team Tests")
            git(root, "config", "user.email", "ai-team-tests@example.invalid")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")

            item = {"id": "0123456789", "plan_source": "test"}
            brief = build_research_brief(root, item, PLAN, ["src/app.py"], plan_source="test")
            self.assertTrue(brief_is_current(brief, root, PLAN, ["src/app.py"]))
            self.assertIn("RESEARCH BRIEF", brief_handoff(brief))

            (root / "src" / "app.py").write_text("print('changed')\n", encoding="utf-8")
            self.assertFalse(brief_is_current(brief, root, PLAN, ["src/app.py"]))

            (root / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
            self.assertTrue(brief_is_current(brief, root, PLAN, ["src/app.py"]))
            changed_plan = PLAN.replace("- `src/app.py`", "- `src/other.py`")
            self.assertFalse(brief_is_current(brief, root, changed_plan, ["src/other.py"]))
            self.assertFalse(brief_is_current(brief, root, PLAN + "\nextra\n", ["src/app.py"]))

    def test_preflight_is_skipped_for_current_planner_brief(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "config", "user.name", "AI Team Tests")
            git(root, "config", "user.email", "ai-team-tests@example.invalid")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")

            item = {
                "id": "0123456789",
                "plan": PLAN,
                "plan_source": "test",
                "research_brief": build_research_brief(
                    root, {"id": "0123456789"}, PLAN, ["src/app.py"], plan_source="test",
                ),
            }
            with patch.object(
                team, "run_stage_tool_loop",
                side_effect=AssertionError("preflight must be skipped"),
            ):
                result = team._execution_preflight_research(root, item, root)
            self.assertEqual("skipped", result["status"])
            self.assertEqual("planner_brief", result["reason"])
            self.assertIn("RESEARCH BRIEF", result["text"])

    def test_plan_generation_persists_research_brief(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "config", "user.name", "AI Team Tests")
            git(root, "config", "user.email", "ai-team-tests@example.invalid")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")
            item = {"id": "0123456789", "request": "Change the app", "plan_source": ""}
            with patch.object(team, "use_router_mode", return_value=True), \
                 patch.object(team, "router_plan", return_value=(PLAN, {"status": "final"})) as planner:
                plan, source = team.generate_plan_for_item(
                    root, item, "router", "codex", 30, research="off",
                )
            self.assertEqual("router", source)
            self.assertEqual(PLAN, plan)
            brief = item["research_brief"]
            self.assertTrue(brief_is_current(brief, root, PLAN, ["src/app.py"]))
            self.assertEqual("router", brief.get("plan_source"))

    def test_staged_only_change_invalidates_brief(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "config", "user.name", "AI Team Tests")
            git(root, "config", "user.email", "ai-team-tests@example.invalid")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")
            brief = build_research_brief(
                root, {"id": "0123456789"}, PLAN, ["src/app.py"], plan_source="test",
            )
            self.assertTrue(brief_is_current(brief, root, PLAN, ["src/app.py"]))

            (root / "src" / "app.py").write_text("print('staged')\n", encoding="utf-8")
            git(root, "add", "src/app.py")
            self.assertFalse(brief_is_current(brief, root, PLAN, ["src/app.py"]))

    def test_stale_brief_runs_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            root.mkdir()
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('base')\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "config", "user.name", "AI Team Tests")
            git(root, "config", "user.email", "ai-team-tests@example.invalid")
            git(root, "add", ".")
            git(root, "commit", "-qm", "initial")
            brief = build_research_brief(
                root, {"id": "0123456789"}, PLAN, ["src/app.py"], plan_source="test",
            )
            item = {"id": "0123456789", "plan": PLAN, "research_brief": brief}
            (root / "src" / "app.py").write_text("print('changed')\n", encoding="utf-8")
            calls: list[dict] = []

            def fake_loop(root_, loop_item, **kwargs):
                calls.append(kwargs)
                return {
                    "status": "final", "text": "fresh facts", "iterations": 1,
                    "calls": 1, "tools_used": ["read"], "identity": "fake",
                }

            with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
                result = team._execution_preflight_research(root, item, root)
            self.assertEqual("final", result["status"])
            self.assertEqual(1, len(calls))
            self.assertTrue(brief_is_current(item["research_brief"], root, PLAN, ["src/app.py"]))


if __name__ == "__main__":
    unittest.main()