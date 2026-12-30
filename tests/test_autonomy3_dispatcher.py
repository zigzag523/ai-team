"""AUTONOMY 3.0 — Dispatcher lifecycle, recovery and router-safety tests.

Covers mandatory scenarios 12–17, 19, 20 plus orphaned workers, failure
backoff, auto-pipeline continuation and quota pauses.  No network and no model
calls: every execution path is intercepted by a fake runner or a fake quota
probe; the paid-route tests use a real Router Policy file.
"""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_team import dispatcher as disp
from ai_team import leases as leases_mod
from ai_team import notify as notify_mod
from ai_team import supervision as sup
from ai_team.router_policy import FREE_ROLES
from ai_team.task_store import TaskStore

TEAM_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR = TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"


def _spawn_owned_lease(root, task_id, holder):
    """Spawn-owned lease whose parent and runner are *holder* (own session)."""
    start = sup.pid_identity(holder.pid)
    pgid = os.getpgid(holder.pid)
    return leases_mod.acquire_lease(
        root, task_id, stage="execute",
        pid=holder.pid, identity=start,
        runner_pid=holder.pid, runner_starttime=start, runner_pgid=pgid,
        owner="spawn",
    )


def _dead_runner_lease(root, task_id):
    """Spawn-owned lease for a dead runner in a clean process group (orphan)."""
    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    start = sup.pid_identity(holder.pid)
    pgid = os.getpgid(holder.pid)
    holder.kill()
    holder.wait(timeout=5)
    return leases_mod.acquire_lease(
        root, task_id, stage="execute",
        pid=holder.pid, identity=start,
        runner_pid=holder.pid, runner_starttime=start, runner_pgid=pgid,
        owner="spawn",
    )


def load_orchestrator():
    spec = importlib.util.spec_from_file_location(
        "ai_team_orchestrator_autonomy3", ORCHESTRATOR)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


class CapturingSender:
    def __init__(self):
        self.records: list[tuple[str, str]] = []

    def __call__(self, event, text):
        self.records.append((event, text))

    def events(self, event=None):
        return [name for name, _ in self.records if event is None or name == event]


