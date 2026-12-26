"""AUTONOMY REPAIR — конфигурация, секреты, бесплатные маршруты, восстановление.

Покрывает найденные проблемы класса Configuration/Provider/Router/Secrets:

1. RouterPolicyError «неизвестные или запрещённые поля» — строгая загрузка
   сохранена, добавлен `policy-repair` и понятная диагностика с именами полей.
2. `available_keys()` пуст — единый .env loader (config_health) поднимает
   сохранённые ключи для всех компонентов.
3. Сохранённые ключи не обнаруживаются — loader читает XDG .env /
   AI_TEAM_ENV_FILE / корень установки, не перезаписывая окружение.
4. Planner не выбирает подтверждённый бесплатный маршрут — диагностика
   объясняет, какой половине двойной конфигурации (policy/router.json) не
   хватает; `allow-route` — валидный писатель policy.
5. Несоответствие конфигурации реальной доступности — честная проверка
   billing/enabled/cooldown в диагностике.
6. Разные источники конфигурации у компонентов — один loader + preflight
   в Supervisor/Dispatcher/doctor.
7. Задача, застрявшая в paused/router_paused после починки причины —
   auth-восстановление в Dispatcher и `_watch_delay`.
"""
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

import ai_team.config_health as config_health
from ai_team.task_store import TaskStore

ROOT = Path(__file__).resolve().parents[1]

FREE_MODEL = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
ALL_ROLES = ("general", "planner", "coder", "reviewer", "tester")


def load_orchestrator():
    spec = importlib.util.spec_from_file_location(
        "ai_team_orchestrator_config_repair",
        ROOT / ".codex" / "tools" / "ai_team_orchestrator.py",
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_llm_router():
    spec = importlib.util.spec_from_file_location(
        "llm_router_config_repair", ROOT / "llm_router.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ConfigRepairFixture(unittest.TestCase):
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

    # -- helpers ----------------------------------------------------------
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

    def write_env_file(self, content: str, path: Path | None = None) -> Path:
        target = path or (self.config_dir / ".env")
        target.write_text(content, encoding="utf-8")
        return target

    def write_policy(self, roles: dict, path: Path | None = None) -> Path:
        target = path or (self.config_dir / "ai-team-policy.json")
        target.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": roles,
        }), encoding="utf-8")
        return target

    def write_router(self, roles: dict, path: Path | None = None) -> Path:
        target = path or (self.config_dir / "router.json")
        target.write_text(json.dumps({
            "schema_version": 1,
            "roles": roles,
        }), encoding="utf-8")
        return target

    def make_healthy_config(self) -> None:
        """Полная рабочая конфигурация: ключ, policy и router.json на 5 ролей."""
        self.write_env_file("GEMINI_API_KEY=test-key-not-a-secret\n")
        os.environ.pop("GEMINI_API_KEY", None)
        self._reset_loader()
        roles = {role: [dict(FREE_MODEL)] for role in ALL_ROLES}
        self.write_policy(roles)
        self.write_router(roles)


# ---------------------------------------------------------------------------
# 1–3: единый loader секретов и обнаружение сохранённых ключей
# ---------------------------------------------------------------------------

