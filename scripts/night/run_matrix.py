#!/usr/bin/env python3
"""Run the NIGHT QA matrix and aggregate per-PR statuses.

Usage:
    python scripts/night/run_matrix.py --repo . --out reports/matrix \
        --profiles pr69,pr70,pr71,pr72,pr73,stack

The matrix never claims CI or external verification.  Aggregate PASS_LOCAL is
only emitted when every required profile is PASS_LOCAL; a missing ref, a
failure or a not-run required profile produces a non-PASS aggregate.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RUNNER = Path(__file__).resolve().parent / "offline_acceptance.py"
DEFAULT_PROFILES = ["pr69", "pr70", "pr71", "pr72", "pr73", "stack"]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha(repo: Path, ref: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                         capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _stack_markers_present(repo: Path, ref: str) -> bool:
    """True when the commit already contains all five PR implementations."""
    markers = (
        "ai_team/skills_v2.py",
        "ai_team/project_intelligence.py",
        "ai_team/progress_dashboard.py",
        "ai_team/team_coordinator.py",
        "ai_team/model_catalog.py",
    )
    if not _sha(repo, ref):
        return False
    return all(
        subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{ref}:{marker}"],
            capture_output=True, check=False,
        ).returncode == 0
        for marker in markers
    )


def build_stack(repo: Path, refs: list[str], work_root: Path) -> str:
    """Merge the PR heads in a throw-away work tree and return the merge commit."""
    work_root.mkdir(parents=True, exist_ok=True)
    worktree = work_root / "stack"
    existing = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain"],
                            capture_output=True, text=True, check=False).stdout
    if f"worktree {worktree}" in existing:
        raise SystemExit(f"stack work tree already exists: {worktree}")
    added = subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach", str(worktree), "HEAD"],
                          capture_output=True, text=True, check=False)
    if added.returncode != 0:
        raise SystemExit(f"could not create stack work tree: {added.stderr.strip()}")
    try:
        for ref in refs:
            merge = subprocess.run(["git", "-C", str(worktree), "merge", "--no-ff", "--no-edit", ref],
                                  capture_output=True, text=True, check=False)
            if merge.returncode != 0:
                raise SystemExit(f"could not merge {ref}: {merge.stderr.strip()}")
        head = subprocess.run(["git", "-C", str(worktree), "rev-parse", "HEAD"],
                             capture_output=True, text=True, check=False)
        return head.stdout.strip()
    finally:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)],
                      capture_output=True, text=True, check=False)


def run_one(repo: Path, profile: str, out_dir: Path, python: str, timeout: float,
            ref_override: str | None, extra_env: dict[str, str]) -> dict[str, Any]:
    cmd = [python, str(RUNNER), "--repo", str(repo), "--profile", profile,
           "--out", str(out_dir), "--timeout", str(timeout)]
    if ref_override:
        cmd += ["--ref", ref_override]
    started = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, env={**os.environ, **extra_env})
    duration = round(time.monotonic() - started, 3)
    report_path = None
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and "report" in line:
            try:
                report_path = Path(json.loads(line)["report"])
            except (ValueError, KeyError):
                pass
            break
    report: dict[str, Any] = {}
    if report_path and report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
    if not report:
        # Fall back to parsing the one-line summary.
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith("{") and "status" in line:
                try:
                    report = json.loads(line)
                except ValueError:
                    pass
                break
    return {
        "profile": profile,
        "status": report.get("status", "NOT_RUN"),
        "exit_code": proc.returncode,
        "duration_s": duration,
        "report": str(report_path) if report_path else "",
        "ref_override": ref_override or None,
        "commit_sha": report.get("request", {}).get("commit_sha"),
        "profile_ref": report.get("profile", {}).get("ref"),
        "stages": [
            {"name": s.get("name"), "status": s.get("status"), "detail": s.get("detail", "")[:500]}
            for s in report.get("stages", [])
        ],
        "blockers": report.get("blockers", []),
        "stdout_tail": proc.stdout[-2000:],
        "stderr_tail": proc.stderr[-2000:],
    }


def aggregate(results: list[dict[str, Any]]) -> str:
    statuses = [r["status"] for r in results]
    required = [r for r in results if r.get("required", True)]
    if any(r["status"] == "BLOCKED_MISSING_REF" for r in required):
        return "BLOCKED_MISSING_REF"
    if any(r["status"] == "FAIL_LOCAL" for r in required):
        return "FAIL_LOCAL"
    if any(r["status"] in {"NOT_RUN", "NOT_VERIFIED_EXTERNAL"} for r in required):
        return "NOT_RUN" if any(r["status"] == "NOT_RUN" for r in required) else "NOT_VERIFIED_EXTERNAL"
    if all(r["status"] == "PASS_LOCAL" for r in required) and len(required) == len(results):
        return "PASS_LOCAL"
    return "NOT_RUN"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the NIGHT QA acceptance matrix.")
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--out", default=None, help="matrix output directory")
    parser.add_argument("--profiles", default=",".join(DEFAULT_PROFILES))
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--stack", choices=["auto", "build", "skip"], default="auto",
                        help="auto: use STACK_REF if present, else build; build: always merge")
    parser.add_argument("--stack-refs", default="6546ff5aaf2680968b70c2756e62e88644e63e05,"
                                                "14f8391a47a9278a1ebfd20d54084badbd8d5d61,"
                                                "ceed9bd644c87066a8c844f43ea492d64967b5ff,"
                                                "214f4ac13475d30483c1886dbb8c6a66517c255b,"
                                                "2ae2f4cb017010a6bc933ee77c4cfd3c2ddd2307")
    parser.add_argument("--json", action="store_true", help="print the aggregate JSON to stdout")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    out_dir = Path(args.out).resolve() if args.out else repo.parent / "night-qa-reports" / "matrix"
    out_dir.mkdir(parents=True, exist_ok=True)
    requested = [p.strip() for p in args.profiles.split(",") if p.strip()]

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import profiles as profiles_module  # noqa: E402

    # Ensure the stack ref exists; use an integrated commit when available,
    # otherwise build the merge from the pinned PR refs.
    stack_ref = getattr(profiles_module, "STACK_REF", "") or ""
    if "stack" in requested and args.stack != "skip":
        if args.stack == "build":
            stack_ref = build_stack(repo, args.stack_refs.split(","), Path(tempfile.gettempdir()) / "night-qa-stack")
            print(f"stack built: {stack_ref}", file=sys.stderr)
        elif not (stack_ref and _sha(repo, stack_ref)):
            if _stack_markers_present(repo, "HEAD"):
                stack_ref = "HEAD"
            else:
                stack_ref = build_stack(repo, args.stack_refs.split(","), Path(tempfile.gettempdir()) / "night-qa-stack")
                print(f"stack built: {stack_ref}", file=sys.stderr)

    results: list[dict[str, Any]] = []
    for profile_id in requested:
        profile = profiles_module.get_profile(profile_id)
        ref_override = stack_ref if profile_id == "stack" else None
        result = run_one(repo, profile_id, out_dir, args.python, args.timeout, ref_override, {})
        result["required"] = profile.required
        result["title"] = profile.title
        results.append(result)
        print(f"{profile_id:6} {result['status']:28} {result['duration_s']:8.1f}s  {result['commit_sha'] or '-'}")

    aggregate_status = aggregate(results)
    matrix = {
        "schema_version": "1.0",
        "task_id": "NIGHT-GPT4-QA-001",
        "generated_at": _utc_now(),
        "repo": str(repo),
        "aggregate_status": aggregate_status,
        "profiles": results,
        "not_verified": [
            "GitHub Actions / CI (billing-blocked; never claimed)",
            "live provider calls, Telegram or production traffic (forbidden)",
            "merge/deploy/release (forbidden)",
        ],
    }
    report_path = out_dir / f"matrix-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    report_path.write_text(json.dumps(matrix, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines = [
        "# NIGHT QA matrix — aggregate: **" + aggregate_status + "**",
        "",
        f"- generated: {matrix['generated_at']}",
        f"- repo: `{repo}`",
        f"- profiles: {', '.join(requested)}",
        "",
        "| profile | status | SHA | seconds | failing stages |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        failing = ", ".join(s["name"] for s in r["stages"] if s["status"] == "FAIL_LOCAL") or "—"
        lines.append(f"| {r['profile']} | {r['status']} | `{r['commit_sha'] or '-'}` | "
                     f"{r['duration_s']:.1f} | {failing} |")
    lines.extend(["", f"machine-readable: `{report_path}`,", f"per-profile reports: `{out_dir}`"])
    (out_dir / "matrix-summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(matrix, ensure_ascii=False, indent=2))
    else:
        print(f"aggregate: {aggregate_status}")
        print(f"report: {report_path}")
    return 0 if aggregate_status == "PASS_LOCAL" else (1 if aggregate_status == "FAIL_LOCAL" else 2)


if __name__ == "__main__":
    raise SystemExit(main())