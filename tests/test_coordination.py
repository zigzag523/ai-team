from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone

from coordination.validate import validate_state


NOW = datetime(2026, 12, 21, 16, 30, tzinfo=timezone.utc)
SHA = "a" * 40


def valid_state():
    return {
        "schema_version": 1,
        "repo": "zigzag523/ai-team",
        "updated_at": "2026-12-21T16:30:48Z",
        "main": {
            "ref": "main",
            "sha": SHA,
            "url": f"https://github.com/zigzag523/ai-team/commit/{SHA}",
        },
        "coordination_hub": {
            "issue": 45,
            "url": "https://github.com/zigzag523/ai-team/issues/45",
        },
        "participants": ["GPT-1", "GPT-2"],
        "tasks": [{
            "id": "TEST-001",
            "title": "Test task",
            "priority": "P1",
            "assignee": "GPT-1",
            "status": "ready",
            "expected_result": "A testable result.",
            "allowed_scope": ["tests/test_example.py"],
            "forbidden_scope": [],
            "dependencies": [],
            "prs": [],
            "branch": None,
            "commit": None,
            "updated_at": "2026-12-21T16:30:48Z",
            "lock": None,
        }],
        "pull_requests": [],
        "ownership": [{
            "resource": "tests/test_example.py",
            "owner": "GPT-1",
            "exclusive": True,
        }],
        "decisions": [{
            "id": "D-TEST-001",
            "date": "2026-12-21",
            "class": "test",
            "decision": "Keep the test deterministic.",
            "reason": "Avoid flaky validation.",
            "consequences": "No network access in this test.",
            "applies_to": ["GPT-1"],
            "source": "unit test",
        }],
        "status_rules": {"stale_after_days": 3},
    }


class CoordinationValidationTests(unittest.TestCase):
    def assert_invalid(self, state, expected):
        errors, _warnings = validate_state(state, now=NOW)
        self.assertTrue(any(expected in error for error in errors), errors)

    def test_valid_state_passes(self):
        errors, warnings = validate_state(valid_state(), now=NOW)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_missing_task_id_is_rejected(self):
        state = valid_state()
        state["tasks"][0]["id"] = ""
        self.assert_invalid(state, "missing ID")

    def test_unknown_status_is_rejected(self):
        state = valid_state()
        state["tasks"][0]["status"] = "working"
        self.assert_invalid(state, "unknown status")

    def test_task_without_assignee_is_rejected(self):
        state = valid_state()
        state["tasks"][0]["assignee"] = ""
        self.assert_invalid(state, "no assignee")

    def test_task_allowed_scope_must_match_assignee_ownership(self):
        state = valid_state()
        state["tasks"][0]["status"] = "ready"
        state["ownership"][0]["owner"] = "GPT-2"
        self.assert_invalid(
            state,
            "allowed scope tests/test_example.py belongs to GPT-2",
        )

    def test_duplicate_exclusive_ownership_is_rejected(self):
        state = valid_state()
        state["ownership"].append({
            "resource": "tests/test_example.py",
            "owner": "GPT-2",
            "exclusive": True,
        })
        self.assert_invalid(state, "exclusive ownership collision")

    def test_in_progress_requires_confirmed_matching_lock(self):
        state = valid_state()
        state["tasks"][0]["status"] = "in_progress"
        state["tasks"][0]["lock"] = {
            "owner": "GPT-2",
            "confirmed_by": "GPT-1",
            "issue_url": "https://github.com/zigzag523/ai-team/issues/45",
            "expires_at": "2026-12-22T16:30:00Z",
        }
        self.assert_invalid(state, "lock owner must match assignee")

    def test_pr_without_linked_task_is_rejected(self):
        state = valid_state()
        state["pull_requests"].append({
            "number": 99,
            "title": "Unlinked PR",
            "state": "open",
            "merged": False,
            "base": "main",
            "base_sha": SHA,
            "head": "feature/example",
            "head_sha": SHA,
            "changed_files": ["tests/test_example.py"],
            "task_id": "UNKNOWN",
            "url": "https://github.com/zigzag523/ai-team/pull/99",
        })
        self.assert_invalid(state, "no linked task record")

    def test_invalid_pr_url_is_rejected(self):
        state = valid_state()
        state["tasks"][0]["prs"] = [99]
        state["pull_requests"].append({
            "number": 99,
            "title": "Bad URL",
            "state": "open",
            "merged": False,
            "base": "main",
            "base_sha": SHA,
            "head": "feature/example",
            "head_sha": SHA,
            "changed_files": ["tests/test_example.py"],
            "task_id": "TEST-001",
            "url": "https://example.com/pull/99",
        })
        self.assert_invalid(state, "URL does not match")

    def test_pr_changed_files_must_match_declared_ownership(self):
        state = valid_state()
        state["tasks"][0]["prs"] = [99]
        state["pull_requests"].append({
            "number": 99,
            "title": "Ownership mismatch",
            "state": "open",
            "merged": False,
            "base": "main",
            "base_sha": SHA,
            "head": "feature/example",
            "head_sha": SHA,
            "changed_files": ["tests/test_example.py"],
            "task_id": "TEST-001",
            "url": "https://github.com/zigzag523/ai-team/pull/99",
            "ownership_checked": True,
            "file_owners": {"tests/test_example.py": "GPT-2"},
        })
        self.assert_invalid(state, "file owner mismatch")

    def test_pr_must_be_referenced_by_its_task(self):
        state = valid_state()
        state["pull_requests"].append({
            "number": 99,
            "title": "Unreferenced PR",
            "state": "open",
            "merged": False,
            "base": "main",
            "base_sha": SHA,
            "head": "feature/example",
            "head_sha": SHA,
            "changed_files": ["tests/test_example.py"],
            "task_id": "TEST-001",
            "url": "https://github.com/zigzag523/ai-team/pull/99",
        })
        self.assert_invalid(state, "PR #99")

    def test_expired_lock_is_reported_as_warning(self):
        state = valid_state()
        state["tasks"][0]["status"] = "in_progress"
        state["tasks"][0]["lock"] = {
            "owner": "GPT-1",
            "confirmed_by": "GPT-1",
            "issue_url": "https://github.com/zigzag523/ai-team/issues/45",
            "expires_at": "2026-12-21T16:00:00Z",
        }
        errors, warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])
        self.assertTrue(any("lock has expired" in item for item in warnings), warnings)


if __name__ == "__main__":
    unittest.main()