class EnvLoaderTests(ConfigRepairFixture):
    def test_saved_keys_in_xdg_env_are_discovered_by_available_keys(self):
        # «Сохранённые ранее ключи» в .env должны найтись без ручного export.
        self.write_env_file(
            "# комментарий\n"
            "GEMINI_API_KEY=saved-gemini-key\n"
            "export OPENROUTER_API_KEY='saved-openrouter-key'\n"
        )
        router = load_llm_router()
        keys = router.available_keys()
        self.assertEqual(keys.get("GEMINI_API_KEY"), "saved-gemini-key")
        self.assertEqual(keys.get("OPENROUTER_API_KEY"), "saved-openrouter-key")

    def test_real_environment_always_wins_over_env_file(self):
        os.environ["GEMINI_API_KEY"] = "from-shell"
        self.write_env_file("GEMINI_API_KEY=from-file\n")
        router = load_llm_router()
        self.assertEqual(router.available_keys().get("GEMINI_API_KEY"), "from-shell")

    def test_ai_team_env_file_override_is_honoured(self):
        custom = Path(self.temp.name) / "custom-keys.env"
        custom.write_text("GEMINI_API_KEY=custom-file-key\n", encoding="utf-8")
        os.environ["AI_TEAM_ENV_FILE"] = str(custom)
        loaded = config_health.load_local_env(force=True)
        self.assertIn(str(custom), loaded)
        self.assertEqual(os.environ.get("GEMINI_API_KEY"), "custom-file-key")

    def test_malformed_lines_and_empty_values_are_ignored_safely(self):
        self.write_env_file(
            "не строка ключа\n"
            "1BAD=name\n"
            "GEMINI_API_KEY=\n"
            "# EMPTY=\n"
            'OPENROUTER_API_KEY="quoted-key"\n'
        )
        loaded = config_health.load_local_env(force=True)
        self.assertIn(str(self.config_dir / ".env"), loaded)
        self.assertNotIn("GEMINI_API_KEY", os.environ)  # пустое значение не ставится
        self.assertEqual(os.environ.get("OPENROUTER_API_KEY"), "quoted-key")

    def test_loader_returns_paths_only_and_is_idempotent(self):
        self.write_env_file("GEMINI_API_KEY=hidden-value-xyz\n")
        first = config_health.load_local_env(force=True)
        self.assertTrue(all(isinstance(item, str) for item in first))
        self.assertNotIn("hidden-value-xyz", " ".join(first))
        # Повторный вызов не перечитывает файлы (идемпотентность).
        (self.config_dir / ".env").unlink()
        second = config_health.load_local_env()
        self.assertEqual(first, second)
        # Значение осталось в окружении компонентов.
        self.assertEqual(os.environ.get("GEMINI_API_KEY"), "hidden-value-xyz")

    def test_install_root_env_file_is_discovered(self):
        # README говорит «cp .env.example .env» в корне установки AI Team —
        # этот файл тоже должен подхватываться (источник №3).
        root_env = ROOT / ".env"
        created = not root_env.exists()
        try:
            root_env.write_text("GEMINI_API_KEY=install-root-key\n",
                                encoding="utf-8")
            config_health._env_loaded = False
            config_health._env_files_loaded = ()
            router = load_llm_router()
            self.assertEqual(router.available_keys().get("GEMINI_API_KEY"),
                             "install-root-key")
        finally:
            if created and root_env.exists():
                root_env.unlink()

    def test_symlinked_env_file_is_skipped(self):
        real = Path(self.temp.name) / "real.env"
        real.write_text("GEMINI_API_KEY=via-link\n", encoding="utf-8")
        link = self.config_dir / ".env"
        link.symlink_to(real)
        config_health.load_local_env(force=True)
        self.assertNotIn("GEMINI_API_KEY", os.environ)

    def test_environment_secret_resolver_uses_same_loader(self):
        # Единый discovery: dispatch-путь видит сохранённые ключи.
        from ai_team.provider_platform import EnvironmentSecretResolver
        self.write_env_file("GEMINI_API_KEY=resolver-key\n")
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        value = EnvironmentSecretResolver().resolve("GEMINI_API_KEY")
        self.assertEqual(value, "resolver-key")


# ---------------------------------------------------------------------------
# 1: строгая policy + ремонт легаси-файла
# ---------------------------------------------------------------------------

