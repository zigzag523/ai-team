from __future__ import annotations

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

from ai_team.task_store import TaskStore


MODULE_PATH = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
SPEC = importlib.util.spec_from_file_location("ai_team_orchestrator_vision_cli", MODULE_PATH)
team = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(team)

PNG_BYTES = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 64


class VisionCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_CONFIG_HOME": str(self.base / "config"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", str(self.root)], check=True,
                       capture_output=True, timeout=30)
        self.image = self.base / "shot.png"
        self.image.write_bytes(PNG_BYTES)

    def _args(self, **overrides):
        payload = {
            "root": str(self.root),
            "prompt": "Найди ошибку на кнопке",
            "image": [str(self.image)],
            "role": "planner",
            "task": None,
        }
        payload.update(overrides)
        return SimpleNamespace(**payload)

    def _run(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = team.vision_command(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_success_returns_analysis_and_records_vision_notes(self):
        store = TaskStore(self.root)
        task = store.create("Тест", "запрос", [])

        def fake_generate(root, role, system, prompt, max_tokens,
                          messages=None, tools=None):
            content = messages[0]["content"]
            assert content[0]["type"] == "text"
            assert content[1]["type"] == "image_url"
            assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
            return "Кнопка перекрыта текстом.", "custom/vision-model", [], 12, 8

        with patch.object(team, "_router_generate_ex", fake_generate):
            code, out, err = self._run(self._args(task=task["id"]))
        self.assertEqual(code, 0)
        self.assertIn("Кнопка перекрыта текстом.", out)
        self.assertIn("route=custom/vision-model", out)
        reloaded = TaskStore(self.root).load(task["id"])
        self.assertIn("Кнопка перекрыта текстом.", reloaded.get("vision_notes", ""))

    def test_no_vision_route_reports_unavailable_without_fallback(self):
        attempts = []

        def fake_generate(*args, **kwargs):
            attempts.append(1)
            raise RuntimeError(
                "Для роли planner нет разрешённых маршрутов с нужными возможностями.")

        with patch.object(team, "_router_generate_ex", fake_generate):
            code, out, err = self._run(self._args())
        self.assertEqual(code, 2)
        self.assertIn("VISION_UNAVAILABLE", out)
        self.assertIn("не настроена", out)
        self.assertEqual(len(attempts), 1)  # no second (text/paid) attempt

    def test_cooldown_is_temporary_error_not_unavailable(self):
        from ai_team.router_cooldowns import RouterCooldownError

        def fake_generate(*args, **kwargs):
            raise RouterCooldownError("custom-api/model: active cooldown (60s)")

        with patch.object(team, "_router_generate_ex", fake_generate):
            code, out, err = self._run(self._args())
        self.assertEqual(code, 1)
        self.assertIn("VISION_ERROR", out)
        self.assertIn("cooldown", out)
        self.assertNotIn("VISION_UNAVAILABLE", out)

    def test_rejects_non_image_and_missing_files(self):
        bad = self.base / "notes.txt"
        bad.write_text("not an image", encoding="utf-8")
        code, out, err = self._run(self._args(image=[str(bad)]))
        self.assertEqual(code, 1)
        self.assertIn("не распознан", err)

        code, out, err = self._run(self._args(image=[str(self.base / "missing.png")]))
        self.assertEqual(code, 1)
        self.assertIn("недоступно", err)

        code, out, err = self._run(self._args(image=[]))
        self.assertEqual(code, 1)
        self.assertIn("1 до6", err)

    def test_prompt_limit_enforced(self):
        code, out, err = self._run(self._args(prompt="x" * 4001))
        self.assertEqual(code, 1)
        self.assertIn("4000", err)

    def test_attachments_command_lists_and_cleans_with_active_protection(self):
        from ai_team import attachments as attachment_store

        store = TaskStore(self.root)
        active = store.create("активная", "запрос", [])
        stale = store.create("устаревшая", "запрос", [])
        stale_item = store.load(stale["id"])
        stale_item["status"] = "cancelled"  # finished → not protected
        store.save(stale_item)
        active_rec = attachment_store.save_image(self.root, active["id"],
                                                 PNG_BYTES)
        stale_rec = attachment_store.save_image(self.root, stale["id"],
                                                PNG_BYTES)
        stale_path = attachment_store.attachment_file(self.root, stale["id"],
                                                      stale_rec["id"])
        old = stale_path.stat().st_mtime - 30 * 24 * 3600
        os.utime(stale_path, (old, old))

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            list_code = team.attachments_command(SimpleNamespace(
                root=str(self.root), cleanup=False))
        self.assertEqual(list_code, 0)
        self.assertIn("Всего вложений: 2", stdout.getvalue())

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            clean_code = team.attachments_command(SimpleNamespace(
                root=str(self.root), cleanup=True))
        self.assertEqual(clean_code, 0)
        self.assertIn("Удалено устаревших вложений: 1", stdout.getvalue())
        # Active task's attachment survives, stale one is gone.
        self.assertTrue(attachment_store.attachment_file(
            self.root, active["id"], active_rec["id"]).is_file())
        self.assertFalse(stale_path.exists())


if __name__ == "__main__":
    unittest.main()
