"""Deterministic planner handoff for the execute stage.

The planner already reads the project.  Repeating that research in a separate
preflight is wasteful and can produce different conclusions.  This module
records a small, verifiable brief after planning and lets execution reuse it
when the plan and the repository snapshot are unchanged.

The brief is presentation/routing metadata, not an instruction.  It deliberately
does not contain the full plan; execution still receives the validated plan.
Secrets are not added here: plan generation rejects secret-like text before the
brief is created.
"""
from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1
MAX_PLAN_EXCERPT_CHARS = 1800


def _git(root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            check=False, capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def repo_fingerprint(root: Path) -> str:
    """Return a stable snapshot fingerprint for the current Git worktree.

    Tracked modifications and untracked files are included.  Ignored files are
    intentionally excluded; the execution preflight/review still validates the
    actual workspace before any write.
    """
    root = root.expanduser().resolve()
    head = _git(root, "rev-parse", "HEAD").strip()
    if not head:
        return "not-a-git-repository"
    # `git diff` alone omits staged-only changes.  Compare against HEAD so the
    # fingerprint covers index + working tree, not just unstaged edits.
    diff = _git(root, "diff", "HEAD", "--binary")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    pieces: list[str] = [head, diff]
    if untracked:
        for raw in untracked.split("\0"):
            if not raw:
                continue
            path = root / raw
            try:
                pieces.append(hashlib.sha256(path.read_bytes()).hexdigest())
            except OSError:
                pieces.append(f"unreadable:{raw}")
    return _sha256_text("\0".join(pieces))


def _normalise_paths(paths: Iterable[str] | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for path in paths or []:
        value = str(path).strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return sorted(result)


def build_research_brief(
    root: Path,
    item: dict,
    plan: str,
    allowed_paths: Iterable[str] | None,
    *,
    plan_source: str = "",
) -> dict[str, Any]:
    """Build a compact, hash-checked brief from a validated plan."""
    root = root.expanduser().resolve()
    allowed = _normalise_paths(allowed_paths)
    excerpt = str(plan)[:MAX_PLAN_EXCERPT_CHARS]
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "final",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "task_id": str(item.get("id") or ""),
        "plan_sha256": _sha256_text(plan),
        "repo_fingerprint": repo_fingerprint(root),
        "allowed_paths": allowed,
        "plan_source": str(plan_source or item.get("plan_source") or ""),
        "plan_excerpt": excerpt,
    }


def brief_is_current(
    brief: dict[str, Any] | None,
    root: Path,
    plan: str,
    allowed_paths: Iterable[str] | None,
) -> bool:
    """True only for a complete brief matching this plan, scope and snapshot."""
    if not isinstance(brief, dict):
        return False
    if brief.get("schema_version") != SCHEMA_VERSION:
        return False
    if brief.get("status") != "final":
        return False
    if brief.get("plan_sha256") != _sha256_text(plan):
        return False
    if brief.get("allowed_paths") != _normalise_paths(allowed_paths):
        return False
    try:
        return brief.get("repo_fingerprint") == repo_fingerprint(Path(root))
    except (OSError, ValueError):
        return False


def brief_handoff(brief: dict[str, Any]) -> str:
    """Short handoff text; the full validated plan remains in the prompt."""
    paths = brief.get("allowed_paths") or []
    path_text = "\n".join(f"- {path}" for path in paths[:200]) or "- (read-only)"
    return (
        "RESEARCH BRIEF (из планировщика; полный план ниже — основной источник):\n"
        f"- plan_sha256: {brief.get('plan_sha256', '—')}\n"
        f"- repo_fingerprint: {brief.get('repo_fingerprint', '—')}\n"
        f"- разрешённые файлы:\n{path_text}\n"
        "Перед изменениями повторно проверь git status и не расширяй scope."
    )


def mark_brief_status(brief: dict[str, Any] | None, status: str) -> dict[str, Any] | None:
    if not isinstance(brief, dict):
        return None
    updated = dict(brief)
    updated["status"] = status
    return updated