"""Enforce the six-status vocabulary and honest DEVICE VERIFIED=нет in status docs."""
from __future__ import annotations

from pathlib import Path

import pytest

TEAM_ROOT = Path(__file__).resolve().parents[1]
DOCS = TEAM_ROOT / "docs"

SIX_STATUSES = (
    "IMPLEMENTED",
    "UNIT TESTED",
    "CI VERIFIED",
    "INTEGRATION TESTED",
    "DEVICE VERIFIED",
    "PRODUCTION READY",
)

NINE_STATUS_DOCS = (
    "AUTONOMY_3_EXECUTION_STATUS.md",
    "AUTONOMOUS_DEVELOPMENT_STATUS.md",
    "ARENA_CONTINUATION_STATUS.md",
    "ACCEPTANCE_AUTONOMY2_VISION11.md",
    "ACCEPTANCE_QUALITY_ENGINE_21.md",
    "VISION_FREE_MODEL_TEST.md",
    "DEPLOYMENT_TERMUX_24_7.md",
    "GITHUB_INTEGRATION.md",
    "TELEGRAM_CONTROLLER.md",
)

FORBIDDEN_LABELS = (
    "Remaining work",
    "DEPLOYMENT READY",
    "DEPLOYED AND RUNNING",
    "CODE COMPLETE",
    "TESTS PASSED",
    "NOT TESTED",
)


@pytest.mark.parametrize("filename", NINE_STATUS_DOCS + ("TERMUX_18_SCENARIOS.md",))
def test_status_docs_use_only_six_strict_statuses_and_honest_device_mark(filename: str):
    text = (DOCS / filename).read_text(encoding="utf-8")
    for status in SIX_STATUSES:
        assert status in text, f"{filename} must reference status {status}"
    assert "DEVICE VERIFIED=нет" in text, f"{filename} must state DEVICE VERIFIED=нет"
    assert "DEVICE VERIFIED=да" not in text
    for forbidden in FORBIDDEN_LABELS:
        assert forbidden not in text, f"{filename} contains non-standard status label {forbidden!r}"


def test_no_forbidden_readiness_labels_in_any_markdown_doc_or_readme():
    targets = list(DOCS.glob("*.md")) + [TEAM_ROOT / "README.md"]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_LABELS:
            assert forbidden not in text, f"{path.name} contains {forbidden!r}"


def test_execution_status_has_no_remaining_work_none_claim():
    text = (DOCS / "AUTONOMY_3_EXECUTION_STATUS.md").read_text(encoding="utf-8")
    assert "Remaining" not in text
    assert "None — all spec" not in text
    assert "DEVICE VERIFIED=нет" in text
