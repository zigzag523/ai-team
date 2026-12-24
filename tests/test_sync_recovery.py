"""Синхронизация маршрутов 5/5, сохранение ключей, реальная проверка API,
безопасное возобновление cc81c9ce8b-класса задач и защита от платных
переключений.

Все тесты офлайн: сетевые вызовы замоканы, платные маршруты и Tooken Club
не используются, значения ключей в вывод не попадают.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ai_team import config_health
from ai_team.router_policy import FREE_ROLES, RouterPolicyError

ROOT = Path(__file__).resolve().parents[1]
SECRET_VALUE = "typed-secret-value-abc123-not-real"


def load_llm_router():
    spec = importlib.util.spec_from_file_location("_t_sync_llm_router", ROOT / "llm_router.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class EnvIsolation(unittest.TestCase):
    """Временный XDG-окружение + сброс кэша loader'а ключей."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.config_home = base / "config"
        self.state_home = base / "state"
        self.config_home.mkdir(parents=True)
        self.state_home.mkdir(parents=True)
        self._old_env = dict(os.environ)
        os.environ["XDG_CONFIG_HOME"] = str(self.config_home)
        os.environ["XDG_STATE_HOME"] = str(self.state_home)
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("OPENROUTER_API_KEY", None)
        os.environ.pop("AI_TEAM_ENV_FILE", None)
        config_health._env_loaded = False
        config_health._env_files_loaded = ()

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        self.temp.cleanup()

    # -- helpers ----------------------------------------------------------
    @property
    def ai_config(self) -> Path:
        return self.config_home / "ai-team"

    @property
    def env_file(self) -> Path:
        return self.ai_config / ".env"

    @property
    def policy_file(self) -> Path:
        return self.ai_config / "ai-team-policy.json"

    @property
    def router_file(self) -> Path:
        return self.ai_config / "router.json"

    def write_env_file(self, content: str) -> None:
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.env_file.write_text(content, encoding="utf-8")

    def write_policy(self, model: str = "gemini-3.5-flash-lite") -> dict:
        policy = {
            "schema_version": 1,
            "router_free_routes": {
                role: [{"provider": "gemini", "model": model}]
                for role in sorted(FREE_ROLES)
            },
        }
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.policy_file.write_text(json.dumps(policy), encoding="utf-8")
        return policy

    def make_healthy_config(self) -> None:
        """Ключ + policy + router.json на все пять ролей (через sync)."""
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        self.write_policy()
        router = load_llm_router()
        router.sync_routes_with_policy()


# ---------------------------------------------------------------------------
# 1. Синхронизация policy ↔ router.json (фактические 5/5)
# ---------------------------------------------------------------------------

