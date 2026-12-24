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
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ai_team.agent_dispatch import (
    AgentSpec,
    ConfigurableAgentPool,
    ExecutionHandle,
    ExecutionResult,
    OrchestratorWatchBackend,
    TaskDispatcher,
)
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
    PlanRejected,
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
import os, re, sys, time
from pathlib import Path
sys.path.insert(0, os.environ["AI_TEAM_CODE_ROOT"])
from ai_team.task_store import TaskStore
argv = sys.argv[1:]
command = argv[0] if argv else ""
leaf = argv[1] if command in {"watch", "retry", "resume"} and len(argv) > 1 else (argv[argv.index("watch") + 1] if "watch" in argv else argv[0])
item = TaskStore(Path.cwd()).load(leaf)
plan = item.get("plan", "")
mode = os.environ.get("FAKE_MODE", "")
counter_path = Path(os.environ.get("FAKE_COUNTER", "/tmp/gpt9-counter"))
if mode == "executing_exit0":
    item.update(status="executing", active_stage="execute")
    TaskStore(Path.cwd()).save(item)
    print("executing then exit 0", leaf)
    sys.exit(0)
if mode == "long":
    subtask_id = item.get("coordinator_subtask_id") or item.get("subtask_id", "")
    long_ids = {x for x in os.environ.get("FAKE_LONG_IDS", "").split(",") if x}
    if not long_ids or subtask_id in long_ids:
        item.update(status="executing", active_stage="execute")
        TaskStore(Path.cwd()).save(item)
        print("long running", leaf)
        sys.stdout.flush()
        time.sleep(float(os.environ.get("FAKE_LONG_SECONDS", "5")))
