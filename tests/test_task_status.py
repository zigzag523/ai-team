"""Tests for the canonical task-status dictionary (ticket #128, S1 of #114).

The module is additive: no persisted status string changes and no existing
reader is modified in this slice. These tests pin the vocabulary, the
classification partition, and the explicit transition table.
"""

from __future__ import annotations

import unittest
from unittest import mock

from ai_team import stats, supervision, task_status, telegram_controller
from ai_team.task_store import TASK_STATUSES


def _existing_status_union() -> set[str]:
    """Every status named by the existing repo classification/cancel sets."""
    statuses: set[str] = set()
    statuses |= set(stats.TERMINAL_STATUSES)
    statuses |= set(stats.PAUSED_STATUSES)
    statuses |= set(stats.ACTIVE_STATUSES)
    statuses |= set(supervision.TASK_QUEUE_STATUSES)
    statuses |= set(supervision.TASK_RUNNING_STATUSES)
    statuses |= set(supervision.TASK_PAUSED_STATUSES)
    statuses |= set(supervision.TASK_ATTENTION_STATUSES)
    statuses |= set(telegram_controller.TASK_FILTER_STATUSES["active"])
    statuses |= set(telegram_controller.TASK_FILTER_STATUSES["action"])
    statuses |= set(telegram_controller.TASK_FILTER_STATUSES["finished"])
    statuses |= set(telegram_controller.TASK_CANCELLABLE_STATUSES)
    return statuses


class CanonicalVocabularyTests(unittest.TestCase):
    def test_canonical_statuses_equal_the_persisted_vocabulary(self):
        # Expected value comes from task_store.TASK_STATUSES (the validator for
        # every persisted record), not from the module under test.
        self.assertEqual(task_status.CANONICAL_STATUSES, frozenset(TASK_STATUSES))
        self.assertEqual(len(task_status.CANONICAL_STATUSES), 17)

    def test_every_status_used_by_existing_sets_is_canonical(self):
        # No legacy status may be dropped: the union of the existing sets must
        # be exactly the canonical vocabulary (no orphan, no extra).
        self.assertEqual(_existing_status_union(), set(task_status.CANONICAL_STATUSES))

    def test_canonicalization_is_identity_for_every_canonical_status(self):
        for status in sorted(task_status.CANONICAL_STATUSES):
            with self.subTest(status=status):
                self.assertEqual(task_status.canonicalize(status), status)

    def test_canonicalize_rejects_non_string_values(self):
        for value in (None, 0, 1, True, False, [], {}, b"executed", 1.5):
            with self.subTest(value=value):
                with self.assertRaises(task_status.UnknownStatusError):
                    task_status.canonicalize(value)

    def test_canonicalize_rejects_unknown_statuses(self):
        for value in ("done", "complete", "blocked", "running", "pending", "queued", "success", ""):
            with self.subTest(value=value):
                with self.assertRaises(task_status.UnknownStatusError):
                    task_status.canonicalize(value)

    def test_legacy_alias_map_is_explicit_and_fail_closed(self):
        # No legacy task-status alias exists in persisted data (task_store has
        # always written exactly TASK_STATUSES; git history has no other
        # task-status literal). The map is the audited extension point.
        self.assertEqual(dict(task_status.LEGACY_ALIASES), {})
        for alias, target in task_status.LEGACY_ALIASES.items():
            self.assertNotIn(alias, task_status.CANONICAL_STATUSES)
            self.assertIn(target, task_status.CANONICAL_STATUSES)
        # Unmapped synonyms fail closed instead of being silently remapped.
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.canonicalize("done")

    def test_legacy_alias_branch_maps_and_validates_target(self):
        # Exercises the alias path with an audited-looking temporary mapping;
        # production data has no aliases, so this must not change defaults.
        with mock.patch.object(task_status, "LEGACY_ALIASES", {"done": "executed"}):
            self.assertEqual(task_status.canonicalize("done"), "executed")
        # An alias to an unknown target must fail closed, not return the alias.
        with mock.patch.object(task_status, "LEGACY_ALIASES", {"done": "not-a-status"}):
            with self.assertRaises(task_status.UnknownStatusError):
                task_status.canonicalize("done")

    def test_canonicalize_is_idempotent(self):
        for status in sorted(task_status.CANONICAL_STATUSES):
            with self.subTest(status=status):
                once = task_status.canonicalize(status)
                self.assertEqual(task_status.canonicalize(once), once)


