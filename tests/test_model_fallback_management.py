from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ROUTER_SPEC = importlib.util.spec_from_file_location(
    "llm_router_fallback_under_test", ROOT / "llm_router.py"
)
ROUTER = importlib.util.module_from_spec(ROUTER_SPEC)
assert ROUTER_SPEC and ROUTER_SPEC.loader
sys.modules[ROUTER_SPEC.name] = ROUTER
ROUTER_SPEC.loader.exec_module(ROUTER)

TELEGRAM_SPEC = importlib.util.spec_from_file_location(
    "ai_team_telegram_fallback_under_test", ROOT / "ai_team" / "telegram_controller.py"
)
TELEGRAM = importlib.util.module_from_spec(TELEGRAM_SPEC)
assert TELEGRAM_SPEC and TELEGRAM_SPEC.loader
sys.modules[TELEGRAM_SPEC.name] = TELEGRAM
TELEGRAM_SPEC.loader.exec_module(TELEGRAM)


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


class RouterMoveRouteTests(unittest.TestCase):
    def test_move_route_reorders_and_preserves_other_routes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "router.json"
            cfg = ROUTER.default_config()
            cfg["roles"]["planner"] = [
                {"provider": "gemini", "model": "a"},
                {"provider": "openrouter", "model": "b"},
                {"provider": "gemini", "model": "c"},
            ]
            ROUTER.save_config(cfg, path)
            moved = ROUTER.move_route("planner", 3, "up", path)
            self.assertEqual(moved, {"provider": "gemini", "model": "c"})
            routes = ROUTER.load_config(path)["roles"]["planner"]
            self.assertEqual([item["model"] for item in routes], ["a", "c", "b"])
            ROUTER.move_route("planner", 1, "down", path)
            routes = ROUTER.load_config(path)["roles"]["planner"]
            self.assertEqual([item["model"] for item in routes], ["c", "a", "b"])
            with self.assertRaisesRegex(RuntimeError, "границе"):
                ROUTER.move_route("planner", 1, "up", path)
            with self.assertRaisesRegex(RuntimeError, "Нет маршрута"):
                ROUTER.move_route("planner", 9, "down", path)


class TelegramFallbackManagementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("XDG_STATE_HOME")
        self.old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.api = FakeAPI()
        self.controller = TELEGRAM.Controller(self.root, self.api, owner_id=12345)
        self.router = SimpleNamespace(
            ROLES=("planner", "reviewer"),
            PROVIDERS={
                "gemini": {"key": "GEMINI_API_KEY", "label": "Gemini"},
                "openrouter": {"key": "OPENROUTER_API_KEY", "label": "OpenRouter"},
                "cerebras": {"key": "CEREBRAS_API_KEY", "label": "Cerebras"},
                "tookenclub": {"key": "TOOKENCLUB_API_KEY", "label": "Tooken Club"},
            },
        )
        self.config = {"roles": {
            "planner": [
                {"provider": "gemini", "model": "flash-a"},
                {"provider": "openrouter", "model": "free-b"},
                {"provider": "gemini", "model": "legacy-unlisted"},
            ],
            "reviewer": [],
        }}
        self.policy = {
            "router_free_routes": {
                "planner": [
                    {"provider": "gemini", "model": "flash-a"},
                    {"provider": "openrouter", "model": "free-b"},
                    {"provider": "gemini", "model": "free-new"},
                    {"provider": "cerebras", "model": "no-key-model"},
                    {"provider": "tookenclub", "model": "must-be-ignored"},
                ],
            },
            "router_paid_routes": {
                "planner": [{"provider": "tookenclub", "model": "gpt-5.5"}],
            },
        }
        self.keys = {"GEMINI_API_KEY": "dummy", "OPENROUTER_API_KEY": "dummy"}
        self.context_patch = patch.object(
            self.controller, "_load_model_context",
            return_value=(self.router, self.config, self.policy, self.keys),
        )
        self.context_patch.start()

    def tearDown(self):
        self.context_patch.stop()
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        if self.old_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_config
        self.temp.cleanup()

    def test_models_overview_has_separate_fallback_controls(self):
        self.controller._show_models(12345)
        keyboard = self.api.messages[-1][2]["inline_keyboard"]
        callbacks = {button["callback_data"] for row in keyboard for button in row}
        self.assertIn("models:role:planner", callbacks)
        self.assertIn("models:fallbacks:planner", callbacks)
        self.assertIn("models:fallbacks:reviewer", callbacks)
        self.assertNotIn("tookenclub", self.api.messages[-1][1].lower())

    def test_fallback_view_marks_unlisted_route_read_only_and_skips_paid(self):
        self.controller._show_fallbacks(12345, None, "planner")
        text, keyboard = self.api.messages[-1][1], self.api.messages[-1][2]["inline_keyboard"]
        self.assertIn("не в бесплатном allow-list", text)
        self.assertIn("Пропущено разрешённых маршрутов без ключа: 1", text)
        self.assertNotIn("tookenclub", text.lower())
        callbacks = [button["callback_data"] for row in keyboard for button in row]
        self.assertEqual(sum(cb.startswith("models:move:") for cb in callbacks), 4)
        self.assertEqual(sum(cb.startswith("models:askremove:") for cb in callbacks), 2)
        add_callbacks = [cb for cb in callbacks if cb.startswith("models:add:")]
        self.assertEqual(len(add_callbacks), 1)
        token = add_callbacks[0].split(":")[-1]
        self.assertEqual(
            self.controller._model_actions[token],
            {"role": "planner", "provider": "gemini", "model": "free-new"},
        )

    def test_add_route_uses_only_allowlisted_route_with_key(self):
        token = self.controller._remember_model_action("planner", "gemini", "free-new")
        with patch.object(TELEGRAM.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout="Добавлен маршрут", stderr="")
            self.controller._add_model_route(12345, None, token)
        command = run.call_args.args[0]
        self.assertEqual(command[1:], [
            str(TELEGRAM.TEAM_ROOT / "llm_router.py"), "set-route",
            "--role", "planner", "--provider", "gemini", "--model", "free-new",
        ])
        self.assertTrue(any("Маршрут добавлен" in message[1] for message in self.api.messages))

    def test_add_route_rejects_paid_unlisted_and_missing_key_without_subprocess(self):
        cases = [
            ({"role": "planner", "provider": "tookenclub", "model": "gpt-5.5"}, "Платный"),
            ({"role": "planner", "provider": "openrouter", "model": "not-approved"}, "бесплатной policy"),
            ({"role": "planner", "provider": "cerebras", "model": "no-key-model"}, "Ключ"),
        ]
        for action, pattern in cases:
            with self.subTest(action=action), patch.object(TELEGRAM.subprocess, "run") as run:
                token = "deadbeef"
                self.controller._model_actions[token] = dict(action)
                with self.assertRaisesRegex(RuntimeError, pattern):
                    self.controller._add_model_route(12345, None, token)
                run.assert_not_called()

    def test_move_route_rechecks_policy_and_uses_current_index(self):
        token = self.controller._remember_model_action("planner", "openrouter", "free-b")
        with patch.object(TELEGRAM.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout="ok", stderr="")
            self.controller._move_model_route(12345, None, token, "up")
        self.assertEqual(run.call_args.args[0][1:], [
            str(TELEGRAM.TEAM_ROOT / "llm_router.py"), "move-route",
            "--role", "planner", "--index", "2", "--direction", "up",
        ])
        bad_token = self.controller._remember_model_action("planner", "gemini", "legacy-unlisted")
        with patch.object(TELEGRAM.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "бесплатной policy"):
                self.controller._move_model_route(12345, None, bad_token, "up")
            run.assert_not_called()

    def test_remove_route_requires_confirmation_and_keeps_policy_untouched(self):
        policy_before = json.dumps(self.policy, sort_keys=True)
        token = self.controller._remember_model_action("planner", "openrouter", "free-b")
        with patch.object(TELEGRAM.subprocess, "run") as run:
            self.controller._ask_remove_model_route(12345, None, token)
            run.assert_not_called()
        confirmation = self.api.messages[-1]
        self.assertIn("Удалить маршрут openrouter/free-b", confirmation[1])
        yes_callback = confirmation[2]["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(yes_callback.startswith("models:yesremove:"))
        confirm_token = yes_callback.split(":")[-1]
        with patch.object(TELEGRAM.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout="Удалён маршрут", stderr="")
            self.controller._remove_model_route(12345, None, confirm_token)
        self.assertEqual(run.call_args.args[0][1:], [
            str(TELEGRAM.TEAM_ROOT / "llm_router.py"), "remove-route",
            "--role", "planner", "--index", "2",
        ])
        self.assertEqual(json.dumps(self.policy, sort_keys=True), policy_before)
        self.assertEqual(self.policy["router_paid_routes"]["planner"][0]["provider"], "tookenclub")

    def test_remove_route_rejects_unlisted_route(self):
        token = self.controller._remember_model_action("planner", "gemini", "legacy-unlisted")
        with patch.object(TELEGRAM.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "бесплатной policy"):
                self.controller._ask_remove_model_route(12345, None, token)
            run.assert_not_called()

    def test_callback_dispatch_handles_fallback_actions(self):
        with patch.object(self.controller, "_show_fallbacks") as show, \
             patch.object(self.controller, "_move_model_route") as move, \
             patch.object(self.controller, "_add_model_route") as add:
            self.controller.handle_callback(
                {"id": "cb", "data": "models:fallbacks:planner", "message": {"message_id": 5}}, 12345
            )
            self.controller.handle_callback(
                {"id": "cb", "data": "models:move:abcd1234:up", "message": {"message_id": 5}}, 12345
            )
            self.controller.handle_callback(
                {"id": "cb", "data": "models:add:abcd1234", "message": {"message_id": 5}}, 12345
            )
        show.assert_called_once_with(12345, 5, "planner")
        move.assert_called_once_with(12345, 5, "abcd1234", "up")
        add.assert_called_once_with(12345, 5, "abcd1234")


if __name__ == "__main__":
    unittest.main()