class SyncRoutesTests(EnvIsolation):

    def test_sync_makes_router_match_policy_for_all_five_roles(self):
        policy = self.write_policy()
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.router_file.write_text(json.dumps({
            "schema_version": 1,
            "roles": {
                "planner": [],                       # пропущена
                "coder": [{"provider": "gemini",
                           "model": "gemini-2.0-flash"}],   # чужая пара
                "reviewer": [{"provider": "tookenclub",
                              "model": "free"}],             # платный/неизвестный
            },
            "limits": {},
            "paid_roles": [],
        }), encoding="utf-8")

        router = load_llm_router()
        report = router.sync_routes_with_policy()

        config = router.load_config()
        for role in sorted(FREE_ROLES):
            expected = policy["router_free_routes"][role]
            self.assertEqual(config["roles"][role], expected,
                             f"роль {role} не синхронизирована")
        self.assertEqual(len(config["roles"]), 5)
        # Фактический результат 5/5: у каждой роли ровно свой policy-маршрут.
        ready = sum(1 for role in FREE_ROLES if config["roles"][role])
        self.assertEqual(ready, 5)

        self.assertEqual(report["roles"]["planner"]["added"],
                         [{"provider": "gemini",
                           "model": "gemini-3.5-flash-lite"}])
        self.assertIn({"provider": "gemini", "model": "gemini-2.0-flash"},
                      report["roles"]["coder"]["removed"])
        self.assertNotIn("tookenclub",
                         json.dumps(config))  # чужая пара вычищена
        mode = self.router_file.stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_sync_never_introduces_pairs_outside_policy(self):
        self.write_policy()
        router = load_llm_router()
        router.sync_routes_with_policy()
        policy_pairs = {
            (entry["provider"], entry["model"])
            for entries in json.loads(self.policy_file.read_text())[
                "router_free_routes"].values()
            for entry in entries
        }
        config = router.load_config()
        for role, routes in config["roles"].items():
            for route in routes:
                self.assertIn((route["provider"], route["model"]), policy_pairs,
                              f"роль {role}: пара вне policy после sync")

    def test_sync_refuses_broken_policy_and_keeps_router_json(self):
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.policy_file.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {},
            "router_paid_routes": [],   # легаси-поле запрещено
        }), encoding="utf-8")
        keep = json.dumps({"schema_version": 1, "roles": {"coder": [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"}]},
            "limits": {}, "paid_roles": []})
        self.router_file.write_text(keep, encoding="utf-8")

        router = load_llm_router()
        with self.assertRaises(RouterPolicyError):
            router.sync_routes_with_policy()
        self.assertEqual(self.router_file.read_text(encoding="utf-8"), keep)

    def test_sync_is_idempotent(self):
        self.write_policy()
        router = load_llm_router()
        router.sync_routes_with_policy()
        first = self.router_file.read_text(encoding="utf-8")
        report = router.sync_routes_with_policy()
        second = self.router_file.read_text(encoding="utf-8")
        self.assertEqual(first, second)
        for info in report["roles"].values():
            self.assertEqual(info["added"], [])
            self.assertEqual(info["removed"], [])


# ---------------------------------------------------------------------------
# 2. configure-provider: безопасное сохранение ключа (0600, без вывода)
# ---------------------------------------------------------------------------

class ConfigureProviderKeyTests(EnvIsolation):

    def _cli(self, argv: list[str]) -> tuple[int, str]:
        router = load_llm_router()
        buffer = io.StringIO()
        with redirect_stdout(buffer), patch.object(sys, "argv", ["llm_router.py"] + argv):
            code = router.main()
        return code, buffer.getvalue()

    def test_set_api_key_saved_0600_and_never_printed(self):
        code, out = self._cli([
            "add-provider", "--id", "demo", "--label", "Demo",
            "--base-url", "https://demo.example/v1",
            "--api-key-env", "GEMINI_API_KEY", "--billing-type", "free",
        ])
        self.assertEqual(code, 0, out)

        with patch("getpass.getpass", return_value=SECRET_VALUE):
            code, out = self._cli([
                "configure-provider", "--provider", "demo",
                "--api-key-env", "GEMINI_API_KEY", "--set-api-key",
            ])
        self.assertEqual(code, 0, out)
        self.assertNotIn(SECRET_VALUE, out)              # ключ не напечатан
        self.assertTrue(self.env_file.exists())
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)
        saved = self.env_file.read_text(encoding="utf-8")
        self.assertIn(f"GEMINI_API_KEY={SECRET_VALUE}", saved)
        self.assertIn("права 0600", out)

        # Повторный ввод НЕ перезаписывает существующий секрет.
        with patch("getpass.getpass", return_value="other-secret-value"):
            code, out = self._cli([
                "configure-provider", "--provider", "demo",
                "--api-key-env", "GEMINI_API_KEY", "--set-api-key",
            ])
        self.assertEqual(code, 0, out)
        self.assertIn("не перезаписан", out)
        self.assertNotIn("other-secret-value", self.env_file.read_text(
            encoding="utf-8"))
        self.assertNotIn("other-secret-value", out)

    def test_save_env_value_rejects_malformed_input(self):
        with self.assertRaises(ValueError):
            config_health.save_env_value("GEMINI_API_KEY", "bad\nvalue")
        with self.assertRaises(ValueError):
            config_health.save_env_value("BAD-NAME", "value")
        with self.assertRaises(ValueError):
            config_health.save_env_value("GEMINI_API_KEY", 'has"quote')
        self.assertFalse(self.env_file.exists())

    def test_save_env_value_status_and_loader_roundtrip(self):
        self.assertEqual(
            config_health.save_env_value("GEMINI_API_KEY", SECRET_VALUE),
            "saved")
        self.assertEqual(
            config_health.save_env_value("GEMINI_API_KEY", "other"),
            "exists")  # не перезаписан
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        router = load_llm_router()
        self.assertEqual(router.available_keys().get("GEMINI_API_KEY"),
                         SECRET_VALUE)
        self.assertEqual(os.environ.get("GEMINI_API_KEY"), SECRET_VALUE)


# ---------------------------------------------------------------------------
# 3. Реальный механизм загрузки ключей: CLI, Supervisor, Dispatcher, Telegram
# ---------------------------------------------------------------------------

class EntryPointKeyLoadingTests(EnvIsolation):

    def _subprocess_env(self) -> dict:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT)
        env.pop("AI_TEAM_ENV_FILE", None)
        return env

    def test_cli_diagnose_reads_saved_key(self):
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        proc = subprocess.run(
            [sys.executable, str(ROOT / "llm_router.py"), "diagnose"],
            cwd=str(ROOT), env=self._subprocess_env(),
            capture_output=True, text=True, timeout=120,
        )
        self.assertIn("Наличие ключей: GEMINI_API_KEY", proc.stdout)
        self.assertNotIn(SECRET_VALUE, proc.stdout + proc.stderr)

    def test_supervisor_doctor_reads_saved_key(self):
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        proc = subprocess.run(
            [sys.executable, "-m", "ai_team.supervisor", "doctor"],
            cwd=str(ROOT), env=self._subprocess_env(),
            capture_output=True, text=True, timeout=120,
        )
        self.assertIn("Конфигурация Router/policy", proc.stdout)
        self.assertIn("GEMINI_API_KEY", proc.stdout)
        self.assertNotIn(SECRET_VALUE, proc.stdout + proc.stderr)

    def test_dispatcher_check_reads_saved_key(self):
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        proc = subprocess.run(
            [sys.executable, "-m", "ai_team.dispatcher", "check"],
            cwd=str(ROOT), env=self._subprocess_env(),
            capture_output=True, text=True, timeout=120,
        )
        self.assertIn("Конфигурация Router/policy", proc.stdout)
        self.assertIn("GEMINI_API_KEY", proc.stdout)
        self.assertNotIn(SECRET_VALUE, proc.stdout + proc.stderr)

    def test_telegram_model_context_reads_saved_key(self):
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        from ai_team.telegram_controller import Controller
        module, config, policy, keys = Controller._load_model_context(None)
        self.assertEqual(keys.get("GEMINI_API_KEY"), SECRET_VALUE)
        self.assertIn("roles", config)
        self.assertIn("router_free_routes", policy)
        self.assertNotIn(SECRET_VALUE, json.dumps(
            {"config": config, "policy": policy}, default=str))


