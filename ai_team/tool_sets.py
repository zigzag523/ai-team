#!/usr/bin/env python3
"""Incremental tool sets A–G for the Agent Tool Runtime.

Stages (each registered with tests, added incrementally):
  A repo research:   repo_list_dir, repo_read_file
  B search:          repo_search
  C git status:      git_status, git_diff
  D worktree edits:  write_file
  E tests/health:    run_check
  F git write:       git_create_branch, git_commit, git_push, gh_pr_create
  G task management: task_create, task_status

There is deliberately NO universal run_shell: stage E/F execute only
allowlisted argv sequences through the controlled executor below, with
sanitized environment, cwd inside the granted root, timeouts and output caps.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from ai_team.tool_runtime import (
    PermissionPolicy,
    ToolContext,
    ToolRegistry,
    ToolRuntimeError,
    ToolSpec,
)

DEFAULT_RUN_TIMEOUT = 600
MAX_CHECK_OUTPUT = 6_000
MAX_FILE_BYTES = 200_000
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,79}$")
SEARCH_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__",
                    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
                    ".next", ".nuxt", ".output", "dist", "build", "coverage"}

# Keep measurement keys (TOKEN_COUNT etc.) but drop credentials whose names
# end in a secret marker, including generic *_KEY names such as
# AZURE_STORAGE_ACCOUNT_KEY that the old token/secret regex missed.
_SENSITIVE_ENV_SUFFIX = re.compile(
    r"(?:_TOKEN|_SECRET|_PASSWORD|_PASSWD|_CREDENTIAL|_API_KEY|_APIKEY|"
    r"_ACCESS_KEY|_PRIVATE_KEY|_AUTH_TOKEN|_CLIENT_SECRET|_SESSION_COOKIE|"
    r"_ACCOUNT_KEY|_STORAGE_KEY|_KEY)$",
    re.IGNORECASE,
)
_SENSITIVE_ENV_EXACT = frozenset({
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "APIKEY",
    "ACCESS_KEY", "PRIVATE_KEY", "AUTH_TOKEN", "CLIENT_SECRET",
    "SESSION_COOKIE", "CREDENTIAL",
})
_SAFE_ENV_KEYS = frozenset({
    "TOKEN_COUNT", "TOKENS", "INPUT_TOKENS", "OUTPUT_TOKENS", "TOTAL_TOKENS",
    "TOKEN_USAGE", "TOKEN_BUDGET", "MAX_TOKENS", "MAX_OUTPUT_TOKENS",
})
_URL_ENV_KEYS = frozenset({
    "DATABASE_URL", "DATABASE_URI", "POSTGRES_URL", "POSTGRES_URI",
    "MYSQL_URL", "MARIADB_URL", "REDIS_URL", "REDIS_URI", "MONGO_URL",
    "MONGO_URI", "MONGODB_URI", "ELASTICSEARCH_URL", "CONNECTION_STRING",
    "S3_URL",
})
_USERINFO_IN_URL = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_STRONG_VALUE_SECRET = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{25,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{15,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY|"
    r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}|"
    r"://[^/\s:@]+:[^/\s@]+@)"
)


def _sanitize_env(env: Mapping[str, str]) -> dict[str, str]:
    """Remove credentials from the child environment, preserving measurements."""
    clean: dict[str, str] = {}
    for key, value in env.items():
        upper = key.upper()
        if upper in _SAFE_ENV_KEYS:
            clean[key] = value
            continue
        # Any credentialed URL in the environment is sensitive regardless of
        # the variable name; keep only explicitly safe measurement keys above.
        if _USERINFO_IN_URL.search(value):
            continue
        if _STRONG_VALUE_SECRET.search(value):
            continue
        if upper in _URL_ENV_KEYS and _USERINFO_IN_URL.search(value):
            continue
        if upper in _SENSITIVE_ENV_EXACT or _SENSITIVE_ENV_SUFFIX.search(key):
            continue
        clean[key] = value
    return clean


def _install_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _safe_resolve(root: Path, relative: str) -> Path:
    """Resolve a repo-relative path; reject escapes and .git internals."""
    if not isinstance(relative, str) or not relative.strip():
        raise ToolRuntimeError("Пустой путь.")
    if relative.startswith(("/", "~")) or ".." in Path(relative).parts:
        raise ToolRuntimeError("Путь должен быть относительным и без '..'.")
    root = Path(root).resolve()
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise ToolRuntimeError("Путь выходит за пределы репозитория.")
    relative_to_root = target.relative_to(root)
    if relative_to_root.parts and relative_to_root.parts[0] == ".git":
        raise ToolRuntimeError("Доступ к .git запрещён.")
    return target


def _run_controlled(argv: Sequence[str], cwd: Path, timeout: int) -> tuple[int, str]:
    """Allowlisted argv execution: no shell, sanitized env, capped output."""
    env = _sanitize_env(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    install_root = str(_install_root())
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (install_root + os.pathsep + existing) if existing else install_root
    try:
        process = subprocess.run(
            list(argv), cwd=str(cwd), env=env, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, f"Команда не завершилась за {timeout} с."
    except OSError as exc:
        return 127, f"Не удалось запустить команду: {type(exc).__name__}"
    output = (process.stdout or "") + (
        ("\n--- stderr ---\n" + process.stderr) if process.stderr else "")
    if len(output) > MAX_CHECK_OUTPUT:
        output = output[:MAX_CHECK_OUTPUT] + "\n…[вывод обрезан]"
    return process.returncode, output.strip()


# ── Stage A: research / read ───────────────────────────────────────────

def _repo_list_dir(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    target = _safe_resolve(ctx.root, args.get("path") or ".")
    if not target.is_dir():
        raise ToolRuntimeError("Каталог не найден.")
    entries = []
    for item in sorted(target.iterdir(), key=lambda p: p.name)[:200]:
        kind = "dir" if item.is_dir() else "file"
        size = item.stat().st_size if item.is_file() else None
        entries.append({"name": item.name, "kind": kind, "bytes": size})
    return {"path": args.get("path") or ".", "entries": entries}


def _repo_read_file(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    target = _safe_resolve(ctx.root, args["path"])
    if not target.is_file():
        raise ToolRuntimeError("Файл не найден.")
    if target.stat().st_size > MAX_FILE_BYTES:
        raise ToolRuntimeError(f"Файл больше {MAX_FILE_BYTES} байт.")
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ToolRuntimeError("Файл не является UTF-8 текстом.") from exc
    offset = int(args.get("offset_lines") or 0)
    limit = int(args.get("limit_lines") or 400)
    lines = text.splitlines()
    window = lines[offset:offset + limit]
    return {"path": args["path"], "total_lines": len(lines),
            "offset": offset, "content": "\n".join(window)}


# ── Stage B: search ────────────────────────────────────────────────────

def _repo_search(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    query = args["query"]
    glob = args.get("glob") or ""
    root = Path(ctx.root).resolve()
    hits: list[dict[str, Any]] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SEARCH_SKIP_DIRS]
        for name in filenames:
            if len(hits) >= 100 or scanned >= 4000:
                break
            scanned += 1
            if glob and not Path(name).match(glob):
                continue
            path = Path(dirpath) / name
            try:
                if path.stat().st_size > 200_000:
                    continue
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for number, line in enumerate(content.splitlines(), 1):
                if query in line:
                    hits.append({
                        "path": str(path.relative_to(root)),
                        "line": number,
                        "text": line.strip()[:240],
                    })
                    break
            if len(hits) >= 100:
                break
    return {"query": query, "hits": hits, "scanned": scanned}


# ── Stage C: git status (read) ─────────────────────────────────────────

def _git(root: Path, args: Sequence[str], timeout: int = 60) -> tuple[int, str]:
    return _run_controlled(["git", *args], root, timeout)


def _git_status(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    code, branch = _git(ctx.root, ["rev-parse", "--abbrev-ref", "HEAD"])
    if code != 0:
        raise ToolRuntimeError("Не удалось определить ветку git.")
    _, changes = _git(ctx.root, ["status", "--porcelain"])
    return {"branch": branch.strip(),
            "changes": [line for line in changes.splitlines() if line.strip()][:80]}


def _git_diff(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    staged = bool(args.get("staged"))
    argv = ["diff", "--cached"] if staged else ["diff"]
    code, output = _git(ctx.root, argv)
    if code != 0:
        raise ToolRuntimeError("git diff завершился с ошибкой.")
    if len(output) > 12_000:
        output = output[:12_000] + "\n…[diff обрезан]"
    return {"staged": staged, "diff": output}


# ── Stage D: worktree edits ────────────────────────────────────────────

def _write_file(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    target = _safe_resolve(ctx.root, args["path"])
    content = args["content"]
    mode = args.get("mode", "create_only")
    if target.exists() and mode == "create_only":
        raise ToolRuntimeError("Файл уже существует (mode=create_only).")
    if target.exists() and target.is_symlink():
        raise ToolRuntimeError("Запись в symlink запрещена.")
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ToolRuntimeError(f"Контент больше {MAX_FILE_BYTES} байт.")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".tool-", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return {"path": args["path"], "bytes": len(content.encode("utf-8")),
            "mode": mode}


# ── Stage E: tests / health (controlled executor) ──────────────────────

def _run_check(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    check = args["check"]
    if check == "health":
        script = _install_root() / "scripts" / "health_check.py"
        if not script.is_file():
            raise ToolRuntimeError("scripts/health_check.py не найден.")
        argv = [sys.executable, str(script)]
        timeout = 180
    elif check == "pytest":
        argv = [sys.executable, "-m", "pytest", "-q"]
        target = args.get("target")
        if target:
            resolved = _safe_resolve(ctx.root, target)
            if not str(resolved).startswith(str(Path(ctx.root).resolve())):
                raise ToolRuntimeError("target вне репозитория.")
            argv.append(str(resolved))
        timeout = DEFAULT_RUN_TIMEOUT
    else:
        raise ToolRuntimeError(f"Неизвестная проверка: {check}")
    code, output = _run_controlled(argv, Path(ctx.root), timeout)
    return {"check": check, "exit_code": code, "output": output}


# ── Stage F: git write (CONTROLLED_GIT, grant-scoped) ──────────────────

def _git_create_branch(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    name = args["name"]
    if not BRANCH_RE.fullmatch(name) or ".." in name or name.startswith("-"):
        raise ToolRuntimeError("Недопустимое имя ветки.")
    code, output = _git(ctx.root, ["switch", "-c", name])
    if code != 0:
        raise ToolRuntimeError(f"git switch -c: {output[:300]}")
    return {"branch": name}


def _git_commit(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    paths = args["paths"]
    message = args["message"]
    resolved_paths = []
    for item in paths:
        target = _safe_resolve(ctx.root, item)
        resolved_paths.append(str(target.relative_to(Path(ctx.root).resolve())))
    if not resolved_paths:
        raise ToolRuntimeError("Список путей пуст.")
    code, output = _git(ctx.root, ["add", "--", *resolved_paths])
    if code != 0:
        raise ToolRuntimeError(f"git add: {output[:300]}")
    code, output = _git(ctx.root,
                        ["commit", "-m", message, "--", *resolved_paths], timeout=120)
    if code != 0:
        raise ToolRuntimeError(f"git commit: {output[:400]}")
    _, head = _git(ctx.root, ["log", "-1", "--format=%h %s"])
    return {"committed": True, "head": head.strip(), "paths": resolved_paths}


_PROTECTED_PUSH_BRANCHES = frozenset({"main", "master"})


def _push_target_is_protected(branch: str) -> bool:
    """True when the push ref could update a protected default branch.

    Handles the forms a model might try: plain names (``main``), refspecs
    (``refs/heads/main``) and remote-prefixed refs (``origin/main``).
    Task branches like ``ai-team/task-<id>`` or ``feature/main`` are fine —
    they push to themselves, not to the default branch.
    """
    normalized = branch.lower()
    for prefix in ("refs/heads/", "heads/"):
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix):]
            break
    for remote in ("origin/", "upstream/"):
        if normalized.startswith(remote):
            normalized = normalized[len(remote):]
            break
    return normalized in _PROTECTED_PUSH_BRANCHES


def _git_push(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    branch = args["branch"]
    if not BRANCH_RE.fullmatch(branch) or ".." in branch:
        raise ToolRuntimeError("Недопустимое имя ветки.")
    if _push_target_is_protected(branch):
        raise ToolRuntimeError(
            f"Пуш ветки '{branch}' запрещён: защищённые ветки (main/master) "
            "не обновляются напрямую — пушай ветку задачи и создавай PR.")
    code, output = _git(ctx.root, ["push", "origin", branch], timeout=300)
    if code != 0:
        raise ToolRuntimeError(f"git push: {output[:400]}")
    return {"pushed": branch}


def _gh_pr_create(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    argv = ["gh", "pr", "create",
            "--title", args["title"],
            "--body", args.get("body") or "",
            "--base", args["base"]]
    code, output = _run_controlled(argv, Path(ctx.root), 180)
    if code != 0:
        raise ToolRuntimeError(f"gh pr create: {output[:400]}")
    url = next((line.strip() for line in output.splitlines()
                if line.strip().startswith("https://")), None)
    return {"created": True, "url": url}


# ── Stage G: task management ───────────────────────────────────────────

def _task_create(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    from ai_team.task_store import TaskStore
    store = TaskStore(ctx.root)
    task = store.create(
        title=args["title"],
        request=args.get("request") or args["title"],
        baseline_paths=[],
    )
    return {"task_id": task["id"], "title": task["title"],
            "status": task["status"]}


def _task_status(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    from ai_team.task_store import TaskStore
    items = TaskStore(ctx.root).list()
    task_id = args.get("task_id")
    if task_id:
        task = next((item for item in items if item.get("id") == task_id), None)
        if task is None:
            raise ToolRuntimeError(f"Задача {task_id} не найдена.")
        return {"task": {key: task.get(key) for key in
                        ("id", "title", "status", "stage", "updated_at")}}
    return {"count": len(items),
            "tasks": [{key: item.get(key) for key in ("id", "title", "status")}
                      for item in items[:50]]}


def _task_attachments(args: Mapping[str, Any], ctx: ToolContext) -> Any:
    """Attachment metadata of a task; image bytes only as bounded data URIs."""
    from ai_team import attachments as attachment_store
    from ai_team.task_store import TaskStore

    task_id = str(args.get("task_id") or ctx.task_id or "").strip()
    if not task_id:
        raise ToolRuntimeError("Не указана задача для просмотра вложений.")
    item = TaskStore(ctx.root).load(task_id)
    records = item.get("attachments") or []
    entries: list[dict[str, Any]] = []
    total_bytes = 0
    data_uri_budget = 2_000_000  # keep tool output bounded
    for record in records:
        attachment_id = record.get("id")
        if not isinstance(attachment_id, str):
            continue
        entry = {
            "id": attachment_id,
            "mime": record.get("mime"),
            "bytes": record.get("bytes"),
            "sha256": record.get("sha256"),
            "path": str(attachment_store.attachment_file(
                ctx.root, task_id, attachment_id)),
        }
        size = record.get("bytes") if isinstance(record.get("bytes"), int) else 0
        if total_bytes + size <= data_uri_budget:
            try:
                part = attachment_store.image_part(ctx.root, task_id, attachment_id)
                entry["image_data_uri"] = part["image_url"]["url"]
                total_bytes += size
            except attachment_store.AttachmentError:
                entry["image_data_uri"] = None
        else:
            entry["image_data_uri"] = None
        entries.append(entry)
    notes = str(item.get("vision_notes") or "")
    return {
        "task_id": task_id,
        "count": len(entries),
        "attachments": entries,
        "vision_notes": notes[:4000] or None,
        "note": "image_data_uri omitted when over the size budget; use path.",
    }


# ── Registry assembly ──────────────────────────────────────────────────

def build_default_registry() -> ToolRegistry:
    registry = ToolRegistry()
    specs = [
        # Stage A — repo research/read
        ToolSpec("repo_list_dir", "Список файлов и каталогов в репозитории.",
                 {"type": "object", "properties": {
                     "path": {"type": "string", "maxLength": 400}},
                  "additionalProperties": False},
                 "READ_ONLY", False, "A", _repo_list_dir, timeout_seconds=15),
        ToolSpec("repo_read_file", "Прочитать текстовый файл репозитория.",
                 {"type": "object", "properties": {
                     "path": {"type": "string", "maxLength": 400},
                     "offset_lines": {"type": "integer", "minimum": 0,
                                      "maximum": 100000},
                     "limit_lines": {"type": "integer", "minimum": 1,
                                     "maximum": 1000}},
                  "required": ["path"], "additionalProperties": False},
                 "READ_ONLY", False, "A", _repo_read_file, timeout_seconds=15),
        # Stage B — search
        ToolSpec("repo_search", "Поиск подстроки в файлах репозитория.",
                 {"type": "object", "properties": {
                     "query": {"type": "string", "minLength": 1,
                               "maxLength": 200},
                     "glob": {"type": "string", "maxLength": 100}},
                  "required": ["query"], "additionalProperties": False},
                 "READ_ONLY", False, "B", _repo_search, timeout_seconds=30),
        # Stage C — git status (read)
        ToolSpec("git_status", "Текущая ветка и список локальных изменений git.",
                 {"type": "object", "properties": {},
                  "additionalProperties": False},
                 "READ_ONLY", False, "C", _git_status, timeout_seconds=30),
        ToolSpec("git_diff", "Показать git diff (рабочее дерево или staged).",
                 {"type": "object", "properties": {
                     "staged": {"type": "boolean"}},
                  "additionalProperties": False},
                 "READ_ONLY", False, "C", _git_diff, timeout_seconds=30),
        # Stage D — worktree edits
        ToolSpec("write_file", "Атомарно записать файл в рабочее дерево.",
                 {"type": "object", "properties": {
                     "path": {"type": "string", "minLength": 1, "maxLength": 400},
                     "content": {"type": "string", "maxLength": 200000},
                     "mode": {"type": "string",
                              "enum": ["create_only", "overwrite"]}},
                  "required": ["path", "content"],
                  "additionalProperties": False},
                 "SAFE_LOCAL_WRITE", True, "D", _write_file, timeout_seconds=15),
        # Stage E — tests/health via controlled executor
        ToolSpec("run_check", "Запустить локальную проверку (health или pytest).",
                 {"type": "object", "properties": {
                     "check": {"type": "string", "enum": ["health", "pytest"]},
                     "target": {"type": "string", "maxLength": 400}},
                  "required": ["check"], "additionalProperties": False},
                 "SAFE_LOCAL_WRITE", False, "E", _run_check,
                 timeout_seconds=660),
        # Stage F — git write (grant-scoped)
        ToolSpec("git_create_branch", "Создать и переключиться на новую ветку.",
                 {"type": "object", "properties": {
                     "name": {"type": "string", "minLength": 1, "maxLength": 80,
                              "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/-]*$"}},
                  "required": ["name"], "additionalProperties": False},
                 "CONTROLLED_GIT", True, "F", _git_create_branch,
                 timeout_seconds=60),
        ToolSpec("git_commit", "Закоммитить указанные пути (без add -A).",
                 {"type": "object", "properties": {
                     "paths": {"type": "array", "items": {"type": "string",
                                                          "maxLength": 400},
                               "minItems": 1, "maxItems": 50},
                     "message": {"type": "string", "minLength": 1,
                                 "maxLength": 2000}},
                  "required": ["paths", "message"],
                  "additionalProperties": False},
                 "CONTROLLED_GIT", True, "F", _git_commit, timeout_seconds=180),
        ToolSpec("git_push", "git push origin <branch> (без force).",
                 {"type": "object", "properties": {
                     "branch": {"type": "string", "minLength": 1, "maxLength": 80,
                                "pattern": r"^[A-Za-z0-9][A-Za-z0-9._/-]*$"}},
                  "required": ["branch"], "additionalProperties": False},
                 "CONTROLLED_GIT", True, "F", _git_push, timeout_seconds=330),
        ToolSpec("gh_pr_create", "Создать PR через gh (base — целевая ветка).",
                 {"type": "object", "properties": {
                     "title": {"type": "string", "minLength": 1, "maxLength": 200},
                     "body": {"type": "string", "maxLength": 8000},
                     "base": {"type": "string", "minLength": 1, "maxLength": 100}},
                  "required": ["title", "base"], "additionalProperties": False},
                 "CONTROLLED_GIT", True, "F", _gh_pr_create, timeout_seconds=210),
        # Stage G — task management
        ToolSpec("task_create", "Создать задачу в TaskStore текущего проекта.",
                 {"type": "object", "properties": {
                     "title": {"type": "string", "minLength": 1, "maxLength": 200},
                     "request": {"type": "string", "maxLength": 40000}},
                  "required": ["title"], "additionalProperties": False},
                 "SAFE_LOCAL_WRITE", True, "G", _task_create,
                 timeout_seconds=15),
        ToolSpec("task_status", "Состояние задач проекта (одной или списка).",
                 {"type": "object", "properties": {
                     "task_id": {"type": "string", "maxLength": 64}},
                  "additionalProperties": False},
                 "READ_ONLY", False, "G", _task_status, timeout_seconds=15),
        ToolSpec("task_attachments",
                 "Вложения изображений задачи: метаданные, путь, vision-заметки.",
                 {"type": "object", "properties": {
                     "task_id": {"type": "string", "maxLength": 64}},
                  "additionalProperties": False},
                 "READ_ONLY", False, "G", _task_attachments, timeout_seconds=15),
    ]
    for spec in specs:
        registry.register(spec)
    return registry


# ── Role policies ──────────────────────────────────────────────────────

_ROLE_STAGES: dict[str, tuple[str, ...]] = {
    "planner": ("A", "B", "C", "G"),
    "project_analyst": ("A", "B", "C"),
    "bug_analyst": ("A", "B", "C"),
    # AUTONOMOUS QUALITY ENGINE: the independent Tester never gets stage D
    # (project file writes) — read/search/git-status + allowed checks only.
    "tester": ("A", "B", "C", "E", "G"),
    "reviewer": ("A", "B", "C", "E"),
    "coder": ("A", "B", "C", "D", "E", "F", "G"),
    "general": ("A", "B", "C", "G"),
}
_ROLE_TIERS: dict[str, tuple[str, ...]] = {
    "planner": ("READ_ONLY", "SAFE_LOCAL_WRITE"),
    "project_analyst": ("READ_ONLY",),
    "bug_analyst": ("READ_ONLY",),
    "tester": ("READ_ONLY", "SAFE_LOCAL_WRITE"),
    "reviewer": ("READ_ONLY", "SAFE_LOCAL_WRITE"),
    "coder": ("READ_ONLY", "SAFE_LOCAL_WRITE", "CONTROLLED_GIT"),
    "general": ("READ_ONLY", "SAFE_LOCAL_WRITE"),
}


def policy_for_role(role: str, root: Path, *,
                    controlled_git_roots: Sequence[str] = (),
                    safe_write_roots: Sequence[str] = ()) -> PermissionPolicy:
    """Role → tiers/stages; CONTROLLED_GIT additionally needs a root grant."""
    return PermissionPolicy(
        role=role,
        allowed_tiers=_ROLE_TIERS.get(role, ("READ_ONLY",)),
        allowed_stages=_ROLE_STAGES.get(role, ("A", "B", "C")),
        controlled_git_roots=tuple(controlled_git_roots),
        safe_write_roots=tuple(safe_write_roots or (str(root),)),
    )