class ClassificationTests(unittest.TestCase):
    def test_terminal_set_matches_stats_terminal_set(self):
        self.assertEqual(task_status.TERMINAL_STATUSES, frozenset(stats.TERMINAL_STATUSES))

    def test_paused_set_matches_supervision_and_stats(self):
        self.assertEqual(task_status.PAUSED_STATUSES, frozenset(supervision.TASK_PAUSED_STATUSES))
        self.assertEqual(task_status.PAUSED_STATUSES, frozenset(stats.PAUSED_STATUSES))

    def test_active_set_is_the_exact_complement_of_terminal_and_paused(self):
        expected = frozenset(TASK_STATUSES) - task_status.TERMINAL_STATUSES - task_status.PAUSED_STATUSES
        self.assertEqual(task_status.ACTIVE_STATUSES, expected)

    def test_classification_partition_is_complete_and_disjoint(self):
        classified = (
            task_status.ACTIVE_STATUSES
            | task_status.PAUSED_STATUSES
            | task_status.TERMINAL_STATUSES
        )
        self.assertEqual(classified, frozenset(TASK_STATUSES))
        self.assertEqual(len(classified), 17)
        self.assertFalse(task_status.ACTIVE_STATUSES & task_status.PAUSED_STATUSES)
        self.assertFalse(task_status.ACTIVE_STATUSES & task_status.TERMINAL_STATUSES)
        self.assertFalse(task_status.PAUSED_STATUSES & task_status.TERMINAL_STATUSES)

    def test_existing_running_and_queue_sets_are_active(self):
        self.assertTrue(set(supervision.TASK_RUNNING_STATUSES) <= task_status.ACTIVE_STATUSES)
        self.assertTrue(set(supervision.TASK_QUEUE_STATUSES) <= task_status.ACTIVE_STATUSES)
        self.assertTrue(set(stats.ACTIVE_STATUSES) <= task_status.ACTIVE_STATUSES)

    def test_existing_attention_set_is_terminal(self):
        self.assertTrue(set(supervision.TASK_ATTENTION_STATUSES) <= task_status.TERMINAL_STATUSES)

    def test_is_terminal_and_classification_helpers(self):
        for status in sorted(task_status.TERMINAL_STATUSES):
            with self.subTest(status=status):
                self.assertTrue(task_status.is_terminal(status))
        for status in sorted(task_status.ACTIVE_STATUSES | task_status.PAUSED_STATUSES):
            with self.subTest(status=status):
                self.assertFalse(task_status.is_terminal(status))
        for status in sorted(task_status.PAUSED_STATUSES):
            with self.subTest(status=status):
                self.assertTrue(task_status.is_paused(status))
                self.assertFalse(task_status.is_active(status))
        for status in sorted(task_status.ACTIVE_STATUSES):
            with self.subTest(status=status):
                self.assertTrue(task_status.is_active(status))
                self.assertFalse(task_status.is_paused(status))

    def test_classification_helpers_fail_closed_on_unknown_status(self):
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.is_terminal("done")
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.is_paused("done")
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.is_active("done")


