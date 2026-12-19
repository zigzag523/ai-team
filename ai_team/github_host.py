#!/usr/bin/env python3
"""GitHub access through the official gh CLI (stage 1 of integration).

Rules:
- never run ``gh auth token`` and never print credential material;
- all commands are executed without a shell with explicit argv lists;
- output is size-capped and parsed defensively;
- authentication state is reported only as authorized/unauthorized + login.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 60
CLONE_TIMEOUT = 600
MAX_OUTPUT_BYTES = 256 * 1024
LOGIN_RE = re.compile(r"Logged in to\s+\S+\s+as\s+([A-Za-z0-9-]+)")


class GitHubHostError(RuntimeError):
    """Операция с GitHub недоступна или не может быть выполнена безопасно."""


def gh_path() -> str | None:
    return shutil.which("gh")


def _run(args: list[str], *, timeout: int = DEFAULT_TIMEOUT,
         cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        process = subprocess.run(
            args, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise GitHubHostError("Команда gh не найдена. Установи GitHub CLI.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitHubHostError(f"Команда gh не завершилась за {timeout} с.") from exc
    stdout = (process.stdout or "")[:MAX_OUTPUT_BYTES]
    stderr = (process.stderr or "")[:MAX_OUTPUT_BYTES]
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def auth_status() -> dict[str, Any]:
    """Только флаги и login; токен не читается и не выводится никогда."""
    if gh_path() is None:
        return {"available": False, "authorized": False, "login": None}
    process = _run(["gh", "auth", "status", "--hostname", "github.com"], timeout=30)
    text = (process.stdout or "") + (process.stderr or "")
    login = None
    match = LOGIN_RE.search(text)
    if match:
        login = match.group(1)
    authorized = process.returncode == 0 and login is not None
    return {"available": True, "authorized": authorized, "login": login}


def list_repositories(limit: int = 30) -> list[dict[str, Any]]:
    status = auth_status()
    if not status["authorized"]:
        raise GitHubHostError("GitHub CLI не авторизован. Выполни gh auth login.")
    process = _run([
        "gh", "repo", "list", "--limit", str(max(1, min(limit, 100))),
        "--json", "nameWithOwner,isPrivate,defaultBranchRef,url,pushedAt",
    ])
    if process.returncode != 0:
        raise GitHubHostError(
            "Не удалось получить список репозиториев: "
            + (process.stderr.strip() or "неизвестная ошибка gh")[:300]
        )
    try:
        items = json.loads(process.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise GitHubHostError("gh вернул некорректный JSON списка репозиториев.") from exc
    result: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("nameWithOwner"), str):
            continue
        branch = item.get("defaultBranchRef")
        branch_name = branch.get("name") if isinstance(branch, dict) else None
        result.append({
            "slug": item["nameWithOwner"],
            "url": item.get("url") or f"https://github.com/{item['nameWithOwner']}",
            "private": bool(item.get("isPrivate")),
            "default_branch": branch_name,
            "pushed_at": item.get("pushedAt"),
        })
    return result


def clone_repository(slug_or_url: str, dest: Path, *, timeout: int = CLONE_TIMEOUT) -> None:
    """Клонирует репозиторий через gh (git-аутентификация gh, без токенов)."""
    status = auth_status()
    if not status["authorized"]:
        raise GitHubHostError("GitHub CLI не авторизован. Выполни gh auth login.")
    dest = Path(dest)
    if dest.exists():
        raise GitHubHostError(f"Каталог назначения уже существует: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    process = _run(["gh", "repo", "clone", slug_or_url, str(dest)], timeout=timeout)
    if process.returncode != 0:
        raise GitHubHostError(
            "Клонирование не удалось: " + (process.stderr.strip() or "ошибка gh")[:300]
        )


def repository_state(path: Path) -> dict[str, Any]:
    """Ветка, локальные изменения и опережение/отставание origin — без риска."""
    path = Path(path)
    if not (path / ".git").exists() and not (path / ".git").is_file():
        raise GitHubHostError("Каталог не является Git-репозиторием.")
    branch = _git(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    status = _git(path, ["status", "--porcelain"])
    changed = [line for line in status.splitlines() if line.strip()][:50]
    ahead = behind = None
    if branch and branch != "HEAD":
        ahead_text = _git(path, ["rev-list", "--count", f"origin/{branch}..HEAD"],
                          tolerate=True)
        behind_text = _git(path, ["rev-list", "--count", f"HEAD..origin/{branch}"],
                           tolerate=True)
        if ahead_text and ahead_text.isdigit():
            ahead = int(ahead_text)
        if behind_text and behind_text.isdigit():
            behind = int(behind_text)
    last_commit = _git(path, ["log", "-1", "--format=%h %s"], tolerate=True)
    return {
        "branch": branch or None,
        "dirty_files": changed,
        "dirty_count": len(changed),
        "ahead": ahead,
        "behind": behind,
        "last_commit": (last_commit or "").strip() or None,
    }


def open_pull_requests(slug: str) -> list[dict[str, Any]]:
    status = auth_status()
    if not status["authorized"]:
        raise GitHubHostError("GitHub CLI не авторизован. Выполни gh auth login.")
    process = _run([
        "gh", "pr", "list", "--repo", slug, "--state", "open",
        "--json", "number,title,headRefName,url",
    ])
    if process.returncode != 0:
        raise GitHubHostError(
            "Не удалось получить PR: " + (process.stderr.strip() or "ошибка gh")[:300]
        )
    try:
        items = json.loads(process.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise GitHubHostError("gh вернул некорректный JSON списка PR.") from exc
    result = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("number"), int):
            result.append({
                "number": item["number"],
                "title": str(item.get("title") or "")[:200],
                "branch": item.get("headRefName"),
                "url": item.get("url"),
            })
    return result


def _git(path: Path, args: list[str], *, tolerate: bool = False) -> str | None:
    try:
        process = subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        if tolerate:
            return None
        raise GitHubHostError("git недоступен.") from None
    if process.returncode != 0:
        if tolerate:
            return None
        raise GitHubHostError(
            "git завершился с ошибкой: " + (process.stderr.strip() or "")[:300]
        )
    return (process.stdout or "").rstrip("\n")
