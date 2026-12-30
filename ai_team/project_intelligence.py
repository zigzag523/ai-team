"""Deterministic, read-only project discovery for AI TEAM.

The index stores metadata only: paths, sizes, language counts, import edges and
heuristic diagnostics. It never persists source text, environment files, or secrets.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
import tomllib
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_MAX_FILES = 5000
MAX_DIRECTORIES = 10_000
MAX_TOTAL_SOURCE_BYTES = 32 * 1024 * 1024
MAX_SOURCE_BYTES = 400_000
MAX_MANIFEST_BYTES = 1_000_000
MAX_PROFILE_PATHS = 1200
CONTEXT_VERSION = 2
MAX_PROFILE_FILES = 2_500
MAX_PROFILE_CONTEXT_CHARS = 12_000
MAX_CONTEXT_FILES = 60
MAX_CONTEXT_SYMBOLS = 12
MAX_CRITICAL_WARNINGS = 40
MAX_WARNING_ITEMS = 80
MAX_STATIC_WARNING_FILES = 120
MAX_STATIC_WARNING_BYTES = 1_500_000
MAX_STATIC_FILE_BYTES = 300_000
MAX_WARNING_DETAIL = 240
STALE_AFTER_DAYS = 180
INDEX_CACHE_SCHEMA_VERSION = 1
MAX_INDEX_CACHE_BYTES = 8 * 1024 * 1024
MAX_INDEX_CACHE_FILES = 20_000
SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", ".harness", "venv", "env", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".nox", ".idea", ".vscode", "site-packages", "dist",
    "build", "target", "coverage", "htmlcov", ".next", ".nuxt",
    ".turbo", ".cache", "secret_store", "private_logs", "cookies",
    "sessions", "logs",
}
PROTECTED_NAMES = {
    "credentials.json", "credential.json", "secrets.json", "secret.json",
    "auth.json", "session.json", "sessions.json", "cookies.txt",
    "id_rsa", "id_ed25519", "known_hosts", "authorized_keys",
    "assistant.db", "database.db",
}
SAFE_SUFFIXES = {
    ".py", ".pyi", ".md", ".rst", ".txt", ".toml", ".ini", ".cfg",
    ".yaml", ".yml", ".json", ".js", ".jsx", ".ts", ".tsx", ".mjs",
    ".cjs", ".html", ".css", ".scss", ".sql", ".go", ".rs", ".java",
    ".kt", ".swift", ".rb", ".php", ".sh", ".bat", ".ps1",
}
LANGUAGES = {
    ".py": "Python", ".pyi": "Python", ".js": "JavaScript",
    ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".go": "Go",
    ".rs": "Rust", ".java": "Java", ".kt": "Kotlin",
    ".swift": "Swift", ".rb": "Ruby", ".php": "PHP",
    ".html": "HTML", ".css": "CSS", ".scss": "SCSS", ".sql": "SQL",
    ".sh": "Shell", ".bat": "Windows Batch", ".ps1": "PowerShell",
    ".md": "Markdown", ".rst": "reStructuredText", ".toml": "TOML",
    ".yaml": "YAML", ".yml": "YAML", ".json": "JSON",
}
MANIFESTS = {
    "pyproject.toml", "requirements.txt", "requirements-dev.txt",
    "Pipfile", "Pipfile.lock", "poetry.lock", "uv.lock",
    "setup.py", "setup.cfg", "package.json", "package-lock.json",
    "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "go.mod", "go.sum",
    "Cargo.toml", "Cargo.lock", "Gemfile", "composer.json",
    "pom.xml", "build.gradle", "build.gradle.kts",
}
ENTRYPOINT_NAMES = {
    "main.py", "app.py", "bot.py", "run.py", "manage.py", "server.py",
    "cli.py", "__main__.py", "index.js", "index.ts", "main.js",
    "main.ts", "server.js", "server.ts", "app.js", "app.ts",
}
FRAMEWORK_HINTS = {
    "aiogram": "aiogram (Telegram bot framework)",
    "python-telegram-bot": "python-telegram-bot",
    "telebot": "pyTelegramBotAPI",
    "fastapi": "FastAPI",
    "flask": "Flask",
    "django": "Django",
    "pytest": "pytest",
    "sqlalchemy": "SQLAlchemy",
    "pydantic": "Pydantic",
    "express": "Express",
    "telegraf": "Telegraf (Telegram bot framework)",
    "grammy": "grammY (Telegram bot framework)",
    "react": "React",
    "next": "Next.js",
    "vue": "Vue",
    "playerokapi": "Playerok API client",
    "telegram": "Telegram Bot API client",
    "telethon": "Telegram client framework",
    "discord": "Discord bot/client library",
    "aiohttp": "aiohttp async HTTP client",
    "httpx": "HTTPX client",
    "requests": "Requests HTTP client",
    "asyncpg": "PostgreSQL async driver",
    "aiosqlite": "SQLite async driver",
    "redis": "Redis client",
    "celery": "Celery task queue",
    "apscheduler": "APScheduler",
}


def _safe_label(value: str, limit: int = 180) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "?", str(value))
    return value[:limit]


def _is_protected(relative: str) -> bool:
    normalized = relative.replace("\\", "/").strip("/").lower()
    parts = normalized.split("/")
    name = parts[-1] if parts else normalized
    if name.startswith(".env") or name.endswith(".env") or ".env." in name:
        return True
    if name in PROTECTED_NAMES:
        return True
    if any(x in name for x in ("credential", "secret", "token", "cookie", "private_key")):
        return True
    if any(part in {"secret_store", "private_logs", "cookies", "sessions"} for part in parts):
        return True
    if name.endswith((".db", ".sqlite", ".sqlite3", ".log", ".pem", ".key", ".p12", ".pfx")):
        return True
    if re.search(r"\.sqlite[^/]*$", name):
        return True
    return False


def _module_name(relative: str) -> str | None:
    path = Path(relative)
    if path.suffix != ".py":
        return None
    parts = list(path.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(re.fullmatch(r"[A-Za-z_]\w*", part) for part in parts):
        return None
    return ".".join(parts)


def _python_imports(source: str, current_module: str, is_package: bool = False) -> tuple[list[str], list[str], int, int]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return [], [], 0, 0
    imports: set[str] = set()
    symbols: list[str] = []
    functions = 0
    classes = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                package = current_module.split(".") if is_package else current_module.split(".")[:-1]
                remove = max(0, node.level - 1)
                if remove:
                    package = package[:-remove]
                module = ".".join(package + ([module] if module else []))
            if module:
                imports.add(module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions += 1
            if node.col_offset == 0 and len(symbols) < 80:
                symbols.append(f"{node.name}@{node.lineno}")
        elif isinstance(node, ast.ClassDef):
            classes += 1
            if node.col_offset == 0 and len(symbols) < 80:
                symbols.append(f"{node.name}@{node.lineno}")
    return sorted(imports), symbols, functions, classes


def _git_metadata(root: Path) -> dict[str, Any]:
    def run(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), *args],
                text=True, capture_output=True, timeout=5, check=False,
                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    return {
        "branch": _safe_label(run(["branch", "--show-current"]), 120),
        "commit": _safe_label(run(["rev-parse", "--short=12", "HEAD"]), 40),
        "dirty_count": len(run(["status", "--porcelain=v1", "--untracked-files=no"]).splitlines()),
    }


def _manifest_dependencies(root: Path, manifest_paths: set[str]) -> set[str]:
    found: set[str] = set()
    for relative in sorted(manifest_paths):
        if Path(relative).name not in {"pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.cfg", "package.json", "Cargo.toml", "go.mod", "Gemfile", "composer.json"}:
            continue
        path = root / relative
        try:
            if path.is_symlink() or path.stat().st_size > MAX_MANIFEST_BYTES:
                continue
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if Path(relative).name == "package.json":
            try:
                data = json.loads(raw)
                for section in ("dependencies", "devDependencies", "peerDependencies"):
                    values = data.get(section, {}) if isinstance(data, dict) else {}
                    if isinstance(values, dict):
                        found.update(str(k).lower() for k in values if isinstance(k, str))
            except (json.JSONDecodeError, AttributeError):
                pass
        elif Path(relative).name == "pyproject.toml":
            # Parse TOML and retain only normalized package names, never values.
            try:
                data = tomllib.loads(raw)
            except tomllib.TOMLDecodeError:
                data = {}
            project = data.get("project", {}) if isinstance(data, dict) else {}
            values = project.get("dependencies", []) if isinstance(project, dict) else []
            if isinstance(values, list):
                for value in values:
                    if isinstance(value, str):
                        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", value)
                        if match:
                            found.add(match.group(1).lower().replace("_", "-"))
            optional = project.get("optional-dependencies", {}) if isinstance(project, dict) else {}
            if isinstance(optional, dict):
                for group in optional.values():
                    if isinstance(group, list):
                        for value in group:
                            if isinstance(value, str):
                                match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", value)
                                if match:
                                    found.add(match.group(1).lower().replace("_", "-"))
            tool = data.get("tool", {}) if isinstance(data, dict) else {}
            poetry = tool.get("poetry", {}) if isinstance(tool, dict) else {}
            poetry_deps = poetry.get("dependencies", {}) if isinstance(poetry, dict) else {}
            if isinstance(poetry_deps, dict):
                found.update(str(name).lower().replace("_", "-") for name in poetry_deps if name != "python")
        else:
            for line in raw.splitlines():
                match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", line)
                if match:
                    found.add(match.group(1).lower().replace("_", "-"))
    return found

def index_cache_path(root: Path) -> Path:
    """Return the private, per-project cache path; no cache lives in the workspace."""
    return profile_path(root).with_name("project-index-cache.json")


def _file_signature(path: Path) -> list[int]:
    info = path.stat()
    return [int(info.st_size), int(info.st_mtime_ns), int(info.st_ctime_ns), int(getattr(info, "st_ino", 0))]


def _load_analysis_cache(root: Path) -> dict[str, dict[str, Any]]:
    """Load bounded metadata-only AST results. A bad cache is disposable and rebuilt."""
    path = index_cache_path(root)
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        info = path.stat()
        if info.st_size > MAX_INDEX_CACHE_BYTES:
            return {}
        if os.name == "posix" and info.st_mode & 0o077:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    root_id = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:24]
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != INDEX_CACHE_SCHEMA_VERSION
        or payload.get("root_id") != root_id
        or not isinstance(payload.get("files"), dict)
        or len(payload["files"]) > MAX_INDEX_CACHE_FILES
    ):
        return {}

    clean: dict[str, dict[str, Any]] = {}
    for relative, entry in payload["files"].items():
        if (
            not isinstance(relative, str)
            or not relative
            or Path(relative).is_absolute()
            or ".." in Path(relative).parts
            or _is_protected(relative)
            or not isinstance(entry, dict)
        ):
            continue
        signature = entry.get("signature")
        imports = entry.get("imports")
        symbols = entry.get("symbols")
        functions, classes = entry.get("functions"), entry.get("classes")
        main_guard, syntax_error = entry.get("main_guard"), entry.get("syntax_error")
        if (
            not isinstance(signature, list)
            or len(signature) != 4
            or any(type(value) is not int or value < 0 for value in signature)
            or not isinstance(imports, list)
            or len(imports) > 1000
            or any(not isinstance(value, str) or len(value) > 500 for value in imports)
            or not isinstance(symbols, list)
            or len(symbols) > 80
            or any(not isinstance(value, str) or len(value) > 200 for value in symbols)
            or type(functions) is not int
            or type(classes) is not int
            or not 0 <= functions <= 100_000
            or not 0 <= classes <= 100_000
            or not isinstance(main_guard, bool)
            or not isinstance(syntax_error, bool)
        ):
            continue
        clean[relative] = {
            "signature": signature, "imports": imports, "symbols": symbols,
            "functions": functions, "classes": classes,
            "main_guard": main_guard, "syntax_error": syntax_error,
        }
    return clean


def _save_analysis_cache(root: Path, files: dict[str, dict[str, Any]]) -> None:
    """Atomically persist only signatures and AST metadata; cache failures never fail analysis."""
    try:
        path = index_cache_path(root)
        if path.is_symlink() or path.parent.is_symlink() or len(files) > MAX_INDEX_CACHE_FILES:
            return
        root_id = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:24]
        payload = {"schema_version": INDEX_CACHE_SCHEMA_VERSION, "root_id": root_id, "files": files}
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        if len(encoded.encode("utf-8")) > MAX_INDEX_CACHE_BYTES:
            return
        descriptor, temporary = tempfile.mkstemp(prefix=".index-cache-", dir=str(path.parent))
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    except OSError:
        # This is an optimization only; constrained filesystems still get a full scan.
        return


def _analyze_python_source(source: str, module: str, relative: str) -> dict[str, Any]:
    imports, symbols, functions, classes = _python_imports(
        source, module, Path(relative).name == "__init__.py"
    )
    syntax_error = False
    if not symbols and source.strip():
        try:
            ast.parse(source)
        except (SyntaxError, ValueError):
            syntax_error = True
    return {
        "imports": imports, "symbols": symbols[:80],
        "functions": functions, "classes": classes,
        "main_guard": re.search(
            r"""(?m)^\s*if\s+__name__\s*==\s*["']__main__["']\s*:""", source
        ) is not None,
        "syntax_error": syntax_error,
    }

