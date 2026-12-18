"""P2: shared root, Telegram validation/binding, bounded state, pending memory."""
import importlib.util
import json
import os
import subprocess
import tempfile
import urllib.request
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_team import agent_registry
from ai_team.execution_guard import make_snapshot, verdict_binding_line
from ai_team.project_memory import ProjectMemoryStore
from ai_team.telegram_controller import (
    Controller, MAX_PENDING_JOBS, MAX_QUEUE_RECORDS, TelegramAPI,
    validate_telegram_request,
)

ORCHESTRATOR = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_p2", ORCHESTRATOR)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


class FakeAPI:
    def __init__(self):
        self.messages = []

    def send(self, chat_id, text, keyboard=None):
        self.messages.append((chat_id, text))
        return {"message_id": len(self.messages)}

    def edit(self, chat_id, message_id, text, keyboard=None):
        self.messages.append((chat_id, text))

    def answer_callback(self, callback_id, text=""):
        pass

    def call(self, method, payload=None, timeout=45):
        return []


class OriginalAuditP2Tests(unittest.TestCase):
    def _repo(self, td):
        root = Path(td) / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        return root

    def test_cli_and_telegram_use_same_project_root_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._repo(td)
            nested = root / "nested"
            nested.mkdir()
            self.assertEqual(team.project_root(nested), root)
            from ai_team.telegram_controller import project_root as telegram_root
            self.assertEqual(telegram_root(nested), root)

    def test_telegram_request_is_validated_before_queue(self):
        with self.assertRaisesRegex(RuntimeError, "секрет"):
            validate_telegram_request("Use API_KEY=sk-12345678901234567890")
        with self.assertRaises(RuntimeError):
            validate_telegram_request("x" * 4001)
        self.assertEqual(validate_telegram_request("  Safe task  "), "Safe task")

    def test_secret_request_is_not_queued_from_telegram(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td, "XDG_CONFIG_HOME": td}):
            root = self._repo(td)
            controller = Controller(root, FakeAPI(), owner_id=1)
            with patch.object(controller, "_enqueue_job", side_effect=AssertionError("must not enqueue")):
                result = controller._create_plan(
                    1, "Use API_KEY=sk-12345678901234567890", from_user=True
                )
            self.assertIsNone(result)

    def test_job_binding_is_unique_and_carries_task_revision(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = self._repo(td)
            controller = Controller(root, FakeAPI(), owner_id=1)
            store = team.TaskStore(root)
            item = store.create("Task", "Bound to Telegram", [])
            controller._perform(1, None, "Review", "review", item["id"], task_id=item["id"], timeout=30)
            job = controller._jobs[-1]
            self.assertEqual(job["payload"]["task_id"], item["id"])
            self.assertEqual(job["payload"]["task_revision"], item["revision"])
            with self.assertRaisesRegex(RuntimeError, "уже ожидает"):
                controller._perform(1, None, "Review", "review", item["id"], task_id=item["id"], timeout=30)

    def test_stale_task_revision_blocks_queued_command(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = self._repo(td)
            controller = Controller(root, FakeAPI(), owner_id=1)
            store = team.TaskStore(root)
            item = store.create("Task", "Revision guard", [])
            job = {
                "kind": "cli", "chat_id": 1, "message_id": None, "label": "test",
                "payload": {"args": ["review", item["id"]], "timeout": 30,
                            "task_id": item["id"], "task_revision": item["revision"] + 5},
            }
            with patch.object(controller, "_perform_sync", side_effect=AssertionError("CLI must not run")):
                with self.assertRaisesRegex(RuntimeError, "Задача изменилась"):
                    controller._execute_job(job)

    def test_queue_limits_are_enforced(self):
        self.assertGreater(MAX_QUEUE_RECORDS, 0)
        self.assertGreater(MAX_PENDING_JOBS, 0)
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = self._repo(td)
            controller = Controller(root, FakeAPI(), owner_id=1)
            with patch("ai_team.telegram_controller.MAX_PENDING_JOBS", 1):
                controller._enqueue_job("routes", 1, None, "first", {})
                with self.assertRaisesRegex(RuntimeError, "Очередь заполнена"):
                    controller._enqueue_job("router-diagnose", 1, None, "second", {})

    def test_agent_registry_counters_are_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "agent-state.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "agents": {"planner": {"successes": 5_000_000, "failures": 0}},
            }), encoding="utf-8")
            os.chmod(path, 0o600)
            with patch.object(agent_registry, "agent_state_path", return_value=path):
                summary = agent_registry.record_agent_result("planner", True)
            self.assertEqual(summary["successes"], agent_registry._MAX_RESULT_COUNT)

    def test_watch_sleep_is_hard_capped(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(td)
            store = team.TaskStore(root)
            item = store.create("Watch", "Cap wait", [])
            item["status"] = "quota_paused"
            item["pause_stage"] = "plan"
            store.save(item)
            sleeps = []

            def fake_sleep(seconds):
                sleeps.append(seconds)
                current = store.load(item["id"])
                current["status"] = "reviewed"
                store.save(current)

            args = SimpleNamespace(root=str(root), id=item["id"], poll_seconds=15,
                                   max_wait_hours=100, codex_bin="codex", timeout=10)
            with patch.object(team, "_watch_delay", return_value=(999999, "wait")), \
                 patch.object(team.time, "sleep", side_effect=fake_sleep):
                self.assertEqual(team.watch_task(args), 0)
            self.assertEqual(len(sleeps), 1)
            self.assertLessEqual(sleeps[0], team.MAX_WATCH_SLEEP_SECONDS)

    def test_reviewer_proposals_are_saved_pending_and_not_auto_applied(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(td)
            store = team.TaskStore(root)
            item = store.create("Memory task", "Review a local change", [])
            item["status"] = "executed"
            item["reviewer_mode"] = "codex"
            digest = make_snapshot([], {})["digest"]
            item["after_paths"] = []
            item["after_hashes"] = {}
            item["after_snapshot"] = make_snapshot([], {})
            store.save(item)
            proposal = {"category": "architecture", "text": "Router is isolated from Codex", "evidence": "router_policy.py"}
            report = (
                "Reviewed locally.\n"
                "PROJECT_MEMORY_PROPOSALS_JSON: " + json.dumps([proposal]) + "\n"
                + verdict_binding_line(item["id"], digest).replace(
                    "<APPROVE|CHANGES_REQUIRED|INCOMPLETE>", "APPROVE"
                )
            )
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex", timeout=10, reviewer=None)
            with patch.object(team, "run_codex", return_value=report):
                self.assertEqual(team.review_task(args), 0)
            memory = ProjectMemoryStore(root)
            pending = [entry for entry in memory.list() if entry["status"] == "pending"]
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["text"], proposal["text"])
            self.assertEqual(pending[0]["source_task"], item["id"])
            self.assertNotIn(proposal["text"], memory.context())

    def test_telegram_cross_origin_redirect_is_rejected(self):
        api = TelegramAPI("123456:TEST_TOKEN_NOT_IN_ERROR")

        class RedirectResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def geturl(self):
                return "https://evil.example.net/getUpdates"
            def read(self, _limit):
                return b'{"ok":true,"result":[]}'

        with patch.object(urllib.request, "urlopen", return_value=RedirectResponse()):
            with self.assertRaisesRegex(Exception, "redirect"):
                api.call("getUpdates")


if __name__ == "__main__":
    unittest.main()
