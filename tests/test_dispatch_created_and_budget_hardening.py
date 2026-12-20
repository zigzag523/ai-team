"""Regression tests for pre-plan `created` auto_pipeline tasks and BudgetLedger input guards.

Offline only: fake runner (no subprocess/model calls), temporary git repo and temporary XDG dirs.
"""
from __future__ import annotations

import json

import pytest

from ai_team import dispatcher as disp
from ai_team import leases as leases_mod
from ai_team.task_store import TaskStore
import llm_router

def test_created_auto_pipeline_task_orphaned_before_plan_is_resumed(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    import subprocess
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    subprocess.run(["git", "init", "-q", str(root)], check=True, env=env)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True, env=env)
    (root / "dirty.txt").write_text("user baseline dirty\n", encoding="utf-8")

    store = TaskStore(root)
    item = store.create("Pre-plan crash", "Do plan safely", ["dirty.txt"], auto_pipeline=True, isolate=True)
    assert item["status"] == "created" and item["auto_pipeline"] is True

    calls: list[list[str]] = []

    def runner(args: list[str], timeout: float) -> int:
        calls.append(list(args))
        # Simulate real orchestrator resume completing plan stage:
        fresh = store.load(item["id"])
        fresh["status"] = "planned"
        store.save(fresh)
        return 0

    d = disp.Dispatcher(root, runner=runner, interval=30.0)
    res = d.step(now=1_000_000.0)
    assert res["action"] == "ran"
    assert calls == [["resume", item["id"]]]
    saved = store.load(item["id"])
    assert saved["status"] == "planned"
    assert saved.get("interrupted_stage") in ("plan", None) or saved["status"] == "planned"


def test_created_auto_pipeline_task_not_modified_while_task_lock_busy(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    import subprocess
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    subprocess.run(["git", "init", "-q", str(root)], check=True, env=env)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True, env=env)
    store = TaskStore(root)
    item = store.create("Busy preplan", "Do not touch while locked", [], auto_pipeline=True)
    calls = []
    d = disp.Dispatcher(root, runner=lambda a, t: calls.append(a) or 0, interval=30.0)
    with leases_mod.hold_task_lock(root, item["id"]) as held:
        assert held is True
        out = d.step(now=1_000_000.0)
    assert out["action"] == "idle"
    assert calls == []
    assert store.load(item["id"])["status"] == "created"


def test_manual_created_task_is_not_auto_dispatched(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    store = TaskStore(root)
    item = store.create("Manual", "Human plans this", [], auto_pipeline=False)
    assert item["status"] == "created"
    calls = []
    d = disp.Dispatcher(root, runner=lambda a, t: calls.append(a) or 0, interval=30.0)
    out = d.step(now=1_000_000.0)
    assert out["action"] == "idle"
    assert calls == []
    assert store.load(item["id"])["status"] == "created"


def test_reserve_rejects_bad_estimate_tokens_and_negative_or_bool_money(tmp_path):
    p = tmp_path / "ledger.json"
    limits = {"daily_request_limit": 100, "daily_token_limit": 100_000}
    ledger = llm_router.BudgetLedger(path=p)
    rid = ledger.reserve(50, limits, provider="gemini", model="m", cost_estimate_usd=0.1, daily_budget_usd=1.0)
    assert rid
    snapshot = p.read_bytes()

    for bad_tokens in (True, False, -1, -10**9, float("nan"), float("inf"), "100", 100.5, 10**12):
        with pytest.raises(ValueError):
            ledger.reserve(bad_tokens, limits, cost_estimate_usd=0.05, daily_budget_usd=1.0)
    for bad_cost in (-0.01, -1.0, True, False, float("nan"), float("inf"), 10_000_000.0):
        with pytest.raises(ValueError):
            ledger.reserve(50, limits, cost_estimate_usd=bad_cost, daily_budget_usd=1.0)
    for bad_budget in (-1.0, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            ledger.reserve(50, limits, cost_estimate_usd=0.05, daily_budget_usd=bad_budget)

    # Not a single failed call may corrupt counters, steal lock or overwrite ledger:
    assert p.read_bytes() == snapshot
    ok2 = ledger.reserve(50, limits, provider="gemini", model="m", cost_estimate_usd=0.1, daily_budget_usd=1.0)
    ledger.release(rid, "done")
    ledger.release(ok2, "done")


def test_tpm_window_ignores_negative_and_bool_event_tokens(tmp_path):
    p = tmp_path / "ledger.json"
    limits = {"daily_request_limit": 100, "daily_token_limit": 1_000_000}
    ledger = llm_router.BudgetLedger(path=p)
    r1 = ledger.reserve(90, limits, provider="gemini", model="m")
    ledger.settle(r1, 90, "success")
    # Inject corrupt negative 'tokens' into an older event so naive sum() would subtract 1000:
    raw = json.loads(p.read_text(encoding="utf-8"))
    events = next(iter(raw.values()))["events"]
    events[0]["tokens"] = -1000
    p.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(llm_router.ProviderRateLimitExceeded):
        ledger.reserve(20, limits, provider="gemini", model="m", tokens_per_minute=100)


def test_ledger_lock_never_persists_partial_mutations_on_exception(tmp_path):
    p = tmp_path / "ledger.json"
    limits = {"daily_request_limit": 100, "daily_token_limit": 100_000}
    ledger = llm_router.BudgetLedger(path=p)
    ledger.reserve(10, limits)
    before = p.read_bytes()
    with pytest.raises(ValueError, match="simulated-crash-in-transaction"):
        with ledger._locked() as data:
            day = data[llm_router.today_key()]
            day["requests"] = 999
            day["events"].clear()
            raise ValueError("simulated-crash-in-transaction")
    assert p.read_bytes() == before