# ---------------------------------------------------------------------------
# Project Intelligence v2: deterministic relevance, critical warnings and a
# budget-aware renderer.  The functions here are pure with respect to the
# profile (plus optional local Project Memory); no LLM or network is involved.
# ---------------------------------------------------------------------------

_SEVERITY_PRIORITY = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_SEVERITY_SCORE = {"critical": 100.0, "high": 70.0, "medium": 40.0, "low": 10.0}
_WARNING_CATEGORIES = frozenset({"constraints", "known_issues", "architecture", "decisions"})
_TEST_TERMS = {
    "test", "tests", "testing", "verify", "verification", "check", "checks",
    "fix", "fixes", "bug", "bugs", "regression", "validate", "validation",
}
_STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "when",
    "what", "your", "tell", "show", "list", "give", "find", "use", "using",
    "need", "needed", "make", "create", "add", "change", "update", "fix",
    "improve", "review", "analyze", "analyse", "проект", "задача", "функция",
    "работа", "добавить", "сделать", "улучшить", "проверить", "посмотреть",
    "покажи", "найди", "файл", "файлы", "код", "кода", "репозитор",
    "репозиторий", "информация", "инфо",
}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_text(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return int(value)


def _as_confidence(value: Any, default: float = 0.6) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(0.0, min(1.0, float(value)))


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", _as_text(value).casefold())
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" .;:,-—–`'\"")


def _token_words(value: Any) -> set[str]:
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", _as_text(value))
    text = re.sub(r"[_\-./\\]+", " ", text)
    return {
        token for token in re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", text.casefold())
        if len(token) >= 3
    }


def _query_tokens(query: Any) -> set[str]:
    if not isinstance(query, str):
        return set()
    return {
        token for token in _token_words(query)
        if token not in _STOP_WORDS
    }


def _warning_text(warning: dict[str, Any]) -> str:
    return _normalize_text(
        " ".join(
            _as_text(warning.get(key))
            for key in ("title", "detail", "content")
        )
    )


def _warning_key(warning: dict[str, Any]) -> str:
    text = _warning_text(warning)
    if len(text) < 40:
        return text + "|" + _as_text(warning.get("kind"))
    return "h:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _timestamp_value(warning: dict[str, Any]) -> datetime | None:
    return _parse_timestamp(
        warning.get("updated_at")
        or warning.get("created_at")
        or warning.get("timestamp")
        or warning.get("date")
    )


def _reference_time(
    profile: dict[str, Any],
    now: datetime | None = None,
) -> datetime:
    """Return a deterministic reference time.

    An explicit ``now`` wins.  Otherwise the latest known timestamp is used,
    never the wall clock, so identical profiles render identically.
    """
    if now is not None:
        parsed = now if isinstance(now, datetime) else _parse_timestamp(now)
        if parsed is not None:
            return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    candidates: list[datetime] = []
    generated = _parse_timestamp(profile.get("generated_at"))
    if generated is not None:
        candidates.append(generated)
    for warning in _items(profile.get("warnings")):
        if isinstance(warning, dict):
            timestamp = _timestamp_value(warning)
            if timestamp is not None:
                candidates.append(timestamp)
    if not candidates:
        for item in _items(profile.get("files")):
            if not isinstance(item, dict):
                continue
            mtime = item.get("mtime")
            if (
                isinstance(mtime, (int, float))
                and not isinstance(mtime, bool)
                and mtime > 0
            ):
                candidates.append(datetime.fromtimestamp(float(mtime), timezone.utc))
    if not candidates:
        return datetime.max.replace(tzinfo=timezone.utc)
    return max(candidates)


def _warning_priority(warning: dict[str, Any]) -> int:
    priority = _as_int(warning.get("priority"), -1)
    if priority >= 0:
        return max(0, min(4, priority))
    return _SEVERITY_PRIORITY.get(str(warning.get("severity") or "medium"), 2)


