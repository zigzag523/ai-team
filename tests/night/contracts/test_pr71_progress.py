"""Contract and gap tests for PR #71 (ceed9bd644).

Focus: Progress Dashboard event ordering, missing/invalid task ids, unknown and
boolean metrics, and attribution safety.  The dashboard must never fabricate a
zero or attribute an event to the wrong task.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_team.progress_dashboard import (
    collect_task_progress,
    render_overview,
    render_task_card,
)
from ai_team.runtime_monitor import EventStore
from ai_team.task_store import TaskStore

BASE = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


def iso(offset_seconds: int = 0) -> str:
    return (BASE + timedelta(seconds=offset_seconds)).isoformat()


def make_task(root: Path, title: str = "Dashboard contract", *, status: str = "executing",
              **fields) -> str:
    root.mkdir(parents=True, exist_ok=True)
    store = TaskStore(root)
    task = store.create(title, "Execute a contract test", baseline_paths=["."])
    task["status"] = status
    task.update(fields)
    store.save(task)
    return task["id"]


def emit(events: EventStore, task_id: str, event_type: str, payload: dict | None = None,
         offset: int = 0, **extra) -> None:
    events.emit(event_type, task_id=task_id, payload=payload or None, **extra)
    # EventStore stamps "at" with the real clock; rewrite the last line deterministically.
    lines = Path(events.path).read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[-1])
    record["at"] = iso(offset)
    lines[-1] = json.dumps(record, ensure_ascii=False)
    Path(events.path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def progress(root: Path, task_id: str, *, events: EventStore | None = None,
             usage=(), tools=(), now: float = 1766501200):
    store = TaskStore(root)
    task = store.load(task_id)
    journal = events or EventStore(TaskStore(root).directory)
    return collect_task_progress(
        task, journal.tail(200), usage_events=list(usage), tool_events=list(tools), now=now,
    )


# ---------------------------------------------------------------------------
# Attribution and task ids
# ---------------------------------------------------------------------------


def test_events_without_task_id_are_ignored(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    # An untagged and another task's event must not leak into this task.
    events.emit("task.completed", task_id="", payload={"note": "foreign"})
    events.emit("task.completed", task_id="foreign-task", payload={"note": "foreign"})
    task = TaskStore(root).load(task_id)
    progress = collect_task_progress(task, events.tail(200), now=1766501200)
    card = render_task_card(progress, section="card", now=1766501200)
    assert "foreign" not in card.lower()
    assert "Выполняется" in card or "выполняется" in card.lower()


def test_string_event_id_does_not_crash_repro_qa71_01():
    """REPRO: a journal event with a non-integer id crashes collect_task_progress.

    The journal is a JSONL file that tools/operators can append to; the collector
    does ``int(event["id"])`` while sorting.  Expected behaviour: sort defensively
    (numeric ids first, stable fallback) and render the task.  See
    docs/NIGHT_QA_MATRIX.md (defect QA-71-01).
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        task_id = make_task(root, status="executing", active_stage="execute")
        events = EventStore(TaskStore(root).directory)
        emit(events, task_id, "task.started", None, offset=1)
        with open(events.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "id": "not-an-int",
                "type": "task.stage_completed",
                "task_id": task_id,
                "at": iso(10),
                "payload": {"stage": "execute"},
            }, ensure_ascii=False) + "\n")
        task = TaskStore(root).load(task_id)
        progress = collect_task_progress(task, events.tail(200), now=1766501200)
        assert progress is not None
        card = render_task_card(progress, section="card", now=1766501200)
        assert "Dashboard contract" in card
        assert task_id in card


# ---------------------------------------------------------------------------
# Unknown / invalid metrics must stay explicit, not zero
# ---------------------------------------------------------------------------


