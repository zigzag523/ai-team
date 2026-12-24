from __future__ import annotations

from ai_team.execution_guard import parse_bound_verdict

TASK = "0123456789"
DIGEST = "a" * 64


def _verdict(label: str, *, task: str = TASK, snapshot: str = DIGEST) -> str:
    return f"VERDICT: {label} task={task} snapshot={snapshot}"


def test_single_bound_verdict_is_accepted() -> None:
    assert parse_bound_verdict(_verdict("APPROVE"), task_id=TASK, snapshot_digest=DIGEST) == "APPROVE"
    assert (
        parse_bound_verdict(
            _verdict("CHANGES_REQUIRED"), task_id=TASK, snapshot_digest=DIGEST
        )
        == "CHANGES_REQUIRED"
    )


def test_contradictory_verdicts_are_rejected() -> None:
    """A later APPROVE must not override an earlier CHANGES_REQUIRED."""
    report = (
        _verdict("CHANGES_REQUIRED") + "\n"
        + _verdict("APPROVE")
    )
    assert parse_bound_verdict(report, task_id=TASK, snapshot_digest=DIGEST) is None


def test_duplicate_identical_verdicts_are_rejected() -> None:
    report = _verdict("APPROVE") + "\n" + _verdict("APPROVE")
    assert parse_bound_verdict(report, task_id=TASK, snapshot_digest=DIGEST) is None


def test_snapshot_prefix_is_not_accepted() -> None:
    """Binding must be the full digest, not an arbitrary 8/16-char prefix."""
    for bound in (DIGEST[:8], DIGEST[:16]):
        report = _verdict("APPROVE", snapshot=bound)
        assert parse_bound_verdict(report, task_id=TASK, snapshot_digest=DIGEST) is None


def test_wrong_task_or_snapshot_is_rejected() -> None:
    assert parse_bound_verdict(_verdict("APPROVE", task="ffffffffffff"), task_id=TASK, snapshot_digest=DIGEST) is None
    assert parse_bound_verdict(_verdict("APPROVE", snapshot="b" * 64), task_id=TASK, snapshot_digest=DIGEST) is None


def test_prose_mention_without_binding_line_is_rejected() -> None:
    report = "This review is an APPROVE in spirit.\n"
    assert parse_bound_verdict(report, task_id=TASK, snapshot_digest=DIGEST) is None