def _coerce_warning(
    raw: Any,
    fallback: datetime,
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = _as_text(raw.get("title") or raw.get("content") or raw.get("detail")).strip()
    detail = _as_text(raw.get("detail") or raw.get("content")).strip()
    if not title and not detail:
        return None
    title = (title or detail)[:300]
    detail = (detail or title)[:MAX_WARNING_DETAIL]
    kind = _as_text(raw.get("kind") or "unknown")[:120] or "unknown"
    severity = _as_text(raw.get("severity") or "medium").lower()
    if severity not in _SEVERITY_PRIORITY:
        severity = "medium"
    critical = raw.get("critical")
    if not isinstance(critical, bool):
        critical = severity == "critical" or _warning_priority(raw) <= 1
    paths: list[str] = []
    for value in (
        raw.get("path"),
        *(_items(raw.get("paths")) if isinstance(raw.get("paths"), list) else []),
    ):
        if isinstance(value, str) and value and value not in paths:
            paths.append(value[:400])
    updated = _as_text(
        raw.get("updated_at")
        or raw.get("created_at")
        or raw.get("timestamp")
        or raw.get("date")
        or ""
    ).strip()
    if not _parse_timestamp(updated):
        updated = fallback.isoformat(timespec="seconds")
    status = _as_text(raw.get("status") or "verified").strip() or "verified"
    confidence = _as_confidence(raw.get("confidence"), 0.6)
    reliability = _as_text(raw.get("reliability") or "").lower()
    if reliability not in {"high", "medium", "low"}:
        reliability = "high" if confidence >= 0.9 else "medium" if confidence >= 0.7 else "low"
    reasons = [
        _as_text(item)[:120] for item in _items(raw.get("reasons"))
        if isinstance(item, str)
    ][:8]
    if not reasons:
        reasons = ["warning"]
    key_text = _warning_text({
        "title": title, "detail": detail, "kind": kind,
    })
    warning_id = _as_text(raw.get("id") or "").strip()
    if not warning_id or len(warning_id) > 120:
        warning_id = "w_" + hashlib.sha256(
            f"{kind}\x00{key_text}".encode("utf-8")
        ).hexdigest()[:24]
    return {
        "id": warning_id[:120],
        "kind": kind,
        "severity": severity,
        "priority": max(0, min(4, _warning_priority(raw))),
        "critical": bool(critical),
        "title": title[:300],
        "detail": detail,
        "path": paths[0] if paths else None,
        "paths": paths[:20],
        "line": _as_int(raw.get("line"), 0),
        "source": _as_text(raw.get("source") or "profile")[:300] or "profile",
        "status": status[:120],
        "confidence": confidence,
        "updated_at": updated,
        "reliability": reliability,
        "reasons": reasons,
        "stale": raw.get("stale") is True,
    }


def _dedupe_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for warning in warnings:
        key = _warning_key(warning)
        if key not in by_key:
            by_key[key] = warning
            order.append(key)
            continue
        existing = by_key[key]
        for path in [warning.get("path"), *(_items(warning.get("paths")))]:
            if isinstance(path, str) and path and path not in existing.setdefault("paths", []):
                existing["paths"].append(path)
        if (
            (
                1 if warning.get("critical") else 0,
                _warning_priority(warning),
                _timestamp_value(warning) or datetime.min.replace(tzinfo=timezone.utc),
                _as_confidence(warning.get("confidence"), 0.6),
            )
            > (
                1 if existing.get("critical") else 0,
                _warning_priority(existing),
                _timestamp_value(existing) or datetime.min.replace(tzinfo=timezone.utc),
                _as_confidence(existing.get("confidence"), 0.6),
            )
        ):
            for field in (
                "title", "detail", "kind", "severity", "priority", "critical",
                "status", "confidence", "updated_at", "source", "reliability",
                "reasons", "line",
            ):
                existing[field] = warning.get(field, existing.get(field))
    return [by_key[key] for key in order]


# Words allowed between a negation and the keyword it negates: copulas/modals,
# determiners and emphasising adverbs ("not a blocker", "не является
# блокером", "совсем не критичный"). A content word in between means the
# negation does not apply to this keyword ("not only a blocker").
_NEGATION_GAP_WORDS = (
    r"becomes?|became|being|been|be|will|would|shall|should|could|can|"
    r"may|might|seems?|appears?|"
    r"является|будут|будет|быть|был|была|было|были|считается|выступает|"
    r"становится|окажется|"
    r"really|actually|literally|definitely|certainly|seemingly|apparently|"
    r"possibly|perhaps|maybe|весьма|довольно|совсем|совершенно|"
    r"действительно|вероятно|скорее"
)
_NEGATION_GAP_DETERMINERS = (
    r"a|an|the|этот|эта|это|этого|этому|эти|этих|этим|"
    r"тот|такая|такое|такие|того|тому|тем|такой|такого|такому|таким"
)
_NEGATION_GAP = (
    rf"(?:(?:{_NEGATION_GAP_WORDS})\s+)*(?:(?:{_NEGATION_GAP_DETERMINERS})\s+)*"
)

# Negation AFTER the keyword: "потери данных нет", "data loss does not
# occur". The gap may contain only function words/genitives ("и данных",
# "ь") before the negation, so an affirmed defect with a later negation
# ("потери возможны, но не критичны") stays critical.
_POST_NEG_NOUN_GAP = (
    r"(?:(?:и|а|в|тех|этих|этого|эти|это|данных|данные|data|the|a|an|ь|ей)\s+){0,4}"
)
_POST_NEGATION = re.compile(
    rf"^\s*{_POST_NEG_NOUN_GAP}"
    r"(?:"
    r"нет\b"
    r"|не\s+(?:имеет|имеется|было|будет|существует|означает|является|"
    r"получится|возникает|происходит|допускается)\b"
    r"|(?:is|are|was|were|be|been|being|does|do|did|can|could|will|would)[ \t]+not(?![A-Za-z0-9_])(?![ \t]*(?:the[ \t]+)?(?:only|sole)(?![A-Za-z0-9_]))(?![ \t]*(?:yet[ \t]+)?(?:fixed|fixed[ ]+up|resolved|addressed|patched|mitigated|remediated|repaired|closed|done)(?![A-Za-z0-9_]))"
    r")",
    re.I,
)


def _has_unnegated(text: str, patterns: tuple[str, ...]) -> bool:
    """True if a pattern matches without a negation before or after it.

    Doc lines say things like "review не блокирует мерж", "режим не сломан",
    "this is not a blocker", "не является блокером" or "потери данных нет";
    a negated keyword describes an absence, not a blocker or a defect, so it
    must not raise the severity. The negation may be separated from the
    keyword by a copula/modal, a determiner or an adverb, but not by a
    content word.
    """
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            window = text[max(0, match.start() - 60):match.start()]
            if re.search(
                rf"(?:^|\s)(?:не|нет|без|not|no|never)\s+{_NEGATION_GAP}$",
                window,
                re.I,
            ):
                continue
            after = text[match.end():match.end() + 40]
            if _POST_NEGATION.match(after):
                continue
            return True
    return False


def _classify_warning_text(
    text: str,
    category: str = "file",
) -> tuple[str, str, bool, list[str]]:
    lower = text.casefold()

    def has(*patterns: str) -> bool:
        return any(re.search(pattern, lower) for pattern in patterns)

    prohibition = has(
        r"\bdo not\b", r"\bdon't\b", r"\bmust not\b", r"\bnever\b",
        r"\bне\s+льзя\b", r"\bзапрещ", r"\bне\s+допуск", r"\bне\s+использ",
        r"\bне\s+примен", r"\bтолько\s+разреш", r"\bтребует\s+использ",
        r"\brequired\b", r"\bconstraint", r"\bогранич",
        r"\bникогда\s+не\b",
        r"\bне\s+(?:меня|измен|удал|добав|пуш|мерж|подключ|копир|"
        r"перенос|отключ|включ|перезапуск|переписыв)\w*\b",
    )
    security = has(
        r"\bsecret", r"\btoken", r"\bpassword", r"\bpasswd", r"\bcredential",
        r"\bsecurity\b", r"\bопасн", r"\bсекрет", r"\bтокен", r"\bпарол",
        r"\bкреденшл", r"\bуязвим", r"\bvulnerab",
    )
    migration = has(
        r"\bmigration", r"\bмиграц", r"\brollback", r"\bсхема\s*бд",
        r"\bdatabase\s+migration",
    )
    incompatibility = has(
        r"\bincompat", r"\bbreaking\s+change", r"\bdeprecated", r"\bустарев",
        r"\bнесовместим", r"\bremoved\b", r"\bудал",
    )
    # "блокер" (blocker) is a defect; "блокировка/блокирует" (lock/blocking) is not.
    critical_defect = _has_unnegated(
        lower,
        (
            r"\bcritical\b", r"\bкритич", r"\bblocker", r"\bблокер",
            r"\bdata\s+loss", r"\bпотер", r"\bvulnerab", r"\bуязвим",
            r"\bbroken\b", r"\bсломан",
        ),
    )
    task_constraint = has(
        r"\bcurrent\s+task\b", r"\bthis\s+task\b", r"\bfor\s+this\s+task\b",
        r"\bэта\s+задача\b", r"\bтекущ\w*\s+задач\w*\b",
        r"\bread[\s-]?only\b", r"\bтолько\s+чтение\b",
        r"\bdo\s+not\s+modify\b", r"\bне\s+меняй\b", r"\bне\s+изменяй\b",
    )
    todo = has(r"\btodo\b", r"\bfixme\b", r"\bhack\b")

    if task_constraint:
        return "task_constraint", "critical", True, ["task_constraint"]
    if critical_defect:
        return "critical_defect", "critical", True, ["critical_defect"]
    if migration:
        pending = has(
            r"\bpending\b", r"\bнезаверш", r"\bin\s+progress\b",
            r"\bnot\s+applied\b", r"\bобязат", r"\bmust\b",
        )
        return "migration", "critical" if pending else "high", True, ["migration"]
    if incompatibility:
        critical = prohibition or has(
            r"\bbreaking\b", r"\bнесовместим", r"\bremoved\b", r"\bудал",
        )
        return "incompatibility", "critical" if critical else "high", True, ["incompatibility"]
    if security:
        critical = prohibition or category == "constraints"
        return "security_constraint", "critical" if critical else "high", critical, ["security"]
    if prohibition:
        return "architecture_constraint", "critical", True, ["prohibition"]
    if category == "constraints":
        return "architecture_constraint", "high", True, ["constraint"]
    if category == "known_issues":
        return "known_issue", "medium", False, ["known_issue"]
    if category == "architecture":
        return "architecture_constraint", "high", prohibition, ["architecture"]
    if category == "decisions":
        return "decision", "low", False, ["decision"]
    if todo:
        return "known_issue", "medium", False, ["todo"]
    return "note", "low", False, ["note"]


def _redact_secrets(text: str) -> str:
    from ai_team.secret_scan import contains_secret_like_text, redact_json_text
    text = redact_json_text(text)
    redacted = re.sub(
        r"(?i)\b(?:api[_-]?key|token|secret|password|passwd)\b\s*[=:]\s*"
        r"['\"]?[^'\"\s]{8,}",
        lambda match: match.group(0).split("=")[0].split(":")[0] + "='***REDACTED***'",
        text,
    )
    redacted = re.sub(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
        r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{25,})\b",
        "***REDACTED***",
        redacted,
    )
    if contains_secret_like_text(redacted):
        # Fail closed for shapes the local regexes do not cover (spaced
        # unquoted values); the shared detector is the same conservative one
        # used by runtime/telegram (#164/#165).
        return "[секрет скрыт]"
    return redacted


def _looks_like_test(path: str) -> bool:
    normalized = path.lower()
    parts = normalized.split("/")
    if any(part in {"test", "tests", "spec", "specs"} for part in parts):
        return True
    name = parts[-1]
    return bool(
        re.match(r"(test_.*\.py|.*_test\.py|test\.py|.*_spec\.(?:py|js|ts))$", name)
    )


