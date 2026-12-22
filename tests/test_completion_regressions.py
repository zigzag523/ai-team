"""Regression tests for AI TEAM completion fixes.

Covers:
1. Multi-route readiness and auth recovery in ai_team.config_health.
2. Dispatcher handling of local daily Router budget, billing and uncertain stops.
3. Orchestrator _watch_delay safety for uncertain_result and local daily budget.
4. Telegram controller resilience when startup setMyCommands fails transiently.
5. One-command Termux setup script (scripts/termux/setup.sh) offline behavior.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_team.config_health as config_health
import ai_team.dispatcher as disp
import ai_team.notify as notify_mod
import ai_team.telegram_controller as tg
from ai_team.task_store import TaskStore

TEAM_ROOT = Path(__file__).resolve().parents[1]
GEMINI_ROUTE = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
OPENROUTER_ROUTE = {"provider": "openrouter", "model": "openrouter/free"}


def _load_orchestrator():
    spec = importlib.util.spec_from_file_location(
        "ai_team_orchestrator_completion_tests",
        TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _IsolatedEnvCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._old_env = dict(os.environ)
        self.xdg_config = Path(self.temp.name) / "config"
        self.xdg_state = Path(self.temp.name) / "state"
        self.xdg_config.mkdir()
        self.xdg_state.mkdir()
        os.environ["XDG_CONFIG_HOME"] = str(self.xdg_config)
        os.environ["XDG_STATE_HOME"] = str(self.xdg_state)
        os.environ.pop("AI_TEAM_ENV_FILE", None)
        for name in ("GEMINI_API_KEY", "OPENROUTER_API_KEY"):
            os.environ.pop(name, None)
        self._reset_loader()

        def restore():
            os.environ.clear()
            os.environ.update(self._old_env)
            self._reset_loader()

        self.addCleanup(restore)

    @staticmethod
    def _reset_loader():
        config_health._env_loaded = False
        config_health._env_files_loaded = ()

    @property
    def config_dir(self) -> Path:
        path = self.xdg_config / "ai-team"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def state_dir(self) -> Path:
        path = self.xdg_state / "ai-team"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write_policy(self, roles: dict) -> None:
        (self.config_dir / "ai-team-policy.json").write_text(
            json.dumps({"schema_version": 1, "router_free_routes": roles}),
            encoding="utf-8",
        )

    def write_router(self, roles: dict) -> None:
        (self.config_dir / "router.json").write_text(
            json.dumps({"schema_version": 1, "roles": roles}),
            encoding="utf-8",
        )

    def write_cooldowns(self, routes: dict) -> None:
        (self.state_dir / "router-cooldowns.json").write_text(
            json.dumps({"schema_version": 1, "routes": routes}),
            encoding="utf-8",
        )


class MultiRouteConfigHealthTests(_IsolatedEnvCase):
    def test_partial_cooldown_keeps_role_ready(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        os.environ["OPENROUTER_API_KEY"] = "o-key"
        routes = [dict(GEMINI_ROUTE), dict(OPENROUTER_ROUTE)]
        self.write_policy({"planner": routes})
        self.write_router({"planner": routes})
        self.write_cooldowns({
            "gemini/gemini-3.5-flash-lite": {
                "failures": 1, "status": 429, "retry_at": time.time() + 600,
            }
        })
        health = config_health.role_route_health("planner")
        self.assertTrue(health["ready"])
        self.assertEqual(len(health["cooldown"]), 1)
        self.assertTrue(any("часть маршрутов в cooldown (1/2)" in p for p in health["problems"]))

    def test_partial_missing_key_keeps_role_ready_and_auth_recovered(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        routes = [dict(GEMINI_ROUTE), dict(OPENROUTER_ROUTE)]
        self.write_policy({"planner": routes})
        self.write_router({"planner": routes})
        health = config_health.role_route_health("planner")
        self.assertTrue(health["ready"])
        self.assertEqual(len(health["key_missing"]), 1)
        self.assertTrue(config_health.auth_error_recovered("planner"))

    def test_all_keyed_routes_in_cooldown_reports_not_ready(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        os.environ["OPENROUTER_API_KEY"] = "o-key"
        routes = [dict(GEMINI_ROUTE), dict(OPENROUTER_ROUTE)]
        self.write_policy({"planner": routes})
        self.write_router({"planner": routes})
        future = time.time() + 600
        self.write_cooldowns({
            "gemini/gemini-3.5-flash-lite": {"failures": 1, "status": 429, "retry_at": future},
            "openrouter/openrouter/free": {"failures": 1, "status": 429, "retry_at": future},
        })
        health = config_health.role_route_health("planner")
        self.assertFalse(health["ready"])
        self.assertTrue(any("все совпавшие маршруты в cooldown" in p for p in health["problems"]))


class DispatcherRouterSafetyTests(_IsolatedEnvCase):
    def _make_dispatcher(self):
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir(exist_ok=True)
        self.calls: list[list[str]] = []
        self.events: list[str] = []
        notifier = notify_mod.Notifier(
            self.root,
            sender=lambda event, _text: self.events.append(event),
            now=lambda: 1_000_000.0,
        )
        return disp.Dispatcher(
            self.root,
            runner=lambda args, _timeout: (self.calls.append(list(args)) or 0),
            notifier=notifier,
            now=lambda: 1_000_000.0,
        )

    def _paused(self, error: str) -> dict:
        store = TaskStore(self.root)
        item = store.create("T", "req", [])
        item = store.load(item["id"])
        item.update({
            "status": "router_paused",
            "pause_stage": "plan",
            "planner_mode": "router",
            "error": error,
        })
        store.save(item)
        return item

    def test_local_daily_budget_error_waits_for_utc_day(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        self.write_policy({"planner": [dict(GEMINI_ROUTE)]})
        self.write_router({"planner": [dict(GEMINI_ROUTE)]})
        dispatcher = self._make_dispatcher()
        item = self._paused(
            "RouterPausedError: Достигнут локальный лимит AI Team Router: 10 попыток в сутки"
        )
        decision = dispatcher.decide(item, 1_000_000.0)
        self.assertFalse(decision.run)
        self.assertFalse(decision.intervention)
        self.assertIsNotNone(decision.wait)
        self.assertGreater(decision.wait, 60.0)

    def test_billing_and_uncertain_router_stops_require_intervention(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        self.write_policy({"planner": [dict(GEMINI_ROUTE)]})
        self.write_router({"planner": [dict(GEMINI_ROUTE)]})
        dispatcher = self._make_dispatcher()
        for err in (
            "RouterPausedError: ROUTER_STOP:billing_required:HTTP 402 payment",
            "RouterPausedError: ROUTER_STOP:provider_transient:uncertain_result:timeout",
        ):
            with self.subTest(error=err):
                item = self._paused(err)
                decision = dispatcher.decide(item, 1_000_000.0)
                self.assertFalse(decision.run)
                self.assertTrue(decision.intervention)
                self.assertIsNone(decision.wait)

    def test_router_stop_auth_recovers_only_after_config_fixed(self):
        dispatcher = self._make_dispatcher()
        item = self._paused("RouterPausedError: ROUTER_STOP:auth_required:HTTP 401")
        blocked = dispatcher.decide(item, 1_000_000.0)
        self.assertFalse(blocked.run)
        self.assertTrue(blocked.intervention)
        os.environ["GEMINI_API_KEY"] = "g-key"
        self.write_policy({"planner": [dict(GEMINI_ROUTE)]})
        self.write_router({"planner": [dict(GEMINI_ROUTE)]})
        resumed = dispatcher.decide(item, 1_000_000.0)
        self.assertTrue(resumed.run)
        self.assertEqual(resumed.args, ["resume", item["id"]])


class OrchestratorWatchDelayTests(_IsolatedEnvCase):
    def test_uncertain_result_never_auto_retries_even_with_healthy_config(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        self.write_policy({"planner": [dict(GEMINI_ROUTE)]})
        self.write_router({"planner": [dict(GEMINI_ROUTE)]})
        orchestrator = _load_orchestrator()
        root = Path(self.temp.name) / "project"
        root.mkdir(exist_ok=True)
        item = {
            "status": "router_paused",
            "pause_stage": "plan",
            "error": "RouterPausedError: ROUTER_STOP:provider_transient:uncertain_result:timeout",
        }
        delay, message = orchestrator._watch_delay(root, item, 30, "codex", 5)
        self.assertIsNone(delay)
        self.assertIn("вмешательства", message.lower())

    def test_local_daily_budget_waits_for_next_utc_day(self):
        os.environ["GEMINI_API_KEY"] = "g-key"
        self.write_policy({"planner": [dict(GEMINI_ROUTE)]})
        self.write_router({"planner": [dict(GEMINI_ROUTE)]})
        orchestrator = _load_orchestrator()
        root = Path(self.temp.name) / "project"
        root.mkdir(exist_ok=True)
        item = {
            "status": "router_paused",
            "pause_stage": "plan",
            "error": "RouterPausedError: Достигнут локальный лимит AI Team Router: 10 попыток в сутки",
        }
        delay, message = orchestrator._watch_delay(root, item, 30, "codex", 5)
        self.assertIsNotNone(delay)
        self.assertGreater(delay, 30.0)
        self.assertIn("utc", message.lower())


class TelegramStartupResilienceTests(_IsolatedEnvCase):
    def test_set_my_commands_failure_does_not_crash_startup(self):
        root = Path(self.temp.name) / "project"
        root.mkdir(exist_ok=True)

        class FakeAPI:
            def __init__(self):
                self.calls: list[str] = []

            def call(self, method: str, payload: dict, timeout: int = 30):
                self.calls.append(method)
                if method == "setMyCommands":
                    raise RuntimeError("network unreachable")
                if method == "getUpdates":
                    raise KeyboardInterrupt()
                return []

        api = FakeAPI()
        controller = tg.Controller(root, api, 123456)
        with patch.object(controller, "_start_heartbeat"):
            controller.run()
        self.assertIn("setMyCommands", api.calls)
        self.assertIn("getUpdates", api.calls)


class TermuxSetupScriptTests(_IsolatedEnvCase):
    def test_setup_script_is_executable_and_valid_shell(self):
        script = TEAM_ROOT / "scripts" / "termux" / "setup.sh"
        self.assertTrue(script.is_file())
        mode = stat.S_IMODE(script.stat().st_mode)
        self.assertTrue(mode & stat.S_IXUSR, f"setup.sh must be executable, mode={oct(mode)}")
        res = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_setup_script_creates_private_env_without_overwriting_secrets(self):
        script = TEAM_ROOT / "scripts" / "termux" / "setup.sh"
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(self.xdg_config)
        env["XDG_STATE_HOME"] = str(self.xdg_state)
        env["PREFIX"] = "/usr"
        env["PYTHON"] = sys.executable
        first = subprocess.run(
            ["sh", str(script), "--no-pkg", "--no-autostart", "--no-start",
             "--project-root", str(TEAM_ROOT)],
            cwd=str(TEAM_ROOT), env=env, capture_output=True, text=True,
        )
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        env_file = self.xdg_config / "ai-team" / ".env"
        self.assertTrue(env_file.is_file())
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        env_file.write_text("GEMINI_API_KEY=keep-existing-secret\n", encoding="utf-8")
        second = subprocess.run(
            ["sh", str(script), "--no-pkg", "--no-autostart", "--no-start",
             "--project-root", str(TEAM_ROOT)],
            cwd=str(TEAM_ROOT), env=env, capture_output=True, text=True,
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("keep-existing-secret", env_file.read_text(encoding="utf-8"))
        self.assertNotIn("keep-existing-secret", second.stdout + second.stderr)

    def test_setup_script_rejects_missing_project_root(self):
        script = TEAM_ROOT / "scripts" / "termux" / "setup.sh"
        missing = Path(self.temp.name) / "does-not-exist"
        res = subprocess.run(
            ["sh", str(script), "--no-pkg", "--no-autostart", "--no-start",
             "--project-root", str(missing)],
            cwd=str(TEAM_ROOT), capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 2)


    def test_setup_does_not_mask_mandatory_autostart_or_status_failures(self):
        script = TEAM_ROOT / "scripts" / "termux" / "setup.sh"
        content = script.read_text(encoding="utf-8")
        self.assertNotIn("install-autostart || true", content)
        self.assertIn("did not become healthy within 20 seconds", content)
        self.assertIn("STATUS_OUTPUT=$(PYTHON=", content)

    def test_boot_hook_propagates_service_start_failure(self):
        root = Path(self.temp.name) / "ai-team"
        service = root / "scripts" / "ai-team-service"
        service.parent.mkdir(parents=True)
        service.write_text("#!/bin/sh\nexit 23\n", encoding="utf-8")
        service.chmod(0o700)
        hook = TEAM_ROOT / "scripts" / "termux" / "boot" / "50-ai-team.sh"
        env = dict(os.environ)
        env["HOME"] = str(Path(self.temp.name) / "home")
        env["AI_TEAM_ROOT"] = str(root)
        env["AI_TEAM_PROJECT_ROOT"] = str(root)
        Path(env["HOME"]).mkdir(parents=True)
        result = subprocess.run(
            ["sh", str(hook)], env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 23)
        log = Path(env["HOME"]) / ".ai-team-boot.log"
        self.assertIn("start failed (exit 23)", log.read_text(encoding="utf-8"))

    def test_boot_hook_shell_syntax_is_valid(self):
        hook = TEAM_ROOT / "scripts" / "termux" / "boot" / "50-ai-team.sh"
        result = subprocess.run(["sh", "-n", str(hook)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


    def _make_fake_setup_root(self, verdict="ok"):
        root = Path(self.temp.name) / ("fake-ai-team-" + verdict)
        (root / "scripts").mkdir(parents=True)
        (root / "ai_team").mkdir()
        (root / "ai_team" / "__init__.py").write_text("", encoding="utf-8")
        (root / "scripts" / "health_check.py").write_text(
            "raise SystemExit(0)\n", encoding="utf-8",
        )
        (root / "ai_team" / "config_health.py").write_text(
            "def preflight_report(): return {'verdict': %r, 'policy_ok': %r, 'router_ok': %r}\n"
            "def format_preflight(report): return ['mock preflight']\n" % (verdict, verdict == "ok", verdict == "ok"),
            encoding="utf-8",
        )
        service = root / "scripts" / "ai-team-service"
        service.write_text(
            "#!/bin/sh\n"
            "case \"$3\" in\n"
            "  install-autostart) exit 17 ;;\n"
            "  start) exit 0 ;;\n"
            "  status) exit 1 ;;\n"
            "  logs) exit 0 ;;\n"
            "  *) exit 0 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        service.chmod(0o700)
        return root

    def test_setup_fails_closed_on_invalid_required_config(self):
        root = self._make_fake_setup_root("errors")
        env = dict(os.environ)
        env.update({
            "AI_TEAM_ROOT": str(root),
            "PYTHON": sys.executable,
            "PREFIX": "/usr",
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.xdg_state),
        })
        result = subprocess.run(
            ["sh", str(TEAM_ROOT / "scripts" / "termux" / "setup.sh"),
             "--no-pkg", "--no-autostart", "--project-root", str(root)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("startup refused", result.stderr)

    def test_setup_propagates_mandatory_autostart_failure(self):
        root = self._make_fake_setup_root("ok")
        env = dict(os.environ)
        env.update({
            "AI_TEAM_ROOT": str(root),
            "PYTHON": sys.executable,
            "PREFIX": "/data/data/com.termux/files/usr",
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.xdg_state),
        })
        result = subprocess.run(
            ["sh", str(TEAM_ROOT / "scripts" / "termux" / "setup.sh"),
             "--no-pkg", "--project-root", str(root)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 17, result.stdout + result.stderr)

    def test_setup_readiness_wait_is_bounded_and_fails_on_timeout(self):
        root = self._make_fake_setup_root("ok")
        fakebin = Path(self.temp.name) / "fakebin"
        fakebin.mkdir()
        sleeper = fakebin / "sleep"
        sleeper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        sleeper.chmod(0o700)
        env = dict(os.environ)
        env.update({
            "AI_TEAM_ROOT": str(root),
            "PYTHON": sys.executable,
            "PREFIX": "/usr",
            "PATH": str(fakebin) + os.pathsep + env.get("PATH", ""),
            "XDG_CONFIG_HOME": str(self.xdg_config),
            "XDG_STATE_HOME": str(self.xdg_state),
        })
        result = subprocess.run(
            ["sh", str(TEAM_ROOT / "scripts" / "termux" / "setup.sh"),
             "--no-pkg", "--no-autostart", "--project-root", str(root)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("did not become healthy within 20 seconds", result.stderr)


if __name__ == "__main__":
    unittest.main()