class PolicyRepairTests(ConfigRepairFixture):
    def _legacy_file(self) -> Path:
        path = self.config_dir / "ai-team-policy.json"
        path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": [dict(FREE_MODEL)]},
            "router_paid_routes": {"planner": [
                {"provider": "tookenclub", "model": "paid-model"}]},
            "legacy_extra": {"anything": True},
        }), encoding="utf-8")
        return path

    def test_strict_load_names_forbidden_fields_and_points_to_repair(self):
        from ai_team.router_policy import RouterPolicyError, load_policy
        self._legacy_file()
        with self.assertRaises(RouterPolicyError) as caught:
            load_policy()
        message = str(caught.exception)
        self.assertIn("router_paid_routes", message)
        self.assertIn("legacy_extra", message)
        self.assertIn("policy-repair", message)

    def test_repair_removes_forbidden_fields_and_keeps_valid_routes(self):
        from ai_team.router_policy import load_policy, repair_policy_file
        path = self._legacy_file()
        report = repair_policy_file(path)
        self.assertTrue(report["changed"])
        self.assertIn("router_paid_routes", report["removed_fields"])
        self.assertIn("legacy_extra", report["removed_fields"])
        policy = load_policy(path)  # после ремонта строгая загрузка проходит
        self.assertEqual(policy["router_free_routes"]["planner"], [dict(FREE_MODEL)])

    def test_repair_drops_unconfirmed_free_entries_with_report(self):
        from ai_team.router_policy import load_policy, repair_policy_file
        path = self.write_policy({"planner": [
            dict(FREE_MODEL),
            {"provider": "gemini", "model": "gemini-3-pro"},
        ]})
        report = repair_policy_file(path)
        self.assertTrue(report["changed"])
        self.assertEqual(len(report["rejected_routes"]), 1)
        self.assertIn("allow-list", report["rejected_routes"][0]["reason"])
        policy = load_policy(path)
        self.assertEqual(policy["router_free_routes"]["planner"], [dict(FREE_MODEL)])

    def test_repair_refuses_unsupported_schema_and_symlink(self):
        from ai_team.router_policy import RouterPolicyError, repair_policy_file
        path = self.config_dir / "ai-team-policy.json"
        path.write_text(json.dumps({"schema_version": 2}), encoding="utf-8")
        with self.assertRaises(RouterPolicyError):
            repair_policy_file(path)
        real = Path(self.temp.name) / "p.json"
        real.write_text(json.dumps({"schema_version": 1,
                                    "router_free_routes": {}}), encoding="utf-8")
        link = self.config_dir / "ai-team-policy.json"
        link.unlink()  # убрать файл schema-2 перед созданием symlink
        link.symlink_to(real)
        with self.assertRaises(RouterPolicyError):
            repair_policy_file(link)

    def test_policy_repair_cli_runs_and_reports(self):
        self._legacy_file()
        router = load_llm_router()
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer), patch.object(
                sys, "argv", ["llm_router.py", "policy-repair"]):
            code = router.main()
        self.assertEqual(code, 0)
        self.assertIn("router_paid_routes", buffer.getvalue())
        from ai_team.router_policy import load_policy
        load_policy()  # файл читается после ремонта


# ---------------------------------------------------------------------------
# 4: валидные писатели policy (allow-route / revoke-route)
# ---------------------------------------------------------------------------