# ---------------------------------------------------------------------------
# 4. Безопасная реальная проверка Gemini API (без платных запросов)
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _limit: int) -> bytes:
        return self._payload


class CheckGeminiAccessTests(EnvIsolation):

    def test_missing_key_makes_no_network_call(self):
        router = load_llm_router()

        def forbidden_opener(request, timeout):
            raise AssertionError("сетевой вызов при отсутствующем ключе")

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = router.check_gemini_access(opener=forbidden_opener)
        self.assertEqual(code, 2)
        self.assertIn("запрос к API не выполнялся", buffer.getvalue())

    def test_successful_check_uses_only_get_models_and_hides_key(self):
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        self.write_policy()
        router = load_llm_router()
        payload = json.dumps({
            "models": [
                {"name": "models/gemini-3.5-flash-lite",
                 "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embedding-001",
                 "supportedGenerationMethods": ["embedContent"]},
            ]
        }).encode()
        seen = []

        def opener(request, timeout):
            seen.append(request)
            return _FakeResponse(payload)

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = router.check_gemini_access(opener=opener)
        out = buffer.getvalue()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].get_method(), "GET")
        self.assertTrue(seen[0].full_url.endswith("/models"))
        self.assertIn("генерации не выполнялись", out)
        for role in sorted(FREE_ROLES):
            self.assertIn(f"[{role}] gemini-3.5-flash-lite: найдена", out)
        self.assertNotIn(SECRET_VALUE, out)

    def test_http_401_reported_without_key_leak(self):
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        router = load_llm_router()
        import urllib.error

        def opener(request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 401, "unauthorized", {}, None)

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = router.check_gemini_access(opener=opener)
        out = buffer.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("HTTP 401", out)
        self.assertIn("ключ отклонён", out)
        self.assertNotIn(SECRET_VALUE, out)

    def test_cli_check_gemini_without_key_exits_2_offline(self):
        router = load_llm_router()
        buffer = io.StringIO()
        with redirect_stdout(buffer), patch.object(
                sys, "argv", ["llm_router.py", "check-gemini"]):
            code = router.main()
        self.assertEqual(code, 2)
        self.assertIn("не найден", buffer.getvalue())


