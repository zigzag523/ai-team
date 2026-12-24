"""Read-only adapter to the coordination Hub registry (PR #46 concepts).

The Hub protocol and ``coordination/state.json`` are owned by GPT-1 in PR #46.
That PR is **open**, not part of ``main``.  This adapter never writes the
registry, never creates a second registry/protocol/ownership validator, and
never treats an open PR as merged.  It is used only to:

* read the current governance snapshot when ``coordination/state.json`` exists
  (after a future merge or an explicit checkout of the PR branch);
* check whether a path is owned by another task, forbidden, or under an active
  lock before writing;
* report that governance data is unavailable when it is not, so the coordinator
  can fail closed on protected paths instead of guessing.

The runtime task graph, leases and execution state of this coordinator are
separate from the governance registry: they describe execution, not who owns
which repository file.  No task registry is duplicated here.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .coordination_contracts import is_protected_path


# Paths that are frozen by the mission/owner even if the governance snapshot is
# unavailable.  This is a safety floor, not a replacement for OWNERSHIP.md.
PROTECTED_FLOOR = frozenset(
    {
        ".codex/tools/**",
        "ai_team/dispatcher.py",
        "ai_team/llm_router.py",
        "llm_router.py",
        "ai_team/tool_runtime.py",
        "ai_team/tool_checkpoint.py",
        "ai_team/project_memory.py",
        "ai_team/project_intelligence.py",
        "ai_team/telegram_controller.py",
        "ai_team/agent_result.py",
        "ai_team/skills.py",
        "ai_team/provider_platform.py",
        "ai_team/router_cooldowns.py",
        "ai_team/router_policy.py",
        "ai_team/router_budget.py",
        "ai_team/runtime_monitor.py",
        "ai_team/admission.py",
        "ai_team/research_brief.py",
        "ai_team/skills_v2.py",
        "ai_team/worktree_result.py",
        "ai_team/model_catalog.py",
        "ai_team/quota_ledger.py",
        "skills/**",
        "tests/test_coordination.py",
        "docs/AUTONOMY_3_EXECUTION_STATUS.md",
        "coordination/**",
    }
)

STATUS_DONE = {"done", "merged"}


class GovernanceError(RuntimeError):
    pass


@dataclass(frozen=True)
class ScopeReport:
    path: str
    allowed: bool
    basis: str
    owner: str | None = None
    task_id: str | None = None
    lock: Mapping[str, Any] | None = None
    reason: str = ""


@dataclass(frozen=True)
class DelegationStatus:
    p09_status: str  # REAL | UNAVAILABLE | NOT_CONFIGURED
    real_subtask_execution: str
    role_level_child_agents: str
    false_delegation_removed: bool
    required_integration: tuple[str, ...]
    capability_probe: Mapping[str, Any] = field(default_factory=dict)


def _matches(pattern: str, path: str) -> bool:
    if not isinstance(pattern, str) or not isinstance(path, str):
        return False
    if pattern.endswith("/**"):
        prefix = pattern[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    return pattern == path


def _any_match(patterns: Iterable[Any], path: str) -> bool:
    return any(_matches(str(pattern), path) for pattern in patterns if isinstance(pattern, str))


def _lock_active(lock: Any, now: float) -> bool:
    if not isinstance(lock, dict):
        return False
    expires = lock.get("expires_at") or lock.get("expires_at_iso")
    if not expires:
        # A lock without expiry is treated as inactive rather than immortal.
        return False
    if isinstance(expires, (int, float)):
        return float(expires) > now
    try:
        parsed = datetime_from_iso(str(expires))
    except ValueError:
        return False
    return parsed > now


def datetime_from_iso(value: str) -> "Any":  # noqa: ANN201 - keep import lazy-free
    from datetime import datetime, timezone

    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class CoordinationAdapter:
    root: Path
    actor: str = "coordinator"
    now: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", Path(self.root).expanduser().resolve())

    @property
    def registry_path(self) -> Path:
        return self.root / "coordination" / "state.json"

    def load(self) -> dict[str, Any] | None:
        path = self.registry_path
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def available(self) -> bool:
        return self.load() is not None

    def tasks(self) -> list[dict[str, Any]]:
        data = self.load() or {}
        tasks = data.get("tasks")
        return [t for t in tasks if isinstance(t, dict)] if isinstance(tasks, list) else []

    def ownership(self) -> list[dict[str, Any]]:
        data = self.load() or {}
        items = data.get("ownership")
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    def owner_for(self, path: str) -> str | None:
        owners: set[str] = set()
        for item in self.ownership():
            resource = item.get("resource")
            if _matches(str(resource), path):
                owner = item.get("owner")
                if isinstance(owner, str):
                    owners.add(owner)
        return next(iter(owners)) if len(owners) == 1 else None

    def _covering_tasks(self, path: str) -> list[tuple[int, dict[str, Any]]]:
        covering: list[tuple[int, dict[str, Any]]] = []
        for index, task in enumerate(self.tasks()):
            allowed = task.get("allowed_scope") or []
            forbidden = task.get("forbidden_scope") or []
            if _any_match(allowed, path) and not _any_match(forbidden, path):
                covering.append((index, task))
        return covering

    @staticmethod
    def _specificity(task: dict[str, Any], path: str) -> int:
        """Exact path match outranks any directory ``/**`` pattern."""
        best = -1
        for pattern in task.get("allowed_scope") or []:
            if not isinstance(pattern, str) or not _matches(pattern, path):
                continue
            if pattern.endswith("/**"):
                score = len(pattern) - 3
            else:
                score = len(pattern) + 10_000
            best = max(best, score)
        return best

    def task_for_path(self, path: str) -> dict[str, Any] | None:
        covering = self._covering_tasks(path)
        if not covering:
            return None
        active = [(i, t) for i, t in covering if t.get("status") not in STATUS_DONE]
        candidates = active or covering
        # Narrowest (most specific) scope wins; active tasks outrank archived.
        return max(
            candidates,
            key=lambda item: (self._specificity(item[1], path), -item[0]),
        )[1]

    def check_write(self, path: str, *, actor: str | None = None) -> ScopeReport:
        actor = actor or self.actor
        normalized = str(path)
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        if is_protected_path(normalized):
            task = self.task_for_path(normalized)
            owner = self.owner_for(normalized)
            return ScopeReport(
                normalized, False, "protected path policy",
                owner=owner, task_id=task.get("id") if task else None,
                reason="path is protected from executor writes (secrets, core/router/telegram/termux or governance scope)",
            )
        if normalized.startswith("coordination/"):
            return ScopeReport(normalized, False, "governance registry is read-only for GPT-6",
                              owner="GPT-1", task_id="COORD-001",
                              reason="coordination/** is owned by GPT-1; GPT-6 must not edit it")
        if any(_matches(pattern, normalized) for pattern in PROTECTED_FLOOR):
            # If the registry has a clearer active ownership/lock, report it.
            task = self.task_for_path(normalized)
            owner = self.owner_for(normalized)
            return ScopeReport(normalized, False, "protected floor",
                              owner=owner, task_id=task.get("id") if task else None,
                              reason="path is frozen by mission/owner or another workstream")
        # Forbidden scope of any task wins, before considering done scopes.
        for candidate in self.tasks():
            if _any_match(candidate.get("forbidden_scope") or [], normalized):
                return ScopeReport(normalized, False, "forbidden scope",
                                  owner=str(candidate.get("assignee") or "") or None,
                                  task_id=str(candidate.get("id") or ""),
                                  reason=f"path matches forbidden_scope of {candidate.get('id')}")
        covering = self._covering_tasks(normalized)
        active = [(i, t) for i, t in covering if t.get("status") not in STATUS_DONE]
        if active:
            # Every active task covering the path must be compatible with the
            # actor; a done task can never authorize over an active scope.
            conflicts: list[tuple[int, dict[str, Any]]] = []
            for index, task in active:
                task_owner = task.get("assignee")
                lock = task.get("lock")
                active_lock = _lock_active(lock, self.now) if isinstance(lock, dict) else False
                lock_owner = (
                    str(lock.get("owner") or lock.get("locked_by") or "")
                    if isinstance(lock, dict) else ""
                )
                owner_conflict = bool(task_owner) and task_owner != actor
                lock_conflict = active_lock and bool(lock_owner) and lock_owner != actor
                if owner_conflict or lock_conflict:
                    conflicts.append((index, task))
            if conflicts:
                _index, task = max(
                    conflicts,
                    key=lambda item: (self._specificity(item[1], normalized), -item[0]),
                )
                task_owner = task.get("assignee")
                lock = task.get("lock")
                return ScopeReport(
                    normalized, False, "task allowed scope owned by another active worker",
                    owner=str(task_owner) if task_owner else None,
                    task_id=str(task.get("id") or ""),
                    lock=lock if isinstance(lock, dict) else None,
                    reason=(
                        f"task {task.get('id')} is owned by {task_owner or 'another worker'} "
                        "and is not done"
                    ),
                )
            _index, task = max(
                active,
                key=lambda item: (self._specificity(item[1], normalized), -item[0]),
            )
            return ScopeReport(
                normalized, True, "task active scope", owner=str(task.get("assignee") or "") or None,
                task_id=str(task.get("id") or ""),
                lock=task.get("lock") if isinstance(task.get("lock"), dict) else None,
            )
        if covering:
            _index, task = max(
                covering,
                key=lambda item: (self._specificity(item[1], normalized), -item[0]),
            )
            return ScopeReport(
                normalized, True, "task done; scope archived",
                owner=str(task.get("assignee") or "") or None,
                task_id=str(task.get("id") or ""),
            )
        owner = self.owner_for(normalized)
        if owner and owner != actor:
            return ScopeReport(normalized, False, "ownership registry", owner=owner,
                              reason=f"path is owned by {owner}")
        if not self.available():
            return ScopeReport(normalized, True, "no registry; protected-floor check only",
                              reason="coordination/state.json is absent (PR #46 open/unmerged); "
                                     "protected paths remain blocked")
        return ScopeReport(normalized, True, "governance registry allows", owner=owner)

    def delegation_status(self) -> DelegationStatus:
        from .agent_dispatch import probe_harness_child

        probe = probe_harness_child()
        status = "UNAVAILABLE" if not probe.get("available") else "NOT_CONFIGURED"
        role_level = (
            "REAL: harness child agent is available through HarnessChildAgent."
            if probe.get("real") else
            "UNAVAILABLE: HarnessChildAgent interface is defined, but no production harness "
            "spawn/cancel/heartbeat/result API is wired. UnavailableHarnessChild refuses "
            "to run; no mock is substituted."
        )
        return DelegationStatus(
            p09_status=status,
            real_subtask_execution=(
                "Each subtask is executed by a real separate orchestrator process "
                "(watch: task lock + worktree + Router policy + Tester/Reviewer + bounded repair). "
                "This is task-level delegation, not role-level child agents."
            ),
            role_level_child_agents=role_level,
            false_delegation_removed=False,
            required_integration=(
                "harness child-agent API: spawn(role, model/route policy, prompt/context budget, "
                "allowed tools/paths, lease/claim), cancel, heartbeat/stale policy, structured "
                "result envelope (status/files/tests/findings/decisions/warnings), and explicit "
                "not-sent/uncertainty reporting. Only then should dormant profiles be wired.",
            ),
            capability_probe=probe,
        )

    def report(self) -> dict[str, Any]:
        delegation = self.delegation_status()
        return {
            "registry_available": self.available(),
            "registry_path": str(self.registry_path),
            "main_sha": (self.load() or {}).get("main", {}).get("sha") if self.load() else None,
            "actor": self.actor,
            "delegation": asdict(delegation),
            "note": "read-only adapter; no registry write and no second hub",
        }