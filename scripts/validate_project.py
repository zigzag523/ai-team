#!/usr/bin/env python3
"""Manual, multi-PR validation runner for the private AI Team repository.

The runner never checks out a branch over the user's working tree. It fetches
GitHub refs, tests detached temporary worktrees, and writes a redacted summary
outside the repository.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

REPOSITORY = "zigzag523/ai-team"
ROOT = Path(__file__).resolve().parents[1]
PR_LIMIT = 200
DEFAULT_TIMEOUT = 1200

# Cross-cutting suites that are not obvious from the changed file's basename.
RELATED_TESTS: dict[str, set[str]] = {
    "llm_router": {
        "test_llm_router_usage.py",
        "test_universal_router.py",
        "test_router_reliability.py",
    },
    "provider_platform": {
        "test_provider_platform.py",
        "test_universal_router.py",
        "test_llm_router_usage.py",
    },
    "dispatcher": {
        "test_dispatcher_recovery.py",
        "test_completion_regressions.py",
    },
    "leases": {
        "test_dispatcher_recovery.py",
        "test_completion_regressions.py",
    },
    "ai_team_orchestrator": {
        "test_ai_team_orchestrator.py",
        "test_completion_regressions.py",
    },
    "agent_result": {"test_agent_result.py"},
    "skills": {"test_skills.py", "test_ai_team_orchestrator.py"},
}


def run(
    command: Sequence[str],
    cwd: Path,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )


def git(root: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return run(["git", "-C", str(root), *args], root, timeout=timeout)


def require_success(proc: subprocess.CompletedProcess[str], what: str) -> str:
    if proc.returncode != 0:
        # Never persist or echo arbitrary tool output: Git/CLI errors can contain
        # private remote URLs or credentials supplied by the local environment.
        raise RuntimeError(f"{what} failed (exit {proc.returncode})")
    return proc.stdout.strip()


def parse_git_version(output: str) -> tuple[int, int, int]:
    """Extract a Git semantic version from 'git --version' output."""
    match = re.search(r"\b(\d+)\.(\d+)(?:\.(\d+))?", output)
    if not match:
        raise RuntimeError("could not parse Git version")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))


def sanitize(text: str) -> str:
    text = re.sub(
        r"(?i)(api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|authorization|bearer)(\s*[:=]\s*|\s+)[^\s,;]+",
        r"\1\2[REDACTED]",
        text,
    )
    text = re.sub(r"\b(?:sk|gh[pousr]_[A-Za-z0-9]{12,})[A-Za-z0-9_-]*\b", "[REDACTED]", text)
    return text


def validation_env(worktree: Path) -> dict[str, str]:
    """Build a clean test environment without the owner's credentials or config."""
    home = worktree / ".validator-home"
    tmp = home / "tmp"
    config = home / ".config"
    state = home / ".local" / "state"
    cache = home / ".cache"
    for directory in (tmp, config, state, cache):
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            pass

    # Deliberately allow-list only runtime essentials. Provider keys, GitHub
    # tokens, user PYTHONPATH, and personal XDG paths are not inherited.
    allowed = (
        "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
        "PREFIX", "ANDROID_ROOT", "ANDROID_DATA", "LD_LIBRARY_PATH",
        "SYSTEMROOT", "WINDIR",
    )
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(config),
        "XDG_STATE_HOME": str(state),
        "XDG_CACHE_HOME": str(cache),
        "TMPDIR": str(tmp),
        "TMP": str(tmp),
        "TEMP": str(tmp),
        "PYTHONPATH": str(worktree),
        "PYTHONDONTWRITEBYTECODE": "1",
        "CI": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GH_PROMPT_DISABLED": "1",
    })
    return env