# ---------------------------------------------------------------------------
# 5. Безопасное возобновление задачи (paused → dry-run → apply)
# ---------------------------------------------------------------------------

def _load_safe_resume():
    spec = importlib.util.spec_from_file_location(
        "_t_safe_resume", ROOT / "scripts" / "safe_resume.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class SafeResumeTests(EnvIsolation):

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        # Чистое дерево до создания задачи (validate_plan_baseline).
        (self.root / "file.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "file.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.email=t@t",
             "-c", "user.name=t", "commit", "-qm", "file"], check=True)
        from ai_team.task_store import TaskStore
        store = TaskStore(self.root)
        created = store.create("SAFE", "сделай задачу", [])
        item = store.load(created["id"])
        item.update({
            "status": "router_paused",
            "pause_stage": "plan",
            "planner_mode": "router",
            "auto_pipeline": True,
            "error": "RouterPausedError: нет бесплатного маршрута Planner",
        })
        store.save(item)
        self.task_id = item["id"]
        self.base_history = len(store.load(self.task_id).get("history") or [])
        self.safe_resume = _load_safe_resume()

    def _main(self, *extra: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = self.safe_resume.main(
                ["--root", str(self.root), "--id", self.task_id, *extra])
        return code, buffer.getvalue()

    def _status(self) -> tuple[str, int]:
        from ai_team.task_store import TaskStore
        item = TaskStore(self.root).load(self.task_id)
        return str(item.get("status")), len(item.get("history") or [])

    def test_state_is_reported_and_missing_task_is_honest(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = self.safe_resume.main(
                ["--root", str(self.root), "--id", "deadbeef00"])
        self.assertEqual(code, 1)
        self.assertIn("не найдена", buffer.getvalue())
        code, out = self._main()
        self.assertEqual(code, 2)  # конфигурации нет — отказ
        self.assertIn(f"status=router_paused", out)
        self.assertIn("ВОЗОБНОВЛЕНИЕ ОТКЛОНЕНО", out)
        status, history_len = self._status()
        self.assertEqual(status, "router_paused")
        self.assertEqual(history_len, self.base_history)

    def test_dry_run_confirms_config_but_changes_nothing(self):
        self.make_healthy_config()
        code, out = self._main()
        self.assertEqual(code, 0, out)
        self.assertIn("dry-run", out)
        status, history_len = self._status()
        self.assertEqual(status, "router_paused")   # ничего не менялось
        self.assertEqual(history_len, self.base_history)

    def test_apply_refused_without_healthy_config(self):
        code, out = self._main("--apply")
        self.assertEqual(code, 2)
        self.assertIn("ОТКЛОНЕНО", out)
        status, history_len = self._status()
        self.assertEqual(status, "router_paused")
        self.assertEqual(history_len, self.base_history)

    def test_apply_resumes_to_reviewed_after_owner_fix(self):
        self.make_healthy_config()
        # Гейт конфигурации проходит (локально, без сети).
        orchestrator_spec = importlib.util.spec_from_file_location(
            "_t_safe_resume_orch", ROOT / ".codex" / "tools" /
            "ai_team_orchestrator.py")
        orchestrator = importlib.util.module_from_spec(orchestrator_spec)
        sys.modules[orchestrator_spec.name] = orchestrator
        orchestrator_spec.loader.exec_module(orchestrator)
        self.assertTrue(orchestrator.use_router_mode("router", "planner"))

        plan_text = ("План\n1) Шаг\n"
                     "3) Разрешённые к изменению файлы:\n- `file.py`\n"
                     "4) Проверка\n")

        def fake_run_codex(prompt, workspace_root, sandbox, codex_bin,
                           timeout=None, **kwargs):
            return "отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            return ("Вердикт: APPROVE", "router")

        with patch.object(orchestrator, "generate_plan_for_item",
                          return_value=(plan_text, "router")), \
                patch.object(orchestrator, "run_tester_stage", return_value={
                    "status": "pass",
                    "checks": [{"name": "test_coverage", "result": "pass"}],
                    "findings": [],
                }), \
                patch.object(orchestrator, "run_codex",
                             side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review), \
                patch.object(self.safe_resume, "_load_orchestrator",
                             return_value=orchestrator):
            code, out = self._main("--apply")
        self.assertEqual(code, 0, out)
        status, history_len = self._status()
        self.assertEqual(status, "reviewed")
        self.assertGreater(history_len, self.base_history)  # штатная запись
        from ai_team.task_store import TaskStore
        item = TaskStore(self.root).load(self.task_id)
        self.assertNotIn("tookenclub", json.dumps(item))


# ---------------------------------------------------------------------------
# 6. Бесплатные маршруты не переключаются на платные
# ---------------------------------------------------------------------------

class PaidSwitchProtectionTests(EnvIsolation):

    def test_free_route_decision_drops_every_non_policy_pair(self):
        policy = self.write_policy()
        router = load_llm_router()
        config = router.default_config()
        config["roles"]["planner"] = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "tookenclub", "model": "free"},          # платный
            {"provider": "gemini", "model": "gemini-3-pro-preview"},  # вне policy
        ]
        config["paid_roles"] = ["planner"]
        from ai_team.router_routes import free_route_decision
        decision = free_route_decision("planner", "planner", config=config)
        self.assertEqual(
            decision["routes"],
            policy["router_free_routes"]["planner"],
            "в decision попала пара вне бесплатной policy")
        self.assertNotIn("tookenclub", json.dumps(decision))

    def test_policy_rejects_paid_provider_even_with_paid_roles_enabled(self):
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.policy_file.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {
                "planner": [{"provider": "tookenclub", "model": "free"}],
            },
        }), encoding="utf-8")
        from ai_team.router_policy import load_policy
        with self.assertRaises(RouterPolicyError):
            load_policy()

    def test_sync_removes_paid_looking_pairs_from_router_json(self):
        self.write_policy()
        self.router_file.write_text(json.dumps({
            "schema_version": 1,
            "roles": {
                "planner": [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "gemini", "model": "gemini-3-pro-preview"},
                ],
            },
            "limits": {},
            "paid_roles": ["planner"],   # явное платное разрешение роли
        }), encoding="utf-8")
        router = load_llm_router()
        router.sync_routes_with_policy()
        config = router.load_config()
        self.assertEqual(config["roles"]["planner"],
                         [{"provider": "gemini",
                           "model": "gemini-3.5-flash-lite"}])
        # sync не трогает paid_roles (это решение владельца, не маршруты),
        # но и вне policy платная пара в маршрутах не остаётся.
        self.assertEqual(config["paid_roles"], ["planner"])


