"""Regression: `retry` must accept tasks whose review closed them.

`retry_stage_for_status` used to map only plan_failed / execution_failed /
review_failed, so a task closed as `review_incomplete` (no verdict) or
`changes_required` (repair cycles exhausted) could not be resumed at all:
the CLI exited 2 with "Повтор доступен только для plan_failed,
execution_failed или review_failed" even though both statuses are explicitly
resumable in ai_team/task_status.py (review_incomplete -> reviewing,
changes_required -> planned).

These statuses now map to the stage that must run:
  review_incomplete -> review  (work is executed, re-review the same snapshot)
  changes_required  -> execute (continue the implementation with the review
                                 feedback, then re-review)
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
_spec = importlib.util.spec_from_file_location("ai_team_orchestrator_retry_closed", MODULE)
team = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(team)


@pytest.mark.parametrize(
    ("status", "stage"),
    [
        ("plan_failed", "plan"),
        ("execution_failed", "execute"),
        ("review_failed", "review"),
        ("review_incomplete", "review"),
        ("changes_required", "execute"),
    ],
)
def test_retry_maps_closed_review_statuses_to_a_stage(status, stage):
    assert team.retry_stage_for_status(status) == stage


@pytest.mark.parametrize("status", ["reviewed", "cancelled", "interrupted", "quota_paused"])
def test_retry_still_refuses_statuses_without_a_resumable_stage(status):
    # Guard against over-permissiveness: terminal sinks and paused states that
    # need their own command (resume/watch) must stay rejected.
    assert team.retry_stage_for_status(status) is None