def test_non_numeric_usage_tokens_are_not_rendered_as_zero(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    usage = [{
        "task_id": task_id, "status": "final", "role": "coder",
        "provider": "fake", "model": "model-x",
        "tokens": "many", "cached_tokens": None, "cost_usd": {},
        "at": iso(2),
    }]
    card = render_task_card(progress(root, task_id, events=events, usage=usage),
                          section="card", now=1766501200)
    lowered = card.lower()
    assert "0 токенов" not in lowered
    assert "many" not in lowered  # raw values must not leak into the card
    assert "нет данных" in lowered or "н/д" in lowered or "unknown" in lowered


def test_boolean_tokens_are_not_counted_as_one(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    usage = [{
        "task_id": task_id, "status": "final", "role": "coder",
        "provider": "fake", "model": "model-x",
        "tokens": True, "cached_tokens": False, "at": iso(2),
    }]
    card = render_task_card(progress(root, task_id, events=events, usage=usage),
                          section="card", now=1766501200)
    assert "0 токенов" not in card.lower()
    assert "1 токен" not in card.lower()


def test_out_of_order_usage_events_still_aggregate(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    base = {
        "task_id": task_id, "status": "final", "role": "coder",
        "provider": "fake", "model": "model-x",
    }
    usage = [
        {**base, "tokens": 5, "at": iso(20)},
        {**base, "tokens": 7, "at": iso(2)},  # older timestamp arrives later
        {**base, "tokens": 3, "at": iso(10)},
    ]
    progress_row = progress(root, task_id, events=events, usage=usage)
    tokens = sum(agent.tokens for agent in progress_row.agents)
    assert tokens == 15


def test_usage_without_route_is_not_a_fake_agent(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    usage = [{"task_id": task_id, "status": "final", "role": "coder",
              "tokens": 99, "at": iso(2)}]
    row = progress(root, task_id, events=events, usage=usage)
    # No provider/model means no identifiable route; do not invent one.
    assert all(agent.provider == "" and agent.model == "" for agent in row.agents)
    assert render_task_card(row, section="card", now=1766501200).strip() != ""


def test_tool_events_from_other_tasks_are_not_counted(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    other = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    tools = [
        {"task_id": task_id, "type": "tool.call", "tool": "repo_read_file", "ok": True, "at": iso(2)},
        {"task_id": other, "type": "tool.call", "tool": "repo_search", "ok": True, "at": iso(3)},
        {"task_id": "", "type": "tool.call", "tool": "repo_search", "ok": True, "at": iso(4)},
    ]
    row = progress(root, task_id, events=events, tools=tools)
    assert row.tool_counts is not None
    assert row.tool_counts.get("repo_read_file") == 1
    assert "repo_search" not in (row.tool_counts or {})


# ---------------------------------------------------------------------------
# Degenerate inputs
# ---------------------------------------------------------------------------


def test_render_overview_with_no_tasks_is_safe():
    assert isinstance(render_overview([], now=1766501200), str)


def test_minimal_task_does_not_crash(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing")
    task = TaskStore(root).load(task_id)
    row = collect_task_progress(task, [], now=1766501200)
    card = render_task_card(row, section="card", now=1766501200)
    assert card.strip()
    # Unknown progress must not be a fabricated 100%.
    assert row.percent is None or row.percent < 100


def test_invalid_timestamps_do_not_crash(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    emit(events, task_id, "task.started", None, offset=1)
    # EventStore stamps timestamps itself; append raw lines for hostile values.
    with open(events.path, "a", encoding="utf-8") as handle:
        for index, bad_at in enumerate((None, 12345, "not-a-date"), start=1):
            handle.write(json.dumps({
                "id": 900 + index,
                "type": "task.stage_completed",
                "task_id": task_id,
                "at": bad_at,
                "payload": {"stage": "execute"},
            }, ensure_ascii=False, default=str) + "\n")
    task = TaskStore(root).load(task_id)
    row = collect_task_progress(task, events.tail(200), now=1766501200)
    assert render_task_card(row, section="card", now=1766501200).strip()