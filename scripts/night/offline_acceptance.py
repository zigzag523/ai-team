#!/usr/bin/env python3
"""Offline acceptance runner for AI TEAM PRs (NIGHT-GPT4-QA-001).

The runner is a read-only inspector of a source Git work tree.  For every run it:

1. snapshots the source (HEAD, branch, tracked/untracked diff, worktree list),
2. verifies that the requested ref exists and resolves to a commit,
3. creates an isolated temporary work tree at that exact SHA,
4. runs compileall, the project health check and pytest suites in that work tree,
5. enforces offline mode with a process-wide socket guard plus dead proxy vars,
6. writes a JSON/Markdown report with exit codes, versions, SHA and timings,
7. removes only the work tree it created and re-verifies that the source is
   unchanged (HEAD, branch, diff, worktree list).

It never checks out, commits, pushes, merges or deletes branches in the source
repository, and it never touches work trees it did not create.

Status values (see docs/NIGHT_QA_MATRIX.md):

PASS_LOCAL                  every required stage passed in an offline, isolated run
FAIL_LOCAL                  a required stage failed (test failure, timeout,
                           crash, dirty source, missing suite, ineffective offline
                           guard, source changed during the run)
BLOCKED_MISSING_REF         the ref/SHA does not exist in the clone
NOT_RUN                     a required stage/profile was not executed
NOT_VERIFIED_EXTERNAL       the run was not fully offline, so no local PASS is claimed
BLOCKED_DIRTY_WORKTREE      the source work tree had local changes (refused)
BLOCKED_INVALID_REF         the ref argument is malformed or looks like an option

Exit codes: 0 PASS_LOCAL, 1 FAIL_LOCAL, 2 blocked/not-run/not-verified,
3 usage or preflight error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import traceback
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA_VERSION = "1.0"
TASK_ID = "NIGHT-GPT4-QA-001"
RUNNER_VERSION = "1.1.0"
DEFAULT_TIMEOUT = 300.0

STATUS_PASS = "PASS_LOCAL"
STATUS_FAIL = "FAIL_LOCAL"
STATUS_BLOCKED_REF = "BLOCKED_MISSING_REF"
STATUS_NOT_RUN = "NOT_RUN"
STATUS_NOT_VERIFIED = "NOT_VERIFIED_EXTERNAL"
STATUS_DIRTY = "BLOCKED_DIRTY_WORKTREE"
STATUS_INVALID_REF = "BLOCKED_INVALID_REF"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_BLOCKED = 2
EXIT_USAGE = 3

SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,255}$")
FORBIDDEN_REF_CHARS = set(" ~^:?*[\\@{}")


class RunnerError(RuntimeError):
    """Invalid invocation or an unsafe source repository."""

    def __init__(self, message: str, status: str = STATUS_INVALID_REF, exit_code: int = EXIT_USAGE):
        super().__init__(message)
        self.status = status
        self.exit_code = exit_code


# ---------------------------------------------------------------------------
# Git helpers (read-only except the explicit worktree add/remove calls)
# ---------------------------------------------------------------------------


def git(repo: Path, *args: str, check: bool = True, timeout: float = 60.0) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RunnerError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}",
            status=STATUS_BLOCKED_REF,
            exit_code=EXIT_BLOCKED,
        )
    return proc


def is_git_worktree(path: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def source_snapshot(repo: Path) -> dict[str, Any]:
    """Capture everything that must not change during a run."""
    def out(*args: str) -> str:
        return git(repo, *args, check=False).stdout.strip()

    head = out("rev-parse", "HEAD")
    branch = out("symbolic-ref", "-q", "HEAD") or "DETACHED"
    tree = out("rev-parse", "HEAD^{tree}") if head else ""
    status = out("status", "--porcelain=v1", "-uall")
    unstaged = git(repo, "diff", "--binary", check=False).stdout
    staged = git(repo, "diff", "--cached", "--binary", check=False).stdout
    worktrees = out("worktree", "list", "--porcelain")
    return {
        "head": head,
        "branch": branch,
        "tree": tree,
        "status": status,
        "unstaged_sha": hashlib.sha256(unstaged.encode()).hexdigest(),
        "staged_sha": hashlib.sha256(staged.encode()).hexdigest(),
        "worktrees": worktrees,
    }


def snapshot_equal(before: dict[str, Any], after: dict[str, Any], *, include_worktrees: bool = True) -> bool:
    keys = ["head", "branch", "tree", "status", "unstaged_sha", "staged_sha"]
    if include_worktrees:
        keys.append("worktrees")
    return all(before.get(key) == after.get(key) for key in keys)


def validate_ref(ref: str) -> str:
    """Reject option injection, traversal and unusual ref syntax."""
    if not isinstance(ref, str) or not ref:
        raise RunnerError("empty ref", status=STATUS_INVALID_REF, exit_code=EXIT_USAGE)
    if ref.startswith("-"):
        raise RunnerError(f"ref must not start with '-': {ref!r}", status=STATUS_INVALID_REF, exit_code=EXIT_USAGE)
    if ref.startswith("/") or ref.startswith("~") or ".." in ref.split("/"):
        raise RunnerError(f"ref must be a repository-relative ref/SHA, not a path: {ref!r}",
                         status=STATUS_INVALID_REF, exit_code=EXIT_USAGE)
    bad = sorted(FORBIDDEN_REF_CHARS.intersection(ref))
    if bad:
        raise RunnerError(f"ref contains forbidden characters {bad}: {ref!r}",
                         status=STATUS_INVALID_REF, exit_code=EXIT_USAGE)
    if not SAFE_REF_RE.match(ref):
        raise RunnerError(f"ref has unsupported syntax: {ref!r}", status=STATUS_INVALID_REF, exit_code=EXIT_USAGE)
    return ref


def resolve_commit(repo: Path, ref: str) -> tuple[str | None, str]:
    """Return (sha, error).  Never raises for a missing ref."""
    validate_ref(ref)
    proc = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if proc.returncode != 0:
        return None, (proc.stderr or proc.stdout).strip() or "ref does not exist"
    sha = proc.stdout.strip()
    kind = git(repo, "cat-file", "-t", sha, check=False).stdout.strip()
    if kind != "commit":
        return None, f"ref resolves to {kind or 'unknown object'}, not a commit"
    return sha, ""


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _tail(text: str, limit: int = 4000) -> str:
    if text is None:
        return ""
    text = text.replace("\r\n", "\n")
    return text if len(text) <= limit else "...\n" + text[-limit:]


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value)[:80].strip("-") or "ref"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_counts(text: str) -> dict[str, int]:
    """Parse the short pytest summary line, e.g. '1 failed, 2 passed, 3 subtests passed'."""
    counts: dict[str, int] = {}
    for match in re.finditer(r"(\d+)\s+(failed|error|passed|skipped|xfailed|xpassed)\b", text or ""):
        counts[match.group(2)] = counts.get(match.group(2), 0) + int(match.group(1))
    return counts


@dataclass
class Stage:
    name: str
    status: str
    returncode: int | None = None
    duration_s: float = 0.0
    command: list[str] = field(default_factory=list)
    cwd: str = ""
    log: str = ""
    tail: str = ""
    detail: str = ""
    timed_out: bool = False
    crashed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str],
    log_path: Path,
) -> Stage:
    """Run a command, kill the whole process group on timeout, capture logs."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        timed_out = False
        crashed = False
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            out, _ = proc.communicate()
        duration = time.monotonic() - started
        log_file.write(out or b"")
        text = out.decode("utf-8", errors="replace") if out else ""
        if timed_out:
            status, detail = STATUS_FAIL, f"timeout after {timeout:g}s; process group killed"
            returncode: int | None = None
            crashed = False
        elif proc.returncode is not None and proc.returncode < 0:
            status, detail = STATUS_FAIL, f"child process killed by signal {-proc.returncode}"
            returncode = proc.returncode
            crashed = True
        else:
            returncode = proc.returncode
            status = STATUS_PASS if returncode == 0 else STATUS_FAIL
            detail = "" if returncode == 0 else f"exit code {returncode}"
        return Stage(
            name="",
            status=status,
            returncode=returncode,
            duration_s=round(duration, 3),
            command=list(cmd),
            cwd=str(cwd),
            log=str(log_path),
            tail=_tail(text),
            detail=detail,
            timed_out=timed_out,
            crashed=crashed,
        )