# ---------------------------------------------------------------------------
# 7. Разрозненные источники ключей: readiness, acceptance-диагностика,
#    защита sync от затирания, видимость сохранённого ключа в процессе
# ---------------------------------------------------------------------------

class DistributedKeySourceFixesTests(EnvIsolation):

    def test_route_readiness_sees_saved_env_key(self):
        from ai_team.route_readiness import _key_presence
        # Без файла ключ честно отсутствует.
        present, name = _key_presence({"api_key_env": "GEMINI_API_KEY"})
        self.assertFalse(present)
        self.assertEqual(name, "GEMINI_API_KEY")
        # С сохранённым .env — присутствует (загрузчик поднимает файл).
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        present, name = _key_presence({"api_key_env": "GEMINI_API_KEY"})
        self.assertTrue(present, "readiness не увидел сохранённый ключ")
        self.assertEqual(name, "GEMINI_API_KEY")

    def test_acceptance_env_facts_sees_saved_env_key(self):
        from ai_team.acceptance import _env_facts
        self.write_env_file(f"GEMINI_API_KEY={SECRET_VALUE}\n")
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        facts = _env_facts(Path(self.temp.name))
        self.assertIn("GEMINI_API_KEY", facts.get("env_keys_present", []))
        # Только имена: значения в фактах нет.
        self.assertNotIn(SECRET_VALUE, json.dumps(facts))

    def test_sync_refuses_missing_policy_and_keeps_router_json(self):
        # Регрессия: sync без policy не должен молча затирать router.json
        # (инцидент реального запуска на машине).
        self.ai_config.mkdir(parents=True, exist_ok=True)
        keep = json.dumps({"schema_version": 1, "roles": {"coder": [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"}]},
            "limits": {}, "paid_roles": []})
        self.router_file.write_text(keep, encoding="utf-8")
        router = load_llm_router()
        with self.assertRaises(RouterPolicyError) as ctx:
            router.sync_routes_with_policy()
        self.assertIn("allow-route", str(ctx.exception))
        self.assertEqual(self.router_file.read_text(encoding="utf-8"), keep)

    def test_sync_refuses_empty_policy_that_would_wipe_routes(self):
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.policy_file.write_text(json.dumps({
            "schema_version": 1, "router_free_routes": {},
        }), encoding="utf-8")
        keep = json.dumps({"schema_version": 1, "roles": {"planner": [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"}]},
            "limits": {}, "paid_roles": []})
        self.router_file.write_text(keep, encoding="utf-8")
        router = load_llm_router()
        with self.assertRaises(RouterPolicyError):
            router.sync_routes_with_policy()
        self.assertEqual(self.router_file.read_text(encoding="utf-8"), keep)

    def test_sync_with_empty_policy_and_no_routes_is_allowed(self):
        # Пустая policy + пустой конфиг — синхронизация безопасна (no-op).
        self.ai_config.mkdir(parents=True, exist_ok=True)
        self.policy_file.write_text(json.dumps({
            "schema_version": 1, "router_free_routes": {},
        }), encoding="utf-8")
        router = load_llm_router()
        report = router.sync_routes_with_policy()
        self.assertEqual(report["roles"]["planner"]["total"], 0)

    def test_save_env_value_makes_key_visible_in_same_process(self):
        # До сохранения: загрузчик закэширован (файла нет).
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        router = load_llm_router()
        self.assertIsNone(router.available_keys().get("GEMINI_API_KEY"))
        # Сохранение сбрасывает кэш → тот же процесс видит ключ без force.
        config_health.save_env_value("GEMINI_API_KEY", SECRET_VALUE)
        self.assertEqual(router.available_keys().get("GEMINI_API_KEY"),
                         SECRET_VALUE)
        # Окружение не перезаписано, если переменная уже задана иначе.
        os.environ["OPENROUTER_API_KEY"] = "pre-set-value"
        config_health.save_env_value("OPENROUTER_API_KEY", "from-file-value")
        self.assertEqual(os.environ["OPENROUTER_API_KEY"], "pre-set-value")


class AskPolicyGateTests(EnvIsolation):
    """Команда ask использует только разрешённые policy-пары (и legacy, и
    динамические бесплатные); платные — только с явным --allow-paid."""

    def _run_ask(self, config: dict, registry, captured: dict, *extra: str):
        router = load_llm_router()

        class FakeResult:
            text = "ok"
            provider = "p"
            model = "m"
            attempts = 1
            total_tokens = 1

        class FakeModelRouter:
            def __init__(self, *, config=None, provider_registry=None, **kw):
                captured["config"] = config

            def generate(self, *a, **kw):
                return FakeResult()

        with patch.object(router, "load_config", return_value=config), \
                patch.object(router, "ProviderRegistry", return_value=registry), \
                patch.object(router, "ModelRouter", FakeModelRouter), \
                patch.object(sys, "argv", ["llm_router.py", "ask",
                                           "--role", "planner",
                                           "--prompt", "привет", *extra]):
            import io
            from contextlib import redirect_stdout
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = router.main()
        return code, buffer.getvalue()

    def test_dynamic_free_route_without_policy_is_excluded(self):
        self.write_policy()  # planner: только gemini/gemini-3.5-flash-lite
        router = load_llm_router()
        config = router.default_config()
        config["roles"]["planner"] = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "dyn", "model": "dyn-free-model"},  # вне policy
        ]
        registry = types.SimpleNamespace(
            provider_ids={"dyn"},
            provider=lambda pid: {"billing_type": "free", "enabled": True},
        )
        captured = {}
        code, out = self._run_ask(config, registry, captured)
        self.assertEqual(code, 0, out)
        self.assertEqual(
            captured["config"]["roles"]["planner"],
            [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
            "неподтверждённая динамическая пара не должна попасть в ask")

    def test_paid_route_requires_explicit_allow_paid_flag(self):
        self.write_policy()
        router = load_llm_router()
        config = router.default_config()
        config["roles"]["planner"] = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "paidyn", "model": "paid-model"},
        ]
        registry = types.SimpleNamespace(
            provider_ids={"paidyn"},
            provider=lambda pid: {"billing_type": "paid", "enabled": True,
                                  "allow_paid": True},
        )
        captured = {}
        code, out = self._run_ask(config, registry, captured)
        self.assertEqual(code, 0, out)
        self.assertEqual(
            captured["config"]["roles"]["planner"],
            [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
            "без --allow-paid платная пара исключена")
        captured = {}
        code, out = self._run_ask(config, registry, captured, "--allow-paid")
        self.assertEqual(code, 0, out)
        providers = {r["provider"] for r in captured["config"]["roles"]["planner"]}
        self.assertIn("paidyn", providers,
                      "явный --allow-paid владельца сохраняет платный путь")

    def test_no_duplicate_routes_when_pair_already_in_policy(self):
        # Динамический провайдер с парой, ЕСТЬ в policy: restrict уже
        # оставил пару — ask не должен дублировать её.
        self.write_policy()
        router = load_llm_router()
        config = router.default_config()
        # Сделаем dyn-провайдер носителем policy-пары нельзя (policy=fixed
        # gemini) — вместо этого: legacy-пара в config дважды не встретится.
        config["roles"]["planner"] = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
        ]
        registry = types.SimpleNamespace(
            provider_ids=set(),
            provider=lambda pid: {"billing_type": "free", "enabled": True},
        )
        captured = {}
        code, out = self._run_ask(config, registry, captured)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(captured["config"]["roles"]["planner"]), 1)


