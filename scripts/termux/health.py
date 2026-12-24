#!/usr/bin/env python3
"""Offline, read-only health check for AI TEAM on Termux/Android.

Design rules
------------
* **Read-only.** The checker never writes to the repository, config, state or
  logs.  It only reads files and, for lock probing, takes an advisory lock on
  an existing lock file (the kernel releases it immediately; no content is
  modified).  ``sys.dont_write_bytecode`` is set so importing local modules
  cannot create ``__pycache__``.
* **Offline.** No provider, Telegram, GitHub or other network calls.
* **No secrets.** Values from ``.env``/router files are never printed; only
  key names and booleans are reported.
* **Honest states.** ``ready`` means the static layout, configuration, runtime
  process identity and task store are all consistent.  A valid but not-running
  installation is ``configured`` (not ready).  Invalid data is ``blocked``.
  A missing/unreadable root is ``unavailable``.

Exit codes: 0 = ok (ready or configured), 1 = blocked, 2 = unavailable.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

# Must be set before any local import (there are none, but keep the guarantee
# explicit for future edits).
sys.dont_write_bytecode = True

READY = "ready"
CONFIGURED = "configured"
BLOCKED = "blocked"
UNAVAILABLE = "unavailable"

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_UNAVAILABLE = 2

MIN_PYTHON = (3, 11)
DEFAULT_DISK_LIMIT = 90.0
DEFAULT_HEARTBEAT_STALE_SECONDS = 120.0
DEFAULT_RUNTIME_STALE_SECONDS = 300.0
DEFAULT_STALE_LOCK_SECONDS = 300.0
CLOCK_SKEW_TOLERANCE_SECONDS = 300.0
MAX_POLICY_BYTES = 32 * 1024
MAX_ROUTER_BYTES = 512 * 1024
MAX_ENV_BYTES = 64 * 1024
MAX_TASK_BYTES = 2 * 1024 * 1024

# The five files that define a minimal source checkout.  They are also the
# files PR #68 uses in its fixture, so keeping this list stable preserves
# compatibility with existing offline tests.
REQUIRED_FILES = (
    "ai_team/__init__.py",
    ".codex/tools/ai_team_orchestrator.py",
    "scripts/ai-team-service",
    "scripts/termux/setup.sh",
    "scripts/termux/validate.sh",
)

# Additional files that must exist in a full checkout (one that has a tests/
# directory).  A bare fixture used by unit tests may omit them.
FULL_CHECKOUT_FILES = (
    "llm_router.py",
    "scripts/health_check.py",
    "scripts/termux/boot/50-ai-team.sh",
    "scripts/termux/install-boot.sh",
)

EXECUTABLE_FILES = (
    "scripts/ai-team-service",
    "scripts/termux/setup.sh",
    "scripts/termux/validate.sh",
    "scripts/termux/install-boot.sh",
    "scripts/termux/boot/50-ai-team.sh",
)

SHELL_SCRIPTS = (
    "scripts/ai-team-service",
    "scripts/termux/setup.sh",
    "scripts/termux/validate.sh",
    "scripts/termux/install-boot.sh",
    "scripts/termux/boot/50-ai-team.sh",
)

ROLES = frozenset({"general", "planner", "coder", "reviewer", "tester"})
PAID_PROVIDERS = frozenset({
    "openai", "anthropic", "google", "azure", "bedrock", "vertex",
    "mistral", "cohere", "xai", "deepseek", "groq",
})

USAGE = """\
Offline read-only health check for AI TEAM.

Usage:
  python scripts/termux/health.py [--root DIR] [--project-root DIR]
                                 [--config-dir DIR] [--state-dir DIR]
                                 [--disk-limit PERCENT] [--min-free-mb MB]
                                 [--heartbeat-stale SECONDS]
                                 [--now TIMESTAMP] [--json] [--strict]

States:
  ready        layout, config, runtime processes and task store are consistent
  configured   layout/config are valid, but the service/runtime is not running
  blocked      invalid/missing files, permissions, config/state or disk problem
  unavailable  root/config/state cannot be inspected at all