def select_affected_tests(
    changed_paths: Sequence[str],
    test_paths: Sequence[str],
) -> tuple[list[str], bool]:
    """Return matching test files and whether a full-suite fallback is required."""
    available = {Path(path).name: path for path in test_paths}
    selected: set[str] = set()
    full_suite = False

    for raw_path in changed_paths:
        path = Path(raw_path)
        normalized = path.as_posix()

        if normalized.startswith("tests/") and normalized.endswith(".py"):
            if normalized in test_paths:
                selected.add(normalized)
            continue

        if normalized in {"pyproject.toml", "requirements-dev.txt", "setup.py", "tox.ini"}:
            full_suite = True
            continue

        if path.suffix != ".py":
            continue

        stem = path.stem
        if stem in {"__init__", "conftest"}:
            full_suite = True
            continue

        matches = {
            test_path
            for filename, test_path in available.items()
            if filename.removeprefix("test_").removesuffix(".py") == stem
            or filename.removeprefix("test_").removesuffix(".py").startswith(stem + "_")
        }
        matches.update(
            test_path
            for filename, test_path in available.items()
            if filename in RELATED_TESTS.get(stem, set())
        )

        if matches:
            selected.update(matches)
        elif not normalized.startswith(("docs/", "examples/")):
            # Any unmapped production Python file is conservatively treated as
            # cross-cutting, regardless of its package/directory name.
            full_suite = True

    return sorted(selected), full_suite


def record_check(
    result: dict[str, Any],
    label: str,
    command: Sequence[str],
    cwd: Path,
    *,
    timeout: int,
    env: dict[str, str],
    verbose: bool,
) -> bool:
    started = time.monotonic()
    try:
        proc = run(command, cwd, timeout=timeout, env=env)
        duration = round(time.monotonic() - started, 2)
        passed = proc.returncode == 0
        item: dict[str, Any] = {
            "name": label,
            "status": "passed" if passed else "failed",
            "exit_code": proc.returncode,
            "duration_seconds": duration,
            "command": list(command),
        }
        if not passed and verbose:
            item["diagnostic_tail"] = sanitize("\n".join((proc.stdout or "").splitlines()[-12:]))
        result.setdefault("checks", []).append(item)
        mark = "OK" if passed else "FAIL"
        print(f"    [{mark}] {label} ({duration:.1f}s)")
        if not passed and verbose:
            for line in item.get("diagnostic_tail", "").splitlines():
                print(f"         {line}")
        return passed
    except subprocess.TimeoutExpired:
        duration = round(time.monotonic() - started, 2)
        result.setdefault("checks", []).append({
            "name": label,
            "status": "timeout",
            "duration_seconds": duration,
            "command": list(command),
        })
        print(f"    [TIMEOUT] {label} (лимит {timeout}s)")
        return False
    except OSError as exc:
        result.setdefault("checks", []).append({
            "name": label,
            "status": "error",
            "error_type": type(exc).__name__,
            "command": list(command),
        })
        print(f"    [ERROR] {label}: {type(exc).__name__}")
        return False


def tracked_shell_files(worktree: Path) -> list[tuple[str, str]]:
    proc = git(worktree, "ls-files", "-z")
    require_success(proc, "git ls-files")
    found: list[tuple[str, str]] = []
    for raw in proc.stdout.split("\0"):
        if not raw:
            continue
        path = Path(raw)
        if path.suffix != ".sh" and path.name not in {"ai-team", "ai-team-service"}:
            continue
        file_path = worktree / path
        try:
            first_line = file_path.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
        except OSError:
            continue
        shebang = first_line[0] if first_line else ""
        shell = "bash" if "bash" in shebang else "sh"
        found.append((raw, shell))
    return found


def run_shell_checks(
    result: dict[str, Any],
    worktree: Path,
    *,
    timeout: int,
    env: dict[str, str],
    verbose: bool,
) -> bool:
    files = tracked_shell_files(worktree)
    if not files:
        result.setdefault("checks", []).append({
            "name": "shell syntax",
            "status": "passed",
            "detail": "no tracked shell scripts",
        })
        print("    [OK] shell syntax (нет shell-файлов)")
        return True

    ok = True
    for path, shell in files:
        ok = record_check(
            result,
            f"shell syntax: {path}",
            [shell, "-n", path],
            worktree,
            timeout=timeout,
            env=env,
            verbose=verbose,
        ) and ok
    return ok


