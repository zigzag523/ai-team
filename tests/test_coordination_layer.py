"""End-to-end tests for the autonomous team coordination layer.

The real executor is never replaced in the happy-path tests by a model: a tiny
script stands in for the orchestrator's ``watch`` process so the coordinator's
claims, leases, TaskStore handoffs, scheduling and events can be verified without
network access.  The production backend is ``OrchestratorWatchBackend`` and runs
the real orchestrator CLI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ai_team.agent_dispatch import OrchestratorWatchBackend, TaskDispatcher
from ai_team.coordination_adapter import CoordinationAdapter
from ai_team.coordination_contracts import (
    AcceptanceCriterion,
    EventEnvelope,
    Handoff,
    Plan,
    PlanConstraints,
    SubTask,
)
from ai_team.coordination_events import EventPublisher
from ai_team.task_graph import RuntimeTask, build_graph, paths_overlap
from ai_team.team_coordinator import (
    CoordinatorConfig,
    TeamCoordinator,
)
from ai_team.team_supervisor import (
    RECOVERING,
    UNKNOWN,
    SupervisorConfig,
    TaskSupervisor,
)
from ai_team.task_store import TaskStore

CODE_ROOT = Path(__file__).resolve().parents[1]


def subtask(
    subtask_id: str,
    *,
    parent_id: str = "plan-test",
    dependencies: tuple[str, ...] = (),
    role: str = "coder",
    paths: tuple[str, ...] = ("a.txt",),
    optional: bool = False,
    marker: str | None = None,
    read_only: bool = False,
) -> SubTask:
    description = "Сделать работу."
    if marker:
        description += " " + marker
    return SubTask(
        id=subtask_id,
        parent_id=parent_id,
        title=subtask_id,
        description=description,
        expected_result=f"{subtask_id} result",
        role=role,
        acceptance_criteria=(
            AcceptanceCriterion(id="ac1", description=f"{subtask_id} verified", kind="test"),
        ),
        allowed_paths=() if read_only else paths,
        dependencies=dependencies,
        optional=optional,
        read_only=read_only,
    )


def make_plan(*subtasks: SubTask, workflow: str = "implement") -> Plan:
    return Plan(
        id="plan-test",
        root_task_id="plan-test",
        goal="Test goal",
        expected_result="All required subtasks completed",
        subtasks=tuple(subtasks),
        workflow=workflow,
        constraints=PlanConstraints(max_subtasks=8, max_depth=3, max_parallel=2,
                                   max_repair_cycles=2, max_context_chars=4000),
    )


class StaticPlanner:
    source = "mock"

    def __init__(self, plan: Plan):
        self.plan = plan
        self.calls = 0

    def produce(self, **kwargs):
        self.calls += 1
        return json.dumps(self.plan.to_dict(), ensure_ascii=False)


def git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    tools = root / ".codex" / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "ai_team_orchestrator.py").write_bytes(
        (CODE_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py").read_bytes()
    )
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
    return root


def write_fake_executor(repo: Path, *, mode: str = "ok") -> Path:
    """A deterministic stub for the orchestrator ``watch`` process."""
    script = repo / "fake_executor.py"
    script.write_text(
        """
import os, re, sys
from pathlib import Path
sys.path.insert(0, os.environ["AI_TEAM_CODE_ROOT"])
from ai_team.task_store import TaskStore
argv = sys.argv[1:]
leaf = argv[argv.index("watch") + 1] if "watch" in argv else argv[0]
item = TaskStore(Path.cwd()).load(leaf)
plan = item.get("plan", "")
fail_id = os.environ.get("FAKE_FAIL_ID", "")
changes = os.environ.get("FAKE_CHANGES_REQUIRED", "") == "1"
if fail_id and f"Подзадача: {fail_id}" in plan:
    item.update(status="execution_failed", error="forced failure")
    TaskStore(Path.cwd()).save(item)
    print("forced failure", leaf)
    sys.exit(1)
if changes:
    item.update(status="changes_required", review_report="VERDICT: CHANGES_REQUIRED",
               execution_report="forced changes")
    TaskStore(Path.cwd()).save(item)
    print("forced changes", leaf)
    sys.exit(1)
