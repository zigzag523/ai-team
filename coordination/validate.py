"""Validate the versioned AI Team coordination registry (stdlib only)."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = Path(__file__).with_name("state.json")
REQUIRED_DOCS = ("STATUS.md", "TASKS.md", "DECISIONS.md", "OWNERSHIP.md", "PROTOCOL.md", "LOG.md")
STATUSES = {"backlog", "ready", "in_progress", "blocked", "review", "done"}
PR_STATES = {"open", "merged", "closed"}
PRIORITIES = {"P0", "P1", "P2", "P3"}
PARTICIPANTS = {"bug-hunter", "execution-planner", "chief-planner", "router-planner", "evolution-planner", "executor-1", "executor-2", "security-planner", "merge-gate", "planner-qa"}
CONFIRMERS = {"chief-planner"}
SHA_RE = __import__("re").compile(r"^[0-9a-f]{40}$")


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _github_path(url: object, expected: str) -> bool:
    if not isinstance(url, str):
        return False
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.netloc == "github.com" and parsed.path.startswith(expected)


def _resource_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    for pattern, other in ((left, right), (right, left)):
        if pattern.endswith("/**"):
            prefix = pattern[:-3].rstrip("/")
            if other == prefix or other.startswith(prefix + "/"):
                return True
    return False


def _scope_matches(scope: object, path: str) -> bool:
    """Match an exact file path or a directory pattern ending in /**."""
    if not isinstance(scope, str):
        return False
    if scope.endswith("/**"):
        prefix = scope[:-3].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    return scope == path


HANDOFF_STATUSES = frozenset({"in_progress", "review"})


def _evaluate_pr_scope_exception(
    number: int,
    path: str,
    exception: object,
    task: dict,
    participants: set[str],
) -> tuple[bool, bool]:
    """Return (valid, waives_forbidden_scope) for a PR scope exception.

    Legacy/frozen/historical exceptions are path- and task-specific and may
    waive forbidden_scope because their reason documents the exact retained
    diff. The generic handoff statuses waive allowed_scope only: they require
    an actual in-progress/review handoff, an explicit binding to the linked
    task and a defaulter that is a known participant. forbidden_scope is never
    waived implicitly by a handoff exception.
    """
    if not isinstance(exception, dict) or not isinstance(task, dict):
        return False, False
    status = exception.get("status")
    reason = exception.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return False, False
    legacy_paths = {
        25: {"ai_team/provider_platform.py", "tests/test_provider_platform_security.py"},
        26: {
            "ai_team/router_cooldowns.py",
            "llm_router.py",
            "tests/test_llm_router_usage.py",
            "tests/test_router_reliability.py",
            "tests/test_universal_router.py",
        },
    }
    legacy_task_ids = {25: "PROVIDER-25-PORT", 26: "ROUTER-26-PORT"}
    if status == "legacy_pr_pending_port":
        valid = (
            number in legacy_paths
            and task.get("id") == legacy_task_ids[number]
            and task.get("status") == "blocked"
            and path in legacy_paths[number]
        )
        return valid, valid
    if status == "frozen_pending_handoff":
        valid = (
            number == 43
            and task.get("id") == "SKILLS-043"
            and path == ".codex/tools/ai_team_orchestrator.py"
        )
        return valid, valid
    if status == "historical_handoff_review":
        valid = (
            number == 42
            and task.get("id") == "RECOVERY-042"
            and task.get("status") == "review"
            and path == ".codex/tools/ai_team_orchestrator.py"
        )
        return valid, valid
    if status in ("handoff_pending_transfer", "integration_scope_deferred"):
        deferred_by = str(exception.get("deferred_by", "")).strip()
        valid = (
            task.get("status") in HANDOFF_STATUSES
            and task.get("id") == exception.get("task_id")
            and deferred_by in participants
        )
        return valid, False
    return False, False


def _declared_owner_for_path(path: str, ownership: list[dict]) -> str | None:
    """Return the sole declared owner for an exact file or containing /** scope."""
    owners: set[str] = set()
    for item in ownership:
        if not isinstance(item, dict):
            continue
        resource = item.get("resource")
        if isinstance(resource, str) and _resource_overlap(resource, path):
            owner = item.get("owner")
            if isinstance(owner, str):
                owners.add(owner)
    return next(iter(owners)) if len(owners) == 1 else None


def validate_state(data: object, *, now: datetime | None = None) -> tuple[list[str], list[str]]:
    """Return (errors, warnings); does not access the network or mutate input."""
    errors: list[str] = []
    warnings: list[str] = []
    now = now or datetime.now(timezone.utc)

    if not isinstance(data, dict):
        return ["registry root must be a JSON object"], warnings
    if data.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    if data.get("repo") != "zigzag523/ai-team":
        errors.append("repo must be zigzag523/ai-team")
    updated = _parse_datetime(data.get("updated_at"))
    if updated is None:
        errors.append("updated_at must be an ISO-8601 timestamp with timezone")

    main = data.get("main")
    if not isinstance(main, dict) or main.get("ref") != "main" or not SHA_RE.fullmatch(str(main.get("sha", ""))):
        errors.append("main must include ref=main and a 40-character commit SHA")
    elif not _github_path(main.get("url"), "/zigzag523/ai-team/commit/"):
        errors.append("main.url must point to this repository's commit page")

    hub = data.get("coordination_hub")
    if not isinstance(hub, dict) or type(hub.get("issue")) is not int or not _github_path(hub.get("url"), "/zigzag523/ai-team/issues/"):
        errors.append("coordination_hub must identify a GitHub issue in this repository")

    participants = data.get("participants")
    if not isinstance(participants, list) or any(not isinstance(value, str) for value in participants):
        errors.append("participants must be a list of participant names")
        participants = []
    elif len(participants) != len(set(participants)):
        errors.append("participants must be a unique list")
        participants = []
    unknown_participants = set(participants) - PARTICIPANTS
    if unknown_participants:
        errors.append("unknown participants: " + ", ".join(sorted(unknown_participants)))
    known_participants = set(participants)

    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, list):
        errors.append("tasks must be a list")
        raw_tasks = []
    task_by_id: dict[str, dict] = {}
    for index, item in enumerate(raw_tasks):
        prefix = f"tasks[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        ident = item.get("id")
        if not isinstance(ident, str) or not ident.strip():
            errors.append(f"{prefix} has a missing ID")
            continue
        if ident in task_by_id:
            errors.append(f"duplicate task ID: {ident}")
            continue
        task_by_id[ident] = item
        if item.get("status") not in STATUSES:
            errors.append(f"{ident}: unknown status {item.get('status')!r}")
        if item.get("priority") not in PRIORITIES:
            errors.append(f"{ident}: priority must be one of {sorted(PRIORITIES)}")
        assignee = item.get("assignee")
        if not isinstance(assignee, str) or not assignee.strip():
            errors.append(f"{ident}: task has no assignee")
        elif assignee not in known_participants:
            errors.append(f"{ident}: unknown assignee {assignee!r}")
        if not isinstance(item.get("expected_result"), str) or not item["expected_result"].strip():
            errors.append(f"{ident}: expected_result is required")
        if not isinstance(item.get("allowed_scope"), list) or not item["allowed_scope"]:
            errors.append(f"{ident}: allowed_scope must be a non-empty list")
        if not isinstance(item.get("forbidden_scope"), list):
            errors.append(f"{ident}: forbidden_scope must be a list")
        if not isinstance(item.get("dependencies"), list):
            errors.append(f"{ident}: dependencies must be a list")
        if not isinstance(item.get("prs"), list):
            errors.append(f"{ident}: prs must be a list")
        for scope_label, scopes in (
            ("allowed_scope", item.get("allowed_scope")),
            ("forbidden_scope", item.get("forbidden_scope")),
        ):
            if not isinstance(scopes, list):
                continue
            string_scopes = [scope for scope in scopes if isinstance(scope, str)]
            if any(not isinstance(scope, str) or not scope.strip() for scope in scopes):
                errors.append(f"{ident}: {scope_label} contains an empty or non-string path")
            if len(string_scopes) != len(set(string_scopes)):
                errors.append(f"{ident}: {scope_label} contains duplicate paths")
        if isinstance(item.get("allowed_scope"), list) and isinstance(item.get("forbidden_scope"), list):
            for allowed in item["allowed_scope"]:
                if not isinstance(allowed, str):
                    continue
                for forbidden in item["forbidden_scope"]:
                    if not isinstance(forbidden, str):
                        continue
                    if _scope_matches(allowed, forbidden) or _scope_matches(forbidden, allowed):
                        errors.append(
                            f"{ident}: allowed_scope {allowed} overlaps forbidden_scope {forbidden}"
                        )
        for dependency in item.get("dependencies", []) if isinstance(item.get("dependencies"), list) else []:
            if not isinstance(dependency, str) or not dependency.strip():
                errors.append(f"{ident}: dependencies contains an empty or non-string task ID")
        if _parse_datetime(item.get("updated_at")) is None:
            errors.append(f"{ident}: updated_at must be an ISO-8601 timestamp with timezone")
        commit = item.get("commit")
        if commit is not None and not SHA_RE.fullmatch(str(commit)):
            errors.append(f"{ident}: commit must be a 40-character SHA or null")
        branch_url = item.get("branch_url")
        if branch_url is not None and not _github_path(branch_url, "/zigzag523/ai-team/tree/"):
            errors.append(f"{ident}: branch_url must point to a branch in this repository")
        commit_url = item.get("commit_url")
        if commit_url is not None and not _github_path(commit_url, "/zigzag523/ai-team/commit/"):
            errors.append(f"{ident}: commit_url must point to a commit in this repository")

        lock = item.get("lock")
        if item.get("status") == "in_progress":
            if not isinstance(lock, dict):
                errors.append(f"{ident}: in_progress task must have a confirmed lock")
            else:
                if lock.get("owner") != assignee:
                    errors.append(f"{ident}: lock owner must match assignee")
                # OWNER DIRECTIVE 2026-12-24 allows a self-claim without a
                # chief-planner/merge-gate confirmation; record it explicitly and require
                # human/registry reconciliation before merge.
                self_claim = lock.get("self_claim") is True and lock.get("confirmed_by") == "OWNER_DIRECTIVE"
                if not self_claim and lock.get("confirmed_by") not in CONFIRMERS:
                    errors.append(f"{ident}: lock must be confirmed by chief-planner")
                if not self_claim and not _github_path(lock.get("issue_url"), "/zigzag523/ai-team/issues/"):
                    errors.append(f"{ident}: lock must link to the coordination issue")
                if self_claim:
                    warnings.append(
                        f"{ident}: self-claim lock per OWNER DIRECTIVE "
                        f"(chief-planner/chief-planner reconciliation required before merge)"
                    )
                expires = _parse_datetime(lock.get("expires_at"))
                if expires is None:
                    errors.append(f"{ident}: lock expires_at must be timezone-aware ISO-8601")
                elif expires <= now:
                    errors.append(f"{ident}: task lock has expired; chief-planner must revalidate before work resumes")
        elif lock is not None:
            errors.append(f"{ident}: only in_progress tasks may hold an active lock")

    for ident, item in task_by_id.items():
        for dependency in item.get("dependencies", []) if isinstance(item.get("dependencies"), list) else []:
            if dependency not in task_by_id:
                errors.append(f"{ident}: unknown dependency {dependency}")

    ownership = data.get("ownership")
    if not isinstance(ownership, list):
        errors.append("ownership must be a list")
        ownership = []
    exclusive: list[tuple[str, str]] = []
    for index, item in enumerate(ownership):
        prefix = f"ownership[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        resource, owner = item.get("resource"), item.get("owner")
        if not isinstance(resource, str) or not resource.strip():
            errors.append(f"{prefix} has no resource")
            continue
        if owner not in known_participants:
            errors.append(f"{resource}: unknown owner {owner!r}")
        if item.get("exclusive") is True:
            for previous, previous_owner in exclusive:
                if previous_owner != owner and _resource_overlap(previous, resource):
                    errors.append(f"exclusive ownership collision: {previous} ({previous_owner}) overlaps {resource} ({owner})")
            exclusive.append((resource, owner))

    # The task assignee must own every path the task is allowed to edit.
    # Read-only triage scopes can be pointed at the coordination workspace.
    for ident, task_item in task_by_id.items():
        if task_item.get("status") == "done":
            continue
        scopes = task_item.get("allowed_scope", [])
        if not isinstance(scopes, list):
            continue
        for scope in scopes:
            if not isinstance(scope, str):
                errors.append(f"{ident}: allowed_scope contains a non-string path")
                continue
            owner = _declared_owner_for_path(scope, ownership)
            if owner is None:
                errors.append(f"{ident}: allowed scope {scope} has no unique exclusive owner")
            elif owner != task_item.get("assignee"):
                errors.append(
                    f"{ident}: allowed scope {scope} belongs to {owner}, "
                    f"not task assignee {task_item.get('assignee')}"
                )

    raw_prs = data.get("pull_requests")
    if not isinstance(raw_prs, list):
        errors.append("pull_requests must be a list")
        raw_prs = []
    pr_by_number: dict[int, dict] = {}
    for index, item in enumerate(raw_prs):
        prefix = f"pull_requests[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        number = item.get("number")
        if type(number) is not int or number <= 0:
            errors.append(f"{prefix} has an invalid PR number")
            continue
        if number in pr_by_number:
            errors.append(f"duplicate PR number: {number}")
            continue
        pr_by_number[number] = item
        if item.get("state") not in PR_STATES:
            errors.append(f"PR #{number}: invalid state")
        if (item.get("merged") is True) != (item.get("state") == "merged"):
            errors.append(f"PR #{number}: merged flag and state disagree")
        if not _github_path(item.get("url"), f"/zigzag523/ai-team/pull/{number}"):
            errors.append(f"PR #{number}: URL does not match its repository and number")
        if item.get("task_id") not in task_by_id:
            errors.append(f"PR #{number}: no linked task record ({item.get('task_id')!r})")
        if not isinstance(item.get("head_sha"), str) or not SHA_RE.fullmatch(item["head_sha"]):
            errors.append(f"PR #{number}: invalid head SHA")
        if not isinstance(item.get("head"), str) or not item["head"].strip():
            errors.append(f"PR #{number}: head branch is required")
        changed = item.get("changed_files")
        if not isinstance(changed, list) or not changed:
            errors.append(f"PR #{number}: changed_files must describe the actual PR scope")
        if item.get("state") == "open" and item.get("ownership_checked") is not True:
            errors.append(f"PR #{number}: open PR must declare ownership_checked")
        if item.get("state") == "open":
            if _parse_datetime(item.get("head_sha_checked_at")) is None:
                errors.append(f"PR #{number}: open PR must include head_sha_checked_at")
            if item.get("head_sha_semantics") not in ("live_head", "last_verified_snapshot"):
                errors.append(
                    f"PR #{number}: head_sha_semantics must be 'live_head' or 'last_verified_snapshot'"
                )
        if item.get("number") == 46:
            if _parse_datetime(item.get("head_sha_checked_at")) is None:
                errors.append("PR #46: head_sha_checked_at must be a timezone-aware ISO-8601 timestamp")
            if item.get("head_sha_semantics") != "last_verified_snapshot":
                errors.append("PR #46: head_sha must be explicitly marked as a last-verified snapshot")
        if item.get("ownership_checked") is True and isinstance(changed, list):
            file_owners = item.get("file_owners")
            if not isinstance(file_owners, dict) or set(file_owners) != set(changed):
                errors.append(f"PR #{number}: file_owners must identify every changed file exactly once")
            else:
                for path, owner in file_owners.items():
                    if owner not in known_participants:
                        errors.append(f"PR #{number}: file owner {owner!r} is not a known participant")
                raw_exceptions = item.get("ownership_exceptions", [])
                if not isinstance(raw_exceptions, list):
                    errors.append(f"PR #{number}: ownership_exceptions must be a list")
                    raw_exceptions = []
                exceptions = {
                    entry.get("path"): entry
                    for entry in raw_exceptions
                    if isinstance(entry, dict) and isinstance(entry.get("path"), str)
                }
                linked_task = task_by_id.get(item.get("task_id"), {})
                assignee = linked_task.get("assignee")
                allowed_scope = linked_task.get("allowed_scope", [])
                forbidden_scope = linked_task.get("forbidden_scope", [])
                for path in changed:
                    if not isinstance(path, str):
                        errors.append(f"PR #{number}: changed_files contains a non-string path")
                        continue
                    declared_owner = file_owners.get(path)
                    actual_owner = _declared_owner_for_path(path, ownership)
                    if actual_owner is None:
                        errors.append(f"PR #{number}: changed file {path} has no unique exclusive owner")
                    elif declared_owner != actual_owner:
                        errors.append(
                            f"PR #{number}: file owner mismatch for {path}; "
                            f"registry={actual_owner}, PR record={declared_owner}"
                        )

                    # Merged PRs are historical records. Their old task may be
                    # done and their scope/forbidden rules no longer describe
                    # an active edit; still require a unique file owner above.
                    is_merged = item.get("state") == "merged"
                    exception = exceptions.get(path)
                    if is_merged:
                        exception_valid = True
                    else:
                        exception_valid, waives_forbidden = _evaluate_pr_scope_exception(
                            number, path, exception, linked_task, known_participants
                        )
                        if exception is not None and not exception_valid:
                            errors.append(
                                f"PR #{number}: {path} has an invalid or out-of-date ownership exception"
                            )
                    in_allowed_scope = (
                        isinstance(allowed_scope, list)
                        and any(_scope_matches(scope, path) for scope in allowed_scope)
                    )
                    in_forbidden_scope = (
                        isinstance(forbidden_scope, list)
                        and any(_scope_matches(scope, path) for scope in forbidden_scope)
                    )
                    if not is_merged and not in_allowed_scope and not exception_valid:
                        errors.append(
                            f"PR #{number}: changed file {path} is outside task "
                            f"{item.get('task_id')} allowed_scope"
                        )
                    if not is_merged and in_forbidden_scope and not waives_forbidden:
                        errors.append(
                            f"PR #{number}: {path} matches task "
                            f"{item.get('task_id')} forbidden_scope"
                        )
                    if not is_merged and actual_owner and assignee and actual_owner != assignee and not exception_valid:
                        errors.append(
                            f"PR #{number}: {path} is owned by {actual_owner}, not task assignee "
                            f"{assignee}, and has no documented ownership exception"
                        )
                    if exception_valid and exception is not None:
                        warnings.append(
                            f"PR #{number}: {path} uses documented {exception.get('status')} exception "
                            f"({exception.get('reason')})"
                        )

    for ident, item in task_by_id.items():
        for number in item.get("prs", []) if isinstance(item.get("prs"), list) else []:
            if type(number) is not int or number not in pr_by_number:
                errors.append(f"{ident}: references PR {number!r} without a PR registry entry")
            elif pr_by_number[number].get("task_id") != ident:
                errors.append(f"{ident}: PR #{number} is linked to a different task")
    for number, pr in pr_by_number.items():
        task_item = task_by_id.get(pr.get("task_id"))
        if task_item is not None and number not in (task_item.get("prs") or []):
            errors.append(f"PR #{number} is not referenced by its linked task {pr.get('task_id')}")

    # Open-PR inventory: the offline validator cannot enumerate GitHub, so the
    # registry declares the open PRs it covers. A missing record, a non-open
    # entry, or (in strict mode) an untracked open PR must be explicit.
    inventory = data.get("open_pr_inventory")
    if inventory is not None:
        if not isinstance(inventory, list) or any(type(n) is not int or n <= 0 for n in inventory):
            errors.append("open_pr_inventory must be a list of positive integers")
        else:
            missing = [n for n in inventory if n not in pr_by_number]
            if missing:
                errors.append("open PR(s) missing registry records: " + ", ".join(str(n) for n in missing))
            not_open = [n for n in inventory if n in pr_by_number and pr_by_number[n].get("state") != "open"]
            if not_open:
                errors.append("open_pr_inventory contains non-open PR(s): " + ", ".join(str(n) for n in not_open))
            untracked = [n for n, pr in pr_by_number.items() if pr.get("state") == "open" and n not in inventory]
            if untracked:
                message = "open PR(s) not listed in open_pr_inventory: " + ", ".join(str(n) for n in sorted(untracked))
                if data.get("status_rules", {}).get("strict_pr_scope") is True:
                    errors.append(message)
                else:
                    warnings.append(message)

    decision_ids: set[str] = set()
    raw_decisions = data.get("decisions")
    if not isinstance(raw_decisions, list):
        errors.append("decisions must be a list")
        raw_decisions = []
    for index, item in enumerate(raw_decisions):
        prefix = f"decisions[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        ident = item.get("id")
        if not isinstance(ident, str) or not ident.strip():
            errors.append(f"{prefix} has a missing ID")
        elif ident in decision_ids:
            errors.append(f"duplicate decision ID: {ident}")
        else:
            decision_ids.add(ident)
        if _parse_datetime(str(item.get("date", "")) + "T00:00:00Z") is None:
            errors.append(f"{prefix}: date must be YYYY-MM-DD")
        for field in ("decision", "reason", "consequences", "class", "source"):
            if not isinstance(item.get(field), str) or not item[field].strip():
                errors.append(f"{prefix}: {field} is required")
        if not isinstance(item.get("applies_to"), list) or not item["applies_to"]:
            errors.append(f"{prefix}: applies_to must be a non-empty list")

    try:
        stale_days = int(data.get("status_rules", {}).get("stale_after_days", 3))
    except (TypeError, ValueError):
        stale_days = 3
    for ident, item in task_by_id.items():
        if item.get("status") == "in_progress":
            stamp = _parse_datetime(item.get("updated_at"))
            if stamp and (now - stamp).total_seconds() > stale_days * 86400:
                warnings.append(f"{ident}: in_progress task has not been updated for more than {stale_days} days")

    return errors, warnings


def validate_repository(root: Path = ROOT) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    coordination = root / "coordination"
    for name in REQUIRED_DOCS:
        if not (coordination / name).is_file():
            errors.append(f"missing required document: coordination/{name}")
    state_path = coordination / "state.json"
    if not state_path.is_file():
        errors.append("missing coordination/state.json")
        return errors, warnings
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return errors + [f"cannot read coordination/state.json: {exc}"], warnings
    state_errors, state_warnings = validate_state(data)
    errors.extend(state_errors)
    warnings.extend(state_warnings)

    status_text = (coordination / "STATUS.md").read_text(encoding="utf-8") if (coordination / "STATUS.md").is_file() else ""
    tasks_text = (coordination / "TASKS.md").read_text(encoding="utf-8") if (coordination / "TASKS.md").is_file() else ""
    decisions_text = (coordination / "DECISIONS.md").read_text(encoding="utf-8") if (coordination / "DECISIONS.md").is_file() else ""
    ownership_text = (coordination / "OWNERSHIP.md").read_text(encoding="utf-8") if (coordination / "OWNERSHIP.md").is_file() else ""
    protocol_text = (coordination / "PROTOCOL.md").read_text(encoding="utf-8") if (coordination / "PROTOCOL.md").is_file() else ""
    log_text = (coordination / "LOG.md").read_text(encoding="utf-8") if (coordination / "LOG.md").is_file() else ""
    if isinstance(data, dict):
        main_sha = data.get("main", {}).get("sha") if isinstance(data.get("main"), dict) else None
        if main_sha and main_sha not in status_text:
            errors.append("STATUS.md does not contain the registry main SHA")
        hub_url = data.get("coordination_hub", {}).get("url") if isinstance(data.get("coordination_hub"), dict) else None
        if hub_url and hub_url not in status_text:
            errors.append("STATUS.md does not link the Coordination Hub")
        pr46 = next(
            (item for item in data.get("pull_requests", []) if isinstance(item, dict) and item.get("number") == 46),
            None,
        )
        if pr46 is not None:
            for field in ("head_sha", "head_sha_checked_at"):
                value = pr46.get(field)
                if value and value not in status_text:
                    errors.append(f"STATUS.md does not contain PR #46 {field}")
            if "last-verified" not in status_text.lower():
                errors.append("STATUS.md must explain that PR #46 SHA is a last-verified snapshot")
        for item in data.get("tasks", []) if isinstance(data.get("tasks"), list) else []:
            if isinstance(item, dict) and item.get("id") and item["id"] not in tasks_text:
                errors.append(f"TASKS.md does not include {item['id']}")
        for item in data.get("decisions", []) if isinstance(data.get("decisions"), list) else []:
            if isinstance(item, dict) and item.get("id") and item["id"] not in decisions_text:
                errors.append(f"DECISIONS.md does not include {item['id']}")
            if isinstance(item, dict) and item.get("id") == "D-0004":
                if "D-0004" not in log_text or "D-0004" not in ownership_text:
                    errors.append("D-0004 must be linked from LOG.md and OWNERSHIP.md")
        for item in data.get("ownership", []) if isinstance(data.get("ownership"), list) else []:
            if isinstance(item, dict) and item.get("resource") and item["resource"] not in ownership_text:
                errors.append(f"OWNERSHIP.md does not include {item['resource']}")
        for participant in data.get("participants", []) if isinstance(data.get("participants"), list) else []:
            if participant not in protocol_text:
                errors.append(f"PROTOCOL.md does not mention participant {participant}")
    agents = root / "AGENTS.md"
    if not agents.is_file() or "coordination/PROTOCOL.md" not in agents.read_text(encoding="utf-8"):
        errors.append("AGENTS.md must make the coordination protocol mandatory")
    return errors, warnings


def main() -> int:
    errors, warnings = validate_repository()
    for warning in warnings:
        print("WARNING:", warning, file=sys.stderr)
    for error in errors:
        print("ERROR:", error, file=sys.stderr)
    if errors:
        print(f"Coordination validation failed: {len(errors)} error(s), {len(warnings)} warning(s)")
        return 1
    print(f"Coordination validation OK: registry, {len(REQUIRED_DOCS)} docs, task/PR/ownership references; {len(warnings)} warning(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
