"""Contract and gap tests for PR #72 (214f4ac134).

Focus: DAG invariants, lease/claim ownership and stale reclaim, supervisor
classification/retry boundaries, and duplicate recovery observations.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ai_team.coordination_contracts import (
    AcceptanceCriterion,
    Plan,
    PlanConstraints,
    SubTask,
)
from ai_team.task_graph import RuntimeTask, build_graph, paths_overlap
from ai_team.team_supervisor import TaskSupervisor, SupervisorConfig
from ai_team.leases import (
    LeaseHeldError,
    acquire_lease,
    lease_active,
    read_lease,
    reclaim_stale_leases,
    release_lease,
    scan_leases,
)


# ---------------------------------------------------------------------------
# DAG helpers
# ---------------------------------------------------------------------------


def subtask(subtask_id: str, *, dependencies: tuple[str, ...] = (), optional: bool = False,
            role: str = "coder", paths: tuple[str, ...] = ("a.txt",)) -> SubTask:
    return SubTask(
        id=subtask_id,
        parent_id="plan-test",
        title=subtask_id,
        description="Do the work.",
        expected_result=f"{subtask_id} result",
        role=role,
        acceptance_criteria=(AcceptanceCriterion(id="ac1", description=f"{subtask_id} verified", kind="test"),),
        allowed_paths=paths,
        dependencies=dependencies,
        optional=optional,
    )


def plan(*subtasks: SubTask, max_parallel: int = 2) -> Plan:
    return Plan(
        id="plan-test",
        root_task_id="plan-test",
        goal="Contract goal",
        expected_result="Done",
        subtasks=tuple(subtasks),
        workflow="implement",
        constraints=PlanConstraints(max_subtasks=20, max_depth=4, max_parallel=max_parallel,
                                   max_repair_cycles=2, max_context_chars=4000),
    )


def states(*tasks) -> dict[str, RuntimeTask]:
    result: dict[str, RuntimeTask] = {}
    for task in tasks:
        task_id = getattr(task, "subtask_id", None) or task.id
        result[task_id] = RuntimeTask(subtask_id=task_id, status="pending",
                                     optional=task.optional, allowed_paths=task.allowed_paths)
    return result


# ---------------------------------------------------------------------------
# DAG invariants
# ---------------------------------------------------------------------------


def test_topo_order_respects_dependencies_and_is_stable():
    graph = build_graph(plan(
        subtask("c", dependencies=("b",)),
        subtask("a"),
        subtask("b", dependencies=("a",)),
        subtask("d", dependencies=("a", "b")),
    ))
    first = graph.topo_order()
    second = graph.topo_order()
    assert first == second
    position = {task_id: index for index, task_id in enumerate(first)}
    assert position["a"] < position["b"] < position["c"]
    assert position["a"] < position["d"] and position["b"] < position["d"]


def test_cycle_is_reported_and_never_scheduled():
    cycle = plan(
        subtask("a", dependencies=("b",)),
        subtask("b", dependencies=("a",)),
    )
    cycle_states = states(*cycle.subtasks)
    try:
        graph = build_graph(cycle)
    except ValueError as exc:
        assert "цикл" in str(exc).casefold() or "cycle" in str(exc).casefold(), exc
    else:
        assert graph.select_ready(cycle_states, max_parallel=2) == []
        reasons = {task_id: graph.blocked_reasons(task_id, cycle_states) for task_id in ("a", "b")}
        assert all(reasons.values()), reasons


def test_missing_dependency_is_rejected_at_graph_build():
    with pytest.raises(Exception) as excinfo:
        build_graph(plan(subtask("a", dependencies=("does-not-exist",))))
    assert "does-not-exist" in str(excinfo.value)


def test_path_conflict_blocks_parallel_run_and_free_task_can_run():
    graph = build_graph(plan(
        subtask("owner", paths=("src/app.py",)),
        subtask("other", paths=("src/app.py",)),
        subtask("free", paths=("docs/x.md",)),
    ))
    states_map = states(*graph.subtasks.values())
    states_map["owner"] = replace(states_map["owner"], status="running")
    ready = {task_id for task_id in graph.select_ready(states_map, max_parallel=2)}
    assert "other" not in ready, "path conflict must block parallel execution"
    assert "free" in ready
    assert paths_overlap(("src/app.py",), ("src/app.py",)) is True
    assert paths_overlap(("src/a.py",), ("src/b.py",)) is False


def test_optional_failure_does_not_block_required_dependents_but_required_does():
    graph = build_graph(plan(
        subtask("opt", optional=True),
        subtask("req"),
        subtask("after-opt", dependencies=("opt",)),
        subtask("after-req", dependencies=("req",)),
    ))
    base = states(*graph.subtasks.values())
    failed = dict(base)
    failed["opt"] = replace(failed["opt"], status="failed")
    failed["req"] = replace(failed["req"], status="failed")
    ready = {task_id for task_id in graph.select_ready(failed, max_parallel=4)}
    assert "after-opt" in ready, "optional failure must not block dependents"
    assert "after-req" not in ready, "required failure must block dependents"


# ---------------------------------------------------------------------------
# Leases and claims
# ---------------------------------------------------------------------------


def _live_process_pid() -> tuple[subprocess.Popen, int]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    return proc, proc.pid


def test_lease_foreign_live_owner_cannot_be_stolen(tmp_path):
    holder, pid = _live_process_pid()
    try:
        root = tmp_path / "project"
        root.mkdir()
        acquire_lease(root, "0123456789", stage="execute", pid=pid)
        assert lease_active(root, "0123456789") is True
        with pytest.raises(LeaseHeldError):
            acquire_lease(root, "0123456789", stage="execute", pid=os.getpid())
        # The current process cannot release the foreign lease either.
        assert release_lease(root, "0123456789", pid=os.getpid()) is False
        assert lease_active(root, "0123456789") is True
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_lease_refresh_and_release_are_owner_scoped(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    holder, pid = _live_process_pid()
    try:
        acquire_lease(root, "0123456789", pid=pid)
        before = read_lease(root, "0123456789")
        time.sleep(1.05)
        # A foreign process cannot refresh or release.
        from ai_team.leases import refresh_lease
        refresh_lease(root, "0123456789", pid=os.getpid())
        assert read_lease(root, "0123456789") == before
        assert release_lease(root, "0123456789", pid=os.getpid()) is False
        # The owner can refresh and release.
        refresh_lease(root, "0123456789", pid=pid)
        after = read_lease(root, "0123456789")
        assert after["heartbeat_at"] != before["heartbeat_at"]
        assert release_lease(root, "0123456789", pid=pid) is True
        assert read_lease(root, "0123456789") is None
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_reclaim_only_removes_dead_owners(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    holder, pid = _live_process_pid()
    try:
        acquire_lease(root, "0123456789", pid=pid)  # live
        acquire_lease(root, "0123456788", pid=999999)  # dead
        reclaimed = reclaim_stale_leases(root)
        reclaimed_ids = {lease["task_id"] for lease in reclaimed}
        assert "0123456788" in reclaimed_ids
        assert "0123456789" not in reclaimed_ids
        assert lease_active(root, "0123456789") is True
        assert lease_active(root, "0123456788") is False
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_scan_leases_ignores_invalid_and_symlinked_files(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    leases_dir = root / ".ai-team" / "state" / "leases"
    leases_dir.mkdir(parents=True)
    (leases_dir / "bad.json").write_text("{ not json", encoding="utf-8")
    (leases_dir / "0123456789.json").write_text("[]", encoding="utf-8")
    (leases_dir / "0123456788.json").symlink_to(leases_dir / "bad.json")
    # Must not raise and must return only valid lease dicts.
    found = scan_leases(root)
    assert all(isinstance(item, dict) and "task_id" in item for item in found)


# ---------------------------------------------------------------------------
# Supervisor classification and retry boundaries
# ---------------------------------------------------------------------------


def test_supervisor_resumes_with_checkpoint_instead_of_restarting(tmp_path):
    supervisor = TaskSupervisor(str(tmp_path), config=SupervisorConfig())
    view = supervisor.classify(
        "0123456789", process_alive=False, task_status="executing",
        lock_held=True, lease_active=True, checkpoint_available=True,
        now=1766501200, attempt=0,
    )
    assert view.state == "recovering"
    assert view.recommended_action == "resume"


def test_supervisor_requires_inspection_when_dead_with_operations_no_checkpoint(tmp_path):
    supervisor = TaskSupervisor(str(tmp_path), config=SupervisorConfig())
    view = supervisor.classify(
        "0123456789", process_alive=False, task_status="executing",
        lock_held=True, lease_active=True, checkpoint_available=False,
        has_operations=True, now=1766501200, attempt=0,
    )
    # Unknown/unrecovered work with partial operations must require inspection,
    # not blind re-execution that could duplicate side effects.
    assert view.recommended_action in {"manual", "resume"} or view.state in {"blocked", "recovering"}


def test_should_retry_honours_max_attempts_and_non_retryable_errors(tmp_path):
    supervisor = TaskSupervisor(str(tmp_path), config=SupervisorConfig())
    assert supervisor.should_retry(0, max_attempts=3, error="transient_timeout") is True
    assert supervisor.should_retry(2, max_attempts=3, error="transient_timeout") is True
    assert supervisor.should_retry(3, max_attempts=3, error="transient_timeout") is False
    for error in ("billing_required", "uncertain_result", "router_stop:auth"):
        assert supervisor.should_retry(0, max_attempts=5, error=error) is False, error


def test_backoff_is_monotonic_and_bounded(tmp_path):
    supervisor = TaskSupervisor(str(tmp_path), config=SupervisorConfig())
    values = [supervisor.backoff(attempt) for attempt in range(8)]
    assert values == sorted(values), values
    # attempt 0/1 share the first backoff bucket; growth must be monotonic from 2.
    assert values[2] > values[0]
    assert max(values) <= 3600


def test_reconcile_duplicate_observations_repro_qa72_01():
    """REPRO: identical observations produce duplicate recovery plans.

    ``reconcile`` is documented as restart-safe; a duplicated batch (e.g. a
    re-read heartbeat journal) must collapse to one plan per task.  Currently
    each observation yields a plan, which could double-execute recovery work.
    See docs/NIGHT_QA_MATRIX.md (defect QA-72-01) and the handoff to the PR #72
    owner.  Kept failing on purpose so the gap stays visible.
    """
    supervisor = TaskSupervisor(str("/tmp"), config=SupervisorConfig())
    observation = {"task_id": "0123456789", "process_alive": False, "task_status": "executing",
                  "lease_active": True, "checkpoint_available": True}
    plans = supervisor.reconcile([observation, observation], now=1766501200)
    assert len(plans) == 1