import importlib.util
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import threading
import json
import os
import sys
import types
import subprocess
import tempfile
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

    def test_recover_marks_created_task_as_interrupted_plan(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            store = team.TaskStore(root)
            item = store.create("Crash before planning", "Analyze the project", [])
            self.assertEqual(item["status"], "created")
            args = SimpleNamespace(root=str(root))
            self.assertEqual(team.recover_tasks(args), 0)
            recovered = store.load(item["id"])
            self.assertEqual(recovered["status"], "interrupted")
            self.assertEqual(recovered["interrupted_stage"], "plan")
            self.assertEqual(recovered["recovery_paths"], [])
            self.assertEqual(recovered["recovery_hashes"], {})

    def test_run_does_not_mark_a_live_task_interrupted_when_task_lock_is_busy(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            args = SimpleNamespace(
                root=str(root), request="Analyze a task", title=None,
                planner="router", reviewer="router", isolate=True,
                codex_bin="codex", timeout=10,
            )

            def simulate_dispatcher_claim(project, task_id):
                store = team.TaskStore(project)
                item = store.load(task_id)
                item["status"] = "planning"
                item["active_stage"] = "plan"
                store.save(item)
                raise team.LockBusyError("dispatcher owns task lock")

            with patch.object(team, "task_lock", side_effect=simulate_dispatcher_claim):
                with patch.object(team, "generate_plan_for_item", side_effect=AssertionError("must not plan without task lock")):
                    self.assertEqual(team.run_full_task(args), 0)

            records = team.TaskStore(root).list()
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["status"], "planning")
            self.assertEqual(records[0]["active_stage"], "plan")

    def test_run_resumes_dispatcher_recovered_task_without_generating_duplicate_plan(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            args = SimpleNamespace(
                root=str(root), request="Analyze a task", title=None,
                planner="router", reviewer="router", isolate=True,
                codex_bin="codex", timeout=10,
            )

            @__import__("contextlib").contextmanager
            def dispatcher_won_lock(project, task_id):
                store = team.TaskStore(project)
                item = store.load(task_id)
                item["status"] = "interrupted"
                item["interrupted_stage"] = "plan"
                item["recovery_paths"] = []
                item["recovery_hashes"] = {}
                store.save(item)
                yield

            def fake_resume(resume_args):
                store = team.TaskStore(root)
                item = store.load(resume_args.id)
                item["status"] = "planned"
                item["plan"] = (
                    "1. Understanding\\n2. Design\\n"
                    "3. Разрешённые к изменению файлы\\n- feature.py\\n"
                    "4. Steps\\n"
                )
                store.save(item)
                return 0

            with patch.object(team, "task_lock", side_effect=dispatcher_won_lock):
                with patch.object(team, "generate_plan_for_item", side_effect=AssertionError("duplicate plan generation")):
                    with patch.object(team, "resume_task", side_effect=fake_resume) as resume:
                        with patch.object(team, "continue_auto_pipeline", return_value=0) as pipeline:
                            self.assertEqual(team.run_full_task(args), 0)

            saved = team.TaskStore(root).list()[0]
            self.assertEqual(saved["status"], "planned")
            self.assertIn("feature.py", saved["plan"])
            resume.assert_called_once()
            pipeline.assert_called_once()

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

    def test_watch_parks_baseline_refusal_for_owner_check(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Baseline drift", "Continue safe work", [])
            item["auto_pipeline"] = True
            item["status"] = "planned"
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], poll_seconds=15,
                                   max_wait_hours=1, codex_bin="unused", timeout=10)
            refusal = RuntimeError("Рабочее дерево изменилось после формирования плана. "
                                  "Пересоздай план после проверки новых пользовательских изменений.")
            with patch.object(team, "continue_auto_pipeline", side_effect=refusal):
                self.assertEqual(team.watch_task(args), 2)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "changes_required")
            self.assertIn("ручная проверка", saved["error"])
            self.assertIn("Рабочее дерево изменилось", saved["error"])

    def test_watch_keeps_task_planned_on_transient_failure(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Transient failure", "Continue safe work", [])
            item["auto_pipeline"] = True
            item["status"] = "planned"
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], poll_seconds=15,
                                   max_wait_hours=1, codex_bin="unused", timeout=10)
            with patch.object(team, "continue_auto_pipeline",
                              side_effect=RuntimeError("temporary network outage")):
                self.assertEqual(team.watch_task(args), 2)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "planned")
            self.assertNotIn("changes_required", str(saved.get("status")))

    def test_watch_parks_real_baseline_drift_for_owner_check(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "app.py").write_text("print('hello')\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.email=t@example.com",
                            "-c", "user.name=t", "commit", "-qm", "baseline"], check=True)
            store = team.TaskStore(root)
            item = store.create("Baseline drift", "Continue safe work", [])
            item["auto_pipeline"] = True
            item["status"] = "planned"
            item["plan"] = ("1. Steps\n2. Разрешённые к изменению файлы\n- app.py\n3. Done\n")
            store.save(item)
            # Another task changed the shared root after this plan was created.
            (root / "app.py").write_text("print('changed by another task')\n", encoding="utf-8")
            args = SimpleNamespace(root=str(root), id=item["id"], poll_seconds=15,
                                   max_wait_hours=1, codex_bin="unused", timeout=10)
            self.assertEqual(team.watch_task(args), 2)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "changes_required")
            self.assertIn("ручная проверка", saved["error"])

    def test_watch_does_not_retry_router_without_owner_allowlist(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_CONFIG_HOME": td}):
            delay, reason = team._watch_delay(
                Path(td), {"status": "router_paused", "pause_stage": "plan", "error": "router paused"}, 60, "codex", 10
            )
            self.assertIsNone(delay)
            self.assertIn("policy", reason.lower())

    def test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears(self):
        route = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
        for stage, role in (("plan", "planner"), ("execute", "coder"), ("review", "reviewer")):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as td, patch.dict(
                os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
            ):
                root = Path(td) / "repo"
                root.mkdir()
                subprocess.run(["git", "init", "-q", str(root)], check=True)
                store = team.TaskStore(root)
                item = store.create("Router pause", "Wait for free route", [])
                item.update(status="router_paused", pause_stage=stage, error="HTTP 429")
                store.save(item)
                args = SimpleNamespace(root=str(root), id=item["id"], poll_seconds=15,
                                       max_wait_hours=1, codex_bin="unused", timeout=10)
                with patch("ai_team.router_policy.approved_routes", return_value=[]) as routes, \
                     patch("ai_team.router_cooldowns.route_retry_at") as cooldown, \
                     patch.object(team, "resume_task") as resume, \
                     patch.object(team, "_sleep") as sleep:
                    self.assertEqual(team.watch_task(args), 2)
                    routes.assert_called_once_with(role)
                    cooldown.assert_not_called()
                    resume.assert_not_called()
                    sleep.assert_not_called()
                self.assertEqual(store.load(item["id"])["status"], "router_paused")

                def finish(_args):
                    saved = store.load(item["id"])
                    saved["status"] = "reviewed"
                    store.save(saved)
                    return 0

                with patch("ai_team.router_policy.approved_routes", return_value=[route]) as routes, \
                     patch("ai_team.router_cooldowns.route_retry_at", return_value=None), \
                     patch.object(team, "resume_task", side_effect=finish) as resume:
                    self.assertEqual(team.watch_task(args), 0)
                    routes.assert_called_once_with(role)
                    resume.assert_called_once()

    def test_watch_empty_routes_report_required_free_route(self):
        for stage, role in (("plan", "planner"), ("execute", "coder"), ("review", "reviewer")):
            with self.subTest(role=role), patch("ai_team.router_policy.approved_routes", return_value=[]) as routes:
                delay, reason = team._watch_delay(
                    Path("."), {"status": "router_paused", "pause_stage": stage, "error": "HTTP 429"},
                    30, "unused", 5,
                )
                routes.assert_called_once_with(role)
                self.assertIsNone(delay)
                self.assertIn("бесплатный маршрут", reason)
                self.assertIn("паузе", reason)

    def test_watch_waits_for_cooldown_before_resuming(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Router pause", "Wait for cooldown", [])
            item.update(status="router_paused", pause_stage="execute", error="HTTP 429")
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], poll_seconds=15,
                                   max_wait_hours=1, codex_bin="unused", timeout=10)
            route = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}

            def finish(_args):
                saved = store.load(item["id"])
                saved["status"] = "reviewed"
                store.save(saved)
                return 0

            with patch("ai_team.router_policy.approved_routes", return_value=[route]), \
                 patch("ai_team.router_cooldowns.route_retry_at", side_effect=[1060, None]), \
                 patch.object(team.time, "time", return_value=1000), \
                 patch.object(team, "_sleep") as sleep, \
                 patch.object(team, "resume_task", side_effect=finish) as resume:
                self.assertEqual(team.watch_task(args), 0)
                sleep.assert_called_once_with(62.0)
                resume.assert_called_once()
                self.assertEqual(store.load(item["id"])["status"], "reviewed")

    def test_watch_recovered_auth_still_requires_free_route(self):
        item = {"status": "router_paused", "pause_stage": "execute", "error": "HTTP 401"}
        with patch("ai_team.config_health.auth_error_recovered", return_value=True) as auth, \
             patch("ai_team.router_policy.approved_routes", return_value=[]):
            delay, reason = team._watch_delay(Path("."), item, 30, "unused", 5)
        auth.assert_called_once_with("coder")
        self.assertIsNone(delay)
        self.assertIn("бесплатный маршрут", reason)

    def test_watch_blocks_unprefixed_billing_and_uncertain_results(self):
        for error in ("billing_required", "uncertain_result"):
            with self.subTest(error=error), \
                 patch("ai_team.config_health.auth_error_recovered", return_value=True) as auth, \
                 patch("ai_team.router_policy.approved_routes") as routes:
                delay, reason = team._watch_delay(
                    Path("."), {"status": "router_paused", "pause_stage": "execute", "error": error},
                    30, "unused", 5,
                )
                self.assertIsNone(delay)
                self.assertIn("вмешательства", reason)
                auth.assert_not_called()
                routes.assert_not_called()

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
                "3. Разрешённые к изменению файлы\\n- `partial.py`\\n"
                "4. Этапы\\n- Implement"
            ).replace("\\n", "\n")
            item["allowed_paths"] = ["partial.py"]
            partial = root / "partial.py"
            partial.write_text("AGENT_PARTIAL = 1\\n", encoding="utf-8")
            item["after_paths"] = team.git_status_paths(root)
            item["after_hashes"] = team.hash_dirty_paths(root, item["after_paths"])
            store.save(item)

            partial.write_text("OWNER_EDIT = 2\\n", encoding="utf-8")
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not run")):
                with self.assertRaisesRegex(RuntimeError, "изменилось после паузы квоты"):
                    team.resume_task(args)
            self.assertEqual(store.load(item["id"])["status"], "quota_paused")

    def test_router_paused_execution_rejects_missing_or_changed_snapshot(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Router pause", "Resume safely", [], {})
            item.update(status="router_paused", pause_stage="execute")
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("must not run")):
                with self.assertRaisesRegex(RuntimeError, "snapshot"):
                    team.resume_task(args)
                partial = root / "partial.py"
                partial.write_text("partial", encoding="utf-8")
                item["after_paths"] = team.git_status_paths(root)
                item["after_hashes"] = team.hash_dirty_paths(root, item["after_paths"])
                store.save(item)
                partial.write_text("owner edit", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "изменилось после паузы Router"):
                    team.resume_task(args)
            self.assertEqual(store.load(item["id"])["status"], "router_paused")

    def test_repeated_execute_pause_snapshots_partial_work_and_resumes(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Router pause", "Resume safely", [], {})
            item.update(status="router_paused", pause_stage="execute", allowed_paths=["partial.py"],
                        plan="3. Разрешённые к изменению файлы\n- `partial.py`\n4. Этапы\n- Implement")
            partial = root / "partial.py"
            partial.write_text("first", encoding="utf-8")
            item["after_paths"] = team.git_status_paths(root)
            item["after_hashes"] = team.hash_dirty_paths(root, item["after_paths"])
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)

            def pause_again(*args, **kwargs):
                partial.write_text("second", encoding="utf-8")
                raise team.RouterPausedError("temporary")

            with patch.object(team, "run_codex", side_effect=pause_again):
                with self.assertRaises(team.RouterPausedError):
                    team.resume_task(args)
            paused = store.load(item["id"])
            self.assertEqual(paused["status"], "router_paused")
            self.assertEqual(paused["after_hashes"], team.hash_dirty_paths(root, paused["after_paths"]))
            with patch.object(team, "run_codex", return_value="done"):
                self.assertEqual(team.resume_task(args), 0)
            self.assertEqual(store.load(item["id"])["status"], "executed")

    def test_executor_signal_crash_mid_execute_keeps_partial_work_and_retry_completes(self):
        # Regression: the executor is SIGKILLed after it already wrote part of the
        # work (not a quota/router pause, not a timeout). The task must be
        # execution_failed with the partial files preserved and a snapshot that
        # still matches the tree, so an explicit retry can complete it once and
        # never duplicate the work.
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
            item = store.create("Crash mid execute", "Add multiply", [], {})
            item["status"] = "planned"
            item["allowed_paths"] = ["app.py"]
            item["plan"] = "3. Разрешённые к изменению файлы\n- `app.py`\n4. Этапы\n- Implement"
            store.save(item)
            partial = root / "app.py"

            def killed(*args, **kwargs):
                # The executor writes part of the work and then dies from a signal
                # (code -9), which run_codex reports as RuntimeError — exactly the
                # production path for an external SIGKILL/OOM during execution.
                partial.write_text("def multiply(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8")
                raise RuntimeError("Codex завершился с кодом -9; подробности оставлены в локальном терминале.")

            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
            with patch.object(team, "run_codex", side_effect=killed):
                with self.assertRaises(RuntimeError):
                    team.execute_task(args)
            failed = store.load(item["id"])
            self.assertEqual(failed["status"], "execution_failed")
            self.assertEqual(failed.get("pause_stage"), "")
            self.assertEqual(partial.read_text(encoding="utf-8"),
                             "def multiply(a: int, b: int) -> int:\n    return a * b\n")
            # The crash snapshot must match the tree on disk, otherwise a retry
            # would refuse to run (or would run against a stale base).
            self.assertEqual(failed["after_paths"], team.git_status_paths(root))
            self.assertEqual(failed["after_hashes"], team.hash_dirty_paths(root, failed["after_paths"]))

            def complete(*args, **kwargs):
                return "implementation complete"

            with patch.object(team, "run_codex", side_effect=complete):
                self.assertEqual(team.retry_task(args), 0)
            final = store.load(item["id"])
            self.assertEqual(final["status"], "executed")
            self.assertEqual(partial.read_text(encoding="utf-8").count("def multiply"), 1)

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
                "3. Разрешённые к изменению файлы\\n- `new_feature.py`\\n"
                "4. Этапы\\n- Implement"
            ).replace("\\n", "\n")
            store.save(item)
            (root / "user_change.py").write_text("OWNER_EDIT = True\\n", encoding="utf-8")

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
            user_file.write_text("OWNER_EDIT = 1\\n", encoding="utf-8")
            baseline = team.git_status_paths(root)
            baseline_hashes = team.hash_dirty_paths(root, baseline)
            store = team.TaskStore(root)
            item = store.create("Stale dirty baseline", "Preserve the owner's draft", baseline, baseline_hashes)
            item["status"] = "planned"
            item["plan"] = (
                "3. Разрешённые к изменению файлы\\n- `new_feature.py`\\n"
                "4. Этапы\\n- Implement"
            ).replace("\\n", "\n")
            store.save(item)
            user_file.write_text("OWNER_EDIT = 2\\n", encoding="utf-8")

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
                "1. Понимание задачи\\n2. Архитектура\\n"
                "3. Разрешённые к изменению файлы\\n- `new_feature.py`\\n"
                "4. Этапы\\n5. Проверки"
            ).replace("\\n", "\n")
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

    def test_router_auto_requires_explicit_allowlist_and_persists_failure(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_CONFIG_HOME": str(Path(td) / "config"),
                         "XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "project"
            root.mkdir()
            with self.assertRaises(team.RouterPausedError):
                team.use_router_mode("auto", "planner", task_id="0123456789", root=root)
            from ai_team.runtime_monitor import EventStore
            journal = EventStore(team.TaskStore(root).directory / "runtime")
            events = journal.tail(10)
            self.assertTrue(any(
                event["type"] == "router.failed"
                and event["task_id"] == "0123456789"
                for event in events
            ))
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
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "some-paid-model"},
        ]}, "limits": {"max_output_tokens": 1200}}
        safe = restrict_router_config(config, "planner", [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "openrouter/free"},
        ])
        self.assertEqual(safe["roles"]["planner"], [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
        ])
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(config, "planner", [
                {"provider": "gemini", "model": "gemini-3.1-pro"}
            ])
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
        from ai_team.router_errors import RouterRateLimitError
        with tempfile.TemporaryDirectory() as td:
            config_home = Path(td) / "config"
            state_home = Path(td) / "state"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "openrouter", "model": "openrouter/free"},
                ]},
            }), encoding="utf-8")
            cfg = {"roles": {"planner": [
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                {"provider": "openrouter", "model": "openrouter/free"},
                {"provider": "openrouter", "model": "unapproved-model"},
            ]}, "limits": {"max_output_tokens": 1200, "timeout_seconds": 60}}
            class FakeRouter:
                def __init__(self, config): self.config = config
                def generate(self, role, prompt, system=None, max_output_tokens=None,
                             *, allow_paid=False, messages=None, tools=None):
                    route = self.config["roles"][role][0]
                    if route["provider"] == "gemini":
                        raise RouterRateLimitError(provider="gemini", retry_after=35.0, status=429)
                    return SimpleNamespace(text="plan", provider=route["provider"],
                        model=route["model"], attempts=1, total_tokens=18)
            fake = types.ModuleType("llm_router")
            fake.ModelRouter = FakeRouter
            fake.load_config = lambda: cfg
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config_home), "XDG_STATE_HOME": str(state_home)}), \
                 patch.dict(sys.modules, {"llm_router": fake}):
                text, identity = team._router_generate(Path(td), "planner", "Plan this", "System", 100)
                self.assertEqual(text, "plan")
                self.assertEqual(identity.split(";")[0], "openrouter/openrouter/free")
                from ai_team.router_cooldowns import route_retry_at
                self.assertIsNotNone(route_retry_at("gemini", "gemini-3.5-flash-lite"))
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

    def test_watch_all_candidates_only_include_auto_pipeline_tasks_and_sort_oldest_first(self):
        items = [
            {"id": "bbbbbbbbbb", "status": "planned", "auto_pipeline": True, "created_at": "2026-12-18T02:00:00Z"},
            {"id": "aaaaaaaaaa", "status": "interrupted", "auto_pipeline": True, "created_at": "2026-12-18T01:00:00Z"},
            {"id": "cccccccccc", "status": "planned", "auto_pipeline": False, "created_at": "2026-12-18T00:00:00Z"},
            {"id": "dddddddddd", "status": "reviewed", "auto_pipeline": True, "created_at": "2026-12-18T00:30:00Z"},
            {"id": "eeeeeeeeee", "status": "execution_failed", "auto_pipeline": True, "created_at": "2026-12-18T00:15:00Z"},
            {"id": "ffffffff01", "status": "created", "auto_pipeline": True, "isolate": True, "created_at": "2026-12-18T00:20:00Z"},
            {"id": "9999999999", "status": "reviewed", "auto_pipeline": True, "auto_pipeline_complete": True, "created_at": "2026-12-18T00:10:00Z"},
        ]
        selected = team.watch_all_candidates(items)
        self.assertEqual(
            [item["id"] for item in selected],
            ["ffffffff01", "dddddddddd", "aaaaaaaaaa", "bbbbbbbbbb"],
        )
 
    def test_watch_all_recovers_created_task_before_plan_generation(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)

            store = team.TaskStore(root)
            item = store.create(
                "Crash before plan",
                "Analyze and implement a small change",
                [],
                auto_pipeline=True,
                planner_mode="router",
                reviewer_mode="router",
                isolate=True,
            )
            self.assertEqual(item["status"], "created")
            args = SimpleNamespace(poll_seconds=15, codex_bin="codex", timeout=10)

            with patch.object(team, "_watch_delay", return_value=(0.0, "retry allowed")):
                with patch.object(team, "resume_task", return_value=0) as resume:
                    outcome, detail = team._dispatch_watch_all_candidate(root, store, item["id"], args)

            self.assertEqual(outcome, "processed")
            self.assertEqual(detail, "")
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "interrupted")
            self.assertEqual(saved["interrupted_stage"], "plan")
            self.assertIn("до сохранения плана", saved["error"])
            resume.assert_called_once()
            self.assertEqual(resume.call_args.args[0].id, item["id"])

    def test_parallel_dispatcher_runs_independent_isolated_tasks_concurrently(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)

            store = team.TaskStore(root)
            items = []
            for index in range(2):
                item = store.create(
                    f"Parallel task {index}",
                    f"Implement independent change {index}",
                    [],
                    auto_pipeline=True,
                    planner_mode="router",
                    reviewer_mode="router",
                    isolate=True,
                )
                item["status"] = "planned"
                item["plan"] = (
                    "1. Understanding\n2. Design\n"
                    "3. Разрешённые к изменению файлы\n"
                    f"- feature_{index}.py\n"
                    "4. Steps\n"
                )
                store.save(item)
                item = team.prepare_task_worktree(root, store, item)
                items.append(item)

            barrier = threading.Barrier(2)
            args = SimpleNamespace(poll_seconds=15, codex_bin="codex", timeout=10)

            def concurrent_pipeline(_root, _task_id, _codex_bin, _timeout):
                barrier.wait(timeout=5)
                return 0

            with patch.object(team, "continue_auto_pipeline", side_effect=concurrent_pipeline):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [
                        pool.submit(team._dispatch_watch_all_candidate, root, store, item["id"], args)
                        for item in items
                    ]
                    outcomes = [future.result(timeout=8) for future in futures]

            self.assertEqual([outcome for outcome, _detail in outcomes], ["processed", "processed"])
            paths = [Path(store.load(item["id"])["worktree"]["path"]) for item in items]
            self.assertNotEqual(paths[0], paths[1])
            self.assertTrue(all(path.is_dir() for path in paths))
            self.assertEqual(team.git_status_paths(root), [])

    def test_watch_all_cli_is_available(self):
        parsed = team.build_parser().parse_args(["watch-all"])
        self.assertEqual(parsed.command, "watch-all")
        self.assertTrue(callable(parsed.func))



    def test_watch_all_persists_heartbeat_and_shutdown_events(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
            args = SimpleNamespace(
                root=str(root), poll_seconds=15, max_wait_hours=0,
                workers=2, codex_bin="codex", timeout=10,
            )
            with patch.object(team, "_sleep", side_effect=KeyboardInterrupt):
                result = team.watch_all_task(args)
            self.assertEqual(130, result)
            store = team.TaskStore(root)
            monitor = team.RuntimeMonitor(store.directory)
            runtime = monitor.read_runtime()
            self.assertEqual("stopped", runtime["state"])
            self.assertIsNotNone(runtime.get("heartbeat_at"))
            kinds = [event["type"] for event in monitor.events.tail(20)]
            self.assertIn("agent.started", kinds)
            self.assertIn("worker.heartbeat", kinds)
            self.assertIn("agent.stopped", kinds)

    def test_watch_all_refuses_second_live_dispatcher(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
            store = team.TaskStore(root)
            args = SimpleNamespace(
                root=str(root), poll_seconds=15, max_wait_hours=0,
                workers=2, codex_bin="codex", timeout=10,
            )
            lease = team.InstanceLease(store.directory / "watch-all.instance.lock")
            with lease:
                self.assertEqual(2, team.watch_all_task(args))



    def test_read_only_plan_uses_explicit_empty_file_sentinel(self):
        plan = (
            "1. Понимание задачи\n"
            "2. Найденная архитектура\n"
            "3. Разрешённые к изменению файлы\n"
            f"- {team.READ_ONLY_FILES_SENTINEL}\n"
            "4. Этапы реализации\n"
        )
        self.assertEqual(team.allowed_plan_paths(plan), [])
        self.assertEqual(team.validate_execution_scope({"plan": plan, "baseline_paths": []}, Path("/repo")), [])

        mixed = plan.replace(
            f"- {team.READ_ONLY_FILES_SENTINEL}\n",
            f"- {team.READ_ONLY_FILES_SENTINEL}\n- `src/change.py`\n",
        )
        with self.assertRaisesRegex(RuntimeError, "нельзя смешивать"):
            team.allowed_plan_paths(mixed)

    def test_read_only_plan_is_never_executed_by_codex(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)

            store = team.TaskStore(root)
            item = store.create("Read-only task", "Inspect architecture without changes", [], baseline_hashes={})
            item["status"] = "planned"
            item["plan"] = (
                "1. Понимание задачи\n"
                "2. Найденная архитектура\n"
                "3. Разрешённые к изменению файлы\n"
                f"- {team.READ_ONLY_FILES_SENTINEL}\n"
                "4. Этапы реализации\n"
            )
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10)
            with patch.object(team, "run_codex", side_effect=AssertionError("Codex must not execute a read-only plan")):
                with self.assertRaisesRegex(RuntimeError, "read-only"):
                    team.execute_task(args)
            self.assertEqual(store.load(item["id"])["status"], "planned")

    def test_auto_pipeline_completes_read_only_plan_without_execute_or_review(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            item = store.create("Read-only pipeline", "Analyze only", [])
            item["status"] = "planned"
            item["auto_pipeline"] = True
            item["plan"] = (
                "1. Понимание задачи\n"
                "2. Найденная архитектура\n"
                "3. Разрешённые к изменению файлы\n"
                f"- {team.READ_ONLY_FILES_SENTINEL}\n"
                "4. Этапы реализации\n"
            )
            store.save(item)
            with patch.object(team, "execute_task", side_effect=AssertionError("execute must not run")), \
                 patch.object(team, "review_task", side_effect=AssertionError("review must not run")):
                self.assertEqual(team.continue_auto_pipeline(root, item["id"], "codex", 10), 0)
            saved = store.load(item["id"])
            self.assertTrue(saved["auto_pipeline_complete"])
            self.assertIn("read-only", saved["error"])


    def test_cli_isolation_defaults_off_but_flag_still_enables(self):
        parser = team.build_parser()
        # T5: isolation is opt-in by default (with an explicit limitation warning).
        self.assertFalse(parser.parse_args(["run", "change module"]).isolate)
        self.assertTrue(parser.parse_args(["run", "change module", "--isolate"]).isolate)
        self.assertFalse(parser.parse_args(["plan", "--title", "read", "--task-file", "TASK.md"]).isolate)
        self.assertTrue(parser.parse_args([
            "plan", "--title", "change module", "--task-file", "TASK.md", "--isolate",
        ]).isolate)
        # `execute` has no default isolate; only an explicit flag prepares a worktree.
        self.assertFalse(parser.parse_args(["execute", "0123456789"]).isolate)
        self.assertTrue(parser.parse_args(["execute", "0123456789", "--isolate"]).isolate)
        self.assertEqual(parser.parse_args(["watch-all"]).workers, 2)
        self.assertEqual(parser.parse_args(["watch-all", "--workers", "3"]).workers, 3)
        # --no-isolate is not a valid flag; isolation is enabled via --isolate.
        with self.assertRaises(SystemExit):
            parser.parse_args(["run", "change module", "--no-isolate"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["plan", "--title", "read", "--task-file", "TASK.md", "--no-isolate"])
    def test_execution_path_overlap_detects_identical_and_nested_scopes(self):
        self.assertTrue(team.execution_paths_overlap("src/shared.py", "src/shared.py"))
        self.assertTrue(team.execution_paths_overlap("src/shared.py", "src/shared.py/generated.py"))
        self.assertTrue(team.execution_paths_overlap("src/shared.py", "src"))
        self.assertFalse(team.execution_paths_overlap("src/one.py", "src/two.py"))
        self.assertFalse(team.execution_paths_overlap("tests/test_one.py", "src/one.py"))

    def test_execution_scope_blocks_overlapping_task_and_allows_disjoint_task(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)

            store = team.TaskStore(root)
            active = store.create(
                "Active file owner", "Update shared module", [], auto_pipeline=True, isolate=True,
            )
            active["status"] = "planned"
            active["plan"] = (
                "1. Understanding\n2. Design\n"
                "3. Разрешённые к изменению файлы\n- src/shared.py\n"
                "4. Steps\n"
            )
            store.save(active)
            active = team.prepare_task_worktree(root, store, active)
            active["status"] = "quota_paused"
            active["pause_stage"] = "execute"
            active["allowed_paths"] = ["src/shared.py"]
            active["after_paths"] = []
            active["after_hashes"] = {}
            store.save(active)

            queued = store.create(
                "Queued file owner", "Update another module", [], auto_pipeline=True, isolate=True,
            )
            queued["status"] = "planned"
            queued["plan"] = (
                "1. Understanding\n2. Design\n"
                "3. Разрешённые к изменению файлы\n- src/shared.py\n"
                "4. Steps\n"
            )
            store.save(queued)
            queued = team.prepare_task_worktree(root, store, queued)
            args = SimpleNamespace(root=str(root), id=queued["id"], codex_bin="unused", timeout=10)

            with patch.object(team, "run_codex", side_effect=AssertionError("overlapping scope must not execute")) as codex:
                with self.assertRaisesRegex(team.TaskScopeConflictError, "пересекающимся scope"):
                    team.execute_task(args)
                codex.assert_not_called()
            self.assertEqual(store.load(queued["id"])["status"], "planned")

            queued = store.load(queued["id"])
            queued["plan"] = (
                "1. Understanding\n2. Design\n"
                "3. Разрешённые к изменению файлы\n- src/other.py\n"
                "4. Steps\n"
            )
            store.save(queued)

            def fake_run_codex(_prompt, workspace, _sandbox, _binary, timeout=10, lock_root=None):
                (workspace / "src").mkdir(parents=True, exist_ok=True)
                (workspace / "src" / "other.py").write_text("VALUE = 1\n", encoding="utf-8")
                return "Disjoint scope implemented"

            with patch.object(team, "run_codex", side_effect=fake_run_codex):
                self.assertEqual(team.execute_task(args), 0)
            self.assertEqual(store.load(queued["id"])["status"], "executed")
            self.assertEqual(
                (Path(store.load(queued["id"])["worktree"]["path"]) / "src" / "other.py").read_text(encoding="utf-8"),
                "VALUE = 1\n",
            )
            self.assertEqual(team.git_status_paths(root), [])

    def test_execute_isolated_task_writes_only_to_its_worktree(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)

            store = team.TaskStore(root)
            item = store.create("Isolated task", "Create a module", [], baseline_hashes={})
            item["status"] = "planned"
            item["isolate"] = True
            item["plan"] = (
                "1. Понимание задачи\n2. Архитектура\n"
                "3. Разрешённые к изменению файлы\n- `new_feature.py`\n"
                "4. Этапы реализации\n"
            )
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)

            def fake_run_codex(prompt, workspace, sandbox, binary, timeout=10, lock_root=None):
                self.assertNotEqual(workspace.resolve(), root.resolve())
                self.assertEqual(lock_root.resolve(), root.resolve())
                (workspace / "new_feature.py").write_text("VALUE = 1\n", encoding="utf-8")
                return "Implemented in isolated worktree"

            with patch.object(team, "run_codex", side_effect=fake_run_codex):
                self.assertEqual(team.execute_task(args), 0)

            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "executed")
            self.assertEqual(saved["worktree"]["state"], "ready")
            worktree = Path(saved["worktree"]["path"])
            self.assertEqual((worktree / "new_feature.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertFalse((root / "new_feature.py").exists())
            self.assertEqual(team.git_status_paths(root), [])

    def test_isolated_quota_resume_preserves_partial_worktree_output(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)

            store = team.TaskStore(root)
            item = store.create("Quota isolated task", "Create a module", [], baseline_hashes={})
            item["status"] = "planned"
            item["isolate"] = True
            item["auto_pipeline"] = True
            item["reviewer_mode"] = "router"
            item["plan"] = (
                "1. Понимание задачи\n2. Архитектура\n"
                "3. Разрешённые к изменению файлы\n- `new_feature.py`\n"
                "4. Этапы реализации\n"
            )
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
            calls = []

            def fake_run_codex(prompt, workspace, sandbox, binary, timeout=10, lock_root=None):
                calls.append(workspace)
                target = workspace / "new_feature.py"
                if len(calls) == 1:
                    target.write_text("PARTIAL = True\n", encoding="utf-8")
                    raise team.CodexQuotaBlocked("quota exhausted")
                self.assertEqual(target.read_text(encoding="utf-8"), "PARTIAL = True\n")
                target.write_text("PARTIAL = True\nCOMPLETE = True\n", encoding="utf-8")
                return "Resumed without discarding partial output"

            def fake_review(review_args):
                # This lock can only be acquired after resume_task released its stage lock.
                with team.task_lock(root, item["id"]):
                    latest = store.load(item["id"])
                    latest["status"] = "reviewed"
                    latest["review_report"] = "Verdict: APPROVE"
                    latest["review_source"] = "test"
                    store.save(latest)
                return 0

            with patch.object(team, "run_codex", side_effect=fake_run_codex), \
                 patch.object(team, "review_task", side_effect=fake_review):
                with self.assertRaises(team.CodexQuotaBlocked):
                    team.execute_task(args)
                paused = store.load(item["id"])
                self.assertEqual(paused["status"], "quota_paused")
                worktree_path = Path(paused["worktree"]["path"])
                self.assertEqual((worktree_path / "new_feature.py").read_text(encoding="utf-8"), "PARTIAL = True\n")
                resume_args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
                self.assertEqual(team.resume_task(resume_args), 0)

            resumed = store.load(item["id"])
            self.assertEqual(resumed["status"], "reviewed")
            self.assertTrue(resumed["auto_pipeline_complete"])
            self.assertEqual(Path(resumed["worktree"]["path"]), worktree_path)
            self.assertEqual(
                (worktree_path / "new_feature.py").read_text(encoding="utf-8"),
                "PARTIAL = True\nCOMPLETE = True\n",
            )
            self.assertEqual(team.git_status_paths(root), [])

    def test_parallel_dispatcher_leaves_non_isolated_tasks_untouched(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            item = store.create("Legacy task", "Do not touch in parallel mode", [])
            item["status"] = "planned"
            item["auto_pipeline"] = True
            item["isolate"] = False
            store.save(item)
            args = SimpleNamespace(poll_seconds=15, codex_bin="codex", timeout=10)
            outcome, detail = team._dispatch_watch_all_candidate(root, store, item["id"], args)
            self.assertEqual(outcome, "needs_isolation")
            self.assertIn("--isolate", detail)
            self.assertEqual(store.load(item["id"])["status"], "planned")


    def test_auto_pipeline_honors_pause_at_stage_boundary(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            store = team.TaskStore(root)
            item = store.create(
                "Pause pipeline", "Pause before review", [],
                auto_pipeline=True, isolate=False,
            )
            item["status"] = "planned"
            item["plan"] = (
                "1. Understanding\n2. Design\n"
                "3. Разрешённые к изменению файлы\n- src/example.py\n"
                "4. Steps\n"
            )
            store.save(item)
            item = store.set_pause_requested(
                item["id"], True, expected_revision=item["revision"],
            )
            with patch.object(team, "validate_execution_scope", return_value=["src/example.py"]), \
                 patch.object(team, "execute_task", side_effect=AssertionError("paused task must not launch")):
                self.assertEqual(team.continue_auto_pipeline(root, item["id"], "unused", 10), 0)
            saved = store.load(item["id"])
            self.assertTrue(saved["pause_requested"])
            self.assertEqual(saved["status"], "planned")
            self.assertFalse(saved["auto_pipeline_complete"])

    def test_retry_plan_failure_reuses_existing_task_record(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "AI Team Tests"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "ai-team-tests@example.invalid"], check=True)
            (root / "README.md").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "initial"], check=True)
            store = team.TaskStore(root)
            item = store.create("Retry plan", "Retry planner", [])
            item["status"] = "plan_failed"
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
            with patch.object(team, "resume_task", return_value=0) as resume:
                self.assertEqual(team.retry_task(args), 0)
                resume.assert_called_once_with(args)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "interrupted")
            self.assertEqual(saved["interrupted_stage"], "plan")
            self.assertEqual(saved["recovery_paths"], [])
            self.assertEqual(saved["recovery_hashes"], {})


class ToolLoopCommandTests(unittest.TestCase):
    """`ai-team tools`: role loop through the Agent Tool Runtime (Phase D)."""

    def _run_tools(self, root: Path, role: str, task: str, scripted):
        args = SimpleNamespace(
            root=str(root), task=task, role=role,
            max_iterations=4, max_tool_calls=6, deadline_seconds=60,
        )
        with patch.object(team, "_router_generate_ex",
                          side_effect=scripted) as router_call, \
                patch("sys.stdout",
                      new_callable=__import__("io").StringIO) as output:
            result = team.tools_command(args)
        return result, output.getvalue(), router_call

    def _temp_project(self, td: str) -> Path:
        root = Path(td) / "project"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / "note.md").write_text("содержимое заметки\n", encoding="utf-8")
        return root

    def test_tools_command_executes_tool_then_final_and_persists_history(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = self._temp_project(td)
            call = {"id": "t1", "name": "repo_read_file",
                    "arguments": {"path": "note.md"}}
            scripted = [
                ("", "mock/model", (call,), 5, 2),
                ("Заметка прочитана.", "mock/model", (), 5, 2),
            ]
            result, output, router_call = self._run_tools(
                root, "planner", "Прочитай note.md", scripted)
            self.assertEqual(result, 0, output)
            self.assertIn("status=final", output)
            self.assertIn("Заметка прочитана", output)
            # Router received unified messages and tool schemas.
            first_kwargs = router_call.call_args_list[0].kwargs
            self.assertTrue(first_kwargs["tools"])
            self.assertEqual(first_kwargs["messages"][0]["role"], "user")
            # Locate history regardless of digest scheme.
            candidates = list(Path(td).rglob("tool-history.jsonl"))
            self.assertTrue(candidates, "history file was not persisted")
            entries = [json.loads(line) for line in
                       candidates[0].read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["event"] for e in entries],
                             ["tool_calls", "final"])
            audits = list(Path(td).rglob("tool-audit.jsonl"))
            self.assertTrue(audits)
            audit_entries = [json.loads(line) for line in
                             audits[0].read_text(encoding="utf-8").splitlines()]
            self.assertEqual(audit_entries[0]["tool"], "repo_read_file")
            self.assertTrue(audit_entries[0]["ok"])

    def test_tools_command_reports_forbidden_tool_without_executing(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = self._temp_project(td)
            call = {"id": "t1", "name": "write_file",
                    "arguments": {"path": "evil.py", "content": "x = 1"}}
            scripted = [
                ("", "mock/model", (call,), 5, 2),
                ("Готово.", "mock/model", (), 5, 2),
            ]
            result, output, _ = self._run_tools(
                root, "reviewer", "Измени файл", scripted)
            self.assertEqual(result, 0, output)
            self.assertFalse((root / "evil.py").exists())
            history = [json.loads(line) for line in
                       next(Path(td).rglob("tool-history.jsonl"))
                       .read_text(encoding="utf-8").splitlines()]
            self.assertEqual(history[0]["calls"][0]["error_kind"], "forbidden")

    def test_tools_command_nonzero_on_provider_error(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = self._temp_project(td)

            def broken(*args, **kwargs):
                raise RuntimeError("provider down")
            result, output, _ = self._run_tools(
                root, "planner", "Задача", [broken])
            self.assertEqual(result, 1, output)
            self.assertIn("status=provider_error", output)

    def test_tools_parser_requires_task_and_defaults(self):
        parser = team.build_parser()
        parsed = parser.parse_args(
            ["tools", "--task", "проверь", "--role", "tester"])
        self.assertEqual(parsed.func, team.tools_command)
        self.assertEqual(parsed.role, "tester")
        self.assertEqual(parsed.max_iterations, 6)
        with self.assertRaises(SystemExit):
            parser.parse_args(["tools"])


class GitStatusUnicodePathsTests(unittest.TestCase):
    """git status -z: unicode-имена сырые, rename → новый путь.

    Раньше porcelain v1 C-квотировал кириллические имена
    ("\\320\\275..."), из-за чего hash_dirty_paths не находил файл
    («missing» — снапшот-защита не работала), а after_paths расходились
    с именами из плана (ложные «пути вне утверждённого списка»).
    """

    def test_git_status_paths_keeps_unicode_raw_and_rename_destination(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config",
                            "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(root), "config",
                            "user.name", "t"], check=True)
            (root / "файл.txt").write_text("x", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(root), "commit",
                            "-qm", "base"], check=True)
            subprocess.run(["git", "-C", str(root), "mv",
                            "файл.txt", "переименованный.txt"], check=True)
            (root / "новый файл.txt").write_text("y", encoding="utf-8")

            paths = team.git_status_paths(root)
            self.assertIn("новый файл.txt", paths)
            self.assertIn("переименованный.txt", paths)
            self.assertNotIn("файл.txt", paths)
            for path in paths:
                self.assertNotIn('"', path, paths)
                self.assertNotIn("\\", path, paths)

            hashes = team.hash_dirty_paths(root, paths)
            digest = hashes.get("новый файл.txt")
            self.assertIsInstance(digest, str)
            self.assertEqual(len(digest), 64)
            (root / "новый файл.txt").write_text("changed", encoding="utf-8")
            after = team.hash_dirty_paths(root, team.git_status_paths(root))
            self.assertNotEqual(after.get("новый файл.txt"), digest)

    def test_cancelled_task_resume_is_rejected_and_pipeline_stops(self):
        # #160: cancel is terminal - resume must not silently clear the flag,
        # and the auto pipeline must not run another stage.
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = Path(td) / "repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            store = team.TaskStore(root)
            item = store.create("Cancelled", "Stop me", [])
            item.update(status="cancelled", pause_requested=True)
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team.resume_task(args), 2)
            self.assertIn("отменена", out.getvalue())
            reloaded = store.load(item["id"])
            self.assertEqual(reloaded["status"], "cancelled")
            self.assertTrue(reloaded["pause_requested"])
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(team.continue_auto_pipeline(root, item["id"], "unused", 10), 1)
            self.assertIn("отменена", out.getvalue())
            self.assertNotIn("запрос паузы сохранён", out.getvalue())


