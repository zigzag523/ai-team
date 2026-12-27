#!/usr/bin/env python3
"""Offline structural and syntax check for a source checkout."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = [
    "AGENTS.md",
    "README.md",
    ".codex/tools/ai_team_orchestrator.py",
    ".codex/agents/project_analyst.toml",
    ".codex/agents/bug_analyst.toml",
    ".codex/agents/python_engineer.toml",
    ".codex/agents/security_reviewer.toml",
    ".codex/agents/test_engineer.toml",
    "ai_team/__init__.py",
    "ai_team/codex_usage.py",
    "ai_team/project_intelligence.py",
    "ai_team/router_patch.py",
    "ai_team/supervision.py",
    "ai_team/supervisor.py",
    "ai_team/dispatcher.py",
    "ai_team/leases.py",
    "ai_team/notify.py",
    "ai_team/config_health.py",
    "scripts/ai-team-service",
    "scripts/termux/boot/50-ai-team.sh",
    "scripts/termux/setup.sh",
    "llm_router.py",
    "tests",
]


def main() -> int:
    missing = [item for item in REQUIRED if not (ROOT / item).exists()]
    if missing:
        for item in missing:
            print(f"[MISSING] {item}")
        return 1
    if sys.version_info < (3, 11):
        print("[FAIL] Требуется Python 3.11 или новее.")
        return 1

    sources = sorted(ROOT.rglob("*.py"))
    ignored = {".venv", "venv", "__pycache__", ".pytest_cache", ".git"}
    sources = [p for p in sources if not any(part in ignored for part in p.parts)]
    errors = []
    for path in sources:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            errors.append((path.relative_to(ROOT), str(exc)))
    if errors:
        for path, error in errors:
            print(f"[SYNTAX FAIL] {path}: {error}")
        return 1

    print(f"[OK] Python {sys.version_info.major}.{sys.version_info.minor}")
    print(f"[OK] Required project files: {len(REQUIRED)}")
    print(f"[OK] Python syntax: {len(sources)} files")
    print("[OK] Offline checks completed; no network calls were made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
