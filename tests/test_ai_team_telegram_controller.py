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
from types import SimpleNamespace
from unittest.mock import patch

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

    def test_load_task_reads_only_valid_schema(self):
        directory = MODULE.task_state_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        task_id = "0123456789"
        (directory / f"{task_id}.json").write_text(json.dumps({
            "schema_version": 1, "id": task_id, "status": "planned",
            "title": "Test", "request": "Valid legacy task fixture"
        }), encoding="utf-8")
        self.assertEqual(MODULE.load_task(self.root, task_id)["title"], "Test")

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


class TestTelegramControllerHardening(unittest.TestCase):
    """Regression tests for confirmed authorization/config/callback weaknesses."""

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
        for name, old in (("XDG_STATE_HOME", self.old_state), ("XDG_CONFIG_HOME", self.old_config)):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        self.temp.cleanup()

    def _planned_task(self, status="planned"):
        store = MODULE.TaskStore(self.root)
        item = store.create("Hardening", "Regression fixture", [])
        item["status"] = status
        store.save(item)
        return item

    def test_authorization_requires_owner_private_chat_and_strict_ids(self):
        owner_dm = {"message": {"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"}}}
        self.assertTrue(self.controller.authorized(owner_dm)[0])

        foreign_chat = {"message": {"from": {"id": 12345}, "chat": {"id": 98765, "type": "private"}}}
        self.assertFalse(self.controller.authorized(foreign_chat)[0])
        bool_ids = {"message": {"from": {"id": True}, "chat": {"id": True, "type": "private"}}}
        bool_controller = MODULE.Controller(self.root, FakeAPI(), owner_id=1)
        self.assertFalse(bool_controller.authorized(bool_ids)[0])
        ambiguous = dict(owner_dm, callback_query={"id": "cb", "data": "home:menu"})
        self.assertFalse(self.controller.authorized(ambiguous)[0])
        self.assertFalse(self.controller.authorized({})[0])

    def test_callback_authorization_uses_nested_private_chat_of_owner(self):
        valid = {"callback_query": {
            "id": "cb", "data": "home:menu",
            "from": {"id": 12345}, "message": {"chat": {"id": 12345, "type": "private"}},
        }}
        self.assertTrue(self.controller.authorized(valid)[0])
        forged = {"callback_query": {
            "id": "cb", "data": "home:menu",
            "from": {"id": 12345}, "message": {"chat": {"id": 777, "type": "private"}},
        }}
        self.assertFalse(self.controller.authorized(forged)[0])

    def test_process_update_replies_only_into_configured_owner_chat(self):
        with patch.object(self.controller, "_show_status") as show:
            update = {"message": {"from": {"id": 12345}, "chat": {"id": 999, "type": "private"},
                                  "text": "/status"}}
            self.controller.process_update(update)
        show.assert_not_called()
        forged = {"message": {"from": {"id": 12345}, "chat": {"id": 12345, "type": "private"},
                              "text": "/status"}}
        with patch.object(self.controller, "_show_status") as show:
            self.controller.process_update(forged)
        show.assert_called_once_with(12345)

    def test_config_rejects_symlink_in_ancestor_directory(self):
        real_dir = Path(self.temp.name) / "real-config"
        real_dir.mkdir()
        link = Path(self.temp.name) / "linked-config"
        link.symlink_to(real_dir, target_is_directory=True)
        os.environ["XDG_CONFIG_HOME"] = str(link)
        source = MODULE.config_path()
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(json.dumps({
            "schema_version": 1,
            "bot_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_1234567890",
            "owner_telegram_id": 12345,
        }), encoding="utf-8")
        os.chmod(source, 0o600)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            MODULE.load_config()
        self.assertEqual(MODULE.load_config(real_dir / "ai-team" / "telegram-controller.json")[1], 12345)

    def test_exec_confirmation_is_single_use_and_cannot_be_forged(self):
        self._planned_task("planned")
        task_id = MODULE.list_tasks(self.root)[0]["id"]
        with patch.object(self.controller, "_perform") as perform:
            self.controller.handle_callback(
                {"id": "ask", "data": f"ask:exec:{task_id}", "message": {"message_id": 1}}, 12345
            )
            keyboard = self.api.messages[-1][2]["inline_keyboard"]
            yes = next(button["callback_data"] for row in keyboard for button in row
                       if button["callback_data"].startswith("yes:exec:"))

            perform.reset_mock()
            self.controller.handle_callback(
                {"id": "old", "data": f"yes:exec:{task_id}", "message": {"message_id": 1}}, 12345
            )
            perform.assert_not_called()
            self.controller.handle_callback(
                {"id": "bad", "data": f"yes:exec:{task_id}:{'0' * 16}", "message": {"message_id": 1}}, 12345
            )
            perform.assert_not_called()
            self.controller.handle_callback(
                {"id": "good", "data": yes, "message": {"message_id": 1}}, 12345
            )
            perform.assert_called_once()
            perform.reset_mock()
            self.controller.handle_callback(
                {"id": "replay", "data": yes, "message": {"message_id": 1}}, 12345
            )
            perform.assert_not_called()

    def test_confirmation_is_invalidated_by_task_revision_change(self):
        self._planned_task("planned")
        task_id = MODULE.list_tasks(self.root)[0]["id"]
        with patch.object(self.controller, "_perform") as perform:
            self.controller.handle_callback(
                {"id": "ask", "data": f"ask:exec:{task_id}", "message": {"message_id": 1}}, 12345
            )
            yes = next(button["callback_data"] for row in self.api.messages[-1][2]["inline_keyboard"]
                       for button in row if button["callback_data"].startswith("yes:exec:"))
            item = MODULE.load_task(self.root, task_id)
            item["title"] = "Changed after confirmation"
            MODULE.save_task(self.root, item)
            self.controller.handle_callback(
                {"id": "late", "data": yes, "message": {"message_id": 1}}, 12345
            )
            perform.assert_not_called()

    def test_model_selection_rejects_paid_provider_even_if_policy_was_tampered(self):
        router = SimpleNamespace(
            ROLES=("planner",),
            PROVIDERS={
                "gemini": {"key": "GEMINI_API_KEY", "label": "Gemini"},
                "tookenclub": {"key": "TOOKENCLUB_API_KEY", "label": "Paid"},
            },
        )
        policy = {"router_free_routes": {"planner": [{"provider": "tookenclub", "model": "paid"}]}}
        self.controller._model_choices["abcd1234"] = {
            "role": "planner", "provider": "tookenclub", "model": "paid",
        }
        with patch.object(self.controller, "_load_model_context",
                          return_value=(router, {"roles": {"planner": []}}, policy,
                                        {"TOOKENCLUB_API_KEY": "dummy"})), \
             patch.object(MODULE.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "Платный"):
                self.controller._select_model_route(12345, None, "abcd1234")
        run.assert_not_called()

    def test_model_action_token_cannot_be_substituted_for_another_operation(self):
        token = self.controller._remember_model_action(
            "planner", "gemini", "free", purpose="add"
        )
        with patch.object(self.controller, "_load_model_context") as context, \
             patch.object(MODULE.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "устарела"):
                self.controller._move_model_route(12345, None, token, "up")
            context.assert_not_called()
            run.assert_not_called()

    def test_error_replies_and_routes_output_never_expose_secrets(self):
        secret = "123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        with patch.object(self.controller, "_create_plan", side_effect=RuntimeError(f"leak {secret}")):
            self.controller.pending_new_task = True
            self.controller.handle_message({"text": "task text"}, 12345)
        for _chat, text, _keyboard in self.api.messages:
            self.assertNotIn(secret, text)

        self.api.messages.clear()
        item = self._planned_task("planned")
        task_id = item["id"]
        with patch.object(MODULE, "load_task", side_effect=RuntimeError(f"leak {secret}")):
            self.controller.handle_callback(
                {"id": "cb", "data": f"task:{task_id}", "message": {"message_id": 1}}, 12345
            )
        for _chat, text, _keyboard in self.api.messages:
            self.assertNotIn(secret, text)

        self.api.messages.clear()
        with patch.object(MODULE.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0, stdout=f"key={secret}", stderr="")):
            self.controller._show_routes_sync(12345)
        self.assertNotIn(secret, self.api.messages[-1][1])


if __name__ == "__main__":
    unittest.main()
