"""Characterization tests for ai_team/execution_guard.

On main this module has no importers (static grep over all tracked files and a
dynamic import check: ``ai_team/__init__`` and a plain ``import ai_team`` do not
load it). It is retained, not deleted, while open PR #102 is under review: that
PR modifies and imports this file, so removing it here would make PR #102
unmergeable. These tests pin the public contract of the pure helpers so that
any later tightening (PR #102) or accidental removal is a deliberate, reviewed
change. Strict rejection cases for ``parse_bound_verdict`` are covered by PR
#102's own test file; only the canonical exact-match acceptance is pinned here.
"""
from __future__ import annotations

import pytest

from ai_team.execution_guard import (
    make_snapshot,
    parse_bound_verdict,
    plan_fingerprint,
    verify_snapshot,
    verdict_binding_line,
)

TASK = "0123456789"
DIGEST = "a" * 64


def test_make_snapshot_is_deterministic_and_normalizes_paths():
    first = make_snapshot(["b.txt", "a.txt"], {"b.txt": "h2", "a.txt": "h1"})
    second = make_snapshot(["a.txt", "b.txt"], {"b.txt": "h2", "a.txt": "h1"})
    assert first == second
    assert first["paths"] == ["a.txt", "b.txt"]
    assert first["id"] == first["digest"][:16]
    assert len(first["digest"]) == 64


def test_make_snapshot_folds_extra_into_digest_but_does_not_return_it():
    base = make_snapshot(["a.txt"], {"a.txt": "h1"})
    with_extra = make_snapshot(["a.txt"], {"a.txt": "h1"}, extra={"stage": "plan"})
    # Current contract: ``extra`` is part of the hashed payload but is not
    # echoed in the returned snapshot, so a caller cannot recover it.
    assert "extra" not in with_extra
    assert base["digest"] != with_extra["digest"]


def test_make_snapshot_defaults_missing_hashes_to_missing():
    assert make_snapshot(["ghost.txt"], {})["hashes"] == {"ghost.txt": "missing"}


def test_verify_snapshot_accepts_matching_state():
    snapshot = make_snapshot(["a.txt"], {"a.txt": "h1"})
    verify_snapshot(snapshot, ["a.txt"], {"a.txt": "h1"}, label="plan")


def test_verify_snapshot_rejects_missing_snapshot():
    with pytest.raises(RuntimeError, match="Нет сохранённого snapshot"):
        verify_snapshot(None, ["a.txt"], {"a.txt": "h1"}, label="plan")


def test_verify_snapshot_rejects_corrupted_shape():
    with pytest.raises(RuntimeError, match="повреждён"):
        verify_snapshot(
            {"digest": DIGEST, "paths": "a.txt", "hashes": {}},
            ["a.txt"],
            {"a.txt": "h1"},
            label="plan",
        )


def test_verify_snapshot_rejects_changed_paths_or_hashes():
    snapshot = make_snapshot(["a.txt"], {"a.txt": "h1"})
    with pytest.raises(RuntimeError, match="Git status изменился"):
        verify_snapshot(snapshot, ["b.txt"], {"b.txt": "h1"}, label="plan")
    with pytest.raises(RuntimeError, match="изменился после"):
        verify_snapshot(snapshot, ["a.txt"], {"a.txt": "h2"}, label="plan")


def test_plan_fingerprint_is_stable_and_sensitive():
    assert plan_fingerprint("plan-a") == plan_fingerprint("plan-a")
    assert plan_fingerprint("plan-a") != plan_fingerprint("plan-b")
    assert plan_fingerprint("plan-a") != plan_fingerprint("")


def test_verdict_binding_line_uses_full_snapshot_digest():
    assert verdict_binding_line(TASK, DIGEST) == (
        f"VERDICT: <APPROVE|CHANGES_REQUIRED|INCOMPLETE> task={TASK} snapshot={DIGEST}"
    )


def test_parse_bound_verdict_accepts_canonical_exact_binding():
    report = f"REVIEW\n\nVERDICT: APPROVE task={TASK} snapshot={DIGEST}\n"
    assert parse_bound_verdict(report, task_id=TASK, snapshot_digest=DIGEST) == "APPROVE"
    wrong_task_report = report.replace(TASK, "ffffffffffff")
    assert parse_bound_verdict(
        wrong_task_report, task_id=TASK, snapshot_digest=DIGEST
    ) is None
    wrong_digest_report = report.replace(DIGEST, "b" * 64)
    assert parse_bound_verdict(
        wrong_digest_report, task_id=TASK, snapshot_digest=DIGEST
    ) is None