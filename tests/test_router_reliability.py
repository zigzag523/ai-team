from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error

import llm_router as ROUTER
import ai_team.router_cooldowns as cooldowns
from ai_team.router_errors import (
    RouterAuthError,
    RouterBillingError,
    RouterRateLimitError,
    classify_router_error,
    retry_after_of,
)
from ai_team.router_selection import rank_free_routes


def _http_error(status: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    body = json.dumps({"error": {"message": "provider test response"}}).encode("utf-8")
    return urllib.error.HTTPError(
        "https://provider.invalid/test", status, "mock provider error", headers, io.BytesIO(body)
    )


class RouterReliabilityTests(unittest.TestCase):
    def test_auth_and_billing_statuses_are_typed_and_never_fallback(self):
        cases = (
            (401, RouterAuthError, "auth_required"),
            (403, RouterAuthError, "auth_required"),
            (402, RouterBillingError, "billing_required"),
        )
        for status, error_type, error_code in cases:
            with self.subTest(status=status):
                calls = []

                def opener(_request, timeout=None):
                    calls.append(timeout)
                    raise _http_error(status)

                config = ROUTER.default_config()
                config["roles"]["general"] = [
                    {"provider": "gemini", "model": "gemini-flash-lite"},
                    {"provider": "openrouter", "model": "openrouter-balanced"},
                ]
                keys = {
                    ROUTER.PROVIDERS["gemini"]["key"]: "mock-gemini-key",
                    ROUTER.PROVIDERS["openrouter"]["key"]: "mock-openrouter-key",
                }
                router = ROUTER.ModelRouter(config=config, keys=keys, opener=opener)

                with self.assertRaises(error_type) as caught:
                    router.generate("general", "Summarize this short note.")

                self.assertEqual(len(calls), 1, "401/403/402 must stop before another route is called")
                record = caught.exception.to_record()
                self.assertEqual(record["code"], error_code)
                self.assertEqual(record["status"], status)
                self.assertFalse(record["retryable"])
                self.assertTrue(record["requires_user_action"])
                self.assertNotIn("provider test response", json.dumps(record))

    def test_classification_uses_status_not_error_message(self):
        self.assertIsNone(classify_router_error(RuntimeError("HTTP 401 unauthorized")))
        denied = SimpleNamespace(status=403, category="quota_or_billing", provider="gemini")
        classified = classify_router_error(RuntimeError("safe diagnostic"))
        self.assertIsNone(classified)
        # A typed status-bearing error wins over a body category, even when the
        # provider body incorrectly describes HTTP 403 as a quota/billing issue.
        class ProviderFailure(Exception):
            status = 403
            category = "quota_or_billing"
            provider = "gemini"
        result = classify_router_error(ProviderFailure("message is deliberately irrelevant"))
        self.assertIsInstance(result, RouterAuthError)
        self.assertEqual(result.to_record()["status"], 403)

    def test_router_error_record_is_versioned_bounded_and_serializable(self):
        error = RouterAuthError(
            "owner action required",
            status=403,
            provider="gemini" + "\nignored",
            model="x" * 500,
        )
        record = error.to_record()
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(record["code"], "auth_required")
        self.assertEqual(record["provider"], None)
        self.assertEqual(len(record["model"]), 120)
        self.assertEqual(json.loads(json.dumps(record)), record)

    def _read_retry_after(self, header: str | None):
        router = ROUTER.ModelRouter(opener=lambda _request, timeout=None: (_ for _ in ()).throw(
            _http_error(429, header)
        ))
        with self.assertRaises(ROUTER.ProviderError) as caught:
            router._post_json("https://provider.invalid/test", {}, {}, 5, "gemini")
        return caught.exception

    def test_retry_after_supports_numeric_and_http_date(self):
        numeric = self._read_retry_after("37")
        self.assertEqual(numeric.retry_after, 37.0)
        target = datetime.now(timezone.utc) + timedelta(seconds=180)
        http_date = format_datetime(target, usegmt=True)
        parsed = self._read_retry_after(http_date)
        self.assertIsNotNone(parsed.retry_after)
        self.assertGreater(parsed.retry_after, 150)
        self.assertLessEqual(parsed.retry_after, 180)

    def test_retry_after_invalid_or_missing_header_uses_local_backoff(self):
        for header in ("tomorrow", "", None):
            with self.subTest(header=header):
                parsed = self._read_retry_after(header)
                self.assertIsNone(parsed.retry_after)
                self.assertIsInstance(classify_router_error(parsed), RouterRateLimitError)

    def test_retry_after_is_bounded_to_24_hours(self):
        self.assertEqual(retry_after_of(SimpleNamespace(retry_after=10**12)), 24 * 60 * 60)
        for value in (-1, float("nan"), float("inf"), True, "120"):
            with self.subTest(value=value):
                self.assertIsNone(retry_after_of(SimpleNamespace(retry_after=value)))

    def test_cooldown_survives_module_reload_and_caps_retry_after(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            retry_at = cooldowns.mark_route_failed(
                "gemini", "gemini-flash", 429, retry_after=10**12
            )
            self.assertLessEqual(retry_at - datetime.now(timezone.utc).timestamp(), 24 * 60 * 60 + 1)
            reloaded = importlib.reload(cooldowns)
            self.assertEqual(
                reloaded.route_retry_at("gemini", "gemini-flash"),
                retry_at,
            )

    def test_selection_uses_light_balanced_and_strong_free_models_by_complexity(self):
        routes = [
            {"provider": "openrouter", "model": "vendor/reasoning-pro"},
            {"provider": "gemini", "model": "gemini-flash-lite"},
            {"provider": "gemini", "model": "gemini-balanced-chat"},
            {"provider": "tookenclub", "model": "paid-reasoning"},
            {"provider": "groq", "model": "fast"},
        ]
        self.assertEqual(
            rank_free_routes("coder", "simple", routes)[0]["model"],
            "gemini-flash-lite",
        )
        self.assertEqual(
            rank_free_routes("coder", "normal", routes)[0]["model"],
            "gemini-balanced-chat",
        )
        self.assertEqual(
            rank_free_routes("coder", "complex", routes)[0]["model"],
            "vendor/reasoning-pro",
        )
        selected = rank_free_routes("planner", "complex", routes)
        self.assertTrue(all(route["provider"] in {"gemini", "openrouter"} for route in selected))
        self.assertNotIn("tookenclub", {route["provider"] for route in selected})

    def test_planner_and_reviewer_role_bias_applies_to_normal_tasks(self):
        routes = [
            {"provider": "gemini", "model": "gemini-balanced-chat"},
            {"provider": "openrouter", "model": "vendor/reasoning-chat"},
        ]
        self.assertEqual(rank_free_routes("planner", "normal", routes)[0]["model"], "vendor/reasoning-chat")
        self.assertEqual(rank_free_routes("reviewer", "normal", routes)[0]["model"], "vendor/reasoning-chat")
        self.assertEqual(rank_free_routes("coder", "normal", routes)[0]["model"], "gemini-balanced-chat")

    def test_orchestrator_does_not_call_a_route_still_in_cooldown(self):
        orchestrator_path = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
        spec = importlib.util.spec_from_file_location("router_reliability_orchestrator", orchestrator_path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(td) / "config"),
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            config_home = Path(td) / "config" / "ai-team"
            config_home.mkdir(parents=True)
            (config_home / "ai-team-policy.json").write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "gemini-flash"},
                    {"provider": "openrouter", "model": "openrouter-balanced"},
                ]},
                "router_paid_routes": {},
            }), encoding="utf-8")
            cooldowns.mark_route_failed("gemini", "gemini-flash", 429, retry_after=300)

            attempted = []
            class FakeModelRouter:
                def __init__(self, config):
                    self.route = dict(config["roles"]["planner"][0])
                def generate(self, role, prompt, system="", max_output_tokens=None):
                    attempted.append(self.route)
                    return SimpleNamespace(
                        text="mock response", provider=self.route["provider"],
                        model=self.route["model"], attempts=1, total_tokens=3,
                    )

            keys = {
                ROUTER.PROVIDERS["gemini"]["key"]: "mock-gemini-key",
                ROUTER.PROVIDERS["openrouter"]["key"]: "mock-openrouter-key",
            }
            with patch.object(ROUTER, "load_config", return_value=ROUTER.default_config()), \
                 patch.object(ROUTER, "available_keys", return_value=keys), \
                 patch.object(ROUTER, "ModelRouter", FakeModelRouter), \
                 patch.dict(sys.modules, {"llm_router": ROUTER}):
                config = ROUTER.default_config()
                config["roles"]["planner"] = [
                    {"provider": "gemini", "model": "gemini-flash"},
                    {"provider": "openrouter", "model": "openrouter-balanced"},
                ]
                with patch.object(ROUTER, "load_config", return_value=config):
                    result, identity = module._router_generate(
                        Path(td), "planner", "Summarize this note.", "", 128
                    )

            self.assertEqual(result, "mock response")
            self.assertIn("openrouter/openrouter-balanced", identity)
            self.assertEqual(attempted, [
                {"provider": "openrouter", "model": "openrouter-balanced"}
            ])


    def test_auth_error_survives_orchestrator_taskstore_and_watcher_boundary(self):
        from ai_team.router_errors import RouterAuthError
        from ai_team.task_store import TaskStore, TaskCorruptError

        orchestrator_path = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
        spec = importlib.util.spec_from_file_location("router_auth_persistence_orchestrator", orchestrator_path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(Path(td) / "config"),
            "XDG_STATE_HOME": str(Path(td) / "state"),
        }):
            config_dir = Path(td) / "config" / "ai-team"
            config_dir.mkdir(parents=True)
            policy_path = config_dir / "ai-team-policy.json"
            policy_path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "gemini-flash"},
                    {"provider": "openrouter", "model": "openrouter-balanced"},
                ]},
                "router_paid_routes": {},
            }), encoding="utf-8")

            config = ROUTER.default_config()
            config["roles"]["planner"] = [
                {"provider": "gemini", "model": "gemini-flash"},
                {"provider": "openrouter", "model": "openrouter-balanced"},
            ]
            attempted = []

            class FailingAuthRouter:
                def __init__(self, config):
                    self.route = dict(config["roles"]["planner"][0])
                def generate(self, *_args, **_kwargs):
                    attempted.append(self.route)
                    raise RouterAuthError("owner action required", status=401)

            keys = {
                ROUTER.PROVIDERS["gemini"]["key"]: "mock-gemini-key",
                ROUTER.PROVIDERS["openrouter"]["key"]: "mock-openrouter-key",
            }
            with patch.object(ROUTER, "load_config", return_value=config), \
                 patch.object(ROUTER, "available_keys", return_value=keys), \
                 patch.object(ROUTER, "ModelRouter", FailingAuthRouter), \
                 patch.dict(sys.modules, {"llm_router": ROUTER}):
                with self.assertRaises(module.RouterPausedError) as caught:
                    module._router_generate(Path(td), "planner", "Summarize this short note.", "", 128)

            self.assertEqual(len(attempted), 1, "auth failure must not probe another route")
            self.assertEqual(caught.exception.router_error["code"], "auth_required")
            self.assertEqual(caught.exception.router_error["status"], 401)
            self.assertEqual(caught.exception.router_error["provider"], "gemini")
            self.assertFalse(caught.exception.router_error["retryable"])

            store = TaskStore(Path(td))
            item = store.create("Persist Router pause", "Preserve the task after provider auth failure", [])
            item["status"] = "router_paused"
            item["pause_stage"] = "plan"
            item["router_error"] = caught.exception.router_error
            store.save(item)
            saved = store.load(item["id"])
            self.assertEqual(saved["router_error"], caught.exception.router_error)

            with patch(
                "ai_team.router_cooldowns.route_retry_at",
                side_effect=AssertionError("watcher must not consult cooldowns for auth stops"),
            ):
                delay, reason = module._watch_delay(Path(td), saved, 15, "codex", 30)
            self.assertIsNone(delay)
            self.assertIn("вмешательство владельца", reason)

            corrupted = dict(saved)
            corrupted["router_error"] = {
                **saved["router_error"],
                "status": 402,
            }
            with self.assertRaises(TaskCorruptError):
                store._validate(corrupted, saved["id"])


    def test_watch_stops_without_retry_for_401_403_and_402_task_records(self):
        from ai_team.router_errors import RouterAuthError, RouterBillingError
        from ai_team.task_store import TaskStore

        orchestrator_path = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
        spec = importlib.util.spec_from_file_location("router_all_terminal_statuses_orchestrator", orchestrator_path)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)

        cases = (
            (401, RouterAuthError, "auth_required"),
            (403, RouterAuthError, "auth_required"),
            (402, RouterBillingError, "billing_required"),
        )
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            store = TaskStore(Path(td))
            for status, error_type, code in cases:
                with self.subTest(status=status):
                    record = error_type("manual intervention required", status=status).to_record()
                    item = store.create(
                        f"Router HTTP {status}",
                        f"Do not retry while HTTP {status} remains unresolved",
                        [],
                    )
                    item["status"] = "router_paused"
                    item["pause_stage"] = "plan"
                    item["router_error"] = record
                    store.save(item)
                    saved = store.load(item["id"])
                    self.assertEqual(saved["router_error"]["code"], code)
                    self.assertEqual(saved["router_error"]["status"], status)
                    with patch(
                        "ai_team.router_cooldowns.route_retry_at",
                        side_effect=AssertionError("terminal auth/billing errors must not check cooldowns"),
                    ):
                        delay, reason = module._watch_delay(Path(td), saved, 15, "codex", 30)
                    self.assertIsNone(delay)
                    self.assertIn("не будет повторять запрос", reason)

if __name__ == "__main__":
    unittest.main()
