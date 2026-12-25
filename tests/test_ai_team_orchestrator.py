import importlib.util
import json
import os
import sys
import types
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


class OrchestratorTests(unittest.TestCase):
    def _create_planned_task(self, root: Path, auto_pipeline: bool = False):
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
        (root / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "tracked.py"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
        store = team.TaskStore(root)
        item = store.create("Worktree task", "Recover task-local changes safely", [], baseline_hashes={})
        item["status"] = "planned"
        item["plan"] = (
            "1. Понимание задачи\n2. Архитектура\n"
            "3. Разрешённые к изменению файлы\n- `change.py`\n"
            "4. Этапы реализации"
        )
        item["auto_pipeline"] = auto_pipeline
        store.save(item)
        return store, item

    def test_secret_detector_flags_common_tokens(self):
        self.assertTrue(team.contains_secret_like_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345"))
        self.assertTrue(team.contains_secret_like_text("OPENAI_API_KEY=sk-12345678901234567890"))
        self.assertFalse(team.contains_secret_like_text("Fix user-facing copy"))

    def test_store_persists_task_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            item = store.create("Review bug", "Fix the testimonial display", [".codex/config.toml"])
            loaded = store.load(item["id"])
            self.assertEqual(loaded["request"], "Fix the testimonial display")
            self.assertEqual(store.list()[0]["id"], item["id"])
            self.assertEqual(store.task_path(item["id"]).stat().st_mode & 0o777, 0o600)
            self.assertEqual(store.directory.stat().st_mode & 0o777, 0o700)

    def test_store_rejects_secret_like_request(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            with self.assertRaises(RuntimeError):
                store.create("Unsafe", "Use API_KEY=sk-12345678901234567890", [])

    def test_plan_prompt_is_read_only_and_protects_existing_changes(self):
        prompt = team.build_plan_prompt({
            "request": "Fix the reviews screen",
            "planner_advice": "Check data mapping",
            "baseline_paths": ["secret_store/example.secret", "bot/handlers/menu.py"],
        })
        self.assertIn("Только чтение", prompt)
        self.assertIn("secret_store/example.secret", prompt)
        self.assertIn("НЕ изменяй файлы", prompt)
        self.assertIn("реальные запросы или мутации внешних сервисов", prompt)

    def test_execution_prompt_prohibits_existing_dirty_paths_and_external_actions(self):
        prompt = team.build_execution_prompt({
            "request": "Fix a local bug",
            "plan": "Разрешённые к изменению файлы: bot/service.py",
            "baseline_paths": ["bot/service.py", "secret_store/a.secret"],
        })
        self.assertIn("bot/service.py", prompt)
        self.assertIn("secret_store/a.secret", prompt)
        self.assertIn("Не выполняй commit, push, deploy", prompt)

    def test_codex_command_uses_sandbox_ephemeral_and_no_yolo(self):
        cmd = team.codex_command("/usr/bin/codex", "workspace-write", Path("/repo"))
        self.assertEqual(cmd[:5], ["/usr/bin/codex", "exec", "--sandbox", "workspace-write", "--cd"])
        self.assertIn("--ephemeral", cmd)
        self.assertNotIn("--yolo", cmd)
        self.assertEqual(cmd[-1], "-")

    def test_codex_lock_is_free_reports_free_and_occupied_states(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            project = Path(td) / "project"
            self.assertTrue(team.codex_lock_is_free(project))
            with team.codex_lock(project):
                self.assertFalse(team.codex_lock_is_free(project))
            self.assertTrue(team.codex_lock_is_free(project))

    def test_run_codex_uses_one_project_lock_root_for_distinct_worktrees(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            project = Path(td) / "project"
            workspaces = [Path(td) / "trees" / "task-a", Path(td) / "trees" / "task-b"]
            usage = __import__("ai_team.codex_usage", fromlist=["CodexUsage", "UsageWindow"])
            safe_usage = usage.CodexUsage(
                True, (usage.UsageWindow("codex", "primary", 10.0, None),), True, "", "chatgpt"
            )
            original_lock = team.codex_lock
            lock_roots = []
            def recording_lock(lock_root):
                lock_roots.append(Path(lock_root))
                return original_lock(lock_root)
            def fake_runner(cmd, **kwargs):
                return SimpleNamespace(returncode=0, stdout="Done", stderr="")
            with patch.object(team, "codex_lock", side_effect=recording_lock):
                for workspace in workspaces:
                    self.assertEqual(
                        team.run_codex(
                            "safe test prompt", workspace, "read-only",
                            binary=os.sys.executable, runner=fake_runner,
                            usage_reader=lambda _binary: safe_usage, lock_root=project,
                        ),
                        "Done",
                    )
            self.assertEqual(lock_roots, [project, project])

    def test_second_codex_process_cannot_start_while_first_holds_project_lock(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            project = Path(td) / "project"
            workspace_one = Path(td) / "trees" / "task-one"
            workspace_two = Path(td) / "trees" / "task-two"
            ready = Path(td) / "first-started"
            release = Path(td) / "release-first"
            outcome = Path(td) / "first-outcome"
            child_code = r"""
import importlib.util
import sys
import time
from pathlib import Path
from types import SimpleNamespace

module_path, project, workspace, ready, release, outcome = sys.argv[1:]
spec = importlib.util.spec_from_file_location("child_ai_team_orchestrator", module_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
from ai_team.codex_usage import CodexUsage, UsageWindow
usage = CodexUsage(True, (UsageWindow("codex", "primary", 10.0, None),), True, "", "chatgpt")

def fake_runner(cmd, **kwargs):
    Path(ready).write_text("started", encoding="utf-8")
    deadline = time.monotonic() + 15
    while not Path(release).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return SimpleNamespace(returncode=0, stdout="first complete", stderr="")

try:
    result = module.run_codex(
        "first prompt", Path(workspace), "read-only",
        binary=sys.executable, runner=fake_runner,
        usage_reader=lambda _binary: usage, lock_root=Path(project),
    )
    Path(outcome).write_text("ok:" + result, encoding="utf-8")
except BaseException as exc:
    Path(outcome).write_text("error:" + type(exc).__name__, encoding="utf-8")
"""
            first = subprocess.Popen(
                [sys.executable, "-c", child_code, str(MODULE), str(project),
                 str(workspace_one), str(ready), str(release), str(outcome)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            calls = []
            usage = __import__("ai_team.codex_usage", fromlist=["CodexUsage", "UsageWindow"])
            safe_usage = usage.CodexUsage(
                True, (usage.UsageWindow("codex", "primary", 10.0, None),), True, "", "chatgpt"
            )
            try:
                deadline = time.monotonic() + 8
                while not ready.exists() and first.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), "Первый процесс не дошёл до fake Codex runner.")
                def second_runner(cmd, **kwargs):
                    calls.append(cmd)
                    return SimpleNamespace(returncode=0, stdout="second complete", stderr="")
                with self.assertRaises(team.CodexQuotaBlocked):
                    team.run_codex(
                        "second prompt", workspace_two, "read-only",
                        binary=os.sys.executable, runner=second_runner,
                        usage_reader=lambda _binary: safe_usage, lock_root=project,
                    )
                self.assertEqual(calls, [], "Второй Codex runner не должен запускаться до освобождения общего lock.")
            finally:
                release.write_text("release", encoding="utf-8")
                stdout, stderr = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, stderr or stdout)
            self.assertEqual(outcome.read_text(encoding="utf-8"), "ok:first complete")

    def test_run_codex_captures_stdout_and_passes_prompt_on_stdin(self):
        seen = {}
        def fake_runner(cmd, **kwargs):
            seen["cmd"] = cmd
            seen.update(kwargs)
            return SimpleNamespace(returncode=0, stdout="Done", stderr="not persisted")
        usage = __import__("ai_team.codex_usage", fromlist=["CodexUsage", "UsageWindow"])
        safe_usage = usage.CodexUsage(True, (usage.UsageWindow("codex", "codex primary", 10.0, None),), True, "", "chatgpt")
        with patch.object(team, "read_codex_usage", return_value=safe_usage):
            result = team.run_codex("hello", Path("/repo"), "read-only", binary=os.sys.executable, runner=fake_runner)
        self.assertEqual(result, "Done")
        self.assertEqual(seen["input"], "hello")
        self.assertTrue(seen["capture_output"])
        self.assertIn("read-only", seen["cmd"])

    def test_run_codex_does_not_return_stderr_on_failure(self):
        def fake_runner(cmd, **kwargs):
            return SimpleNamespace(returncode=7, stdout="", stderr="private diagnostic")
        usage = __import__("ai_team.codex_usage", fromlist=["CodexUsage", "UsageWindow"])
        safe_usage = usage.CodexUsage(True, (usage.UsageWindow("codex", "codex primary", 10.0, None),), True, "", "chatgpt")
        with patch.object(team, "read_codex_usage", return_value=safe_usage):
            with self.assertRaisesRegex(RuntimeError, "кодом 7") as ctx:
                team.run_codex("hello", Path("/repo"), "read-only", binary=os.sys.executable, runner=fake_runner)
        self.assertNotIn("private diagnostic", str(ctx.exception))

    def test_run_codex_marks_mid_execution_429_as_quota_pause(self):
        def fake_runner(cmd, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 429 rate limit exceeded")
        usage = __import__("ai_team.codex_usage", fromlist=["CodexUsage", "UsageWindow"])
        safe_usage = usage.CodexUsage(True, (usage.UsageWindow("codex", "primary", 10.0, None),), True, "", "chatgpt")
        with patch.object(team, "read_codex_usage", return_value=safe_usage):
            with self.assertRaises(team.CodexQuotaBlocked):
                team.run_codex("hello", Path("/repo"), "read-only", binary=os.sys.executable, runner=fake_runner)

    def test_review_verdict_parser_requires_a_single_explicit_label(self):
        valid = {
            "No blockers.\nВердикт: APPROVE": "APPROVE",
            "**Verdict:** **CHANGES_REQUIRED**": "CHANGES_REQUIRED",
            "- Вердикт: INCOMPLETE.": "INCOMPLETE",
        }
        for report, expected in valid.items():
            with self.subTest(report=report):
                self.assertEqual(team.parse_review_verdict(report), expected)

        invalid = (
            "APPROVE is not warranted by the available evidence.",
            "Вердикт: APPROVE, although blocking issues remain.",
            "Вердикт: APPROVE / CHANGES_REQUIRED / INCOMPLETE",
            "Вердикт: APPROVE\nVerdict: CHANGES_REQUIRED",
            "No verdict was provided.",
        )
        for report in invalid:
            with self.subTest(report=report):
                self.assertIsNone(team.parse_review_verdict(report))

    def test_auto_pipeline_does_not_accept_approve_mentioned_only_in_prose(self):
        reports = (
            "APPROVE is not supported; manual inspection is required.",
            "Вердикт: APPROVE / CHANGES_REQUIRED",
            "Вердикт: APPROVE\nVerdict: CHANGES_REQUIRED",
        )
        for report in reports:
            with self.subTest(report=report):
                with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
                    root = Path(td) / "repo"
                    root.mkdir()
                    store = team.TaskStore(root)
                    item = store.create("Ambiguous review", "Check verdict parser", [])
                    item["status"] = "reviewed"
                    item["auto_pipeline"] = True
                    item["review_report"] = report
                    store.save(item)

                    self.assertEqual(team.continue_auto_pipeline(root, item["id"], "codex", 10), 1)
                    saved = store.load(item["id"])
                    self.assertEqual(saved["status"], "review_incomplete")
                    self.assertFalse(saved["auto_pipeline_complete"])

    def test_auto_pipeline_marks_approved_task_complete_and_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            item = store.create("Approved", "Complete a harmless task", [])
            item["status"] = "reviewed"
            item["auto_pipeline"] = True
            item["review_report"] = "Tests passed.\nVerdict: APPROVE"
            store.save(item)

            self.assertEqual(team.continue_auto_pipeline(root, item["id"], "codex", 10), 0)
            completed = store.load(item["id"])
            self.assertTrue(completed["auto_pipeline_complete"])
            revision = completed["revision"]
            self.assertEqual(team.continue_auto_pipeline(root, item["id"], "codex", 10), 0)
            self.assertEqual(store.load(item["id"])["revision"], revision)
            self.assertEqual(team.watch_all_candidates([completed]), [])

    def test_auto_pipeline_requires_explicit_approve_verdict(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            item = store.create("No verdict", "Review an example", [])
            item["status"] = "reviewed"
            item["review_report"] = "The diff is incomplete; no clear verdict was provided."
            store.save(item)
            result = team.continue_auto_pipeline(root, item["id"], "codex", 10)
            self.assertEqual(result, 1)
            self.assertEqual(store.load(item["id"])["status"], "review_incomplete")

    def test_plan_timeout_is_saved_as_resumable_interruption(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            task_file = Path(td) / "request.txt"
            task_file.write_text("Inspect and plan a safe local change.", encoding="utf-8")
            args = SimpleNamespace(
                root=str(root), task_file=str(task_file), title="Timeout plan", planner="codex",
                reviewer="auto", allow_router=False, codex_bin="codex", timeout=1,
            )
            with patch.object(team, "generate_plan_for_item", side_effect=subprocess.TimeoutExpired("codex", 1)):
                with self.assertRaises(subprocess.TimeoutExpired):
                    team.create_plan(args)
            items = team.TaskStore(root).list()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["status"], "interrupted")
            self.assertEqual(items[0]["interrupted_stage"], "plan")
            self.assertIn("recovery_hashes", items[0])

    def test_watch_recovers_stale_active_stage_after_restart(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Interrupted task", "Continue safe work", [])
            item["status"] = "executing"
            item["active_stage"] = "execute"
            store.save(item)
            args = SimpleNamespace(
                root=str(root), id=item["id"], poll_seconds=15, max_wait_hours=1,
                codex_bin="codex", timeout=30,
            )
            def fake_resume(resume_args):
                current = store.load(item["id"])
                self.assertEqual(current["status"], "interrupted")
                self.assertEqual(current["interrupted_stage"], "execute")
                current["status"] = "reviewed"
                store.save(current)
                return 0
            with patch.object(team, "resume_task", side_effect=fake_resume):
                self.assertEqual(team.watch_task(args), 0)
            self.assertEqual(store.load(item["id"])["status"], "reviewed")

    def test_watch_task_saves_recovery_snapshot_from_task_worktree(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            (worktree / "change.py").write_text("VALUE = 2\n", encoding="utf-8")
            item = store.load(item["id"])
            item["status"] = "executing"
            item["active_stage"] = "execute"
            store.save(item)
            args = SimpleNamespace(
                root=str(root), id=item["id"], poll_seconds=15, max_wait_hours=1,
                codex_bin="codex", timeout=30,
            )
            def fake_resume(_resume_args):
                current = store.load(item["id"])
                self.assertEqual(current["recovery_paths"], ["change.py"])
                self.assertEqual(
                    current["recovery_hashes"],
                    team.hash_dirty_paths(worktree, ["change.py"]),
                )
                current["status"] = "reviewed"
                store.save(current)
                return 0
            with patch.object(team, "resume_task", side_effect=fake_resume):
                self.assertEqual(team.watch_task(args), 0)

    def test_watch_all_saves_recovery_snapshot_from_task_worktree(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root, auto_pipeline=True)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            (worktree / "change.py").write_text("VALUE = 3\n", encoding="utf-8")
            item = store.load(item["id"])
            item["status"] = "executing"
            item["active_stage"] = "execute"
            store.save(item)
            args = SimpleNamespace(
                root=str(root), poll_seconds=15, max_wait_hours=1,
                codex_bin="codex", timeout=30,
            )
            class StopWatcherForTest(Exception):
                pass

            with patch.object(team, "codex_lock_is_free", return_value=False), patch.object(
                team, "_watch_sleep", side_effect=StopWatcherForTest
            ):
                with self.assertRaises(StopWatcherForTest):
                    team.watch_all_task(args)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "interrupted")
            self.assertEqual(saved["recovery_paths"], ["change.py"])
            self.assertEqual(
                saved["recovery_hashes"],
                team.hash_dirty_paths(worktree, ["change.py"]),
            )

    def test_invalid_task_worktree_never_falls_back_to_source_checkout_snapshot(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            (root / "source-only.py").write_text("OWNER_CHANGE = True\n", encoding="utf-8")
            item = store.load(item["id"])
            item["status"] = "executing"
            item["active_stage"] = "execute"
            item["worktree"]["path"] = str(root)
            store.save(item)
            args = SimpleNamespace(
                root=str(root), id=item["id"], poll_seconds=15, max_wait_hours=1,
                codex_bin="codex", timeout=30,
            )
            with self.assertRaises(RuntimeError):
                team.watch_task(args)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "executing")
            self.assertNotIn("recovery_paths", saved)
            self.assertNotIn("recovery_hashes", saved)
            self.assertEqual(saved["worktree"]["state"], "needs_review")

    def test_task_store_round_trips_isolation_preference(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item["isolate"] = True
            store.save(item)
            self.assertIs(store.load(item["id"])["isolate"], True)
            loaded = store.load(item["id"])
            loaded["isolate"] = False
            store.save(loaded)
            self.assertIs(store.load(item["id"])["isolate"], False)

    def test_plan_cli_isolate_persists_and_execute_uses_saved_preference(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "tracked.py"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            task_file = Path(td) / "request.txt"
            task_file.write_text("Add an isolated feature.", encoding="utf-8")
            plan_text = (
                "1. Понимание задачи\n2. Архитектура\n"
                "3. Разрешённые к изменению файлы\n- `change.py`\n"
                "4. Этапы реализации"
            )
            plan_args = team.build_parser().parse_args([
                "--root", str(root), "plan", "--title", "Isolated plan",
                "--task-file", str(task_file), "--planner", "router",
                "--reviewer", "router", "--isolate",
            ])
            self.assertTrue(plan_args.isolate)
            with patch.object(team, "generate_plan_for_item", return_value=(plan_text, "mock-plan")):
                self.assertEqual(team.create_plan(plan_args), 0)
            items = team.TaskStore(root).list()
            item = next(value for value in items if value["title"] == "Isolated plan")
            self.assertIs(team.TaskStore(root).load(item["id"])["isolate"], True)

            execute_args = team.build_parser().parse_args([
                "--root", str(root), "execute", item["id"],
            ])
            self.assertFalse(execute_args.isolate)
            used_workspaces = []
            def fake_codex(_prompt, workspace, _sandbox, _binary, **_kwargs):
                used_workspaces.append(Path(workspace))
                (Path(workspace) / "change.py").write_text("VALUE = 2\n", encoding="utf-8")
                return "mocked execution report"
            with patch.object(team, "run_codex", side_effect=fake_codex):
                self.assertEqual(team.execute_task(execute_args), 0)
            saved = team.TaskStore(root).load(item["id"])
            self.assertIs(saved["isolate"], True)
            self.assertEqual(saved["status"], "executed")
            self.assertEqual(len(used_workspaces), 1)
            self.assertNotEqual(used_workspaces[0], root)
            self.assertEqual(used_workspaces[0], Path(saved["worktree"]["path"]))

    def test_run_cli_isolate_uses_task_worktree_in_automatic_pipeline(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "tracked.py"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            plan_text = (
                "1. Понимание задачи\n2. Архитектура\n"
                "3. Разрешённые к изменению файлы\n- `new_feature.py`\n"
                "4. Этапы реализации"
            )
            args = team.build_parser().parse_args([
                "--root", str(root), "run", "Add a harmless feature",
                "--title", "Run isolated", "--planner", "router",
                "--reviewer", "router", "--isolate",
            ])
            self.assertTrue(args.isolate)
            used_workspaces = []
            def fake_codex(_prompt, workspace, sandbox, _binary, **_kwargs):
                used_workspaces.append(Path(workspace))
                self.assertEqual(sandbox, "workspace-write")
                (Path(workspace) / "new_feature.py").write_text("VALUE = 7\n", encoding="utf-8")
                return "mocked execution report"
            with patch.object(team, "generate_plan_for_item", return_value=(plan_text, "mock-plan")), \
                 patch.object(team, "run_codex", side_effect=fake_codex), \
                 patch.object(
                     team, "generate_review_for_item",
                     return_value=("No blockers.\nVerdict: APPROVE", "mock-review"),
                 ):
                self.assertEqual(team.run_full_task(args), 0)
            saved = next(
                value for value in team.TaskStore(root).list()
                if value["title"] == "Run isolated"
            )
            self.assertIs(saved["isolate"], True)
            self.assertEqual(saved["status"], "reviewed")
            self.assertTrue(saved["auto_pipeline_complete"])
            self.assertEqual(len(used_workspaces), 1)
            self.assertEqual(used_workspaces[0], Path(saved["worktree"]["path"]))
            self.assertNotEqual(used_workspaces[0], root)
            self.assertFalse((root / "new_feature.py").exists())

    def test_execute_cli_isolate_flag_prepares_and_uses_task_worktree(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            args = team.build_parser().parse_args([
                "--root", str(root), "execute", item["id"], "--isolate",
            ])
            self.assertTrue(args.isolate)
            with patch.object(team, "run_codex", return_value="mocked execution report") as fake_codex:
                self.assertEqual(team.execute_task(args), 0)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "executed")
            self.assertEqual(saved["worktree"]["state"], "ready")
            worktree = Path(saved["worktree"]["path"])
            self.assertTrue(worktree.is_dir())
            self.assertEqual(Path(fake_codex.call_args.args[1]), worktree)
            self.assertNotEqual(Path(fake_codex.call_args.args[1]), root)

    def test_resume_fails_closed_when_isolated_worktree_binding_is_lost(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            (worktree / "change.py").write_text("PARTIAL = True\\n", encoding="utf-8")
            item = store.load(item["id"])
            item["status"] = "quota_paused"
            item["pause_stage"] = "execute"
            item["after_paths"] = team.git_status_paths(worktree)
            item["after_hashes"] = team.hash_dirty_paths(worktree, item["after_paths"])
            item["isolate"] = True
            item.pop("worktree")
            store.save(item)
            source_before = (root / "tracked.py").read_bytes()
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")), \
                 patch.object(team, "prepare_task_worktree", side_effect=AssertionError("must not recreate")):
                with self.assertRaisesRegex(RuntimeError, "Потеряна обязательная привязка"):
                    team.resume_task(args)
            saved = store.load(item["id"])
            self.assertTrue(saved["isolate"])
            self.assertNotIn("worktree", saved)
            self.assertEqual(saved["status"], "quota_paused")
            self.assertEqual((root / "tracked.py").read_bytes(), source_before)
            self.assertTrue((worktree / "change.py").exists())

    def test_watch_and_recover_fail_closed_for_lost_isolated_binding(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root, auto_pipeline=True)
            item = team.prepare_task_worktree(root, store, item)
            item["status"] = "executing"
            item["active_stage"] = "execute"
            item["isolate"] = True
            item.pop("worktree")
            store.save(item)
            source_before = (root / "tracked.py").read_bytes()
            watch_args = SimpleNamespace(
                root=str(root), id=item["id"], poll_seconds=15, max_wait_hours=1,
                codex_bin="codex", timeout=30,
            )
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "Потеряна обязательная привязка"):
                    team.watch_task(watch_args)
                class StopDispatcher(Exception):
                    pass
                with patch.object(team, "_watch_sleep", side_effect=StopDispatcher):
                    with self.assertRaises(StopDispatcher):
                        team.watch_all_task(SimpleNamespace(
                            root=str(root), poll_seconds=15, max_wait_hours=1,
                            codex_bin="codex", timeout=30,
                        ))
                self.assertEqual(team.recover_tasks(SimpleNamespace(root=str(root))), 0)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "executing")
            self.assertNotIn("recovery_paths", saved)
            self.assertNotIn("recovery_hashes", saved)
            self.assertEqual((root / "tracked.py").read_bytes(), source_before)

    def test_isolated_plan_stage_without_worktree_remains_recoverable(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item["isolate"] = True
            item["status"] = "quota_paused"
            item["pause_stage"] = "plan"
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "generate_plan_for_item", return_value=(
                item["plan"], "mock-plan"
            )):
                self.assertEqual(team.resume_task(args), 0)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "planned")
            self.assertTrue(saved["isolate"])
            self.assertNotIn("worktree", saved)

    def test_resume_after_quota_pause_reuses_existing_worktree_and_partial_changes(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            partial = worktree / "change.py"
            partial.write_text("PARTIAL_IMPLEMENTATION = 1\\n", encoding="utf-8")
            item = store.load(item["id"])
            item["isolate"] = True
            item["status"] = "quota_paused"
            item["pause_stage"] = "execute"
            item["after_paths"] = team.git_status_paths(worktree)
            item["after_hashes"] = team.hash_dirty_paths(worktree, item["after_paths"])
            store.save(item)
            before = partial.read_bytes()
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            seen = []
            def fake_codex(_prompt, workspace, _sandbox, _binary, **_kwargs):
                seen.append(Path(workspace))
                self.assertEqual(partial.read_bytes(), before)
                return "continued safely"
            with patch.object(team, "run_codex", side_effect=fake_codex):
                self.assertEqual(team.resume_task(args), 0)
            saved = store.load(item["id"])
            self.assertEqual(seen, [worktree])
            self.assertEqual(saved["worktree"]["path"], str(worktree))
            self.assertEqual(partial.read_bytes(), before)
            self.assertEqual(saved["status"], "executed")
            self.assertFalse((root / "change.py").exists())

    def test_router_cooldown_resume_keeps_isolated_worktree_and_never_uses_paid_fallback(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            partial = worktree / "change.py"
            partial.write_text("IMPLEMENTED = True\\n", encoding="utf-8")
            item = store.load(item["id"])
            item["isolate"] = True
            item["status"] = "router_paused"
            item["pause_stage"] = "review"
            item["reviewer_mode"] = "router"
            item["after_paths"] = team.git_status_paths(worktree)
            item["after_hashes"] = team.hash_dirty_paths(worktree, item["after_paths"])
            store.save(item)
            before = partial.read_bytes()
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            seen = []
            def fake_review(workspace, _item, paths, mode, *_args, **kwargs):
                seen.append((Path(workspace), mode, kwargs.get("lock_root")))
                self.assertEqual(partial.read_bytes(), before)
                self.assertEqual(paths, ["change.py"])
                return "APPROVE", "router"
            with patch.object(team, "generate_review_for_item", side_effect=fake_review), \
                 patch.object(team, "generate_plan_for_item", side_effect=AssertionError("no plan")), \
                 patch.object(team, "run_codex", side_effect=AssertionError("no Codex fallback")):
                self.assertEqual(team.resume_task(args), 0)
            saved = store.load(item["id"])
            self.assertEqual(seen, [(worktree, "router", root)])
            self.assertEqual(saved["status"], "reviewed")
            self.assertEqual(saved["worktree"]["path"], str(worktree))
            self.assertEqual(partial.read_bytes(), before)
            self.assertEqual(saved["review_source"], "router")

    def test_review_fails_closed_when_isolated_worktree_binding_is_lost(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            partial = worktree / "change.py"
            partial.write_text("PARTIAL_REVIEW_TARGET = True\n", encoding="utf-8")

            item = store.load(item["id"])
            item["status"] = "executed"
            item["active_stage"] = ""
            item["isolate"] = True
            # Deliberately empty snapshots ensure a source-checkout snapshot
            # cannot accidentally make this regression test pass.
            item["after_paths"] = []
            item["after_hashes"] = {}
            item.pop("worktree")
            store.save(item)
            before_record = store.load(item["id"])
            source_before = (root / "tracked.py").read_bytes()
            partial_before = partial.read_bytes()
            source_status_before = team.git_status_paths(root)

            args = SimpleNamespace(
                root=str(root), id=item["id"], reviewer="router",
                codex_bin="codex", timeout=10,
            )
            with patch.object(
                team, "generate_review_for_item",
                side_effect=AssertionError("reviewer must not run"),
            ) as reviewer, patch.object(
                team, "run_codex",
                side_effect=AssertionError("Codex must not run"),
            ) as codex, patch.object(
                team, "prepare_task_worktree",
                side_effect=AssertionError("worktree must not be recreated"),
            ):
                with self.assertRaisesRegex(RuntimeError, "Потеряна обязательная привязка"):
                    team.review_task(args)

            reviewer.assert_not_called()
            codex.assert_not_called()
            self.assertEqual(store.load(item["id"]), before_record)
            self.assertEqual((root / "tracked.py").read_bytes(), source_before)
            self.assertEqual(partial.read_bytes(), partial_before)
            self.assertEqual(team.git_status_paths(root), source_status_before)

    def test_watch_waits_for_free_router_cooldown_then_reviews_in_same_worktree(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            store, item = self._create_planned_task(root)
            item = team.prepare_task_worktree(root, store, item)
            worktree = Path(item["worktree"]["path"])
            partial = worktree / "change.py"
            partial.write_text("PARTIAL_IMPLEMENTATION = 42\n", encoding="utf-8")

            item = store.load(item["id"])
            item["isolate"] = True
            item["status"] = "router_paused"
            item["pause_stage"] = "review"
            item["reviewer_mode"] = "router"
            item["error"] = "All approved free routes temporarily unavailable (HTTP 429)"
            item["after_paths"] = team.git_status_paths(worktree)
            item["after_hashes"] = team.hash_dirty_paths(worktree, item["after_paths"])
            store.save(item)
            partial_before = partial.read_bytes()
            source_before = (root / "tracked.py").read_bytes()

            fake_now = [1000.0]
            approved = [
                {"provider": "gemini", "model": "free-review-a"},
                {"provider": "cerebras", "model": "free-review-b"},
            ]
            retry_checks = []
            sleeps = []
            review_calls = []

            def fake_retry_at(provider, model):
                retry_checks.append((provider, model, fake_now[0]))
                return 1020.0 if fake_now[0] < 1020.0 else None

            def fake_sleep(seconds):
                sleeps.append(seconds)
                fake_now[0] += seconds

            def fake_review(workspace, saved_item, paths, mode, *_args, **kwargs):
                review_calls.append((Path(workspace), mode, kwargs.get("lock_root")))
                self.assertEqual(Path(workspace), worktree)
                self.assertEqual(mode, "router")
                self.assertEqual(paths, ["change.py"])
                self.assertEqual(partial.read_bytes(), partial_before)
                self.assertEqual(saved_item["isolate"], True)
                return "APPROVE", "router"

            args = SimpleNamespace(
                root=str(root), id=item["id"], poll_seconds=15,
                max_wait_hours=1, codex_bin="codex", timeout=10,
            )
            with patch("ai_team.router_policy.approved_routes", return_value=approved) as routes_mock, \
                 patch("ai_team.router_cooldowns.route_retry_at", side_effect=fake_retry_at), \
                 patch.object(team.time, "time", side_effect=lambda: fake_now[0]), \
                 patch.object(team, "_watch_sleep", side_effect=fake_sleep), \
                 patch.object(team, "generate_review_for_item", side_effect=fake_review), \
                 patch.object(team, "run_codex", side_effect=AssertionError("no Codex fallback")) as codex, \
                 patch.object(team, "_router_generate_paid", side_effect=AssertionError("no paid fallback")) as paid, \
                 patch.object(team, "generate_plan_for_item", side_effect=AssertionError("review stage only")):
                self.assertEqual(team.watch_task(args), 0)

            routes_mock.assert_called()
            self.assertEqual(sleeps, [22.0])
            self.assertEqual(
                [(provider, model) for provider, model, _now in retry_checks],
                [
                    ("gemini", "free-review-a"),
                    ("cerebras", "free-review-b"),
                    ("gemini", "free-review-a"),
                    ("cerebras", "free-review-b"),
                ],
            )
            self.assertEqual(retry_checks[0][2], 1000.0)
            self.assertEqual(retry_checks[-1][2], 1022.0)
            self.assertEqual(review_calls, [(worktree, "router", root)])
            codex.assert_not_called()
            paid.assert_not_called()

            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "reviewed")
            self.assertEqual(saved["worktree"]["path"], str(worktree))
            self.assertEqual(partial.read_bytes(), partial_before)
            self.assertEqual((root / "tracked.py").read_bytes(), source_before)
            self.assertFalse((root / "change.py").exists())

    def test_watch_does_not_retry_router_without_owner_allowlist(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_CONFIG_HOME": td}):
            delay, reason = team._watch_delay(
                Path(td), {"status": "router_paused", "pause_stage": "plan", "error": "router paused"}, 60, "codex", 10
            )
            self.assertIsNone(delay)
            self.assertIn("policy", reason.lower())

    def test_execution_scope_rejects_missing_or_protected_paths(self):
        with self.assertRaises(RuntimeError):
            team.validate_execution_scope({"plan": "1. Task\n2. Research\n3. Разрешённые к изменению файлы\n- нет\n4. Steps", "baseline_paths": []}, Path("/repo"))
        with self.assertRaises(RuntimeError):
            team.validate_execution_scope({"plan": "1. Task\n2. Research\n3. Разрешённые к изменению файлы\n- `secret_store/a.secret`\n4. Steps", "baseline_paths": []}, Path("/repo"))

    def test_execution_scope_rejects_preexisting_dirty_file(self):
        plan = "1. Task\n2. Research\n3. Разрешённые к изменению файлы\n- `bot/service.py`\n4. Steps"
        with self.assertRaisesRegex(RuntimeError, "уже изменённый"):
            team.validate_execution_scope({"plan": plan, "baseline_paths": ["bot/service.py"]}, Path("/repo"))

    def test_allowed_paths_parse_markdown_headings(self):
        plan = (
            "## 2. Найденная архитектура\n\nТекст.\n\n"
            "## 3. Разрешённые к изменению файлы\n\n"
            "- `calc.py` — изменить\n- `tests/test_calc.py` — новый\n\n"
            "## 4. Этапы реализации\n\n- `other.py` не должен попасть\n"
        )
        self.assertEqual(team.allowed_plan_paths(plan), ["calc.py", "tests/test_calc.py"])
        bold = "**3. Разрешённые к изменению файлы**\n- `a.py`\n**4. Этапы**\n- `b.py`\n"
        self.assertEqual(team.allowed_plan_paths(bold), ["a.py"])

    def test_hash_dirty_paths_skips_secret_store(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "secret_store").mkdir()
            (root / "secret_store" / "x.secret").write_text("do-not-read", encoding="utf-8")
            (root / "safe.py").write_text("print('ok')", encoding="utf-8")
            hashes = team.hash_dirty_paths(root, ["secret_store/x.secret", "safe.py"])
            self.assertEqual(list(hashes), ["safe.py"])

    def test_resume_rejects_owner_edit_to_partial_output_after_quota_pause(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Quota-paused execution", "Continue only unchanged partial work", [], {})
            item["status"] = "quota_paused"
            item["pause_stage"] = "execute"
            item["plan"] = (
                "3. Разрешённые к изменению файлы\n- `partial.py`\n"
                "4. Этапы\n- Implement"
            ).replace("\n", "\n")
            item["allowed_paths"] = ["partial.py"]
            partial = root / "partial.py"
            partial.write_text("AGENT_PARTIAL = 1\n", encoding="utf-8")
            item["after_paths"] = team.git_status_paths(root)
            item["after_hashes"] = team.hash_dirty_paths(root, item["after_paths"])
            store.save(item)

            partial.write_text("OWNER_EDIT = 2\n", encoding="utf-8")
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "изменилось после паузы квоты"):
                    team.resume_task(args)
            self.assertEqual(store.load(item["id"])["status"], "quota_paused")

    def test_resume_rejects_git_head_advance_after_quota_pause(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "tests@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            (root / "README.md").write_text("planning baseline\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "planning baseline"], check=True)
            store = team.TaskStore(root)
            item = store.create("Paused task", "Do not resume from stale base", [])
            item["status"] = "quota_paused"
            item["pause_stage"] = "plan"
            store.save(item)
            (root / "README.md").write_text("owner advanced HEAD\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-qam", "owner advanced HEAD"], check=True)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "Git HEAD изменился"):
                    team.resume_task(args)
            self.assertEqual(store.load(item["id"])["status"], "quota_paused")

    def test_plan_baseline_rejects_git_head_advance(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "tests@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            (root / "README.md").write_text("planning baseline\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "planning baseline"], check=True)
            store = team.TaskStore(root)
            item = store.create("Pinned plan", "Do not use a stale base", [])
            pinned = item["baseline_commit"]
            (root / "README.md").write_text("later commit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-qam", "advance HEAD"], check=True)
            self.assertNotEqual(team.git_head_commit(root), pinned)
            with self.assertRaisesRegex(RuntimeError, "Git HEAD изменился"):
                team.validate_plan_baseline(store.load(item["id"]), root)

    def test_execute_rejects_new_workspace_changes_after_planning(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Stale plan", "Do not overwrite later edits", [], {})
            item["status"] = "planned"
            item["plan"] = (
                "3. Разрешённые к изменению файлы\n- `new_feature.py`\n"
                "4. Этапы\n- Implement"
            ).replace("\n", "\n")
            store.save(item)
            (root / "user_change.py").write_text("OWNER_EDIT = True\n", encoding="utf-8")

            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "изменилось после формирования плана"):
                    team.execute_task(args)
            self.assertEqual(store.load(item["id"])["status"], "planned")

    def test_execute_rejects_modified_preexisting_dirty_file_after_planning(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            user_file = root / "draft.py"
            user_file.write_text("OWNER_EDIT = 1\n", encoding="utf-8")
            baseline = team.git_status_paths(root)
            baseline_hashes = team.hash_dirty_paths(root, baseline)
            store = team.TaskStore(root)
            item = store.create("Stale dirty baseline", "Preserve the owner's draft", baseline, baseline_hashes)
            item["status"] = "planned"
            item["plan"] = (
                "3. Разрешённые к изменению файлы\n- `new_feature.py`\n"
                "4. Этапы\n- Implement"
            ).replace("\n", "\n")
            store.save(item)
            user_file.write_text("OWNER_EDIT = 2\n", encoding="utf-8")

            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "Содержимое пользовательских изменений"):
                    team.execute_task(args)
            self.assertEqual(store.load(item["id"])["status"], "planned")

    def test_execute_and_review_flow_in_isolated_git_repo(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "AGENTS.md").write_text("Do not access secrets. Local-only test.", encoding="utf-8")
            store = team.TaskStore(root)
            baseline_paths = team.git_status_paths(root)
            baseline_hashes = team.hash_dirty_paths(root, baseline_paths)
            item = store.create(
                "Add harmless module", "Create a local module with a constant.",
                baseline_paths, baseline_hashes,
            )
            item["status"] = "planned"
            item["reviewer_mode"] = "codex"  # explicit opt-in to the extra Codex review call
            item["plan"] = (
                "1. Понимание задачи\n2. Архитектура\n"
                "3. Разрешённые к изменению файлы\n- `new_feature.py`\n"
                "4. Этапы\n5. Проверки"
            ).replace("\n", "\n")
            store.save(item)

            fake = Path(td) / "fake-codex"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "args=sys.argv\n"
                "root=pathlib.Path(args[args.index('--cd')+1])\n"
                "prompt=sys.stdin.read()\n"
                "if 'Ты исполнитель главной универсальной AI Team' in prompt:\n"
                " (root/'new_feature.py').write_text('VALUE = 1\\n', encoding='utf-8')\n"
                " print('Implemented and checked the isolated change.')\n"
                "elif 'независимое read-only ревью' in prompt:\n"
                " print('Блокирующих замечаний нет. Вердикт: APPROVE')\n"
                "else:\n"
                " print('Unexpected stage')\n",
                encoding="utf-8",
            )
            fake.chmod(0o700)
            execute_args = SimpleNamespace(root=str(root), id=item["id"], codex_bin=str(fake), timeout=20)
            usage = __import__("ai_team.codex_usage", fromlist=["CodexUsage", "UsageWindow"])
            safe_usage = usage.CodexUsage(True, (usage.UsageWindow("codex", "codex primary", 10.0, None),), True, "", "chatgpt")
            with patch.object(team, "read_codex_usage", return_value=safe_usage):
                self.assertEqual(team.execute_task(execute_args), 0)
            after_execute = store.load(item["id"])
            self.assertEqual(after_execute["status"], "executed")
            self.assertIn("new_feature.py", after_execute["new_or_changed_paths"])
            self.assertEqual((root / "new_feature.py").read_text(encoding="utf-8"), "VALUE = 1\n")

            review_args = SimpleNamespace(root=str(root), id=item["id"], codex_bin=str(fake), timeout=20)
            with patch.object(team, "read_codex_usage", return_value=safe_usage):
                self.assertEqual(team.review_task(review_args), 0)
            final = store.load(item["id"])
            self.assertEqual(final["status"], "reviewed")
            self.assertIn("APPROVE", final["review_report"])

    def test_protected_paths_cover_env_databases_cookies_and_private_logs(self):
        for path in (
            ".env", "config/.env.production", "backup/database.env",
            "data/assistant.db", "state/cache.sqlite3", "state/cache.sqlite-wal",
            "cookies/session.json", "private_logs/router.log", "logs/app.log",
            "secrets/access_token.json",
        ):
            with self.subTest(path=path):
                self.assertTrue(team.is_protected_path(path))
        self.assertFalse(team.is_protected_path("src/service.py"))

    def test_router_auto_requires_explicit_allowlist(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_CONFIG_HOME": td}):
            with self.assertRaises(team.RouterPausedError):
                team.use_router_mode("auto", "planner")
            with self.assertRaises(team.RouterPausedError):
                team.use_router_mode("router", "planner")
            self.assertFalse(team.use_router_mode("codex", "planner"))

    def test_auto_planner_does_not_fallback_to_codex_without_free_allowlist(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_CONFIG_HOME": td}):
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not be called automatically")):
                with self.assertRaises(team.RouterPausedError):
                    team.generate_plan_for_item(Path(td), {"request": "Analyze", "baseline_paths": []}, "auto", "codex", 10)

    def test_router_policy_exact_allowlist_filter(self):
        from ai_team.router_policy import restrict_router_config, RouterPolicyError
        config = {"roles": {"planner": [
            {"provider": "gemini", "model": "model-free"},
            {"provider": "openrouter", "model": "paid-model"},
        ]}, "limits": {"max_output_tokens": 1200}}
        safe = restrict_router_config(config, "planner", [{"provider": "gemini", "model": "model-free"}])
        self.assertEqual(safe["roles"]["planner"], [{"provider": "gemini", "model": "model-free"}])
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(config, "planner", [{"provider": "gemini", "model": "not-configured"}])

    def test_repository_outline_skips_protected_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "safe.py").write_text("def visible():\n    pass\n", encoding="utf-8")
            (root / ".env").write_text("TOP_SECRET=never-read", encoding="utf-8")
            (root / "private_logs").mkdir()
            (root / "private_logs" / "debug.log").write_text("private", encoding="utf-8")
            (root / "assistant.db").write_bytes(b"not-a-db")
            outline = team.build_repository_outline(root)
            self.assertIn("safe.py", outline)
            self.assertIn("visible@1", outline)
            self.assertNotIn(".env", outline)
            self.assertNotIn("debug.log", outline)
            self.assertNotIn("assistant.db", outline)
            self.assertNotIn("TOP_SECRET", outline)

    def test_router_review_evidence_only_reads_new_allowed_safe_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "review.py").write_text("VALUE = 2\n", encoding="utf-8")
            (root / "secret.env").write_text("API_KEY=sk-12345678901234567890", encoding="utf-8")
            item = {"baseline_paths": ["old.py"], "new_or_changed_paths": ["review.py", "secret.env"]}
            evidence = team.collect_router_review_evidence(root, item)
            self.assertIn("VALUE = 2", evidence)
            self.assertNotIn("secret.env", evidence)


    def test_router_generate_cools_down_429_route_and_uses_next_allowlisted_route(self):
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            policy = {
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "flash-a"},
                    {"provider": "cerebras", "model": "flash-b"},
                ]},
            }
            (policy_dir / "ai-team-policy.json").write_text(json.dumps(policy), encoding="utf-8")
            cfg = {
                "roles": {"planner": [
                    {"provider": "gemini", "model": "flash-a"},
                    {"provider": "cerebras", "model": "flash-b"},
                    {"provider": "openrouter", "model": "unapproved"},
                ]},
                "limits": {"max_output_tokens": 1200, "timeout_seconds": 60},
            }
            class FakeRouter:
                def __init__(self, config):
                    self.config = config
                def generate(self, role, prompt, system=None, max_output_tokens=None):
                    route = self.config["roles"][role][0]
                    if route["model"] == "flash-a":
                        raise RuntimeError("Gemini HTTP 429: rate limit")
                    return SimpleNamespace(
                        text="1. Понимание задачи", provider=route["provider"],
                        model=route["model"], attempts=1, total_tokens=18,
                    )
            fake_router_module = types.ModuleType("llm_router")
            fake_router_module.ModelRouter = FakeRouter
            fake_router_module.load_config = lambda: cfg
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config_home), "XDG_STATE_HOME": str(state_home)}), \
                 patch.dict(sys.modules, {"llm_router": fake_router_module}):
                text, identity = team._router_generate(Path(td), "planner", "Plan this", "System", 100)
                self.assertEqual(text, "1. Понимание задачи")
                self.assertIn("cerebras/flash-b", identity)
                from ai_team.router_cooldowns import route_retry_at
                self.assertIsNotNone(route_retry_at("gemini", "flash-a"))

    def test_doctor_checks_ai_team_installation_separately_from_target_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "target"
            target.mkdir()
            subprocess.run(["git", "init", "-q", str(target)], check=True)
            args = SimpleNamespace(root=str(target), codex_bin=sys.executable)
            with patch("sys.stdout", new_callable=__import__("io").StringIO) as output:
                result = team.doctor(args)
            self.assertEqual(result, 0, output.getvalue())
            self.assertIn("Каталог AI TEAM", output.getvalue())
            self.assertIn("Целевой Git-проект", output.getvalue())
            self.assertNotIn("[MISSING]", output.getvalue())

    def test_router_resolution_is_pinned_to_ai_team_install_root(self):
        self.assertEqual(team._SCRIPT_ROOT, MODULE.parents[2])
        self.assertEqual(sys.path[0], str(team._SCRIPT_ROOT))

    def test_lock_contention_has_distinct_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "lock"
            first = team.FileLock(path, "busy")
            first.__enter__()
            try:
                with self.assertRaises(team.LockBusyError):
                    with team.FileLock(path, "busy"):
                        pass
            finally:
                first.__exit__(None, None, None)

    def test_lock_refuses_symlink_without_opening_target(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "target"
            target.write_text("unchanged", encoding="utf-8")
            link = root / "lock"
            link.symlink_to(target)

            with self.assertRaises(RuntimeError):
                with team.FileLock(link, "busy"):
                    pass

            self.assertEqual(target.read_text(encoding="utf-8"), "unchanged")


    def test_paid_router_uses_one_tooken_model_and_separate_daily_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config_home = root / "config"
            state_home = root / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {},
                "router_paid_routes": {
                    "planner": [{"provider": "tookenclub", "model": "gpt-5.5"}],
                },
            }), encoding="utf-8")

            captured = {}
            class FakeLedger:
                def __init__(self, path):
                    captured["ledger_path"] = Path(path)

            class FakeRouter:
                def __init__(self, config, ledger):
                    captured["config"] = config
                    captured["ledger"] = ledger

                def generate(self, role, prompt, system="", max_output_tokens=None):
                    captured["call"] = (role, prompt, system, max_output_tokens)
                    return SimpleNamespace(
                        text="1. Понимание задачи",
                        provider="tookenclub",
                        model="gpt-5.5",
                        attempts=1,
                        total_tokens=100,
                    )

            fake_module = types.ModuleType("llm_router")
            fake_module.BudgetLedger = FakeLedger
            fake_module.ModelRouter = FakeRouter
            fake_module.load_config = lambda: {
                "roles": {},
                "limits": {"max_output_tokens": 1200, "timeout_seconds": 90,
                           "retry_attempts": 1, "max_fallbacks": 3,
                           "daily_request_limit": 0, "daily_token_limit": 0},
            }
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config_home),
                "XDG_STATE_HOME": str(state_home),
            }), patch.dict(sys.modules, {"llm_router": fake_module}), \
                 patch("ai_team.router_budget.reserve_router_budget", return_value={"ticket": 1}) as reserve, \
                 patch("ai_team.router_budget.settle_router_budget") as settle:
                text, identity = team._router_generate_paid(
                    root, "planner", "Plan this", "System", 100
                )

            self.assertEqual(text, "1. Понимание задачи")
            self.assertIn("платный маршрут", identity)
            self.assertEqual(captured["ledger_path"], state_home / "ai-team" / "router-paid-usage.json")
            self.assertEqual(
                captured["config"]["roles"]["planner"],
                [{"provider": "tookenclub", "model": "gpt-5.5"}],
            )
            self.assertEqual(captured["config"]["limits"]["retry_attempts"], 0)
            self.assertEqual(captured["config"]["limits"]["max_fallbacks"], 0)
            self.assertEqual(captured["config"]["limits"]["daily_request_limit"], 2)
            self.assertEqual(captured["config"]["limits"]["daily_token_limit"], 8000)
            self.assertEqual(captured["call"], ("planner", "Plan this", "System", 100))
            reserve.assert_called_once_with(15, 100, 1)
            settle.assert_called_once()

    def test_paid_router_rejects_oversized_prompt_before_provider_call(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": td,
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            with self.assertRaisesRegex(team.RouterPausedError, "слишком велик"):
                team._router_generate_paid(
                    Path(td), "planner", "x" * 16000, "system", 768
                )

    def test_paid_router_modes_are_explicit_cli_choices(self):
        plan_args = team.build_parser().parse_args([
            "plan", "--title", "Paid plan", "--task-file", "TASK.md",
            "--planner", "paid-router", "--reviewer", "paid-router",
        ])
        self.assertEqual(plan_args.planner, "paid-router")
        self.assertEqual(plan_args.reviewer, "paid-router")
        review_args = team.build_parser().parse_args([
            "review", "0123456789", "--reviewer", "paid-router",
        ])
        self.assertEqual(review_args.reviewer, "paid-router")

    def test_watch_never_automatically_retries_paid_router_stage(self):
        with tempfile.TemporaryDirectory() as td:
            delay, reason = team._watch_delay(
                Path(td),
                {
                    "status": "interrupted",
                    "interrupted_stage": "plan",
                    "planner_mode": "paid-router",
                },
                60, "codex", 10,
            )
            self.assertIsNone(delay)
            self.assertIn("не повторяет платные запросы автоматически", reason)


    def test_list_tasks_warns_when_task_records_are_corrupt(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            bad = store.directory / ("a" * 10 + ".json")
            bad.write_text("{broken", encoding="utf-8")
            bad.chmod(0o600)
            args = SimpleNamespace(root=str(root))
            with patch.object(team, "project_root", return_value=root), \
                 patch.object(team, "TaskStore", return_value=store), \
                 patch("sys.stdout", new_callable=__import__("io").StringIO) as output:
                self.assertEqual(team.list_tasks(args), 0)
            self.assertIn("Задач пока нет", output.getvalue())
            self.assertIn("некорректные записи", output.getvalue().lower())
            self.assertIn(bad.name, output.getvalue())

    def test_performance_cli_command_is_available_without_external_calls(self):
        parsed = team.build_parser().parse_args(["performance"])
        self.assertEqual(parsed.command, "performance")
        self.assertTrue(callable(parsed.func))

    def test_watch_all_candidates_only_include_auto_pipeline_tasks_and_sort_oldest_first(self):
        items = [
            {"id": "bbbbbbbbbb", "status": "planned", "auto_pipeline": True, "created_at": "2026-12-18T02:00:00Z"},
            {"id": "aaaaaaaaaa", "status": "interrupted", "auto_pipeline": True, "created_at": "2026-12-18T01:00:00Z"},
            {"id": "cccccccccc", "status": "planned", "auto_pipeline": False, "created_at": "2026-12-18T00:00:00Z"},
            {"id": "dddddddddd", "status": "reviewed", "auto_pipeline": True, "created_at": "2026-12-18T00:30:00Z"},
            {"id": "eeeeeeeeee", "status": "execution_failed", "auto_pipeline": True, "created_at": "2026-12-18T00:15:00Z"},
            {"id": "9999999999", "status": "reviewed", "auto_pipeline": True, "auto_pipeline_complete": True, "created_at": "2026-12-18T00:10:00Z"},
        ]
        selected = team.watch_all_candidates(items)
        self.assertEqual([item["id"] for item in selected], ["dddddddddd", "aaaaaaaaaa", "bbbbbbbbbb"])
 
    def test_watch_all_cli_is_available(self):
        parsed = team.build_parser().parse_args(["watch-all"])
        self.assertEqual(parsed.command, "watch-all")
        self.assertTrue(callable(parsed.func))


if __name__ == "__main__":
    unittest.main()