def run_common_checks(
    result: dict[str, Any],
    worktree: Path,
    *,
    timeout: int,
    verbose: bool,
    include_collect: bool = True,
) -> bool:
    env = validation_env(worktree)
    python = sys.executable
    checks = [
        ("offline health check", [python, "scripts/health_check.py"]),
        (
            "Python compileall",
            [python, "-m", "compileall", "-q", "ai_team", "tests", "scripts", ".codex/tools", "llm_router.py"],
        ),
    ]
    if include_collect:
        checks.append(("pytest collection (all tests)", [python, "-m", "pytest", "--collect-only", "-q"]))
    checks.extend([
        ("AI Team CLI help", [python, "-m", "ai_team", "--help"]),
        ("Router CLI help", [python, "llm_router.py", "--help"]),
    ])

    ok = True
    for label, command in checks:
        ok = record_check(
            result,
            label,
            command,
            worktree,
            timeout=timeout,
            env=env,
            verbose=verbose,
        ) and ok
    ok = run_shell_checks(result, worktree, timeout=timeout, env=env, verbose=verbose) and ok
    return ok


def create_worktree(root: Path, path: Path, ref: str) -> None:
    proc = git(root, "-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach", str(path), ref, timeout=180)
    require_success(proc, f"create worktree {ref}")


def remove_worktree(root: Path, path: Path) -> None:
    if path.exists():
        # Remove only this temporary worktree; do not prune the user's others.
        git(root, "worktree", "remove", "--force", str(path), timeout=180)