class FreePlannerFallbackTests(unittest.TestCase):
    def test_free_planner_denial_and_history(self):
        import llm_router as router
        from ai_team.router_diagnostics import read_errors
        routes = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "openrouter/free"},
        ]
        for direct, status, uncertain, limit, success in (
            (False, 403, False, 1, True), (True, 403, False, 1, True),
            (False, 403, False, 0, False), (False, 403, True, 1, False),
            (False, 401, False, 1, True), (False, 402, False, 1, True),
            (False, 429, False, 1, True), (False, 402, False, 0, False),
        ):
            with self.subTest(direct=direct, status=status, uncertain=uncertain, limit=limit), \
                    tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
                        "XDG_CONFIG_HOME": td, "XDG_STATE_HOME": td,
                        "GEMINI_API_KEY": "test-key", "OPENROUTER_API_KEY": "test-key",
                    }):
                cfg = router.default_config()
                cfg["roles"]["planner"] = routes
                cfg["limits"].update(max_fallbacks=limit, max_output_tokens=4000, timeout_seconds=180)
                policy = {"schema_version": 1, "router_free_routes": {"planner": routes}}
                directory = Path(td) / "ai-team"
                directory.mkdir()
                (directory / "ai-team-policy.json").write_text(json.dumps(policy))
                failure = router.ProviderError("test", "private detail", status=status,
                                               uncertain_result=uncertain)
                with patch.object(router, "load_config", return_value=cfg), patch.object(
                    router.ModelRouter, "_call", side_effect=[failure, ("plan", 1, 1, 2, ())]
                ) as call:
                    def run():
                        if direct:
                            return router.ModelRouter(config=cfg).generate(
                                "planner", "request", task_id="0123456789").text
                        return team._router_generate(Path(td), "planner", "request", "", 4000,
                                                     task_id="0123456789")[0]
                    if success:
                        self.assertEqual(run(), "plan")
                        self.assertNotEqual(call.call_args_list[0].args[:2], call.call_args.args[:2])
                    else:
                        with self.assertRaises(team.RouterPausedError):
                            run()
                    self.assertEqual(call.call_count, 2 if success else 1)
                    self.assertEqual(call.call_args.args[4:6], (4000, 180))
                    self.assertEqual(read_errors(task_id="0123456789")[0]["http_status"], status)
                    output = router.render_diagnostics(cfg, keys={}, policy=policy)
                    self.assertIn(f"task=0123456789 HTTP {status}", output)
                    self.assertNotIn("private detail", output)

    def test_tool_selection_precedes_fallback_budget(self):
        import llm_router as router
        routes = [
            {"provider": "openrouter", "model": "openrouter/free"},
            {"provider": "tools", "model": "first"},
            {"provider": "tools", "model": "second"},
        ]
        cfg = router.default_config()
        cfg["roles"]["planner"] = routes
        cfg["limits"]["max_fallbacks"] = 1
        report = {"models": [dict(r, ready=True) for r in routes[1:]]}
        failure = router.ProviderError("tools", "denied", status=403)
        result = SimpleNamespace(text="ok", provider="tools", model="second",
                                 attempts=1, total_tokens=5)
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
                patch.object(router, "load_config", return_value=cfg), \
                patch("ai_team.router_policy.approved_routes_for_role", return_value=routes), \
                patch("ai_team.router_policy._is_confirmed_free", return_value=True), \
                patch("ai_team.route_readiness.capability_readiness", return_value=report), \
                patch.object(router, "ModelRouter") as factory:
            factory.return_value.generate.side_effect = [failure, result]
            text, *_ = team._router_generate_ex(Path(td), "planner", "request", "", 4000,
                                                tools=[{"type": "function"}])
            self.assertEqual(text, "ok")
            selected = [c.kwargs["config"]["roles"]["planner"][0] for c in factory.call_args_list]
            self.assertEqual(selected, routes[1:])

    def test_orchestrator_falls_back_on_local_rate_limit(self):
        # A local TPM/RPM refusal is a typed 429 (what llm_router raises for a
        # single non-planner route after the fix); the orchestrator must try
        # the next approved free route instead of pausing the task.
        import llm_router as router
        from ai_team.router_errors import RouterRateLimitError
        routes = [
            {"provider": "tools", "model": "first"},
            {"provider": "tools", "model": "second"},
        ]
        cfg = router.default_config()
        cfg["roles"]["reviewer"] = routes
        cfg["limits"]["max_fallbacks"] = 2
        failure = RouterRateLimitError("tools", status=429, model="first")
        result = SimpleNamespace(text="ok", provider="tools", model="second",
                                attempts=1, total_tokens=5)
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
                patch.object(router, "load_config", return_value=cfg), \
                patch("ai_team.router_policy.approved_routes_for_role", return_value=routes), \
                patch("ai_team.router_policy._is_confirmed_free", return_value=True), \
                patch.object(router, "ModelRouter") as factory:
            factory.return_value.generate.side_effect = [failure, result]
            text, *_ = team._router_generate_ex(Path(td), "reviewer", "request", "", 4000)
            self.assertEqual(text, "ok")
            self.assertEqual(factory.call_count, 2)
            selected = [c.kwargs["config"]["roles"]["reviewer"][0] for c in factory.call_args_list]
            self.assertEqual(selected, routes)

    def test_corrupt_history_visible_in_diagnose(self):
        import llm_router as router
        from ai_team.router_diagnostics import diagnostics_path
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            path = diagnostics_path()
            path.parent.mkdir()
            path.write_text("private malformed data")
            output = router.render_diagnostics(router.default_config(), keys={}, policy={})
            self.assertIn("повреждён", output)
            self.assertNotIn("private malformed data", output)


