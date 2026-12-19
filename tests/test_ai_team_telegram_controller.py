from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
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
        self.assertTrue({"📊 Сводка", "📋 Задачи", "🧠 Маршруты", "🧭 Проверка Router", "🎛 Модели", "🩺 Диагностика", "📉 Квоты Codex", "➕ Новая задача", "📥 Очередь операций"} <= labels)

    def test_list_is_an_alias_for_tasks_and_help_has_real_instructions(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        from unittest.mock import patch
        with patch.object(controller, "_show_tasks") as show_tasks:
            controller.handle_message({"text": "/list"}, 12345)
        show_tasks.assert_called_once_with(12345)
        controller.handle_message({"text": "/help"}, 12345)
        self.assertIn("/models", controller.api.messages[-1][1])
        self.assertIn("/tasks или /list", controller.api.messages[-1][1])

    def test_model_selection_callback_dispatches_using_an_opaque_choice_id(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._model_choices["a1b2c3d4"] = {
            "role": "planner", "provider": "gemini", "model": "flash-test"
        }
        from unittest.mock import patch
        with patch.object(controller, "_select_model_route") as select:
            controller.handle_callback(
                {"id": "callback", "data": "models:select:a1b2c3d4",
                 "message": {"message_id": 7}},
                12345,
            )
        select.assert_called_once_with(12345, 7, "a1b2c3d4")

    def test_model_picker_lists_only_allowlisted_models_with_available_keys(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        from types import SimpleNamespace
        router = SimpleNamespace(
            ROLES=("planner",),
            PROVIDERS={
                "gemini": {"key": "GEMINI_API_KEY", "label": "Gemini"},
                "tookenclub": {"key": "TOOKENCLUB_API_KEY", "label": "Tooken Club"},
            },
        )
        config = {"roles": {"planner": []}}
        policy = {"router_free_routes": {"planner": [
            {"provider": "gemini", "model": "flash-free"},
            {"provider": "tookenclub", "model": "not-available-without-key"},
        ]}}
        with unittest.mock.patch.object(
            controller, "_load_model_context",
            return_value=(router, config, policy, {"GEMINI_API_KEY": "dummy"}),
        ):
            controller._show_model_choices(12345, None, "planner")
        keyboard = controller.api.messages[-1][2]["inline_keyboard"]
        callbacks = [row[0]["callback_data"] for row in keyboard if row[0]["callback_data"].startswith("models:select:")]
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(
            controller._model_choices[callbacks[0].split(":")[-1]],
            {"role": "planner", "provider": "gemini", "model": "flash-free"},
        )
        self.assertNotIn("dummy", controller.api.messages[-1][1])

    def test_model_selection_rechecks_policy_before_writing_router_config(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        from types import SimpleNamespace
        router = SimpleNamespace(
            PROVIDERS={"gemini": {"key": "GEMINI_API_KEY", "label": "Gemini"}},
        )
        controller._model_choices["a1b2c3d4"] = {
            "role": "planner", "provider": "gemini", "model": "removed-from-policy"
        }
        with unittest.mock.patch.object(
            controller, "_load_model_context",
            return_value=(router, {"roles": {"planner": []}},
                          {"router_free_routes": {"planner": []}},
                          {"GEMINI_API_KEY": "dummy"}),
        ), unittest.mock.patch.object(MODULE.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "бесплатной policy"):
                controller._select_model_route(12345, None, "a1b2c3d4")
        run.assert_not_called()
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
            "schema_version": 1, "id": task_id, "status": "planned",
            "title": "Test", "request": "Valid legacy task fixture"
        }), encoding="utf-8")
        with self.assertRaises(MODULE.TaskStoreError):
            MODULE.load_task(self.root, task_id)

    def test_chunks_respect_telegram_message_limit(self):
        parts = MODULE.chunks("я" * 9000, limit=3900)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part) <= 3900 for part in parts))
        self.assertEqual("".join(parts), "я" * 9000)


    def test_chunks_measure_telegram_utf16_limit_for_emoji(self):
        value = "😀" * 3000
        parts = MODULE.chunks(value, limit=3900)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(MODULE._utf16_units(part) <= 3900 for part in parts))
        self.assertEqual("".join(parts), value)

    def test_chunks_keep_newlines_and_do_not_split_supplementary_characters(self):
        value = ("Строка\n" + "🚀" * 2500) * 2
        parts = MODULE.chunks(value, limit=3900)
        self.assertEqual("".join(parts), value)
        self.assertTrue(all(MODULE._utf16_units(part) <= 3900 for part in parts))

    def test_corrupt_offset_fails_closed_instead_of_resetting_to_zero(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.offset_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(controller.offset_path.parent, 0o700)
        controller.offset_path.write_text("{broken", encoding="utf-8")
        os.chmod(controller.offset_path, 0o600)
        with self.assertRaisesRegex(RuntimeError, "повреждён"):
            MODULE.Controller(self.root, FakeAPI(), owner_id=12345)

    def test_offset_requires_private_permissions_and_round_trips(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller._save_offset(42)
        self.assertEqual(controller.offset_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(controller.offset_path.parent.stat().st_mode & 0o777, 0o700)
        restored = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        self.assertEqual(restored.offset, 42)

    def test_cancel_command_matches_exact_command_name(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.pending_new_task = True
        controller.handle_message({"text": "/cancelled"}, 12345)
        self.assertTrue(controller.pending_new_task)
        controller.handle_message({"text": "/cancel@ai_team_bot"}, 12345)
        self.assertFalse(controller.pending_new_task)

    def test_telegram_retry_after_is_exposed_without_response_body(self):
        payload = json.dumps({
            "ok": False, "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 17},
        }).encode("utf-8")

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self, _limit):
                return payload

        from unittest.mock import patch
        api = MODULE.TelegramAPI("123456:TEST_TOKEN_SHOULD_NOT_BE_LOGGED")
        with patch.object(MODULE.urllib.request, "urlopen", return_value=FakeResponse()):
            with self.assertRaises(MODULE.TelegramAPIError) as caught:
                api.call("getUpdates")
        self.assertEqual(caught.exception.error_code, 429)
        self.assertEqual(caught.exception.retry_after, 17)
        self.assertNotIn("TEST_TOKEN", str(caught.exception))

    def test_polling_retry_delay_honors_retry_after_and_caps_backoff(self):
        rate_limit = MODULE.TelegramAPIError("rate limited", error_code=429, retry_after=17)
        self.assertEqual(MODULE.polling_retry_delay(1, rate_limit), 17)
        self.assertEqual(MODULE.polling_retry_delay(1, RuntimeError("offline")), 1)
        self.assertEqual(MODULE.polling_retry_delay(3, RuntimeError("offline")), 4)
        self.assertEqual(MODULE.polling_retry_delay(99, RuntimeError("offline")), 30)

    def test_only_one_controller_process_can_hold_polling_lock(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        first = controller._acquire_instance_lock()
        try:
            with self.assertRaisesRegex(RuntimeError, "уже запущен"):
                controller._acquire_instance_lock()
        finally:
            MODULE.fcntl.flock(first.fileno(), MODULE.fcntl.LOCK_UN)
            first.close()
        second = controller._acquire_instance_lock()
        MODULE.fcntl.flock(second.fileno(), MODULE.fcntl.LOCK_UN)
        second.close()

    def test_non_finite_telegram_retry_after_is_ignored(self):
        payload = {"parameters": {"retry_after": float("nan")}}
        self.assertIsNone(MODULE._retry_after_from_payload(payload))

    def test_controller_constructor_does_not_mutate_active_queue(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        path = controller.queue_path
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        job = {
            "id": "e" * 16, "kind": "routes", "chat_id": 12345,
            "message_id": None, "label": "Already running", "payload": {},
            "status": "running", "created_at": "2026-12-17T00:00:00+00:00",
            "updated_at": "2026-12-17T00:00:00+00:00",
        }
        path.write_text(json.dumps({"schema_version": 1, "jobs": [job]}), encoding="utf-8")
        os.chmod(path, 0o600)
        second = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        stored = json.loads(path.read_text(encoding="utf-8"))["jobs"][0]
        self.assertEqual(stored["status"], "running")
        self.assertEqual(second._jobs[0]["status"], "running")


    def test_telegram_notification_failure_does_not_cancel_local_cli_operation(self):
        class OfflineAPI(FakeAPI):
            def send(self, *_args, **_kwargs):
                raise RuntimeError("Telegram offline")
            def edit(self, *_args, **_kwargs):
                raise RuntimeError("Telegram offline")

        controller = MODULE.Controller(self.root, OfflineAPI(), owner_id=12345)
        from unittest.mock import patch
        with patch.object(MODULE, "_run_cli", return_value=(0, "local operation succeeded")) as run:
            code = controller._perform_sync(
                12345, None, "Проверка", "doctor", timeout=10
            )
        self.assertEqual(code, 0)
        run.assert_called_once()

    def test_plan_is_executed_even_when_telegram_progress_message_fails(self):
        class OfflineAPI(FakeAPI):
            def send(self, *_args, **_kwargs):
                raise RuntimeError("Telegram offline")
            def edit(self, *_args, **_kwargs):
                raise RuntimeError("Telegram offline")

        controller = MODULE.Controller(self.root, OfflineAPI(), owner_id=12345)
        from unittest.mock import patch
        with patch.object(MODULE, "_run_cli", return_value=(1, "router unavailable")) as run, \
             patch.object(MODULE, "list_tasks", return_value=[]):
            code = controller._create_plan_sync(12345, "Проверить тест")
        self.assertEqual(code, 1)
        run.assert_called_once()


    def test_telegram_and_cli_share_revisioned_task_store(self):
        item = MODULE.TaskStore(self.root).create("Shared", "One task shared by both interfaces", [])
        loaded = MODULE.load_task(self.root, item["id"])
        self.assertEqual(loaded["revision"], 1)
        loaded["status"] = "cancelled"
        MODULE.save_task(self.root, loaded)
        saved = MODULE.TaskStore(self.root).load(item["id"])
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["history"][-1]["from"], "created")
        self.assertEqual(saved["history"][-1]["to"], "cancelled")

    def test_telegram_stale_task_save_is_rejected(self):
        item = MODULE.TaskStore(self.root).create("Shared", "One task shared by both interfaces", [])
        stale = MODULE.load_task(self.root, item["id"])
        current = MODULE.TaskStore(self.root).load(item["id"])
        current["status"] = "planned"
        MODULE.TaskStore(self.root).save(current)
        stale["status"] = "cancelled"
        with self.assertRaises(MODULE.TaskStoreError):
            MODULE.save_task(self.root, stale)

    def test_task_list_surfaces_corrupt_records_without_deleting_them(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        store = MODULE.TaskStore(self.root)
        bad = store.directory / ("b" * 10 + ".json")
        bad.write_text("{broken", encoding="utf-8")
        os.chmod(bad, 0o600)

        controller._show_tasks(12345)

        message = controller.api.messages[-1][1]
        self.assertIn("повреждённые записи", message.lower())
        self.assertIn("не удалены", message.lower())
        self.assertTrue(bad.exists())

    def test_status_surfaces_corrupt_task_count(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        store = MODULE.TaskStore(self.root)
        bad = store.directory / ("c" * 10 + ".json")
        bad.write_text("{broken", encoding="utf-8")
        os.chmod(bad, 0o600)

        controller._show_status(12345)

        self.assertIn("Повреждённые записи задач: 1", controller.api.messages[-1][1])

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
        second = MODULE.Controller(self.root, second_api, owner_id=12345)
        # Construction is read-only: interrupted-job recovery runs only in the
        # polling loop after its process-wide lock has been acquired.
        self.assertEqual([j["status"] for j in second._jobs], ["running", "queued"])
        second._recovered_jobs = second._recover_interrupted_jobs()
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

        with unittest.mock.patch.object(MODULE.TaskStore, "save", new=orchestrator_wins):
            controller.handle_callback(
                {"id": "callback", "data": f"yes:cancel:{task['id']}", "message": {"message_id": 77}},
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


    def test_dashboard_uses_live_dispatcher_snapshot_and_task_stage(self):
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
        self.assertIn("Автономная система: 🟢 работает", text)
        self.assertIn("Workers: 1 / 2", text)
        self.assertIn("coder/execute", text)
        self.assertIn(item["id"], text)

    def test_autonomy_callback_changes_shared_dispatcher_control(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        controller.handle_callback(
            {"id": "callback", "data": "autonomy:workers:4",
             "message": {"message_id": 88}},
            12345,
        )
        self.assertEqual(controller.monitor.read_control()["workers"], 4)
        self.assertTrue(any("4 настроено" in message[1] for message in controller.api.messages))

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

    def test_start_dispatcher_rechecks_runtime_and_uses_detached_process(self):
        controller = MODULE.Controller(self.root, FakeAPI(), owner_id=12345)
        captured = {}

        class Process:
            pid = 43210

        def fake_popen(command, **kwargs):
            captured["command"] = command
            captured.update(kwargs)
            return Process()

        with unittest.mock.patch.object(MODULE.subprocess, "Popen", side_effect=fake_popen):
            pid = controller._start_dispatcher()
        self.assertEqual(pid, 43210)
        self.assertTrue(captured["start_new_session"])
        self.assertEqual(captured["stdin"], MODULE.subprocess.DEVNULL)
        self.assertIn("watch-all", captured["command"])
        self.assertTrue((controller.monitor.runtime_directory / "watch-all.log").is_file())
        self.assertTrue(controller.monitor.read_control()["enabled"])


if __name__ == "__main__":
    unittest.main()
