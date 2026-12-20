from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "ai_team" / "telegram_controller.py"
SPEC = importlib.util.spec_from_file_location("ai_team_telegram_controller", SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class FakeAPI:
    def __init__(self):
        self.messages = []
        self.lock = threading.Lock()

    def send(self, chat_id, text, keyboard=None):
        with self.lock:
            self.messages.append((chat_id, text, keyboard))
            return {"message_id": len(self.messages)}

    def edit(self, chat_id, message_id, text, keyboard=None):
        with self.lock:
            self.messages.append((chat_id, text, keyboard))

    def answer_callback(self, callback_id, text=""):
        pass

    def call(self, method, payload=None, timeout=30):
        return {}


class TestTelegramControllerHelpers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.temp.cleanup()

    def test_main_keyboard_has_queue_and_required_control_areas(self):
        keyboard = MODULE.main_keyboard()["inline_keyboard"]
        labels = {button["text"] for row in keyboard for button in row}
        self.assertTrue({"📊 Сводка", "📋 Задачи", "🧠 Маршруты", "🧭 Проверка Router", "🩺 Диагностика", "📉 Квоты Codex", "➕ Новая задача", "📥 Очередь операций"} <= labels)

    def test_codex_and_apply_actions_require_second_confirmation(self):
        task = {"id": "0123456789", "status": "planned"}
        actions = [button["callback_data"] for row in MODULE.task_keyboard(task)["inline_keyboard"] for button in row]
        self.assertIn("ask:exec:0123456789", actions)
        self.assertNotIn("yes:exec:0123456789", actions)
        self.assertNotIn("execute:0123456789", actions)

    def test_patch_ready_state_shows_review_and_apply_confirmation_path(self):
        task = {"id": "0123456789", "status": "patch_ready", "router_patch": "diff"}
        actions = [button["callback_data"] for row in MODULE.task_keyboard(task)["inline_keyboard"] for button in row]
        self.assertIn("view:diff:0123456789", actions)
        self.assertIn("ask:apply:0123456789", actions)
        self.assertNotIn("yes:apply:0123456789", actions)

    def test_project_root_accepts_a_separate_workspace_without_ai_team_files(self):
        target = Path(self.temp.name) / "separate-workspace"
        target.mkdir()
        self.assertEqual(MODULE.project_root(str(target)), target.resolve())
        self.assertFalse((target / ".codex" / "tools" / "ai_team_orchestrator.py").exists())

    def test_cli_is_launched_from_ai_team_install_not_workspace(self):
        captured = {}
        def fake_run(command, **kwargs):
            captured["command"] = command
            captured.update(kwargs)
            from types import SimpleNamespace
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with unittest.mock.patch.object(MODULE.subprocess, "run", side_effect=fake_run):
            code, output = MODULE._run_cli(self.root, "doctor", timeout=10)
        self.assertEqual(code, 0)
        self.assertEqual(output, "ok")
        self.assertEqual(Path(captured["command"][1]), MODULE.TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py")
        self.assertEqual(captured["cwd"], self.root)
        self.assertIn("--root", captured["command"])

    def test_task_storage_uses_same_project_digest_as_orchestrator(self):
        expected = hashlib.sha256(str(self.root.resolve()).encode("utf-8")).hexdigest()[:20]
        self.assertTrue(str(MODULE.task_state_dir(self.root)).endswith(expected))

    def test_job_queue_is_separate_per_project(self):
        expected = hashlib.sha256(str(self.root.resolve()).encode("utf-8")).hexdigest()[:20]
        self.assertTrue(str(MODULE.job_queue_path(self.root)).endswith(expected + "/jobs.json"))

    def test_owner_private_chat_is_authorized_but_group_and_other_user_are_not(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        owner_dm = {"message": {"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"}}}
        other_dm = {"message": {"from": {"id": 54321}, "chat": {"id": 54321, "type": "private"}}}
        owner_group = {"message": {"from": {"id": 12345}, "chat": {"id": -100, "type": "group"}}}
        self.assertTrue(controller.authorized(owner_dm)[0])
        self.assertFalse(controller.authorized(other_dm)[0])
        self.assertFalse(controller.authorized(owner_group)[0])

        # JSON booleans are Python ints by subclassing; never accept True as
        # Telegram user/chat ID 1. A private chat must also be the owner's chat.
        id_one = MODULE.Controller(self.root, FakeAPI(), owner_id=1)
        self.assertFalse(id_one.authorized({
            "message": {"from": {"id": True}, "chat": {"id": 1, "type": "private"}},
        })[0])
        self.assertFalse(id_one.authorized({
            "message": {"from": {"id": 1}, "chat": {"id": 2, "type": "private"}},
        })[0])
        self.assertFalse(id_one.authorized({
            "message": {"from": {"id": 1}, "chat": {"id": True, "type": "private"}},
        })[0])

    def test_load_task_rejects_invalid_id(self):
        with self.assertRaises(RuntimeError):
            MODULE.load_task(self.root, "../secrets")

    def test_load_task_reads_through_task_store_validation(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Test", "A complete valid task record", [])
        loaded = MODULE.load_task(self.root, item["id"])
        self.assertEqual(loaded["title"], "Test")
        self.assertEqual(loaded["revision"], item["revision"])

    def test_load_task_rejects_a_record_that_only_looks_like_a_task_json(self):
        directory = MODULE.task_state_dir(self.root)
        task_id = "0123456789"
        (directory / f"{task_id}.json").write_text(json.dumps({
            "schema_version": 1, "id": task_id, "status": "planned", "title": "Test"
        }), encoding="utf-8")
        with self.assertRaises(MODULE.TaskStoreError):
            MODULE.load_task(self.root, task_id)

    def test_chunks_respect_telegram_message_limit(self):
        parts = MODULE.chunks("я" * 9000, limit=3900)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part) <= 3900 for part in parts))
        self.assertEqual("".join(parts), "я" * 9000)

    def test_config_requires_owner_id_and_valid_token(self):
        path = MODULE.config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 1,
            "bot_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_1234567890",
            "owner_telegram_id": 123456789,
        }), encoding="utf-8")
        os.chmod(path, 0o600)
        token, owner = MODULE.load_config(path)
        self.assertTrue(token.startswith("123456:"))
        self.assertEqual(owner, 123456789)