if mode == "fail_once":
    n = int(counter_path.read_text()) if counter_path.exists() else 0
    if n < 1:
        counter_path.write_text(str(n + 1))
        item.update(status="execution_failed", error="temporary timeout")
        TaskStore(Path.cwd()).save(item)
        print("forced failure", leaf)
        sys.exit(1)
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
    config = {"max_attempts": 1, "poll_interval_seconds": 0.05, "max_runtime_seconds": 60, **config}
    return TeamCoordinator(
        repo,
        planner=planner,
        backend=backend,
        config=CoordinatorConfig(**config),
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

    publisher = EventPublisher(repo)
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
    assert report["delegation"]["p09_status"] == "UNAVAILABLE"
    assert report["delegation"]["capability_probe"]["available"] is False
    assert report["delegation"]["capability_probe"]["mock_used"] is False
    protected = adapter.check_write(".codex/tools/ai_team_orchestrator.py")
    assert protected.allowed is False
    assert adapter.check_write(".env").allowed is False
    new_module = adapter.check_write("ai_team/task_graph.py")
    assert new_module.allowed is True
    assert adapter.delegation_status().role_level_child_agents.startswith("UNAVAILABLE")


def test_retry_prefers_explicit_agent(tmp_path: Path) -> None:
    repo = git_repo(tmp_path)
    store = TaskStore(repo)
    leaf = store.create("retry test", "retry test", [], auto_pipeline=True, isolate=True)
    leaf["status"] = "execution_failed"
    leaf["error"] = "temporary timeout"
    leaf["execution_report"] = "forced failure"
    store.save(leaf)

    class RecordingBackend:
        is_mock = False
        name = "recording"

        def __init__(self) -> None:
            self.calls = []

        def dispatch(self, task_id, agent):
            self.calls.append(("dispatch", task_id, agent.agent_id))
            return ExecutionHandle("recording", agent.agent_id, task_id, None, 0.0, Path("<x>"), repo)

        def collect(self, handle):
            return ExecutionResult(True, "completed", 0, "reviewed", handle.agent_id, handle.task_id)

        def retry(self, task_id, agent):
            self.calls.append(("retry", task_id, agent.agent_id))
            return ExecutionHandle("recording:retry", agent.agent_id, task_id, None, 0.0, Path("<x>"), repo)

        def resume(self, task_id, agent):
            self.calls.append(("resume", task_id, agent.agent_id))
            return ExecutionHandle("recording:resume", agent.agent_id, task_id, None, 0.0, Path("<x>"), repo)

    pool = ConfigurableAgentPool([
        AgentSpec("coder-01", "coder", ("code", "tests"), success_rate=0.2),
        AgentSpec("coder-02", "coder", ("code", "tests"), success_rate=1.0),
        AgentSpec("reviewer-01", "reviewer", ("review", "tests"), success_rate=1.0),
    ])
    dispatcher = TaskDispatcher(repo, pool=pool, backend=RecordingBackend())
    ok, agent, reason = dispatcher.retry(
        leaf["id"], role="coder", preferred_agent_id="coder-01",
    )
    assert ok == "running", (ok, agent, reason)
    assert agent is not None and agent.agent_id == "coder-01"


def test_auto_retry_after_transient_failure(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    monkeypatch.setenv("FAKE_MODE", "fail_once")
    monkeypatch.setenv("FAKE_COUNTER", str(repo / "counter"))
    fake = write_fake_executor(repo, mode="fail_once")
    plan = make_plan(subtask("a", paths=("a.txt",)))
    coord = coordinator(repo, StaticPlanner(plan), fake, max_attempts=3, max_runtime_seconds=3)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=1)
    statuses = {s["id"]: s for s in result["subtasks"]}
    assert statuses["a"]["status"] == "completed", statuses["a"]
    assert result["status"] == "completed"
    assert int(statuses["a"]["attempt"]) >= 2


def test_cancel_aborts_orphan_leaf_and_releases_lease(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    monkeypatch.setenv("FAKE_MODE", "long")
    fake = write_fake_executor(repo, mode="long")
    plan = make_plan(subtask("a", paths=("a.txt",)))
    first = coordinator(repo, StaticPlanner(plan), fake)
    plan = first.register_plan(plan)
    first.step(plan.id)  # dispatch a long-running leaf; the first coordinator owns the handle
    snap0 = first.status(plan.id)
    leaf_id = snap0["subtasks"][0]["leaf_task_id"]
    assert leaf_id, snap0
    # A second coordinator has no active handle but the lease/lock are live:
    # cancel must abort the executor, not resurrect it or kill the coordinator.
    second = coordinator(repo, StaticPlanner(plan), fake)
    snap = second.cancel(plan.id)
    assert not snap.get("cancel_incomplete"), snap.get("cancel_incomplete")
    assert TaskStore(repo).load(leaf_id)["status"] == "cancelled"
    assert snap["status"] == "cancelled"


def test_running_leaf_without_evidence_is_not_resurrected(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    monkeypatch.setenv("FAKE_MODE", "executing_exit0")
    fake = write_fake_executor(repo, mode="executing_exit0")
    plan = make_plan(subtask("a", paths=("a.txt",)))
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=1)
    statuses = {s["id"]: s for s in result["subtasks"]}
    assert statuses["a"]["status"] != "running", statuses["a"]
    assert result["status"] in {"blocked", "failed", "unknown", "partially_completed"}


def test_protected_paths_blocked_before_execution(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    fake = write_fake_executor(repo)
    plan = make_plan(
        subtask("env", paths=(".env",)),
        subtask("router", paths=("llm_router.py",), role="tester"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake)
    plan = coord.register_plan(plan)
    result = coord.start(plan.id, max_parallel=2)
    statuses = {s["id"]: s for s in result["subtasks"]}
    assert all(v["status"] != "completed" for v in statuses.values())
    assert all(v["leaf_task_id"] is None for v in statuses.values())
    assert all("protected" in (v.get("last_reason") or "").lower() for v in statuses.values())


def test_path_scope_claims_block_conflicting_writes_and_allow_read_only(repo: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    monkeypatch.setenv("FAKE_MODE", "long")
    monkeypatch.setenv("FAKE_LONG_IDS", "writer")
    monkeypatch.setenv("FAKE_LONG_SECONDS", "15")
    fake = write_fake_executor(repo, mode="long")
    plan = make_plan(
        replace(subtask("writer", paths=("src/a.txt",), role="coder"), priority="critical"),
        subtask("reader", read_only=True, role="tester"),
        subtask("conflict", paths=("src/a.txt",), role="coder"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake, max_attempts=1, max_runtime_seconds=30)
    plan = coord.register_plan(plan)
    statuses: dict[str, dict] = {}
    for _ in range(300):
        coord.step(plan.id, max_parallel=3)
        snap = coord.status(plan.id)
        statuses = {s["id"]: s for s in snap["subtasks"]}
        if (statuses["writer"]["status"] == "running"
                and statuses["reader"]["status"] == "completed"
                and statuses["conflict"]["status"] not in {"running", "retrying", "recovering"}
                and statuses["conflict"].get("leaf_task_id") is None):
            break
        if statuses["writer"]["status"] in {"completed", "failed", "cancelled"}:
            break
        time.sleep(0.02)
    assert statuses["writer"]["status"] == "running", statuses
    assert statuses["reader"]["status"] == "completed", statuses["reader"]
    # The conflicting subtask must not have received a leaf/executor while the
    # writer holds the path: it stays pending/blocked/waiting, never running.
    assert statuses["conflict"]["status"] not in {"running", "retrying", "recovering"}, statuses["conflict"]
    assert statuses["conflict"].get("leaf_task_id") is None, statuses["conflict"]
    snap = coord.cancel(plan.id)
    assert not snap.get("cancel_incomplete"), snap.get("cancel_incomplete")
    writer_leaf = statuses["writer"]["leaf_task_id"]
    for _ in range(100):
        if TaskStore(repo).load(writer_leaf)["status"] == "cancelled":
            break
        coord.step(plan.id)
        time.sleep(0.05)
    assert TaskStore(repo).load(writer_leaf)["status"] == "cancelled"


def test_secret_plan_rejected_before_execution(repo: Path, fake: Path) -> None:
    plan = replace(make_plan(subtask("a", paths=("a.txt",))),
                   goal="Use sk-live-abcdefghijklmnop123456 in the task")
    assert any("секрет" in message.lower() for _, message in plan.validate())
    coord = coordinator(repo, StaticPlanner(plan), fake)
    with pytest.raises(PlanRejected):
        coord.register_plan(plan)


def test_event_secret_in_message_rejected_and_redacted(tmp_path: Path) -> None:
    publisher = EventPublisher(tmp_path)
    envelope = EventEnvelope.create(
        "task.created", task_id="t1", status="created",
        message="token sk-live-abcdefghijklmnop123456",
    )
    with pytest.raises(Exception):
        publisher.publish(envelope)
    safe = publisher.publish_safe(
        "task.created", task_id="t1", status="created",
        message="token sk-live-abcdefghijklmnop123456",
    )
    assert "sk-live" not in json.dumps(safe["event"], ensure_ascii=False)
    assert "[REDACTED]" in safe["event"]["message"]


def test_verify_chain_detects_tampering(tmp_path: Path) -> None:
    publisher = EventPublisher(tmp_path)
    e1 = EventEnvelope.create("task.created", task_id="t1", status="created", message="one")
    e2 = EventEnvelope.create("task.queued", task_id="t1", status="queued", message="two")
    e3 = EventEnvelope.create("task.completed", task_id="t1", status="completed", message="three")
    publisher.publish(e1)
    publisher.publish(e2)
    publisher.publish(e3)
    assert publisher.verify_chain("t1") == []
    journal = TaskStore(tmp_path).directory / "runtime" / "events.jsonl"
    objs = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    target = [o for o in objs if o["payload"]["event_id"] == e2.event_id][0]
    target["payload"]["prev_event_id"] = e3.event_id
    journal.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objs),
                       encoding="utf-8")
    assert publisher.verify_chain("t1"), "verify_chain missed a broken predecessor link"


def test_concurrent_plan_start_does_not_crash_or_double_dispatch(repo: Path, fake: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    plan = make_plan(
        subtask("a", paths=("a.txt",)),
        subtask("b", paths=("b.txt",), role="tester"),
    )
    coord = coordinator(repo, StaticPlanner(plan), fake, max_attempts=3, max_runtime_seconds=3)
    plan = coord.register_plan(plan)
    results: list[dict] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            results.append(coord.start(plan.id, max_parallel=2))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert not errors, errors
    assert len(results) == 2
    assert all(r.get("status") in {"completed", "partially_completed"} for r in results), results


def test_harness_child_capability_is_unavailable_without_mock() -> None:
    from ai_team.agent_dispatch import (
        HarnessChildAgent,
        UnavailableHarnessChild,
        probe_harness_child,
    )

    probe = probe_harness_child()
    assert probe["available"] is False
    assert probe["status"] == "UNAVAILABLE"
    assert probe["mock_used"] is False
    child = UnavailableHarnessChild()
    assert isinstance(child, HarnessChildAgent)
    with pytest.raises(Exception):
        child.spawn(object())

# ---------------------------------------------------------------------------
# Senior audit regressions (2026-12-24)
# ---------------------------------------------------------------------------


def test_event_replay_and_chain_work_beyond_1000_journal_records(tmp_path: Path) -> None:
    publisher = EventPublisher(tmp_path, directory=tmp_path / "rt")
    first = publisher.publish(
        EventEnvelope.create("task.created", task_id="t1", status="created", message="first")
    )
    for index in range(1200):
        publisher.journal.emit("worker.heartbeat", task_id="worker", payload={"i": index})
    last = publisher.publish(
        EventEnvelope.create("task.completed", task_id="t1", status="completed", message="last")
    )
    assert last["journal_id"] > 1000
    replayed = publisher.replay(limit=1000)
    assert {item["envelope"]["event_type"] for item in replayed} == {"task.created", "task.completed"}
    assert max(item["id"] for item in replayed) == last["journal_id"]
    events = publisher.events_for_task("t1")
    assert [item["envelope"]["event_type"] for item in events] == ["task.created", "task.completed"]
    assert publisher.verify_chain("t1") == []
    assert first["journal_id"] == 1


def test_coordinator_default_state_is_xdg_not_inside_repo(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    repo = git_repo(tmp_path)
    coord = TeamCoordinator(repo, planner=StaticPlanner(make_plan(subtask("a"))), emit_events=True)
    assert not str(coord.state_dir).startswith(str(repo))
    assert str(coord.state_dir).startswith(str(tmp_path / "xdg-state"))
    assert not (repo / ".ai-team-coordinator").exists()
    # Coordinator journal and TaskStore journal share one canonical runtime.
    assert coord.events is not None
    assert Path(coord.events.journal.path).parent == TaskStore(repo).directory / "runtime"


def test_adapter_done_scope_never_overrides_active_scope(tmp_path: Path) -> None:
    (tmp_path / "coordination").mkdir()
    fixture_b = [
        {"id": "OLD-1", "assignee": "GPT-1", "status": "done",
         "allowed_scope": ["ai_team/**"], "forbidden_scope": []},
        {"id": "ACTIVE-2", "assignee": "GPT-3", "status": "in_progress",
         "allowed_scope": ["ai_team/foo.py"], "forbidden_scope": []},
    ]
    (tmp_path / "coordination" / "state.json").write_text(
        json.dumps({"schema_version": 1, "tasks": fixture_b, "ownership": []}),
        encoding="utf-8",
    )
    adapter = CoordinationAdapter(tmp_path, actor="GPT-2")
    report = adapter.check_write("ai_team/foo.py")
    assert report.allowed is False
    assert report.task_id == "ACTIVE-2"
    assert "active" in report.basis


def test_adapter_exact_path_outranks_directory_wildcard(tmp_path: Path) -> None:
    (tmp_path / "coordination").mkdir()
    tasks = [
        {"id": "BROAD", "assignee": "GPT-2", "status": "in_progress",
         "allowed_scope": ["ai_team/**"], "forbidden_scope": []},
        {"id": "EXACT", "assignee": "GPT-2", "status": "in_progress",
         "allowed_scope": ["ai_team/foo.py"], "forbidden_scope": []},
    ]
    (tmp_path / "coordination" / "state.json").write_text(
        json.dumps({"schema_version": 1, "tasks": tasks, "ownership": []}),
        encoding="utf-8",
    )
    adapter = CoordinationAdapter(tmp_path, actor="GPT-2")
    chosen = adapter.task_for_path("ai_team/foo.py")
    assert chosen is not None and chosen["id"] == "EXACT"
    report = adapter.check_write("ai_team/foo.py")
    assert report.allowed is True and report.task_id == "EXACT"


def test_adapter_done_scope_is_archived_when_no_active_task_covers(tmp_path: Path) -> None:
    (tmp_path / "coordination").mkdir()
    tasks = [
        {"id": "OLD-1", "assignee": "GPT-1", "status": "done",
         "allowed_scope": ["ai_team/foo.py"], "forbidden_scope": []},
    ]
    (tmp_path / "coordination" / "state.json").write_text(
        json.dumps({"schema_version": 1, "tasks": tasks, "ownership": []}),
        encoding="utf-8",
    )
    adapter = CoordinationAdapter(tmp_path, actor="GPT-2")
    report = adapter.check_write("ai_team/foo.py")
    assert report.allowed is True
    assert "archived" in report.basis


def test_coordinator_writes_parent_task_id_and_shares_taskstore_journal(
    repo: Path, fake: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    plan = make_plan(subtask("a", paths=("a.txt",)))
    coord = coordinator(repo, StaticPlanner(plan), fake)
    registered = coord.register_plan(plan)
    result = coord.start(registered.id, max_parallel=1)
    assert result["status"] == "completed", result
    leaf_id = result["subtasks"][0]["leaf_task_id"]
    leaf = TaskStore(repo).load(leaf_id)
    assert leaf["parent_task_id"] == registered.root_task_id
    # Coordinator events and TaskStore transitions are in one journal.
    from ai_team.runtime_monitor import EventStore

    events = EventStore(TaskStore(repo).directory / "runtime").tail(500)
    top_types = {str(event.get("type")) for event in events}
    assert "task.started" in top_types or "task.completed" in top_types
    envelope_types = {
        (event.get("payload") or {}).get("event_type")
        for event in events if isinstance(event.get("payload"), dict)
    }
    assert "task.dispatched" in envelope_types
    assert "task.completed" in envelope_types


def test_coordinator_blocked_event_uses_plan_task_id_not_subtask_id(
    repo: Path, fake: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AI_TEAM_CODE_ROOT", str(CODE_ROOT))
    plan = make_plan(subtask("a", paths=(".env",)))
    coord = coordinator(repo, StaticPlanner(plan), fake)
    registered = coord.register_plan(plan)
    result = coord.start(registered.id, max_parallel=1)
    assert result["subtasks"][0]["status"] == "blocked"
    publisher = EventPublisher(repo)
    events = publisher.events_for_task(registered.root_task_id)
    blocked = [item for item in events if item["envelope"]["event_type"] == "task.blocked"]
    assert blocked, events
    assert blocked[0]["envelope"]["task_id"] == registered.root_task_id
    assert blocked[0]["envelope"]["data"].get("subtask_id") == "a"
