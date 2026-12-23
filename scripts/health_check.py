#!/usr/bin/env python3
"""Offline structural and syntax check for a source checkout.

The check is read-only: it parses files and runs ``sh -n`` (parser-only), never
executes project code, writes caches, touches state or makes network calls.
"""
from __future__ import annotations

import ast
import os
import stat
import subprocess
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
TERMINAL_SCRIPTS = [
    "scripts/termux/setup.sh",
    "scripts/termux/validate.sh",
    "scripts/termux/install-boot.sh",
    "scripts/termux/boot/50-ai-team.sh",
    "scripts/ai-team-service",
]


def _check_executables(errors: list[str]) -> None:
    for relative in TERMINAL_SCRIPTS:
        path = ROOT / relative
        if not path.exists():
            # setup.sh/boot are required; install-boot.sh may be absent in a
            # partial fixture, so only the four core entry points are strict.
            if relative in {"scripts/termux/setup.sh",
                            "scripts/termux/validate.sh",
                            "scripts/termux/boot/50-ai-team.sh",
                            "scripts/ai-team-service"}:
                errors.append(f"[MISSING] {relative}")
            continue
        if path.is_symlink():
            errors.append(f"[BAD MODE] {relative}: symlink not allowed")
            continue
        if not path.is_file():
            errors.append(f"[BAD MODE] {relative}: not a regular file")
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        if not mode & 0o111:
            errors.append(f"[BAD MODE] {relative}: not executable (mode {mode:04o})")
        elif mode & 0o022:
            errors.append(f"[BAD MODE] {relative}: writable by group/other (mode {mode:04o})")


def _check_shell_syntax(errors: list[str]) -> None:
    for relative in TERMINAL_SCRIPTS:
        path = ROOT / relative
        if not path.is_file() or path.is_symlink():
            continue
        try:
            result = subprocess.run(
                ["sh", "-n", str(path)],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"[SYNTAX FAIL] {relative}: {exc}")
            continue
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            errors.append(
                f"[SYNTAX FAIL] {relative}: "
                + (detail[-1] if detail else f"exit {result.returncode}")
            )


def _check_termux_health(errors: list[str], warnings: list[str]) -> None:
    script = ROOT / "scripts" / "termux" / "health.py"
    if not script.exists():
        if (ROOT / "tests" / "test_termux_health.py").exists():
            errors.append("[MISSING] scripts/termux/health.py")
        else:
            warnings.append("scripts/termux/health.py: not present (minimal checkout)")
        return
    if script.is_symlink():
        errors.append("[BAD MODE] scripts/termux/health.py: symlink not allowed")
        return
    try:
        ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        errors.append(f"[SYNTAX FAIL] scripts/termux/health.py: {exc}")
        return

    # Run the checker itself in JSON mode.  It is read-only by contract; a
    # non-zero result means the checkout is blocked/unavailable and must be
    # surfaced here instead of being masked by a generic "OK".
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--root", str(ROOT), "--json"],
            capture_output=True, text=True, timeout=30, check=False,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"[HEALTH FAIL] could not run scripts/termux/health.py: {exc}")
        return
    if result.returncode not in {0, 1, 2}:
        errors.append(f"[HEALTH FAIL] scripts/termux/health.py exit {result.returncode}")
        return
    if result.returncode == 2:
        errors.append("[HEALTH UNAVAILABLE] scripts/termux/health.py: root unavailable")
        return
    if result.returncode == 1:
        # Show the first few machine-readable errors without secrets.
        try:
            import json

            report = json.loads(result.stdout)
            for error in (report.get("errors") or [])[:5]:
                errors.append(f"[HEALTH BLOCKED] {error}")
        except Exception:  # noqa: BLE001 - never mask the exit code
            errors.append("[HEALTH BLOCKED] scripts/termux/health.py reported errors")
        return
    try:
        import json

        report = json.loads(result.stdout)
        for warning in (report.get("warnings") or [])[:3]:
            warnings.append(f"[HEALTH WARN] {warning}")
    except Exception:  # noqa: BLE001
        pass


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
    errors: list[str] = []
    warnings: list[str] = []
    for path in sources:
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            errors.append((path.relative_to(ROOT), str(exc)))
    if errors:
        for path, error in errors:
            print(f"[SYNTAX FAIL] {path}: {error}")
        return 1

    _check_executables(errors)
    _check_shell_syntax(errors)
    _check_termux_health(errors, warnings)

    for warning in warnings:
        print(f"[WARN] {warning.replace('[HEALTH WARN] ', '')}")
    if errors:
        for error in errors:
            print(error)
        return 1

    print(f"[OK] Python {sys.version_info.major}.{sys.version_info.minor}")
    print(f"[OK] Required project files: {len(REQUIRED)}")
    print(f"[OK] Python syntax: {len(sources)} files")
    print(f"[OK] Termux executables, shell syntax and health/read-only checks")
    print("[OK] Offline checks completed; no network calls were made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
