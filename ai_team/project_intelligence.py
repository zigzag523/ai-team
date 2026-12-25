"""Deterministic, read-only project discovery for AI TEAM.

The index stores metadata only: paths, sizes, language counts, import edges and
heuristic diagnostics. It never persists source text, environment files, or secrets.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import tomllib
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
MAX_PROFILE_CONTEXT_CHARS = 12_000
MAX_PROFILE_SYMBOL_PATHS = 40
MAX_PROFILE_IMPORT_EDGES = 60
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

def analyze_project(root: Path, max_files: int = DEFAULT_MAX_FILES) -> dict[str, Any]:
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
                size = path.stat().st_size
            except OSError:
                continue
            suffix = path.suffix.lower()
            if suffix not in SAFE_SUFFIXES and filename not in MANIFESTS and filename not in {"Dockerfile", "Makefile", " justfile"}:
                continue
            if size > MAX_MANIFEST_BYTES:
                skipped_oversize += 1
                continue
            if len(entries) >= max_files:
                truncated = True
                break
            relative = _safe_label(relative, 240)
            entries.append({"path": relative, "suffix": suffix, "size": size})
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

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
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


def format_profile(profile: dict[str, Any], max_chars: int = 18_000, query: str = "") -> str:
    """Render a compact, prompt-safe summary with a hard context budget."""
    if type(max_chars) is not int or max_chars < 1:
        raise ValueError("max_chars должен быть положительным целым числом.")
    max_chars = min(max_chars, MAX_PROFILE_CONTEXT_CHARS)
    inv = profile.get("inventory", {})
    git = profile.get("git", {})
    lines = [
        "PROJECT PROFILE (автоматический статический анализ; код не исполнялся):",
        f"Корень: {_safe_label(Path(profile.get('root', 'unknown')).name or 'project', 100)} (абсолютный путь не передаётся модели)",
        f"Git: branch={_safe_label(git.get('branch', '') or 'unknown', 80)}, commit={_safe_label(git.get('commit', '') or 'unknown', 30)}, dirty={git.get('dirty_count', 0)}",
        f"Инвентарь: {inv.get('files', 0)} файлов, {inv.get('directories', 0)} каталогов, {inv.get('total_bytes', 0)} байт; truncated={bool(inv.get('truncated'))}",
        "Языки: " + (", ".join(f"{x['name']} ({x['files']})" for x in profile.get("languages", [])[:12]) or "не определены"),
        "Manifest: " + (", ".join(profile.get("manifests", [])[:20]) or "не найден"),
        "Известные зависимости: " + (", ".join(profile.get("dependency_names", [])[:60]) or "не определены"),
        "Framework hints: " + (", ".join(profile.get("frameworks", [])[:20]) or "не обнаружены"),
        "Верхний уровень: " + (", ".join(f"{x['name']} ({x['files']})" for x in profile.get("top_level", [])[:30]) or "пусто"),
        "Архитектурные подсказки: " + (", ".join(f"{x['path']} — {x['role']}" for x in profile.get("architecture", [])[:20]) or "не определены"),
        f"Python: {profile.get('python', {}).get('files', 0)} файлов, {profile.get('python', {}).get('functions', 0)} функций, {profile.get('python', {}).get('classes', 0)} классов; локальных import edges={profile.get('python', {}).get('local_import_edges', 0)}",
        f"Кэш AST: {profile.get('analysis_cache', {}).get('hits', 0)} повторно использовано, {profile.get('analysis_cache', {}).get('misses', 0)} разобрано заново.",
        "Время анализа (мс): " + ", ".join(f"{key}={value}" for key, value in profile.get("analysis_timing_ms", {}).items()),
        "Точки входа: " + (", ".join(f"{x['path']} [{x['reason']}]" for x in profile.get("entrypoints", [])[:40]) or "не найдены"),
        f"Тесты: {profile.get('tests', {}).get('files', 0)} файлов; frameworks={', '.join(profile.get('tests', {}).get('frameworks', [])) or 'не определены'}",
        "Ключевые Python-файлы и символы:",
    ]
    symbols = profile.get("python", {}).get("symbols", {})
    relevant = relevant_python_symbols(profile, query, limit=20) if query else []
    if relevant:
        lines.append("Кандидаты по тексту задачи (эвристика, подсказки для проверки):")
        for item in relevant:
            detail = ", ".join(item["symbols"][:12])
            terms = ",".join(item["matched_terms"])
            lines.append(
                "- {} (score={}; terms={}): {}".format(
                    _safe_label(item["path"]), item["score"], terms, detail
                )
            )
    if relevant:
        symbol_paths = [item["path"] for item in relevant[:MAX_PROFILE_SYMBOL_PATHS]]
    else:
        symbol_paths = list(sorted(symbols))[:MAX_PROFILE_SYMBOL_PATHS]
    for path in symbol_paths:
        names = symbols.get(path, [])
        if isinstance(names, list):
            lines.append(f"- {_safe_label(path)}: {', '.join(_safe_label(x, 100) for x in names[:20])}")
    lines.append("Локальные Python-зависимости (from -> to):")
    edges = profile.get("python", {}).get("edges", [])
    preferred = set(symbol_paths)
    if relevant and isinstance(edges, list):
        ranked_edges = [
            edge for edge in edges
            if isinstance(edge, dict)
            and (edge.get("from") in preferred or edge.get("to") in preferred)
        ]
        edges = ranked_edges or edges
    for edge in edges[:MAX_PROFILE_IMPORT_EDGES]:
        if isinstance(edge, dict) and isinstance(edge.get("from"), str) and isinstance(edge.get("to"), str):
            lines.append(f"- {_safe_label(edge['from'])} -> {_safe_label(edge['to'])}")
    if profile.get("recommendations"):
        lines.append("Диагностика:")
        lines.extend(f"- {_safe_label(x, 240)}" for x in profile["recommendations"][:15])
    lines.append("ГРАНИЦЫ ДОСТОВЕРНОСТИ: это эвристический индекс имён и AST; он не доказывает runtime-поведение, динамические импорты или реальные API-вызовы.")
    result = "\n".join(lines)
    if len(result) > max_chars:
        result = result[:max_chars - 40] + "\n[Профиль сокращён по лимиту контекста.]"
    return result
