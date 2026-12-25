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
        "participants": [
            "bug-hunter",
            "execution-planner",
            "chief-planner",
            "router-planner",
            "evolution-planner",
            "executor-1",
            "executor-2",
            "security-planner",
            "merge-gate",
            "planner-qa",
        ],
        "tasks": [{
            "id": "TEST-001",
            "title": "Test task",
            "priority": "P1",
            "assignee": "chief-planner",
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
        "open_pr_inventory": [],
        "ownership": [{
            "resource": "tests/test_example.py",
            "owner": "chief-planner",
            "exclusive": True,
        }],
        "decisions": [{
            "id": "D-TEST-001",
            "date": "2026-12-21",
            "class": "test",
            "decision": "Keep the test deterministic.",
            "reason": "Avoid flaky validation.",
            "consequences": "No network access in this test.",
            "applies_to": ["chief-planner"],
            "source": "unit test",
        }],
        "status_rules": {"stale_after_days": 3},
    }



def add_pr(state, number, path, owner, exceptions=None):
    task = state["tasks"][0]
    task["prs"].append(number)
    state["pull_requests"].append({
        "number": number,
        "title": "Scope regression",
        "state": "open",
        "merged": False,
        "base": "main",
        "base_sha": SHA,
        "head": "feature/scope-test",
        "head_sha": SHA,
        "changed_files": [path],
        "task_id": task["id"],
        "url": f"https://github.com/zigzag523/ai-team/pull/{number}",
        "ownership_checked": True,
        "head_sha_checked_at": "2026-12-23T16:45:00Z",
        "head_sha_semantics": "live_head",
        "file_owners": {path: owner},
        "ownership_exceptions": exceptions or [],
    })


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
        state["ownership"][0]["owner"] = "merge-gate"
        self.assert_invalid(
            state,
            "allowed scope tests/test_example.py belongs to merge-gate",
        )

    def test_duplicate_exclusive_ownership_is_rejected(self):
        state = valid_state()
        state["ownership"].append({
            "resource": "tests/test_example.py",
            "owner": "merge-gate",
            "exclusive": True,
        })
        self.assert_invalid(state, "exclusive ownership collision")

    def test_in_progress_requires_confirmed_matching_lock(self):
        state = valid_state()
        state["tasks"][0]["status"] = "in_progress"
        state["tasks"][0]["lock"] = {
            "owner": "merge-gate",
            "confirmed_by": "chief-planner",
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
            "file_owners": {"tests/test_example.py": "merge-gate"},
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

    def test_expired_lock_is_rejected_as_error(self):
        state = valid_state()
        state["tasks"][0]["status"] = "in_progress"
        state["tasks"][0]["lock"] = {
            "owner": "chief-planner",
            "confirmed_by": "chief-planner",
            "issue_url": "https://github.com/zigzag523/ai-team/issues/45",
            "expires_at": "2026-12-21T16:00:00Z",
        }
        errors, warnings = validate_state(state, now=NOW)
        self.assertTrue(any("lock has expired" in item for item in errors), errors)
        self.assertNotIn("lock has expired", warnings)

    def test_unexpired_lock_is_accepted(self):
        state = valid_state()
        state["tasks"][0]["status"] = "in_progress"
        state["tasks"][0]["lock"] = {
            "owner": "chief-planner",
            "confirmed_by": "chief-planner",
            "issue_url": "https://github.com/zigzag523/ai-team/issues/45",
            "expires_at": "2026-12-21T17:30:00Z",
        }
        errors, warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])


    def test_pr_scope_accepts_exact_allowed_file(self):
        state = valid_state()
        add_pr(state, 99, "tests/test_example.py", "chief-planner")
        errors, _warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])

    def test_pr_scope_accepts_file_inside_double_star_pattern(self):
        state = valid_state()
        state["tasks"][0]["allowed_scope"] = ["tests/**"]
        state["ownership"][0]["resource"] = "tests/**"
        add_pr(state, 99, "tests/unit/test_example.py", "chief-planner")
        errors, _warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])

    def test_pr_scope_rejects_other_file_even_when_same_executor_owns_it(self):
        state = valid_state()
        state["ownership"].append({
            "resource": "docs/owned-by-routine.md",
            "owner": "chief-planner",
            "exclusive": True,
        })
        add_pr(state, 99, "docs/owned-by-routine.md", "chief-planner")
        self.assert_invalid(state, "outside task TEST-001 allowed_scope")

    def test_pr_scope_rejects_forbidden_file(self):
        state = valid_state()
        state["tasks"][0]["forbidden_scope"] = ["tests/private/**"]
        state["ownership"].append({
            "resource": "tests/private/test_example.py",
            "owner": "chief-planner",
            "exclusive": True,
        })
        add_pr(state, 99, "tests/private/test_example.py", "chief-planner")
        self.assert_invalid(state, "matches task TEST-001 forbidden_scope")

    def test_open_pr_missing_registry_record_is_rejected(self):
        state = valid_state()
        state["open_pr_inventory"] = [999]
        self.assert_invalid(state, "missing registry records")

    def test_open_pr_unowned_file_is_rejected(self):
        state = valid_state()
        state["open_pr_inventory"] = [777]
        task = state["tasks"][0]
        task["prs"].append(777)
        state["pull_requests"].append({
            "number": 777,
            "title": "Unowned fixture",
            "state": "open",
            "merged": False,
            "base": "main",
            "base_sha": SHA,
            "head": "feature/unowned-fixture",
            "head_sha": SHA,
            "head_sha_checked_at": "2026-12-23T16:45:00Z",
            "head_sha_semantics": "live_head",
            "changed_files": ["tests/test_example.py", "tests/unowned.py"],
            "file_owners": {"tests/test_example.py": "chief-planner", "tests/unowned.py": "chief-planner"},
            "ownership_exceptions": [],
            "ownership_checked": True,
            "task_id": task["id"],
            "url": "https://github.com/zigzag523/ai-team/pull/777",
        })
        self.assert_invalid(state, "has no unique exclusive owner")

    def test_self_claim_lock_is_accepted_with_warning(self):
        state = valid_state()
        task = state["tasks"][0]
        task["status"] = "in_progress"
        task["lock"] = {
            "owner": "chief-planner",
            "confirmed_by": "OWNER_DIRECTIVE",
            "self_claim": True,
            "source_comment": "8051484658",
            "issue_url": "https://github.com/zigzag523/ai-team/issues/45",
            "expires_at": "2026-12-31T00:00:00Z",
            "scope": "coordination/**",
        }
        errors, warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])
        self.assertTrue(any("self-claim" in warning for warning in warnings), warnings)

    def test_untracked_open_pr_errors_only_in_strict_mode(self):
        state = valid_state()
        state["open_pr_inventory"] = [777]
        add_pr(state, 778, "tests/test_example.py", "chief-planner")
        errors, _warnings = validate_state(state, now=NOW)
        self.assertFalse(any("not listed in open_pr_inventory" in error for error in errors))
        state["status_rules"]["strict_pr_scope"] = True
        errors, _warnings = validate_state(state, now=NOW)
        self.assert_invalid(state, "not listed in open_pr_inventory")

    def test_documented_legacy_and_frozen_scope_exceptions_remain_valid(self):
        legacy = valid_state()
        legacy_task = legacy["tasks"][0]
        legacy_task["id"] = "PROVIDER-25-PORT"
        legacy_task["status"] = "blocked"
        legacy_task["allowed_scope"] = ["tests/test_example.py"]
        legacy_task["forbidden_scope"] = ["legacy/**"]
        legacy["ownership"].append({
            "resource": "ai_team/provider_platform.py",
            "owner": "chief-planner",
            "exclusive": True,
        })
        add_pr(legacy, 25, "ai_team/provider_platform.py", "chief-planner", [{
            "path": "ai_team/provider_platform.py",
            "status": "legacy_pr_pending_port",
            "reason": "PR #25's actual Provider Platform source path is preserved as a frozen legacy diff pending read-only triage.",
        }])
        errors, _warnings = validate_state(legacy, now=NOW)
        self.assertEqual(errors, [])

        legacy26 = valid_state()
        legacy26_task = legacy26["tasks"][0]
        legacy26_task["id"] = "ROUTER-26-PORT"
        legacy26_task["status"] = "blocked"
        legacy26_task["allowed_scope"] = ["tests/test_example.py"]
        legacy26["ownership"].append({
            "resource": "ai_team/router_cooldowns.py",
            "owner": "router-planner",
            "exclusive": True,
        })
        add_pr(legacy26, 26, "ai_team/router_cooldowns.py", "router-planner", [{
            "path": "ai_team/router_cooldowns.py",
            "status": "legacy_pr_pending_port",
            "reason": "PR #26 remains a blocked, read-only legacy proposal.",
        }])
        errors, _warnings = validate_state(legacy26, now=NOW)
        self.assertEqual(errors, [])

        bad_legacy = valid_state()
        bad_task = bad_legacy["tasks"][0]
        bad_task["id"] = "PROVIDER-25-PORT"
        bad_task["status"] = "blocked"
        bad_task["allowed_scope"] = ["tests/test_example.py"]
        bad_legacy["ownership"].append({
            "resource": "legacy/unauthorized.py",
            "owner": "chief-planner",
            "exclusive": True,
        })
        add_pr(bad_legacy, 25, "legacy/unauthorized.py", "chief-planner", [{
            "path": "legacy/unauthorized.py",
            "status": "legacy_pr_pending_port",
            "reason": "This path is deliberately not on the legacy exception allow-list.",
        }])
        bad_errors, _warnings = validate_state(bad_legacy, now=NOW)
        self.assertTrue(
            any("invalid or out-of-date ownership exception" in error for error in bad_errors),
            bad_errors,
        )

        frozen = valid_state()
        frozen_task = frozen["tasks"][0]
        frozen_task["id"] = "SKILLS-043"
        frozen_task["assignee"] = "executor-2"
        frozen_task["status"] = "review"
        frozen["ownership"][0]["owner"] = "executor-2"
        frozen_task["forbidden_scope"] = [".codex/tools/ai_team_orchestrator.py"]
        frozen["ownership"].append({
            "resource": ".codex/tools/ai_team_orchestrator.py",
            "owner": "executor-2",
            "exclusive": True,
        })
        add_pr(frozen, 43, ".codex/tools/ai_team_orchestrator.py", "executor-2", [{
            "path": ".codex/tools/ai_team_orchestrator.py",
            "status": "frozen_pending_handoff",
            "reason": "The existing PR #43 hunk remains frozen.",
        }])
        errors, _warnings = validate_state(frozen, now=NOW)
        self.assertEqual(errors, [])

        historical = valid_state()
        historical_task = historical["tasks"][0]
        historical_task["id"] = "RECOVERY-042"
        historical_task["status"] = "review"
        historical_task["forbidden_scope"] = [".codex/tools/ai_team_orchestrator.py"]
        historical["ownership"].append({
            "resource": ".codex/tools/ai_team_orchestrator.py",
            "owner": "executor-2",
            "exclusive": True,
        })
        add_pr(historical, 42, ".codex/tools/ai_team_orchestrator.py", "executor-2", [{
            "path": ".codex/tools/ai_team_orchestrator.py",
            "status": "historical_handoff_review",
            "reason": "PR #42 contains an already-submitted historical diff.",
        }])
        errors, _warnings = validate_state(historical, now=NOW)
        self.assertEqual(errors, [])


    def test_handoff_exception_requires_handoff_status_named_defaulter_and_task_binding(self):
        def build(
            *,
            status: str = "review",
            deferred_by: str | None = "chief-planner",
            with_task_id: bool = True,
            forbidden: bool = False,
        ):
            state = valid_state()
            state["participants"] = ["chief-planner", "bug-hunter", "executor-2"]
            task = state["tasks"][0]
            task["id"] = "NIGHT-TELEGRAM-PROGRESS-001"
            task["assignee"] = "executor-2"
            task["status"] = status
            task["allowed_scope"] = ["ai_team/progress_dashboard.py"]
            task["forbidden_scope"] = (
                ["ai_team/telegram_controller.py"] if forbidden else []
            )
            state["ownership"].append({
                "resource": "ai_team/progress_dashboard.py",
                "owner": "executor-2",
                "exclusive": True,
            })
            state["ownership"].append({
                "resource": "ai_team/telegram_controller.py",
                "owner": "bug-hunter",
                "exclusive": True,
            })
            exception = {
                "path": "ai_team/telegram_controller.py",
                "status": "handoff_pending_transfer",
                "reason": "Controller remains bug-hunter-owned; executor-2 must not edit it.",
            }
            if with_task_id:
                exception["task_id"] = task["id"]
            if deferred_by is not None:
                exception["deferred_by"] = deferred_by
            add_pr(state, 71, "ai_team/telegram_controller.py", "bug-hunter", [exception])
            return state

        # A real handoff in review, bound to the task, with a named participant
        # as defaulter: allowed_scope is waived, forbidden_scope stays enforced.
        errors, warnings = validate_state(build(), now=NOW)
        self.assertEqual(errors, [])
        self.assertTrue(
            any("handoff_pending_transfer" in warning for warning in warnings),
            warnings,
        )

        # Not in a handoff status: the exception is out-of-date and must not
        # waive the scope (previously status "ready" was accepted).
        errors, _warnings = validate_state(build(status="ready"), now=NOW)
        self.assertTrue(
            any("invalid or out-of-date ownership exception" in error for error in errors),
            errors,
        )

        # Unknown defaulter, missing defaulter or missing task binding: invalid.
        for kwargs in (
            {"deferred_by": "unregistered-routine"},
            {"deferred_by": None},
            {"with_task_id": False},
        ):
            errors, _warnings = validate_state(build(**kwargs), now=NOW)
            self.assertTrue(
                any("invalid or out-of-date ownership exception" in error for error in errors),
                (kwargs, errors),
            )

        # forbidden_scope is never waived by a handoff exception, even when
        # allowed_scope is waived (the previous bypass).
        errors, _warnings = validate_state(build(forbidden=True), now=NOW)
        self.assertTrue(
            any("forbidden_scope" in error for error in errors),
            errors,
        )

    def test_duplicate_allowed_scope_entries_rejected(self):
        state = valid_state()
        state["tasks"][0]["allowed_scope"] = ["tests/test_example.py", "tests/test_example.py"]
        self.assert_invalid(state, "allowed_scope contains duplicate paths")

    def test_empty_allowed_scope_entry_rejected(self):
        state = valid_state()
        state["tasks"][0]["allowed_scope"] = [""]
        self.assert_invalid(state, "allowed_scope contains an empty or non-string path")

    def test_non_string_scope_entry_rejected(self):
        state = valid_state()
        state["tasks"][0]["allowed_scope"] = [["tests/**"]]
        self.assert_invalid(state, "allowed_scope contains an empty or non-string path")

    def test_allowed_forbidden_overlap_rejected(self):
        state = valid_state()
        state["tasks"][0]["allowed_scope"] = ["tests/**"]
        state["tasks"][0]["forbidden_scope"] = ["tests/private/**"]
        self.assert_invalid(state, "overlaps forbidden_scope")

    def test_merged_pr_skips_active_scope_exception(self):
        state = valid_state()
        task = state["tasks"][0]
        task["id"] = "RECOVERY-042"
        task["assignee"] = "executor-1"
        task["status"] = "done"
        task["allowed_scope"] = ["coordination/**"]
        task["forbidden_scope"] = [".codex/tools/ai_team_orchestrator.py"]
        task["prs"] = [42]
        state["ownership"].append({
            "resource": ".codex/tools/ai_team_orchestrator.py",
            "owner": "executor-2",
            "exclusive": True,
        })
        state["pull_requests"].append({
            "number": 42,
            "title": "Historical merged recovery PR",
            "state": "merged",
            "merged": True,
            "base": "main",
            "base_sha": SHA,
            "head": "arena/e92cdc42-ai-team",
            "head_sha": SHA,
            "changed_files": [".codex/tools/ai_team_orchestrator.py"],
            "task_id": "RECOVERY-042",
            "url": "https://github.com/zigzag523/ai-team/pull/42",
            "ownership_checked": True,
            "head_sha_checked_at": "2026-12-23T16:45:00Z",
            "head_sha_semantics": "last_verified_snapshot",
            "file_owners": {".codex/tools/ai_team_orchestrator.py": "executor-2"},
            "ownership_exceptions": [{
                "path": ".codex/tools/ai_team_orchestrator.py",
                "status": "historical_handoff_review",
                "reason": "Historical merged diff retained for review.",
            }],
        })
        errors, _warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])

    def test_open_pr_missing_head_metadata_rejected(self):
        state = valid_state()
        add_pr(state, 99, "tests/test_example.py", "chief-planner")
        pr = state["pull_requests"][0]
        pr.pop("head_sha_checked_at")
        pr.pop("head_sha_semantics")
        self.assert_invalid(state, "head_sha_checked_at")
        self.assert_invalid(state, "head_sha_semantics")

    def test_pr46_invalid_head_semantics_rejected(self):
        state = valid_state()
        add_pr(state, 46, "tests/test_example.py", "chief-planner")
        state["pull_requests"][0]["head_sha_semantics"] = "bogus"
        self.assert_invalid(state, "head_sha must be explicitly marked")

    def test_overlapping_exclusive_ownership_patterns_rejected(self):
        state = valid_state()
        state["ownership"].append({"resource": "tests/**", "owner": "merge-gate", "exclusive": True})
        state["ownership"].append({"resource": "tests/private/**", "owner": "chief-planner", "exclusive": True})
        self.assert_invalid(state, "exclusive ownership collision")

    def test_empty_allowed_scope_list_rejected(self):
        state = valid_state()
        state["tasks"][0]["allowed_scope"] = []
        self.assert_invalid(state, "allowed_scope must be a non-empty list")

    def test_non_string_dependency_rejected(self):
        state = valid_state()
        state["tasks"][0]["dependencies"] = [123]
        self.assert_invalid(state, "dependencies contains an empty or non-string task ID")

    def test_unknown_pr_file_owner_rejected(self):
        state = valid_state()
        add_pr(state, 99, "tests/test_example.py", "chief-planner")
        state["pull_requests"][0]["file_owners"]["tests/test_example.py"] = "unknown-routine"
        self.assert_invalid(state, "not a known participant")

    def test_merged_pr_without_file_owners_is_allowed_when_not_checked(self):
        state = valid_state()
        task = state["tasks"][0]
        task["id"] = "HISTORY-037"
        task["status"] = "done"
        task["prs"] = [37]
        state["pull_requests"].append({
            "number": 37,
            "title": "Historical merged integration",
            "state": "merged",
            "merged": True,
            "base": "main",
            "base_sha": SHA,
            "head": "integration/termux-validation",
            "head_sha": SHA,
            "changed_files": ["ai_team/dispatcher.py"],
            "task_id": "HISTORY-037",
            "url": "https://github.com/zigzag523/ai-team/pull/37",
            "ownership_checked": False,
        })
        errors, _warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()


    def test_current_routine_roster_is_registered(self):
        state = valid_state()
        self.assertEqual(
            set(state["participants"]),
            {
                "bug-hunter", "execution-planner", "chief-planner",
                "router-planner", "evolution-planner", "executor-1",
                "executor-2", "security-planner", "merge-gate", "planner-qa",
            },
        )
        errors, _warnings = validate_state(state, now=NOW)
        self.assertEqual(errors, [])


    def test_claim_confirmation_must_be_chief_planner(self):
        state = valid_state()
        task = state["tasks"][0]
        task["status"] = "in_progress"
        task["lock"] = {
            "owner": "chief-planner",
            "confirmed_by": "merge-gate",
            "issue_url": "https://github.com/zigzag523/ai-team/issues/45",
            "expires_at": "2026-12-22T16:30:00Z",
        }
        self.assert_invalid(state, "lock must be confirmed by chief-planner")
