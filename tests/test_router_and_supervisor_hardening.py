"""Regression tests for hardening fixes beyond PR #34 / AUTONOMY 3.0 merge.

Covers confirmed reproducible defects:
- router_cooldowns Infinity/1e20 in retry_at caused infinite cooldown, OverflowError
  in cooldown_status()/format_retry_time, and crashed threading.Event.wait() in
  ai_team.dispatcher when turned into Decision.wait;
- corrupt "failures" ("corrupt", Infinity, negative) broke mark_route_failed or
  produced invalid backoff;
- BudgetLedger accepted NaN/Infinity already persisted in used_cost_usd/reserved_cost_usd
  (NaN > budget is False -> budget bypass), and _atomic_json allowed writing NaN;
- plugin/custom AdapterError and ProviderError messages carrying API keys were not
  redacted (lost protection from PR #25);
- legacy `watch-all` and AUTONOMY 3.0 `ai_team.dispatcher` used different instance
  locks and could run concurrently over the same TaskStore;
- after state.json loss, a still-running orphan Dispatcher was not recognised by
  Supervisor ("never_started" -> spawn -> exit 3 -> _record_crash loop).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from ai_team import dispatcher as disp_mod
from ai_team import router_cooldowns as rc
from ai_team import supervision as sup
from ai_team import supervisor as sup_mod
from ai_team.provider_platform import AdapterError
import llm_router

ORCHESTRATOR_PATH = Path(__file__).resolve().parents[1] / ".codex" / "tools" / "ai_team_orchestrator.py"


def load_orchestrator():
    name = "_test_orchestrator_hardening"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ORCHESTRATOR_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class IsolatedStateCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(base / "state"),
            "XDG_CONFIG_HOME": str(base / "config"),
            "HOME": str(base / "home"),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.root = base / "project"
        self.root.mkdir()


class CooldownCorruptionTests(IsolatedStateCase):
    def test_infinite_and_huge_retry_at_ignored_and_never_crash_status(self) -> None:
        json_path, _ = rc._paths()
        json_path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        data = {
            "schema_version": 1,
            "routes": {
                "openrouter/openrouter/free": {"failures": 1, "status": 503, "retry_at": now + 30},
                "gemini/gemini-3.5-flash-lite": {"failures": 1, "status": 503, "retry_at": 1e20},
            },
        }
        # Write Infinity literally (Python json.dumps default) to test raw JSON corruption.
        data["routes"]["gemini/gemini-3.5-flash-lite"]["retry_at"] = float("inf")
        raw = json.dumps(data)
        json_path.write_text(raw, encoding="utf-8")

        # Normal cooldown still respected:
        normal = rc.route_retry_at("openrouter", "openrouter/free")
        self.assertIsNotNone(normal)
        self.assertGreater(normal, time.time())
        # Infinity and absurd far-future timestamps never propagate to Event.wait:
        self.assertIsNone(rc.route_retry_at("gemini", "gemini-3.5-flash-lite"))
        self.assertIsNone(rc._active_retry_at({"retry_at": 1e20}))
        # Status printers never crash on corrupt entries:
        summary = rc.cooldown_status()
        self.assertIn("openrouter/openrouter/free", summary)
        self.assertNotIn("gemini/gemini-3.5-flash-lite", summary)
        self.assertEqual(rc.format_retry_time(float("inf")), "некорректное время")
        self.assertEqual(rc.format_retry_time(1e30), "некорректное время")
        # Event.wait can consume bounded cooldown-derived waits without OverflowError:
        self.assertLessEqual(disp_mod._safe_wait_seconds(1e30, 30.0), 3600.0)
        self.assertEqual(disp_mod._safe_wait_seconds(float("inf"), 15.0), 15.0)
        self.assertEqual(disp_mod._safe_wait_seconds("bad", 12.0), 12.0)
        threading.Event().wait(disp_mod._safe_wait_seconds(float("inf"), 0.001))

    def test_router_decision_wait_bounded_even_with_corrupt_cooldown_file(self) -> None:
        role = "planner"
        pair = [{"provider": "openrouter", "model": "openrouter/free"}]
        pol_path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team" / "ai-team-policy.json"
        pol_path.parent.mkdir(parents=True, exist_ok=True)
        pol_path.write_text(json.dumps({"schema_version": 1, "router_free_routes": {role: pair}}), encoding="utf-8")
        json_path, _ = rc._paths()
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps({
            "schema_version": 1,
            "routes": {"openrouter/openrouter/free": {"failures": 1, "status": 429, "retry_at": 1e20}},
        }), encoding="utf-8")
        d = disp_mod.Dispatcher(self.root)
        now = time.time()
        decision = d._router_decision(
            {"id": "a" * 10, "status": "router_paused", "pause_stage": "plan"},
            now, "a" * 10, "plan",
        )
        # Corrupt 1e20 cooldown must not be treated as active for 3 trillion years.
        if decision.wait is not None:
            self.assertTrue(math_isfinite(decision.wait))
            self.assertLessEqual(decision.wait, 3600.0)

    def test_corrupt_failures_do_not_break_mark_route_failed(self) -> None:
        json_path, _ = rc._paths()
        json_path.parent.mkdir(parents=True, exist_ok=True)
        for bad in ("corrupt", float("inf"), -50, 10**40):
            json_path.write_text(json.dumps({
                "schema_version": 1,
                "routes": {"openrouter/openrouter/free": {"failures": bad, "retry_at": 0}},
            }, allow_nan=True), encoding="utf-8")
            retry_at = rc.mark_route_failed("openrouter", "openrouter/free", 503)
            now = time.time()
            self.assertGreater(retry_at, now)
            self.assertLessEqual(retry_at, now + rc.MAX_BACKOFF_SECONDS + 5)
            stored = json.loads(json_path.read_text(encoding="utf-8"))
            failures = stored["routes"]["openrouter/openrouter/free"]["failures"]
            self.assertIsInstance(failures, int)
            self.assertTrue(1 <= failures <= 16)

    def test_nan_clock_rejected_without_corrupting_cooldown_file(self) -> None:
        before = rc.mark_route_failed("openrouter", "openrouter/free", 503)
        json_path, _ = rc._paths()
        snapshot = json_path.read_bytes()
        with mock.patch.object(rc.time, "time", return_value=float("nan")):
            with self.assertRaises(rc.RouterCooldownError):
                rc.mark_route_failed("openrouter", "openrouter/free", 503)
        self.assertEqual(json_path.read_bytes(), snapshot)
        self.assertGreater(before, time.time())


def math_isfinite(value: float) -> bool:
    import math
    return math.isfinite(value)


class BudgetAndSecretRedactionTests(IsolatedStateCase):
    def test_ledger_refuses_corrupt_nan_or_inf_cost_and_never_bypasses_budget(self) -> None:
        ledger_path = Path(self._tmp.name) / "usage.json"
        day = llm_router.today_key()
        for bad in (float("nan"), float("inf"), -5.0, "lots"):
            ledger_path.write_text(json.dumps({
                day: {
                    "requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                    "used_cost_usd": bad, "reserved_cost_usd": 0.0, "events": [],
                }
            }), encoding="utf-8")
            ledger = llm_router.BudgetLedger(path=ledger_path)
            with self.assertRaises(RuntimeError):
                ledger.reserve(
                    100, {"daily_request_limit": 100, "daily_token_limit": 100000},
                    provider="gemini", model="m",
                    cost_estimate_usd=1.0, daily_budget_usd=100.0,
                )
            # Original ledger file preserved, not overwritten by _LedgerLock.__exit__:
            after = ledger_path.read_text(encoding="utf-8")
            self.assertEqual(json.loads(after)[day]["requests"], 0)

    def test_atomic_json_refuses_to_serialize_nan(self) -> None:
        target = Path(self._tmp.name) / "atomic.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        with self.assertRaises(ValueError):
            llm_router._atomic_json(target, {"cost": float("nan")})
        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')

    def test_adapter_and_router_error_strings_never_expose_secret_like_text(self) -> None:
        secret = "sk-or-v1-" + "a1b2c3" * 8
        err = AdapterError(f"Upstream rejected Bearer {secret}", category="auth", status=401)
        self.assertNotIn(secret, str(err))
        self.assertNotIn(secret, f"{err}")
        perr = llm_router.ProviderError("custom", f"failed with api_key={secret}")
        self.assertNotIn(secret, str(perr))
        # Normal diagnostics stay readable:
        normal = AdapterError("Provider rate limit reached", status=429)
        self.assertIn("rate limit", str(normal))
        pn = llm_router.ProviderError("openrouter", "провайдер перегружен", True, 503)
        self.assertIn("провайдер перегружен", str(pn))


class DispatcherMutualExclusionTests(IsolatedStateCase):
    def setUp(self) -> None:
        super().setUp()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)

    def _args(self, stop_requested: bool = True) -> argparse.Namespace:
        return argparse.Namespace(
            root=str(self.root), poll_seconds=15, max_wait_hours=0, workers=1,
        )

    def test_legacy_watch_all_blocked_while_autonomy3_dispatcher_lock_held(self) -> None:
        orch = load_orchestrator()
        from ai_team.runtime_monitor import RuntimeMonitor
        from ai_team.task_store import TaskStore
        store = TaskStore(self.root)
        monitor = RuntimeMonitor(store.directory)
        monitor.update_control(stop_requested=True, enabled=True, paused=False)

        d = disp_mod.Dispatcher(self.root)
        d.acquire_instance_lock()
        self.addCleanup(d.release_instance_lock)

        with mock.patch.object(orch, "reconcile_task_workers") as reconcile:
            rc_code = orch.watch_all_task(self._args())
        self.assertEqual(rc_code, 2)
        reconcile.assert_not_called()

    def test_legacy_watch_all_blocked_when_supervisor_holds_lock_and_free_when_not(self) -> None:
        orch = load_orchestrator()
        from ai_team.runtime_monitor import RuntimeMonitor
        from ai_team.task_store import TaskStore
        store = TaskStore(self.root)
        monitor = RuntimeMonitor(store.directory)
        monitor.update_control(stop_requested=True, enabled=True, paused=False)

        sdir = sup.supervision_dir(self.root)
        sup_lock = sup.try_lock(sdir / sup.SUPERVISOR_LOCK)
        self.assertIsNotNone(sup_lock)
        try:
            with mock.patch.object(orch, "reconcile_task_workers") as reconcile:
                rc_code = orch.watch_all_task(self._args())
            self.assertEqual(rc_code, 2)
            reconcile.assert_not_called()
        finally:
            sup.release_lock(sup_lock)

        # Lock released and Supervisor absent: legacy watch-all still starts and
        # exits cleanly on pre-set stop_requested (no regression to legacy CLI).
        rc_ok = orch.watch_all_task(self._args(stop_requested=True))
        self.assertEqual(rc_ok, 0)


class _SpawnLauncher(sup_mod.Launcher):
    """Records component names requested by Supervisor and gives them real PIDs."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.procs: list[subprocess.Popen] = []

    def cleanup(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()

    def start(self, root, name, log_path):
        self.started.append(name)
        proc = subprocess.Popen(["sleep", "30"])
        self.procs.append(proc)
        return {"pid": proc.pid, "identity": sup.pid_identity(proc.pid)}


class SupervisorOrphanAdoptionTests(IsolatedStateCase):
    def setUp(self) -> None:
        super().setUp()
        store = sup.SupervisorStateStore(self.root)
        state = store.load()
        state["desired"] = "running"
        store.save(state)

    def _launcher(self) -> _SpawnLauncher:
        launcher = _SpawnLauncher()
        self.addCleanup(launcher.cleanup)
        return launcher

    def test_never_started_record_adopts_live_orphan_heartbeat_instead_of_spawning(self) -> None:
        proc = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait()))
        sup.supervision_dir(self.root).mkdir(parents=True, exist_ok=True)
        sup.write_heartbeat(self.root, "dispatcher", proc.pid)

        launcher = self._launcher()
        supervisor = sup_mod.Supervisor(self.root, launcher=launcher, hang_threshold=120.0)
        events = supervisor.tick(now=time.time())
        state = sup.SupervisorStateStore(self.root).load()
        record = state["components"]["dispatcher"]
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["pid"], proc.pid)
        self.assertEqual(record["identity"], sup.pid_identity(proc.pid))
        self.assertNotIn("dispatcher", launcher.started)
        self.assertTrue(any(
            e.get("event") == "adopted_orphan" and e.get("component") == "dispatcher"
            for e in events
        ))

    def test_does_not_adopt_stale_heartbeat_or_own_process(self) -> None:
        sup.write_heartbeat(self.root, "dispatcher", os.getpid())
        launcher = self._launcher()
        supervisor = sup_mod.Supervisor(self.root, launcher=launcher, hang_threshold=60.0)
        supervisor.tick(now=time.time())
        record = sup.SupervisorStateStore(self.root).load()["components"]["dispatcher"]
        self.assertNotEqual(record.get("pid"), os.getpid())
        self.assertIn("dispatcher", launcher.started)

        # Reset to fresh never_started with a stale heartbeat of a live foreign process:
        proc = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait()))
        state = sup.SupervisorStateStore(self.root).load()
        state["components"]["dispatcher"] = sup.fresh_component()
        sup.SupervisorStateStore(self.root).save(state)
        sup.write_json_file(sup.heartbeat_path(self.root, "dispatcher"), {
            "schema_version": 1, "component": "dispatcher", "pid": proc.pid,
            "identity": sup.pid_identity(proc.pid),
            "at": sup.iso_from_ts(time.time() - 500),
        })
        launcher2 = self._launcher()
        supervisor2 = sup_mod.Supervisor(self.root, launcher=launcher2, hang_threshold=60.0)
        supervisor2.tick(now=time.time())
        self.assertIn("dispatcher", launcher2.started)
        adopted = sup.SupervisorStateStore(self.root).load()["components"]["dispatcher"]["pid"]
        self.assertNotEqual(adopted, proc.pid)

class RedactionBoundaryTests(unittest.TestCase):
    def test_redact_redacts_before_truncating_so_boundary_cannot_leak_partial_key(self) -> None:
        from ai_team.runtime_monitor import redact, redact_text
        key = "sk-or-v1-" + "a" * 56
        # Space-separated token crossing char 4000: legacy [:4000] cut it before regex ran.
        filler = "x" * 3986 + " "
        payload = filler + key + " TRAILING_TAIL_VISIBLE"
        cleaned = redact(payload)
        self.assertNotIn("sk-or", cleaned)
        self.assertNotIn("aaaaaaaa", cleaned)
        # Also arbitrary long input redacts all keys anywhere in it, then caps:
        long_payload = ("some log text\n" * 1000) + key + "\nFINAL"
        self.assertNotIn("sk-or", redact(long_payload))
        redacted_all = redact_text(long_payload)
        self.assertNotIn(key, redacted_all)
        self.assertTrue(redacted_all.endswith("FINAL"))


if __name__ == "__main__":
    unittest.main()
