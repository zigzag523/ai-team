"""Isolated-task recovery snapshots the verified worktree, not the task root (#146)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import ai_team.dispatcher as dispatcher_module
from ai_team.dispatcher import Dispatcher
from ai_team.task_store import TaskStore


def _make_project(tmp_path: Path) -> tuple[Path, TaskStore, str]:
    project = tmp_path / "project"
    project.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    store = TaskStore(project)
    item = store.create("isolated", "isolated task", [])
    item["status"] = "executing"
    item["active_stage"] = "execute"
    item["isolate"] = True
    item["worktree"] = {
        "schema_version": 1,
        "state": "ready",
        "task_id": item["id"],
        "project_root": str(store.root),
        "path": str(tmp_path / "worktree"),
        "branch": "ai-team/task-" + item["id"],
        "base_commit": "a" * 40,
        "updated_at": "2026-12-26T00:00:00+00:00",
        "issue": None,
    }
    store.save(item)
    return project, store, item["id"]


def test_isolated_recovery_snapshot_uses_resolved_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, store, task_id = _make_project(tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    calls: list[Path] = []

    def git_status_paths(root):
        calls.append(Path(root))
        return ["dirty.txt"]

    def hash_dirty_paths(root, paths):
        calls.append(Path(root))
        return {path: "h" * 64 for path in paths}

    def resolve(root, store_arg, item):
        assert Path(root) == project
        return worktree, item

    fake = SimpleNamespace(
        resolve_task_workspace=resolve,
        git_status_paths=git_status_paths,
        hash_dirty_paths=hash_dirty_paths,
    )
    monkeypatch.setattr(dispatcher_module, "_orchestrator", lambda: fake)

    dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
    status, item = dispatcher._handle_active_stage(store.load(task_id))

    assert status == "ready"
    assert item["status"] == "interrupted"
    assert item["recovery_paths"] == ["dirty.txt"]
    assert item["recovery_hashes"] == {"dirty.txt": "h" * 64}
    assert calls and all(path == worktree for path in calls), calls
    assert project not in calls, "snapshot must not be taken on the task root"


def test_orphaned_stage_survives_worktree_reload(tmp_path, monkeypatch):
    """#281: resolve_task_workspace reloads the task; the interrupted transition must survive.

    The real implementation returns a fresh ``store.load(...)`` copy, so the
    in-memory ``status='interrupted'`` / ``interrupted_stage`` set before the
    call must be re-applied. Without it the task stays ``executing`` and the
    dispatcher never resumes it after a restart.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, store, task_id = _make_project(tmp_path)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "dirty.txt").write_text("dirty\n", encoding="utf-8")

    def resolve(root, store_arg, item):
        # Faithful to the real orchestrator: it returns a reloaded copy.
        return worktree, store.load(item["id"])

    fake = SimpleNamespace(
        resolve_task_workspace=resolve,
        git_status_paths=lambda root: ["dirty.txt"],
        hash_dirty_paths=lambda root, paths: {path: "h" * 64 for path in paths},
    )
    monkeypatch.setattr(dispatcher_module, "_orchestrator", lambda: fake)

    dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
    status, item = dispatcher._handle_active_stage(store.load(task_id))

    assert status == "ready"
    assert item["status"] == "interrupted"
    assert item["interrupted_stage"] == "execute"
    assert store.load(task_id)["status"] == "interrupted"
    assert item["recovery_paths"] == ["dirty.txt"]


def test_unresolvable_isolated_binding_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, store, task_id = _make_project(tmp_path)

    def resolve(root, store_arg, item):
        raise RuntimeError("Worktree задачи не прошёл проверку (missing); запуск запрещён.")

    fake = SimpleNamespace(
        resolve_task_workspace=resolve,
        git_status_paths=lambda root: ["should-not-be-read"],
        hash_dirty_paths=lambda root, paths: {"x": "y"},
    )
    monkeypatch.setattr(dispatcher_module, "_orchestrator", lambda: fake)

    dispatcher = Dispatcher(project, runner=lambda args, timeout: 0, notifier=None)
    status, item = dispatcher._handle_active_stage(store.load(task_id))

    assert status == "ready"
    assert item["status"] == "interrupted"
    assert item["recovery_paths"] == []
    assert item["recovery_hashes"] == {}
    assert "worktree задачи" in item["error"]