def validate_main(root: Path, temp_root: Path, report: dict[str, Any], args: argparse.Namespace) -> bool:
    ref = "refs/remotes/origin/main"
    if git(root, "show-ref", "--verify", "--quiet", ref).returncode != 0:
        report["main"] = {"status": "blocked", "reason": "origin/main was not fetched"}
        print("[BLOCKED] main: origin/main не найден")
        return False

    worktree = temp_root / "main"
    entry: dict[str, Any] = {"ref": ref, "checks": []}
    report["main"] = entry
    print("\n=== MAIN: полная базовая проверка ===")
    try:
        create_worktree(root, worktree, ref)
        ok = run_common_checks(entry, worktree, timeout=args.timeout, verbose=args.verbose)
        env = validation_env(worktree)
        ok = record_check(
            entry,
            "full pytest suite on main",
            [sys.executable, "-m", "pytest", "-q"],
            worktree,
            timeout=args.timeout,
            env=env,
            verbose=args.verbose,
        ) and ok
        entry["status"] = "passed" if ok else "failed"
        return ok
    except Exception as exc:
        entry["status"] = "error"
        entry["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        print(f"[ERROR] main: {type(exc).__name__}")
        return False
    finally:
        remove_worktree(root, worktree)


def validate_ref(
    root: Path,
    temp_root: Path,
    *,
    label: str,
    ref: str,
    base_ref: str,
    changed_paths: list[str] | None,
    report_entry: dict[str, Any],
    args: argparse.Namespace,
) -> bool:
    safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", label)[:80]
    worktree = temp_root / safe_label
    report_entry["ref"] = ref
    report_entry["base_ref"] = base_ref
    report_entry["checks"] = []
    ok = True

    try:
        base_sha = require_success(git(root, "merge-base", base_ref, ref), "git merge-base")
        head_sha = require_success(git(root, "rev-parse", f"{ref}^{{commit}}"), "git rev-parse")
        report_entry["base_sha"] = base_sha
        report_entry["head_sha"] = head_sha

        # Build a local, unreferenced synthetic merge commit so tests run on
        # the exact target-branch + PR combination, not only on the stale PR tip.
        merge_proc = git(root, "merge-tree", "--write-tree", base_ref, ref, timeout=180)
        merge_ok = merge_proc.returncode == 0
        test_ref = ref
        if merge_ok:
            tree_sha = (merge_proc.stdout or "").splitlines()[0].strip()
            if not re.fullmatch(r"[0-9a-f]{40,64}", tree_sha):
                raise RuntimeError("merge-tree did not return a valid tree object")
            merge_commit_proc = git(
                root,
                "-c", "user.name=AI Team Validation",
                "-c", "user.email=validation@local.invalid",
                "commit-tree", tree_sha,
                "-p", base_ref,
                "-p", ref,
                "-m", f"Local validation merge: {label}",
                timeout=120,
            )
            merge_sha = require_success(merge_commit_proc, "create local validation merge")
            test_ref = merge_sha
            report_entry["synthetic_merge_sha"] = merge_sha
        report_entry["checks"] = report_entry.get("checks", [])
        report_entry["checks"].append({
            "name": "mergeability against target",
            "status": "passed" if merge_ok else "failed",
            "exit_code": merge_proc.returncode,
        })
        print(f"    [{'OK' if merge_ok else 'CONFLICT'}] mergeability against target")
        if not merge_ok:
            print("    [INFO] конфликт: остальные проверки выполняются на PR head")
        ok = merge_ok and ok

        create_worktree(root, worktree, test_ref)
        env = validation_env(worktree)

        changed_proc = git(root, "diff", "--name-only", "-z", f"{base_sha}..{head_sha}")
        require_success(changed_proc, "git diff --name-only")
        paths = [p for p in changed_proc.stdout.split("\0") if p]
        report_entry["changed_paths"] = paths
        print(f"\n=== {label}: {len(paths)} изменённых файлов ===")

        ok = record_check(
            report_entry,
            "git diff --check",
            ["git", "diff", "--check", f"{base_sha}..{head_sha}"],
            worktree,
            timeout=args.timeout,
            env=env,
            verbose=args.verbose,
        ) and ok

        ok = run_common_checks(
            report_entry,
            worktree,
            timeout=args.timeout,
            verbose=args.verbose,
        ) and ok

        test_files = sorted(
            p.relative_to(worktree).as_posix()
            for p in (worktree / "tests").rglob("test_*.py")
            if p.is_file()
        ) if (worktree / "tests").exists() else []

        if args.full:
            test_command = [sys.executable, "-m", "pytest", "-q"]
            test_label = "full pytest suite"
        else:
            selected, needs_full = select_affected_tests(paths, test_files)
            report_entry["selected_tests"] = selected
            if needs_full:
                test_command = [sys.executable, "-m", "pytest", "-q"]
                test_label = "full pytest suite (safe fallback: no complete test mapping)"
            elif selected:
                test_command = [sys.executable, "-m", "pytest", "-q", *selected]
                test_label = f"affected pytest tests ({len(selected)} files)"
            else:
                test_command = []
                test_label = ""

        if test_command:
            ok = record_check(
                report_entry,
                test_label,
                test_command,
                worktree,
                timeout=args.timeout,
                env=env,
                verbose=args.verbose,
            ) and ok
        else:
            report_entry["checks"].append({
                "name": "affected pytest tests",
                "status": "not_required",
                "detail": "no production or test code changed; full test collection passed separately",
            })
            print("    [SKIP] запуск тестов: изменились только документы/неисполняемые файлы")

        report_entry["status"] = "passed" if ok else "failed"
        return ok
    except Exception as exc:
        report_entry["status"] = "error"
        report_entry["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        print(f"[ERROR] {label}: {type(exc).__name__}")
        return False
    finally:
        remove_worktree(root, worktree)


def preflight(root: Path) -> None:
    if not root.is_dir():
        raise RuntimeError(f"repository root not found: {root}")
    top = require_success(git(root, "rev-parse", "--show-toplevel"), "git rev-parse")
    if Path(top).resolve() != root.resolve():
        raise RuntimeError("validator must run from its own AI Team repository checkout")

    remote = require_success(git(root, "remote", "get-url", "origin"), "git remote origin").lower()
    if not (
        remote.endswith("github.com/zigzag523/ai-team")
        or remote.endswith("github.com/zigzag523/ai-team.git")
        or remote.endswith("github.com:zigzag523/ai-team")
        or remote.endswith("github.com:zigzag523/ai-team.git")
    ):
        raise RuntimeError("origin is not the expected private repository zigzag523/ai-team")

    dirty = git(root, "status", "--porcelain=v1", "--untracked-files=normal")
    require_success(dirty, "git status")
    if dirty.stdout.strip():
        raise RuntimeError("working tree is not clean; commit/stash your changes before validation")

    if sys.version_info < (3, 11):
        raise RuntimeError("Python 3.11+ is required; install/update it with pkg install python")

    git_version = require_success(run(["git", "--version"], root, timeout=15), "git --version")
    if parse_git_version(git_version) < (2, 38, 0):
        raise RuntimeError("Git 2.38+ is required for safe synthetic PR merges; run pkg upgrade")

    require_success(
        run([sys.executable, "-m", "pytest", "--version"], root, timeout=30),
        "pytest availability (activate the validator venv and install requirements-dev.txt)",
    )

    if shutil.which("gh") is None:
        raise RuntimeError("GitHub CLI 'gh' is missing; install it in Termux with pkg install gh")
    require_success(run(["gh", "auth", "status", "--hostname", "github.com"], root, timeout=30), "gh auth status")
    repo_info = require_success(
        run(["gh", "repo", "view", REPOSITORY, "--json", "nameWithOwner"], root, timeout=30),
        "gh repo view",
    )
    parsed = json.loads(repo_info)
    if parsed.get("nameWithOwner") != REPOSITORY:
        raise RuntimeError("GitHub CLI authenticated against an unexpected repository")


def fetch_open_prs(root: Path, limit: int) -> list[dict[str, Any]]:
    raw = require_success(
        run([
            "gh", "pr", "list",
            "--repo", REPOSITORY,
            "--state", "open",
            "--limit", str(limit),
            "--json", "number,title,headRefName,baseRefName,isDraft,url",
        ], root, timeout=60),
        "gh pr list",
    )
    prs = json.loads(raw)
    if not isinstance(prs, list):
        raise RuntimeError("gh pr list returned an unexpected payload")
    if len(prs) >= limit:
        raise RuntimeError(
            f"GitHub returned {len(prs)} open PRs (limit reached); increase --limit before claiming full coverage"
        )
    prs.sort(key=lambda item: int(item.get("number", 0)))
    return prs


def fetch_refs(root: Path) -> None:
    proc = git(
        root,
        "fetch",
        "--no-tags",
        "origin",
        "+refs/heads/*:refs/remotes/origin/*",
        timeout=300,
    )
    require_success(proc, "fetch remote branches")


def save_report(report: dict[str, Any]) -> Path:
    state_root = Path(
        os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
    ) / "ai-team" / "validation-reports"
    state_root.mkdir(parents=True, exist_ok=True)
    try:
        state_root.chmod(0o700)
    except OSError:
        pass
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = state_root / f"validation-{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Проверить main и все открытые PR AI Team в отдельных временных worktree."
    )
    parser.add_argument("--full", action="store_true", help="запустить полный pytest на каждой открытой PR-ветке")
    parser.add_argument("--skip-main", action="store_true", help="пропустить базовую проверку main и сразу перейти к открытым PR")
    parser.add_argument("--pr", type=int, help="проверить только указанный открытый PR (main baseline остаётся)")
    parser.add_argument("--include-unlinked-branches", action="store_true", help="дополнительно проверить remote-ветки без открытого PR")
    parser.add_argument("--limit", type=int, default=PR_LIMIT, help=f"максимум открытых PR (по умолчанию {PR_LIMIT})")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"таймаут каждой проверки в секундах (по умолчанию {DEFAULT_TIMEOUT})")
    parser.add_argument("--verbose", action="store_true", help="показывать сокращённый и замаскированный хвост ошибок")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.limit < 1 or args.limit > 1000:
        print("[FATAL] --limit должен быть в диапазоне 1..1000")
        return 2
    if args.timeout < 30:
        print("[FATAL] --timeout должен быть не меньше 30 секунд")
        return 2

    report: dict[str, Any] = {
        "repository": REPOSITORY,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.version.split()[0],
        "mode": "full-per-pr" if args.full else "main-full-plus-pr-affected-tests",
        "prs": [],
        "unlinked_branches": [],
    }

    try:
        preflight(ROOT)
        print(f"[INFO] Репозиторий: {REPOSITORY}")
        print("[INFO] Рабочее дерево чистое; исходные ветки не переключаются.")
        fetch_refs(ROOT)
        prs = fetch_open_prs(ROOT, args.limit)
        if args.pr is not None:
            prs = [pr for pr in prs if int(pr.get("number", -1)) == args.pr]
            if not prs:
                raise RuntimeError(f"open PR #{args.pr} not found")

        with tempfile.TemporaryDirectory(prefix="ai-team-validation-") as temp_dir:
            temp_root = Path(temp_dir)
            if args.skip_main:
                report["main"] = {"status": "skipped", "reason": "explicit --skip-main"}
                print("\\n=== MAIN: пропущен по --skip-main ===")
                overall_ok = True
            else:
                overall_ok = validate_main(ROOT, temp_root, report, args)

            pr_head_names: set[str] = set()
            for pr in prs:
                number = int(pr["number"])
                head_name = str(pr.get("headRefName") or "")
                base_name = str(pr.get("baseRefName") or "")
                title = str(pr.get("title") or f"PR #{number}")
                label = f"PR #{number} — {title}"
                entry: dict[str, Any] = {
                    "number": number,
                    "title": title,
                    "url": pr.get("url"),
                    "head_branch": head_name,
                    "base_branch": base_name,
                    "draft": bool(pr.get("isDraft", False)),
                }
                report["prs"].append(entry)
                if head_name:
                    pr_head_names.add(head_name)

                if not base_name:
                    entry.update(status="blocked", error="base branch name is missing")
                    print(f"\n[BLOCKED] {label}: нет base branch")
                    overall_ok = False
                    continue

                base_check = git(ROOT, "check-ref-format", "--branch", base_name)
                base_ref = f"refs/remotes/origin/{base_name}"
                head_ref = f"refs/ai-team-validation/pr/{number}"
                if base_check.returncode != 0 or git(ROOT, "show-ref", "--verify", "--quiet", base_ref).returncode != 0:
                    entry.update(status="blocked", error="target branch is missing or invalid")
                    print(f"\n[BLOCKED] {label}: целевая ветка {base_name} отсутствует")
                    overall_ok = False
                    continue
                fetch_head = git(
                    ROOT,
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"+refs/pull/{number}/head:{head_ref}",
                    timeout=180,
                )
                if fetch_head.returncode != 0 or git(ROOT, "show-ref", "--verify", "--quiet", head_ref).returncode != 0:
                    entry.update(status="blocked", error="GitHub PR head ref could not be fetched")
                    print(f"\n[BLOCKED] {label}: GitHub PR ref не получен")
                    overall_ok = False
                    continue

                ok = validate_ref(
                    ROOT,
                    temp_root,
                    label=label,
                    ref=head_ref,
                    base_ref=base_ref,
                    changed_paths=None,
                    report_entry=entry,
                    args=args,
                )
                overall_ok = ok and overall_ok

            if args.include_unlinked_branches:
                branch_proc = git(ROOT, "for-each-ref", "--format=%(refname:strip=3)", "refs/remotes/origin")
                require_success(branch_proc, "list remote branches")
                branches = sorted({
                    line.strip()
                    for line in branch_proc.stdout.splitlines()
                    if line.strip() and line.strip() not in {"main", "HEAD"} and line.strip() not in pr_head_names
                })
                for branch in branches:
                    ref = f"refs/remotes/origin/{branch}"
                    entry = {"branch": branch}
                    report["unlinked_branches"].append(entry)
                    base_ref = "refs/remotes/origin/main"
                    ok = validate_ref(
                        ROOT,
                        temp_root,
                        label=f"branch {branch}",
                        ref=ref,
                        base_ref=base_ref,
                        changed_paths=None,
                        report_entry=entry,
                        args=args,
                    )
                    overall_ok = ok and overall_ok

        report["status"] = "passed" if overall_ok else "failed"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report_path = save_report(report)
        passed_prs = sum(p.get("status") == "passed" for p in report["prs"])
        failed_prs = sum(p.get("status") != "passed" for p in report["prs"])
        print("\n=== ИТОГ ===")
        print(f"main: {report.get('main', {}).get('status', 'unknown')}")
        print(f"открытых PR проверено: {len(report['prs'])}; успешно: {passed_prs}; с проблемами: {failed_prs}")
        if report["unlinked_branches"]:
            print(f"дополнительных remote-веток: {len(report['unlinked_branches'])}")
        print(f"JSON-отчёт: {report_path}")
        print("Важно: зелёная локальная проверка не заменяет обязательные GitHub Actions и review.")
        return 0 if overall_ok else 1

    except Exception as exc:
        report["status"] = "error"
        report["error"] = f"{type(exc).__name__}: validation preflight or runner failed"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        print(f"[FATAL] {type(exc).__name__}: validation preflight or runner failed")
        try:
            report_path = save_report(report)
            print(f"Отчёт: {report_path}")
        except OSError:
            pass
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