class PolicyWriterTests(ConfigRepairFixture):
    def test_allow_route_adds_confirmed_free_pair_atomically(self):
        from ai_team.router_policy import allow_route, load_policy
        entry = allow_route("planner", "gemini", "gemini-3.5-flash-lite")
        self.assertEqual(entry, dict(FREE_MODEL))
        policy = load_policy()
        self.assertIn(dict(FREE_MODEL), policy["router_free_routes"]["planner"])
        mode = (self.config_dir / "ai-team-policy.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        # Повторное добавление не дублирует запись.
        allow_route("planner", "gemini", "gemini-3.5-flash-lite")
        policy = load_policy()
        self.assertEqual(policy["router_free_routes"]["planner"].count(dict(FREE_MODEL)), 1)

    def test_allow_route_rejects_paid_unconfirmed_and_unknown_role(self):
        from ai_team.router_policy import RouterPolicyError, allow_route
        with self.assertRaises(RouterPolicyError):
            allow_route("planner", "tookenclub", "paid-model")
        with self.assertRaises(RouterPolicyError):
            allow_route("planner", "gemini", "gemini-3-pro")
        with self.assertRaises(RouterPolicyError):
            allow_route("devops", "gemini", "gemini-3.5-flash-lite")

    def test_revoke_route_removes_pair(self):
        from ai_team.router_policy import allow_route, load_policy, revoke_route
        allow_route("coder", "gemini", "gemini-3.5-flash-lite")
        self.assertTrue(revoke_route("coder", "gemini", "gemini-3.5-flash-lite"))
        policy = load_policy()
        self.assertEqual(policy["router_free_routes"]["coder"], [])
        self.assertFalse(revoke_route("coder", "gemini", "gemini-3.5-flash-lite"))

    def test_set_route_warns_when_pair_missing_from_policy(self):
        router = load_llm_router()
        router.add_route("planner", "gemini", "gemini-3.5-flash-lite")
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            with patch.object(sys, "argv",
                              ["llm_router.py", "set-route", "--role", "planner",
                               "--provider", "gemini",
                               "--model", "gemini-3.5-flash-lite"]):
                code = router.main()
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("allow-route", output)


# ---------------------------------------------------------------------------
# 5 + 10: честная диагностика (ложные «готов», newline-баг, недоступность)
# ---------------------------------------------------------------------------

class DiagnosticsHonestyTests(ConfigRepairFixture):
    def test_diagnostics_output_has_real_newlines_not_literal_backslash_n(self):
        router = load_llm_router()
        output = router.render_diagnostics(
            config=router.default_config(),
            keys={},
            policy={"router_free_routes": {}},
        )
        self.assertIn("\n", output)
        self.assertNotIn("\\n", output)

    def test_diagnostics_explains_which_half_of_config_is_missing(self):
        router = load_llm_router()
        # Только policy, без router.json
        policy = {"schema_version": 1,
                  "router_free_routes": {"planner": [dict(FREE_MODEL)]}}
        output = router.render_diagnostics(
            config=router.default_config(), keys={}, policy=policy,
        )
        self.assertIn("нет совпадающего разрешённого бесплатного маршрута", output)
        self.assertIn("есть в policy, нет в router.json", output)
        self.assertIn("set-route", output)
        # Только router.json, без policy
        cfg = router.default_config()
        cfg["roles"]["planner"] = [dict(FREE_MODEL)]
        output = router.render_diagnostics(
            config=cfg, keys={}, policy={"router_free_routes": {}},
        )
        self.assertIn("есть в router.json, нет в policy", output)
        self.assertIn("allow-route", output)

    def test_diagnostics_reports_missing_key_and_never_prints_values(self):
        router = load_llm_router()
        cfg = router.default_config()
        cfg["roles"]["planner"] = [dict(FREE_MODEL)]
        policy = {"schema_version": 1,
                  "router_free_routes": {"planner": [dict(FREE_MODEL)]}}
        output = router.render_diagnostics(config=cfg, keys={}, policy=policy)
        self.assertIn("нет ключа", output)
        self.assertIn("GEMINI_API_KEY", output)
        self.assertNotIn("super-secret", output)

    def test_diagnostics_marks_route_in_cooldown_as_not_ready(self):
        import time
        cooldown = self.state_dir / "router-cooldowns.json"
        cooldown.write_text(json.dumps({
            "schema_version": 1,
            "routes": {"gemini/gemini-3.5-flash-lite": {
                "failures": 3, "status": 429,
                "retry_at": time.time() + 900,
            }},
        }), encoding="utf-8")
        router = load_llm_router()
        cfg = router.default_config()
        cfg["roles"]["planner"] = [dict(FREE_MODEL)]
        policy = {"schema_version": 1,
                  "router_free_routes": {"planner": [dict(FREE_MODEL)]}}
        output = router.render_diagnostics(
            config=cfg, keys={"GEMINI_API_KEY": "x"}, policy=policy,
        )
        self.assertIn("не готов", output)
        self.assertIn("cooldown", output)

    def test_disabled_or_non_free_catalog_provider_cannot_be_confirmed(self):
        # Кастомный провайдер, выключенный владельцем, не проходит подтверждение.
        catalog = self.config_dir / "providers.json"
        catalog.write_text(json.dumps({
            "schema_version": 1,
            "providers": [{
                "provider": "acme",
                "label": "Acme",
                "protocol": "openai-compatible",
                "base_url": "https://acme.example/v1",
                "api_key_env": "ACME_API_KEY",
                "enabled": False,
                "billing_type": "free",
                "models": [{"model_id": "acme-free", "capabilities": ["chat"]}],
            }],
        }), encoding="utf-8")
        from ai_team.router_policy import RouterPolicyError, allow_route
        with self.assertRaises(RouterPolicyError):
            allow_route("planner", "acme", "acme-free")


# ---------------------------------------------------------------------------
# 7: preflight — проверка конфигурации до запуска
# ---------------------------------------------------------------------------

class PreflightTests(ConfigRepairFixture):
    def test_missing_policy_is_reported_as_error(self):
        # #172: a missing policy file must not read as policy_ok=True.
        policy_path = self.config_dir / "ai-team-policy.json"
        if policy_path.exists():
            policy_path.unlink()
        report = config_health.preflight_report()
        self.assertFalse(report["policy_ok"])
        self.assertTrue(report["policy_error"])
        self.assertEqual(report["verdict"], "errors")
        text = "\n".join(config_health.format_preflight(report))
        self.assertIn("policy: ОШИБКА", text)

    def test_role_health_names_missing_policy(self):
        policy_path = self.config_dir / "ai-team-policy.json"
        if policy_path.exists():
            policy_path.unlink()
        health = config_health.role_route_health("planner")
        self.assertFalse(health["ready"])
        self.assertFalse(health["policy_ok"])
        self.assertTrue(any("policy отсутствует" in p for p in health["problems"]))

    def test_broken_policy_is_reported_as_error(self):
        (self.config_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {},
            "router_paid_routes": {},
        }), encoding="utf-8")
        report = config_health.preflight_report()
        self.assertEqual(report["verdict"], "errors")
        self.assertTrue(any("policy" in item for item in report["errors"]))
        text = "\n".join(config_health.format_preflight(report))
        self.assertIn("policy", text)
        self.assertIn("policy-repair", text)  # подсказка по ремонту видна

    def test_healthy_five_role_configuration_is_ok(self):
        self.make_healthy_config()
        report = config_health.preflight_report()
        self.assertEqual(report["verdict"], "ok", report)
        for role in ALL_ROLES:
            self.assertTrue(report["roles"][role]["ready"], role)
        self.assertIn("GEMINI_API_KEY", report["key_names"])
        # Значение ключа не покидает отчёт.
        self.assertNotIn("test-key-not-a-secret", json.dumps(report, default=str))

    def test_role_health_explains_missing_router_side(self):
        self.write_env_file("GEMINI_API_KEY=k\n")
        config_health._env_loaded = False
        config_health._env_files_loaded = ()
        self.write_policy({"planner": [dict(FREE_MODEL)]})
        health = config_health.role_route_health("planner")
        self.assertFalse(health["ready"])
        self.assertTrue(any("router.json" in p for p in health["problems"]))


