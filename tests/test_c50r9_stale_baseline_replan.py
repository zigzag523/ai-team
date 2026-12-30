"""C50r9: a queued non-isolate task whose plan baseline is stale after a
sibling task changed the shared root must be re-planned (not executed with a
stale plan), and only paths produced by terminal sibling tasks may be reused.

Regression for the silent stall: B stayed ``planned`` with an empty error when
A left uncommitted changes in the shared root. The fix re-plans B once against
the current root and allows the overlap only for A's recorded outputs; a dirty
file that no completed task produced still refuses execution.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

TEAM_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR = TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"


def load_orchestrator():
    spec = importlib.util.spec_from_file_location(
        "ai_team_orchestrator_c50r9_replan", ORCHESTRATOR)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


team = load_orchestrator()


def _init_repo(root: Path) -> None:
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "AGENTS.md").write_text("# Target Project Rules\n", encoding="utf-8")
    (root / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)


def _plan(*paths: str) -> str:
    listed = "\n".join(f"- `{path}`" for path in paths)
    return (
        "1. Критерии готовности.\nВыполнить изменение.\n\n"
        "2. Архитектура.\napp.py содержит add.\n\n"
        "3. Разрешённые к изменению файлы\n"
        f"{listed}\n\n"
        "4. Шаги реализации.\nДобавить изменение.\n\n"
        "5. Локальные тесты.\npytest -q\n"
    )


def _sibling_output(store, task_id: str, paths: list[str]) -> None:
    item = store.load(task_id)
    item["status"] = "reviewed"
    item["isolate"] = False
    item["after_paths"] = paths
    item["new_or_changed_paths"] = paths
    store.save(item)


def _sibling_status(store, task_id: str, status: str, paths: list[str]) -> None:
    item = store.load(task_id)
    item["status"] = status
    item["isolate"] = False
    item["after_paths"] = paths
    item["new_or_changed_paths"] = paths
    store.save(item)


def _queued_task(store, root: Path, title: str, plan: str):
    item = store.create(title, "Add multiply function and test", [],
                        auto_pipeline=True, isolate=False)
    item["plan"] = plan
    item["status"] = "planned"
    store.save(item)
    # The queued task was planned before the sibling's uncommitted changes.
    with pytest.raises(RuntimeError, match="изменилось после формирования плана"):
        team.validate_plan_baseline(store.load(item["id"]), root)
    return item["id"]


def test_execute_replans_stale_baseline_for_queued_non_isolate_task(
        tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    store = team.TaskStore(root)
    a_id = store.create("A", "Add multiply", [], auto_pipeline=True, isolate=False)["id"]
    _sibling_output(store, a_id, ["app.py", "tests/test_app.py"])
    # A's changes are still uncommitted in the shared root.
    (root / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\n"
        "def test_multiply():\n    from app import multiply\n    assert multiply(2, 3) == 6\n",
        encoding="utf-8")

    b_id = _queued_task(store, root, "B overlapping", _plan("app.py", "tests/test_app.py"))

    monkeypatch.setattr(
        team, "generate_plan_for_item",
        lambda *args, **kwargs: (_plan("app.py", "tests/test_app.py"), "test"))
    monkeypatch.setattr(team, "_execution_preflight_research", lambda *args, **kwargs: {})
    monkeypatch.setattr(team, "run_codex", lambda *args, **kwargs: "done")

    def fake_review(args):
        item = team.TaskStore(Path(args.root)).load(args.id)
        item["status"] = "reviewed"
        item["review_report"] = "Вердикт: APPROVE"
        item["tester_status"] = "pass"
        team.TaskStore(Path(args.root)).save(item)
        return 0

    monkeypatch.setattr(team, "review_task", fake_review)

    rc = team.continue_auto_pipeline(root, b_id, "codex", 10)

    assert rc == 0
    fresh = store.load(b_id)
    assert fresh["status"] == "reviewed"
    assert fresh["replan_count"] == 1
    assert set(fresh["overlap_paths"]) == {"app.py", "tests/test_app.py"}
    assert set(fresh["baseline_paths"]) == {"app.py", "tests/test_app.py"}
    assert fresh["plan_source"] == "test"


def test_replan_never_allows_dirty_files_without_sibling_output(
        tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    store = team.TaskStore(root)
    a_id = store.create("A", "Add multiply", [], auto_pipeline=True, isolate=False)["id"]
    _sibling_output(store, a_id, ["app.py", "tests/test_app.py"])
    (root / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8")
    # A user edit that no completed task produced: still off-limits.
    (root / "user_edit.py").write_text("USER_VALUE = 'keep-me'\n", encoding="utf-8")

    b_id = _queued_task(
        store, root, "B overlapping",
        _plan("app.py", "tests/test_app.py", "user_edit.py"))

    monkeypatch.setattr(
        team, "generate_plan_for_item",
        lambda *args, **kwargs: (
            _plan("app.py", "tests/test_app.py", "user_edit.py"), "test"))
    monkeypatch.setattr(team, "_execution_preflight_research", lambda *args, **kwargs: {})
    monkeypatch.setattr(team, "run_codex", lambda *args, **kwargs: "done")

    with pytest.raises(RuntimeError, match="вне завершённых задач"):
        team.continue_auto_pipeline(root, b_id, "codex", 10)

    fresh = store.load(b_id)
    assert fresh["status"] == "plan_failed"
    assert "user_edit.py" in fresh["error"]


def test_validate_execution_scope_still_rejects_baseline_without_allowlist(
        tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    (root / "user_edit.py").write_text("USER_VALUE = 'keep-me'\n", encoding="utf-8")

    item = {
        "plan": _plan("user_edit.py"),
        "baseline_paths": ["user_edit.py"],
        "baseline_hashes": {"user_edit.py": "deadbeef"},
        "overlap_paths": [],
    }
    with pytest.raises(RuntimeError, match="уже изменённый до задачи файл"):
        team.validate_execution_scope(item, root)


def test_replan_committed_sibling_marks_plan_failed_with_reason(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    store = team.TaskStore(root)
    a_id = store.create("A", "Add multiply", [], auto_pipeline=True, isolate=False)["id"]
    _sibling_output(store, a_id, ["app.py", "tests/test_app.py"])

    # B is planned before A commits: its baseline_commit is the old HEAD.
    b_id = store.create("B overlapping", "Add multiply function and test", [],
                        auto_pipeline=True, isolate=False)["id"]
    b_item = store.load(b_id)
    b_item["plan"] = _plan("app.py", "tests/test_app.py")
    b_item["status"] = "planned"
    store.save(b_item)
    old_head = team.git_head_commit(root)

    # A commits: HEAD moves, and baseline_commit is immutable for the existing
    # task, so the replan must fail closed instead of an unhandled TaskStoreError.
    (root / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\n"
        "def test_multiply():\n    from app import multiply\n    assert multiply(2, 3) == 6\n",
        encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@example.com",
                    "-c", "user.name=t", "commit", "-qm", "A"], check=True)
    assert team.git_head_commit(root) != old_head

    monkeypatch.setattr(
        team, "generate_plan_for_item",
        lambda *args, **kwargs: (_plan("app.py", "tests/test_app.py"), "test"))
    monkeypatch.setattr(team, "_execution_preflight_research", lambda *args, **kwargs: {})
    monkeypatch.setattr(team, "run_codex", lambda *args, **kwargs: "done")

    with pytest.raises(RuntimeError, match="неизменяемый baseline_commit"):
        team.continue_auto_pipeline(root, b_id, "codex", 10)

    fresh = store.load(b_id)
    assert fresh["status"] == "plan_failed"
    assert "неизменяемый baseline_commit" in fresh["error"]
    assert fresh["baseline_commit"] == old_head  # old baseline restored, not clobbered


def test_replan_does_not_allow_overlap_from_failed_sibling(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _init_repo(root)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    store = team.TaskStore(root)
    a_id = store.create("A failed", "Add multiply", [], auto_pipeline=True, isolate=False)["id"]
    _sibling_status(store, a_id, "plan_failed", ["app.py"])
    # A's partial edit is dirty when B is planned; B's baseline includes it.
    (root / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
        "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8")
    b_id = store.create("B overlapping", "Add multiply function and test", [],
                        auto_pipeline=True, isolate=False)["id"]
    b_item = store.load(b_id)
    b_item["plan"] = _plan("app.py")
    b_item["status"] = "planned"
    store.save(b_item)
    # Change app.py again so B's baseline hashes are stale; the file is still
    # an old-baseline path that only a non-reviewed (failed) sibling touched.
    (root / "app.py").write_text(
        (root / "app.py").read_text(encoding="utf-8") + "\n# second edit\n",
        encoding="utf-8")

    monkeypatch.setattr(
        team, "generate_plan_for_item",
        lambda *args, **kwargs: (_plan("app.py"), "test"))
    monkeypatch.setattr(team, "_execution_preflight_research", lambda *args, **kwargs: {})
    monkeypatch.setattr(team, "run_codex", lambda *args, **kwargs: "done")

    with pytest.raises(RuntimeError, match="вне завершённых задач"):
        team.continue_auto_pipeline(root, b_id, "codex", 10)

    fresh = store.load(b_id)
    assert fresh["status"] == "plan_failed"
    assert "вне завершённых задач" in fresh["error"]