paths = re.findall(r"^- `([^`]+)`", plan, re.M) or re.findall(r"`([^`]+)`", plan)
item.update(
    status="reviewed",
    auto_pipeline_complete=True,
    new_or_changed_paths=paths[:3],
    unexpected_paths=[],
    tester_status="pass",
    tester_checks=[{"name": "smoke", "result": "pass"}],
    review_report="VERDICT: APPROVE\\nSmoke review.",
    execution_report="Smoke execution complete.",
)
TaskStore(Path.cwd()).save(item)
print("fake done", leaf)
""",
        encoding="utf-8",
    )
    return script


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    return git_repo(tmp_path)


@pytest.fixture()
def fake(tmp_path: Path, repo: Path) -> Path:
    return write_fake_executor(repo)


def coordinator(repo: Path, planner, fake: Path, **config):
    backend = OrchestratorWatchBackend(
        repo, orchestrator_path=fake, timeout_seconds=30, poll_seconds=0.05
    )
    return TeamCoordinator(
        repo,
        planner=planner,
        backend=backend,
        config=CoordinatorConfig(
            max_attempts=1,
            poll_interval_seconds=0.05,
            max_runtime_seconds=60,
            **config,
        ),
        emit_events=True,
    )


def test_plan_validation_rejects_cycles_duplicates_and_missing_deps() -> None:
    good_a = subtask("a")
    good_b = subtask("b", dependencies=("a",), paths=("b.txt",), role="tester")
    assert make_plan(good_a, good_b).validate() == []

    cyclic = make_plan(
        subtask("a", dependencies=("b",)),
        subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"),
    )
    assert any("цикл" in message.lower() for _, message in cyclic.validate())

    duplicate = make_plan(
        subtask("a"),
        SubTask(
            id="b",
            parent_id="plan-test",
            title="a",
            description="same scope",
            expected_result="same",
            role="coder",
            acceptance_criteria=(AcceptanceCriterion(id="ac1", description="ok", kind="test"),),
            allowed_paths=("a.txt",),
            dependencies=(),
        ),
    )
    assert any("повторяющ" in message.lower() for _, message in duplicate.validate())

    missing = make_plan(subtask("a"), subtask("b", dependencies=("ghost",), paths=("b.txt",), role="tester"))
    assert any("не найдена" in message for _, message in missing.validate())

    analysis_bad = make_plan(subtask("a", paths=("a.txt",)), workflow="analysis")
    assert any("аналитический" in message.lower() for _, message in analysis_bad.validate())

    analysis_ok = make_plan(subtask("a", paths=(), read_only=True), workflow="analysis")
    assert analysis_ok.validate() == []


def test_plan_roundtrip_and_depth_limit() -> None:
    plan = make_plan(subtask("a"), subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"))
    cloned = Plan.from_dict(plan.to_dict())
    assert cloned.validate() == []
    assert cloned.subtasks[1].dependencies == ("a",)

    deep = make_plan(
        subtask("a"),
        subtask("b", parent_id="a", dependencies=("a",), paths=("b.txt",), role="tester"),
        subtask("c", parent_id="b", dependencies=("b",), paths=("c.txt",), role="reviewer"),
        subtask("d", parent_id="c", dependencies=("c",), paths=("d.txt",), role="coder"),
    )
    assert any("глубина" in message for _, message in deep.validate())


def test_task_graph_readiness_optional_failure_and_path_conflicts() -> None:
    plan = make_plan(
        subtask("a", paths=("shared.txt",)),
        subtask("b", dependencies=("a",), paths=("shared.txt",), role="tester"),
        subtask("c", paths=("other.txt",)),
    )
    graph = build_graph(plan)
    states = {
        "a": RuntimeTask("a", status="pending"),
        "b": RuntimeTask("b", status="pending"),
        "c": RuntimeTask("c", status="pending"),
    }
    assert graph.select_ready(states, max_parallel=2) == ["a", "c"]
    assert "ожидание зависимостей" in " ".join(graph.blocked_reasons("b", states))

    states["a"] = RuntimeTask("a", status="completed")
    assert graph.select_ready(states, max_parallel=2) == ["b", "c"]

    # File overlap: b cannot run while another task owns shared.txt.
    states["c"] = RuntimeTask("c", status="running")
    active = {"c": ("shared.txt",)}
    assert any("конфликт файлов" in reason for reason in graph.blocked_reasons("b", states, active_paths=active))

    # Optional failure does not block, but produces a degradation warning.
    optional_plan = make_plan(
        subtask("a", paths=("a.txt",), optional=True),
        subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"),
    )
    optional_graph = build_graph(optional_plan)
    optional_states = {
        "a": RuntimeTask("a", status="failed"),
        "b": RuntimeTask("b", status="pending"),
    }
    assert optional_graph.blocked_reasons("b", optional_states) == []
    assert optional_graph.select_ready(optional_states, max_parallel=2) == ["b"]
    assert optional_graph.degradation_notes("b", optional_states) == ["a: необязательная подзадача failed"]


def test_paths_overlap_detects_file_inside_directory() -> None:
    assert paths_overlap({"src/app.py"}, {"src"}) is True
    assert paths_overlap({"src/app.py"}, {"tests/test_app.py"}) is False


def test_claims_prevent_double_dispatch(tmp_path: Path, repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    store = TaskStore(repo)
    leaf = store.create("claim test", "claim test", [], auto_pipeline=True, isolate=True)
    leaf["plan"] = "## Разрешённые к изменению файлы\n- `a.txt`\n"
    leaf["status"] = "planned"
    leaf["active_stage"] = ""
    store.save(leaf)
    backend = OrchestratorWatchBackend(repo, orchestrator_path=fake, timeout_seconds=30, poll_seconds=0.05)
    first = TaskDispatcher(repo, backend=backend, max_parallel=2)
    second = TaskDispatcher(repo, backend=backend, max_parallel=2)

    status, _agent, reason = first.dispatch(leaf["id"], role="coder", required_capabilities=frozenset({"tests"}))
    assert status == "running"
    time.sleep(0.3)
    status2, _agent2, reason2 = second.dispatch(leaf["id"], role="coder", required_capabilities=frozenset({"tests"}))
    assert status2 == "queued"
    assert any(marker in reason2.casefold() for marker in ("claim", "lease", "lock"))

    deadline = time.time() + 15
    result = None
    while time.time() < deadline:
        collected, _error = first.collect(leaf["id"])
        if collected is not None and collected.status != "running":
            result = collected
            break
        time.sleep(0.1)
    assert result is not None and result.status == "completed"
    assert store.load(leaf["id"])["status"] == "reviewed"


def test_supervisor_does_not_guess_failure_from_missing_heartbeat(tmp_path: Path) -> None:
    config = SupervisorConfig(stale_after_seconds=30, hung_after_seconds=300)
    supervisor = TaskSupervisor(tmp_path / "supervision", config=config, clock=lambda: 1000.0)
    supervisor.heartbeat("t1", state="running", detail="working", pid=111)

    live_fresh = supervisor.classify("t1", process_alive=True, task_status="executing", now=1010)
    assert live_fresh.state in {"running", "waiting"}
    assert live_fresh.state not in {"failed", "blocked"}

    live_stale = supervisor.classify("t1", process_alive=True, task_status="executing", now=1000 + 400)
    # A live process is never declared dead; escalation is explicit and manual.
    assert live_stale.state in {"blocked", "waiting", "running"}

    dead_with_checkpoint = supervisor.classify(
        "t1", process_alive=False, task_status="executing",
        checkpoint_available=True, now=1000,
    )
    assert dead_with_checkpoint.state == RECOVERING

    dead_without_checkpoint = supervisor.classify(
        "t1", process_alive=False, task_status="executing",
        checkpoint_available=False, now=1000,
    )
    assert dead_without_checkpoint.state == UNKNOWN

    assert supervisor.should_retry(0, 3, "billing http 402") is False
    assert supervisor.should_retry(0, 3, "http 500 timeout") is True
    delays = [supervisor.backoff(1), supervisor.backoff(2), supervisor.backoff(3)]
    assert delays[0] < delays[1] < delays[2]


def test_event_publisher_is_idempotent_and_replayable(tmp_path: Path) -> None:
    publisher = EventPublisher(tmp_path)
    envelope = EventEnvelope.create(
        "task.created", task_id="t1", status="created", message="start",
        data={"task_id": "t1"},
    )
    first = publisher.publish(envelope)
    duplicate = publisher.publish(envelope)
    assert first["duplicate"] is False
    assert duplicate["duplicate"] is True
    assert duplicate["journal_id"] == first["journal_id"]
    assert len(publisher.replay()) == 1

    restarted = EventPublisher(tmp_path)
    assert len(restarted.replay()) == 1
    assert restarted.replay()[0]["envelope"]["event_id"] == envelope.event_id
    assert restarted.verify_chain("t1") == []

    with pytest.raises(Exception):
        publisher.publish(EventEnvelope.create(
            "task.created", task_id="t1", status="created",
            message="bad", data={"prompt": "do something"},
        ))
    with pytest.raises(Exception):
        publisher.publish(EventEnvelope.create(
            "task.created", task_id="t1", status="created",
            message="bad", data={"api_key": "value"},
        ))


def test_handoff_is_bounded_and_keeps_warnings() -> None:
    handoff = Handoff(
        subtask_id="a",
        parent_task_id="plan-test",
        summary="Implemented a.txt with a small change.",
        files_changed=("a.txt",),
        tests=("unit: pass",),
        findings=("left TODO",),
        decisions=("Use existing helper",),
        warnings=("Review: APPROVE",),
        next_actions=("Run acceptance criteria",),
        budget_chars=1200,
    )
    block = handoff.context_block()
    assert "Контекст от предыдущего исполнителя" in block
    assert "a.txt" in block and "unit: pass" in block and "left TODO" in block
    assert len(block) <= 1200
    assert "tool_calls" not in block and "prompt" not in block.casefold()


def test_coordinator_runs_independent_and_dependent_subtasks_with_handoff(repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    plan = make_plan(
        subtask("a", paths=("a.txt",)),
        subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=2)
    assert result["status"] == "completed", result
    assert result["counts"] == {"completed": 2}

    statuses = {item["id"]: item for item in result["subtasks"]}
    assert statuses["a"]["status"] == "completed"
    assert statuses["b"]["status"] == "completed"
    assert statuses["a"]["leaf_task_id"] and statuses["b"]["leaf_task_id"]

    b_leaf = TaskStore(repo).load(statuses["b"]["leaf_task_id"])
    assert "Контекст от предыдущего исполнителя" in b_leaf["plan"]
    assert "a.txt" in b_leaf["plan"]
    a_leaf = TaskStore(repo).load(statuses["a"]["leaf_task_id"])
    assert a_leaf["status"] == "reviewed"

    publisher = EventPublisher(repo, directory=coord.state_dir / "runtime")
    events = publisher.replay()
    types = [item["envelope"]["event_type"] for item in events]
    assert "task.dispatched" in types and "task.completed" in types
    assert "agent.started" in types and "agent.completed" in types
    assert len({item["envelope"]["event_id"] for item in events}) == len(events)
    assert publisher.verify_chain("plan-test") == []


def test_coordinator_blocks_dependents_when_required_task_fails(repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    monkeypatch.setenv("FAKE_FAIL_ID", "a")
    plan = make_plan(
        subtask("a", paths=("a.txt",), marker="FAIL_MARKER"),
        subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=2)
    statuses = {item["id"]: item for item in result["subtasks"]}
    assert statuses["a"]["status"] == "failed"
    assert statuses["b"]["status"] in {"blocked", "pending"}
    blocked = coord.blocked(plan.id)
    blocked_ids = {item["id"] for item in blocked["blocked"]}
    assert "b" in blocked_ids
    assert any(("ожидание" in " ".join(item["reasons"]) or "ждет" in " ".join(item["reasons"])) for item in blocked["blocked"] if item["id"] == "b")


def test_coordination_continues_when_optional_task_fails(repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    monkeypatch.setenv("FAKE_FAIL_ID", "a")
    plan = make_plan(
        subtask("a", paths=("a.txt",), optional=True, marker="FAIL_MARKER"),
        subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=2)
    statuses = {item["id"]: item for item in result["subtasks"]}
    assert statuses["a"]["status"] == "failed"
    assert statuses["b"]["status"] == "completed"
    assert result["status"] in {"completed", "partially_completed"}
    assert result["status"] != "failed"


def test_coordinator_blocks_protected_scope_before_execution(repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    plan = make_plan(
        subtask("a", paths=(".codex/tools/ai_team_orchestrator.py",)),
        subtask("b", dependencies=("a",), paths=("b.txt",), role="tester"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=2)
    statuses = {item["id"]: item for item in result["subtasks"]}
    assert statuses["a"]["status"] == "blocked"
    assert statuses["a"]["leaf_task_id"] is None
    assert "governance" in (statuses["a"]["last_reason"] or "").casefold()
    blocked = coord.blocked(plan.id)
    assert "b" in {item["id"] for item in blocked["blocked"]}


def test_coordinator_pause_resume_and_cancel(repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    plan = make_plan(subtask("a", paths=("a.txt",)), subtask("b", paths=("b.txt",), role="tester"))
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    coord.pause(plan.id)
    paused = coord.step(plan.id, max_parallel=2)
    assert paused["status"] == "paused"
    assert all(item["status"] != "running" for item in paused["subtasks"])

    resumed = coord.resume(plan.id)
    assert resumed["status"] in {"completed", "partially_completed", "active"}
    assert any(item["id"] in {"a", "b"} for item in resumed["subtasks"])

    cancelled = coord.cancel(plan.id)
    assert cancelled["status"] == "cancelled"


def test_coordination_adapter_reads_pr46_without_writing_and_reports_p09(repo: Path) -> None:
    adapter = CoordinationAdapter(repo, actor="GPT-6")
    report = adapter.report()
    assert report["registry_available"] is False
    assert "open" in report["delegation"]["p09_status"]
    protected = adapter.check_write(".codex/tools/ai_team_orchestrator.py")
    assert protected.allowed is False
    new_module = adapter.check_write("ai_team/task_graph.py")
    assert new_module.allowed is True
    assert adapter.delegation_status().role_level_child_agents.startswith("Not available")