# ---------------------------------------------------------------------------
# Offline mode
# ---------------------------------------------------------------------------


def _guard_directory(run_root: Path, scripts_dir: Path) -> Path:
    """Create a private sitecustomize directory that installs the socket guard."""
    guard = run_root / "offline-guard"
    guard.mkdir(parents=True, exist_ok=True)
    shutil.copy2(scripts_dir / "network_guard.py", guard / "network_guard.py")
    (guard / "sitecustomize.py").write_text(
        "import os\n"
        "import sys\n"
        "\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "import network_guard  # noqa: E402,F401  installs the guard on import\n",
        encoding="utf-8",
    )
    return guard


def _offline_env(base: dict[str, str], guard: Path | None, enabled: bool) -> dict[str, str]:
    env = dict(base)
    for var in (
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    ):
        env.pop(var, None)
    if enabled:
        env.update(
            {
                "http_proxy": "http://127.0.0.1:9",
                "https_proxy": "http://127.0.0.1:9",
                "all_proxy": "http://127.0.0.1:9",
                "no_proxy": "localhost,127.0.0.1,::1",
                "NO_PROXY": "localhost,127.0.0.1,::1",
            }
        )
        if guard is not None:
            existing = env.get("PYTHONPATH")
            env["PYTHONPATH"] = str(guard) + (os.pathsep + existing if existing else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


@dataclass
class Profile:
    id: str
    title: str
    ref: str
    suites: tuple[str, ...] = ()
    contracts: tuple[str, ...] = ()
    compile_targets: tuple[str, ...] = ("ai_team", "scripts", "llm_router.py", ".codex/tools")
    health: str = "scripts/health_check.py"
    offline_canary: bool = True
    required: bool = True
    optional_stages: tuple[str, ...] = ()
    notes: str = ""


def load_profile(spec: str | Path) -> Profile:
    data = json.loads(Path(spec).read_text(encoding="utf-8"))
    return Profile(
        id=data["id"],
        title=data.get("title", data["id"]),
        ref=data["ref"],
        suites=tuple(data.get("suites") or ()),
        contracts=tuple(data.get("contracts") or ()),
        compile_targets=tuple(data.get("compile_targets") or ()),
        health=data.get("health") or "",
        offline_canary=bool(data.get("offline_canary", True)),
        required=bool(data.get("required", True)),
        optional_stages=tuple(data.get("optional_stages") or ()),
        notes=data.get("notes", ""),
    )


def _load_builtin_profile(profile_id: str) -> Profile:
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here.parent))
    import profiles  # noqa: E402  (local module next to the runner)

    try:
        return profiles.get_profile(profile_id)
    except KeyError as exc:
        raise RunnerError(f"unknown profile {profile_id!r}", status=STATUS_INVALID_REF, exit_code=EXIT_USAGE) from exc


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class AcceptanceRunner:
    def __init__(
        self,
        *,
        repo: Path,
        profile: Profile,
        out_dir: Path,
        python: str,
        default_timeout: float,
        offline: bool,
        keep_worktree: bool,
        runner_dir: Path,
        night_dir: Path,
        contracts_src: Path | None,
        allow_dirty: bool,
    ) -> None:
        self.repo = repo.resolve()
        self.profile = profile
        self.out_dir = out_dir.resolve()
        self.python = python
        self.default_timeout = default_timeout
        self.offline = offline
        self.keep_worktree = keep_worktree
        self.runner_dir = runner_dir.resolve()
        self.night_dir = night_dir.resolve()
        self.contracts_src = contracts_src.resolve() if contracts_src else None
        self.allow_dirty = allow_dirty

        self.run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        self.work_root = Path()
        self.worktree_path = Path()
        self.report_path = self.out_dir / f"{self.run_id}-{_slug(profile.ref)}.json"
        self.markdown_path = self.out_dir / f"{self.run_id}-{_slug(profile.ref)}.md"
        self.logs_dir = self.work_root / "logs"
        self.stages: list[Stage] = []
        self.blockers: list[str] = []
        self.not_run_details: list[str] = []
        self.started = time.monotonic()
        self.before: dict[str, Any] | None = None
        self.sha: str | None = None
        self.created_worktree = False
        self.contracts_copied = False
        self.guard: Path | None = None
        self.cleaned_up = False
        self.cleanup_error = ""

    # -- helpers ----------------------------------------------------------
    def add_stage(self, stage: Stage) -> None:
        self.stages.append(stage)

    def fail(self, stage_name: str, detail: str, returncode: int | None = None) -> Stage:
        stage = Stage(name=stage_name, status=STATUS_FAIL, returncode=returncode, detail=detail)
        self.add_stage(stage)
        self.blockers.append(detail)
        return stage

    def not_run(self, stage_name: str, detail: str) -> Stage:
        stage = Stage(name=stage_name, status=STATUS_NOT_RUN, detail=detail)
        self.add_stage(stage)
        self.not_run_details.append(detail)
        return stage

    def env(self) -> dict[str, str]:
        return _offline_env(os.environ.copy(), self.guard, self.offline)

    def run_command(
        self,
        name: str,
        cmd: Sequence[str],
        *,
        cwd: Path,
        timeout: float | None = None,
        log_name: str | None = None,
    ) -> Stage:
        timeout = self.default_timeout if timeout is None else timeout
        log_path = self.logs_dir / (log_name or f"{len(self.stages):03d}-{_slug(name)}.log")
        stage = _run_process(cmd, cwd=cwd, timeout=timeout, env=self.env(), log_path=log_path)
        # Store the log path relative to the report directory so reports are portable.
        out_root = getattr(self, "out", None)
        if out_root is not None:
            try:
                stage.log = str(log_path.relative_to(out_root))
            except ValueError:
                pass
        stage.name = name
        self.add_stage(stage)
        return stage

    # -- main flow --------------------------------------------------------
    def execute(self) -> dict[str, Any]:
        try:
            if not is_git_worktree(self.repo):
                raise RunnerError(f"{self.repo} is not a Git working tree", STATUS_INVALID_REF, EXIT_USAGE)
            self.before = source_snapshot(self.repo)
            if self.before["status"] and not self.allow_dirty:
                return self._finish(
                    STATUS_DIRTY,
                    ["source work tree is dirty; refusing to run against a dirty base "
                     f"({len(self.before['status'].splitlines())} changed/untracked entries)"],
                )

            sha, error = resolve_commit(self.repo, self.profile.ref)
            if sha is None:
                return self._finish(STATUS_BLOCKED_REF, [f"ref {self.profile.ref!r} not available: {error}"])
            self.sha = sha

            if self.worktree_path.exists():
                return self._finish(STATUS_FAIL, [f"refusing to reuse existing path {self.worktree_path}"])
            created = git(
                self.repo,
                "worktree", "add", "--detach",
                str(self.worktree_path), sha, check=False,
            )
            if created.returncode != 0:
                return self._finish(STATUS_FAIL, [f"could not create isolated work tree: {created.stderr.strip()}"])
            self.created_worktree = True
            self.worktree_path = self.worktree_path.resolve()

            after_create = source_snapshot(self.repo)
            ref_stage = Stage(
                name="ref",
                status=STATUS_PASS,
                returncode=0,
                command=["git", "-C", str(self.repo), "rev-parse", "--verify", f"{sha}^{{commit}}"],
                cwd=str(self.repo),
                detail=(
                    f"resolved {self.profile.ref!r} to {sha}; source HEAD "
                    f"{self.before['head'][:12]} unchanged, branch {self.before['branch']}"
                ),
            )
            if not snapshot_equal(self.before, after_create, include_worktrees=False):
                ref_stage.status = STATUS_FAIL
                ref_stage.detail = "source work tree changed while creating the isolated work tree"
                self.blockers.append(ref_stage.detail)
            self.add_stage(ref_stage)

            self._run_compileall()
            self._run_health()
            self._run_offline_canary()
            if self.contracts_src and self.profile.contracts:
                self._inject_contracts()

            for suite in self.profile.suites:
                self._run_suite(suite, group="suites")
            for contract in self.profile.contracts:
                self._run_suite(contract, group="contracts")

            self._cleanup_worktree()
            self._persist_logs()
            after = source_snapshot(self.repo)
            # With --keep-worktree the runner's own worktree is intentionally
            # still registered in the source; the audited tree itself must be
            # unchanged (HEAD/branch/index/working tree), but the worktree list
            # necessarily contains our own entry.
            intact = snapshot_equal(self.before, after, include_worktrees=not self.keep_worktree)
            if self.keep_worktree:
                cleanup_detail = "temporary work tree kept (--keep-worktree); source unchanged"
                cleanup_ok = intact
            elif not self.worktree_path.exists():
                cleanup_detail = "temporary work tree removed; source HEAD/branch/diff/worktree list unchanged"
                cleanup_ok = intact
            else:
                cleanup_detail = "temporary work tree could not be removed or source changed during the run"
                cleanup_ok = False
            if self.cleanup_error:
                cleanup_detail = self.cleanup_error
                cleanup_ok = False
            cleanup_stage = Stage(
                name="cleanup",
                status=STATUS_PASS if cleanup_ok else STATUS_FAIL,
                returncode=0 if cleanup_ok else 1,
                detail=cleanup_detail,
                cwd=str(self.repo),
            )
            if not cleanup_ok:
                self.blockers.append(cleanup_stage.detail)
            self.add_stage(cleanup_stage)

            status = self._derive_status()
            if not intact or cleanup_stage.status == STATUS_FAIL:
                status = STATUS_FAIL
            return self._finish(status)
        except RunnerError as exc:
            self._cleanup_worktree()
            return self._finish(exc.status, [str(exc)], exit_code=exc.exit_code)
        except Exception as exc:  # last-resort isolation: never leave a work tree behind
            self._cleanup_worktree()
            return self._finish(
                STATUS_FAIL,
                [f"runner internal error: {type(exc).__name__}: {exc}\n" + traceback.format_exc(limit=8)],
            )
        finally:
            self._persist_logs()

    # -- stages -----------------------------------------------------------
    def _run_compileall(self) -> None:
        if not self.profile.compile_targets:
            self.not_run("compileall", "profile has no compile targets")
            return
        present = [t for t in self.profile.compile_targets if (self.worktree_path / t).exists()]
        missing = [t for t in self.profile.compile_targets if not (self.worktree_path / t).exists()]
        if not present:
            self.not_run("compileall", "none of the compile targets exist in the ref")
            return
        cmd = [self.python, "-m", "compileall", "-q", *present]
        stage = self.run_command("compileall", cmd, cwd=self.worktree_path, log_name="compileall.log")
        if missing:
            stage.detail += "; missing targets (not compiled): " + ", ".join(missing)
            self.not_run_details.append("compileall missing targets: " + ", ".join(missing))
        if stage.status == STATUS_PASS and missing:
            # A partial compile is not a full health claim.
            stage.status = STATUS_NOT_RUN
            stage.detail = "compileall passed for present targets only; " + stage.detail

    def _run_health(self) -> None:
        if not self.profile.health:
            self.not_run("health", "profile has no health check")
            return
        health_path = self.worktree_path / self.profile.health
        if not health_path.exists():
            self.not_run("health", f"health check {self.profile.health!r} is absent in the ref")
            return
        stage = self.run_command("health", [self.python, str(health_path)], cwd=self.worktree_path,
                                log_name="health.log")
        if stage.status == STATUS_PASS:
            stage.detail = "structural/syntax health check passed"

    def _run_offline_canary(self) -> None:
        if not self.profile.offline_canary:
            self.not_run("offline-canary", "profile disables the offline canary")
            return
        if not self.offline:
            self.not_run("offline-canary", "offline mode disabled by --no-offline")
            return
        canary = self.run_command(
            "offline-canary",
            [self.python, str(self.night_dir / "offline_canary.py")],
            cwd=self.work_root,
            log_name="offline-canary.log",
        )
        if canary.status != STATUS_PASS:
            self.blockers.append(
                "offline guard is ineffective: the canary reached the network or crashed"
            )

    def _inject_contracts(self) -> None:
        if self.worktree_path is None or not self.worktree_path.exists():
            return
        destination = self.worktree_path / "tests" / "night" / "contracts"
        if destination.exists():
            self.not_run("contracts", f"{destination} already exists in the ref; contracts not injected")
            return
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.contracts_src, destination)
        self.contracts_copied = True

    def _run_suite(self, suite: str, *, group: str) -> None:
        target = self.worktree_path / suite
        if not target.exists():
            stage = Stage(
                name=f"pytest:{group}:{suite}",
                status=STATUS_FAIL,
                detail="suite path does not exist in the audited ref",
                cwd=str(self.worktree_path),
            )
            self.add_stage(stage)
            self.blockers.append(f"missing suite {suite!r}")
            return
        cmd = [
            self.python, "-m", "pytest", suite,
            "-q", "-p", "no:cacheprovider", "--no-header",
            "-o", "addopts=",
        ]
        stage = self.run_command(
            f"pytest:{group}:{suite}",
            cmd,
            cwd=self.worktree_path,
            log_name=f"pytest-{group}-{_slug(suite)}.log",
        )
        if (not stage.timed_out and stage.returncode is not None
                and stage.returncode not in {0, 1, 2, 3, 4, 5}):
            # Exit codes outside pytest's documented set mean the process died
            # abnormally (os._exit, signal-adjacent wrapper, crash), not a test failure.
            stage.crashed = True
            stage.detail = (stage.detail + "; abnormal process exit" if stage.detail
                            else "abnormal process exit")
        counts = _parse_counts(stage.tail)
        if stage.status == STATUS_PASS:
            if counts:
                stage.detail = (
                    f"{counts.get('passed', 0)} passed, {counts.get('failed', 0)} failed, "
                    f"{counts.get('errors', 0)} errors"
                )
            else:
                stage.detail = "pytest exited 0"
        else:
            bits = []
            if counts:
                bits.append(
                    f"{counts.get('failed', 0)} failed, {counts.get('errors', 0)} errors, "
                    f"{counts.get('passed', 0)} passed"
                )
            stage.detail = "; ".join(bits) if bits else ""
            if not stage.detail:
                stage.detail = stage.detail or "pytest failed"
            if stage.timed_out:
                stage.detail += f" (timeout after {self.default_timeout:g}s)"
            elif "KeyboardInterrupt" in (stage.tail or "") and counts.get("failed", 0) == 0:
                stage.detail = f"interrupted by KeyboardInterrupt after {counts.get('passed', 0)} passed"
            elif stage.returncode not in (0, 1) and counts.get("failed", 0) == 0:
                stage.detail = (f"{stage.detail}; pytest exit code {stage.returncode} with no failure summary"
                                if stage.detail else f"pytest exit code {stage.returncode} with no failure summary")

    def worktree_kept(self) -> bool:
        return self.keep_worktree and self.worktree_path.exists()

    def _cleanup_worktree(self) -> None:
        self.cleanup_error = ""
        if not self.created_worktree or self.keep_worktree:
            return
        if not self.worktree_path.exists():
            self.cleaned_up = True
            return
        proc = git(self.repo, "worktree", "remove", "--force", str(self.worktree_path),
                  check=False, timeout=60)
        if proc.returncode != 0:
            list_proc = git(self.repo, "worktree", "list", "--porcelain", check=False)
            if f"worktree {self.worktree_path}" in list_proc.stdout:
                git(self.repo, "worktree", "prune", check=False, timeout=60)
        if self.worktree_path.exists():
            self.cleanup_error = f"could not remove temporary work tree {self.worktree_path}: {proc.stderr.strip()}"
        else:
            self.cleaned_up = True

    def _persist_logs(self) -> None:
        """Copy logs out of the temp root, then remove the temp root and its work tree."""
        if self.work_root.exists():
            target = self.out_dir / "logs" / self.run_id
            target.mkdir(parents=True, exist_ok=True)
            for log in self.logs_dir.rglob("*"):
                if log.is_file():
                    dest = target / log.relative_to(self.logs_dir)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(log, dest)
                    for stage in self.stages:
                        if stage.log and Path(stage.log).name == log.name:
                            stage.log = f"logs/{self.run_id}/{log.relative_to(self.logs_dir)}"
            for log in self.work_root.rglob("*.log"):
                if log.parent != self.logs_dir:
                    dest = target / log.relative_to(self.work_root)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(log, dest)
        if self.created_worktree and not self.keep_worktree and self.worktree_path.exists():
            self._cleanup_worktree()
        if self.work_root.exists() and not self.keep_worktree:
            shutil.rmtree(self.work_root, ignore_errors=True)

    # -- status / report --------------------------------------------------
    def _derive_status(self) -> str:
        if any(s.status == STATUS_FAIL for s in self.stages):
            return STATUS_FAIL
        if not self.offline:
            return STATUS_NOT_VERIFIED
        if not any(s.name.startswith("pytest:") for s in self.stages):
            return STATUS_NOT_RUN
        required_not_run = [
            s for s in self.stages
            if s.status == STATUS_NOT_RUN
            and (s.name in {"compileall", "health", "offline-canary"} or s.name.startswith("pytest:"))
            and s.name not in self.profile.optional_stages
        ]
        if required_not_run:
            return STATUS_NOT_RUN
        return STATUS_PASS

    def _finish(self, status: str, blockers: list[str] | None = None, exit_code: int | None = None) -> dict[str, Any]:
        blockers = list(blockers or self.blockers)
        if not blockers and status == STATUS_FAIL:
            blockers = [
                f"{s.name}: {s.detail}" for s in self.stages if s.status == STATUS_FAIL
            ] or "one or more required stages failed"
        duration = round(time.monotonic() - self.started, 3)
        if exit_code is None:
            exit_code = {STATUS_PASS: EXIT_OK, STATUS_FAIL: EXIT_FAIL}.get(status, EXIT_BLOCKED)
        report = {
            "schema_version": SCHEMA_VERSION,
            "task_id": TASK_ID,
            "runner_version": RUNNER_VERSION,
            "run_id": self.run_id,
            "generated_at": _utc_now(),
            "duration_s": duration,
            "status": status,
            "exit_code": exit_code,
            "mode": "offline" if self.offline else "network-enabled",
            "offline_enforced": bool(self.offline),
            "profile": {
                "id": self.profile.id,
                "title": self.profile.title,
                "ref": self.profile.ref,
                "required": self.profile.required,
                "notes": self.profile.notes,
            },
            "source": {
                "repo": str(self.repo),
                "head_before": self.before["head"] if self.before else None,
                "branch_before": self.before["branch"] if self.before else None,
                "dirty_before": bool(self.before and self.before["status"]),
                "head_after": None,
                "branch_after": None,
                "dirty_after": None,
                "unchanged": None,
            },
            "request": {
                "ref_input": self.profile.ref,
                "commit_sha": self.sha,
                "worktree": str(self.worktree_path) if self.created_worktree else None,
                "worktree_created": self.created_worktree,
                "worktree_removed": bool(self.created_worktree and not self.keep_worktree and not self.worktree_path.exists()),
                "contracts_injected": self.contracts_copied,
            },
            "tools": {
                "python": sys.version.split()[0],
                "executable": self.python,
                "pytest": self._pytest_version(),
                "runner_version": RUNNER_VERSION,
            },
            "stages": [s.as_dict() for s in self.stages],
            "summary": {
                "passed": sum(1 for s in self.stages if s.status == STATUS_PASS),
                "failed": sum(1 for s in self.stages if s.status == STATUS_FAIL),
                "not_run": sum(1 for s in self.stages if s.status == STATUS_NOT_RUN),
                "blockers": len(blockers),
            },
            "blockers": blockers,
            "not_run": list(self.not_run_details),
            "not_verified": [
                "GitHub Actions / CI (billing-blocked; never claimed)",
                "live provider calls, Telegram or production traffic (forbidden)",
                "merge/deploy/release (forbidden)",
            ],
            "cleanup": {
                "worktree_kept": self.keep_worktree,
                "worktree_removed": bool(self.created_worktree and not self.keep_worktree and not self.worktree_path.exists()),
                "work_root": str(self.work_root),
                "work_root_removed": not self.work_root.exists(),
            },
        }
        if self.before is not None:
            after = source_snapshot(self.repo)
            report["source"]["head_after"] = after["head"]
            report["source"]["branch_after"] = after["branch"]
            report["source"]["dirty_after"] = bool(after["status"])
            report["source"]["unchanged"] = snapshot_equal(self.before, after)
        _write_json(self.report_path, report)
        self._write_markdown(report)
        print(json.dumps({"status": status, "report": str(self.report_path), "exit_code": exit_code},
                        ensure_ascii=False))
        return report

    def _pytest_version(self) -> str:
        try:
            proc = subprocess.run(
                [self.python, "-m", "pytest", "--version"],
                capture_output=True, text=True, timeout=30, check=False,
                env=self.env(), cwd=str(self.work_root),
            )
            return proc.stdout.strip().splitlines()[0] if proc.returncode == 0 else "unknown"
        except (OSError, subprocess.SubprocessError):
            return "unknown"

    def _write_markdown(self, report: dict[str, Any]) -> None:
        lines = [
            f"# Offline acceptance: {self.profile.id}",
            "",
            f"- status: **{report['status']}**",
            f"- ref: `{report['profile']['ref']}`",
            f"- run: `{report['run_id']}` ({report['duration_s']}s)",
            f"- offline: {report['offline_enforced']}",
            "",
            "| stage | status | rc | seconds | detail |",
            "| --- | --- | --- | --- | --- |",
        ]
        for stage in report["stages"]:
            lines.append(
                f"| {stage['name']} | {stage['status']} | {stage['returncode']} | "
                f"{stage['duration_s']} | {(stage.get('detail') or '').replace('|', '/')} |"
            )
        if report["blockers"]:
            lines.extend(["", "## Blockers", ""])
            lines.extend(f"- {b}" for b in report["blockers"])
        self.markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="offline_acceptance.py",
        description="Read-only offline acceptance runner for AI TEAM refs.",
    )
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]),
                        help="source Git work tree (default: repository containing this script)")
    parser.add_argument("--profile", help="built-in profile id (see scripts/night/profiles.py)")
    parser.add_argument("--profile-json", help="custom profile JSON (id, ref, suites, ...)")
    parser.add_argument("--ref", help="ref/SHA to audit; overrides the profile ref")
    parser.add_argument("--suite", action="append", default=[], help="pytest target to run instead of profile suites")
    parser.add_argument("--out", default=None, help="report directory (default: ../night-qa-reports next to the repo)")
    parser.add_argument("--work-root", default=None, help="parent directory for temporary work trees")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter for compileall/pytest/health")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-stage timeout in seconds")
    parser.add_argument("--offline", action="store_true", default=True, help="enforce the offline guard (default)")
    parser.add_argument("--no-offline", dest="offline", action="store_false", help="allow network (never PASS_LOCAL)")
    parser.add_argument("--keep-worktree", action="store_true", help="keep the temporary work tree for debugging")
    parser.add_argument("--allow-dirty", action="store_true", help="allow a dirty source work tree (not recommended)")
    parser.add_argument("--json", action="store_true", help="print the full JSON report to stdout")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    repo = Path(args.repo).resolve()
    if args.profile_json:
        profile = load_profile(args.profile_json)
    elif args.profile:
        profile = _load_builtin_profile(args.profile)
    else:
        print("error: pass --profile or --profile-json", file=sys.stderr)
        return EXIT_USAGE

    if args.ref:
        profile = Profile(
            id=profile.id, title=profile.title, ref=args.ref,
            suites=profile.suites, contracts=profile.contracts,
            compile_targets=profile.compile_targets, health=profile.health,
            offline_canary=profile.offline_canary, required=profile.required,
            optional_stages=profile.optional_stages, notes=profile.notes,
        )

    out_dir = Path(args.out).resolve() if args.out else (repo.parent / "night-qa-reports")
    if args.work_root:
        work_root = Path(args.work_root).resolve()
        if work_root == repo or repo in work_root.parents:
            print("error: --work-root must be outside the source repository", file=sys.stderr)
            return EXIT_USAGE
        work_root.mkdir(parents=True, exist_ok=True)
    else:
        work_root = Path(tempfile.gettempdir()) / "offline-acceptance-work"

    resolved_root = work_root.resolve()
    if repo == resolved_root or repo in resolved_root.parents:
        print("error: work root must be outside the source repository", file=sys.stderr)
        return EXIT_USAGE

    runner_dir = Path(__file__).resolve().parent.parent
    night_dir = Path(__file__).resolve().parent
    # Runner checkout layout: <repo>/scripts/night/offline_acceptance.py
    contracts_src = night_dir.parents[1] / "tests" / "night" / "contracts"
    if not contracts_src.exists():
        contracts_src = None

    runner = AcceptanceRunner(
        repo=repo,
        profile=profile,
        out_dir=out_dir,
        python=args.python,
        default_timeout=args.timeout,
        offline=args.offline,
        keep_worktree=args.keep_worktree,
        runner_dir=runner_dir,
        night_dir=night_dir,
        contracts_src=contracts_src,
        allow_dirty=args.allow_dirty,
    )
    if args.suite:
        profile = Profile(
            id=profile.id, title=profile.title, ref=profile.ref,
            suites=tuple(args.suite), contracts=profile.contracts,
            compile_targets=profile.compile_targets, health=profile.health,
            offline_canary=profile.offline_canary, required=profile.required,
            optional_stages=profile.optional_stages, notes=profile.notes,
        )
        runner.profile = profile

    # The runner creates its own sub-directory so concurrent runs cannot collide.
    runner.work_root = work_root / f"run-{runner.run_id}"
    runner.work_root.mkdir(parents=True, exist_ok=True)
    runner.worktree_path = runner.work_root / "source"
    runner.guard = _guard_directory(runner.work_root, night_dir)

    report = runner.execute()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report.get("exit_code", EXIT_BLOCKED))


if __name__ == "__main__":
    raise SystemExit(main())