# ---------------------------------------------------------------------------
# 7: восстановление после починки причины paused (Dispatcher + watch)
# ---------------------------------------------------------------------------

class _FakeRunner:
    def __init__(self):
        self.calls = []

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        return 0


class _CapturingSender:
    def __init__(self):
        self.events_list = []

    def __call__(self, event, text):
        self.events_list.append(event)

    def events(self, name=None):
        if name is None:
            return list(self.events_list)
        return [e for e in self.events_list if e == name]


class DispatcherAuthRecoveryTests(ConfigRepairFixture):
    def _make_dispatcher(self):
        from ai_team import dispatcher as disp
        from ai_team import notify as notify_mod
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir(exist_ok=True)
        self.runner = _FakeRunner()
        self.sender = _CapturingSender()
        now_value = 1_000_000.0
        notifier = notify_mod.Notifier(
            self.root, sender=self.sender, now=lambda: now_value)
        return disp.Dispatcher(
            self.root, runner=self.runner, notifier=notifier,
            interval=30.0, poll_seconds=60, now=lambda: now_value,
        )

    def _paused_task(self, error: str) -> dict:
        store = TaskStore(self.root)
        item = store.create("T", "request", [])
        item = store.load(item["id"])
        item.update({
            "status": "router_paused",
            "pause_stage": "plan",
            "planner_mode": "router",
            "error": error,
        })
        store.save(item)
        return item

    def test_stale_401_keeps_intervention_until_config_fixed(self):
        dispatcher = self._make_dispatcher()
        item = self._paused_task("RouterPausedError: HTTP 401 unauthorized")
        result = dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        self.assertIn("intervention_required", self.sender.events())

    def test_fixed_config_resumes_task_after_stale_401(self):
        dispatcher = self._make_dispatcher()
        item = self._paused_task("RouterPausedError: HTTP 401 unauthorized")
        dispatcher.step()  # фиксируем intervention до починки
        self.assertEqual(self.runner.calls, [])
        # Владелец чинит: ключ в .env + policy + router.json.
        self.make_healthy_config()
        result = dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])

    def test_watch_delay_recovers_after_fix_but_billing_stays_permanent(self):
        orchestrator = load_orchestrator()
        root = Path(self.temp.name) / "project"
        root.mkdir(exist_ok=True)
        auth_item = {
            "status": "router_paused", "pause_stage": "plan",
            "error": "RouterPausedError: ROUTER_STOP:auth_required:owner action",
        }
        # Без конфигурации — вмешательство (защита сохранена).
        delay, message = orchestrator._watch_delay(root, auth_item, 30, "codex", 5)
        self.assertIsNone(delay)
        self.assertIn("вмешательства", message.lower())
        # После починки — можно продолжать.
        self.make_healthy_config()
        delay, message = orchestrator._watch_delay(root, auth_item, 30, "codex", 5)
        self.assertIsNotNone(delay)
        self.assertNotIn("вмешательства", message.lower())
        # Billing-ошибка остаётся навсегда до вмешательства.
        billing_item = dict(auth_item, error="RouterPausedError: HTTP 402 payment")
        delay, message = orchestrator._watch_delay(root, billing_item, 30, "codex", 5)
        self.assertIsNone(delay)
        self.assertIn("вмешательства", message.lower())