class TransitionTests(unittest.TestCase):
    VALID_TRANSITIONS = (
        # Planning pipeline.
        ("created", "planning"),
        ("planning", "planned"),
        ("planning", "plan_failed"),
        # Execution and patch application.
        ("planned", "executing"),
        ("planned", "patch_ready"),
        ("patch_ready", "executed"),
        ("executing", "executed"),
        # Review pipeline.
        ("executed", "reviewing"),
        ("reviewing", "reviewed"),
        ("reviewing", "changes_required"),
        ("reviewing", "review_incomplete"),
        # Explicit retries / resumes from closed or paused states.
        ("changes_required", "planned"),
        ("review_incomplete", "reviewing"),
        ("execution_failed", "executing"),
        ("review_failed", "reviewing"),
        ("plan_failed", "planning"),
        ("interrupted", "executing"),
        ("quota_paused", "executing"),
        ("router_paused", "executing"),
        # Cancellation: asserted here for two representative states; the transition
        # table covers every non-cancelled status.
        ("created", "cancelled"),
        ("executing", "cancelled"),
    )

    def test_valid_transitions_follow_the_observed_pipeline(self):
        for previous, new in self.VALID_TRANSITIONS:
            with self.subTest(previous=previous, new=new):
                self.assertTrue(task_status.can_transition(previous, new))

    def test_invalid_transitions_are_rejected(self):
        invalid = (
            ("created", "executed"),
            ("created", "reviewed"),
            ("executing", "reviewed"),
            ("reviewing", "executing"),
            ("planned", "reviewed"),
            ("cancelled", "planning"),
            ("reviewed", "executing"),
            ("changes_required", "reviewed"),
        )
        for previous, new in invalid:
            with self.subTest(previous=previous, new=new):
                self.assertFalse(task_status.can_transition(previous, new))

    def test_unknown_status_fails_closed(self):
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.can_transition("created", "done")
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.can_transition("done", "planning")
        with self.assertRaises(task_status.UnknownStatusError):
            task_status.can_transition(None, "planning")

    def test_transition_is_deterministic(self):
        self.assertEqual(
            task_status.can_transition("planned", "executing"),
            task_status.can_transition("planned", "executing"),
        )

    def test_transition_table_covers_every_non_sink_status(self):
        self.assertEqual(set(task_status.SINK_STATUSES), {"reviewed", "cancelled"})
        for status in sorted(task_status.CANONICAL_STATUSES - task_status.SINK_STATUSES):
            with self.subTest(status=status):
                self.assertTrue(
                    task_status.allowed_transitions(status),
                    f"{status} must have at least one explicit transition",
                )
        for status in sorted(task_status.SINK_STATUSES):
            with self.subTest(status=status):
                self.assertEqual(task_status.allowed_transitions(status), frozenset())

    def test_no_self_transitions(self):
        for status in sorted(task_status.CANONICAL_STATUSES):
            with self.subTest(status=status):
                self.assertNotIn(status, task_status.allowed_transitions(status))

    def test_all_transition_targets_are_canonical(self):
        for status in sorted(task_status.CANONICAL_STATUSES - task_status.SINK_STATUSES):
            for target in task_status.allowed_transitions(status):
                with self.subTest(source=status, target=target):
                    self.assertIn(target, task_status.CANONICAL_STATUSES)

    def test_every_status_is_reachable_from_created(self):
        reachable = {"created"}
        frontier = ["created"]
        while frontier:
            current = frontier.pop()
            for target in task_status.allowed_transitions(current):
                if target not in reachable:
                    reachable.add(target)
                    frontier.append(target)
        self.assertEqual(reachable, set(task_status.CANONICAL_STATUSES))

    def test_terminal_statuses_may_have_explicit_resume_transitions(self):
        # is_terminal means "closed for the automated pipeline", not "no
        # outgoing": closed statuses still carry explicit retry/resume edges.
        for status in (
            "changes_required",
            "review_incomplete",
            "execution_failed",
            "review_failed",
            "plan_failed",
        ):
            with self.subTest(status=status):
                self.assertTrue(task_status.is_terminal(status))
                self.assertTrue(task_status.allowed_transitions(status))
        self.assertEqual(task_status.allowed_transitions("reviewed"), frozenset())

    def test_active_set_includes_statuses_missing_from_stats_active(self):
        # stats.ACTIVE_STATUSES omits planned/patch_ready/executed; the new
        # single dictionary must not drop them from normal progress.
        self.assertTrue({"planned", "patch_ready", "executed"} <= task_status.ACTIVE_STATUSES)


if __name__ == "__main__":
    unittest.main()