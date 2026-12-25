"""One local project-root resolver shared by the CLI and the Telegram controller."""
from __future__ import annotations

import subprocess
from pathlib import Path


def resolve_project_root(
    start: str | Path | None = None,
    *,
    require_git: bool = True,
    fallback: str | Path | None = None,
) -> Path:
    """Resolve the target workspace without network access.

    CLI callers use ``require_git=True``. Telegram uses ``require_git=False``
    with the AI TEAM installation as fallback, but still resolves a Git
    root when the selected directory is inside a repository.
    """
    if start is not None:
        candidate = Path(start).expanduser().resolve()
    elif fallback is not None:
        candidate = Path(fallback).expanduser().resolve()
    else:
        candidate = Path.cwd().resolve()
    if not candidate.is_dir():
        raise RuntimeError("Каталог целевого проекта недоступен.")

    looks_like_git = (candidate / ".git").exists() or any(
        (parent / ".git").exists() for parent in candidate.parents
    )
    if not looks_like_git:
        if require_git:
            raise RuntimeError("Текущий каталог не находится внутри Git-репозитория.")
        return candidate

    proc = subprocess.run(
        ["git", "-C", str(candidate), "rev-parse", "--show-toplevel"],
        text=True, capture_output=True, timeout=10, check=False,
    )
    if proc.returncode != 0 and require_git:
        raise RuntimeError("Текущий каталог не находится внутри Git-репозитория.")
    if proc.returncode != 0:
        return candidate
    root = Path(proc.stdout.strip()).resolve()
    if not root.is_dir():
        raise RuntimeError("Корень Git-репозитория недоступен.")
    return root