# ---------------------------------------------------------------------------
# 6: пять ролей — полный аудит маршрутов
# ---------------------------------------------------------------------------

class FiveRoleAuditTests(ConfigRepairFixture):
    def test_all_five_roles_have_honest_route_health(self):
        self.make_healthy_config()
        for role in ALL_ROLES:
            health = config_health.role_route_health(role)
            self.assertTrue(health["ready"], f"{role}: {health['problems']}")
            self.assertEqual(len(health["matched"]), 1)

    def test_use_router_mode_and_free_route_decision_pass_for_planner(self):
        self.make_healthy_config()
        orchestrator = load_orchestrator()
        # Гейт, из-за которого задача cc81c9ce8b встала на паузу, теперь проходит.
        self.assertTrue(orchestrator.use_router_mode("router", "planner"))
        self.assertTrue(orchestrator.use_router_mode("auto", "planner"))
        router = load_llm_router()
        from ai_team.router_routes import free_route_decision
        decision = free_route_decision(
            "planner", "planner", config=router.load_config())
        self.assertEqual(decision["mode"], "free")
        self.assertEqual(decision["routes"], [dict(FREE_MODEL)])

    def test_no_configuration_still_fails_closed(self):
        # Ни policy, ни ключей: гейт по-прежнему ставит паузу, не платный fallback.
        orchestrator = load_orchestrator()
        from ai_team.router_policy import RouterPolicyError, approved_routes_for_role
        with self.assertRaises(orchestrator.RouterPausedError):
            orchestrator.use_router_mode("router", "planner")
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner")


