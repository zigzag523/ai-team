"""Regression tests for explicitly read-only analytical tasks."""
import contextlib
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_analysis_mode", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


class AnalyticalTaskModeTests(unittest.TestCase):
    def make_repo(self, base: Path) -> Path:
        root = base / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
        (root / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
        return root

    def make_analysis_task(self, root: Path, state: Path) -> tuple[team.TaskStore, dict]:
        store = team.TaskStore(root)
        item = store.create(
            "Read-only analysis",
            "Inspect the repository and report architectural gaps.",
            [],
            baseline_hashes={},
            planner_mode="router",
            reviewer_mode="router",
            isolate=True,
        )
        item["analysis_only"] = True
        item["plan"] = "## Архитектурный анализ\nВыводы и подтверждённые факты."
        item["status"] = "planned"
        store.save(item)
        return store, store.load(item["id"])

    def test_analysis_only_accepts_report_without_writable_files_section(self):
        report = (
            "## Анализ архитектуры\n"
            "Найденные модули: src/core.py и tests/test_core.py.\n"
            "Рекомендации приведены только как предложения."
        )
        self.assertEqual(team.validate_analysis_only_plan(report), [])

    def test_analysis_only_accepts_explicit_read_only_sentinel(self):
        report = (
            "## Анализ\n"
            "Краткие выводы.\n"
            "3. Разрешённые к изменению файлы\n"
            "- Нет файлов для изменения (read-only исследование)\n"
            "4. Итог\n"
        )
        self.assertEqual(team.validate_analysis_only_plan(report), [])

    def test_analysis_only_rejects_a_writable_file_allow_list(self):
        report = (
            "3. Разрешённые к изменению файлы\n"
            "- src/core.py\n"
            "4. Этапы реализации\n"
        )
        with self.assertRaisesRegex(RuntimeError, "(?i)analysis-only"):
            team.validate_analysis_only_plan(report)

    def test_ordinary_implementation_plan_still_requires_exact_allow_list(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(RuntimeError, "нет отдельного раздела"):
                team.validate_execution_scope(
                    {"plan": "## Архитектурный анализ\nТолько выводы.", "baseline_paths": []},
                    Path(td),
                )

    def test_analysis_only_prompt_does_not_request_fake_writable_paths(self):
        prompt = team.build_plan_prompt({
            "request": "Analyze the repository.",
            "analysis_only": True,
            "baseline_paths": [],
        })
        self.assertIn("ВЕРНИ АНАЛИТИЧЕСКИЙ ОТЧЁТ", prompt)
        self.assertIn("задача навсегда read-only", prompt)
        self.assertNotIn("раздел 3 обязан называться", prompt)

    def test_router_planner_uses_analysis_only_output_contract(self):
        # The prompt is assembled before any Router call; patch its transport boundary.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "AGENTS.md").write_text("read-only test rules", encoding="utf-8")
            seen = {}

            def fake_generate(_root, _role, prompt, _system, _tokens, **kwargs):
                seen["prompt"] = prompt
                return "## Анализ\nГотово.", "router/free"

            with patch.object(team, "build_repository_outline", return_value="## index"), \
                 patch.object(team, "_router_generate", side_effect=fake_generate):
                result = team.router_plan(
                    root,
                    {"id": "task-1", "request": "Analyze", "analysis_only": True,
                     "project_intelligence": "profile"},
                    research="off",
                )
            self.assertTrue(result[0].startswith("Планировщик: Router (router/free)\\n\\n"))
            self.assertTrue(result[0].endswith("## Анализ\\nГотово."))
            self.assertIn("Верни аналитический отчёт", seen["prompt"])
            self.assertNotIn("Разрешённые к изменению файлы — точный список", seen["prompt"])

    def test_plan_cli_persists_analysis_only_and_finishes_without_allow_list(self):
        report = "## Анализ\nПодтверждённая архитектура и список рисков."
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = self.make_repo(Path(td))
            task_file = Path(td) / "request.txt"
            task_file.write_text("Analyze the repository.", encoding="utf-8")
            args = SimpleNamespace(
                root=str(root), task_file=str(task_file), title="Analysis",
                planner="router", reviewer="router", allow_router=False,
                isolate=True, codex_bin="codex", timeout=10, research="off",
                analysis_only=True,
            )

            def fake_generate(_root, item, *_args, **_kwargs):
                self.assertIs(item.get("analysis_only"), True)
                team.validate_analysis_only_plan(report)
                return report, "router"

            output = io.StringIO()
            with patch.object(team, "generate_plan_for_item", side_effect=fake_generate), \
                 contextlib.redirect_stdout(output):
                self.assertEqual(team.create_plan(args), 0)

            items = team.TaskStore(root).list()
            self.assertEqual(len(items), 1)
            self.assertIs(items[0].get("analysis_only"), True)
            self.assertEqual(items[0]["status"], "planned")
            self.assertIn("analysis-only", output.getvalue().lower())
            self.assertNotIn(f"execute {items[0]['id']}", output.getvalue())

    def test_analysis_only_blocks_execute_patch_apply_review_and_resume(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = self.make_repo(Path(td))
            store, item = self.make_analysis_task(root, Path(td) / "state")
            args = SimpleNamespace(
                root=str(root), id=item["id"], codex_bin="codex", timeout=10,
                reviewer="router", isolate=True,
            )

            blocked_calls = (
                team._execute_task_unlocked,
                team.draft_router_patch,
                team.apply_saved_router_patch,
                team._review_task_unlocked,
            )
            for call in blocked_calls:
                with self.subTest(call=call.__name__):
                    with self.assertRaisesRegex(RuntimeError, "analysis-only"):
                        call(args)

            current = store.load(item["id"])
            current["status"] = "interrupted"
            current["interrupted_stage"] = "execute"
            store.save(current)
            with self.assertRaisesRegex(RuntimeError, "analysis-only"):
                team._resume_task_unlocked(args)

            current = store.load(item["id"])
            current["status"] = "execution_failed"
            store.save(current)
            with self.assertRaisesRegex(RuntimeError, "analysis-only"):
                team.retry_task(args)

    def test_malformed_analysis_only_metadata_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Повреждён флаг analysis_only"):
            team.ensure_implementation_action_allowed(
                {"analysis_only": "true"}, "execute"
            )

    def test_analysis_only_auto_pipeline_completes_without_implementation(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = self.make_repo(Path(td))
            store, item = self.make_analysis_task(root, Path(td) / "state")
            with patch.object(team, "execute_task", side_effect=AssertionError("execute must not run")), \
                 patch.object(team, "review_task", side_effect=AssertionError("review must not run")):
                self.assertEqual(team.continue_auto_pipeline(root, item["id"], "codex", 10), 0)
            completed = store.load(item["id"])
            self.assertTrue(completed["auto_pipeline_complete"])
            self.assertEqual(completed["status"], "planned")

    def test_analysis_only_cli_flag_is_explicit_and_scoped_to_plan(self):
        parser = team.build_parser()
        args = parser.parse_args([
            "plan", "--title", "Analysis", "--task-file", "request.txt",
            "--analysis-only",
        ])
        self.assertTrue(args.analysis_only)
        run_args = parser.parse_args(["run", "Implement a feature"])
        self.assertFalse(hasattr(run_args, "analysis_only"))


if __name__ == "__main__":
    unittest.main()