class LocalRateLimitFallbackTests(unittest.TestCase):
    """#50l: a local per-model TPM/RPM pre-send refusal on one free route must
    fall back to the next approved free route. The router itself does this; the
    orchestrator's single-route loop used to treat the wrapped error as
    terminal and pause instead. Single-route behaviour must still pause."""

    _REFUSAL = (
        "Все маршруты исчерпаны до отправки: mockone/model-b: "
        "mockone/model-b достиг локального лимита 20 токенов в минуту."
    )

    def _run(self, routes, side_effect):
        import llm_router as router
        cfg = router.default_config()
        cfg["roles"]["reviewer"] = routes
        cfg["limits"]["max_fallbacks"] = 2
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
                patch.object(router, "load_config", return_value=cfg), \
                patch("ai_team.router_policy.approved_routes_for_role", return_value=routes), \
                patch("ai_team.router_policy._is_confirmed_free", return_value=True), \
                patch.object(router, "ModelRouter") as factory:
            factory.return_value.generate.side_effect = side_effect
            text, *_ = team._router_generate_ex(Path(td), "reviewer", "request", "", 900)
            selected = [c.kwargs["config"]["roles"]["reviewer"][0]["model"]
                        for c in factory.call_args_list]
            return text, selected

    def test_falls_back_to_next_free_route_on_local_tpm_refusal(self):
        routes = [
            {"provider": "mockone", "model": "model-b"},
            {"provider": "mockone", "model": "model-a"},
        ]
        refusal = RuntimeError(self._REFUSAL)
        result = SimpleNamespace(text="ok", provider="mockone", model="model-a",
                                 attempts=1, total_tokens=5)
        text, selected = self._run(routes, [refusal, result])
        self.assertEqual(text, "ok")
        self.assertEqual(selected, ["model-b", "model-a"])

    def test_single_local_tpm_route_still_pauses(self):
        routes = [{"provider": "mockone", "model": "model-b"}]
        refusal = RuntimeError(self._REFUSAL)
        # No second route: the refusal must surface as a pause/raise, never a
        # silent success on the TPM-limited route.
        with self.assertRaises(Exception) as ctx:
            self._run(routes, [refusal])
        self.assertIn("model-b", str(ctx.exception))


