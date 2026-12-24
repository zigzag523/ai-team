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
    p09_status: str
    real_subtask_execution: str
    role_level_child_agents: str
    false_delegation_removed: bool
    required_integration: tuple[str, ...]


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
    actor: str = "GPT-6"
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

    def task_for_path(self, path: str) -> dict[str, Any] | None:
        candidates: list[tuple[int, dict[str, Any]]] = []
        for index, task in enumerate(self.tasks()):
            allowed = task.get("allowed_scope") or []
            forbidden = task.get("forbidden_scope") or []
            if _any_match(allowed, path) and not _any_match(forbidden, path):
                candidates.append((index, task))
        if not candidates:
            return None
        # Prefer the narrowest allowed scope (exact path over directory /**).
        def width(item: tuple[int, dict[str, Any]]) -> int:
            patterns = [p for p in (item[1].get("allowed_scope") or []) if isinstance(p, str)]
            return min((len(p) for p in patterns), default=0)
        return min(candidates, key=lambda item: (width(item), item[0]))[1]

    def check_write(self, path: str, *, actor: str | None = None) -> ScopeReport:
        actor = actor or self.actor
        normalized = str(path)
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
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
        task = self.task_for_path(normalized)
        if task is not None:
            task_owner = task.get("assignee")
            lock = task.get("lock")
            active_lock = _lock_active(lock, self.now) if isinstance(lock, dict) else False
            if task_owner and task_owner != actor and (active_lock or task.get("status") not in STATUS_DONE):
                return ScopeReport(
                    normalized, False, "task allowed scope owned by another active worker",
                    owner=str(task_owner), task_id=str(task.get("id") or ""),
                    lock=lock if isinstance(lock, dict) else None,
                    reason=f"task {task.get('id')} is owned by {task_owner} and is not done",
                )
            if task.get("status") in STATUS_DONE:
                return ScopeReport(normalized, True, "task done; scope archived", owner=str(task_owner),
                                  task_id=str(task.get("id") or ""))
        # Forbidden scope of any task wins.
        for candidate in self.tasks():
            if _any_match(candidate.get("forbidden_scope") or [], normalized):
                return ScopeReport(normalized, False, "forbidden scope",
                                  owner=str(candidate.get("assignee") or "") or None,
                                  task_id=str(candidate.get("id") or ""),
                                  reason=f"path matches forbidden_scope of {candidate.get('id')}")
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
        return DelegationStatus(
            p09_status="open: dormant subagent profiles are not wired; false delegation is not removed",
            real_subtask_execution=(
                "Each subtask is executed by a real separate orchestrator process "
                "(watch: task lock + worktree + Router policy + Tester/Reviewer + bounded repair). "
                "This is task-level delegation, not role-level child agents."
            ),
            role_level_child_agents=(
                "Not available in this repository. HarnessChildAgent/UnavailableHarnessChild "
                "is the adapter interface; it refuses to run until a real spawn/cancel/"
                "heartbeat/result API is wired."
            ),
            false_delegation_removed=False,
            required_integration=(
                "harness child-agent API: spawn(role, model/route policy, prompt/context budget, "
                "allowed tools/paths, lease/claim), cancel, heartbeat/stale policy, structured "
                "result envelope (status/files/tests/findings/decisions/warnings), and explicit "
                "not-sent/uncertainty reporting. Only then should dormant profiles be wired.",
            ),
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