def _build_file_records(
    entries: list[Any],
    *,
    test_paths: set[str],
    entrypoint_paths: set[str],
    manifest_paths: set[str],
    large_paths: set[str],
    symbols: dict[str, list[str]],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries[:MAX_PROFILE_FILES]:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path or path in seen:
            continue
        seen.add(path)
        suffix = _as_text(entry.get("suffix") or Path(path).suffix).lower()
        size = _as_int(entry.get("size"), 0)
        mtime_ns = _as_int(entry.get("mtime_ns"), 0)
        names = symbols.get(path) if isinstance(symbols, dict) else None
        if not isinstance(names, list):
            names = []
        records.append({
            "path": path,
            "size": size,
            "suffix": suffix,
            "language": LANGUAGES.get(suffix, ""),
            "is_test": path in test_paths or _looks_like_test(path),
            "is_entrypoint": path in entrypoint_paths,
            "is_manifest": path in manifest_paths
            or Path(path).name in manifest_paths
            or Path(path).name in {"Dockerfile", "Makefile", "justfile"},
            "is_large": path in large_paths,
            "package": path.split("/", 1)[0] if "/" in path else "",
            "mtime": max(0, mtime_ns // 1_000_000_000),
            "symbols": [str(item) for item in names[:50] if isinstance(item, str)],
        })
    return records


def _profile_entries(profile: dict[str, Any]) -> list[dict[str, Any]]:
    files = profile.get("files")
    if isinstance(files, list) and files:
        return [item for item in files if isinstance(item, dict) and isinstance(item.get("path"), str)]
    paths = _items(profile.get("file_paths"))[:MAX_PROFILE_FILES]
    return [
        {"path": path, "suffix": Path(path).suffix.lower(), "size": 0}
        for path in paths
        if isinstance(path, str)
    ]


def _memory_warnings(root: Path, fallback: datetime) -> tuple[list[dict[str, Any]], str]:
    try:
        from ai_team.project_memory import ProjectMemoryStore, project_id_for

        state = Path(
            os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state")
        ).expanduser()
        memory_path = (
            state / "ai-team" / "project-memory" / project_id_for(root) / "memory.json"
        )
        if not memory_path.is_file():
            return [], "missing"
        entries = ProjectMemoryStore(root).list_entries(statuses=("approved",))
    except Exception:
        return [], "unavailable"

    warnings: list[dict[str, Any]] = []
    for entry in entries:
        category = _as_text(entry.get("category"))
        if category not in _WARNING_CATEGORIES:
            continue
        content = _as_text(entry.get("content"))
        if not content.strip():
            continue
        kind, severity, critical, reasons = _classify_warning_text(content, category)
        warnings.append({
            "id": "w_" + hashlib.sha256(
                f"memory\x00{category}\x00{_normalize_text(content)}".encode("utf-8")
            ).hexdigest()[:24],
            "kind": kind,
            "severity": severity,
            "priority": _SEVERITY_PRIORITY.get(severity, 2),
            "critical": bool(critical),
            "title": content[:300],
            "detail": content[:MAX_WARNING_DETAIL],
            "path": None,
            "paths": [],
            "line": 0,
            "source": f"memory:{_as_text(entry.get('id'))[:120]}",
            "status": _as_text(entry.get("status") or "approved"),
            "confidence": _as_confidence(entry.get("confidence"), 0.6),
            "updated_at": _as_text(entry.get("updated_at") or fallback.isoformat(timespec="seconds")),
            "reliability": "high" if _as_confidence(entry.get("confidence"), 0.6) >= 0.9
            else "medium" if _as_confidence(entry.get("confidence"), 0.6) >= 0.7 else "low",
            "reasons": [f"memory:{category}", *reasons],
            "stale": False,
        })
    return warnings, "ok"


def _extract_static_warnings(
    root: Path,
    entries: list[dict[str, Any]],
    fallback: datetime,
) -> list[dict[str, Any]]:
    if not root.is_dir():
        return []
    candidates: list[tuple[str, int]] = []
    total_bytes = 0
    doc_suffixes = {".md", ".rst", ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg"}
    doc_names = {
        "readme.md", "readme.rst", "readme.txt", "agents.md", "claude.md",
        "contributing.md", "architecture.md", "security.md", "runbook.md",
        "makefile", "dockerfile", "justfile",
    }
    for entry in entries[:MAX_PROFILE_FILES]:
        if not isinstance(entry, dict):
            continue
        path = _as_text(entry.get("path"))
        if not path:
            continue
        suffix = _as_text(entry.get("suffix") or Path(path).suffix).lower()
        if suffix not in doc_suffixes:
            continue
        name = Path(path).name.casefold()
        in_docs = (
            path.startswith("docs/") or "/docs/" in path
            or path.startswith(".github/") or path.startswith("doc/")
        )
        if not (in_docs or name in doc_names or name.startswith("security")):
            continue
        size = _as_int(entry.get("size"), 0)
        if size > MAX_STATIC_FILE_BYTES:
            continue
        if total_bytes + size > MAX_STATIC_WARNING_BYTES:
            break
        total_bytes += size
        candidates.append((path, size))
    candidates.sort(key=lambda item: item[0])

    warnings: list[dict[str, Any]] = []
    for relative, _size in candidates[:MAX_STATIC_WARNING_FILES]:
        file_suffix = _as_text(Path(relative).suffix).lower()
        try:
            text = (root / relative).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            if len(line) > 1000:
                line = line[:1000]
            if file_suffix == ".toml" and re.match(
                r"^\s*(?:description|prompt|instructions?|system_prompt|"
                r"display_name|name)\s*=",
                line,
                re.IGNORECASE,
            ):
                continue
            kind, severity, critical, reasons = _classify_warning_text(line, "file")
            if kind == "note" and not critical:
                continue
            detail = _redact_secrets(line.strip())[:MAX_WARNING_DETAIL]
            if not detail:
                continue
            key_text = _normalize_text(f"{relative}:{line_number}:{detail}")
            warnings.append({
                "id": "w_" + hashlib.sha256(key_text.encode("utf-8")).hexdigest()[:24],
                "kind": kind,
                "severity": severity,
                "priority": _SEVERITY_PRIORITY.get(severity, 2),
                "critical": bool(critical),
                "title": detail[:300],
                "detail": detail,
                "path": relative,
                "paths": [relative],
                "line": line_number,
                "source": f"file:{relative}",
                "status": "verified",
                "confidence": 0.7,
                "updated_at": fallback.isoformat(timespec="seconds"),
                "reliability": "medium",
                "reasons": reasons or ["static_warning"],
                "stale": False,
            })
            if len(warnings) >= MAX_WARNING_ITEMS:
                return warnings
    return warnings


def _system_memory_warning(fallback: datetime) -> dict[str, Any]:
    return {
        "id": "w_data_quality_memory",
        "kind": "data_quality",
        "severity": "medium",
        "priority": 2,
        "critical": False,
        "title": "Project Memory недоступна",
        "detail": (
            "Project Memory не читается; подтверждённые ограничения из памяти "
            "могут не отображаться. Проверьте их вручную."
        ),
        "path": None,
        "paths": [],
        "line": 0,
        "source": "system",
        "status": "unverified",
        "confidence": 0.5,
        "updated_at": fallback.isoformat(timespec="seconds"),
        "reliability": "low",
        "reasons": ["memory:unavailable"],
        "stale": False,
    }


def _profile_warning_list(profile: dict[str, Any]) -> list[Any]:
    raw = profile.get("warnings")
    if isinstance(raw, list):
        return raw
    for key in ("critical_warnings", "risks", "alerts"):
        candidate = profile.get(key)
        if isinstance(candidate, list):
            return candidate
    return []


def _collect_warnings(
    profile: dict[str, Any],
    root: Path | None = None,
    *,
    include_memory: bool = True,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fallback = _parse_timestamp(profile.get("generated_at")) or _reference_time(profile, now)
    raw = _profile_warning_list(profile)
    warnings: list[dict[str, Any]] = []
    memory_status = "not_loaded"
    if isinstance(raw, list):
        for item in raw:
            warning = _coerce_warning(item, fallback)
            if warning is not None:
                warnings.append(warning)
    else:
        entries = _profile_entries(profile)
        try:
            warnings = _extract_static_warnings(root, entries, fallback) if root else []
        except Exception:
            warnings = []
    if include_memory and root is not None and root.exists():
        try:
            memory_warnings, memory_status = _memory_warnings(root, fallback)
        except Exception:
            memory_warnings, memory_status = [], "unavailable"
        if memory_status == "unavailable":
            warnings.append(_system_memory_warning(fallback))
        warnings.extend(memory_warnings)
    warnings = _dedupe_warnings(warnings)
    reference = _reference_time(profile, now)
    for warning in warnings:
        updated = _timestamp_value(warning)
        if updated is not None:
            age_days = (reference - updated).total_seconds() / 86_400
            if age_days > STALE_AFTER_DAYS:
                warning["stale"] = True
    warnings.sort(
        key=lambda warning: (
            0 if warning.get("critical") else 1,
            -_warning_score(warning, set(), reference),
            _normalize_text(warning.get("path") or ""),
            _as_text(warning.get("id")),
        )
    )
    data_quality = {
        "memory_status": memory_status,
        "warning_count": len(warnings),
        "static_warning_count": sum(
            1 for warning in warnings
            if str(warning.get("source") or "").startswith("file:")
        ),
        "memory_warning_count": sum(
            1 for warning in warnings
            if str(warning.get("source") or "").startswith("memory:")
        ),
    }
    return warnings, data_quality


def _warning_score(
    warning: dict[str, Any],
    tokens: set[str],
    reference: datetime,
) -> float:
    score = _SEVERITY_SCORE.get(str(warning.get("severity") or "medium"), 40.0)
    if warning.get("critical"):
        score += 20.0
    text_tokens = _token_words(_warning_text(warning))
    if tokens:
        matches = tokens & text_tokens
        if matches:
            score += 40.0 * (len(matches) / max(1, len(tokens)))
            score += 5.0 * len(matches)
    updated = _timestamp_value(warning)
    if updated is not None:
        age_days = (reference - updated).total_seconds() / 86_400
        if age_days > STALE_AFTER_DAYS:
            score -= 50.0
        elif age_days < 7:
            score += 5.0
        elif age_days < 30:
            score += 2.0
    score += (_as_confidence(warning.get("confidence"), 0.6) - 0.5) * 20.0
    source = _as_text(warning.get("path") or warning.get("source")).casefold()
    if "agents.md" in source or ".codex/agents/" in source or source.startswith("security"):
        score += 30.0
    elif "security" in source:
        score += 20.0
    elif source.startswith("readme"):
        score += 5.0
    if str(warning.get("status") or "") in {"pending", "rejected"}:
        score -= 40.0
    return round(max(0.0, score), 2)


def rank_warnings(
    profile: dict[str, Any],
    query: str = "",
    limit: int = 50,
    *,
    now: datetime | None = None,
    include_memory: bool = True,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Rank all warnings; critical ones sort first, but freshness matters."""
    if not isinstance(profile, dict):
        return []
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return []
    if limit <= 0:
        return []
    warnings, _ = _collect_warnings(
        profile, root, include_memory=include_memory, now=now
    )
    tokens = _query_tokens(query)
    reference = _reference_time(profile, now)
    scored: list[dict[str, Any]] = []
    for warning in warnings:
        item = dict(warning)
        updated = _timestamp_value(item)
        stale = bool(item.get("stale"))
        if updated is not None:
            stale = stale or (reference - updated).total_seconds() / 86_400 > STALE_AFTER_DAYS
        item["stale"] = stale
        score = _warning_score(item, tokens, reference)
        item["score"] = score
        reasons = list(_items(item.get("reasons")))
        if tokens and (tokens & _token_words(_warning_text(item))):
            reasons.append("query:match")
        if stale:
            reasons.append("stale")
        if item.get("critical"):
            reasons.append("critical")
        item["reasons"] = list(dict.fromkeys(str(reason) for reason in reasons))[:8]
        scored.append(item)
    scored.sort(
        key=lambda item: (
            0 if item.get("critical") else 1,
            -float(item.get("score", 0.0)),
            _normalize_text(item.get("path") or ""),
            _as_text(item.get("id")),
        )
    )
    for index, item in enumerate(scored, 1):
        item["rank"] = index
    return scored[:max(1, min(limit, MAX_WARNING_ITEMS))]


def rank_critical_warnings(
    profile: dict[str, Any],
    query: str = "",
    limit: int = 20,
    *,
    now: datetime | None = None,
    include_memory: bool = True,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Return critical warnings first, with stale ones ranked after fresh ones."""
    critical = [
        item for item in rank_warnings(
            profile, query, limit=MAX_WARNING_ITEMS,
            now=now, include_memory=include_memory, root=root,
        )
        if item.get("critical")
    ]
    for index, item in enumerate(critical, 1):
        item["rank"] = index
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return critical
    return critical[:max(0, min(limit, MAX_WARNING_ITEMS))]


def _index_files(profile: dict[str, Any]) -> list[dict[str, Any]]:
    files = profile.get("files")
    if isinstance(files, dict):
        files = [
            {**(value if isinstance(value, dict) else {}), "path": path}
            for path, value in files.items()
            if isinstance(path, str)
        ]
    records: list[dict[str, Any]] = []
    if isinstance(files, list):
        seen: set[str] = set()
        for item in files:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if not isinstance(path, str) or not path or path in seen:
                continue
            seen.add(path)
            record = dict(item)
            symbols = record.get("symbols")
            if not isinstance(symbols, list):
                record["symbols"] = []
            records.append(record)
    if not records:
        entries = _profile_entries(profile)
        python = _mapping(profile.get("python"))
        symbols = python.get("symbols")
        if not isinstance(symbols, dict):
            symbols = {}
        tests = _mapping(profile.get("tests"))
        test_paths = {
            item for item in _items(tests.get("paths")) if isinstance(item, str)
        }
        entrypoint_paths = {
            item.get("path") for item in _items(profile.get("entrypoints"))
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
        manifest_paths = {
            item for item in _items(profile.get("manifests")) if isinstance(item, str)
        }
        large_paths = {
            item.get("path") for item in _items(profile.get("large_files"))
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
        records = _build_file_records(
            entries,
            test_paths=test_paths,
            entrypoint_paths=entrypoint_paths,
            manifest_paths=manifest_paths,
            large_paths=large_paths,
            symbols=symbols,
        )

    # Older profiles keep symbols only under python.symbols; enrich file
    # records so ranking does not depend on a new per-file schema.
    python_symbols = _mapping(profile.get("python")).get("symbols")
    if isinstance(python_symbols, dict):
        for record in records:
            if record.get("symbols"):
                continue
            names = python_symbols.get(record.get("path"))
            if isinstance(names, list):
                record["symbols"] = [
                    _as_text(item) for item in names[:50] if isinstance(item, str)
                ]
    return records


def _module_path_map(records: list[dict[str, Any]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for record in records:
        path = record.get("path")
        if not isinstance(path, str) or not path.endswith(".py"):
            continue
        if Path(path).name == "__init__.py":
            module = str(Path(path).parent.as_posix().replace("/", "."))
            if module == ".":
                module = ""
        else:
            module = path[:-3].replace("/", ".")
        if module:
            mapping[module] = path
    return mapping


def _dependency_graph(
    profile: dict[str, Any],
    records: list[dict[str, Any]],
) -> dict[str, dict[str, set[str]]]:
    paths = {record["path"] for record in records}
    module_paths = _module_path_map(records)

    def resolve(value: str) -> str:
        if value in paths:
            return value
        return module_paths.get(value, value)

    graph = {path: {"out": set(), "in": set()} for path in paths}
    python = _mapping(profile.get("python"))
    for edge in _items(python.get("edges")):
        if not isinstance(edge, dict):
            continue
        source = edge.get("from")
        target = edge.get("to")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        source_path = resolve(source)
        target_path = resolve(target)
        if (
            source_path in paths and target_path in paths
            and source_path != target_path
        ):
            graph[source_path]["out"].add(target_path)
            graph[target_path]["in"].add(source_path)
    return graph


def _file_signal(
    record: dict[str, Any],
    tokens: set[str],
) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    path_tokens = _token_words(record.get("path"))
    if tokens:
        path_matches = tokens & path_tokens
        if path_matches:
            score += 10.0 * (1.0 + 2.0 * len(path_matches) / max(1, len(tokens)))
            reasons.append("query:path")
        symbol_tokens = _token_words(" ".join(
            _as_text(item) for item in _items(record.get("symbols"))
        ))
        symbol_matches = tokens & symbol_tokens
        if symbol_matches:
            score += 7.0 * (1.0 + 2.0 * len(symbol_matches) / max(1, len(tokens)))
            reasons.append("query:symbol")
        package_tokens = _token_words(record.get("package"))
        package_matches = tokens & package_tokens
        if package_matches:
            score += 5.0 * (1.0 + len(package_matches) / max(1, len(tokens)))
            reasons.append("query:module")
    if record.get("is_entrypoint"):
        score += 3.0
        reasons.append("entrypoint")
    if record.get("is_test"):
        if tokens & _TEST_TERMS:
            score += 4.0
            reasons.append("test")
        else:
            score += 0.5
            reasons.append("test:low")
    if record.get("is_manifest"):
        score += 1.5
        reasons.append("manifest")
    if record.get("is_large"):
        score -= 0.5
    return score, reasons


def rank_project_files(
    profile: dict[str, Any],
    query: str = "",
    limit: int = 40,
    *,
    now: datetime | None = None,
    extra_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically rank files by task, dependencies and reliability.

    Ties are broken by path only after the score; alphabetical order is never
    the primary relevance criterion.
    """
    if not isinstance(profile, dict):
        return []
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return []
    if limit <= 0:
        return []
    limit = max(1, min(limit, 200))
    records = _index_files(profile)
    if not records:
        return []

    graph = _dependency_graph(profile, records)
    tokens = _query_tokens(query)
    direct: dict[str, float] = {}
    reasons_by_path: dict[str, list[str]] = {}
    for record in records:
        score, reasons = _file_signal(record, tokens)
        direct[record["path"]] = score
        reasons_by_path[record["path"]] = reasons

    seeds = {path for path, score in direct.items() if score > 0}
    boost_paths = {
        path for path in (
            extra_paths if isinstance(extra_paths, (list, tuple, set, frozenset))
            else []
        )
        if isinstance(path, str) and path in direct
    }
    if not extra_paths:
        for warning in _profile_warning_list(profile):
            if not isinstance(warning, dict):
                continue
            path = warning.get("path")
            if isinstance(path, str) and path in direct:
                boost_paths.add(path)
    if not seeds:
        # Structural fallback: entrypoints/manifests first, then hubs.
        seeds = {
            path for path, score in direct.items()
            if direct[path] > 0
        }
    if not seeds:
        seeds = {
            record["path"]
            for record in sorted(
                records,
                key=lambda item: (
                    -(len(graph[item["path"]]["out"]) + len(graph[item["path"]]["in"])),
                    item["path"],
                )
            )[:5]
        }

    boosts = {path: 0.0 for path in direct}
    depths = {path: 0 for path in seeds}
    relations: dict[str, str] = {}
    queue = list(seeds)
    visited = set(seeds)
    while queue:
        current = queue.pop(0)
        depth = depths[current]
        if depth >= 2:
            continue
        for neighbour in sorted(graph[current]["out"] | graph[current]["in"]):
            if neighbour in visited:
                continue
            visited.add(neighbour)
            depths[neighbour] = depth + 1
            boosts[neighbour] += 1.0 / (depth + 1)
            relations[neighbour] = (
                "import" if neighbour in graph[current]["out"] else "dependent"
            )
            queue.append(neighbour)
    for path in boost_paths:
        if path not in direct:
            continue
        boosts[path] += 20.0
        for neighbour in sorted(graph[path]["out"] | graph[path]["in"]):
            boosts[neighbour] += 5.0
            relations.setdefault(neighbour, "warning_path")

    reference = _reference_time(profile, now)
    scored: list[dict[str, Any]] = []
    for record in records:
        path = record["path"]
        score = direct.get(path, 0.0) + boosts.get(path, 0.0)
        reasons = list(reasons_by_path.get(path, []))
        if boosts.get(path, 0.0) > 0 and path not in seeds:
            reasons.append(f"dependency:{relations.get(path, 'dependency')}")
            if depths.get(path, 0) > 0:
                reasons.append(f"depth:{depths[path]}")
        if path in boost_paths:
            reasons.append("warning_path")
        degree = len(graph[path]["out"]) + len(graph[path]["in"])
        if degree:
            score += 0.15 * math.log1p(degree)
        mtime = record.get("mtime")
        if isinstance(mtime, (int, float)) and not isinstance(mtime, bool) and mtime > 0:
            age_days = (
                reference - datetime.fromtimestamp(float(mtime), timezone.utc)
            ).total_seconds() / 86_400
            if age_days > 1800:
                score -= 1.0
            elif age_days > 365:
                score -= 0.5
            elif age_days < 7:
                score += 0.5
        status = _as_text(record.get("status") or "verified") or "verified"
        if status == "stale":
            score -= 2.0
            reasons.append("stale")
        elif status == "partial":
            reasons.append("partial")
        clean_reasons: list[str] = []
        for reason in reasons:
            if reason not in clean_reasons:
                clean_reasons.append(reason)
        reasons = clean_reasons[:8]
        if tokens and direct.get(path, 0.0) <= 0 and boosts.get(path, 0.0) <= 0 and path not in seeds:
            if not any(reason.startswith(("query:", "entrypoint", "manifest", "test")) for reason in reasons):
                score = 0.0
                if not reasons:
                    reasons = ["no_match"]
        if path in boost_paths:
            priority = 0
        elif tokens and direct.get(path, 0.0) > 0:
            priority = 0
        elif record.get("is_entrypoint") or record.get("is_manifest"):
            priority = 0
        elif boosts.get(path, 0.0) > 0 or path in seeds:
            priority = 1
        else:
            priority = 2
        scored.append({
            "path": path,
            "score": round(score, 4),
            "reasons": reasons,
            "symbols": [
                _as_text(item) for item in _items(record.get("symbols"))
            ][:MAX_CONTEXT_SYMBOLS],
            "is_test": bool(record.get("is_test")),
            "is_entrypoint": bool(record.get("is_entrypoint")),
            "status": status,
            "stale": status == "stale",
            "priority": priority,
        })

    preserve_order = False
    if tokens:
        positive = [item for item in scored if item["score"] > 0]
        if len(records) <= 20:
            # Small profiles: keep the full ordering so callers can see the
            # complete relative priority, including zero-score files.
            pass
        elif positive:
            scored = positive
        else:
            scored = scored[:limit]
    else:
        positive = [item for item in scored if item["score"] > 0]
        if len(records) <= 20:
            pass
        elif positive:
            scored = positive
        else:
            scored.sort(
                key=lambda item: (
                    -int(item.get("is_entrypoint")),
                    -int(item.get("is_manifest")),
                    -int(item.get("is_test")),
                    -float(item.get("score", 0.0)),
                    item["path"],
                )
            )
            scored = scored[:max(10, limit // 2)]
            preserve_order = True
    if not preserve_order:
        scored.sort(key=lambda item: (-item["score"], item["path"]))
    for index, item in enumerate(scored, 1):
        item["rank"] = index
    return scored[:limit]


def _header_lines(
    profile: dict[str, Any],
    warning_count: int,
    critical_count: int,
    data_quality: dict[str, Any],
) -> list[str]:
    inventory = _mapping(profile.get("inventory"))
    git = _mapping(profile.get("git"))
    languages = _items(profile.get("languages"))
    manifests = _items(profile.get("manifests"))
    architecture = _items(profile.get("architecture"))
    tests = _mapping(profile.get("tests"))
    lines = [
        f"Корень: {_safe_label(Path(_as_text(profile.get('root')) or 'unknown').name or 'project', 100)}"
        " (абсолютный путь не передаётся модели)",
        f"Git: branch={_safe_label(_as_text(git.get('branch')) or 'unknown', 80)}, "
        f"commit={_safe_label(_as_text(git.get('commit')) or 'unknown', 30)}, "
        f"dirty={_as_int(git.get('dirty_count'), 0)}",
        f"Инвентарь: {inventory.get('files', 0)} файлов, "
        f"{inventory.get('directories', 0)} каталогов, "
        f"{inventory.get('total_bytes', 0)} байт; "
        f"truncated={bool(inventory.get('truncated'))}",
        "Языки: " + (
            ", ".join(
                f"{_safe_label(item.get('name'))} ({item.get('files', 0)})"
                for item in languages[:12]
                if isinstance(item, dict)
            ) or "не определены"
        ),
        "Manifest: " + (
            ", ".join(_safe_label(item) for item in manifests[:20]) or "не найден"
        ),
        "Известные зависимости: " + (
            ", ".join(
                _safe_label(item)
                for item in (
                    _items(profile.get("dependency_names"))
                    if isinstance(profile.get("dependency_names"), list)
                    else _as_text(profile.get("dependency_names"), "").split(",")
                )[:60]
            ) or "не определены"
        ),
        "Framework hints: " + (
            ", ".join(_safe_label(item) for item in _items(profile.get("frameworks"))[:20])
            or "не обнаружены"
        ),
        "Архитектурные подсказки: " + (
            ", ".join(
                f"{_safe_label(item.get('path'))} — {_safe_label(item.get('role'))}"
                for item in architecture[:20]
                if isinstance(item, dict)
            ) or "не определены"
        ),
        f"Python: {_as_int(_mapping(profile.get('python')).get('files'), 0)} файлов, "
        f"{_as_int(_mapping(profile.get('python')).get('functions'), 0)} функций, "
        f"{_as_int(_mapping(profile.get('python')).get('classes'), 0)} классов; "
        f"локальных import edges="
        f"{_as_int(_mapping(profile.get('python')).get('local_import_edges'), 0)}",
        f"Предупреждения: {warning_count} (критических: {critical_count}); "
        f"memory={data_quality.get('memory_status', 'unknown')}.",
        "Ранжирование: v2 (задача, модули, зависимости, архитектура, "
        "актуальность, достоверность); детерминированное.",
        "Тесты: "
        f"{_as_int(tests.get('files'), 0)} файлов; frameworks="
        + (
            ", ".join(_safe_label(item) for item in _items(tests.get("frameworks")))
            or "не определены"
        ),
    ]
    return lines


def _critical_lines(
    warnings: list[dict[str, Any]],
    limit: int = MAX_CRITICAL_WARNINGS,
    *,
    compact: bool = False,
) -> list[str]:
    critical = [item for item in warnings if item.get("critical")]
    if compact:
        lines = ["КРИТИЧНЫЕ ПРЕДУПРЕЖДЕНИЯ:"]
        for index, warning in enumerate(critical[:limit], 1):
            text = (
                f"  {index}. [{_as_text(warning.get('severity'))}/"
                f"{_as_text(warning.get('kind'))}] "
                f"{_safe_label(warning.get('path') or '-', 160)} — "
                f"{_safe_label(warning.get('title') or warning.get('detail'), 180)}"
            )
            if warning.get("stale"):
                text += " [УСТАРЕЛО]"
            lines.append(text)
        if len(critical) > limit:
            lines.append(f"  ... и ещё {len(critical) - limit} критических.")
        return lines
    lines = [
        "КРИТИЧНЫЕ ПРЕДУПРЕЖДЕНИЯ (сохраняются при сокращении контекста):"
    ]
    if not critical:
        lines.append("  Критических предупреждений не найдено.")
        return lines
    for index, warning in enumerate(critical[:limit], 1):
        title = _safe_label(
            warning.get("title") or warning.get("detail") or warning.get("kind"),
            180,
        )
        header = (
            f"  {index}. [{_as_text(warning.get('severity'))}/"
            f"{_as_text(warning.get('kind'))}] {title}"
        )
        if warning.get("path"):
            header += f" — {_safe_label(warning.get('path'), 200)}"
        if warning.get("stale"):
            header += " [УСТАРЕЛО]"
        lines.append(header)
        detail = _safe_label(warning.get("detail") or "", MAX_WARNING_DETAIL)
        if detail:
            lines.append("     " + detail)
        metadata = []
        if warning.get("source"):
            metadata.append(f"source={_safe_label(warning.get('source'), 160)}")
        if warning.get("status"):
            metadata.append(f"status={_safe_label(warning.get('status'), 120)}")
        if warning.get("confidence") is not None:
            metadata.append(f"confidence={_as_confidence(warning.get('confidence')):.2f}")
        if warning.get("updated_at"):
            metadata.append(f"updated={_safe_label(warning.get('updated_at'), 80)}")
        if metadata:
            lines.append("     " + "; ".join(metadata))
    if len(critical) > limit:
        lines.append(f"  ... и ещё {len(critical) - limit} критических.")
    return lines


def _other_warning_lines(
    warnings: list[dict[str, Any]],
    limit: int = 10,
) -> list[str]:
    others = [warning for warning in warnings if not warning.get("critical")]
    if not others:
        return []
    lines = ["ДРУГИЕ ВАЖНЫЕ ПРЕДУПРЕЖДЕНИЯ:"]
    for index, warning in enumerate(others[:limit], 1):
        header = (
            f"  {index}. [{_as_text(warning.get('severity'))}/"
            f"{_as_text(warning.get('kind'))}] "
            f"{_safe_label(warning.get('title') or warning.get('detail'), 220)}"
        )
        if warning.get("path"):
            header += f" — {_safe_label(warning.get('path'), 200)}"
        if warning.get("stale"):
            header += " [УСТАРЕЛО]"
        lines.append(header)
        detail = _safe_label(warning.get("detail") or "", MAX_WARNING_DETAIL)
        if detail:
            lines.append("     " + detail)
    if len(others) > limit:
        lines.append(f"  ... и ещё {len(others) - limit} предупреждений (см. профиль).")
    return lines


def _ranked_file_lines(
    ranked: list[dict[str, Any]],
    query: str,
    *,
    limit: int = MAX_CONTEXT_FILES,
) -> list[str]:
    lines = [
        "РАНЖИРОВАННЫЕ ФАЙЛЫ ("
        + ("задача: " + _safe_label(query, 160) if query else "структурный приоритет")
        + "):"
    ]
    if not ranked:
        lines.append("  Файлы не найдены.")
        return lines
    for item in ranked[:limit]:
        symbols = ", ".join(_safe_label(item, 120) for item in _items(item.get("symbols"))[:MAX_CONTEXT_SYMBOLS])
        reasons = ", ".join(_safe_label(reason, 120) for reason in _items(item.get("reasons"))[:6])
        line = (
            f"  {item.get('rank', 0):2}. {_safe_label(item.get('path'), 300)} "
            f"— score={_as_float(item.get('score'), 0.0):.2f} | {reasons}"
        )
        if symbols:
            line += f" | symbols: {symbols}"
        lines.append(line)
    if len(ranked) > limit:
        lines.append(f"  ... и ещё {len(ranked) - limit} файлов (см. профиль).")
    return lines


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(value)


def _edge_lines(
    profile: dict[str, Any],
    ranked: list[dict[str, Any]],
    warnings: list[dict[str, Any]] | None = None,
) -> list[str]:
    records = _index_files(profile)
    paths = {record.get("path") for record in records if isinstance(record.get("path"), str)}
    module_paths = _module_path_map(records)

    def resolve(value: str) -> str:
        if value in paths:
            return value
        return module_paths.get(value, value)

    selected = {
        item.get("path") for item in ranked[:MAX_CONTEXT_FILES]
        if isinstance(item.get("path"), str)
    }
    for warning in warnings if warnings is not None else _items(profile.get("warnings")):
        if isinstance(warning, dict) and isinstance(warning.get("path"), str):
            selected.add(warning["path"])
    python = _mapping(profile.get("python"))
    edges: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for edge in _items(python.get("edges")):
        if not isinstance(edge, dict):
            continue
        source = edge.get("from")
        target = edge.get("to")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        source_path = resolve(source)
        target_path = resolve(target)
        if (
            (source_path in selected or target_path in selected)
            and (source_path, target_path) not in seen
        ):
            seen.add((source_path, target_path))
            edges.append((source_path, target_path))
    edges.sort()
    lines = ["ЛОКАЛЬНЫЕ ЗАВИСИМОСТИ (связанные с ранжированными файлами):"]
    if not edges:
        lines.append("  Прямых локальных зависимостей не найдено.")
    for source, target in edges[:40]:
        lines.append(f"  {_safe_label(source, 300)} -> {_safe_label(target, 300)}")
    if len(edges) > 40:
        lines.append(f"  ... и ещё {len(edges) - 40} рёбер (см. профиль).")
    return lines


def _diagnostic_lines(
    profile: dict[str, Any],
    warnings: list[dict[str, Any]],
) -> list[str]:
    recommendations = [
        _as_text(item) for item in _items(profile.get("recommendations"))
        if isinstance(item, str) and item.strip()
    ]
    warning_text = {
        _normalize_text(warning.get("detail") or warning.get("title"))
        for warning in warnings
        if warning.get("critical")
    }
    filtered: list[str] = []
    seen: set[str] = set()
    for recommendation in recommendations:
        key = _normalize_text(recommendation)
        if not key or key in seen:
            continue
        if any(
            key == warning or key in warning or warning in key
            for warning in warning_text if warning
        ):
            continue
        seen.add(key)
        filtered.append(recommendation)
    lines = ["ДИАГНОСТИКА:"]
    if not filtered:
        lines.append("  Диагностика не найдена.")
    for recommendation in filtered[:10]:
        lines.append("  " + _safe_label(recommendation, 400))
    return lines


def _render_profile(
    profile: dict[str, Any],
    warnings: list[dict[str, Any]],
    ranked: list[dict[str, Any]],
    query: str,
    data_quality: dict[str, Any],
    limit: int,
) -> str:
    footer = [
        "ГРАНИЦЫ ДОСТОВЕРНОСТИ: статический эвристический индекс; он не "
        "доказывает runtime-поведение, динамические импорты или реальные "
        "API-вызовы. Критические предупреждения приоритетнее сокращения.",
    ]
    header = _header_lines(
        profile, len(warnings),
        sum(1 for warning in warnings if warning.get("critical")),
        data_quality,
    )
    critical_full = _critical_lines(warnings)
    critical_compact = _critical_lines(warnings, compact=True)
    other_lines = _other_warning_lines(warnings)
    files_lines = _ranked_file_lines(ranked, query)
    edge_lines = _edge_lines(profile, ranked, warnings)
    diagnostic_lines = _diagnostic_lines(profile, warnings)

    out: list[str] = []
    used = 0

    def add(line: str) -> bool:
        nonlocal used
        line = str(line).rstrip("\n")
        cost = len(line) + 1
        if used + cost > limit:
            return False
        out.append(line)
        used += cost
        return True

    def add_all(lines: list[str]) -> bool:
        for line in lines:
            if not add(line):
                return False
        return True

    # A single recognizable header line must survive even tiny budgets.
    if not add("PROJECT PROFILE (v2):"):
        return "PROJECT PROFILE"[:limit]
    # Critical block is attempted in full, then compact, then by priority.
    def block_fits(lines: list[str]) -> bool:
        return used + sum(len(line) + 1 for line in lines) <= limit

    if block_fits(critical_full):
        add_all(critical_full)
    elif block_fits(critical_compact):
        add_all(critical_compact)
    else:
        added_lines = 0
        for line in critical_compact:
            if not add(line):
                break
            added_lines += 1
        critical_count = sum(1 for warning in warnings if warning.get("critical"))
        represented = max(0, added_lines - 1)  # first compact line is the header
        remaining = max(0, critical_count - represented)
        if remaining > 0:
            add(f"  ... и ещё {remaining} критических.")
    add_all(other_lines)
    # Metadata, ranked files, edges and diagnostics only if budget remains.
    add_all(header)
    add_all(files_lines)
    add_all(edge_lines)
    add_all(diagnostic_lines)
    add_all(footer)
    if len(out) > limit:
        return "\n".join(out)[:limit]
    return "\n".join(out)


def format_profile_v2(
    profile: dict[str, Any],
    max_chars: int = 18_000,
    query: str = "",
    *,
    now: datetime | None = None,
) -> str:
    """Render a bounded, task-ranked Project Intelligence context.

    Critical warnings are emitted before discretionary context and are never
    dropped by normal truncation.  A corrupt/empty profile degrades to a safe
    message instead of raising.
    """
    if not isinstance(profile, dict):
        return "PROJECT PROFILE: индекс повреждён или отсутствует (не объект)."
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars должен быть положительным целым числом.")
    limit = min(max_chars, MAX_PROFILE_CONTEXT_CHARS)
    query = query if isinstance(query, str) else ""
    root_value = profile.get("root")
    root = Path(root_value) if isinstance(root_value, str) and root_value else None
    warnings, data_quality = _collect_warnings(
        profile, root, include_memory=True, now=now
    )
    warning_paths = {
        warning.get("path") for warning in warnings
        if isinstance(warning, dict) and isinstance(warning.get("path"), str)
    }
    ranked = rank_project_files(
        profile, query, limit=MAX_CONTEXT_FILES,
        now=now, extra_paths=warning_paths,
    )
    return _render_profile(
        profile, warnings, ranked, query, data_quality, limit
    )


def build_project_context(
    profile: dict[str, Any],
    query: str = "",
    max_chars: int = 12_000,
    *,
    now: datetime | None = None,
) -> str:
    """Alias/entry point for the v2 renderer (keeps ``format_profile`` API)."""
    return format_profile_v2(profile, max_chars=max_chars, query=query, now=now)


def load_profile(path: str | Path) -> dict[str, Any]:
    """Load a profile JSON file; missing/corrupt/non-object data returns {}."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Conservative public aliases for callers that prefer shorter names.
rank_files = rank_project_files
critical_warnings = rank_critical_warnings
build_context = build_project_context


def analyze_project(
    root: Path,
    max_files: int = DEFAULT_MAX_FILES,
    *,
    include_memory: bool = True,
) -> dict[str, Any]:
    """Build a bounded, deterministic metadata profile without executing project code."""
    analysis_started_ns = time.perf_counter_ns()
    root = root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Целевой путь должен быть каталогом.")
    max_files = max(1, min(int(max_files), 20_000))
    entries: list[dict[str, Any]] = []
    top_level: Counter[str] = Counter()
    languages: Counter[str] = Counter()
    manifest_paths: set[str] = set()
    test_paths: list[str] = []
    entrypoints: list[dict[str, str]] = []
    python_files: list[str] = []
    large_files: list[dict[str, Any]] = []
    skipped_protected = 0
    skipped_oversize = 0
    truncated = False
    total_bytes = 0
    directories: set[str] = set()
    inventory_started_ns = time.perf_counter_ns()

    for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(current)
        kept_dirs: list[str] = []
        for directory in sorted(dirs):
            candidate = base / directory
            if directory in SKIP_DIRS or candidate.is_symlink():
                continue
            kept_dirs.append(directory)
            rel_dir = candidate.relative_to(root).as_posix()
            directories.add(rel_dir)
            if len(directories) >= MAX_DIRECTORIES:
                dirs[:] = []
                truncated = True
                break
            if "/" not in rel_dir:
                top_level[rel_dir] += 0
        dirs[:] = kept_dirs
        for filename in sorted(files):
            path = base / filename
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() or _is_protected(relative):
                skipped_protected += 1
                continue
            try:
                file_stat = path.stat()
                size = file_stat.st_size
            except OSError:
                continue
            suffix = path.suffix.lower()
            if suffix not in SAFE_SUFFIXES and filename not in MANIFESTS and filename not in {"Dockerfile", "Makefile", "justfile"}:
                continue
            if size > MAX_MANIFEST_BYTES:
                skipped_oversize += 1
                continue
            if len(entries) >= max_files:
                truncated = True
                break
            relative = _safe_label(relative, 240)
            entries.append({
                "path": relative,
                "suffix": suffix,
                "size": size,
                "mtime_ns": int(file_stat.st_mtime_ns),
            })
            total_bytes += size
            if "/" not in relative:
                top_level[relative] += 1
            else:
                first = relative.split("/", 1)[0]
                top_level[first] += 1
            language = LANGUAGES.get(suffix)
            if language:
                languages[language] += 1
            if filename in MANIFESTS:
                manifest_paths.add(relative)
            parts = relative.lower().split("/")
            if any(part in {"test", "tests", "spec", "specs"} for part in parts) or re.match(r"(test_|.*_test)\.py$", filename):
                test_paths.append(relative)
            if filename.lower() in ENTRYPOINT_NAMES or (len(parts) > 1 and parts[0] in {"src", "app"} and filename.lower() in {"index.py", "index.js", "index.ts"}):
                entrypoints.append({"path": relative, "reason": "известное имя точки входа"})
            if suffix == ".py":
                python_files.append(relative)
            if size > 100_000:
                large_files.append({"path": relative, "bytes": size})
        if truncated:
            break

    inventory_ms = round((time.perf_counter_ns() - inventory_started_ns) / 1_000_000, 3)
    python_analysis_started_ns = time.perf_counter_ns()
    module_to_path: dict[str, str] = {}
    for relative in python_files:
        name = _module_name(relative)
        if name:
            module_to_path[name] = relative
    import_edges: set[tuple[str, str]] = set()
    import_counts: Counter[str] = Counter()
    symbols_by_path: dict[str, list[str]] = {}
    syntax_errors: list[str] = []
    analyzed_source_bytes = 0
    functions = 0
    classes = 0
    main_guards: list[str] = []
    previous_cache = _load_analysis_cache(root)
    next_cache: dict[str, dict[str, Any]] = {}
    cache_hits = 0
    cache_misses = 0
    for relative in python_files:
        path = root / relative
        module = _module_name(relative)
        if not module:
            continue
        try:
            signature = _file_signature(path)
            source_size = signature[0]
            if source_size > MAX_SOURCE_BYTES or analyzed_source_bytes + source_size > MAX_TOTAL_SOURCE_BYTES:
                skipped_oversize += 1
                continue
            analyzed_source_bytes += source_size
        except OSError:
            continue

        cached = previous_cache.get(relative)
        if cached is not None and cached["signature"] == signature:
            analysis = cached
            cache_hits += 1
        else:
            try:
                source = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            analysis = _analyze_python_source(source, module, relative)
            cache_misses += 1

        next_cache[relative] = {
            "signature": signature, "imports": analysis["imports"],
            "symbols": analysis["symbols"], "functions": analysis["functions"],
            "classes": analysis["classes"], "main_guard": analysis["main_guard"],
            "syntax_error": analysis["syntax_error"],
        }
        imports = analysis["imports"]
        symbols = analysis["symbols"]
        fn_count = analysis["functions"]
        class_count = analysis["classes"]
        if analysis["syntax_error"]:
            syntax_errors.append(_safe_label(f"{relative}: SyntaxError", 220))
        symbols_by_path[relative] = symbols[:50]
        functions += fn_count
        classes += class_count
        if analysis["main_guard"]:
            main_guards.append(relative)
        for imported in imports:
            import_counts[imported.split(".", 1)[0]] += 1
            if imported in module_to_path and imported != module:
                import_edges.add((module, imported))
            elif any(imported.startswith(candidate + ".") for candidate in module_to_path):
                parent = max((candidate for candidate in module_to_path if imported.startswith(candidate + ".")), key=len, default="")
                if parent and parent != module:
                    import_edges.add((module, parent))

    _save_analysis_cache(root, next_cache)
    python_analysis_ms = round((time.perf_counter_ns() - python_analysis_started_ns) / 1_000_000, 3)

    for path in main_guards:
        if not any(item["path"] == path for item in entrypoints):
            entrypoints.append({"path": path, "reason": "содержит main guard"})

    dependencies = _manifest_dependencies(root, manifest_paths)
    frameworks = sorted({label for key, label in FRAMEWORK_HINTS.items() if key in dependencies or key in import_counts})
    manifest_names = sorted(Path(p).name for p in manifest_paths)
    test_frameworks = []
    if "pytest" in dependencies or "pytest" in import_counts or any(p.endswith("pytest.ini") for p in test_paths):
        test_frameworks.append("pytest")
    if test_paths and not test_frameworks:
        test_frameworks.append("тестовые файлы обнаружены; фреймворк не определён")

    architecture = []
    role_hints = {
        "bot": "бот / обработчики сообщений",
        "handlers": "обработчики событий",
        "api": "клиенты и HTTP-интеграции",
        "clients": "клиенты внешних сервисов",
        "services": "бизнес-логика",
        "core": "базовая инфраструктура",
        "database": "доступ к данным",
        "db": "доступ к данным",
        "models": "модели данных",
        "routers": "маршрутизация",
        "tests": "автоматические тесты",
        "test": "автоматические тесты",
        "docs": "документация",
        "scripts": "служебные сценарии",
        "config": "конфигурация",
        "configs": "конфигурация",
        "migrations": "миграции данных",
        "plugins": "расширения / плагины",
        "modules": "предметные модули",
        "playerok": "интеграция с Playerok",
        "telegram": "интеграция с Telegram",
        "api_clients": "клиенты внешних API",
    }
    for name in sorted(top_level):
        role = role_hints.get(name.lower())
        if role:
            architecture.append({"path": name, "role": role, "files": top_level[name]})

    recommendations: list[str] = []
    if not test_paths:
        recommendations.append("Автоматические тесты по структуре не обнаружены.")
    if not manifest_names:
        recommendations.append("Не найден стандартный manifest зависимостей.")
    if not (root / "README.md").is_file() and not (root / "README.rst").is_file():
        recommendations.append("Не найдена README-документация.")
    if truncated:
        recommendations.append(f"Индекс ограничен первыми {max_files} файлами; часть проекта не попала в профиль.")
    if syntax_errors:
        recommendations.append(f"Не удалось разобрать AST у {len(syntax_errors)} Python-файлов; это требует отдельной проверки.")
    if large_files:
        recommendations.append(f"Найдено крупных исходных/текстовых файлов (>100 КБ): {len(large_files)}.")

    try:
        root_mtime_ns = int(root.stat().st_mtime_ns)
    except OSError:
        root_mtime_ns = 0
    source_times = [
        int(entry.get("mtime_ns") or 0)
        for entry in entries
        if int(entry.get("mtime_ns") or 0) > 0
    ]
    latest_ns = max([root_mtime_ns, *source_times])
    generated_dt = (
        datetime.fromtimestamp(latest_ns / 1_000_000_000, timezone.utc)
        if latest_ns > 0
        else datetime(1970, 1, 1, tzinfo=timezone.utc)
    )
    generated_at = generated_dt.isoformat(timespec="seconds")
    file_records = _build_file_records(
        entries,
        test_paths=set(test_paths),
        entrypoint_paths={item["path"] for item in entrypoints},
        manifest_paths=manifest_paths,
        large_paths={item["path"] for item in large_files},
        symbols=symbols_by_path,
    )
    static_warnings = _extract_static_warnings(root, entries, generated_dt)
    if include_memory:
        memory_warnings, memory_status = _memory_warnings(root, generated_dt)
    else:
        memory_warnings, memory_status = [], "disabled"
    warnings = _dedupe_warnings(static_warnings + memory_warnings)
    if memory_status == "unavailable":
        warnings.append(_system_memory_warning(generated_dt))
    data_quality = {
        "memory_status": memory_status,
        "warning_count": len(warnings),
        "static_warning_count": sum(
            1 for warning in warnings
            if str(warning.get("source") or "").startswith("file:")
        ),
        "memory_warning_count": sum(
            1 for warning in warnings
            if str(warning.get("source") or "").startswith("memory:")
        ),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "root": _safe_label(str(root), 500),
        "git": _git_metadata(root),
        "inventory": {
            "files": len(entries), "directories": len(directories),
            "total_bytes": total_bytes, "truncated": truncated,
            "skipped_protected_or_symlink": skipped_protected,
            "skipped_oversize": skipped_oversize,
        },
        "top_level": [{"name": _safe_label(k), "files": v} for k, v in top_level.most_common(40)],
        "languages": [{"name": k, "files": v} for k, v in languages.most_common(20)],
        "manifests": manifest_names,
        "dependency_names": sorted(dependencies)[:160],
        "frameworks": frameworks,
        "entrypoints": sorted(entrypoints, key=lambda x: x["path"])[:60],
        "tests": {
            "files": len(test_paths), "frameworks": test_frameworks,
            "paths": sorted(test_paths)[:120],
        },
        "python": {
            "files": len(python_files), "functions": functions, "classes": classes,
            "local_import_edges": len(import_edges),
            "imports": [{"module": k, "count": v} for k, v in import_counts.most_common(40)],
            "edges": [{"from": a, "to": b} for a, b in sorted(import_edges)[:240]],
            "symbols": {k: v for k, v in sorted(symbols_by_path.items()) if v},
            "syntax_errors": syntax_errors[:30],
        },
        "architecture": architecture,
        "large_files": large_files[:30],
        "recommendations": recommendations[:20],
        "file_paths": [entry["path"] for entry in entries[:MAX_PROFILE_PATHS]],
        "context_version": CONTEXT_VERSION,
        "files": file_records,
        "warnings": warnings,
        "critical_warning_count": sum(1 for warning in warnings if warning.get("critical")),
        "data_quality": data_quality,
        "analysis_cache": {"hits": cache_hits, "misses": cache_misses, "entries": len(next_cache)},
        "analysis_timing_ms": {
            "inventory": inventory_ms,
            "python_ast": python_analysis_ms,
            "total": round((time.perf_counter_ns() - analysis_started_ns) / 1_000_000, 3),
        },
    }


def profile_path(root: Path) -> Path:
    canonical = str(root.expanduser().resolve())
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    directory = base / "ai-team" / "projects" / digest
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink():
        raise RuntimeError("Каталог профиля проекта не должен быть symlink.")
    os.chmod(directory, 0o700)
    return directory / "project-profile.json"


def save_profile(root: Path, profile: dict[str, Any]) -> Path:
    """Atomically persist metadata-only profile in AI TEAM's private state directory."""
    target = profile_path(root)
    if target.is_symlink():
        raise RuntimeError("Файл профиля проекта не должен быть symlink.")
    payload = json.dumps(profile, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=".profile-", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        os.chmod(target, 0o600)
        try:
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return target


def relevant_python_symbols(profile: dict[str, Any], query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Rank indexed Python paths by lexical overlap; results are advisory, never exclusion rules."""
    if not isinstance(query, str) or not query.strip():
        return []
    stop_words = {
        "the", "and", "for", "with", "from", "that", "this", "into", "when", "what",
        "как", "для", "это", "или", "что", "чтобы", "надо", "нужно", "добавить",
        "сделать", "улучшить", "проект", "задача", "функция", "работа",
    }
    tokens = {
        token.casefold()
        for token in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", query)
        if token.casefold() not in stop_words
    }
    if not tokens:
        return []
    symbols = profile.get("python", {}).get("symbols", {})
    if not isinstance(symbols, dict):
        return []
    ranked: list[dict[str, Any]] = []
    for path, names in symbols.items():
        if not isinstance(path, str) or not isinstance(names, list):
            continue
        path_tokens = set(re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", path.casefold()))
        symbol_text = " ".join(value for value in names if isinstance(value, str))
        symbol_tokens = set(re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", symbol_text.casefold()))
        path_matches = sorted(tokens & path_tokens)
        symbol_matches = sorted(tokens & symbol_tokens)
        score = len(path_matches) * 3 + len(symbol_matches)
        if score:
            ranked.append({
                "path": path,
                "score": score,
                "matched_terms": sorted(set(path_matches + symbol_matches)),
                "symbols": [value for value in names[:20] if isinstance(value, str)],
            })
    ranked.sort(key=lambda item: (-item["score"], item["path"]))
    return ranked[:max(1, min(int(limit), 100))]


def format_profile(
    profile: dict[str, Any],
    max_chars: int = 18_000,
    query: str = "",
    *,
    now: datetime | None = None,
) -> str:
    """Backwards-compatible entry point; delegates to the v2 renderer."""
    return format_profile_v2(profile, max_chars=max_chars, query=query, now=now)
