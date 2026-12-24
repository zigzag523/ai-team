#!/usr/bin/env python3
"""Offline health check for the AI TEAM Termux deployment.

This is deliberately local and non-destructive: it checks required files, the
Python version and free disk space.  It does not contact a provider, read logs
or modify the workspace.  Disk pressure is a reliability signal for Termux where
background work and build artifacts compete with the system; callers should use
the returned threshold as an alert, not as an automatic cleanup trigger.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

REQUIRED = (
    "ai_team/__init__.py",
    ".codex/tools/ai_team_orchestrator.py",
    "scripts/ai-team-service",
    "scripts/termux/setup.sh",
    "scripts/termux/validate.sh",
)
MIN_PYTHON = (3, 11)


def collect(root: Path, disk_limit: float = 90.0) -> dict[str, Any]:
    root = root.expanduser().resolve()
    errors: list[str] = []
    missing = [item for item in REQUIRED if not (root / item).exists()]
    if missing:
        errors.append("missing required files: " + ", ".join(missing))
    if sys.version_info < MIN_PYTHON:
        errors.append(
            f"Python {sys.version_info.major}.{sys.version_info.minor} < "
            f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}"
        )

    usage: dict[str, int | float] | None = None
    try:
        usage = shutil.disk_usage(root)
        used_percent = 100.0 * usage.used / usage.total if usage.total else 100.0
        if used_percent >= disk_limit:
            errors.append(
                f"disk {used_percent:.1f}% >= limit {disk_limit:.1f}%"
            )
    except OSError as exc:
        errors.append(f"disk check failed: {exc}")

    return {
        "root": str(root),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "disk": {
            "total_bytes": usage.total if usage else None,
            "used_bytes": usage.used if usage else None,
            "free_bytes": usage.free if usage else None,
            "used_percent": round(100.0 * usage.used / usage.total, 2)
            if usage and usage.total else None,
            "limit_percent": float(disk_limit),
        },
        "missing": missing,
        "ok": not errors,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]),
                        help="AI TEAM source root")
    parser.add_argument("--disk-limit", type=float, default=90.0,
                        help="warn/fail when disk usage reaches this percent")
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    args = parser.parse_args(argv)

    report = collect(Path(args.root), args.disk_limit)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print(f"root: {report['root']}")
        print(f"python: {report['python']}")
        if report["disk"]["used_percent"] is not None:
            print(
                "disk: "
                f"{report['disk']['used_percent']:.2f}% used "
                f"({report['disk']['free_bytes']} free), limit "
                f"{report['disk']['limit_percent']:.1f}%"
            )
        if report["missing"]:
            print("missing: " + ", ".join(report["missing"]))
        if report["ok"]:
            print("[OK] offline health checks completed")
        else:
            for error in report["errors"]:
                print(f"[FAIL] {error}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())