class FakeRunner:
    """Records orchestrator invocations and returns scripted exit codes."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.codes: list[int] = []
        self.handler = None  # optional callable(args) -> int | None

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        if self.handler is not None:
            result = self.handler(list(args))
            if result is not None:
                return result
        if self.codes:
            return self.codes.pop(0)
        return 0


class DispatcherFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._old_env = {name: os.environ.get(name)
                         for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME")}
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")

        def restore_env():
            for name, value in self._old_env.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore_env)

        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self._git("init")
        self._git("-c", "user.email=ai-team@test", "-c", "user.name=ai-team",
                  "commit", "--allow-empty", "-m", "baseline")
        (self.root / "file.txt").write_text("baseline\n", encoding="utf-8")
        self._git("add", "file.txt")
        self._git("-c", "user.email=ai-team@test", "-c", "user.name=ai-team",
                  "commit", "-m", "add file")

        self.store = TaskStore(self.root)
        self.runner = FakeRunner()
        self.sender = CapturingSender()
        self.now_value = 1_000_000.0
        self.notifier = notify_mod.Notifier(
            self.root, sender=self.sender, now=lambda: self.now_value)
        self.dispatcher = self.make_dispatcher()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args],
            capture_output=True, text=True, timeout=20, check=True)

    def make_dispatcher(self, **kwargs) -> disp.Dispatcher:
        kwargs.setdefault("runner", self.runner)
        kwargs.setdefault("notifier", self.notifier)
        kwargs.setdefault("interval", 30.0)
        kwargs.setdefault("poll_seconds", 60)
        kwargs.setdefault("now", lambda: self.now_value)
        return disp.Dispatcher(self.root, **kwargs)

    def create_task(self, status: str, **fields) -> dict:
        item = self.store.create(fields.pop("title", "Test task"),
                                 fields.pop("request", "Do the thing"), [])
        item = self.store.load(item["id"])
        item["status"] = status
        item.update(fields)
        self.store.save(item)
        return item

    def write_policy(self, free: dict) -> None:
        # AUTONOMY 2 policy schema: only confirmed FREE routes are allowed;
        # any paid/legacy key makes load_policy() fail closed.
        path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team" / "ai-team-policy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": free,
        }), encoding="utf-8")

    FREE_ROUTE = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}


class DispatcherCheckExitCodeTests(DispatcherFixture):
    """`dispatcher check` must treat an intentionally stopped stack as healthy.

    Regression: `check-dispatcher` exited 1 on a correctly stopped Supervisor
    only because the dispatcher heartbeat was absent; `supervisor doctor` and
    `supervisor status` already treat desired=stopped as healthy.
    """

    def _healthy_config(self) -> None:
        config = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team"
        config.mkdir(parents=True, exist_ok=True)
        (config / ".env").write_text("GEMINI_API_KEY=dummy-key\n", encoding="utf-8")
        self.write_policy({role: [self.FREE_ROUTE] for role in FREE_ROLES})
        spec = importlib.util.spec_from_file_location(
            "_t_disp_llm_router", TEAM_ROOT / "llm_router.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        module.sync_routes_with_policy()

    def _set_desired(self, desired: str) -> None:
        with sup.SupervisorStateStore(self.root).update() as state:
            state["desired"] = desired

    def _check(self) -> int:
        args = disp.build_parser().parse_args(["--root", str(self.root), "check"])
        return disp._cmd_check(args)

    def test_check_passes_when_stack_intentionally_stopped(self):
        self._healthy_config()
        self._set_desired("stopped")
        self.assertEqual(self._check(), 0)

    def test_check_fails_when_running_but_dispatcher_not_alive(self):
        self._healthy_config()
        self._set_desired("running")
        self.assertEqual(self._check(), 1)


# ---------------------------------------------------------------------------
# Сценарий 12: незавершённая задача возобновляется
# ---------------------------------------------------------------------------

class Scenario12ResumeTests(DispatcherFixture):
    def test_scenario12_unfinished_task_is_resumed(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])
        # Lease released after the run — no stale lease left behind.
        self.assertEqual(leases_mod.scan_leases(self.root), [])

    def test_scenario12_auto_pipeline_continues_with_watch(self):
        item = self.create_task("reviewed", auto_pipeline=True)
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls[0][0], "watch")
        self.assertEqual(self.runner.calls[0][1], item["id"])

    def test_manual_planned_task_is_never_executed_without_owner(self):
        # Owner confirmation is mandatory: no auto_pipeline → no execution.
        self.create_task("planned", auto_pipeline=False)
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])


# ---------------------------------------------------------------------------
# Сценарий 13: worktree не теряет изменения
# ---------------------------------------------------------------------------

class Scenario13WorktreeTests(DispatcherFixture):
    def test_scenario13_dispatcher_never_touches_user_changes(self):
        (self.root / "file.txt").write_text("user work in progress\n", encoding="utf-8")
        paths = ["file.txt"]
        hashes = {"file.txt": "recorded-hash"}
        item = self.create_task("interrupted", interrupted_stage="execute",
                                recovery_paths=paths, recovery_hashes=hashes)
        self.dispatcher.step()
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])
        # The dispatcher itself performed no writes into the worktree.
        self.assertEqual((self.root / "file.txt").read_text(encoding="utf-8"),
                         "user work in progress\n")
        status = subprocess.run(["git", "-C", str(self.root), "status", "--porcelain"],
                                capture_output=True, text=True, check=True).stdout
        self.assertIn("file.txt", status)

    def test_scenario13_real_resume_refuses_when_worktree_diverged(self):
        orchestrator = load_orchestrator()
        (self.root / "file.txt").write_text("changed after crash\n", encoding="utf-8")
        current_paths = orchestrator.git_status_paths(self.root)
        current_hashes = orchestrator.hash_dirty_paths(self.root, current_paths)
        # Record recovery state from an earlier moment, then let the file drift.
        item = self.create_task(
            "interrupted", interrupted_stage="plan",
            recovery_paths=current_paths,
            recovery_hashes={path: "stale-hash" for path in current_paths},
        )
        args = SimpleNamespace(root=str(self.root), id=item["id"],
                               codex_bin="codex", timeout=10)
        with self.assertRaises(RuntimeError):
            orchestrator.resume_task(args)
        # Nothing was rewritten: worktree and task status stay intact.
        self.assertEqual((self.root / "file.txt").read_text(encoding="utf-8"),
                         "changed after crash\n")
        self.assertEqual(self.store.load(item["id"])["status"], "interrupted")

    def test_scenario13_resume_succeeds_when_worktree_matches_recovery(self):
        orchestrator = load_orchestrator()
        (self.root / "file.txt").write_text("partial work\n", encoding="utf-8")
        paths = orchestrator.git_status_paths(self.root)
        hashes = orchestrator.hash_dirty_paths(self.root, paths)
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=paths, recovery_hashes=hashes,
                                baseline_paths=[], baseline_hashes={})
        args = SimpleNamespace(root=str(self.root), id=item["id"],
                               codex_bin="codex", timeout=10)
        # The plan stage needs a model: patch it out and verify state handling.
        with patch.object(orchestrator, "generate_plan_for_item",
                          return_value=("PLAN\nРазрешённые файлы: file.txt", "router")):
            orchestrator.resume_task(args)
        self.assertEqual(self.store.load(item["id"])["status"], "planned")
        self.assertEqual((self.root / "file.txt").read_text(encoding="utf-8"),
                         "partial work\n")


# ---------------------------------------------------------------------------
# Сценарий 14: устаревший lease обрабатывается безопасно
# ---------------------------------------------------------------------------

class Scenario14LeaseTests(DispatcherFixture):
    def test_scenario14_stale_lease_is_reclaimed_safely(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        _dead_runner_lease(self.root, item["id"])
        self.assertTrue(Path(leases_mod.lease_path(self.root, item["id"])).exists())
        reclaimed = leases_mod.reclaim_stale_leases(self.root)
        self.assertEqual([lease["task_id"] for lease in reclaimed], [item["id"]])
        self.assertEqual(leases_mod.scan_leases(self.root), [])
        # With the stale lease gone the task proceeds.
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")

    def test_scenario14_live_foreign_lease_blocks_double_execution(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        holder = subprocess.Popen(["sleep", "60"], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (holder.kill(), holder.wait(timeout=5)))
        _spawn_owned_lease(self.root, item["id"], holder)
        # Alive owner → never reclaimed, never overtaken.
        self.assertEqual(leases_mod.reclaim_stale_leases(self.root), [])
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [], "второй исполнитель не запущен")
        # Owner dies → the lease becomes stale and the task may continue.
        holder.kill()
        holder.wait(timeout=5)
        self.assertEqual(len(leases_mod.reclaim_stale_leases(self.root)), 1)
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")


# ---------------------------------------------------------------------------
# Сценарий 15: нет бесплатных моделей — задача на паузе, без busy loop
# ---------------------------------------------------------------------------

class Scenario15NoFreeRoutesTests(DispatcherFixture):
    def test_scenario15_task_stays_paused_without_free_routes(self):
        self.write_policy({"planner": []})
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="router", error="provider error")
        first = self.dispatcher.step()
        self.assertEqual(first["action"], "idle")
        # Sleep is clamped to the scan interval: cheap local re-checks, not a
        # busy loop and not a model-request loop.
        self.assertLessEqual(first["wait"], self.dispatcher.interval)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.store.load(item["id"])["status"], "router_paused")
        self.assertIn("no_free_routes", self.sender.events())
        # No busy loop: repeated steps keep waiting and do not re-notify.
        second = self.dispatcher.step()
        self.assertEqual(second["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(len(self.sender.events("no_free_routes")), 1)

    def test_scenario15_missing_policy_always_pauses_never_pays(self):
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="auto", error="x")
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])


# ---------------------------------------------------------------------------
# Сценарий 16: появился доступный маршрут — задача продолжается
# ---------------------------------------------------------------------------

class Scenario16RouteAvailableTests(DispatcherFixture):
    def test_scenario16_resume_starts_when_route_appears(self):
        self.write_policy({"planner": []})
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="router", error="cooldown")
        self.assertEqual(self.dispatcher.step()["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        # Owner adds an approved free route.
        self.write_policy({"planner": [dict(self.FREE_ROUTE)]})
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])

    def test_execute_router_pause_waits_for_coder_cooldown_then_resumes(self):
        self.write_policy({"coder": [dict(self.FREE_ROUTE)]})
        item = self.create_task("router_paused", pause_stage="execute", error="HTTP 429")
        with patch("ai_team.router_cooldowns.route_retry_at", return_value=self.now_value + 60):
            decision = self.dispatcher.decide(item, self.now_value)
        self.assertFalse(decision.run)
        self.assertGreater(decision.wait, 0)
        with patch("ai_team.router_cooldowns.route_retry_at", return_value=None):
            decision = self.dispatcher.decide(item, self.now_value + 61)
        self.assertTrue(decision.run)
        self.assertEqual(decision.args, ["resume", item["id"]])

    def test_recovered_auth_still_respects_cooldown(self):
        self.write_policy({"coder": [dict(self.FREE_ROUTE)]})
        item = self.create_task("router_paused", pause_stage="execute", error="HTTP 401")
        with patch("ai_team.config_health.auth_error_recovered", return_value=True) as recovered, \
             patch("ai_team.router_cooldowns.route_retry_at", return_value=self.now_value + 60):
            decision = self.dispatcher.decide(item, self.now_value)
        recovered.assert_called_once_with("coder")
        self.assertFalse(decision.run)
        self.assertGreater(decision.wait, 0)

    def test_scenario16_cooldown_defers_then_route_runs(self):
        self.write_policy({"planner": [dict(self.FREE_ROUTE)]})
        cooldown_path = (Path(os.environ["XDG_STATE_HOME"]) / "ai-team"
                         / "router-cooldowns.json")
        cooldown_path.parent.mkdir(parents=True, exist_ok=True)
        cooldown_path.write_text(json.dumps({
            "schema_version": 1,
            "routes": {"gemini/gemini-3.5-flash-lite": {
                "failures": 2,
                "status": 429,
                "retry_at": self.now_value + 500,
            }},
        }), encoding="utf-8")
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="router", error="rate limited")
        first = self.dispatcher.step()
        self.assertEqual(first["action"], "idle",
                         "маршрут в cooldown — возобновления ещё нет")
        self.assertEqual(self.runner.calls, [])
        # Cooldown expires.
        self.now_value += 600
        second = self.dispatcher.step()
        self.assertEqual(second["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])


# ---------------------------------------------------------------------------
# Сценарий 17: платный маршрут не используется автоматически
# ---------------------------------------------------------------------------

class Scenario17PaidSafetyTests(DispatcherFixture):
    def test_scenario17_paid_approval_never_substitutes_for_free_routes(self):
        # The owner explicitly approved paid planner usage (llm_router config)…
        config_path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team" / "router.json"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({
            "schema_version": 1,
            "paid_roles": ["planner"],
            "roles": {},
        }), encoding="utf-8")
        # …but the free allow-list is empty: the dispatcher must wait, never
        # fall back to the paid approval.
        self.write_policy({"planner": []})
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="router", error="x")
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [],
                         "платный маршрут не запускается автоматически")
        self.assertIn("no_free_routes", self.sender.events())
        # Tooken Club is not even a Router provider in AUTONOMY 2.
        import llm_router
        self.assertNotIn("tookenclub", set(llm_router.PROVIDERS))

    def test_scenario17_unconfirmed_or_paid_policy_fails_closed(self):
        # A paid/legacy key in the policy file is rejected outright…
        from ai_team.router_policy import RouterPolicyError, load_policy
        path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team" / "ai-team-policy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy_key = "router_" + "paid_routes"
        path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {},
            legacy_key: {"planner": [{"provider": "tookenclub",
                                      "model": "paid-model"}]},
        }), encoding="utf-8")
        with self.assertRaises(RouterPolicyError):
            load_policy()
        # …and the dispatcher treats the corrupt policy as "no free routes":
        # the task stays paused with no model calls.
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="router", error="x")
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.store.load(item["id"])["status"], "router_paused")

    def test_scenario17_unconfirmed_route_in_free_list_fails_closed(self):
        # A route outside the confirmed free allow-list cannot even be stored.
        from ai_team.router_policy import RouterPolicyError, load_policy
        path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team" / "ai-team-policy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": [
                {"provider": "gemini", "model": "gemini-3-pro"}]},
        }), encoding="utf-8")
        with self.assertRaises(RouterPolicyError):
            load_policy()
        item = self.create_task("router_paused", pause_stage="plan",
                                planner_mode="router", error="x")
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])

    def test_route_config_error_requires_owner_not_retries(self):
        item = self.create_task("router_paused", pause_stage="review",
                                reviewer_mode="router",
                                error="HTTP 401 unauthorized")
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        self.assertIn("intervention_required", self.sender.events())


# ---------------------------------------------------------------------------
# Сценарий 18: лимит repair-циклов не даёт ложного COMPLETE
# ---------------------------------------------------------------------------

class Scenario18RepairLimitTests(DispatcherFixture):
    def test_scenario18_repair_limit_ends_in_changes_required(self):
        orchestrator = load_orchestrator()
        item = self.create_task(
            "reviewed", auto_pipeline=True, repair_cycles=2,
            review_report="Замечания ревью.\nВердикт: CHANGES_REQUIRED")
        executed, reviewed = [], []

        def fake_execute(args):
            executed.append(args.id)
            current = self.store.load(args.id)
            current["status"] = "executed"
            self.store.save(current)

        def fake_review(args, current_paths, reviewer_mode, codex_bin, timeout,
                        **kwargs):
            reviewed.append(args.id)
            current = self.store.load(args.id)
            current["status"] = "reviewed"
            current["review_report"] = "Замечания ревью.\nВердикт: CHANGES_REQUIRED"
            self.store.save(current)
            return ("CHANGES_REQUIRED", "router")

        with patch.object(orchestrator, "execute_task", side_effect=fake_execute), \
                patch.object(orchestrator, "review_task",
                             side_effect=lambda args: fake_review(
                                 args, [], "auto", "codex", 10)):
            code = orchestrator.continue_auto_pipeline(self.root, item["id"],
                                                       "codex", 10)
        self.assertEqual(code, 1)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "changes_required",
                         "исчерпание лимита не должно быть COMPLETE/reviewed")
        self.assertIn("циклов исправления", final.get("error", ""))
        # The loop was bounded: it stopped instead of repairing forever.
        self.assertEqual(executed, [])
        self.assertEqual(reviewed, [])

    def test_repair_cycles_increment_until_bounded_stop(self):
        orchestrator = load_orchestrator()
        plan = ("План\n"
                "1) Шаг\n"
                "3) Разрешённые к изменению файлы:\n"
                "- `file.txt`\n"
                "4) Проверка\n")
        item = self.create_task(
            "reviewed", auto_pipeline=True, repair_cycles=0, plan=plan,
            review_report="Вердикт: CHANGES_REQUIRED")
        executed, reviewed = [], []

        def fake_execute(args):
            executed.append(args.id)
            current = self.store.load(args.id)
            current["status"] = "executed"
            self.store.save(current)

        def fake_review(args):
            reviewed.append(args.id)
            current = self.store.load(args.id)
            current["status"] = "reviewed"
            current["review_report"] = "Вердикт: CHANGES_REQUIRED"
            self.store.save(current)

        with patch.object(orchestrator, "execute_task", side_effect=fake_execute), \
                patch.object(orchestrator, "review_task", side_effect=fake_review):
            code = orchestrator.continue_auto_pipeline(self.root, item["id"],
                                                       "codex", 10)
        self.assertEqual(code, 1)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "changes_required")
        self.assertEqual(final.get("repair_cycles"), 2)
        self.assertEqual(len(executed), 2, "ровно MAX_REPAIR_CYCLES исправлений")
        self.assertEqual(len(reviewed), 2)


# ---------------------------------------------------------------------------
# Repair cycle: the re-execution starts from the post-execution snapshot
# ---------------------------------------------------------------------------

class RepairCycleBaselineTests(DispatcherFixture):
    def _item_with_snapshot(self, content: str) -> dict:
        orchestrator = load_orchestrator()
        plan = ("План\n1) Шаг\n3) Разрешённые к изменению файлы:\n- `file.txt`\n4) Проверка\n")
        item = self.create_task("planned", plan=plan, baseline_paths=[], baseline_hashes={},
                                after_paths=["file.txt"], repair_cycles=1)
        (self.root / "file.txt").write_text(content, encoding="utf-8")
        item["after_hashes"] = orchestrator.hash_dirty_paths(self.root, ["file.txt"])
        self.store.save(item)
        return item

    def test_repair_rerun_allows_known_post_execution_snapshot(self):
        orchestrator = load_orchestrator()
        item = self._item_with_snapshot("baseline\nimplementation\n")
        # The repair re-execution starts from the tree produced by the first
        # execution; that must not be reported as plan drift.
        orchestrator.validate_plan_baseline(item, self.root)

    def test_unexpected_drift_beyond_snapshot_still_refused(self):
        orchestrator = load_orchestrator()
        item = self._item_with_snapshot("baseline\nimplementation\n")
        (self.root / "file.txt").write_text(
            "baseline\nimplementation\nuser edit\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            orchestrator.validate_plan_baseline(item, self.root)
        # Non-isolated: the snapshot baseline is the post-execution tree, so a
        # later edit to an existing path is content drift, reported precisely.
        self.assertIn("Содержимое пользовательских изменений", str(ctx.exception))


# ---------------------------------------------------------------------------
# Сценарий 19: graceful shutdown не повреждает TaskStore
# ---------------------------------------------------------------------------

class Scenario19ShutdownTests(DispatcherFixture):
    def _spawn_dispatcher(self, *extra_args) -> subprocess.Popen:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(TEAM_ROOT)
        return subprocess.Popen(
            [sys.executable, "-m", "ai_team.dispatcher", "--root",
             str(self.root), "run", *extra_args],
            env=env, cwd=str(self.root), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def _wait_heartbeat(self, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            beat = sup.read_heartbeat(self.root, "dispatcher")
            if beat is not None and sup.process_matches(beat.get("pid"),
                                                        beat.get("identity")):
                return beat
            time.sleep(0.1)
        raise AssertionError("dispatcher heartbeat did not appear")

    def test_scenario19_sigterm_keeps_taskstore_intact(self):
        item = self.create_task("planned", auto_pipeline=False)
        process = self._spawn_dispatcher("--interval", "1")
        self.addCleanup(lambda: (process.poll() is None and process.kill(),
                                 process.wait(timeout=5)))
        self._wait_heartbeat()
        process.send_signal(signal.SIGTERM)
        stdout, _ = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0,
                         f"ожидался graceful exit: {stdout}")
        # TaskStore still loads, the task record is valid and uncorrupted.
        items = TaskStore(self.root).list()
        self.assertEqual([entry["id"] for entry in items], [item["id"]])
        loaded = TaskStore(self.root).load(item["id"])
        self.assertEqual(loaded["status"], "planned")
        self.assertIsInstance(loaded["revision"], int)
        state_dir = sup.supervision_dir(self.root)
        self.assertEqual(list(state_dir.glob("*.corrupt-*")), [])
        for path in state_dir.glob("*.json"):
            json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Сценарий 20: повторный запуск не создаёт дубликатов
# ---------------------------------------------------------------------------

class Scenario20DuplicateStartTests(DispatcherFixture):
    def test_scenario20_second_dispatcher_instance_exits_with_code_3(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(TEAM_ROOT)
        first = subprocess.Popen(
            [sys.executable, "-m", "ai_team.dispatcher", "--root",
             str(self.root), "run", "--interval", "1"],
            env=env, cwd=str(self.root), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (first.poll() is None and first.kill(),
                                 first.wait(timeout=5)))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            beat = sup.read_heartbeat(self.root, "dispatcher")
            if beat and sup.process_matches(beat.get("pid"), beat.get("identity")):
                break
            time.sleep(0.1)
        else:
            raise AssertionError("first dispatcher did not start")

        second = subprocess.run(
            [sys.executable, "-m", "ai_team.dispatcher", "--root",
             str(self.root), "run"],
            env=env, cwd=str(self.root), capture_output=True, text=True, timeout=30)
        self.assertEqual(second.returncode, 3,
                         f"второй экземпляр должен быть отклонён: {second.stdout}{second.stderr}")

        # Only one heartbeat/lease footprint exists while two attempted to run.
        self.assertEqual(len(list(sup.supervision_dir(self.root).glob(
            "heartbeat-dispatcher.json"))), 1)
        self.assertEqual(leases_mod.scan_leases(self.root), [])

        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=20)
        self.assertEqual(first.returncode, 0)

        # A restart after a graceful stop works and stays single-instance.
        third = subprocess.run(
            [sys.executable, "-m", "ai_team.dispatcher", "--root",
             str(self.root), "once"],
            env=env, cwd=str(self.root), capture_output=True, text=True, timeout=30)
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)

    def test_unit_single_instance_lock(self):
        other = self.make_dispatcher()
        self.dispatcher.acquire_instance_lock()
        try:
            with self.assertRaises(sup.DuplicateInstanceError):
                other.acquire_instance_lock()
        finally:
            self.dispatcher.release_instance_lock()
        other.acquire_instance_lock()  # free again after release
        other.release_instance_lock()


# ---------------------------------------------------------------------------
# Осиротевшие worker-процессы и активные этапы
# ---------------------------------------------------------------------------

class OrphanedWorkerTests(DispatcherFixture):
    def test_orphaned_executing_stage_is_marked_interrupted_then_resumed(self):
        (self.root / "file.txt").write_text("partial\n", encoding="utf-8")
        item = self.create_task("executing", active_stage="execute")

        def handler(args):
            # Simulate a successful resume advancing the task.
            current = self.store.load(item["id"])
            current["status"] = "planned"
            current["active_stage"] = ""
            self.store.save(current)
            return 0

        self.runner.handler = handler
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])
        intermediate = self.store.load(item["id"])
        # Recovery snapshot was recorded before resuming.
        self.assertIn(intermediate["status"], {"interrupted", "planned"})
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "planned")
        self.assertEqual((self.root / "file.txt").read_text(encoding="utf-8"),
                         "partial\n")

    def test_live_lock_holder_skips_task(self):
        item = self.create_task("executing", active_stage="execute")
        with leases_mod.hold_task_lock(self.root, item["id"]) as acquired:
            self.assertTrue(acquired)
            result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.store.load(item["id"])["status"], "executing")

    def test_restarted_dispatcher_reclaims_orphan_lease_before_work(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        _dead_runner_lease(self.root, item["id"])
        # Simulates run() startup: reclaim then dispatch.
        reclaimed = leases_mod.reclaim_stale_leases(self.root)
        self.assertEqual(len(reclaimed), 1)
        self.assertEqual(self.dispatcher.step()["action"], "ran")


# ---------------------------------------------------------------------------
# Backoff после неудачных попыток и интервенция
# ---------------------------------------------------------------------------

class FailureBackoffTests(DispatcherFixture):
    def test_repeated_failures_back_off_then_request_intervention(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        self.runner.codes = [2, 2, 2, 2]
        first = self.dispatcher.step()
        self.assertEqual(first["action"], "ran")
        # Immediate retry is suppressed by the failure backoff.
        second = self.dispatcher.step()
        self.assertEqual(second["action"], "idle")
        self.assertEqual(len(self.runner.calls), 1)
        # After the backoff expires the attempt repeats.
        self.now_value += 61
        self.assertEqual(self.dispatcher.step()["action"], "ran")
        self.now_value += 123
        self.assertEqual(self.dispatcher.step()["action"], "ran")
        # Third failure → owner alert, still no infinite loop.
        self.assertIn("intervention_required", self.sender.events())
        alerts = self.sender.events("intervention_required")
        self.assertEqual(len(alerts), 1)
        # Still inside the third failure's backoff window: no fourth attempt.
        self.now_value += 100
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(len(self.runner.calls), 3)
        self.assertEqual(len(self.sender.events("intervention_required")), 1)

    def test_planned_task_failure_counter_is_preserved_and_backs_off(self):
        # A planned auto-pipeline task is retried through `watch`. Its repeated
        # failures used to be dropped by _cleanup_flags (only PAUSED/RUNNING
        # statuses kept counters), so the dispatcher retried forever without
        # backoff/intervention (C50r9: second non-isolate task stuck `planned`).
        item = self.create_task("planned", auto_pipeline=True)
        self.runner.codes = [2] * 10
        actions = []
        for _ in range(8):
            actions.append(self.dispatcher.step()["action"])
            self.now_value += 61
        state = disp._load_dispatcher_state(self.root)
        entry = state["task_failures"].get(item["id"])
        self.assertIsNotNone(entry, "counter for a planned task was dropped")
        self.assertGreaterEqual(entry["count"], 3)
        self.assertIn("intervention_required", self.sender.events())
        # Backoff/intervention instead of a tight retry loop every scan.
        self.assertIn("idle", actions)
        self.assertLessEqual(len(self.runner.calls), 4)

    def test_progress_resets_failure_backoff(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        self.runner.codes = [2]

        def handler(args):
            if len(self.runner.calls) == 1:
                return 2  # first attempt fails
            current = self.store.load(item["id"])
            current["status"] = "planned"
            self.store.save(current)
            return 0

        self.runner.handler = handler
        self.dispatcher.step()
        self.now_value += 61
        self.dispatcher.step()
        state = disp._load_dispatcher_state(self.root)
        self.assertNotIn(item["id"], state["task_failures"],
                         "успешный прогресс сбрасывает backoff")


# ---------------------------------------------------------------------------
# Квота Codex: пауза и возобновление (Stage D)
# ---------------------------------------------------------------------------

class QuotaPauseTests(DispatcherFixture):
    def test_quota_blocked_pauses_without_busy_loop(self):
        probe_calls = []

        def probe(now):
            probe_calls.append(now)
            return False, "лимит исчерпан", 120.0

        dispatcher = self.make_dispatcher(quota_probe=probe)
        item = self.create_task("quota_paused", pause_stage="plan",
                                planner_mode="codex")
        result = dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])
        self.assertGreaterEqual(result["wait"], 15)
        dispatcher.step()
        self.assertEqual(len(probe_calls), 2, "probe вызывается, но без спама")
        self.assertEqual(self.runner.calls, [])

    def test_quota_available_resumes_task(self):
        dispatcher = self.make_dispatcher(
            quota_probe=lambda now: (True, "ок", 0.0))
        item = self.create_task("quota_paused", pause_stage="execute",
                                planner_mode="codex")
        result = dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])

    def test_unknown_quota_defers_instead_of_retrying_models(self):
        dispatcher = self.make_dispatcher(
            quota_probe=lambda now: (False, "неизвестно", 60.0))
        self.create_task("quota_paused", pause_stage="plan")
        result = dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])


# ---------------------------------------------------------------------------
# Ручное продолжение после лимита repair-циклов (Stage E: resume changes_required)
# ---------------------------------------------------------------------------

class ResumeChangesRequiredTests(DispatcherFixture):
    def test_resume_changes_required_starts_fresh_manual_repair_round(self):
        orchestrator = load_orchestrator()
        plan = ("План\n"
                "1) Шаг\n"
                "3) Разрешённые к изменению файлы:\n"
                "- `file.txt`\n"
                "4) Проверка\n")
        item = self.create_task(
            "changes_required", auto_pipeline=True, repair_cycles=2, plan=plan,
            review_report="Вердикт: CHANGES_REQUIRED",
            review_feedback="Исправь обработку файла",
            execution_report="прежний отчёт", allowed_paths=["file.txt"],
            after_paths=[], after_hashes={},
            baseline_paths=[], baseline_hashes={})
        prompts: list[str] = []

        def fake_run_codex(prompt, root, sandbox, codex_bin, timeout=None, **kwargs):
            prompts.append(prompt)
            return "новый отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            return ("Все замечания закрыты.\nВердикт: APPROVE", "router")

        with patch.object(orchestrator, "run_codex", side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review):
            args = SimpleNamespace(root=str(self.root), id=item["id"],
                                   codex_bin="codex", timeout=10)
            code = orchestrator.resume_task(args)
        self.assertEqual(code, 0)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "reviewed",
                         "ручное продолжение доводит задачу до завершения")
        self.assertEqual(final.get("repair_cycles"), 0,
                         "новый ручной цикл получает свежий лимит repair")
        self.assertTrue(prompts, "execute должен был выполниться")
        self.assertIn("Исправь обработку файла", prompts[0],
                      "контекст ревью сохраняется для исполнителя")

    def test_manual_repair_head_allowed_requires_approved_paths(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "app.py").write_text("v1\n", encoding="utf-8")
            (root / "other.py").write_text("o1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
            base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()

            (root / "app.py").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-am", "human fix"], check=True)
            item = {"status": "changes_required", "baseline_commit": base,
                    "allowed_paths": ["app.py"]}
            self.assertTrue(orchestrator.manual_repair_head_allowed(root, item),
                            "коммит в разрешённом пути — легитимный ручной фикс")

            (root / "other.py").write_text("o2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-am", "out of scope"], check=True)
            self.assertFalse(orchestrator.manual_repair_head_allowed(root, item),
                             "коммит вне allowed_paths не должен разрешать resume")

            self.assertFalse(orchestrator.manual_repair_head_allowed(
                root, {**item, "status": "interrupted"}),
                "дрifted HEAD не разрешается для статуса, отличного от changes_required")

    def test_router_review_evidence_includes_committed_manual_fix(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
            base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()

            (root / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\n\ndef safe_div(a, b):\n    return a / b if b else 0\n",
                encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-am", "human fix"], check=True)
            item = {"status": "changes_required", "baseline_commit": base,
                    "allowed_paths": ["app.py"],
                    "baseline_paths": [], "new_or_changed_paths": [],
                    "unexpected_paths": []}
            evidence = orchestrator.collect_router_review_evidence(root, item)
            self.assertIn("safe_div", evidence,
                          "закоммиченный ручной фикс должен попасть в ревью-контекст")

    def test_validate_plan_baseline_allows_scoped_manual_commit(self):
        orchestrator = load_orchestrator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
            (root / "app.py").write_text("v1\n", encoding="utf-8")
            (root / "other.py").write_text("o1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "base"], check=True)
            base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            item = {"status": "changes_required", "baseline_commit": base,
                    "allowed_paths": ["app.py"], "isolate": False,
                    "after_paths": [], "after_hashes": {}}

            (root / "app.py").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-am", "human fix"], check=True)
            orchestrator.validate_plan_baseline(item, root)  # scoped commit не блокирует

            (root / "other.py").write_text("o2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "commit", "-q", "-am", "out of scope"], check=True)
            with self.assertRaises(RuntimeError):
                orchestrator.validate_plan_baseline(item, root)

    def _changes_required_with_owner_commit(self, files: dict[str, str]):
        """Build a changes_required task whose failed snapshot is `file.txt`,
        then commit the owner's fix (optionally with out-of-scope files)."""
        orchestrator = load_orchestrator()
        plan = ("План\n"
                "1) Шаг\n"
                "3) Разрешённые к изменению файлы:\n"
                "- `file.txt`\n"
                "4) Проверка\n")
        item = self.create_task(
            "changes_required", auto_pipeline=True, repair_cycles=2, plan=plan,
            review_report="Вердикт: CHANGES_REQUIRED",
            review_feedback="Исправь обработку файла",
            execution_report="прежний отчёт", allowed_paths=["file.txt"],
            after_paths=["file.txt"], after_hashes={"file.txt": "failed-snapshot"},
            baseline_paths=[], baseline_hashes={},
            baseline_commit=self._git("rev-parse", "HEAD").stdout.strip(),
        )
        for name, content in files.items():
            (self.root / name).write_text(content, encoding="utf-8")
        self._git("add", "-A")
        self._git("-c", "user.email=ai-team@test", "-c", "user.name=ai-team",
                  "commit", "-q", "-m", "owner manual fix")
        return orchestrator, item

    def _run_retry(self, orchestrator, item):
        prompts: list[str] = []

        def fake_run_codex(prompt, root, sandbox, codex_bin, timeout=None, **kwargs):
            prompts.append(prompt)
            return "новый отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            return ("Все замечания закрыты.\nВердикт: APPROVE", "router")

        with patch.object(orchestrator, "run_codex", side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review):
            args = SimpleNamespace(root=str(self.root), id=item["id"],
                                   codex_bin="codex", timeout=10)
            code = orchestrator.retry_task(args)
        return code, prompts

    def test_retry_after_committed_manual_repair_uses_fresh_budget(self):
        """Regression: `retry` on `changes_required` used to refuse as soon as
        the tree differed from the post-failure snapshot — including the
        legitimate owner-committed fix inside the allowed paths (the same case
        `resume` accepts). The CLI told the owner to recreate the plan, although
        the plan is valid, and the committed repair was silently rejected."""
        orchestrator, item = self._changes_required_with_owner_commit(
            {"file.txt": "owner fix\n"})
        code, prompts = self._run_retry(orchestrator, item)
        self.assertEqual(code, 0)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(final.get("repair_cycles"), 0,
                         "retry после закоммиченного repair должен дать свежий лимит")
        self.assertTrue(prompts, "execute должен был выполниться")
        self.assertIn("Исправь обработку файла", prompts[0])

    def test_retry_after_out_of_scope_committed_repair_is_refused(self):
        """Security boundary: a committed repair that touches a path outside the
        approved plan must not make `retry` accept the tree (nor reset the
        budget); the task stays changes_required with a clean error."""
        orchestrator, item = self._changes_required_with_owner_commit({
            "file.txt": "owner fix\n",
            "other.py": "OUT_OF_SCOPE = 1\n",
        })
        with self.assertRaises(RuntimeError) as ctx:
            self._run_retry(orchestrator, item)
        self.assertIn("изменилось после ошибки", str(ctx.exception))
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "changes_required")
        self.assertEqual(final.get("repair_cycles"), 2)

    def test_resume_manual_repair_survives_workspace_reload(self):
        """Regression: resolve_task_workspace reloads the task from the store
        (isolated worktree), so the fresh repair budget must be re-applied after
        the reload; otherwise a manual round is immediately capped by the old
        cycle count and the second review stops instead of repairing."""
        orchestrator = load_orchestrator()
        plan = ("План\n"
                "1) Шаг\n"
                "3) Разрешённые к изменению файлы:\n"
                "- `file.txt`\n"
                "4) Проверка\n")
        item = self.create_task(
            "changes_required", auto_pipeline=True, repair_cycles=2, plan=plan,
            review_report="Вердикт: CHANGES_REQUIRED",
            review_feedback="Исправь обработку файла",
            execution_report="прежний отчёт", allowed_paths=["file.txt"],
            after_paths=[], after_hashes={},
            baseline_paths=[], baseline_hashes={})

        original_resolve = orchestrator.resolve_task_workspace

        def reloading_resolve(root, store, current, allow_head_drift=False):
            _, resolved = original_resolve(root, store, current)
            # Simulate the store reload that happens for an isolated worktree.
            return root, store.load(item["id"])

        prompts: list[str] = []

        def fake_run_codex(prompt, root, sandbox, codex_bin, timeout=None, **kwargs):
            prompts.append(prompt)
            return "новый отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            return ("Все замечания закрыты.\nВердикт: APPROVE", "router")

        with patch.object(orchestrator, "resolve_task_workspace",
                          side_effect=reloading_resolve), \
                patch.object(orchestrator, "run_codex",
                             side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review):
            args = SimpleNamespace(root=str(self.root), id=item["id"],
                                   codex_bin="codex", timeout=10)
            code = orchestrator.resume_task(args)
        self.assertEqual(code, 0)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(final.get("repair_cycles"), 0,
                         "свежий лимит repair после ручного ремонта должен выжить "
                         "перезагрузку worktree")
        self.assertTrue(prompts, "execute должен был выполниться")

    def test_resume_manual_repair_allows_second_repair_cycle(self):
        """After manual repair the budget is fresh: a CHANGES_REQUIRED review
        on the resumed round must run another execute+review (cycles 0 -> 1)
        instead of stopping immediately at the old limit."""
        orchestrator = load_orchestrator()
        plan = ("План\n"
                "1) Шаг\n"
                "3) Разрешённые к изменению файлы:\n"
                "- `file.txt`\n"
                "4) Проверка\n")
        item = self.create_task(
            "changes_required", auto_pipeline=True, repair_cycles=2, plan=plan,
            review_report="Вердикт: CHANGES_REQUIRED",
            review_feedback="Исправь обработку файла",
            execution_report="прежний отчёт", allowed_paths=["file.txt"],
            after_paths=[], after_hashes={},
            baseline_paths=[], baseline_hashes={})

        original_resolve = orchestrator.resolve_task_workspace

        def reloading_resolve(root, store, current, allow_head_drift=False):
            _, resolved = original_resolve(root, store, current)
            # Simulate the store reload that happens for an isolated worktree.
            return root, store.load(item["id"])

        counts = {"execute": 0, "review": 0}

        def fake_run_codex(prompt, root, sandbox, codex_bin, timeout=None, **kwargs):
            counts["execute"] += 1
            return "новый отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            n = counts["review"]
            counts["review"] += 1
            content = ("Вердикт: CHANGES_REQUIRED" if n == 0
                       else "Все замечания закрыты.\nВердикт: APPROVE")
            return (content, "router")

        with patch.object(orchestrator, "resolve_task_workspace",
                          side_effect=reloading_resolve), \
                patch.object(orchestrator, "run_codex",
                             side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review):
            args = SimpleNamespace(root=str(self.root), id=item["id"],
                                   codex_bin="codex", timeout=10)
            code = orchestrator.resume_task(args)
        final = self.store.load(item["id"])
        self.assertEqual(code, 0)
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(counts["execute"], 2,
                         "после ручного ремонта должен выполниться новый execute")
        self.assertEqual(counts["review"], 2,
                         "должно быть два ревью: resumed (CHANGES_REQUIRED) "
                         "+ repair (APPROVE)")
        self.assertEqual(final["repair_cycles"], 1,
                         "свежий лимит даёт ровно один новый цикл")

    def test_resume_rejects_unsupported_status(self):
        orchestrator = load_orchestrator()
        item = self.create_task("planned", auto_pipeline=False)
        args = SimpleNamespace(root=str(self.root), id=item["id"],
                               codex_bin="codex", timeout=10)
        with self.assertRaises(RuntimeError):
            orchestrator.resume_task(args)

    def _manual_repair_repo(self, *, commit_fix: bool, dirty_out_of_scope: bool = False):
        """Temp repo: last execute left app.py dirty; the owner then either
        commits a scoped fix, edits it uncommitted, or dirties an out-of-scope file."""
        orchestrator = load_orchestrator()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "T"], check=True)
        (root / "app.py").write_text("base\n", encoding="utf-8")
        (root / "other.py").write_text("o1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
        base = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        store = TaskStore(root)
        item = store.create("manual repair retry", "fix the bug", [])
        plan = ("План\n"
                "1) Шаг\n"
                "3) Разрешённые к изменению файлы:\n"
                "- `app.py`\n"
                "4) Проверка\n")
        item.update({
            "status": "changes_required",
            "auto_pipeline": True,
            "plan": plan,
            "baseline_commit": base,
            "allowed_paths": ["app.py"],
            "isolate": False,
            "after_paths": ["app.py"],
            "after_hashes": {},
            "baseline_paths": [],
            "baseline_hashes": {},
            "repair_cycles": 2,
        })
        store.save(item)
        # Last executor state: app.py modified and uncommitted (the retry snapshot).
        (root / "app.py").write_text("v1\n", encoding="utf-8")
        item["after_hashes"] = orchestrator.hash_dirty_paths(root, ["app.py"])
        store.save(item)
        if commit_fix:
            (root / "app.py").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "human fix"], check=True)
        if dirty_out_of_scope:
            (root / "other.py").write_text("o2\n", encoding="utf-8")
        args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="unused", timeout=10)
        return orchestrator, store, args

    def _run_retry_with_mocked_pipeline(self, orchestrator, store, args):
        """Run retry through the real resume/execute/review path with the
        model calls stubbed; returns (code, final item, counts)."""
        counts = {"execute": 0, "review": 0}

        def fake_run_codex(prompt, root, sandbox, codex_bin, timeout=None, **kwargs):
            counts["execute"] += 1
            return "новый отчёт исполнителя"

        def fake_generate_review(root, task, current, mode, codex_bin, timeout,
                                 lock_root=None):
            counts["review"] += 1
            return ("Все замечания закрыты.\nВердикт: APPROVE", "router")

        with patch.object(orchestrator, "run_codex", side_effect=fake_run_codex), \
                patch.object(orchestrator, "generate_review_for_item",
                             side_effect=fake_generate_review):
            code = orchestrator.retry_task(args)
        return code, store.load(args.id), counts

    def test_retry_changes_required_committed_fix_in_allowed_paths(self):
        """Regression: after changes_required the owner commits a scoped fix and
        runs `retry`; it must continue in the same workspace with a fresh budget
        and reach reviewed (resume already allowed the commit)."""
        orchestrator, store, args = self._manual_repair_repo(commit_fix=True)
        code, final, counts = self._run_retry_with_mocked_pipeline(orchestrator, store, args)
        self.assertEqual(code, 0)
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(final["repair_cycles"], 0,
                         "ручной ремонт должен получить свежий лимит repair")
        self.assertEqual(counts["execute"], 1, "должен выполниться один новый execute")
        self.assertEqual((Path(args.root) / "app.py").read_text(encoding="utf-8"), "v2\n",
                         "закоммиченный фикс владельца не должен потеряться")

    def test_retry_changes_required_uncommitted_allowed_edit_resets_budget(self):
        """Uncommitted owner edits are a manual repair too: retry must accept
        them (like resume) and reset the cycle budget."""
        orchestrator, store, args = self._manual_repair_repo(commit_fix=False)
        (Path(args.root) / "app.py").write_text("v3\n", encoding="utf-8")
        code, final, counts = self._run_retry_with_mocked_pipeline(orchestrator, store, args)
        self.assertEqual(code, 0)
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(final["repair_cycles"], 0)
        self.assertEqual(counts["execute"], 1)

    def test_retry_changes_required_out_of_scope_change_still_refused(self):
        """The manual-repair exemption must not open the plan scope: an
        out-of-scope uncommitted edit or commit still refuses the retry and
        leaves the task record unchanged."""
        orchestrator, store, args = self._manual_repair_repo(commit_fix=True, dirty_out_of_scope=True)
        with patch.object(orchestrator, "resume_task", return_value=0) as resume:
            with self.assertRaises(RuntimeError):
                orchestrator.retry_task(args)
            resume.assert_not_called()
        self.assertEqual(store.load(args.id)["status"], "changes_required")

        # Same for an out-of-scope commit on top of the scoped fix.
        orchestrator2, store2, args2 = self._manual_repair_repo(commit_fix=True)
        (Path(args2.root) / "other.py").write_text("o2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(Path(args2.root)), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(Path(args2.root)), "commit", "-qm", "out of scope"], check=True)
        with patch.object(orchestrator2, "resume_task", return_value=0) as resume2:
            with self.assertRaises(RuntimeError):
                orchestrator2.retry_task(args2)
            resume2.assert_not_called()
        self.assertEqual(store2.load(args2.id)["status"], "changes_required")


class IsolateCommittedRepairTests(DispatcherFixture):
    """#278: retry/resume after an owner-committed fix must work in an isolated
    worktree (HEAD drift) while still refusing out-of-scope commits."""

    def _git_in(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args],
                              capture_output=True, text=True, timeout=20, check=True)

    def _make_isolated_worktree(self, item, commit_files):
        baseline = self._git("rev-parse", "HEAD").stdout.strip()
        item["baseline_commit"] = baseline
        self.store.save(item)
        wt = self.root.parent / (self.root.name + "-wt-" + item["id"][:8])
        self._git("worktree", "add", "-b", f"ai-team/task-{item['id']}", str(wt), baseline)
        for rel, content in commit_files.items():
            target = wt / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self._git_in(wt, "add", "-A")
        self._git_in(wt, "-c", "user.email=ai-team@test", "-c", "user.name=ai-team",
                     "commit", "-m", "owner repair")
        item["worktree"] = {
            "schema_version": 1, "state": "needs_review", "issue": "head_mismatch",
            "task_id": item["id"], "project_root": str(self.root),
            "path": str(wt), "branch": f"ai-team/task-{item['id']}",
            "base_commit": baseline, "updated_at": "2026-12-30T00:00:00+00:00",
        }
        self.store.save(item)
        return wt

    def test_resolve_allows_scoped_head_drift_for_manual_retry(self):
        orchestrator = load_orchestrator()
        item = self.create_task("changes_required", isolate=True, allowed_paths=["file.txt"],
                                baseline_paths=[], baseline_hashes={},
                                after_paths=[], after_hashes={})
        wt = self._make_isolated_worktree(item, {"file.txt": "owner fix\n"})
        resolved, latest = orchestrator.resolve_task_workspace(
            self.root, self.store, item, allow_head_drift=True)
        self.assertEqual(resolved, wt, "разрешённый коммит в worktree не должен блокировать retry")
        self.assertEqual(latest["status"], "changes_required")
        with self.assertRaises(RuntimeError):
            # Strict resolution (non-manual stages) must still refuse the drift.
            orchestrator.resolve_task_workspace(self.root, self.store, item)

    def test_resolve_refuses_out_of_scope_head_drift(self):
        orchestrator = load_orchestrator()
        item = self.create_task("changes_required", isolate=True, allowed_paths=["file.txt"],
                                baseline_paths=[], baseline_hashes={},
                                after_paths=[], after_hashes={})
        self._make_isolated_worktree(item, {"other.txt": "oops\n"})
        with self.assertRaises(RuntimeError):
            orchestrator.resolve_task_workspace(
                self.root, self.store, item, allow_head_drift=True)

    def test_manual_repair_round_refuses_out_of_scope_later_commit(self):
        orchestrator = load_orchestrator()
        item = self.create_task("changes_required", isolate=True, allowed_paths=["file.txt"],
                                baseline_paths=[], baseline_hashes={},
                                after_paths=[], after_hashes={})
        wt = self._make_isolated_worktree(item, {"file.txt": "fix\n"})
        item["manual_repair_round"] = {
            "base": item["baseline_commit"],
            "head": orchestrator.git_head_commit(wt),
        }
        self.store.save(item)
        self.assertTrue(orchestrator.manual_repair_round_allowed(item, wt))
        # A second, out-of-scope commit breaks the whole round.
        (wt / "other.txt").write_text("oops\n", encoding="utf-8")
        self._git_in(wt, "add", "-A")
        self._git_in(wt, "-c", "user.email=ai-team@test", "-c", "user.name=ai-team",
                     "commit", "-m", "out of scope")
        self.store.save(item)
        self.assertFalse(orchestrator.manual_repair_round_allowed(item, wt))