class TestPersistentTelegramQueue(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        self.controller = MODULE.Controller(self.root, self.api, owner_id=12345)

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        self.temp.cleanup()

    def _wait_idle(self, controller=None, timeout=3):
        controller = controller or self.controller
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with controller._queue_lock:
                thread = controller._worker_thread
                pending = any(j.get("status") in {"queued", "running"} for j in controller._jobs)
            if thread is None and not pending:
                return True
            time.sleep(0.01)
        return False

    def test_enqueue_does_not_wait_for_telegram_notification(self):
        send_entered = threading.Event()
        release_send = threading.Event()
        original_send = self.api.send
        original_execute = self.controller._execute_job

        def slow_send(chat_id, text, keyboard=None):
            send_entered.set()
            release_send.wait(2)
            return original_send(chat_id, text, keyboard)

        def blocked_execute(job):
            return 0

        self.api.send = slow_send
        self.controller._execute_job = blocked_execute
        try:
            before = time.monotonic()
            self.controller._enqueue_job("routes", 12345, None, "Сетевая проверка", {})
            self.assertLess(time.monotonic() - before, 0.2)
            self.assertTrue(send_entered.wait(1))
        finally:
            release_send.set()
            self.api.send = original_send
            self.controller._execute_job = original_execute
        self.assertTrue(self._wait_idle())

    def test_jobs_are_persisted_with_private_file_permissions(self):
        entered = threading.Event()
        release = threading.Event()
        original = self.controller._execute_job

        def blocked(job):
            entered.set()
            release.wait(2)
            return 0

        self.controller._execute_job = blocked
        try:
            job_id = self.controller._enqueue_job("routes", 12345, None, "Первая операция", {})
            self.assertTrue(entered.wait(1))
            path = self.controller.queue_path
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["jobs"][0]["id"], job_id)
            self.assertEqual(data["jobs"][0]["status"], "running")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        finally:
            release.set()
            self.controller._execute_job = original
        self.assertTrue(self._wait_idle())

    def test_enqueue_save_failure_restores_evicted_history(self):
        original = [
            {"id": f"{index:016x}", "status": "completed", "label": f"history {index}"}
            for index in range(MODULE.MAX_QUEUE_RECORDS)
        ]
        self.controller._jobs = list(original)
        with unittest.mock.patch.object(
            self.controller, "_save_job_queue_locked", side_effect=OSError("disk full"),
        ):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.controller._enqueue_job("routes", 12345, None, "Routes", {})
        self.assertEqual(self.controller._jobs, original)

    def test_jobs_execute_fifo_without_parallel_workers(self):
        first_entered = threading.Event()
        release_first = threading.Event()
        calls = []

        def execute(job):
            calls.append(job["label"])
            if job["label"] == "one":
                first_entered.set()
                release_first.wait(2)
            return 0

        self.controller._execute_job = execute
        self.controller._enqueue_job("cli", 12345, None, "one", {"args": ["doctor"], "timeout": 60, "task_id": None})
        self.assertTrue(first_entered.wait(1))
        before = time.monotonic()
        self.controller.handle_message({"text": "/start"}, 12345)
        self.assertLess(time.monotonic() - before, 0.2)
        self.assertTrue(any("AI TEAM" in message[1] for message in self.api.messages))
        self.controller._enqueue_job("cli", 12345, None, "two", {"args": ["quota"], "timeout": 30, "task_id": None})
        self.controller._enqueue_job("cli", 12345, None, "three", {"args": ["doctor", "--verbose"], "timeout": 60, "task_id": None})
        with self.controller._queue_lock:
            self.assertEqual(sum(j["status"] == "queued" for j in self.controller._jobs), 2)
        release_first.set()
        self.assertTrue(self._wait_idle())
        self.assertEqual(calls, ["one", "two", "three"])
        self.assertTrue(all(j["status"] == "completed" for j in self.controller._jobs))

    def test_duplicate_pending_operation_is_rejected(self):
        entered = threading.Event()
        release = threading.Event()

        def blocked(job):
            entered.set()
            release.wait(2)
            return 0

        self.controller._execute_job = blocked
        payload = {"args": ["execute", "0123456789"], "timeout": 3600, "task_id": "0123456789"}
        try:
            self.controller._enqueue_job("cli", 12345, None, "Codex", payload)
            self.assertTrue(entered.wait(1))
            with self.assertRaisesRegex(RuntimeError, "уже ожидает или выполняется"):
                self.controller._enqueue_job("cli", 12345, None, "Codex повторно", payload)
        finally:
            release.set()
        self.assertTrue(self._wait_idle())

    def test_shutdown_finishes_running_job_but_does_not_start_queued_jobs(self):
        entered = threading.Event()
        release = threading.Event()
        started = []

        def execute(job):
            request = job["payload"]["request"]
            started.append(request)
            if request == "first":
                entered.set()
                self.assertTrue(release.wait(2))
            return 0

        self.controller._execute_job = execute
        first_id = self.controller._enqueue_job("plan", 12345, None, "first", {"request": "first"})
        self.assertTrue(entered.wait(1))
        second_id = self.controller._enqueue_job("plan", 12345, None, "second", {"request": "second"})
        with self.controller._queue_lock:
            self.controller._queue_shutdown.set()
        release.set()
        self.controller._shutdown_queue_worker()

        states = {job["id"]: job["status"] for job in self.controller._jobs}
        self.assertEqual(states[first_id], "completed")
        self.assertEqual(states[second_id], "interrupted")
        self.assertEqual(started, ["first"])

    def test_restart_marks_running_and_queued_jobs_interrupted_without_replay(self):
        path = self.controller.queue_path
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        common = {
            "kind": "routes", "chat_id": 12345, "message_id": None,
            "payload": {}, "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        jobs = [
            dict(common, id="a" * 16, label="Была запущена", status="running"),
            dict(common, id="b" * 16, label="Ожидала запуска", status="queued"),
        ]
        path.write_text(json.dumps({"schema_version": 1, "jobs": jobs}), encoding="utf-8")
        os.chmod(path, 0o600)
        second_api = FakeAPI()
        self.controller._acquire_polling_lock()
        second = MODULE.Controller(self.root, second_api, owner_id=12345)
        # Merely constructing a competing instance must not mark an active
        # controller's jobs interrupted before it can acquire the poll lock.
        self.assertEqual([j["status"] for j in second._jobs], ["running", "queued"])
        with self.assertRaisesRegex(RuntimeError, "Другой Telegram controller"):
            second._acquire_polling_lock()
        self.controller._release_polling_lock()
        second._acquire_polling_lock()
        try:
            second._recovered_jobs = second._recover_interrupted_jobs()
        finally:
            second._release_polling_lock()
        self.assertEqual([j["status"] for j in second._jobs], ["interrupted", "interrupted"])
        self.assertEqual(len(second._recovered_jobs), 2)
        self.assertIsNone(second._worker_thread)
        self.assertTrue(all("Автоматический повтор запрещён" in j["error"] for j in second._jobs))
        third = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        self.assertEqual(third._recovered_jobs, [])
        second._notify_recovered_jobs()
        self.assertTrue(any("не повторялась автоматически" in msg[1] for msg in second_api.messages))

    def test_router_check_command_uses_persistent_queue(self):
        captured = []
        self.controller._enqueue_job = lambda *args: captured.append(args) or "d" * 16
        self.controller.handle_message({"text": "/routercheck"}, 12345)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "router-diagnose")
        self.assertEqual(captured[0][3], "Локальная диагностика Router")
        self.assertEqual(captured[0][4], {})

    def test_router_diagnostic_queue_kind_is_validated(self):
        path = self.controller.queue_path
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        job = {
            "id": "d" * 16, "kind": "router-diagnose", "chat_id": 12345,
            "message_id": None, "label": "Локальная диагностика Router", "payload": {},
            "status": "completed", "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        path.write_text(json.dumps({"schema_version": 1, "jobs": [job]}), encoding="utf-8")
        os.chmod(path, 0o600)
        restored = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        self.assertEqual(restored._jobs[0]["kind"], "router-diagnose")

    def test_corrupted_queue_fails_closed(self):
        path = self.controller.queue_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        os.chmod(path, 0o600)
        os.chmod(path.parent, 0o700)
        with self.assertRaisesRegex(RuntimeError, "повреждён"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_queue_command_displays_states(self):
        self.controller._jobs.append({
            "id": "c" * 16, "kind": "routes", "chat_id": 12345,
            "message_id": None, "label": "Тестовая операция", "payload": {},
            "status": "interrupted", "error": "Не повторять автоматически.",
        })
        self.controller._show_queue(12345)
        self.assertTrue(any("Прервано после перезапуска" in msg[1] for msg in self.api.messages))



class TestTelegramTaskBrowser(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        self.temp.cleanup()

    def _task(self, task_id, title, status, **extra):
        return {"id": task_id, "title": title, "status": status, **extra}

    def test_task_list_filters_and_paginates(self):
        items = [
            self._task(f"{index:010x}", f"Task {index}", "planning" if index < 9 else "planned")
            for index in range(18)
        ]
        text, keyboard = MODULE._render_tasks(items, status_filter="all", page=1)
        self.assertIn("Страница 2/3", text)
        actions = [button["callback_data"] for row in keyboard["inline_keyboard"] for button in row]
        self.assertIn("tasks:page:0", actions)
        self.assertNotIn("0000000000", text)
        active_text, _ = MODULE._render_tasks(items, status_filter="active")
        self.assertIn("Task 0", active_text)
        self.assertNotIn("Task 17", active_text)

    def test_task_search_matches_title_request_and_error(self):
        items = [
            self._task("0123456789", "Fix router", "plan_failed", error="429 rate limit"),
            self._task("1123456789", "Add tests", "planned", request="telegram dashboard"),
        ]
        by_error, _ = MODULE._render_tasks(items, query="429")
        by_request, _ = MODULE._render_tasks(items, query="telegram")
        by_id, _ = MODULE._render_tasks(items, query="1123456789")
        self.assertIn("Fix router", by_error)
        self.assertIn("Add tests", by_request)
        self.assertIn("Add tests", by_id)
        self.assertNotIn("Fix router", by_request)

    def test_task_detail_includes_recent_status_history(self):
        text = MODULE.task_summary({
            "id": "0123456789", "title": "Demo", "status": "interrupted",
            "active_stage": "execute", "repair_cycles": 1,
            "history": [
                {"from": "created", "to": "planning", "at": "2026-12-19T08:00:00+00:00", "revision": 1},
                {"from": "planning", "to": "planned", "at": "2026-12-19T08:01:00+00:00", "revision": 2},
            ],
        })
        self.assertIn("Текущий/прерванный этап: execute", text)
        self.assertIn("created → planning", text)
        self.assertIn("Циклы исправления: 1", text)

    def test_task_confirmation_is_one_shot_and_legacy_task_id_callback_is_rejected(self):
        store = MODULE.TaskStore(self.root)
        task = store.create("Confirm", "Bound one-shot confirmation", [])
        task["status"] = "planned"
        store.save(task)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.handle_callback(
            {"id": "ask", "data": f"ask:exec:{task['id']}", "message": {"message_id": 7}},
            12345,
        )
        keyboard = controller.api.messages[-1][2]
        confirmation_data = keyboard["inline_keyboard"][0][0]["callback_data"]
        token = confirmation_data.split(":", 2)[2]
        self.assertNotEqual(token, task["id"])

        with (
            unittest.mock.patch.object(MODULE, "is_agent_paused", return_value=False),
            unittest.mock.patch.object(controller, "_perform", return_value=0) as perform,
        ):
            controller.handle_callback(
                {"id": "confirm", "data": f"yes:exec:{token}", "message": {"message_id": 7}},
                12345,
            )
            controller.handle_callback(
                {"id": "replay", "data": f"yes:exec:{token}", "message": {"message_id": 7}},
                12345,
            )
            controller.handle_callback(
                {"id": "legacy", "data": f"yes:exec:{task['id']}", "message": {"message_id": 7}},
                12345,
            )
        perform.assert_called_once()
        self.assertTrue(any("уже использовано" in msg[1].lower() for msg in controller.api.messages))

    def test_task_confirmation_expires_when_task_revision_changes(self):
        store = MODULE.TaskStore(self.root)
        task = store.create("Confirm", "Invalidate old button", [])
        task["status"] = "planned"
        store.save(task)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.handle_callback(
            {"id": "ask", "data": f"ask:exec:{task['id']}", "message": {"message_id": 8}},
            12345,
        )
        token = controller.api.messages[-1][2]["inline_keyboard"][0][0]["callback_data"].split(":", 2)[2]
        changed = store.load(task["id"])
        changed["title"] = "Updated after confirmation"
        store.save(changed)

        with (
            unittest.mock.patch.object(MODULE, "is_agent_paused", return_value=False),
            unittest.mock.patch.object(controller, "_perform") as perform,
        ):
            controller.handle_callback(
                {"id": "stale", "data": f"yes:exec:{token}", "message": {"message_id": 8}},
                12345,
            )
        perform.assert_not_called()
        self.assertTrue(any("состояние задачи изменилось" in msg[1].lower() for msg in controller.api.messages))

    def test_cancel_marks_safe_task_cancelled(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Demo", "Test cancellation", [])
        item["status"] = "planned"
        store.save(item)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._cancel_task(12345, None, item["id"])
        self.assertEqual(store.load(item["id"])["status"], "cancelled")

    def test_cancel_refuses_active_task_state(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Demo", "Do not interrupt", [])
        item["status"] = "executing"
        store.save(item)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        with self.assertRaisesRegex(RuntimeError, "отменить"):
            controller._cancel_task(12345, None, item["id"])



    def test_telegram_cancel_does_not_overwrite_a_concurrent_orchestrator_update(self):
        store = MODULE.TaskStore(self.root)
        task = store.create("Demo", "Parallel writer test", [])
        task["status"] = "planned"
        store.save(task)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        original_save = MODULE.TaskStore.save
        raced = {"done": False}

        def orchestrator_wins(store_instance, item):
            if not raced["done"]:
                raced["done"] = True
                orchestrator_store = MODULE.TaskStore(self.root)
                latest = orchestrator_store.load(task["id"])
                latest["title"] = "Updated by orchestrator"
                original_save(orchestrator_store, latest)
            return original_save(store_instance, item)

        controller.handle_callback(
            {"id": "ask", "data": f"ask:cancel:{task['id']}", "message": {"message_id": 77}},
            12345,
        )
        keyboard = controller.api.messages[-1][2]
        token = keyboard["inline_keyboard"][0][0]["callback_data"].split(":", 2)[2]
        with unittest.mock.patch.object(MODULE.TaskStore, "save", new=orchestrator_wins):
            controller.handle_callback(
                {"id": "callback", "data": f"yes:cancel:{token}", "message": {"message_id": 77}},
                12345,
            )

        latest = store.load(task["id"])
        self.assertEqual(latest["title"], "Updated by orchestrator")
        self.assertEqual(latest["status"], "planned")
        self.assertTrue(any("изменена параллельно" in msg[1].lower() for msg in controller.api.messages))

    def test_task_delete_uses_revision_checked_task_store_api(self):
        store = MODULE.TaskStore(self.root)
        task = store.create("Demo", "Safe delete test", [])
        task["status"] = "planned"
        store.save(task)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._delete_task(12345, task["id"])
        with self.assertRaises(MODULE.TaskStoreError):
            store.load(task["id"])

    def test_search_prompt_does_not_consume_the_next_message_as_a_new_task(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._new_task(12345)
        self.assertTrue(controller.pending_new_task)
        controller.handle_message({"text": "/search"}, 12345)
        self.assertFalse(controller.pending_new_task)
        self.assertTrue(controller.pending_task_search)
        controller.handle_message({"text": "some search term"}, 12345)
        self.assertFalse(controller.pending_task_search)
        self.assertEqual(controller.task_search, "some search term")

    def test_opening_new_task_clears_pending_search(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.pending_task_search = True
        controller._new_task(12345)
        self.assertFalse(controller.pending_task_search)
        self.assertTrue(controller.pending_new_task)


    def test_pause_request_is_persisted_without_changing_active_status(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Pause demo", "Pause at a boundary", [], auto_pipeline=True)
        item["status"] = "executing"
        item["active_stage"] = "execute"
        store.save(item)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._pause_task(12345, None, item["id"])
        latest = store.load(item["id"])
        self.assertTrue(latest["pause_requested"])
        self.assertEqual(latest["status"], "executing")
        self.assertIn("не прерывается", controller.api.messages[-1][1])

    def test_resume_refuses_while_pause_is_waiting_for_active_stage(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Pause demo", "Wait for current provider call", [])
        item["status"] = "executing"
        store.save(item)
        store.set_pause_requested(item["id"], True, expected_revision=item["revision"])
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        with self.assertRaisesRegex(RuntimeError, "ожидает завершения"):
            controller._resume_task(12345, None, item["id"])

    def test_checkpointed_pause_enqueues_resume_for_next_role(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Pause demo", "Continue after execute", [], auto_pipeline=True)
        item["status"] = "executed"
        item["pause_requested"] = True
        store.save(item)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        captured = []
        controller._perform = lambda *args, **kwargs: captured.append((args, kwargs))
        controller._resume_task(12345, None, item["id"])
        self.assertEqual(captured[0][0][3:5], ("resume", item["id"]))
        self.assertEqual(captured[0][1]["agent_role"], "reviewer")

    def test_retry_queues_the_failed_task_again_with_matching_role(self):
        store = MODULE.TaskStore(self.root)
        item = store.create("Retry demo", "Retry review", [])
        item["status"] = "review_failed"
        store.save(item)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        captured = []
        controller._perform = lambda *args, **kwargs: captured.append((args, kwargs))
        controller._retry_task(12345, None, item["id"])
        self.assertEqual(captured[0][0][3:5], ("retry", item["id"]))
        self.assertEqual(captured[0][1]["agent_role"], "reviewer")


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
        callbacks = [button["callback_data"] for row in keyboard["inline_keyboard"] for button in row]
        self.assertIn(f"logs:{item['id']}:execution:1", callbacks)
        self.assertIn(f"task:{item['id']}", callbacks)

    def test_task_logs_redact_secret_like_output(self):
        directory = MODULE.task_state_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "0123456789.json"
        path.write_text(json.dumps({
            "schema_version": 1,
            "id": "0123456789",
            "title": "Secret test",
            "request": "Test safe report content",
            "status": "reviewed",
            "review_report": "token sk-12345678901234567890",
        }), encoding="utf-8")
        os.chmod(path, 0o600)
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._show_task_logs(12345, None, "0123456789", "review")
        self.assertNotIn("sk-12345678901234567890", controller.api.messages[-1][1])
        self.assertIn("[секрет скрыт]", controller.api.messages[-1][1])


    def test_dashboard_does_not_treat_legacy_runtime_snapshot_as_autonomy_state(self):
        from ai_team.runtime_monitor import _process_start_token
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        store = MODULE.TaskStore(self.root)
        item = store.create(
            "Live task", "Show actual worker stage", [],
            auto_pipeline=True, isolate=True,
        )
        item["status"] = "executing"
        item["active_stage"] = "execute"
        store.save(item)
        pid = os.getpid()
        controller.monitor.update_runtime(
            state="running",
            pid=pid,
            pid_start_token=_process_start_token(pid),
            worker_count=1,
            active_task_ids=[item["id"]],
        )

        controller._show_dashboard(12345)
        text = controller.api.messages[-1][1]
        self.assertIn("Supervisor: ⚪ не запущен", text)
        self.assertNotIn("Автономная система:", text)
        self.assertNotIn("Workers: 1 / 2", text)
        self.assertIn("coder/execute", text)
        self.assertIn(item["id"], text)

    def test_worker_recovery_events_notify_owner_once(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.events.emit(
            "worker.hung", task_id="0123456789",
            payload={"stage": "execute", "age_seconds": 1200},
        )
        controller.events.emit(
            "worker.recovered", task_id="0123456789",
            payload={"reason": "task_lock_free_owner_dead"},
        )
        controller.events.emit(
            "dispatcher.stalled", payload={"heartbeat_age_seconds": 180},
        )
        controller._poll_system_events()
        self.assertEqual(len(controller.api.messages), 1)
        text = controller.api.messages[0][1]
        self.assertIn("worker.hung", text)
        self.assertIn("worker.recovered", text)
        self.assertIn("dispatcher.stalled", text)
        # cursor: a second poll must not re-notify (single-shot per event)
        controller._poll_system_events()
        self.assertEqual(len(controller.api.messages), 1)

    def test_dashboard_shows_worker_registry_and_pending_recovery(self):
        from ai_team.runtime_monitor import _process_start_token
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        store = MODULE.TaskStore(self.root)
        item = store.create(
            "Pending recovery", "Owner died before finishing", [],
            auto_pipeline=True, isolate=True,
        )
        item["status"] = "executing"
        item["active_stage"] = "execute"
        store.save(item)
        controller.monitor.upsert_worker({
            "kind": "cli", "task_id": item["id"], "pid": os.getpid(),
            "start_token": _process_start_token(os.getpid()),
            "heartbeat_at": MODULE.utc_now() if hasattr(MODULE, "utc_now")
            else __import__("ai_team.runtime_monitor", fromlist=["utc_now"]).utc_now(),
            "started_at": __import__("ai_team.runtime_monitor", fromlist=["utc_now"]).utc_now(),
            "stage": "execute", "lock_held": False,
        })
        controller._show_dashboard(12345)
        text = controller.api.messages[-1][1]
        self.assertIn("Дополнительная диагностика старого RuntimeMonitor", text)
        self.assertIn("Воркеры:", text)
        self.assertIn("cli", text)
        self.assertIn("Ожидают восстановления", text)
        self.assertIn(item["id"], text)
        # no secret material ever appears in the dashboard
        self.assertNotIn("sk-", text)

    def test_dashboard_shows_vision_status_without_secrets(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._show_dashboard(12345)
        text = controller.api.messages[-1][1]
        self.assertIn("Vision:", text)
        self.assertTrue(any(
            label in text
            for label in ("READY", "NOT_CONFIGURED", "VISION_UNAVAILABLE")
        ), text)
        self.assertNotIn("sk-", text)
        self.assertNotIn("api_key=", text)

    def test_autonomy_view_uses_supervisor_state_and_only_safe_navigation(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        status = {
            "desired": "running",
            "supervisor": {"alive": True, "pid": 1234},
            "components": {
                "dispatcher": {
                    "alive": True, "status": "running",
                    "heartbeat_age_seconds": 1.2, "restart_count": 0,
                },
                "telegram": {
                    "alive": True, "status": "running",
                    "heartbeat_age_seconds": 2.0, "restart_count": 0,
                },
            },
            "tasks": {"queue": 1, "running": 2, "paused": 0, "attention": 0},
            "active_processes": 3,
            "intervention_required": False,
        }
        with unittest.mock.patch.object(MODULE, "collect_autonomy_status", return_value=status):
            controller._show_autonomy(12345)

        message = controller.api.messages[-1]
        text, keyboard = message[1], message[2]
        self.assertIn("AUTONOMY 3.0", text)
        self.assertIn("Supervisor: 🟢 работает (PID 1234)", text)
        self.assertIn("Диспетчер: 🟢 running, heartbeat 1.2 с назад", text)
        self.assertIn("Telegram: 🟢 running, heartbeat 2 с назад", text)
        self.assertNotIn("never_started", text)
        self.assertNotIn("Workers:", text)
        self.assertIn("ai-team-service start | stop | restart", text)

        callbacks = [
            button["callback_data"]
            for row in keyboard["inline_keyboard"]
            for button in row
        ]
        self.assertTrue(callbacks)
        self.assertFalse(any(value.startswith("autonomy:") for value in callbacks))
        self.assertIn("home:autonomy", callbacks)

    def test_legacy_autonomy_callbacks_cannot_change_controls_or_start_watch_all(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        before = controller.monitor.read_control()

        with unittest.mock.patch.object(MODULE.subprocess, "Popen") as popen:
            for data in (
                "autonomy:workers:4",
                "autonomy:confirm:start",
                "autonomy:set:enabled:0",
                "autonomy:confirm:stop",
            ):
                controller.handle_callback(
                    {"id": "callback", "data": data,
                     "message": {"message_id": 88}},
                    12345,
                )
            popen.assert_not_called()

        self.assertEqual(controller.monitor.read_control(), before)
        messages = "\n".join(message[1] for message in controller.api.messages)
        self.assertIn("Старые команды управления watch-all отключены", messages)

    def test_event_notifications_are_grouped_and_cursor_prevents_duplicates(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.events.emit(
            "task.failed", task_id="0123456789",
            payload={"title": "Broken task", "error": "network unavailable"},
        )
        controller.events.emit(
            "task.completed", task_id="1123456789",
            payload={"title": "Finished task"},
        )
        controller._poll_system_events()
        self.assertEqual(len(controller.api.messages), 1)
        text = controller.api.messages[0][1]
        self.assertIn("Broken task", text)
        self.assertIn("Finished task", text)
        saved_cursor = controller.events.load_cursor()
        self.assertGreater(saved_cursor, 0)

        controller._poll_system_events()
        self.assertEqual(len(controller.api.messages), 1)
        self.assertEqual(controller.events.load_cursor(), saved_cursor)

    def test_failed_event_notification_does_not_advance_durable_cursor(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.events.emit(
            "task.failed", task_id="0123456789",
            payload={"title": "Delivery retry", "error": "temporary Telegram failure"},
        )
        with unittest.mock.patch.object(controller.api, "send", side_effect=RuntimeError("send failed")):
            with self.assertRaisesRegex(RuntimeError, "send failed"):
                controller._poll_system_events()
        self.assertEqual(controller.events.load_cursor(), 0)
        self.assertEqual(controller.event_cursor, 0)

        controller._poll_system_events()
        self.assertEqual(len(controller.api.messages), 1)
        self.assertGreater(controller.events.load_cursor(), 0)

    def test_notification_batches_leave_unhandled_events_for_next_poll(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        for index in range(7):
            controller.events.emit(
                "task.failed",
                task_id=f"{index:010x}",
                payload={"title": f"Failed task {index}", "error": "test failure"},
            )

        controller._poll_system_events()
        self.assertEqual(1, len(controller.api.messages))
        self.assertIn("Failed task 0", controller.api.messages[0][1])
        self.assertIn("Failed task 5", controller.api.messages[0][1])
        self.assertNotIn("Failed task 6", controller.api.messages[0][1])
        first_cursor = controller.events.load_cursor()
        self.assertEqual(6, first_cursor)

        controller._poll_system_events()
        self.assertEqual(2, len(controller.api.messages))
        self.assertIn("Failed task 6", controller.api.messages[1][1])
        self.assertEqual(7, controller.events.load_cursor())

    def test_event_history_view_filters_by_task(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.events.emit(
            "task.stage_started", task_id="0123456789",
            payload={"title": "Task one", "stage": "execute"},
        )
        controller.events.emit(
            "task.failed", task_id="1123456789",
            payload={"title": "Task two", "error": "failed"},
        )
        controller._show_events(12345, task_id="0123456789")
        text = controller.api.messages[-1][1]
        self.assertIn("task.stage_started", text)
        self.assertNotIn("task.failed", text)



class TestMemoryAndSettingsSections(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        self.controller = MODULE.Controller(self.root, self.api, owner_id=12345)

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.temp.cleanup()

    def _store(self):
        from ai_team.project_memory import ProjectMemoryStore
        return ProjectMemoryStore(self.root)

    def test_memory_page_lists_pending_with_approval_actions(self):
        record, created = self._store().add(
            "conventions", "Запускай pytest перед отправкой ветки", source="review"
        )
        self.assertTrue(created)
        self.controller._show_memory(12345)
        text, keyboard = self.api.messages[-1][1], self.api.messages[-1][2]["inline_keyboard"]
        self.assertIn("Ожидают подтверждения: 1", text)
        self.assertIn("Запускай pytest", text)
        callbacks = {button["callback_data"] for row in keyboard for button in row}
        self.assertIn(f"memory:approve:{record['id']}", callbacks)
        self.assertIn(f"memory:reject:{record['id']}", callbacks)
        self.assertIn("memory:context", callbacks)

    def test_memory_approve_callback_transitions_record_and_refreshes(self):
        record, _ = self._store().add("decisions", "Использовать free-only маршруты", source="review")
        self.controller.handle_callback(
            {"id": "cb", "data": f"memory:approve:{record['id']}",
             "message": {"message_id": 5}}, 12345
        )
        pending = self._store().list_pending()
        self.assertEqual(pending, [])
        approved = self._store().search("", statuses=("approved",), limit=10)
        self.assertEqual([item["id"] for item in approved], [record["id"]])
        # The refreshed page no longer offers approval buttons for the record.
        text = self.api.messages[-1][1]
        self.assertIn("Ожидают подтверждения: 0", text)

    def test_memory_reject_callback_keeps_record_out_of_context(self):
        record, _ = self._store().add("known_issues", "Секретный черновик не хранить", source="review")
        self.controller.handle_callback(
            {"id": "cb", "data": f"memory:reject:{record['id']}",
             "message": {"message_id": 5}}, 12345
        )
        self.assertEqual(self._store().list_pending(), [])
        self.assertEqual(self._store().search("", statuses=("approved",), limit=10), [])
        self.controller._show_memory_context(12345)
        self.assertNotIn("Секретный черновик", self.api.messages[-1][1])

    def test_memory_context_shows_only_approved_records(self):
        approved, _ = self._store().add("architecture", "Плагин локальный индекс", source="review")
        pending, _ = self._store().add("architecture", "Черновик ещё не одобрен", source="review")
        self._store().approve(approved["id"])
        self.controller._show_memory_context(12345)
        text = self.api.messages[-1][1]
        self.assertIn("Плагин локальный индекс", text)
        self.assertNotIn("Черновик ещё не одобрен", text)

    def test_settings_page_reports_real_project_configuration(self):
        policy_dir = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team"
        policy_dir.mkdir(parents=True, exist_ok=True)
        (policy_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": [
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            ]},
        }), encoding="utf-8")
        (policy_dir / "router.json").write_text(json.dumps({
            "schema_version": 1,
            "roles": {"planner": []},
            "paid_roles": [],
            "limits": {"max_output_tokens": 1200, "timeout_seconds": 60},
        }), encoding="utf-8")
        self.controller._show_settings(12345)
        text, keyboard = self.api.messages[-1][1], self.api.messages[-1][2]["inline_keyboard"]
        self.assertIn(str(self.root), text)
        self.assertIn("Owner chat ID: 12345", text)
        self.assertIn("planner: 1", text)
        self.assertIn("Платные роли router: не разрешены", text)
        callbacks = {button["callback_data"] for row in keyboard for button in row}
        self.assertIn("home:models", callbacks)
        self.assertIn("home:memory", callbacks)

    def test_home_sections_dispatch_to_real_pages(self):
        with unittest.mock.patch.object(self.controller, "_show_models") as models, \
             unittest.mock.patch.object(self.controller, "_show_memory") as memory, \
             unittest.mock.patch.object(self.controller, "_show_settings") as settings:
            self.controller.handle_callback(
                {"id": "cb", "data": "home:models", "message": {"message_id": 5}}, 12345)
            self.controller.handle_callback(
                {"id": "cb", "data": "home:memory", "message": {"message_id": 5}}, 12345)
            self.controller.handle_callback(
                {"id": "cb", "data": "home:settings", "message": {"message_id": 5}}, 12345)
        models.assert_called_once_with(12345, 5)
        memory.assert_called_once_with(12345, 5)
        settings.assert_called_once_with(12345, 5)


class TestBotCommandsAndRegistryDisplay(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        self.controller = MODULE.Controller(self.root, self.api, owner_id=12345)

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.temp.cleanup()

    def test_every_menu_command_has_a_real_handler(self):
        # Advertised commands must dispatch without hitting the
        # unknown-command fallback; jobs are stubbed so no CLI runs.
        with unittest.mock.patch.object(MODULE.Controller, "_perform"), \
             unittest.mock.patch.object(MODULE.Controller, "_enqueue_job"):
            for command, _description in MODULE.BOT_COMMANDS:
                with self.subTest(command=command):
                    self.api.messages.clear()
                    self.controller.handle_message({"text": "/" + command}, 12345)
                    fallbacks = [
                        text for _chat, text, _kb in self.api.messages
                        if text.startswith("Команды: /start")
                    ]
                    self.assertEqual(fallbacks, [], f"/{command} не имеет обработчика")

    def test_menu_includes_help_models_and_list(self):
        names = {command for command, _description in MODULE.BOT_COMMANDS}
        self.assertTrue({"help", "models", "list"} <= names, names)
        # Sanity check: the fallback still exists for unknown commands.
        self.controller.handle_message({"text": "/definitely-unknown"}, 12345)
        self.assertTrue(
            any(text.startswith("Команды: /start") for _c, text, _k in self.api.messages)
        )

    def test_models_menu_uses_provider_registry_public_fields(self):
        from types import SimpleNamespace
        router = SimpleNamespace(
            ROLES=("planner",),
            PROVIDERS={"gemini": {"key": "GEMINI_API_KEY", "label": "Gemini"}},
            recent_route_audit=lambda limit: [],
        )
        config = {"roles": {"planner": [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}]}}
        policy = {"router_free_routes": {"planner": [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
        ]}}
        fake_registry = SimpleNamespace(providers=lambda *, include_disabled=True: [
            {"id": "paid-acme", "label": "Paid Acme", "billing_type": "paid",
             "allow_paid": False, "enabled": True},
            {"id": "paid-allowed", "label": "Paid Allowed", "billing_type": "paid",
             "allow_paid": True, "enabled": True},
            {"id": "free-acme", "label": "Free Acme", "billing_type": "free",
             "allow_paid": False, "enabled": True},
        ])
        with unittest.mock.patch.object(
            self.controller, "_load_model_context",
            return_value=(router, config, policy, {"GEMINI_API_KEY": "dummy"}),
        ), unittest.mock.patch(
            "ai_team.provider_platform.ProviderRegistry", return_value=fake_registry
        ):
            self.controller._show_models(12345)
        text = self.api.messages[-1][1]
        self.assertIn("paid-acme — запрещён", text)
        self.assertIn("paid-allowed — разрешён", text)
        # Free catalogue providers are not part of the paid section.
        self.assertNotIn("free-acme", text)


class TestDurableInbox(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        self.controller = MODULE.Controller(self.root, self.api, owner_id=12345)

    def tearDown(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.temp.cleanup()

    @staticmethod
    def _update(update_id, text="/help"):
        return {
            "update_id": update_id,
            "message": {
                "text": text,
                "from": {"id": 12345},
                "chat": {"id": 12345, "type": "private"},
            },
        }

    def test_stop_during_long_poll_does_not_start_returned_updates(self):
        stop_flag = Path(os.environ["XDG_STATE_HOME"]) / "ai-team" / "telegram-controller" / "stop_requested"

        def fake_call(method, _payload=None, timeout=30):
            if method == "getUpdates":
                stop_flag.parent.mkdir(parents=True, exist_ok=True)
                stop_flag.write_text("stop", encoding="utf-8")
                return [self._update(909, text="/help")]
            return {}

        original_shutdown = self.controller._shutdown_queue_worker

        def assert_queue_was_closed_before_join():
            self.assertTrue(self.controller._queue_shutdown.is_set())
            original_shutdown()

        with (
            unittest.mock.patch.object(self.api, "call", side_effect=fake_call),
            unittest.mock.patch.object(
                self.controller, "_shutdown_queue_worker",
                side_effect=assert_queue_was_closed_before_join,
            ),
        ):
            self.controller.run()
        self.assertEqual(self.controller._inbox, {})
        self.assertEqual(self.controller.offset, 0)
        self.assertFalse(stop_flag.exists())

    def test_run_releases_polling_lock_on_shutdown_or_error(self):
        with unittest.mock.patch.object(self.controller, "_run_locked", side_effect=RuntimeError("stop")):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.controller.run()
        second = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        second._acquire_polling_lock()
        second._release_polling_lock()

    def test_polling_lock_prevents_two_controller_instances(self):
        self.controller._acquire_polling_lock()
        self.addCleanup(self.controller._release_polling_lock)
        second = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

        with self.assertRaisesRegex(RuntimeError, "Другой Telegram controller"):
            second._acquire_polling_lock()

        lock_path = self.controller.offset_path.parent / "polling.lock"
        self.assertEqual(lock_path.stat().st_mode & 0o777, 0o600)
        self.controller._release_polling_lock()
        second._acquire_polling_lock()
        second._release_polling_lock()

    def test_updates_without_a_real_integer_id_are_rejected_before_processing(self):
        for invalid_id in (None, True, -1, "101", 10**20):
            with self.subTest(update_id=invalid_id):
                update = self._update(101)
                if invalid_id is None:
                    update.pop("update_id")
                else:
                    update["update_id"] = invalid_id
                with self.assertRaisesRegex(RuntimeError, "valid integer update_id"):
                    self.controller._ingest_update(update)
        self.assertEqual(self.controller.offset, 0)
        self.assertEqual(self.controller._inbox, {})
        self.assertEqual(self.api.messages, [])

    def test_boolean_offset_value_fails_closed_instead_of_resetting(self):
        self.controller.offset_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.controller.offset_path.parent, 0o700)
        self.controller.offset_path.write_text('{"next_offset": true}', encoding="utf-8")
        os.chmod(self.controller.offset_path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "некорректную схему"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        self.assertEqual(self.controller.offset_path.read_text(encoding="utf-8"), '{"next_offset": true}')

    def test_corrupt_offset_fails_closed_without_overwrite(self):
        self.controller.offset_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.controller.offset_path.parent, 0o700)
        self.controller.offset_path.write_text("{broken", encoding="utf-8")
        os.chmod(self.controller.offset_path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "повреждён"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        self.assertEqual(self.controller.offset_path.read_text(encoding="utf-8"), "{broken")

    def test_symlink_offset_is_rejected(self):
        self.controller.offset_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.controller.offset_path.parent, 0o700)
        target = Path(self.temp.name) / "real-offset.json"
        target.write_text('{"next_offset": 99}', encoding="utf-8")
        self.controller.offset_path.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "не должен быть symlink"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_symlink_offset_parent_is_rejected(self):
        parent = self.controller.offset_path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        moved = parent.with_name(parent.name + "-saved")
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "каталог offset.*symlink"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_stale_redelivery_after_inbox_eviction_cannot_replay_or_regress_offset(self):
        self.controller._save_offset(900)
        self.controller._ingest_update(self._update(899, text="/help"))
        self.assertEqual(self.controller.offset, 900)
        self.assertEqual(json.loads(self.controller.offset_path.read_text(encoding="utf-8")), {
            "next_offset": 900,
        })
        self.assertNotIn("899", self.controller._inbox)
        self.assertEqual(self.api.messages, [])
        with self.assertRaisesRegex(RuntimeError, "Некорректное значение offset"):
            self.controller._save_offset(True)
        self.assertEqual(self.controller.offset, 900)

    def test_update_is_processed_once_and_redelivery_is_deduplicated(self):
        update = self._update(101)
        self.controller._ingest_update(update)
        record = self.controller._inbox["101"]
        self.assertEqual(record["status"], "processed")
        self.assertEqual(self.controller.offset, 102)
        first_count = len(self.api.messages)
        self.assertGreater(first_count, 0)
        # Telegram redelivers the same update: it must not run twice.
        self.controller._ingest_update(update)
        self.assertEqual(len(self.api.messages), first_count)
        self.assertEqual(self.controller._inbox["101"]["status"], "processed")

    def test_inbox_receipt_write_failure_does_not_advance_offset_or_poison_memory(self):
        update = self._update(201)
        with unittest.mock.patch.object(self.controller, "_save_inbox", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                self.controller._ingest_update(update)
        self.assertEqual(self.controller._inbox, {})
        self.assertEqual(self.controller.offset, 0)
        self.assertFalse(self.controller.inbox_path.exists())

        # A redelivery can now persist a genuine receipt before offset advance.
        self.controller._ingest_update(update)
        self.assertEqual(self.controller.offset, 202)
        self.assertEqual(self.controller._inbox["201"]["status"], "processed")

    def test_inbox_status_write_failure_restores_last_durable_state(self):
        update = self._update(202)
        self.controller._inbox_put("202", "received", update=update)
        with unittest.mock.patch.object(self.controller, "_save_inbox", side_effect=OSError("disk unavailable")):
            with self.assertRaisesRegex(OSError, "disk unavailable"):
                self.controller._run_inbox_update("202")
        self.assertEqual(self.controller._inbox["202"]["status"], "received")
        self.assertEqual(self.api.messages, [])

    def test_received_record_is_replayed_after_restart(self):
        # Crash window: receipt persisted, offset advanced, handler never ran.
        update = self._update(202)
        self.controller._inbox_put("202", "received", update=update)
        self.controller._save_offset(203)
        # Restart: a fresh controller loads the same state directory.
        api = FakeAPI()
        restarted = MODULE.Controller(self.root, api, owner_id=12345)
        replays, interrupted = restarted._recover_inbox()
        self.assertEqual([item["update_id"] for item in replays], ["202"])
        self.assertEqual(interrupted, [])
        for record in replays:
            restarted._run_inbox_update(str(record["update_id"]))
        self.assertEqual(restarted._inbox["202"]["status"], "processed")
        self.assertGreater(len(api.messages), 0)

    def test_queued_record_becomes_interrupted_and_requires_explicit_retry(self):
        update = self._update(303, text="/models")
        self.controller._inbox_put("303", "queued", update=update)
        api = FakeAPI()
        restarted = MODULE.Controller(self.root, api, owner_id=12345)
        replays, interrupted = restarted._recover_inbox()
        self.assertEqual(replays, [])
        self.assertEqual([item["update_id"] for item in interrupted], ["303"])
        # The uncertain update was NOT executed automatically.
        self.assertEqual(restarted._inbox["303"]["status"], "interrupted")
        self.assertEqual(len(api.messages), 0)
        # Explicit owner retry executes it exactly once.
        restarted.handle_callback(
            {"id": "cb", "data": "inbox:retry:303", "message": {"message_id": 9}}, 12345
        )
        self.assertEqual(restarted._inbox["303"]["status"], "processed")
        self.assertGreater(len(api.messages), 0)

    def test_failed_handler_is_recorded_and_not_auto_replayed(self):
        update = self._update(404)
        with unittest.mock.patch.object(
            MODULE.Controller, "handle_message", side_effect=RuntimeError("boom")
        ):
            with self.assertRaises(RuntimeError):
                self.controller._ingest_update(update)
        self.assertEqual(self.controller._inbox["404"]["status"], "failed")
        self.assertIn("boom", self.controller._inbox["404"].get("error", ""))
        api = FakeAPI()
        restarted = MODULE.Controller(self.root, api, owner_id=12345)
        replays, interrupted = restarted._recover_inbox()
        self.assertEqual(replays, [])
        self.assertEqual(interrupted, [])
        self.assertEqual(restarted._inbox["404"]["status"], "failed")

    def test_unauthorized_update_advances_offset_without_inbox_record(self):
        update = {
            "update_id": 505,
            "message": {
                "text": "/help",
                "from": {"id": 54321},
                "chat": {"id": 54321, "type": "private"},
            },
        }
        self.controller._ingest_update(update)
        self.assertEqual(self.controller.offset, 506)
        self.assertNotIn("505", self.controller._inbox)
        self.assertEqual(self.api.messages, [])

    def test_inbox_file_is_private_and_corrupt_state_fails_closed(self):
        update = self._update(606)
        self.controller._ingest_update(update)
        path = self.controller.inbox_path
        self.assertTrue(path.is_file())
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_text("{broken", encoding="utf-8")
        if os.name == "posix":
            os.chmod(path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "повреждён"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_inbox_rejects_malformed_records_instead_of_dropping_dedup_state(self):
        path = self.controller.inbox_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        path.write_text(json.dumps({
            "schema_version": MODULE.INBOX_SCHEMA_VERSION,
            "records": {
                "808": {
                    "update_id": "808",
                    "update": self._update(809),
                    "status": "processed",
                    "created_at": "now",
                    "updated_at": "now",
                },
            },
        }), encoding="utf-8")
        os.chmod(path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "без потери dedup state"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        self.assertIn('"808"', path.read_text(encoding="utf-8"))

    def test_inbox_rejects_symlinked_parent_directory(self):
        parent = self.controller.inbox_path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        moved = parent.with_name(parent.name + "-saved")
        parent.rename(moved)
        parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "не должен быть symlink"):
            self.controller._load_inbox()

    def test_inbox_rejects_excess_active_records_instead_of_growing_unbounded(self):
        self.controller._inbox = {
            str(index): {
                "update_id": str(index),
                "update": self._update(index),
                "status": "queued",
                "created_at": "now",
                "updated_at": "now",
            }
            for index in range(MODULE.INBOX_MAX_RECORDS + 1)
        }
        with self.assertRaisesRegex(RuntimeError, "Лимит inbox достигнут"):
            self.controller._save_inbox()
        self.assertEqual(len(self.controller._inbox), MODULE.INBOX_MAX_RECORDS + 1)

    def test_poll_retry_wait_is_interruptible_by_service_stop(self):
        stop_flag = Path(os.environ["XDG_STATE_HOME"]) / "ai-team" / "telegram-controller" / "stop_requested"

        def create_stop_request(_delay):
            stop_flag.parent.mkdir(parents=True, exist_ok=True)
            stop_flag.write_text("stop", encoding="utf-8")

        fake_clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=create_stop_request)
        with unittest.mock.patch.object(MODULE, "time", fake_clock):
            self.assertTrue(self.controller._wait_for_retry(120.0))
        self.assertFalse(stop_flag.exists())

    def test_poll_retry_delay_honors_retry_after_and_caps_backoff(self):
        error = RuntimeError("HTTP 429")
        error.retry_after = 7
        self.assertEqual(MODULE.Controller._poll_retry_delay(error, 1), 7.0)
        error.retry_after = 9999
        self.assertEqual(MODULE.Controller._poll_retry_delay(error, 1), 180.0)
        plain = RuntimeError("network")
        first = MODULE.Controller._poll_retry_delay(plain, 1)
        self.assertGreaterEqual(first, 2.0)
        self.assertLess(first, 3.0)
        late = MODULE.Controller._poll_retry_delay(plain, 10)
        self.assertGreaterEqual(late, 60.0)
        self.assertLess(late, 66.0)

    def test_queue_view_lists_unfinished_inbox_records_with_retry(self):
        update = self._update(707, text="/tasks")
        self.controller._inbox_put("707", "interrupted", update=update,
                                   error="Обработка была прервана перезапуском.")
        self.controller._show_queue(12345)
        text, keyboard = self.api.messages[-1][1], self.api.messages[-1][2]["inline_keyboard"]
        self.assertIn("Inbox входящих команд", text)
        self.assertIn("update 707", text)
        callbacks = {button["callback_data"] for row in keyboard for button in row}
        self.assertIn("inbox:retry:707", callbacks)


class TestRepositoryUI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        self.addCleanup(self._restore_env)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        from ai_team.telegram_controller import Controller
        self.controller = Controller(self.root, self.api, owner_id=77)

    def _restore_env(self):
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config

    def _callback(self, data: str):
        self.controller.handle_callback(
            {"id": "cb1", "data": data, "message": {"message_id": 5}}, 77)

    def _texts(self):
        return [item[1] for item in self.api.messages]

    def _add_repo(self, remote="https://github.com/zigzag523/ai-team"):
        from ai_team.project_registry import add_project, slug_for
        local = Path(self.temp.name) / "ws" / slug_for(remote)
        return add_project(remote, local)

    def test_main_keyboard_has_repositories_button(self):
        from ai_team.telegram_controller import main_keyboard
        callbacks = [button["callback_data"]
                     for row in main_keyboard()["inline_keyboard"]
                     for button in row]
        self.assertIn("home:repos", callbacks)

    def test_repos_menu_empty_state(self):
        self._callback("home:repos")
        text = self._texts()[-1]
        self.assertIn("Пока не подключено", text)
        keyboard = self.api.messages[-1][2]
        callbacks = [b["callback_data"] for r in keyboard["inline_keyboard"] for b in r]
        self.assertIn("repos:add", callbacks)
        self.assertIn("home:menu", callbacks)

    def test_repo_add_flow_enqueues_clone_job(self):
        self._callback("repos:add")
        self.assertTrue(self.controller.pending_repo_add)
        self.assertIn("gh auth login", self._texts()[-1])
        self.controller.handle_message({"text": "zigzag523/ai-team"}, 77)
        self.assertFalse(self.controller.pending_repo_add)
        with self.controller._queue_lock:
            jobs = [dict(item) for item in self.controller._jobs]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["kind"], "repo")
        self.assertEqual(jobs[0]["payload"]["remote"],
                         "https://github.com/zigzag523/ai-team")
        # Round-trip through the on-disk validator.
        with self.controller._queue_lock:
            self.controller._save_job_queue_locked()
        from ai_team.telegram_controller import Controller
        reloaded = Controller(self.root, FakeAPI(), owner_id=77)
        self.assertEqual(len(reloaded._jobs), 1)

    def test_connect_repo_reports_missing_gh_auth(self):
        from ai_team import github_host
        with unittest.mock.patch.object(
                github_host, "auth_status",
                return_value={"available": True, "authorized": False, "login": None}):
            code = self.controller._connect_repo_sync(
                77, {"action": "clone", "remote": "https://github.com/a/b"})
        self.assertEqual(code, 1)
        self.assertIn("не авторизован", self._texts()[-1])
        from ai_team.project_registry import list_projects
        self.assertEqual(list_projects(), [])

    def test_connect_repo_success_registers_project(self):
        from ai_team import github_host
        from ai_team.project_registry import active_project, list_projects
        with unittest.mock.patch.object(
                github_host, "auth_status",
                return_value={"available": True, "authorized": True, "login": "u"}), \
                unittest.mock.patch.object(github_host, "clone_repository") as clone, \
                unittest.mock.patch.object(
                    github_host, "repository_state",
                    return_value={"branch": "main", "dirty_count": 0,
                                  "dirty_files": [], "ahead": 0, "behind": 0,
                                  "last_commit": "abc fix"}):
            code = self.controller._connect_repo_sync(
                77, {"action": "clone",
                     "remote": "https://github.com/zigzag523/ai-team"})
        self.assertEqual(code, 0)
        clone.assert_called_once()
        projects = list_projects()
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["owner"], "zigzag523")
        self.assertEqual(active_project()["id"], projects[0]["id"])
        self.assertIn("Подключено", self._texts()[-1])

    def test_select_repo_refused_while_tasks_active(self):
        first = self._add_repo("https://github.com/a/one")
        second = self._add_repo("https://github.com/a/two")
        from ai_team import telegram_controller as module
        with unittest.mock.patch.object(
                module, "list_tasks",
                return_value=[{"status": "executing", "id": "t-1"}]):
            self._callback(f"repos:select:{second['id']}")
        self.assertIn("Сейчас идёт выполнение", self._texts()[-1])
        from ai_team.project_registry import active_project
        self.assertEqual(active_project()["id"], first["id"])

    def test_select_repo_switches_active(self):
        first = self._add_repo("https://github.com/a/one")
        second = self._add_repo("https://github.com/a/two")
        from ai_team import service as service_module
        with unittest.mock.patch.object(service_module, "component_pid",
                                        return_value=None):
            self._callback(f"repos:select:{second['id']}")
        from ai_team.project_registry import active_project
        self.assertEqual(active_project()["id"], second["id"])
        text = self._texts()[-1]
        self.assertIn("Активный проект", text)
        self.assertIn("При следующем запуске", text)

    def test_select_repo_offers_service_restart_when_running(self):
        first = self._add_repo("https://github.com/a/one")
        second = self._add_repo("https://github.com/a/two")
        # AUTONOMY 3.0: Supervisor status is the authoritative source (not legacy PID files).
        with unittest.mock.patch.object(
            self.controller, "_supervisor_autonomy_status",
            return_value={"supervisor": {"alive": True}, "components": {}},
        ):
            self._callback(f"repos:select:{second['id']}")
        keyboard = self.api.messages[-1][2]
        callbacks = [b["callback_data"] for r in keyboard["inline_keyboard"] for b in r]
        self.assertIn(f"repos:restart:{second['id']}", callbacks)

    def test_repo_restart_guidance_uses_existing_service_wrapper(self):
        record = self._add_repo("https://github.com/a/one")
        from ai_team import service as service_module
        with unittest.mock.patch.object(service_module, "component_pid", return_value=None):
            self._callback(f"repos:restart:{record['id']}")
        text = self._texts()[-1]
        self.assertIn("scripts/ai-team-service", text)
        self.assertIn("--project-root", text)
        self.assertIn(record["local_path"], text)
        self.assertNotIn("ai-team service start", text)

    def test_repo_switch_detects_supervisor_process_without_legacy_pid_files(self):
        self._add_repo("https://github.com/a/one")
        second = self._add_repo("https://github.com/a/two")
        status = {
            "supervisor": {"alive": False},
            "components": {"dispatcher": {"alive": True}, "telegram": {"alive": False}},
        }
        from ai_team import service as service_module
        supervision = types.ModuleType("ai_team.supervision")
        supervision.collect_autonomy_status = lambda root: status
        with unittest.mock.patch.dict("sys.modules", {"ai_team.supervision": supervision}), \
                unittest.mock.patch.object(
                    service_module, "component_pid", side_effect=AssertionError("legacy PID queried")):
            self._callback(f"repos:select:{second['id']}")
        keyboard = self.api.messages[-1][2]
        callbacks = [b["callback_data"] for row in keyboard["inline_keyboard"] for b in row]
        self.assertIn(f"repos:restart:{second['id']}", callbacks)

    def test_repo_restart_uses_supervisor_state_and_valid_service_command(self):
        record = self._add_repo("https://github.com/a/one")
        from ai_team import service as service_module
        supervision = types.ModuleType("ai_team.supervision")
        supervision.collect_autonomy_status = lambda root: {
            "supervisor": {"alive": True}, "components": {},
        }
        with unittest.mock.patch.dict("sys.modules", {"ai_team.supervision": supervision}), \
                unittest.mock.patch.object(
                    service_module, "component_pid", side_effect=AssertionError("legacy PID queried")), \
                unittest.mock.patch.object(
                    ai_team_telegram_module_subprocess(), "Popen") as popen:
            self._callback(f"repos:restart:{record['id']}")
        args = popen.call_args[0][0]
        self.assertIn("restart", args)
        self.assertIn(record["local_path"], args)
        self.assertTrue(popen.call_args[1].get("start_new_session"))

    def test_restart_service_spawns_wrapper_detached(self):
        record = self._add_repo("https://github.com/a/one")
        with unittest.mock.patch.object(
            self.controller, "_supervisor_autonomy_status",
            return_value={"supervisor": {"alive": True}, "components": {}},
        ), unittest.mock.patch.object(
            ai_team_telegram_module_subprocess(), "Popen"
        ) as popen:
            self._callback(f"repos:restart:{record['id']}")
        args = popen.call_args[0][0]
        self.assertIn("restart", args)
        self.assertIn(record["local_path"], args)
        self.assertTrue(popen.call_args[1].get("start_new_session"))
        self.assertIn("Перезапускаю сервис", self._texts()[-1])

    def test_repo_state_view_renders(self):
        record = self._add_repo("https://github.com/a/one")
        from ai_team import github_host
        with unittest.mock.patch.object(
                github_host, "repository_state",
                return_value={"branch": "feature/x", "dirty_count": 1,
                              "dirty_files": ["M ai_team/core.py"], "ahead": 2,
                              "behind": 0, "last_commit": "abc123 fix"}):
            self._callback(f"repos:state:{record['id']}")
        text = self._texts()[-1]
        self.assertIn("feature/x", text)
        self.assertIn("ai_team/core.py", text)
        self.assertIn("Впереди origin: 2", text)
        # The sync view refreshes the registry record (last_sync_at/branch).
        from ai_team.project_registry import get_project
        refreshed = get_project(record["id"])
        self.assertEqual(refreshed["branch"], "feature/x")
        self.assertIsNotNone(refreshed["last_sync_at"])
        self.assertIn("dirty_count", refreshed["checkout_state"] or "")

    def test_repo_prs_view_renders(self):
        record = self._add_repo("https://github.com/a/one")
        from ai_team import github_host
        with unittest.mock.patch.object(
                github_host, "open_pull_requests",
                return_value=[{"number": 5, "title": "Fix bug",
                               "branch": "fix", "url": "https://github.com/a/one/pull/5"}]):
            self._callback(f"repos:prs:{record['id']}")
        text = self._texts()[-1]
        self.assertIn("#5 Fix bug", text)
        self.assertIn("https://github.com/a/one/pull/5", text)

    def test_disable_repo_keeps_files_and_clears_active(self):
        record = self._add_repo("https://github.com/a/one")
        local = Path(record["local_path"])
        local.mkdir(parents=True, exist_ok=True)
        (local / "keep.txt").write_text("data", encoding="utf-8")
        self._callback(f"repos:disable:{record['id']}")
        self.assertIn("отключён", self._texts()[-1])
        self.assertTrue((local / "keep.txt").is_file())
        from ai_team.project_registry import active_project, get_project
        self.assertIsNone(active_project())
        self.assertEqual(get_project(record["id"])["status"], "disconnected")

    def test_all_repo_callbacks_fit_telegram_budget(self):
        record = self._add_repo("https://github.com/a/very-long-owner-name-x")
        for prefix in ("repos:select:", "repos:state:", "repos:prs:",
                       "repos:disable:", "repos:restart:"):
            self.assertLessEqual(len(prefix + record["id"]), 64)


def ai_team_telegram_module_subprocess():
    import ai_team.telegram_controller as module
    return module.subprocess


if __name__ == "__main__":
    unittest.main()
