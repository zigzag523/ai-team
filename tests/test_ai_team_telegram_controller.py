from __future__ import annotations

import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path

from ai_team import agent_registry as registry
from ai_team import telegram_controller as controller_module
from ai_team.stats import format_task_stats, task_statistics


class FakeAPI:
    def __init__(self):
        self.messages = []

    def send(self, chat_id, text, keyboard=None):
        self.messages.append((chat_id, text, keyboard))
        return {"message_id": len(self.messages)}

    def edit(self, chat_id, message_id, text, keyboard=None):
        self.messages.append((chat_id, text, keyboard))

    def answer_callback(self, callback_id, text=""):
        pass


class AgentControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        self.controller = controller_module.Controller(self.root, self.api, owner_id=12345)

    def tearDown(self):
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        self.temp.cleanup()

    def _write_task(self, task_id="0123456789", status="planned", **extra):
        directory = controller_module.task_state_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        item = {
            "schema_version": 1,
            "id": task_id,
            "title": "Тестовая задача",
            "request": "Текст запроса",
            "status": status,
            "created_at": "2026-12-16T10:00:00+00:00",
            "updated_at": "2026-12-16T10:00:00+00:00",
            **extra,
        }
        path = directory / f"{task_id}.json"
        path.write_text(json.dumps(item), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def test_agent_state_is_persisted_with_private_permissions(self):
        registry.set_agent_paused("planner", True, "test pause")
        self.assertTrue(registry.is_agent_paused("planner"))
        path = registry.agent_state_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        summary = registry.agent_summary("planner")
        self.assertTrue(summary["paused"])
        self.assertEqual(summary["pause_reason"], "test pause")

    def test_agent_result_counters_are_separate_per_role(self):
        registry.record_agent_result("coder", True)
        registry.record_agent_result("coder", False, "ошибка теста")
        coder = registry.agent_summary("coder")
        planner = registry.agent_summary("planner")
        self.assertEqual((coder["successes"], coder["failures"]), (1, 1))
        self.assertEqual(coder["last_error"], "ошибка теста")
        self.assertEqual((planner["successes"], planner["failures"]), (0, 0))

    def test_queued_cli_job_is_blocked_if_agent_paused_before_execution(self):
        registry.set_agent_paused("coder", True)
        called = []
        self.controller._perform_sync = lambda *args, **kwargs: called.append((args, kwargs)) or 0
        job = {
            "kind": "cli",
            "chat_id": 12345,
            "message_id": None,
            "label": "Запуск Codex",
            "payload": {"args": ["execute", "0123456789"], "timeout": 3600,
                       "task_id": "0123456789", "agent_role": "coder"},
        }
        with self.assertRaisesRegex(RuntimeError, "приостановлен"):
            self.controller._execute_job(job)
        self.assertEqual(called, [])

    def test_create_plan_retry_bypasses_user_4000_limit_only_for_internal_retry(self):
        captured = []
        self.controller._enqueue_job = lambda *args: captured.append(args) or "a" * 16
        long_request = "x" * 4500
        result = self.controller._create_plan(12345, long_request, from_user=False)
        self.assertEqual(result, "a" * 16)
        self.assertEqual(captured[0][0], "plan")
        self.assertEqual(len(captured[0][4]["request"]), 4500)
        self.assertIsNone(self.controller._create_plan(12345, long_request, from_user=True))

    def test_retry_checks_planner_pause_before_changing_failed_task(self):
        path = self._write_task(status="plan_failed")
        registry.set_agent_paused("planner", True)
        with self.assertRaisesRegex(RuntimeError, "приостановлен"):
            self.controller._retry_task(12345, None, "0123456789")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "plan_failed")
        self.assertEqual(self.controller._jobs, [])

    def test_router_patch_and_review_callbacks_obey_agent_pause(self):
        self._write_task(status="planned")
        registry.set_agent_paused("coder", True)
        self.controller.handle_callback({"id": "cb1", "data": "do:patch:0123456789", "message": {"message_id": 1}}, 12345)
        self.assertEqual(self.controller._jobs, [])
        self.assertTrue(any("Coder приостановлен" in message[1] for message in self.api.messages))

        registry.set_agent_paused("coder", False)
        reviewed_path = self._write_task(status="executed")
        registry.set_agent_paused("reviewer", True)
        self.controller.handle_callback({"id": "cb2", "data": "do:review:0123456789", "message": {"message_id": 2}}, 12345)
        self.assertEqual(self.controller._jobs, [])
        self.assertTrue(any("Reviewer приостановлен" in message[1] for message in self.api.messages))
        self.assertTrue(reviewed_path.exists())

    def test_new_task_is_blocked_when_planner_is_paused(self):
        registry.set_agent_paused("planner", True)
        self.controller._new_task(12345)
        self.assertFalse(self.controller.pending_new_task)
        self.assertTrue(any("Planner приостановлен" in message[1] for message in self.api.messages))

    def test_resume_requires_agent_for_saved_stage(self):
        self._write_task(status="quota_paused", pause_stage="execute")
        registry.set_agent_paused("coder", True)
        with self.assertRaisesRegex(RuntimeError, "приостановлен"):
            self.controller._resume_task(12345, None, "0123456789")
        self.assertEqual(self.controller._jobs, [])

    def test_resume_enqueues_with_stage_role(self):
        self._write_task(status="interrupted", interrupted_stage="review")
        captured = []
        self.controller._perform = lambda *args, **kwargs: captured.append((args, kwargs))
        self.controller._resume_task(12345, None, "0123456789")
        self.assertEqual(captured[0][0][3:5], ("resume", "0123456789"))
        self.assertEqual(captured[0][1]["agent_role"], "reviewer")

    def test_delete_removes_task_but_retains_stable_flock_inode(self):
        task_path = self._write_task(status="reviewed")
        lock_path = task_path.parent / "task-0123456789.lock"
        lock_path.write_text("", encoding="utf-8")
        self.controller._delete_task(12345, "0123456789")
        self.assertFalse(task_path.exists())
        # Keep the lock inode: unlinking a flocked path can let a second process
        # create and lock a different inode while the first descriptor is held.
        self.assertTrue(lock_path.exists())
        self.assertIn("удалена", self.api.messages[-1][1])

    def test_delete_refuses_task_when_orchestrator_holds_lock(self):
        task_path = self._write_task(status="reviewed")
        lock_path = task_path.parent / "task-0123456789.lock"
        stream = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "выполняется другим процессом"):
                self.controller._delete_task(12345, "0123456789")
            self.assertTrue(task_path.exists())
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()

    def test_task_statistics_and_agent_screen_are_rendered(self):
        items = [
            {"status": "planned", "updated_at": "2026-12-16T10:00:00+00:00"},
            {"status": "quota_paused", "updated_at": "2026-12-16T10:00:00+00:00"},
            {"status": "reviewed", "updated_at": "2026-12-16T10:00:00+00:00"},
        ]
        stats = task_statistics(items)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["paused"], 1)
        self.assertEqual(stats["terminal"], 1)
        self.assertIn("По статусам", format_task_stats(items))
        self.controller._show_agents(12345)
        self.controller._show_stats(12345)
        self.assertTrue(any("Агенты AI Team" in message[1] for message in self.api.messages))
        self.assertTrue(any("Статистика AI Team" in message[1] for message in self.api.messages))



    def test_task_logs_show_saved_execution_output_and_pagination(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Logs demo", "Read saved logs", [])
        item["status"] = "executed"
        item["execution_report"] = "agent-output-" + ("x" * (MODULE.TASK_LOG_PAGE_CHARS + 100))
        store.save(item)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._show_task_logs(12345, None, item["id"], "execution", 0)
        text = controller.api.messages[-1][1]
        keyboard = controller.api.messages[-1][2]
        self.assertIn("agent-output", text)
        callbacks = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
        self.assertIn(f"logs:{item['id']}:execution:1", callbacks)
        self.assertIn(f"task:{item['id']}", callbacks)

    def test_task_logs_redact_secret_like_output(self):
        item = {
            "id": "0123456789", "title": "Secret test", "status": "reviewed",
            "review_report": "token sk-12345678901234567890",
        }
        directory = MODULE.task_state_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "0123456789.json").write_text(json.dumps({
            "schema_version": 1, "id": "0123456789", "title": "Secret test",
            "request": "Test safe report content", "status": "reviewed",
            "review_report": item["review_report"],
        }), encoding="utf-8")
        os.chmod(directory / "0123456789.json", 0o600)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._show_task_logs(12345, None, "0123456789", "review")
        self.assertNotIn("sk-12345678901234567890", controller.api.messages[-1][1])
        self.assertIn("[секрет скрыт]", controller.api.messages[-1][1])

if __name__ == "__main__":
    unittest.main()