class AskPromptFileSafetyTests(EnvIsolation):
    """ask --prompt-file: защищённые/симлинки/ограничения — как у task-file."""

    def _ask_with_file(self, prompt_file, config=None, registry=None):
        router = load_llm_router()
        import io
        from contextlib import redirect_stdout

        class FakeResult:
            text = "ok"
            provider = "p"
            model = "m"
            attempts = 1
            total_tokens = 1

        called = {"generate": 0}

        class FakeModelRouter:
            def __init__(self, **kw):
                pass

            def generate(self, *a, **kw):
                called["generate"] += 1
                return FakeResult()

        config = config or router.default_config()
        registry = registry or types.SimpleNamespace(
            provider_ids=set(),
            provider=lambda pid: {"billing_type": "free", "enabled": True},
        )
        buffer = io.StringIO()
        with patch.object(router, "load_config", return_value=config), \
                patch.object(router, "ProviderRegistry", return_value=registry), \
                patch.object(router, "ModelRouter", FakeModelRouter), \
                patch.object(sys, "argv", ["llm_router.py", "ask",
                                           "--role", "general",
                                           "--prompt-file", str(prompt_file)]), \
                redirect_stdout(buffer):
            try:
                code = router.main()
            except RuntimeError as exc:
                return None, str(exc), called
        return code, buffer.getvalue(), called

    def test_protected_prompt_file_is_refused(self):
        for name in ("notes.env", "token.txt", "db.sqlite", "x.secret"):
            with self.subTest(name=name):
                target = Path(self.temp.name) / name
                target.write_text("текст", encoding="utf-8")
                code, out, called = self._ask_with_file(target)
                self.assertIsNone(code, f"защищённый файл {name} должен быть отклонён")
                self.assertIn("Защищённый файл", out)
                self.assertEqual(called["generate"], 0)

    def test_symlink_prompt_file_is_refused(self):
        real = Path(self.temp.name) / "real.txt"
        real.write_text("ок", encoding="utf-8")
        link = Path(self.temp.name) / "link.txt"
        link.symlink_to(real)
        code, out, called = self._ask_with_file(link)
        self.assertIsNone(code)
        self.assertIn("символьной ссылкой", out)
        self.assertEqual(called["generate"], 0)

    def test_missing_prompt_file_is_refused(self):
        code, out, called = self._ask_with_file(
            Path(self.temp.name) / "absent.txt")
        self.assertIsNone(code)
        self.assertIn("не найден", out)
        self.assertEqual(called["generate"], 0)

    def test_valid_prompt_file_is_used(self):
        good = Path(self.temp.name) / "prompt.txt"
        good.write_text("сделай отчёт", encoding="utf-8")
        code, out, called = self._ask_with_file(good)
        self.assertEqual(code, 0, out)
        self.assertEqual(called["generate"], 1)


if __name__ == "__main__":
    unittest.main()