Exit codes: 0 ok (ready or configured), 1 blocked, 2 unavailable.
"""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _mode(path: Path) -> int:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return 0


def _iso_epoch(value: Any) -> float | None:
    """Parse an ISO-8601 timestamp; return None when absent/invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def _read_json_readonly(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object without creating directories or writing anything."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"cannot read {path.name}: {exc.strerror or exc}"
    except UnicodeDecodeError:
        return None, f"{path.name} is not valid UTF-8"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"{path.name} has corrupt JSON at line {exc.lineno} column {exc.colno}"
    if not isinstance(data, dict):
        return None, f"{path.name} must contain a JSON object"
    return data, None


def _pid_start_token(pid: int) -> str | None:
    """Linux /proc starttime (field 22), the same identity used by the runtime."""
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 2:].split()
    if len(fields) <= 19:
        return None
    return fields[19]


def _pid_alive(pid: Any, start_token: Any = None) -> bool:
    """Liveness plus optional start-token check (PID-reuse safe)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    # A zombie is not a running component.
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        closing = stat_text.rfind(")")
        if closing >= 0:
            fields = stat_text[closing + 2:].split()
            if fields and fields[0] == "Z":
                return False
    except OSError:
        pass
    if isinstance(start_token, str) and start_token:
        actual = _pid_start_token(pid)
        if actual is not None and actual != start_token:
            return False
    return True


def _process_identity(pid: Any) -> str | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    return _pid_start_token(pid)


def _digest(path: Path) -> str:
    import hashlib

    # TaskStore/supervision resolve the project root before hashing; match
    # that exactly so runtime and task state are found through symlinks/TMPDIR.
    resolved = Path(path).expanduser().resolve()
    return hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:20]


def _check(add: Callable[..., None], name: str, ok: bool, detail: str = "",
           severity: str = "error") -> None:
    add(name, ok, detail, severity)


# ---------------------------------------------------------------------------
# Static layout, permissions and syntax
# ---------------------------------------------------------------------------

def _check_layout(root: Path, add: Callable[..., None], errors: list[str],
                  warnings: list[str]) -> None:
    missing: list[str] = []
    for relative in REQUIRED_FILES:
        if not (root / relative).exists():
            missing.append(relative)
    if missing:
        errors.append("missing required files: " + ", ".join(missing))

    # A full checkout has a tests/ directory; require the remaining Termux
    # entry points there.  Minimal fixtures (used by unit tests) do not.
    if (root / "tests").is_dir():
        missing_full = [item for item in FULL_CHECKOUT_FILES if not (root / item).exists()]
        if missing_full:
            errors.append("missing checkout files: " + ", ".join(missing_full))

    executables: list[str] = []
    for relative in EXECUTABLE_FILES:
        path = root / relative
        if not path.exists():
            continue  # already reported as missing/required
        if path.is_symlink():
            errors.append(f"{relative}: must be a regular file, not a symlink")
            continue
        if not path.is_file():
            errors.append(f"{relative}: not a regular file")
            continue
        mode = _mode(path)
        if not mode & 0o111:
            errors.append(f"{relative}: not executable (mode {mode:04o})")
            executables.append(relative)
        elif mode & 0o022:
            errors.append(f"{relative}: writable by group/other (mode {mode:04o})")
        else:
            executables.append(relative)

    # Shell syntax is read-only (sh -n parses without executing).
    for relative in SHELL_SCRIPTS:
        path = root / relative
        if not path.is_file() or path.is_symlink():
            continue
        try:
            result = subprocess.run(
                ["sh", "-n", str(path)],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"could not syntax-check {relative}: {exc}")
            continue
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            errors.append(
                f"{relative}: shell syntax error: "
                + (detail[-1] if detail else f"exit {result.returncode}")
            )

    if executables:
        add("executables", True, f"{len(executables)} executable script(s) OK")
    else:
        add("executables", False, "no executable scripts found", "error")


def _check_config(config_dir: Path, add: Callable[..., None], errors: list[str],
                  warnings: list[str]) -> None:
    policy_path = config_dir / "ai-team-policy.json"
    router_path = config_dir / "router.json"
    env_path = config_dir / ".env"

    if config_dir.exists() and config_dir.is_symlink():
        errors.append(f"config directory is a symlink: {config_dir}")
    elif config_dir.exists() and not config_dir.is_dir():
        errors.append(f"config path is not a directory: {config_dir}")

    policy: Mapping[str, Any] | None = None
    if policy_path.exists() or policy_path.is_symlink():
        if policy_path.is_symlink():
            errors.append("ai-team-policy.json: symlink not allowed")
        elif not policy_path.is_file():
            errors.append("ai-team-policy.json: not a regular file")
        else:
            if policy_path.stat().st_size > MAX_POLICY_BYTES:
                errors.append("ai-team-policy.json: too large")
            data, error = _read_json_readonly(policy_path)
            if error:
                errors.append(error)
            elif not _validate_policy(data):
                errors.append("ai-team-policy.json: invalid schema/routes")
            else:
                policy = data
                add("policy", True, "policy parsed")
    else:
        warnings.append("ai-team-policy.json: not found (empty/default policy)")

    router: Mapping[str, Any] | None = None
    if router_path.exists() or router_path.is_symlink():
        if router_path.is_symlink():
            errors.append("router.json: symlink not allowed")
        elif not router_path.is_file():
            errors.append("router.json: not a regular file")
        else:
            if router_path.stat().st_size > MAX_ROUTER_BYTES:
                errors.append("router.json: too large")
            data, error = _read_json_readonly(router_path)
            if error:
                errors.append(error)
            elif not _validate_router(data):
                errors.append("router.json: invalid schema/limits/routes")
            else:
                router = data
                add("router", True, "router.json parsed")
    else:
        warnings.append("router.json: not found (defaults will be used)")

    if env_path.exists() or env_path.is_symlink():
        if env_path.is_symlink():
            errors.append(".env: symlink not allowed (secret file)")
        elif not env_path.is_file():
            errors.append(".env: not a regular file")
        else:
            mode = _mode(env_path)
            if mode & 0o077:
                errors.append(f".env: permissions too open (mode {mode:04o}, expected 0600)")
            if env_path.stat().st_size > MAX_ENV_BYTES:
                errors.append(".env: too large")
            else:
                problem = _validate_env(env_path)
                if problem:
                    errors.append(problem)
                else:
                    add("env", True, ".env present and permissions OK")
    else:
        warnings.append(".env: not found (keys may be provided by environment)")

    if policy is not None:
        add("policy-routes", True,
            f"{len(policy.get('router_free_routes') or {})} role(s) in policy")
    if router is not None:
        roles = router.get("roles") or {}
        add("router-roles", True, f"{len(roles)} role(s) in router.json")


def _validate_policy(data: Mapping[str, Any]) -> bool:
    if data.get("schema_version") != 1:
        return False
    routes = data.get("router_free_routes")
    if not isinstance(routes, dict):
        return False
    for role, entries in routes.items():
        if not isinstance(role, str) or not isinstance(entries, list):
            return False
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"provider", "model"}:
                return False
            if not isinstance(entry.get("provider"), str) or not isinstance(entry.get("model"), str):
                return False
            if not entry["provider"].strip() or not entry["model"].strip():
                return False
    return True


def _validate_router(data: Mapping[str, Any]) -> bool:
    if data.get("schema_version") != 1:
        return False
    roles = data.get("roles")
    limits = data.get("limits")
    if not isinstance(roles, dict) or not isinstance(limits, dict):
        return False
    paid_roles = data.get("paid_roles", [])
    if not isinstance(paid_roles, list) or any(
        not isinstance(role, str) or role not in ROLES for role in paid_roles
    ):
        return False
    for role, routes in roles.items():
        if not isinstance(routes, list):
            return False
        for entry in routes:
            if not isinstance(entry, dict):
                return False
            if not isinstance(entry.get("provider"), str) or not isinstance(entry.get("model"), str):
                return False
    daily = limits.get("daily_budget_usd")
    if daily is not None:
        if isinstance(daily, bool) or not isinstance(daily, (int, float)):
            return False
        if daily < 0 or daily > 1_000_000:
            return False
    for key, minimum in (("max_output_tokens", 1), ("timeout_seconds", 1)):
        if key not in limits:
            continue
        value = limits.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
            return False
    return True


def _validate_env(path: Path) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return f".env: cannot read: {exc.strerror or exc}"
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            return f".env line {number}: missing '='"
        name = line.split("=", 1)[0].strip()
        if not _valid_env_name(name):
            return f".env line {number}: invalid variable name"
    return None


def _valid_env_name(name: str) -> bool:
    if not name:
        return False
    first = name[0]
    if not (first.isalpha() or first == "_"):
        return False
    return all(char.isalnum() or char == "_" for char in name[1:])


# ---------------------------------------------------------------------------
# Disk, workdir and clock
# ---------------------------------------------------------------------------

def _check_disk(root: Path, disk_limit: float, min_free_bytes: int,
                add: Callable[..., None], errors: list[str],
                warnings: list[str]) -> None:
    try:
        usage = shutil.disk_usage(root)
    except OSError as exc:
        errors.append(f"disk check failed: {exc.strerror or exc}")
        return
    total = int(usage.total)
    used = int(usage.used)
    free = int(usage.free)
    percent = (100.0 * used / total) if total else 100.0
    detail = (f"{percent:.2f}% used, {free} bytes free, limit {disk_limit:.1f}%")
    if total and percent >= disk_limit:
        errors.append("disk " + detail)
    elif min_free_bytes and free < min_free_bytes:
        errors.append(f"disk: only {free} bytes free, need {min_free_bytes}")
    else:
        add("disk", True, detail)


def _check_workdir(root: Path, add: Callable[..., None], errors: list[str],
                   warnings: list[str]) -> None:
    if not root.exists():
        errors.append(f"workdir does not exist: {root}")
        return
    if not root.is_dir():
        errors.append(f"workdir is not a directory: {root}")
        return
    if not os.access(root, os.R_OK | os.X_OK):
        errors.append(f"workdir is not readable/searchable: {root}")
        return
    if not os.access(root, os.W_OK):
        errors.append(f"workdir is not writable: {root}")
        return
    add("workdir", True, str(root))


def _check_clock(times: Iterable[tuple[str, float | None]], now: float,
                 add: Callable[..., None], errors: list[str],
                 warnings: list[str]) -> None:
    for label, timestamp in times:
        if timestamp is None:
            continue
        if timestamp > now + CLOCK_SKEW_TOLERANCE_SECONDS:
            errors.append(
                f"clock skew: {label} is {timestamp - now:.0f}s in the future"
            )
        else:
            add(f"clock:{label}", True, f"age {max(0.0, now - timestamp):.0f}s")


# ---------------------------------------------------------------------------
# Runtime and task store (read-only)
# ---------------------------------------------------------------------------

def _state_paths(state_dir: Path, project_root: Path) -> tuple[Path, Path, Path]:
    """Return (supervisor state, task base, dispatcher runtime) paths.

    ``state_dir`` is the full AI TEAM state directory (``.../ai-team``), the
    same value stored in the report and accepted by ``--state-dir``.
    """
    digest = _digest(project_root)
    supervisor = state_dir / "supervisor" / digest / "state.json"
    task_base = state_dir / "orchestrator" / digest
    runtime = task_base / "runtime" / "dispatcher-runtime.json"
    return supervisor, task_base, runtime


def _check_supervisor(state_path: Path | None, now: float, heartbeat_stale: float,
                     add: callable, errors: list[str], warnings: list[str]) -> bool:
    """Return True when a live supervisor with a consistent desired state exists."""
    if state_path is None or not state_path.exists():
        return False
    if state_path.is_symlink():
        errors.append("supervisor state: symlink not allowed")
        return False
    data, error = _read_json_readonly(state_path)
    if error:
        errors.append(error)
        return False
    if data.get("schema_version") != 1:
        errors.append("supervisor state: unsupported schema_version")
        return False
    desired = data.get("desired")
    if desired not in {"running", "stopped"}:
        errors.append("supervisor state: invalid desired state")
        return False
    components_map = data.get("components")
    if not isinstance(components_map, dict):
        errors.append("supervisor state: components must be an object")
        return False

    supervisor = data.get("supervisor")
    if not isinstance(supervisor, dict):
        errors.append("supervisor state: supervisor record must be an object")
        return False
    pid = supervisor.get("pid")
    identity = supervisor.get("identity")
    alive = _pid_alive(pid, identity) if isinstance(pid, int) else False

    if desired == "running":
        if not alive:
            errors.append("supervisor: desired=running but process is not alive (dead PID/PID reuse)")
            return False
        add("supervisor", True, f"running (pid {pid})")
    else:
        if alive:
            errors.append("supervisor: desired=stopped but process is alive")
        else:
            add("supervisor-stopped", True, "stopped as requested")
        return alive

    for component in ("dispatcher", "telegram"):
        record = components_map.get(component)
        if not isinstance(record, dict):
            warnings.append(f"supervisor: component {component} not tracked")
            continue
        component_pid = record.get("pid")
        component_identity = record.get("identity")
        component_alive = _pid_alive(component_pid, component_identity) if isinstance(component_pid, int) else False
        status = str(record.get("status") or "unknown")
        if not component_alive:
            if status == "stopped":
                add(f"component:{component}", True, "stopped")
            else:
                errors.append(
                    f"component {component}: not running "
                    f"(status={status}, pid={component_pid})"
                )
            continue
        add(f"component:{component}", True, f"running (pid {component_pid}, status={status})")

        heartbeat = _iso_epoch(record.get("heartbeat_at") or record.get("last_heartbeat_at"))
        if heartbeat is None:
            heartbeat_file = state_path.parent / f"heartbeat-{component}.json"
            if heartbeat_file.exists():
                beat, beat_error = _read_json_readonly(heartbeat_file)
                if beat_error:
                    warnings.append(f"component {component}: {beat_error}")
                elif isinstance(beat, dict):
                    heartbeat = _iso_epoch(beat.get("at"))
        if heartbeat is None:
            warnings.append(f"component {component}: no heartbeat timestamp")
            continue
        age = now - heartbeat
        if age < -CLOCK_SKEW_TOLERANCE_SECONDS:
            errors.append(f"component {component}: clock skew, heartbeat is in the future")
        elif age > heartbeat_stale:
            errors.append(f"component {component}: stale heartbeat ({age:.0f}s > {heartbeat_stale:.0f}s)")
        else:
            add(f"heartbeat:{component}", True, f"{age:.0f}s old")
    return True


def _check_runtime_fallback(state_dir: Path, task_base: Path, runtime_path: Path | None,
                           now: float, heartbeat_stale: float,
                           add: Callable[..., None], errors: list[str],
                           warnings: list[str]) -> None:
    """Detect a live/ stale dispatcher when supervisor state is unavailable."""
    if runtime_path is None:
        return
    if not runtime_path.exists():
        return
    if runtime_path.is_symlink():
        errors.append("dispatcher runtime: symlink not allowed")
        return
    data, error = _read_json_readonly(runtime_path)
    if error:
        errors.append(error)
        return
    if data.get("schema_version") != 1:
        errors.append("dispatcher runtime: unsupported schema_version")
        return
    runtime_state = str(data.get("state") or "unknown")
    pid = data.get("pid")
    token = data.get("pid_start_token")
    alive = _pid_alive(pid, token) if isinstance(pid, int) else False
    heartbeat = _iso_epoch(data.get("heartbeat_at"))
    age = None if heartbeat is None else now - heartbeat
    if runtime_state in {"running", "starting", "paused", "stopping"}:
        if not alive:
            try:
                age_on_disk = max(0.0, now - runtime_path.stat().st_mtime)
            except OSError:
                age_on_disk = 0.0
            if age_on_disk <= DEFAULT_RUNTIME_STALE_SECONDS:
                errors.append(
                    "dispatcher: runtime says running but process is not alive "
                    f"(dead PID/PID reuse, pid={pid})"
                )
            else:
                warnings.append(
                    "dispatcher: stale runtime file (process not alive, "
                    f"file age {age_on_disk:.0f}s)"
                )
        elif age is not None and age > heartbeat_stale:
            errors.append(f"dispatcher: stale heartbeat ({age:.0f}s > {heartbeat_stale:.0f}s)")
        else:
            add("dispatcher-runtime", True, f"{runtime_state}, pid {pid}")
    else:
        warnings.append(f"dispatcher runtime state: {runtime_state}")


def _check_tasks(task_base: Path | None, now: float, add: Callable[..., None],
                 errors: list[str], warnings: list[str]) -> None:
    if task_base is None or not task_base.exists():
        add("tasks", True, "no task store")
        return
    if task_base.is_symlink():
        errors.append("task store path is a symlink")
        return
    if not task_base.is_dir():
        errors.append("task store path is not a directory")
        return

    task_files = sorted(path for path in task_base.glob("*.json") if not path.is_dir())
    if not task_files:
        add("tasks", True, "no tasks")
    for path in task_files:
        name = path.name
        if path.is_symlink():
            errors.append(f"task {name}: symlink not allowed")
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            errors.append(f"task {name}: cannot stat: {exc.strerror or exc}")
            continue
        if size > MAX_TASK_BYTES:
            errors.append(f"task {name}: too large ({size} bytes)")
            continue
        data, error = _read_json_readonly(path)
        if error:
            errors.append(f"task {name}: {error}")
            continue
        problem = _validate_task(data, path.stem)
        if problem:
            errors.append(f"task {name}: {problem}")
        else:
            add(f"task:{name}", True, f"status={data.get('status')}, revision={data.get('revision')}")

    # Lock probes: an unheld lock is harmless but a stale one is worth a
    # warning; a held lock proves a live worker and is not an error.
    for lock in sorted(task_base.glob(".task-*.write.lock")):
        if lock.is_symlink():
            errors.append(f"task lock {lock.name}: symlink not allowed")
            continue
        try:
            descriptor = os.open(lock, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            warnings.append(f"task lock {lock.name}: cannot probe ({exc.strerror or exc})")
            continue
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                add(f"lock:{lock.name}", True, "held by a live worker")
                continue
            try:
                age = max(0.0, now - lock.stat().st_mtime)
            except OSError:
                age = 0.0
            if age > DEFAULT_STALE_LOCK_SECONDS:
                warnings.append(
                    f"stale task lock {lock.name} (not held, age {age:.0f}s)"
                )
            else:
                add(f"lock:{lock.name}", True, "free")
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(descriptor)


TASK_STATUSES = frozenset({
    "created", "planning", "planned", "executing", "executed", "reviewing",
    "reviewed", "changes_required", "review_incomplete", "execution_failed",
    "review_failed", "plan_failed", "quota_paused", "router_paused",
    "interrupted", "patch_ready", "cancelled",
})


def _validate_task(data: Mapping[str, Any], expected_id: str) -> str | None:
    if data.get("schema_version") != 1:
        return "unsupported schema_version"
    if data.get("id") != expected_id:
        return "id does not match filename"
    for key in ("title", "request", "status"):
        if not isinstance(data.get(key), str):
            return f"{key} must be a string"
    if not data.get("request", "").strip():
        return "request is empty"
    if data.get("status") not in TASK_STATUSES:
        return "unknown task status"
    if not isinstance(data.get("revision"), int) or isinstance(data.get("revision"), bool):
        return "revision must be an integer"
    if data.get("revision", 0) < 0:
        return "revision is negative"
    return None


# ---------------------------------------------------------------------------
# Public collection API
# ---------------------------------------------------------------------------

def collect(
    root: str | Path,
    disk_limit: float = DEFAULT_DISK_LIMIT,
    min_free_bytes: int = 0,
    config_dir: str | Path | None = None,
    state_dir: str | Path | None = None,
    project_root: str | Path | None = None,
    now: float | None = None,
    heartbeat_stale: float = DEFAULT_HEARTBEAT_STALE_SECONDS,
    strict: bool = False,
) -> dict[str, Any]:
    """Collect a read-only health report.

    Parameters are deliberately explicit so tests can inject fixtures and a
    clock.  ``now`` accepts a POSIX timestamp; ``--now`` also accepts ISO-8601.
    """
    root_path = Path(root).expanduser()
    project_path = Path(project_root).expanduser() if project_root is not None else root_path
    if config_dir is not None:
        config_path = Path(config_dir).expanduser()
    else:
        config_path = Path(
            os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
        ).expanduser() / "ai-team"
    if state_dir is not None:
        state_path = Path(state_dir).expanduser()
    else:
        state_path = Path(
            os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
        ).expanduser() / "ai-team"

    if now is None:
        current = time.time()
    else:
        current = float(now)

    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "", severity: str = "error") -> None:
        checks.append({
            "name": name,
            "ok": bool(ok),
            "severity": severity if ok is False or severity != "info" else "info",
            "detail": detail,
        })

    errors: list[str] = []
    warnings: list[str] = []
    unavailable = False

    if not root_path.exists():
        unavailable = True
        errors.append(f"root does not exist: {root_path}")
    elif not root_path.is_dir():
        unavailable = True
        errors.append(f"root is not a directory: {root_path}")
    elif not os.access(root_path, os.R_OK | os.X_OK):
        unavailable = True
        errors.append(f"root is not readable/searchable: {root_path}")

    if unavailable:
        report = _build_report(
            root_path, project_path, config_path, state_path, current,
            checks, errors, warnings, ready=False, running=False,
            unavailable=True, disk_limit=disk_limit,
        )
        return report

    _check_layout(root_path, add, errors, warnings)
    _check_workdir(root_path, add, errors, warnings)
    _check_config(config_path, add, errors, warnings)

    supervisor_path, task_base, runtime_path = _state_paths(state_path, project_path)
    runtime_running = _check_supervisor(
        supervisor_path, current, heartbeat_stale, add, errors, warnings
    )
    if not runtime_running:
        _check_runtime_fallback(
            state_path, task_base, runtime_path, current, heartbeat_stale,
            add, errors, warnings,
        )
        # Fallback runtime can still prove the dispatcher is alive.
        if runtime_path.exists() and not runtime_path.is_symlink():
            data, error = _read_json_readonly(runtime_path)
            if not error and isinstance(data, dict):
                pid = data.get("pid")
                token = data.get("pid_start_token")
                if isinstance(pid, int) and _pid_alive(pid, token):
                    runtime_running = True

    _check_clock(
        [
            ("supervisor", _supervisor_started(state_path)),
            ("dispatcher-runtime", _runtime_started(runtime_path)),
        ],
        current, add, errors, warnings,
    )
    _check_tasks(task_base, current, add, errors, warnings)

    # State/config directories: symlink or group/world access is a warning,
    # except a symlink state root which is unsafe for persistence.
    if state_path.exists() and state_path.is_symlink():
        errors.append(f"state directory is a symlink: {state_path}")
    if config_path.exists() and config_path.is_symlink():
        errors.append(f"config directory is a symlink: {config_path}")
    for label, path in (("config", config_path), ("state", state_path)):
        if path.exists() and path.is_dir():
            mode = _mode(path)
            if mode & 0o077:
                warnings.append(
                    f"{label} directory permissions are group/world accessible "
                    f"(mode {mode:04o}, recommended 0700)"
                )

    _check_disk(root_path, disk_limit, min_free_bytes, add, errors, warnings)

    if strict:
        errors.extend(warnings)

    ok = not errors
    ready = bool(ok and runtime_running)
    if unavailable:
        state = UNAVAILABLE
        ok = False
        ready = False
    elif errors:
        state = BLOCKED
        ready = False
    elif runtime_running:
        state = READY
    else:
        state = CONFIGURED

    return _build_report(
        root_path, project_path, config_path, state_path, current,
        checks, errors, warnings, ready=ready, running=runtime_running,
        unavailable=False, disk_limit=disk_limit,
    )


def _supervisor_started(state_path: Path | None) -> float | None:
    if state_path is None or not state_path.exists():
        return None
    data, error = _read_json_readonly(state_path)
    if error or not isinstance(data, dict):
        return None
    supervisor = data.get("supervisor")
    if not isinstance(supervisor, dict):
        return None
    started = _iso_epoch(supervisor.get("started_at"))
    if started is not None:
        return started
    return _iso_epoch(supervisor.get("stopped_at"))


def _runtime_started(runtime_path: Path | None) -> float | None:
    if runtime_path is None or not runtime_path.exists():
        return None
    data, error = _read_json_readonly(runtime_path)
    if error or not isinstance(data, dict):
        return None
    return _iso_epoch(data.get("started_at") or data.get("heartbeat_at"))


def _build_report(
    root: Path,
    project_root: Path,
    config_dir: Path,
    state_dir: Path,
    now: float,
    checks: Sequence[Mapping[str, Any]],
    errors: Sequence[str],
    warnings: Sequence[str],
    ready: bool,
    running: bool,
    unavailable: bool,
    disk_limit: float = DEFAULT_DISK_LIMIT,
) -> dict[str, Any]:
    errors_list = list(errors)
    warnings_list = list(warnings)
    if unavailable:
        state = UNAVAILABLE
        ok = False
        ready = False
    elif errors_list:
        state = BLOCKED
        ok = False
        ready = False
    elif ready:
        state = READY
        ok = True
    else:
        state = CONFIGURED
        ok = True

    disk: dict[str, Any] | None = None
    try:
        usage = shutil.disk_usage(root)
        disk = {
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
            "used_percent": round(100.0 * usage.used / usage.total, 2)
            if usage.total else None,
            "limit_percent": float(disk_limit),
        }
    except OSError:
        disk = None

    missing = [relative for relative in REQUIRED_FILES if not (root / relative).exists()]
    if (root / "tests").is_dir():
        missing.extend(
            relative for relative in FULL_CHECKOUT_FILES
            if not (root / relative).exists() and relative not in missing
        )

    return {
        "root": str(root),
        "project_root": str(project_root),
        "config_dir": str(config_dir),
        "state_dir": str(state_dir),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "now": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "disk": disk,
        "missing": missing,
        "state": state,
        "ok": ok,
        "ready": ready,
        "running": bool(running),
        "unavailable": bool(unavailable),
        "errors": errors_list,
        "warnings": warnings_list,
        "checks": [dict(check) for check in checks],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _parse_now(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        pass
    try:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timestamp: {value}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline, read-only AI TEAM Termux health check",
        epilog=USAGE,
    )
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]),
                        help="AI TEAM checkout root (default: repository root)")
    parser.add_argument("--project-root", default=None,
                        help="project root for runtime/task state (default: --root)")
    parser.add_argument("--config-dir", default=None,
                        help="config directory (default: $XDG_CONFIG_HOME/ai-team)")
    parser.add_argument("--state-dir", default=None,
                        help="state directory (default: $XDG_STATE_HOME/ai-team)")
    parser.add_argument("--disk-limit", type=float, default=DEFAULT_DISK_LIMIT,
                        help="fail when disk usage reaches this percent (default: 90)")
    parser.add_argument("--min-free-mb", type=float, default=0.0,
                        help="fail when free space is below this many MiB")
    parser.add_argument("--heartbeat-stale", type=float,
                        default=DEFAULT_HEARTBEAT_STALE_SECONDS,
                        help="fail when a live component heartbeat is older than this")
    parser.add_argument("--now", type=_parse_now, default=None,
                        help="override current time (POSIX seconds or ISO-8601)")
    parser.add_argument("--json", action="store_true", help="emit a JSON report only")
    parser.add_argument("--strict", action="store_true",
                        help="treat warnings as blocking (for CI/validate)")
    return parser


def _print_human(report: Mapping[str, Any]) -> None:
    print(f"AI TEAM health: {report['state'].upper()}")
    print(f"  root:    {report['root']}")
    print(f"  project: {report['project_root']}")
    disk = report.get("disk")
    if disk:
        print(
            "  disk:    "
            f"{disk['used_percent']:.2f}% used, {disk['free_bytes']} bytes free"
        )
    print(f"  python:  {report['python']}")
    for check in report.get("checks", []):
        if check.get("severity") == "info" and check.get("ok"):
            continue
        mark = "OK" if check.get("ok") else "FAIL"
        print(f"  [{mark}] {check.get('name')}: {check.get('detail', '')}")
    for warning in report.get("warnings", []):
        print(f"  [WARN] {warning}")
    for error in report.get("errors", []):
        print(f"  [FAIL] {error}")
    if report["state"] == READY:
        print("  [OK] ready: layout, config, runtime and task store are consistent")
    elif report["state"] == CONFIGURED:
        print("  [OK] configured: static layout/config are valid; runtime is not running")
    else:
        print("  [FAIL] not ready")
    print(f"  exit:    {0 if report['ok'] else (2 if report['unavailable'] else 1)}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    min_free_bytes = int(args.min_free_mb * 1024 * 1024)
    try:
        report = collect(
            args.root,
            disk_limit=args.disk_limit,
            min_free_bytes=min_free_bytes,
            config_dir=args.config_dir,
            state_dir=args.state_dir,
            project_root=args.project_root,
            now=args.now,
            heartbeat_stale=args.heartbeat_stale,
            strict=args.strict,
        )
    except Exception as exc:  # noqa: BLE001 - CLI must never leak a traceback
        report = _build_report(
            Path(args.root), Path(args.project_root or args.root),
            Path(args.config_dir) if args.config_dir else Path(
                os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
            ).expanduser() / "ai-team",
            Path(args.state_dir) if args.state_dir else Path(
                os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
            ).expanduser() / "ai-team",
            time.time(), [], [f"internal error: {type(exc).__name__}: {exc}"], [],
            ready=False, running=False, unavailable=False,
            disk_limit=args.disk_limit,
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        _print_human(report)
    if report["unavailable"]:
        return EXIT_UNAVAILABLE
    return EXIT_OK if report["ok"] else EXIT_BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())