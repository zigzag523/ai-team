"""Contract and gap tests for PR #69 (6546ff5aaf).

Run against the audited SHA by the offline runner.  These tests are deliberately
independent of the PR's own suite: they target scenarios the PR either misses or
only covers with a single happy path.

Areas: Tool Runtime, Tool Checkpoint, Worktree Result, Admission, Skills v2,
Project Memory and the Termux health script.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ai_team.admission import AdmissionError, AdmissionGate, scopes_overlap
from ai_team.project_memory import ProjectMemoryCorruptError, ProjectMemoryStore
from ai_team.skills_v2 import SkillError, SkillRegistryV2
from ai_team.tool_checkpoint import MAX_CHECKPOINT_BYTES, CheckpointTooLarge, ToolCheckpointStore
from ai_team.tool_runtime import (
    ExecutionBudget,
    PermissionPolicy,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    execute_call,
)
from ai_team.worktree_result import (
    WorktreeResultError,
    apply_result,
    record_task_result,
    result_status,
    validate_apply_result,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_state_home():
    """Project memory/worktrees must not follow symlinked state directories.

    This environment links ~/.local/state to a persistent volume; point the
    tests at a real private directory under /tmp instead.
    """
    state = Path(tempfile.mkdtemp(prefix="nightqa-state-", dir="/tmp"))
    previous = os.environ.get("XDG_STATE_HOME")
    os.environ["XDG_STATE_HOME"] = str(state)
    try:
        yield state
    finally:
        if previous is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = previous
        shutil.rmtree(state, ignore_errors=True)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _init_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "QA Tests")
    _git(root, "config", "user.email", "qa@example.invalid")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    return _git(root, "rev-parse", "HEAD^{commit}")


def _reviewed_task(repo: Path, base: str, worktree: Path, filename: str = "new.txt") -> dict:
    from ai_team.task_store import TaskStore
    from ai_team.worktrees import WorktreeManager

    store = TaskStore(repo)
    item = store.create("Contract task", "Exercise the contract", [])
    item["status"] = "reviewed"
    item["plan"] = "3. Разрешённые к изменению файлы\n- new.txt\n4. Этапы"
    item["baseline_commit"] = base
    item["baseline_paths"] = []
    item["new_or_changed_paths"] = [filename]
    item["unexpected_paths"] = []
    item["preexisting_paths_modified_during_task"] = []
    item["disappeared_from_status_paths"] = []
    manager = WorktreeManager(repo)  # XDG_STATE_HOME is provided by the fixture
    record = manager.create(item["id"], base)
    record.update({"state": "ready", "updated_at": "2026-12-23T00:00:00+00:00", "issue": None})
    item["worktree"] = record
    (Path(record["path"]) / filename).write_text("hello\n", encoding="utf-8")
    store.save(item)
    return item


def _tool_registry() -> ToolRegistry:
    registry = ToolRegistry()

    def echo(arguments, context):
        return {"ok": True, "echo": arguments}

    registry.register(ToolSpec(
        "echo", "Echo arguments", {"type": "object", "properties": {"text": {"type": "string"}}},
        "READ_ONLY", False, "A", echo,
    ))
    return registry


def _policy() -> PermissionPolicy:
    return PermissionPolicy(role="coder", allowed_tiers=("READ_ONLY", "SAFE_LOCAL_WRITE"),
                           allowed_stages=("A", "D"))


# ---------------------------------------------------------------------------
# Tool Checkpoint
# ---------------------------------------------------------------------------


def test_checkpoint_roundtrip_clear_and_missing(tmp_path):
    runtime = tmp_path / "runtime"
    store = ToolCheckpointStore(runtime, task_id="task-1", snapshot_id="snap-1", stage="execute", role="coder")
    assert store.load() is None
    payload = store.save(
        iteration=3, status="in_flight",
        messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
        completed_calls=[{"id": "c1", "name": "echo"}],
        input_tokens=11, output_tokens=7, tool_calls_made=1, final_text="",
    )
    assert payload["iteration"] == 3
    loaded = store.load()
    assert loaded is not None
    assert loaded["iteration"] == 3
    assert loaded["status"] == "in_flight"
    assert [m["content"] for m in loaded["messages"]] == ["hi", "hello"]
    assert loaded["completed_calls"] == [{"id": "c1", "name": "echo"}]
    store.clear()
    assert store.load() is None
    assert not Path(store.path).exists()


def test_checkpoint_rejects_unknown_status_and_oversize(tmp_path):
    store = ToolCheckpointStore(tmp_path / "runtime", task_id="t", snapshot_id="s", stage="execute", role="r")
    with pytest.raises(ValueError):
        store.save(iteration=1, status="bogus", messages=[], completed_calls=[],
                  input_tokens=0, output_tokens=0, tool_calls_made=0)
    # _scrub_value caps strings/collections, so the overshoot has to come from a
    # large nested payload that survives the caps (200 calls x 200 keys x 300 chars).
    big_calls = [
        {"id": str(i), "arguments": {f"k{j}": "x" * 300 for j in range(200)}}
        for i in range(200)
    ]
    with pytest.raises(CheckpointTooLarge):
        store.save(iteration=2, status="executing", messages=[], completed_calls=big_calls,
                  input_tokens=0, output_tokens=0, tool_calls_made=0)


def test_checkpoint_oversized_or_truncated_file_is_not_loaded(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    store = ToolCheckpointStore(runtime, task_id="t", snapshot_id="s", stage="execute", role="r")
    # Create the real path first (save is atomic and creates the directory), then
    # replace it with oversized/truncated payloads: load must fail closed.
    store.save(iteration=1, status="executing", messages=[], completed_calls=[],
              input_tokens=0, output_tokens=0, tool_calls_made=0)
    assert store.load() is not None
    Path(store.path).write_text("{" + "1" * (MAX_CHECKPOINT_BYTES + 100), encoding="utf-8")
    assert store.load() is None
    # Truncated JSON and a non-object payload are also not loaded.
    Path(store.path).write_text('{"iteration": 1, ', encoding="utf-8")
    assert store.load() is None
    Path(store.path).write_text("[]", encoding="utf-8")
    assert store.load() is None


def test_checkpoint_rejects_wrong_types_in_loaded_payload(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    store = ToolCheckpointStore(runtime, task_id="t", snapshot_id="s", stage="execute", role="r")
    store.path.parent.mkdir(parents=True, exist_ok=True)
    Path(store.path).write_text(json.dumps({
        "schema_version": 1, "key": store.key,
        "iteration": "not-an-int", "status": "executing", "messages": [],
        "completed_calls": [], "input_tokens": 0, "output_tokens": 0,
        "tool_calls_made": 0, "final_text": "", "reason": "",
    }), encoding="utf-8")
    assert store.load() is None


# ---------------------------------------------------------------------------
# Tool Runtime
# ---------------------------------------------------------------------------


def test_tool_runtime_structured_errors_for_unknown_tool_and_bad_args():
    registry = _tool_registry()
    policy = _policy()
    context = ToolContext(root=Path.cwd(), role="coder")
    unknown = execute_call(registry, policy, {"id": "1", "name": "nope", "arguments": {}},
                          context, ExecutionBudget())
    assert unknown.ok is False
    assert unknown.error_kind in {"tool_not_found", "not_found", "unknown_tool"}
    bad_args = execute_call(registry, policy, {"id": "2", "name": "echo", "arguments": {"text": 123}},
                          context, ExecutionBudget())
    assert bad_args.ok is False
    assert "argument" in (bad_args.error_kind or "").lower() or bad_args.error_kind


def test_tool_runtime_budget_exhaustion_is_structured():
    registry = _tool_registry()
    policy = _policy()
    context = ToolContext(root=Path.cwd(), role="coder")
    budget = ExecutionBudget(max_calls=0)
    result = execute_call(registry, policy, {"id": "1", "name": "echo", "arguments": {"text": "x"}},
                        context, budget)
    assert result.ok is False
    assert result.error_kind in {"max_tool_calls", "limit", "budget_exhausted", "budget"}


def test_tool_runtime_cancel_prevents_execution():
    registry = _tool_registry()
    policy = _policy()
    called: list[str] = []

    def sensitive(arguments, context):
        called.append("yes")
        return {"ok": True}

    registry.register(ToolSpec("sensitive", "s", {"type": "object"}, "SAFE_LOCAL_WRITE", True, "D", sensitive))
    context = ToolContext(root=Path.cwd(), role="coder", cancel=lambda: True)
    result = execute_call(registry, policy, {"id": "1", "name": "sensitive", "arguments": {}},
                        context, ExecutionBudget())
    assert called == []
    assert result.ok is False


def test_tool_runtime_timeout_is_reported():
    registry = _tool_registry()

    def slow(arguments, context):
        import time
        time.sleep(1.0)
        return {"ok": True}

    registry.register(ToolSpec("slow", "s", {"type": "object"}, "READ_ONLY", False, "A", slow,
                            timeout_seconds=0.2))
    context = ToolContext(root=Path.cwd(), role="coder")
    result = execute_call(registry, _policy(), {"id": "1", "name": "slow", "arguments": {}},
                        context, ExecutionBudget())
    assert result.ok is False
    assert result.error_kind == "timeout"


# ---------------------------------------------------------------------------
# Worktree Result
# ---------------------------------------------------------------------------


def test_worktree_result_rejects_stale_baseline_and_dirty_target(tmp_path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    worktree = tmp_path / "worktree"
    item = _reviewed_task(repo, base, worktree)
    saved = record_task_result(repo, item, Path(item["worktree"]["path"]))
    assert saved["result_state"] == "ready_to_apply"

    target = tmp_path / "target"
    subprocess.run(["git", "clone", "-q", str(repo), str(target)], check=True)
    # Move the target away from the recorded baseline.
    (target / "extra.txt").write_text("x\n", encoding="utf-8")
    _git(target, "add", ".")
    _git(target, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
         "commit", "-qm", "drift")
    with pytest.raises(WorktreeResultError):
        validate_apply_result(repo, item["id"], target)
    with pytest.raises(WorktreeResultError):
        apply_result(repo, item["id"], target, confirmed=True)


def test_worktree_result_rejects_dirty_target(tmp_path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    item = _reviewed_task(repo, base, tmp_path / "worktree")
    record_task_result(repo, item, Path(item["worktree"]["path"]))
    target = tmp_path / "target"
    subprocess.run(["git", "clone", "-q", str(repo), str(target)], check=True)
    (target / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(WorktreeResultError):
        apply_result(repo, item["id"], target, confirmed=True)


def test_worktree_result_path_traversal_patch_is_not_applied(tmp_path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    item = _reviewed_task(repo, base, tmp_path / "worktree")
    saved = record_task_result(repo, item, Path(item["worktree"]["path"]))
    patch_path = Path(saved["result_patch"])

    # Replace the patch with one that tries to escape the target and refresh its hash.
    evil = (
        "diff --git a/../../escaped.txt b/../../escaped.txt\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/../../escaped.txt\n"
        "@@ -0,0 +1 @@\n"
        "+pwned\n"
    )
    patch_path.write_text(evil, encoding="utf-8")
    import hashlib

    from ai_team.task_store import TaskStore

    item = TaskStore(repo).load(item["id"])  # re-read: record_task_result bumped the revision
    item["result_patch"] = str(patch_path)
    item["result_patch_sha256"] = hashlib.sha256(evil.encode()).hexdigest()
    TaskStore(repo).save(item)

    target = tmp_path / "target"
    subprocess.run(["git", "clone", "-q", str(repo), str(target)], check=True)
    with pytest.raises(WorktreeResultError):
        apply_result(repo, item["id"], target, confirmed=True)
    assert not (tmp_path / "escaped.txt").exists()
    assert not (target / "escaped.txt").exists()
    # The target must still be clean apart from the clone's own state.
    assert _git(target, "status", "--porcelain") == ""


def test_worktree_result_double_apply_fails_without_duplicating(tmp_path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    item = _reviewed_task(repo, base, tmp_path / "worktree")
    record_task_result(repo, item, Path(item["worktree"]["path"]))
    target = tmp_path / "target"
    subprocess.run(["git", "clone", "-q", str(repo), str(target)], check=True)
    first = apply_result(repo, item["id"], target, confirmed=True)
    assert first["result_state"] == "applied"
    with pytest.raises(WorktreeResultError):
        apply_result(repo, item["id"], target, confirmed=True)
    assert (target / "new.txt").read_text(encoding="utf-8") == "hello\n"
    assert _git(target, "status", "--porcelain") == "?? new.txt"


def test_result_status_reports_missing_patch(tmp_path):
    repo = tmp_path / "repo"
    base = _init_repo(repo)
    item = _reviewed_task(repo, base, tmp_path / "worktree")
    status = result_status(repo, item["id"])
    assert status["result_state"] == "not_saved"
    assert status["patch"] == ""


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def test_admission_limits_and_overlap():
    gate = AdmissionGate(max_workers=2)
    assert gate.try_acquire("a", ["src/a"]) is True
    assert gate.try_acquire("b", ["src/a"]) is False       # overlapping scope
    assert gate.try_acquire("b", ["src/b"]) is True        # slot 2
    assert gate.try_acquire("c", ["src/c"]) is False       # worker limit
    assert gate.active_count() == 2
    gate.release("a")
    assert gate.try_acquire("c", ["src/c"]) is True
    assert scopes_overlap(["a/b"], ["a/b/c"]) is True
    assert scopes_overlap(["./a//b"], ["a/b/"]) is True
    assert scopes_overlap(["a"], ["b"]) is False


def test_admission_rejects_unsafe_scopes():
    gate = AdmissionGate(max_workers=2)
    for bad in ("/etc/passwd", "../escape", "a/../../b"):
        with pytest.raises(AdmissionError):
            gate.try_acquire("task", [bad])
    # Empty entries are ignored, not treated as a root scope.
    assert gate.try_acquire("empty-task", ["", "   "]) is True
    with pytest.raises(AdmissionError):
        AdmissionGate(max_workers=0)
    with pytest.raises(AdmissionError):
        gate.try_acquire("", ["a"])
    # Releasing an unknown task is harmless and does not consume a slot.
    gate.release("nobody")
    gate.release("empty-task")
    assert gate.active_count() == 0


def test_admission_concurrent_acquisition_has_no_overlap():
    gate = AdmissionGate(max_workers=4)
    results: list[bool] = []
    lock = threading.Lock()

    def attempt(i: int) -> None:
        acquired = gate.try_acquire(f"task-{i}", [f"scope-{i % 2}"])
        with lock:
            results.append(acquired)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(attempt, range(64)))
    # Two scopes only: at most one holder per scope, and never more than max_workers.
    active_scopes = [gate.active_scopes(f"task-{i}") for i in range(64)]
    holders = [s for s in active_scopes if s]
    assert len(holders) <= 4
    assert len(holders) == len({s[0] for s in holders})
    assert sum(results) == len(holders)


# ---------------------------------------------------------------------------
# Skills v2
# ---------------------------------------------------------------------------


def _skill_tree(root: Path, skill_id: str, body: str = "Body", *, extra_file: bool = False) -> None:
    skill = root / skill_id
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        f"id: {skill_id}\n"
        f"name: {skill_id}\n"
        f"description: Contract skill {skill_id}\n"
        "version: 1.0.0\n"
        'roles: ["coder"]\n'
        'triggers: ["contract"]\n'
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )
    if extra_file:
        (skill / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")


def test_skills_v2_conflicting_triggers_and_empty_role(tmp_path):
    root = tmp_path / "skills"
    _skill_tree(root, "alpha", "First body")
    _skill_tree(root, "beta", "Second body")
    # Both declare the same trigger and role: the registry must surface the overlap.
    (root / "alpha" / "SKILL.md").write_text(
        (root / "alpha" / "SKILL.md").read_text(encoding="utf-8").replace(
            'triggers: ["contract"]', 'triggers: ["shared-trigger"]'
        ),
        encoding="utf-8",
    )
    (root / "beta" / "SKILL.md").write_text(
        (root / "beta" / "SKILL.md").read_text(encoding="utf-8").replace(
            'triggers: ["contract"]', 'triggers: ["shared-trigger"]'
        ),
        encoding="utf-8",
    )
    registry = SkillRegistryV2([root])
    registry.discover()
    conflicts = registry.conflicts()
    assert any(c.get("type") == "overlapping_triggers" for c in conflicts), conflicts

    empty_root = tmp_path / "empty"
    empty_root.mkdir()
    assert SkillRegistryV2([empty_root]).discover() == ()
    assert len(SkillRegistryV2([empty_root]).select("anything", "coder")) == 0


def test_skills_v2_duplicate_ids_across_roots_last_wins_characterisation(tmp_path):
    """Characterisation, not a guarantee: the current index is a dict keyed by id.

    Two roots providing the same skill id silently collapse to one entry.  This
    is recorded as a QA gap (ambiguous overrides should be an explicit conflict)
    so the behaviour is visible instead of accidental.
    """
    root_a = tmp_path / "skills-a"
    root_b = tmp_path / "skills-b"
    _skill_tree(root_a, "dup", "first")
    _skill_tree(root_b, "dup", "second")
    registry = SkillRegistryV2([root_a, root_b])
    assert [skill.id for skill in registry.discover()].count("dup") == 1
    assert registry.conflicts() == []


def test_skills_v2_missing_root_is_skipped_and_executable_is_rejected(tmp_path):
    # A missing root is skipped (discover is total), while a symlinked root or an
    # executable inside a skill is a hard error.
    assert SkillRegistryV2([tmp_path / "does-not-exist"]).discover() == ()
    root = tmp_path / "skills"
    _skill_tree(root, "bad", "Body", extra_file=True)
    with pytest.raises(SkillError):
        SkillRegistryV2([root]).discover()


def test_skills_v2_selection_is_bounded_and_deterministic(tmp_path):
    root = tmp_path / "skills"
    for index in range(6):
        _skill_tree(root, f"skill-{index}", f"Body {index} " * 40)
    registry = SkillRegistryV2([root])
    first = registry.select("contract trigger", "coder", limit=3, max_chars=1200)
    second = registry.select("contract trigger", "coder", limit=3, max_chars=1200)
    assert [s.id for s in first] == [s.id for s in second]
    assert len(first) <= 3
    assert all(len(s.body) <= 1200 for s in first)
    assert sum(len(s.body) for s in first) <= 1200 * len(first)


# ---------------------------------------------------------------------------
# Project Memory
# ---------------------------------------------------------------------------


def test_project_memory_concurrent_adds_are_preserved(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    store = ProjectMemoryStore(root)
    errors: list[BaseException] = []

    def add(i: int):
        try:
            store.add("architecture", f"Concurrent note number {i} about the architecture.")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    approved = [e for e in store.list_entries(statuses=("pending", "approved"))]
    assert len(approved) == 12


def test_project_memory_corrupt_json_is_not_repaired_silently(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    store = ProjectMemoryStore(root)
    entry, _ = store.add("architecture", "A durable fact.")
    store.approve(entry["id"])
    memory_path = Path(store.path)
    memory_path.write_text("{ this is not json", encoding="utf-8")
    with pytest.raises(ProjectMemoryCorruptError):
        store.list_entries()


# ---------------------------------------------------------------------------
# Termux health script
# ---------------------------------------------------------------------------


def test_termux_health_rejects_bad_json(tmp_path):
    script = Path(__file__).resolve().parents[3] / "scripts" / "termux" / "health.py"
    if not script.exists():
        pytest.skip("termux health script not present in this ref")
    import subprocess
    import sys

    status = tmp_path / "status.json"
    status.write_text("{ not json", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), "--status-file", str(status)],
        capture_output=True, text=True, timeout=30,
    )
    # The script must either fail cleanly with a non-zero code or report the
    # problem in its output; it must not crash with a traceback-only success.
    assert proc.returncode != 0 or "invalid" in (proc.stdout + proc.stderr).lower() or "json" in (proc.stdout + proc.stderr).lower()
    assert "Traceback" not in proc.stderr[-2000:] or proc.returncode != 0