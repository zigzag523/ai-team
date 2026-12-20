from __future__ import annotations

import contextlib
import importlib.util
import io
import json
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


class VisionStatusTests(unittest.TestCase):
    """VISION 1.1 (C1/C2/C5): `ai-team vision status` availability rules."""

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
        os.environ.pop("FAKELLM_API_KEY", None)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", str(self.root)], check=True,
                       capture_output=True, timeout=30)
        self.config = self.base / "config" / "ai-team"
        self.config.mkdir(parents=True, exist_ok=True)

    def _status(self, **overrides):
        payload = {"root": str(self.root), "vision_action": "status",
                   "probe": False, "prompt": None, "image": None,
                   "role": "planner", "task": None}
        payload.update(overrides)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = team.vision_command(SimpleNamespace(**payload))
        return code, stdout.getvalue(), stderr.getvalue()

    def _add_route(self, *, capabilities=("chat", "vision"), billing="free",
                   allow_list=True, key=True):
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
        registry.add_provider(
            "fakellm", "FakeLLM", base_url="https://example.invalid/v1",
            api_key_env="FAKELLM_API_KEY", billing_type=billing,
            allow_paid=(billing == "paid"),
        )
        registry.add_model("fakellm", "fake-vision-1",
                           capabilities=capabilities)
        if allow_list:
            (self.config / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "fakellm", "model": "fake-vision-1"}]},
            }), encoding="utf-8")
        if key:
            os.environ["FAKELLM_API_KEY"] = "sk-super-secret-value-123"

    # ── C5: no models at all ──────────────────────────────────────────
    def test_status_without_any_model_is_not_configured(self):
        code, out, err = self._status()
        self.assertEqual(code, 2)
        self.assertIn("VISION_STATUS: NOT_CONFIGURED", out)
        self.assertIn("PROBE: не запрашивался", out)
        self.assertNotIn("CAPABILITY", out)  # single status header

    # ── C5: model without explicit vision capability ──────────────────
    def test_model_without_vision_capability_is_not_ready(self):
        self._add_route(capabilities=("chat",))
        code, out, _ = self._status()
        self.assertEqual(code, 2)
        self.assertIn("VISION_STATUS: NOT_CONFIGURED", out)
        self.assertIn("vision", out)

    # ── C5: capability without free allow-list ────────────────────────
    def test_capability_without_free_allowlist_reports_reason(self):
        self._add_route(allow_list=False)
        code, out, _ = self._status()
        self.assertEqual(code, 2)
        self.assertIn("VISION_STATUS: VISION_UNAVAILABLE", out)
        self.assertIn("allow-list", out)

    # ── C5: missing provider key (env NAME only) ──────────────────────
    def test_missing_key_reports_env_name_without_secret(self):
        self._add_route(key=False)
        code, out, _ = self._status()
        self.assertEqual(code, 2)
        self.assertIn("VISION_STATUS: VISION_UNAVAILABLE", out)
        self.assertIn("FAKELLM_API_KEY", out)
        self.assertNotIn("sk-", out)

    # ── C5/C2: successful configuration → READY, no probe by default ──
    def test_successful_configuration_is_ready_without_network(self):
        import ai_team.route_readiness as rr
        self._add_route()

        def no_probe(*_a, **_k):
            raise AssertionError("network probe must not run by default")

        with patch.object(rr, "probe_ready_model", side_effect=no_probe), \
             patch.object(team, "_router_generate_ex",
                          side_effect=AssertionError("no router call")):
            code, out, _ = self._status()
        self.assertEqual(code, 0)
        self.assertIn("VISION_STATUS: READY", out)
        self.assertIn("fakellm/fake-vision-1", out)
        self.assertIn("FAKELLM_API_KEY", out)   # env name is a fact
        self.assertNotIn("sk-super-secret-value-123", out)  # never the value
        self.assertIn("PROBE: не запрашивался", out)

    # ── C1: explicit --probe contacts ONLY the first ready model ──────
    def test_probe_runs_only_when_requested_and_model_ready(self):
        import ai_team.route_readiness as rr
        self._add_route()
        calls = {"n": 0}

        def fake_probe(report):
            calls["n"] += 1
            self.assertEqual(report["verdict"], "READY")
            return {"probed": True, "ok": True, "provider": "fakellm",
                    "model": "fake-vision-1", "request_id": "req-test"}

        with patch.object(rr, "probe_ready_model", side_effect=fake_probe):
            code, out, _ = self._status(probe=True)
        self.assertEqual(code, 0)
        self.assertEqual(calls["n"], 1)
        self.assertIn("PROBE: ok", out)
        self.assertIn("req-test", out)

    # ── C1: probe skipped honestly when not ready ─────────────────────
    def test_probe_skipped_without_ready_model_and_no_network(self):
        import ai_team.route_readiness as rr

        def no_probe(*_a, **_k):
            raise AssertionError("must not probe without READY model")

        with patch.object(rr, "probe_ready_model", side_effect=no_probe):
            code, out, _ = self._status(probe=True)
        self.assertEqual(code, 2)
        self.assertIn("PROBE: пропущен", out)

    # ── C2: paid route can never be reported READY ────────────────────
    def test_paid_route_is_never_ready(self):
        self._add_route(billing="paid", allow_list=False, key=True)
        code, out, _ = self._status()
        self.assertEqual(code, 2)
        self.assertIn("VISION_STATUS: VISION_UNAVAILABLE", out)
        self.assertIn("не бесплатный", out)

    # ── C5: corrupt catalogue fails closed without dumping content ────
    def test_corrupt_catalogue_is_unavailable_without_content_dump(self):
        (self.config / "providers.json").write_text(
            '{"schema_version": 1, "providers": {"x": TRUNCATED-SECRET-BLOB',
            encoding="utf-8")
        code, out, _ = self._status()
        self.assertEqual(code, 2)
        self.assertIn("VISION_STATUS: VISION_UNAVAILABLE", out)
        self.assertNotIn("TRUNCATED-SECRET-BLOB", out)

    # ── parser: status is optional action; legacy flags still parse ───
    def test_vision_parser_supports_status_and_legacy_invocation(self):
        parser = team.build_parser()
        status_args = parser.parse_args(["vision", "status"])
        self.assertEqual(status_args.vision_action, "status")
        self.assertFalse(status_args.probe)
        legacy = parser.parse_args(
            ["vision", "--prompt", "опиши", "--image", "a.png"])
        self.assertIsNone(legacy.vision_action)
        self.assertEqual(legacy.prompt, "опиши")
        probe_args = parser.parse_args(["vision", "status", "--probe"])
        self.assertTrue(probe_args.probe)


if __name__ == "__main__":
    unittest.main()