# ---------------------------------------------------------------------------
# Сквозной тест: paused → починка конфигурации → автономное выполнение
# ---------------------------------------------------------------------------

class EndToEndRecoveryTests(ConfigRepairFixture):
    def test_paused_planner_task_runs_after_owner_fixes_config(self):
        orchestrator = load_orchestrator()
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir(exist_ok=True)
        # Git-минимум для TaskStore/оркестратора.
        import subprocess
        subprocess.run(["git", "-C", str(self.root), "init", "-q"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "--allow-empty", "-qm", "base"], check=True)

        # Файл закоммичен ДО создания задачи: рабочее дерево чистое,
        # baseline и текущий статус совпадают (validate_plan_baseline).
        (self.root / "file.txt").write_text("x\n", encoding="utf-8")
        import subprocess
        subprocess.run(["git", "-C", str(self.root), "add", "file.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "file"], check=True)
        store = TaskStore(self.root)
        created = store.create("E2E", "сделай задачу", [])
        item = store.load(created["id"])
        item.update({
            "status": "router_paused",
            "pause_stage": "plan",
            "planner_mode": "router",
            "auto_pipeline": True,
            "error": "RouterPausedError: нет бесплатного маршрута Planner",
        })
        store.save(item)
        args = SimpleNamespace(root=str(self.root), id=item["id"],
                               codex_bin="codex", timeout=10)

        # Фаза A: конфигурации нет — честная пауза. Гейт use_router_mode
        # срабатывает ДО обращения к модели, поэтому resume падает
        # RouterPausedError, а задача остаётся router_paused.
        with patch.object(orchestrator, "router_plan") as router_plan_mock:
            with self.assertRaises(orchestrator.RouterPausedError):
                orchestrator.resume_task(args)
            router_plan_mock.assert_not_called()  # ни одного обращения к модели
        self.assertEqual(store.load(item["id"])["status"], "router_paused")

        # Владелец устраняет причину: ключи + policy + router.json на 5 ролей.
        self.make_healthy_config()
        # Гейт теперь проходит (без сетевых запросов — только локальная проверка).
        self.assertTrue(orchestrator.use_router_mode("router", "planner"))

        # Фаза B: сквозное продолжение план → execute → review до reviewed.
        plan_text = ("План\n1) Шаг\n"
                     "3) Разрешённые к изменению файлы:\n- `file.txt`\n"
                     "4) Проверка\n")

        def fake_run_codex(prompt, workspace_root, sandbox, codex_bin,
                           timeout=None, **kwargs):
            return "отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            return ("Вердикт: APPROVE", "router")

        with patch.object(orchestrator, "generate_plan_for_item",
                          return_value=(plan_text, "router")), \
                patch.object(orchestrator, "run_codex",
                             side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review):
            code = orchestrator.resume_task(args)
        final = store.load(item["id"])
        self.assertEqual(code, 0)
        self.assertEqual(final["status"], "reviewed")
        self.assertNotIn("tookenclub", json.dumps(final))


# ---------------------------------------------------------------------------
# Защита от платных маршрутов на новых писателях
# ---------------------------------------------------------------------------

class PaidGuardOnNewWritersTests(ConfigRepairFixture):
    def test_allow_route_cannot_smuggle_paid_provider(self):
        from ai_team.router_policy import RouterPolicyError, allow_route
        with self.assertRaises(RouterPolicyError):
            allow_route("general", "tookenclub", "anything")
        # Даже если легаси-файл содержал платную пару — load её не пропустит.
        path = self.config_dir / "ai-team-policy.json"
        path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"general": [
                {"provider": "tookenclub", "model": "paid-model"}]},
        }), encoding="utf-8")
        from ai_team.router_policy import load_policy as _load
        with self.assertRaises(RouterPolicyError):
            _load(path)


if __name__ == "__main__":
    unittest.main()