class TesterRouteFallbackTests(unittest.TestCase):
    """#269: an unusable Tester report is a route-level failure, not a task one.

    The stage must move to the next approved free tool-capable route before the
    review turns it into repair cycles. Single-route and unavailable/unroutable
    cases keep the exact previous behavior (no retry, no downgrade).
    """

    def _item(self):
        return {
            "id": "tester-fallback-1",
            "request": "Add multiply",
            "execution_report": "done",
            "new_or_changed_paths": ["app.py"],
        }

    def _make_outcome(self, text):
        return {"status": "final", "text": text, "iterations": 1,
                "tools_used": [], "tokens": 10, "reason": "", "error": None}

    def _repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"],
                       cwd=str(root), check=True)
        (root / "app.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(root), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(root), check=True)
        return root

    def _patch_routes(self, routes, ready=True):
        readiness = {"verdict": "READY",
                     "models": [{"provider": r["provider"], "model": r["model"],
                                 "ready": ready} for r in routes]}
        return [
            patch("ai_team.router_policy.approved_routes", return_value=routes),
            patch("ai_team.route_readiness.capability_readiness",
                  return_value=readiness),
        ]

    def test_retries_next_free_route_when_report_incomplete(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            if len(calls) == 1:
                return self._make_outcome("Checks look fine, no verdict.")
            return self._make_outcome("TESTER_VERDICT: PASS\nCHECK: pytest -> PASS\n")

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.run_tester_stage(root, self._item(), root)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0])
        self.assertEqual(calls[1], routes[1])
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["checks"][0]["name"], "pytest")

    def test_single_route_keeps_incomplete_result(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return self._make_outcome("No verdict here.")

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.run_tester_stage(root, self._item(), root)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["status"], "incomplete")

    def test_unavailable_is_not_retried(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return {"status": "unavailable", "reason": "no route", "text": "",
                    "iterations": 0, "tools_used": [], "tokens": 0,
                    "error": None}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.run_tester_stage(root, self._item(), root)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["status"], "unavailable")

    def test_quota_pause_propagates_instead_of_tester_error(self):
        # A quota/router pause in the tester tool loop must stop the task at the
        # tester stage with a clean pause, not become a tester "error" that the
        # pipeline carries into the reviewer (wrong pause stage, empty report).
        root = self._repo()
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            # Reproduces the real tool-loop outcome: the reason carries the
            # RouterPausedError text but the structured ``error`` field is None.
            return {"status": "error", "text": "", "iterations": 1,
                    "tools_used": [], "tokens": 0,
                    "reason": "RouterPausedError: ROUTER_STOP:quota_exhausted:daily budget: limit reached",
                    "error": None}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            with self.assertRaises(team.RouterPausedError):
                team.run_tester_stage(root, self._item(), root)

    def test_quota_pause_propagates_with_structured_error_and_router_stop(self):
        # Companion shape: the structured error is a plain RuntimeError but the
        # text carries the ROUTER_STOP: protocol — must still surface as a
        # router pause, not a tester "error" carried into the reviewer.
        root = self._repo()
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            return {"status": "error", "text": "", "iterations": 1,
                    "tools_used": [], "tokens": 0,
                    "reason": "RouterPausedError: ROUTER_STOP:quota_exhausted:daily budget: limit reached",
                    "error": RuntimeError("RouterPausedError: ROUTER_STOP:quota_exhausted: limit reached")}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            with self.assertRaises(team.RouterPausedError):
                team.run_tester_stage(root, self._item(), root)

    def test_unrelated_tool_error_with_quota_word_stays_tester_error(self):
        # False-positive guard: an ordinary tool/runtime error that merely
        # mentions a quota word (no ROUTER_STOP: protocol, structured error
        # present) must NOT become a router pause; it keeps the previous
        # tester 'error' result.
        root = self._repo()
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            return {"status": "error", "text": "", "iterations": 1,
                    "tools_used": [], "tokens": 0,
                    "reason": "ToolRuntimeError: quota_exhausted while running pip install",
                    "error": RuntimeError("quota_exhausted while running pip install")}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.run_tester_stage(root, self._item(), root)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["report"], "")
        self.assertIn("quota_exhausted", result["reason"])

    def test_non_router_tool_error_stays_tester_error(self):
        # Negative control: a non-router tool/runtime error keeps the previous
        # tester "error" result (no fake pass, no re-raise of unrelated errors).
        root = self._repo()
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            return {"status": "error", "text": "", "iterations": 1,
                    "tools_used": [], "tokens": 0,
                    "reason": "ToolRuntimeError: boom",
                    "error": RuntimeError("boom")}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.run_tester_stage(root, self._item(), root)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["report"], "")

    def test_non_router_tool_error_with_quota_token_stays_tester_error(self):
        # v6 broadened the text-only pause markers to a bare "quota_exhausted";
        # a non-router tool error that merely mentions that token must stay a
        # Tester "error", not a spurious router_paused (which would re-pause on
        # every resume).
        root = self._repo()
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            return {"status": "error", "text": "", "iterations": 1,
                    "tools_used": [], "tokens": 0,
                    "reason": "ToolRuntimeError: upstream tool failed: quota_exhausted for account",
                    "error": RuntimeError("quota_exhausted")}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.run_tester_stage(root, self._item(), root)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["report"], "")

    def test_text_only_router_stop_still_propagates(self):
        # Positive control: a real text-only router pause (no structured error)
        # must still surface as RouterPausedError.
        root = self._repo()
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            return {"status": "error", "text": "", "iterations": 1,
                    "tools_used": [], "tokens": 0,
                    "reason": "Router остановлен (RouterBudgetError): daily budget: limit reached; "
                              "Codex fallback запрещён.",
                    "error": None}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            with self.assertRaises(team.RouterPausedError):
                team.run_tester_stage(root, self._item(), root)

    def test_candidates_exclude_routes_without_tools_capability(self):
        root = self._repo()
        routes = [{"provider": "mockone", "model": "tools-ok"},
                  {"provider": "mocktwo", "model": "text-only"}]
        readiness = {"verdict": "READY",
                     "models": [{"provider": "mockone", "model": "tools-ok",
                                 "ready": True},
                                {"provider": "mocktwo", "model": "text-only",
                                 "ready": False}]}
        with patch("ai_team.router_policy.approved_routes", return_value=routes), \
                patch("ai_team.route_readiness.capability_readiness",
                      return_value=readiness):
            candidates = team._tester_route_candidates(root)
        self.assertEqual([r["model"] for r in candidates], ["tools-ok"])


