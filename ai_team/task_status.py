"""Canonical task statuses and pure transition helpers (ticket #128, S1 of #114).

This module is the single vocabulary for task statuses. It is data-only and
pure: no I/O, no CLI, no Telegram, and it does not modify any persisted record.
Status strings are not changed; existing readers keep working unchanged.

The canonical set is exactly the vocabulary ``ai_team/task_store.py`` validates
on every read and write (``TASK_STATUSES``); the pinned test in
``tests/test_task_status.py`` asserts that equality so a future status added to
one side cannot drift silently. ``TERMINAL_STATUSES`` and ``PAUSED_STATUSES``
are the existing ``ai_team/stats.py`` / ``ai_team/supervision.py`` sets (pinned
by tests); ``ACTIVE_STATUSES`` is the exact complement and intentionally also
includes ``planned``, ``patch_ready`` and ``executed``, which
``stats.ACTIVE_STATUSES`` omits. No status string changes and no existing
reader is modified in this slice.

S2 (#129, Task Recovery) may adopt these helpers in ``task_recovery.py`` without
any data migration.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Final, Mapping

#: Canonical task statuses, exactly the values TaskStore accepts and persists.
CANONICAL_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "created",
        "planning",
        "planned",
        "executing",
        "executed",
        "reviewing",
        "reviewed",
        "changes_required",
        "review_incomplete",
        "execution_failed",
        "review_failed",
        "plan_failed",
        "quota_paused",
        "router_paused",
        "interrupted",
        "patch_ready",
        "cancelled",
    }
)

#: Statuses closed for the automated pipeline (same set as stats.TERMINAL_STATUSES).
#: ``changes_required``/``review_incomplete`` are closed for automation but are
#: explicitly resumable through the transitions below.
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "reviewed",
        "changes_required",
        "review_incomplete",
        "execution_failed",
        "review_failed",
        "plan_failed",
        "cancelled",
    }
)

#: Statuses waiting on quota/router capacity or an interrupted process.
PAUSED_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "interrupted",
        "quota_paused",
        "router_paused",
    }
)

#: Statuses in normal progress: the exact complement of terminal and paused.
ACTIVE_STATUSES: Final[frozenset[str]] = (
    CANONICAL_STATUSES - TERMINAL_STATUSES - PAUSED_STATUSES
)

#: Statuses with no outgoing transitions. ``is_terminal`` is not the same
#: predicate: terminal statuses may still carry explicit retry/resume edges.
#: Every non-sink canonical status must have at least one transition; the test
#: enforces this invariant.
SINK_STATUSES: Final[frozenset[str]] = frozenset({"reviewed", "cancelled"})

#: Audited legacy spelling -> canonical status.
#:
#: Empty today: persisted task data contains only canonical values (TaskStore has
#: always validated exactly CANONICAL_STATUSES, and git history contains no
#: other task-status literal). Extend only with a reviewed mapping;
#: ``canonicalize`` fails closed on anything unmapped so no value is silently
#: reinterpreted.
LEGACY_ALIASES: Final[Mapping[str, str]] = MappingProxyType({})

#: Explicit, reviewed transitions. A transition not listed here is invalid.
_TRANSITIONS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "created": frozenset({"planning", "cancelled"}),
        "planning": frozenset(
            {"planned", "plan_failed", "quota_paused", "router_paused", "interrupted", "cancelled"}
        ),
        "planned": frozenset({"executing", "patch_ready", "cancelled"}),
        "patch_ready": frozenset({"executed", "cancelled"}),
        "executing": frozenset(
            {
                "executed",
                "execution_failed",
                "interrupted",
                "quota_paused",
                "router_paused",
                "cancelled",
            }
        ),
        "executed": frozenset({"reviewing", "cancelled"}),
        "reviewing": frozenset(
            {"reviewed", "changes_required", "review_incomplete", "review_failed", "cancelled"}
        ),
        "reviewed": frozenset(),
        "changes_required": frozenset({"planned", "cancelled"}),
        "review_incomplete": frozenset({"reviewing", "cancelled"}),
        "execution_failed": frozenset({"executing", "cancelled"}),
        "review_failed": frozenset({"reviewing", "cancelled"}),
        "plan_failed": frozenset({"planning", "cancelled"}),
        "interrupted": frozenset({"planning", "executing", "cancelled"}),
        "quota_paused": frozenset({"planning", "executing", "cancelled"}),
        "router_paused": frozenset({"planning", "executing", "cancelled"}),
    }
)


class UnknownStatusError(ValueError):
    """Raised when a value is not a canonical or aliased task status."""


def canonicalize(status: str) -> str:
    """Return the canonical status, or raise :class:`UnknownStatusError`.

    Fails closed: unknown values, non-strings and unmapped aliases never pass
    through unchanged.
    """
    if not isinstance(status, str):
        raise UnknownStatusError(f"task status must be a string, got {type(status).__name__}")
    target = LEGACY_ALIASES.get(status, status)
    if target in CANONICAL_STATUSES:
        return target
    raise UnknownStatusError(f"unknown task status: {status!r}")


def is_terminal(status: str) -> bool:
    """True when the automated pipeline treats the status as closed."""
    return canonicalize(status) in TERMINAL_STATUSES


def is_paused(status: str) -> bool:
    """True when the task waits on quota/router capacity or interruption."""
    return canonicalize(status) in PAUSED_STATUSES


def is_active(status: str) -> bool:
    """True when the task is in normal progress (not terminal, not paused)."""
    return canonicalize(status) in ACTIVE_STATUSES


def can_transition(previous: str, new: str) -> bool:
    """Return whether ``previous -> new`` is an explicit reviewed transition.

    Both sides must be canonical; unknown or non-string values raise
    :class:`UnknownStatusError` (fail closed) instead of returning ``False``, so
    a caller cannot silently treat an unknown status as a valid transition.
    """
    current = canonicalize(previous)
    target = canonicalize(new)
    return target in _TRANSITIONS.get(current, frozenset())


def allowed_transitions(status: str) -> frozenset[str]:
    """Return the explicit transitions leaving ``status`` (empty for sinks)."""
    return frozenset(_TRANSITIONS.get(canonicalize(status), frozenset()))