class TaskPauseNotificationTests(DispatcherFixture):
    def test_pause_notification_sent_once_per_status(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        # Resume attempt ends with a quota pause (route/quota disappeared).
        def handler(args):
            current = self.store.load(item["id"])
            current["status"] = "quota_paused"
            current["pause_stage"] = "plan"
            self.store.save(current)
            return 0

        self.runner.handler = handler
        self.dispatcher.quota_probe = lambda now: (True, "ок", 0.0)
        self.dispatcher.step()
        self.assertEqual(self.sender.events("task_paused"), ["task_paused"])
        # A later attempt that ends in the same pause must not re-alert.
        self.dispatcher.step()
        self.assertEqual(len(self.sender.events("task_paused")), 1,
                         "уведомление о паузе дедуплицируется по статусу")
        self.assertEqual(self.store.load(item["id"])["status"], "quota_paused")


# ---------------------------------------------------------------------------
# RECOVERY-HARDEN-001: corrupt persisted state, poisoned backoff, fail-open
# cooldown checks and per-task failure isolation (all offline/deterministic)
# ---------------------------------------------------------------------------

class RecoveryHardeningTests(DispatcherFixture):
    def _write_dispatcher_state(self, payload: dict) -> Path:
        path = disp.dispatcher_state_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _quarantine_files(self) -> list[Path]:
        directory = disp.dispatcher_state_path(self.root).parent
        return sorted(directory.glob(f"{disp.DISPATCHER_STATE_FILE}.corrupt-*"))

    def test_record_failure_survives_untrusted_counts(self):
        tid = "abcdef0123"
        for bad in ("x", None, 10 ** 6, [1], {"n": 1}, 2.5, True, -5, 0):
            with self.subTest(bad=repr(bad)):
                state = {"task_failures": {tid: {
                    "count": bad, "next_retry_at": "1970-01-01T00:00:00+00:00"}}}
                self.dispatcher._record_failure(state, tid, self.now_value)
                entry = state["task_failures"][tid]
                self.assertGreaterEqual(entry["count"], 1)
                wait = sup.ts_from_iso(entry["next_retry_at"]) - self.now_value
                self.assertGreater(wait, 0)
                self.assertLessEqual(wait, disp.FAILURE_BACKOFF_MAX_SECONDS)
        # Valid escalation semantics (incl. the cap boundary) are preserved.
        for raw, expected_wait in ((1, 120.0), (2, 240.0), (5, 1920.0),
                                   (6, 3600.0), (10 ** 9, 3600.0)):
            with self.subTest(raw=raw):
                state = {"task_failures": {tid: {"count": raw}}}
                self.dispatcher._record_failure(state, tid, self.now_value)
                wait = sup.ts_from_iso(
                    state["task_failures"][tid]["next_retry_at"]) - self.now_value
                self.assertEqual(wait, expected_wait)
        # A non-dict failures map is normalized instead of crashing.
        state = {"task_failures": [1, 2]}
        self.dispatcher._record_failure(state, tid, self.now_value)
        self.assertEqual(state["task_failures"][tid]["count"], 1)

    def test_step_recovers_backoff_from_poisoned_state_file(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        self._write_dispatcher_state({
            "schema_version": 1, "intervention_notified": {}, "paused_notified": {},
            "task_failures": {item["id"]: {"count": "x",
                                           "next_retry_at": "garbage"}}})
        self.runner.codes = [2]
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        state = disp._load_dispatcher_state(self.root)
        entry = state["task_failures"][item["id"]]
        self.assertGreaterEqual(entry["count"], 1)
        wait = sup.ts_from_iso(entry["next_retry_at"]) - self.now_value
        self.assertGreater(wait, 0)
        self.assertLessEqual(wait, disp.FAILURE_BACKOFF_MAX_SECONDS)
        # The rewritten valid entry re-enables backoff immediately.
        self.assertEqual(self.dispatcher.step()["action"], "idle")
        self.assertEqual(len(self.runner.calls), 1)

    def test_corrupt_state_file_is_quarantined_not_erased(self):
        path = disp.dispatcher_state_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken json", encoding="utf-8")
        self.assertEqual(disp._load_dispatcher_state(self.root),
                         disp.default_dispatcher_state())
        quarantined = self._quarantine_files()
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_text(encoding="utf-8"), "{broken json")
        self.assertFalse(path.exists())
        # A second load must not create another quarantine copy.
        disp._load_dispatcher_state(self.root)
        self.assertEqual(len(self._quarantine_files()), 1)
        # Wrong schema: otherwise-valid data is preserved in quarantine.
        self._write_dispatcher_state({
            "schema_version": 99,
            "task_failures": {"abcdef0123": {"count": 7}}})
        self.assertEqual(disp._load_dispatcher_state(self.root),
                         disp.default_dispatcher_state())
        self.assertEqual(len(self._quarantine_files()), 2)
        preserved = "".join(p.read_text(encoding="utf-8")
                            for p in self._quarantine_files())
        self.assertIn("abcdef0123", preserved)
        # A valid file loads untouched and creates no quarantine.
        self._write_dispatcher_state({
            "schema_version": 1, "intervention_notified": {}, "paused_notified": {},
            "task_failures": {"abcdef0123": {"count": 2}}})
        loaded = disp._load_dispatcher_state(self.root)
        self.assertEqual(loaded["task_failures"]["abcdef0123"]["count"], 2)
        self.assertEqual(len(self._quarantine_files()), 2)

    def test_absurd_future_retry_does_not_wedge_task(self):
        tid = "abcdef0123"
        state = {"task_failures": {tid: {
            "count": 1, "next_retry_at": "9999-01-01T00:00:00+00:00"}}}
        self.assertIsNone(self.dispatcher._failure_backoff(
            state, tid, self.now_value))
        # A legitimate horizon still waits.
        state = {"task_failures": {tid: {
            "count": 1,
            "next_retry_at": sup.iso_from_ts(self.now_value + 120)}}}
        self.assertEqual(self.dispatcher._failure_backoff(
            state, tid, self.now_value), 120.0)
        # Step level: the wedged task actually runs again.
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        self._write_dispatcher_state({
            "schema_version": 1, "intervention_notified": {}, "paused_notified": {},
            "task_failures": {item["id"]: {
                "count": 1, "next_retry_at": "9999-01-01T00:00:00+00:00"}}})
        result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(self.runner.calls, [["resume", item["id"]]])

    def test_cooldown_check_failure_pauses_instead_of_resuming(self):
        self.write_policy({"coder": [dict(self.FREE_ROUTE)]})
        item = self.create_task("router_paused", pause_stage="execute",
                                error="HTTP 429")
        with patch("ai_team.router_cooldowns.route_retry_at",
                   side_effect=RuntimeError("cooldown store exploded")):
            decision = self.dispatcher.decide(item, self.now_value)
        self.assertFalse(decision.run)
        self.assertGreater(decision.wait, 0)
        with patch("ai_team.router_cooldowns.route_retry_at",
                   side_effect=RuntimeError("cooldown store exploded")):
            result = self.dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])

    def test_one_broken_running_task_does_not_starve_scan(self):
        orphan = self.create_task("executing", active_stage="execute")
        good = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})
        with patch.object(disp, "_orchestrator",
                          side_effect=RuntimeError("orchestrator boom")):
            result = self.dispatcher.step()
        self.assertEqual(result["action"], "ran")
        self.assertEqual(result["task"], good["id"])
        self.assertEqual(self.runner.calls, [["resume", good["id"]]])
        self.assertEqual(self.store.load(orphan["id"])["status"], "executing")

    def test_raising_quota_probe_is_isolated_by_step(self):
        def boom(now):
            raise RuntimeError("probe boom")

        dispatcher = self.make_dispatcher(quota_probe=boom)
        self.create_task("quota_paused", pause_stage="plan")
        result = dispatcher.step()
        self.assertEqual(result["action"], "idle")
        self.assertEqual(self.runner.calls, [])

    def test_quota_cache_expires_when_clock_moves_backwards(self):
        dispatcher = self.make_dispatcher()
        dispatcher._quota_cache = (self.now_value + 1000.0, (True, "cached", 0.0))
        with patch("ai_team.codex_usage.read_codex_usage",
                   side_effect=RuntimeError("codex unavailable")):
            allowed, _, _ = dispatcher._probe_quota(self.now_value)
        self.assertFalse(allowed,
                         "stale cached allow must be ignored after a backwards jump")
        dispatcher._quota_cache = (self.now_value, (True, "cached", 0.0))
        with patch("ai_team.codex_usage.read_codex_usage",
                   side_effect=RuntimeError("must not be called")):
            allowed, reason, _ = dispatcher._probe_quota(self.now_value + 30)
        self.assertTrue(allowed)
        self.assertEqual(reason, "cached")

    def test_pause_notification_survives_dispatcher_restart(self):
        item = self.create_task("interrupted", interrupted_stage="plan",
                                recovery_paths=[], recovery_hashes={})

        def handler(args):
            current = self.store.load(item["id"])
            current["status"] = "quota_paused"
            current["pause_stage"] = "plan"
            self.store.save(current)
            return 0

        self.runner.handler = handler
        self.dispatcher.quota_probe = lambda now: (True, "ок", 0.0)
        self.assertEqual(self.dispatcher.step()["action"], "ran")
        self.assertEqual(len(self.sender.events("task_paused")), 1)
        restarted = self.make_dispatcher()
        restarted.quota_probe = lambda now: (True, "ок", 0.0)
        restarted.step()
        self.assertEqual(len(self.sender.events("task_paused")), 1,
                         "pause alert must not repeat after process recreation")

    def test_utc_day_wait_boundaries(self):
        import datetime

        midnight = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
        self.assertGreaterEqual(disp._utc_day_wait(midnight), 86400.0)
        self.assertLessEqual(disp._utc_day_wait(midnight), 86410.0)
        before_midnight = midnight - 1
        self.assertEqual(disp._utc_day_wait(before_midnight), 30.0)


if __name__ == "__main__":
    unittest.main()