class ReviewerRouteFallbackTests(unittest.TestCase):
    """#271: an unusable Reviewer answer is a route-level failure, not a task one.

    Without a single explicit verdict the review used to stop at
    ``review_incomplete`` even when another approved free reviewer route was
    available. The stage must move to the next approved free tool-capable
    route before the pipeline declares the review incomplete. Single-route,
    unavailable and provider-error cases keep the exact previous behavior.
    """

    def _item(self):
        return {
            "id": "reviewer-fallback-1",
            "request": "Add multiply",
            "execution_report": "done",
            "new_or_changed_paths": ["app.py"],
            "allowed_paths": ["app.py"],
        }

    def _repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(root), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"],
                       cwd=str(root), check=True)
        (root / "app.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(root), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(root), check=True)
        return root

    def _patch_routes(self, routes, ready=True):
        readiness = {"verdict": "READY",
                     "models": [{"provider": r["provider"], "model": r["model"],
                                 "ready": ready} for r in routes]}
        return [
            patch("ai_team.router_policy.approved_routes", return_value=routes),
            patch("ai_team.route_readiness.capability_readiness",
                  return_value=readiness),
        ]

    def _make_outcome(self, text, status="final"):
        return {"status": status, "text": text, "identity": "mock",
                "iterations": 1, "tools_used": [], "tokens": 10,
                "reason": "", "error": None}

    def test_retries_next_free_route_when_report_has_no_verdict(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            if len(calls) == 1:
                return self._make_outcome("Reviewed the diff; it looks fine.")
            return self._make_outcome("Вердикт: APPROVE\n\nПроверил diff: регрессий нет.\n")

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0])
        self.assertEqual(calls[1], routes[1])
        self.assertIn("APPROVE", result)
        self.assertNotIn("looks fine", result)

    def test_single_route_keeps_incomplete_result(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "only"}]

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return self._make_outcome("No verdict here.")

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 1)
        self.assertIn("No verdict here.", result)

    def test_unavailable_is_not_retried(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return {"status": "unavailable", "text": "", "identity": "",
                    "iterations": 0, "tools_used": [], "tokens": 0,
                    "reason": "no route", "error": None}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop), \
                patch.object(team, "_router_generate",
                             return_value=("Text-only verdict: APPROVE", "text-only")):
            result = team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 1)
        self.assertIn("APPROVE", result)

    def test_quota_pause_is_not_retried(self):
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]
        refusal = team.RouterPausedError(
            "ROUTER_STOP:quota_exhausted:daily budget: Достигнут дневной "
            "лимит запросов: 1; повыси дневной лимит или дождись сброса.")

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return {"status": "error", "text": "", "identity": "",
                    "iterations": 0, "tools_used": [], "tokens": 0,
                    "reason": "quota", "error": refusal}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            with self.assertRaises(team.RouterPausedError):
                team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 1)

    def test_falls_back_when_default_route_refuses_before_send(self):
        # A local TPM/RPM pre-send refusal on the default pinned route is a
        # route-level failure (nothing was sent), not a stage pause: with
        # another approved free route left, the review must move to it.
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]
        refusal = team.RouterPausedError(
            "ROUTER_STOP:router_configuration:Все маршруты исчерпаны до отправки: "
            "mockone/first: mockone/first достиг локального лимита 20 токенов в минуту.")

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            if len(calls) == 1:
                return {"status": "error", "text": "", "identity": "",
                        "iterations": 0, "tools_used": [], "tokens": 0,
                        "reason": "pre-send refusal", "error": refusal}
            return self._make_outcome("Вердикт: APPROVE\n\nПроверил diff: регрессий нет.\n")

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0])
        self.assertEqual(calls[1], routes[1])
        self.assertIn("APPROVE", result)

    def test_falls_back_past_a_second_refusing_route(self):
        # A local pre-send refusal on a fallback route must not abort the
        # review: the next approved free route is still used (3 routes).
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"},
                  {"provider": "mockthree", "model": "third"}]
        refusal = team.RouterPausedError(
            "ROUTER_STOP:router_configuration:Все маршруты исчерпаны до отправки: "
            "mockone/first: mockone/first достиг локального лимита 20 токенов в минуту.")

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            if len(calls) <= 2:
                return {"status": "error", "text": "", "identity": "",
                        "iterations": 0, "tools_used": [], "tokens": 0,
                        "reason": "pre-send refusal", "error": refusal}
            return self._make_outcome("Вердикт: APPROVE\n\nПроверил diff: регрессий нет.\n")

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            result = team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls, [None, routes[1], routes[2]])
        self.assertIn("APPROVE", result)

    def test_single_route_still_pauses_on_pre_send_refusal(self):
        # Boundary guard: with one route the limit must not be bypassed — the
        # task pauses. (Also covers removing the multi-pin condition.)
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "only"}]
        refusal = team.RouterPausedError(
            "ROUTER_STOP:router_configuration:Все маршруты исчерпаны до отправки: "
            "mockone/only: mockone/only достиг локального лимита 20 токенов в минуту.")

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return {"status": "error", "text": "", "identity": "",
                    "iterations": 0, "tools_used": [], "tokens": 0,
                    "reason": "pre-send refusal", "error": refusal}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            with self.assertRaises(team.RouterPausedError):
                team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 1)

    def test_last_refusing_route_with_more_pins_still_pauses(self):
        # A refusal on the last pin of a multi-pin list still pauses: there
        # is no next approved free route, so the limit is not bypassed.
        root = self._repo()
        calls = []
        routes = [{"provider": "mockone", "model": "first"},
                  {"provider": "mocktwo", "model": "second"}]
        refusal = team.RouterPausedError(
            "ROUTER_STOP:router_configuration:Все маршруты исчерпаны до отправки: "
            "mockone/first: mockone/first достиг локального лимита 20 токенов в минуту.")

        def fake_loop(_root, _item, **kwargs):
            calls.append(kwargs.get("route_pin"))
            return {"status": "error", "text": "", "identity": "",
                    "iterations": 0, "tools_used": [], "tokens": 0,
                    "reason": "pre-send refusal", "error": refusal}

        patchers = self._patch_routes(routes)
        for p in patchers:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patchers])
        with patch.object(team, "run_stage_tool_loop", side_effect=fake_loop):
            with self.assertRaises(team.RouterPausedError):
                team.router_review(root, self._item(), ["app.py"])
        self.assertEqual(len(calls), 2)

    def test_candidates_exclude_routes_without_tools_capability(self):
        root = self._repo()
        routes = [{"provider": "mockone", "model": "tools-ok"},
                  {"provider": "mocktwo", "model": "text-only"}]
        readiness = {"verdict": "READY",
                     "models": [{"provider": "mockone", "model": "tools-ok",
                                 "ready": True},
                                {"provider": "mocktwo", "model": "text-only",
                                 "ready": False}]}
        with patch("ai_team.router_policy.approved_routes", return_value=routes), \
                patch("ai_team.route_readiness.capability_readiness",
                      return_value=readiness):
            candidates = team._reviewer_route_candidates(root)
        self.assertEqual([r["model"] for r in candidates], ["tools-ok"])

    def test_fallbacks_include_tools_route_when_default_is_text_only(self):
        root = self._repo()
        routes = [{"provider": "mockone", "model": "text-only"},
                  {"provider": "mocktwo", "model": "tools-ok"}]
        readiness = {"verdict": "READY",
                     "models": [{"provider": "mockone", "model": "text-only",
                                 "ready": False},
                                {"provider": "mocktwo", "model": "tools-ok",
                                 "ready": True}]}
        with patch("ai_team.router_policy.approved_routes", return_value=routes), \
                patch("ai_team.route_readiness.capability_readiness",
                      return_value=readiness):
            fallbacks = team._reviewer_route_fallbacks(root)
        self.assertEqual([r["model"] for r in fallbacks], ["tools-ok"])


if __name__ == "__main__":
    unittest.main()
