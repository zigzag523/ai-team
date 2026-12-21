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
import os
import re
import shutil
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 60
CLONE_TIMEOUT = 600
MAX_OUTPUT_BYTES = 256 * 1024
LOGIN_RE = re.compile(r"Logged in to\s+\S+\s+(?:as|account)\s+([A-Za-z0-9-]+)")
GITHUB_TOKEN_RE = re.compile(r"^(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})$")
MAX_TOKEN_BYTES = 8 * 1024


class GitHubHostError(RuntimeError):
    """Операция с GitHub недоступна или не может быть выполнена безопасно."""


def gh_path() -> str | None:
    return shutil.which("gh")


def token_path() -> Path:
    """Private local storage for a GitHub PAT; never part of the project registry."""
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / "github-token"


def _load_stored_token() -> str | None:
    path = token_path()
    config_base = Path(os.environ.get(
        "XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    if config_base.is_symlink() or path.parent.is_symlink() or path.is_symlink():
        raise GitHubHostError("Путь хранения GitHub API-токена содержит symlink.")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_TOKEN_BYTES:
        raise GitHubHostError("Файл GitHub API-токена небезопасен или повреждён.")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise GitHubHostError("Небезопасные права GitHub API-токена; требуются chmod 600.")
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        raise GitHubHostError("Не удалось прочитать GitHub API-токен.") from None
    if not GITHUB_TOKEN_RE.fullmatch(value):
        raise GitHubHostError("Сохранённый GitHub API-токен имеет неверный формат.")
    return value


def _command_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if overrides:
        env.update(overrides)
    if not env.get("GH_TOKEN"):
        token = _load_stored_token()
        if token:
            env["GH_TOKEN"] = token
    return env


def _git_helper_path() -> Path:
    state_base = Path(os.environ.get(
        "XDG_STATE_HOME", Path.home() / ".local" / "state")).expanduser()
    team_dir = state_base / "ai-team"
    parent = team_dir / "bin"
    path = parent / "git-credential-ai-team"
    if (state_base.is_symlink() or team_dir.is_symlink()
            or parent.is_symlink() or path.is_symlink()):
        raise GitHubHostError("Путь GitHub credential helper содержит symlink.")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    script = f"""#!/usr/bin/env python3
from pathlib import Path
import os
import re
import sys

TOKEN_FILE = Path({str(token_path())!r})
TOKEN_RE = re.compile(r"^(?:ghp_[A-Za-z0-9]{{20,}}|github_pat_[A-Za-z0-9_]{{20,}})$")
action = sys.argv[1] if len(sys.argv) > 1 else ""
fields = {{}}
for line in sys.stdin:
    key, sep, value = line.rstrip("\\n").partition("=")
    if sep:
        fields[key] = value
if action == "get" and fields.get("host") == "github.com":
    token = os.environ.get("GH_TOKEN", "")
    if not token and not TOKEN_FILE.is_symlink() and TOKEN_FILE.is_file():
        if TOKEN_FILE.stat().st_mode & 0o077 == 0:
            token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if TOKEN_RE.fullmatch(token):
        sys.stdout.write("username=x-access-token\\npassword=" + token + "\\n\\n")
"""
    if not path.is_file() or path.read_text(encoding="utf-8") != script:
        fd, temp_name = tempfile.mkstemp(prefix=".git-credential-", dir=str(parent))
        try:
            os.fchmod(fd, 0o700)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(script)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
    os.chmod(path, 0o700)
    return path


def _add_git_credential_helper(env: dict[str, str]) -> dict[str, str]:
    # Direct gh subprocesses may use an explicitly supplied GH_TOKEN.
    # process_environment() strips all token variables before launching agents,
    # so only the private token file can feed their Git helper.
    token = env.get("GH_TOKEN") or _load_stored_token()
    if not token:
        return env
    try:
        count = max(0, min(100, int(env.get("GIT_CONFIG_COUNT", "0"))))
    except ValueError:
        count = 0
    env[f"GIT_CONFIG_KEY_{count}"] = "credential.helper"
    env[f"GIT_CONFIG_VALUE_{count}"] = "!" + shlex.quote(str(_git_helper_path()))
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    return env


def process_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for orchestrator children; do not expose the stored PAT in env."""
    env = dict(os.environ)
    if overrides:
        env.update(overrides)
    for name in (
        "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
    ):
        env.pop(name, None)
    return _add_git_credential_helper(env)


def _run(args: list[str], *, timeout: int = DEFAULT_TIMEOUT,
         cwd: Path | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    try:
        child_env = _command_env(env)
        process = subprocess.run(
            args, cwd=str(cwd) if cwd else None,
            env=_add_git_credential_helper(child_env),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise GitHubHostError("Команда gh не найдена. Установи GitHub CLI.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitHubHostError(f"Команда gh не завершилась за {timeout} с.") from exc
    stdout = (process.stdout or "")[:MAX_OUTPUT_BYTES]
    stderr = (process.stderr or "")[:MAX_OUTPUT_BYTES]
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def save_api_token(token: str) -> str:
    """Validate a PAT against GitHub, then store it privately for gh API calls.

    The token is supplied only through the child process environment (GH_TOKEN),
    never argv, stdout/stderr, the project registry, or the Telegram inbox.
    """
    value = token.strip() if isinstance(token, str) else ""
    if not GITHUB_TOKEN_RE.fullmatch(value):
        raise GitHubHostError(
            "Ожидается GitHub token формата ghp_… или github_pat_… (без пробелов)."
        )
    executable = gh_path()
    if executable is None:
        raise GitHubHostError("GitHub CLI (gh) не установлен. Установи его в Termux: pkg install gh.")
    process = _run(
        [executable, "api", "user", "--jq", ".login"],
        timeout=30,
        env={"GH_TOKEN": value},
    )
    login = (process.stdout or "").strip()
    if process.returncode != 0 or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
        raise GitHubHostError(
            "GitHub отклонил токен или у него нет доступа к профилю. Проверь токен и его срок действия."
        )

    path = token_path()
    config_base = Path(os.environ.get(
        "XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    parent = path.parent
    if config_base.is_symlink() or parent.is_symlink() or path.is_symlink():
        raise GitHubHostError("Путь хранения GitHub API-токена содержит symlink.")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".github-token-", dir=str(parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return login


def has_api_token() -> bool:
    """Return a boolean only; never expose token contents."""
    try:
        return bool(os.environ.get("GH_TOKEN") or _load_stored_token())
    except GitHubHostError:
        return False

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
    if not authorized and (os.environ.get("GH_TOKEN") or has_api_token()):
        # gh auth status wording varies between CLI releases; verify the token
        # independently through the authenticated GitHub user endpoint.
        api = _run(["gh", "api", "user", "--jq", ".login"], timeout=30)
        candidate = (api.stdout or "").strip()
        if api.returncode == 0 and re.fullmatch(r"[A-Za-z0-9-]{1,39}", candidate):
            login, authorized = candidate, True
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
