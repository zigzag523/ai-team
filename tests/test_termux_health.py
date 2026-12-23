"""Fault-injection and read-only tests for the offline Termux health checker.

The tests build disposable source/config/state trees under pytest's temporary
directory.  They never touch the real repository, network, Telegram or a
production service.  Every fault is injected through fixtures or mocks, not by
modifying the AI TEAM checkout.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
HEALTH_PATH = REPO_ROOT / "scripts" / "termux" / "health.py"

sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location("termux_health_under_test", HEALTH_PATH)
health = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(health)

Statvfs = namedtuple(
    "Statvfs",
    "f_bsize f_frsize f_blocks f_bfree f_bavail f_files f_ffree "
    "f_favail f_fsid f_flag f_namemax",
)

TASK_ID = "0123456789"


# ---------------------------------------------------------------------------
# Fixtures/helpers
# ---------------------------------------------------------------------------

def _write(path: Path, content: str = "", mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    return path


def make_tree(root: Path, *, full: bool = True, validate_mode: int = 0o755,
              include_boot: bool = True) -> Path:
    """Create a minimal or full source checkout."""
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "ai_team" / "__init__.py")
    _write(root / ".codex" / "tools" / "ai_team_orchestrator.py")
    _write(root / "scripts" / "ai-team-service", "#!/bin/sh\nexit 0\n", 0o755)
    _write(root / "scripts" / "termux" / "setup.sh", "#!/bin/sh\nexit 0\n", 0o755)
    _write(
        root / "scripts" / "termux" / "validate.sh",
        "#!/bin/sh\nexit 0\n",
        validate_mode,
    )
    if full:
        _write(root / "llm_router.py")
        _write(root / "scripts" / "health_check.py")
        _write(root / "tests" / "test_placeholder.py", "")
        if include_boot:
            _write(
                root / "scripts" / "termux" / "boot" / "50-ai-team.sh",
                "#!/bin/sh\nexit 0\n",
                0o755,
            )
            _write(
                root / "scripts" / "termux" / "install-boot.sh",
                "#!/bin/sh\nexit 0\n",
                0o755,
            )
    return root


def make_config(config_dir: Path, *, policy: dict | None = None,
                router: dict | None = None, env: str | None = None,
                env_mode: int = 0o600) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    if policy is not None:
        _write(config_dir / "ai-team-policy.json", json.dumps(policy), 0o600)
    if router is not None:
        _write(config_dir / "router.json", json.dumps(router), 0o600)
    if env is not None:
        _write(config_dir / ".env", env, env_mode)
    return config_dir


def valid_policy() -> dict:
    return {"schema_version": 1, "router_free_routes": {}}


def valid_router() -> dict:
    return {"schema_version": 1, "roles": {}, "limits": {}}


def project_root(base: Path) -> Path:
    path = base / "proj"
    path.mkdir(parents=True, exist_ok=True)
    return path


def state_home(base: Path) -> Path:
    """The full ``.../ai-team`` state directory (matching --state-dir)."""
    path = base / "state" / "ai-team"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _digest(project: Path) -> str:
    return hashlib.sha256(str(project.resolve()).encode()).hexdigest()[:20]


def proc_start_token(pid: int) -> str:
    stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    return stat_text.rsplit(")", 1)[1].split()[19]


def write_supervisor(state: Path, project: Path, *, desired: str = "running",
                    supervisor_pid: int | None = os.getpid(),
                    supervisor_identity: str | None = None,
                    dispatcher: dict | None = None,
                    telegram: dict | None = None,
                    started_at: str = "2026-01-01T00:00:00Z") -> Path:
    """Write a supervisor state file; component defaults use a dead PID."""
    if supervisor_identity is None and supervisor_pid is not None:
        try:
            supervisor_identity = proc_start_token(supervisor_pid)
        except OSError:
            supervisor_identity = None
    if dispatcher is None:
        dispatcher = {"pid": 999999, "identity": None, "status": "running",
                      "heartbeat_at": "2026-01-01T00:00:00Z"}
    if telegram is None:
        telegram = {"pid": 999999, "identity": None, "status": "running",
                    "heartbeat_at": "2026-01-01T00:00:00Z"}
    directory = state / "supervisor" / _digest(project)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "desired": desired,
        "supervisor": {
            "pid": supervisor_pid,
            "identity": supervisor_identity,
            "started_at": started_at,
        },
        "components": {"dispatcher": dispatcher, "telegram": telegram},
    }
    path = directory / "state.json"
    _write(path, json.dumps(payload))
    return path


def task_directory(state: Path, project: Path) -> Path:
    return state / "orchestrator" / _digest(project)


def make_task(state: Path, project: Path, *, task_id: str = TASK_ID,
              status: str = "executing", revision: int = 1,
              extra: dict | None = None) -> Path:
    directory = task_directory(state, project)
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "id": task_id,
        "title": "fault fixture",
        "request": "reproduce the fault",
        "status": status,
        "revision": revision,
    }
    if extra:
        payload.update(extra)
    return _write(directory / f"{task_id}.json", json.dumps(payload))


def snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    """Path -> (size, mtime_ns, sha256) for a deterministic read-only diff."""
    result: dict[str, tuple[int, int, str]] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        try:
            stat_result = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        except OSError:
            continue
        result[relative] = (stat_result.st_size, stat_result.st_mtime_ns, digest)
    return result


class HealthTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = make_tree(self.base / "repo")
        self.project = project_root(self.base)
        self.config = make_config(self.base / "config", policy=valid_policy(),
                                  router=valid_router())
        self.state = state_home(self.base)

    def collect(self, **kwargs):
        kwargs.setdefault("root", self.root)
        kwargs.setdefault("config_dir", self.config)
        kwargs.setdefault("state_dir", self.state)
        kwargs.setdefault("project_root", self.project)
        kwargs.setdefault("now", time.time())
        return health.collect(**kwargs)

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(self.base / "config-home")
        env["XDG_STATE_HOME"] = str(self.base / "state-home")
        env.pop("AI_TEAM_ENV_FILE", None)
        return subprocess.run(
            [sys.executable, str(HEALTH_PATH), *args],
            capture_output=True, text=True, env=env, timeout=30,
        )


# ---------------------------------------------------------------------------
# Static layout, executables and permissions
# ---------------------------------------------------------------------------

class StaticLayoutTests(HealthTestBase):
    def test_minimal_fixture_is_configured_not_ready(self):
        # Bare fixture without tests/: PR #68 compatibility.  It is valid but
        # the service is not running, so it must not claim READY.
        bare = make_tree(self.base / "bare", full=False)
        report = health.collect(
            bare, config_dir=self.base / "empty-config",
            state_dir=self.base / "empty-state", project_root=self.project,
            now=time.time(),
        )
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["state"], health.CONFIGURED)
        self.assertFalse(report["ready"])

    def test_full_checkout_requires_boot_hook(self):
        full = make_tree(self.base / "noboot", full=True, include_boot=False)
        report = health.collect(
            full, config_dir=self.config, state_dir=self.state,
            project_root=self.project, now=time.time(),
        )
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("missing checkout files" in e for e in report["errors"]))

    def test_missing_required_file_is_blocked(self):
        (self.root / "scripts" / "termux" / "setup.sh").unlink()
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("missing required files" in e for e in report["errors"]))

    def test_non_executable_script_is_blocked(self):
        (self.root / "scripts" / "termux" / "validate.sh").chmod(0o644)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("not executable" in e for e in report["errors"]))

    def test_group_writable_script_is_blocked(self):
        (self.root / "scripts" / "termux" / "setup.sh").chmod(0o775)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("writable by group/other" in e for e in report["errors"]))

    def test_repo_validate_script_is_executable(self):
        # Guard against the real 0644 regression in main.
        mode = stat.S_IMODE((REPO_ROOT / "scripts" / "termux" / "validate.sh").stat().st_mode)
        self.assertTrue(mode & 0o111, f"validate.sh mode={mode:04o}")

    def test_shell_syntax_error_is_blocked(self):
        _write(self.root / "scripts" / "termux" / "setup.sh", "if [ ; then\n", 0o755)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("shell syntax error" in e for e in report["errors"]))

    def test_install_boot_must_be_executable(self):
        (self.root / "scripts" / "termux" / "install-boot.sh").chmod(0o644)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("install-boot.sh: not executable" in e
                            for e in report["errors"]))

    def test_install_boot_missing_is_blocked(self):
        (self.root / "scripts" / "termux" / "install-boot.sh").unlink()
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("install-boot.sh" in e for e in report["errors"]))

    def test_symlink_executable_is_blocked(self):
        target = self.base / "target-script"
        _write(target, "#!/bin/sh\nexit 0\n", 0o755)
        (self.root / "scripts" / "termux" / "setup.sh").unlink()
        os.symlink(target, self.root / "scripts" / "termux" / "setup.sh")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("not a regular file" in e or "symlink" in e
                            for e in report["errors"]))


# ---------------------------------------------------------------------------
# Configuration and secrets
# ---------------------------------------------------------------------------

class ConfigTests(HealthTestBase):
    def test_missing_config_or_state_is_not_ready(self):
        empty_config = self.base / "empty-config"
        empty_config.mkdir(parents=True, exist_ok=True)
        absent_state = self.base / "absent-state"
        before = snapshot(self.state)
        report = health.collect(
            self.root, config_dir=empty_config, state_dir=absent_state,
            project_root=self.project, now=time.time(),
        )
        self.assertNotEqual(report["state"], health.READY)
        self.assertIn(report["state"], (health.CONFIGURED, health.BLOCKED, health.UNAVAILABLE))
        self.assertEqual(snapshot(self.state), before)

    def test_corrupt_policy_is_blocked(self):
        _write(self.config / "ai-team-policy.json", "{not json", 0o600)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("corrupt JSON" in e for e in report["errors"]))

    def test_invalid_policy_schema_is_blocked(self):
        _write(self.config / "ai-team-policy.json",
               json.dumps({"schema_version": 2, "router_free_routes": {}}), 0o600)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("invalid schema" in e for e in report["errors"]))

    def test_invalid_router_limit_is_blocked(self):
        router = valid_router()
        router["limits"] = {"daily_budget_usd": -1}
        _write(self.config / "router.json", json.dumps(router), 0o600)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("invalid schema" in e for e in report["errors"]))

    def test_router_symlink_is_blocked(self):
        target = self.base / "router-target.json"
        _write(target, json.dumps(valid_router()))
        (self.config / "router.json").unlink()
        os.symlink(target, self.config / "router.json")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("router.json: symlink" in e for e in report["errors"]))

    def test_env_symlink_is_blocked(self):
        target = self.base / "env-target"
        _write(target, "GEMINI_API_KEY=secret\n", 0o600)
        os.symlink(target, self.config / ".env")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any(".env: symlink" in e for e in report["errors"]))

    def test_env_too_permissive_is_blocked(self):
        _write(self.config / ".env", "GEMINI_API_KEY=secret\n", 0o644)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("permissions too open" in e for e in report["errors"]))

    def test_valid_env_is_accepted(self):
        _write(self.config / ".env", "GEMINI_API_KEY=secret\n", 0o600)
        report = self.collect()
        self.assertTrue(report["ok"], report["errors"])
        self.assertFalse(any(".env" in e for e in report["errors"]))

    def test_secrets_are_not_printed(self):
        secret = "SUPERSECRET-TOKEN-abc123"
        _write(self.config / ".env", f"GEMINI_API_KEY={secret}\n", 0o600)
        result = self.run_cli("--root", str(self.root), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(secret, result.stdout)
        self.assertNotIn(secret, result.stderr)

    def test_strict_promotes_missing_config_warning_to_blocked(self):
        empty_config = self.base / "empty-config"
        empty_config.mkdir()
        report = health.collect(
            self.root, config_dir=empty_config, state_dir=self.state,
            project_root=self.project, now=time.time(), strict=True,
        )
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("ai-team-policy.json: not found" in e for e in report["errors"]))


# ---------------------------------------------------------------------------
# Disk, workdir and clock
# ---------------------------------------------------------------------------

class DiskAndClockTests(HealthTestBase):
    def test_disk_full_via_mock_statvfs_is_blocked(self):
        # shutil.disk_usage() calls os.statvfs(); injecting the kernel result
        # simulates a full filesystem without touching the real disk.
        full = Statvfs(0, 512, 1000, 0, 50, 0, 0, 0, 0, 0, 255)
        with patch.object(health.os, "statvfs", return_value=full):
            report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any(e.startswith("disk ") for e in report["errors"]))

    def test_disk_full_via_mock_disk_usage_is_blocked(self):
        with patch.object(health.shutil, "disk_usage",
                          return_value=namedtuple("Usage", "total used free")(1000, 950, 50)):
            report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any(e.startswith("disk ") for e in report["errors"]))

    def test_min_free_space_is_enforced(self):
        usage = namedtuple("Usage", "total used free")(10_000_000, 8_000_000, 2_000_000)
        with patch.object(health.shutil, "disk_usage", return_value=usage):
            report = self.collect(min_free_bytes=10 * 1024 * 1024)
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("only" in e and "bytes free" in e for e in report["errors"]))

    def test_disk_full_via_statvfs_mock(self):
        # shutil.disk_usage() reads os.statvfs(); simulate a 10 MB filesystem
        # with 2 MB free and a 10 MiB minimum-free requirement.
        class StatVfs:
            f_bsize = 4096
            f_frsize = 4096
            f_blocks = 10_000_000 // 4096
            f_bfree = 2_000_000 // 4096
            f_bavail = 2_000_000 // 4096

        with patch.object(health.os, "statvfs", return_value=StatVfs()):
            report = self.collect(min_free_bytes=10 * 1024 * 1024)
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("only" in e and "bytes free" in e for e in report["errors"]))

    def test_disk_statvfs_error_is_reported(self):
        with patch.object(health.os, "statvfs", side_effect=OSError(28, "No space left on device")):
            report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("disk check failed" in e for e in report["errors"]))

    def test_readonly_workdir_is_blocked(self):
        if os.geteuid() == 0:
            self.skipTest("root can write to read-only mode bits")
        for path in (self.root, self.config, self.state):
            path.chmod(0o555)
        self.addCleanup(lambda: [p.chmod(0o755) for p in (self.root, self.config, self.state)])
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("workdir is not writable" in e for e in report["errors"]))

    def test_future_heartbeat_is_clock_skew(self):
        # A heartbeat in the future means the checker's clock is behind the
        # worker's (or the worker clock jumped backwards): fail closed.
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        token = proc_start_token(live.pid)
        future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        write_supervisor(
            self.state, self.project,
            supervisor_pid=live.pid, supervisor_identity=token,
            dispatcher={"pid": live.pid, "identity": token, "status": "running",
                        "heartbeat_at": future},
            telegram={"pid": live.pid, "identity": token, "status": "running",
                      "heartbeat_at": future},
        )
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("clock skew" in e for e in report["errors"]))

    def test_backwards_clock_jump_is_blocked(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        token = proc_start_token(live.pid)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_supervisor(
            self.state, self.project,
            supervisor_pid=live.pid, supervisor_identity=token,
            dispatcher={"pid": live.pid, "identity": token, "status": "running",
                        "heartbeat_at": now},
            telegram={"pid": live.pid, "identity": token, "status": "running",
                      "heartbeat_at": now},
        )
        # Pretend the checker's clock jumped backwards by an hour.
        report = self.collect(now=time.time() - 3600)
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("clock skew" in e for e in report["errors"]))

    def test_mixed_clock_skew_is_blocked(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        token = proc_start_token(live.pid)
        now = time.time()
        write_supervisor(
            self.state, self.project,
            supervisor_pid=live.pid, supervisor_identity=token,
            dispatcher={"pid": live.pid, "identity": token, "status": "running",
                        "heartbeat_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 10000))},
            telegram={"pid": live.pid, "identity": token, "status": "running",
                      "heartbeat_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))},
        )
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("clock skew" in e for e in report["errors"]))

    def test_stale_heartbeat_is_blocked(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        token = proc_start_token(live.pid)
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1000))
        write_supervisor(
            self.state, self.project,
            supervisor_pid=live.pid, supervisor_identity=token,
            dispatcher={"pid": live.pid, "identity": token, "status": "running",
                        "heartbeat_at": old},
            telegram={"pid": live.pid, "identity": token, "status": "running",
                      "heartbeat_at": old},
        )
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("stale heartbeat" in e for e in report["errors"]))


# ---------------------------------------------------------------------------
# Runtime PIDs, heartbeats and supervisor state
# ---------------------------------------------------------------------------

class RuntimeTests(HealthTestBase):
    def test_live_supervisor_and_components_are_ready(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        token = proc_start_token(live.pid)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_supervisor(
            self.state, self.project,
            supervisor_pid=live.pid, supervisor_identity=token,
            dispatcher={"pid": live.pid, "identity": token, "status": "running",
                        "heartbeat_at": now},
            telegram={"pid": live.pid, "identity": token, "status": "running",
                      "heartbeat_at": now},
        )
        report = self.collect()
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["state"], health.READY)
        self.assertTrue(report["ready"])
        self.assertTrue(report["running"])

    def test_dead_supervisor_pid_is_blocked(self):
        write_supervisor(
            self.state, self.project,
            supervisor_pid=999999, supervisor_identity="dead-token",
        )
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("not alive" in e for e in report["errors"]))

    def test_pid_reuse_start_token_mismatch_is_blocked(self):
        # Current process is alive, but the recorded identity does not match.
        write_supervisor(
            self.state, self.project,
            supervisor_pid=os.getpid(), supervisor_identity="not-the-current-token",
        )
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("not alive" in e for e in report["errors"]))

    def test_dead_component_pid_is_blocked(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        token = proc_start_token(live.pid)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_supervisor(
            self.state, self.project,
            supervisor_pid=live.pid, supervisor_identity=token,
            dispatcher={"pid": 999999, "identity": "dead", "status": "running",
                        "heartbeat_at": now},
            telegram={"pid": live.pid, "identity": token, "status": "running",
                      "heartbeat_at": now},
        )
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("dispatcher: not running" in e for e in report["errors"]))

    def test_desired_stopped_does_not_block_on_stale_pids(self):
        write_supervisor(
            self.state, self.project, desired="stopped",
            supervisor_pid=999999, supervisor_identity="dead",
            dispatcher={"pid": 999999, "identity": "dead", "status": "stopped",
                        "heartbeat_at": "2020-01-01T00:00:00Z"},
            telegram={"pid": 999999, "identity": "dead", "status": "stopped",
                      "heartbeat_at": "2020-01-01T00:00:00Z"},
        )
        report = self.collect()
        self.assertEqual(report["state"], health.CONFIGURED)
        self.assertFalse(report["ready"])
        self.assertEqual(report["errors"], [])

    def test_corrupt_supervisor_state_is_blocked(self):
        directory = self.state / "supervisor" / _digest(self.project)
        directory.mkdir(parents=True, exist_ok=True)
        _write(directory / "state.json", "{partial json")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("corrupt JSON" in e or "supervisor state" in e
                            for e in report["errors"]))

    def test_supervisor_state_symlink_is_blocked(self):
        directory = self.state / "supervisor" / _digest(self.project)
        directory.mkdir(parents=True, exist_ok=True)
        target = self.base / "outside-supervisor-state.json"
        _write(target, '{"desired": "stopped"}')
        state_path = directory / "state.json"
        if state_path.exists() or state_path.is_symlink():
            state_path.unlink()
        os.symlink(target, state_path)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("symlink" in e for e in report["errors"]))

    def test_config_and_state_directory_symlinks_are_blocked(self):
        config_link = self.base / "config-link"
        os.symlink(self.config, config_link)
        report = health.collect(
            self.root, config_dir=config_link, state_dir=self.state,
            project_root=self.project, now=time.time(),
        )
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("config directory is a symlink" in e
                            for e in report["errors"]))

        state_link = self.base / "state-link"
        os.symlink(self.state, state_link)
        report = health.collect(
            self.root, config_dir=self.config, state_dir=state_link,
            project_root=self.project, now=time.time(),
        )
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("state directory is a symlink" in e
                            for e in report["errors"]))

    def test_fallback_runtime_dead_pid_is_blocked(self):
        # No supervisor state, but a fresh runtime file claims a dead PID.
        runtime_dir = self.state / "orchestrator" / _digest(self.project) / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        _write(runtime_dir / "dispatcher-runtime.json", json.dumps({
            "schema_version": 1,
            "state": "running",
            "pid": 999999,
            "pid_start_token": "dead",
            "heartbeat_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }))
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("runtime says running but process is not alive" in e
                            for e in report["errors"]))


# ---------------------------------------------------------------------------
# Task store and locks (read-only)
# ---------------------------------------------------------------------------

class TaskStoreTests(HealthTestBase):
    def test_corrupt_task_json_is_blocked(self):
        make_task(self.state, self.project, extra={})
        path = task_directory(self.state, self.project) / f"{TASK_ID}.json"
        path.write_text('{"schema_version": 1, "id": "', encoding="utf-8")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("corrupt JSON" in e for e in report["errors"]))

    def test_partial_task_is_blocked(self):
        make_task(self.state, self.project, extra={})
        path = task_directory(self.state, self.project) / f"{TASK_ID}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("revision")
        path.write_text(json.dumps(payload), encoding="utf-8")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("revision must be an integer" in e for e in report["errors"]))

    def test_unknown_task_status_is_blocked(self):
        make_task(self.state, self.project, extra={})
        path = task_directory(self.state, self.project) / f"{TASK_ID}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["status"] = "made_up"
        path.write_text(json.dumps(payload), encoding="utf-8")
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("unknown task status" in e for e in report["errors"]))

    def test_stale_lock_is_detected_and_strict_blocks(self):
        directory = task_directory(self.state, self.project)
        directory.mkdir(parents=True, exist_ok=True)
        lock = directory / f".task-{TASK_ID}.write.lock"
        _write(lock, "")
        old = time.time() - 10_000
        os.utime(lock, (old, old))
        report = self.collect()
        self.assertTrue(report["ok"], report["errors"])
        self.assertTrue(any("stale task lock" in w for w in report["warnings"]))
        strict = health.collect(
            self.root, config_dir=self.config, state_dir=self.state,
            project_root=self.project, now=time.time(), strict=True,
        )
        self.assertEqual(strict["state"], health.BLOCKED)
        self.assertTrue(any("stale task lock" in e for e in strict["errors"]))

    def test_oversized_task_is_blocked(self):
        task_path = task_directory(self.state, self.project) / "0123456789.json"
        task_path.parent.mkdir(parents=True, exist_ok=True)
        task_path.write_bytes(b'{"id": "0123456789", "status": "executing"}' + b"x" * (health.MAX_TASK_BYTES + 1024))
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("too large" in e for e in report["errors"]))

    def test_task_lock_symlink_is_blocked(self):
        task_path = task_directory(self.state, self.project) / "0123456789.json"
        task_path.parent.mkdir(parents=True, exist_ok=True)
        _write(task_path, json.dumps({
            "id": "0123456789", "revision": 1, "status": "executing",
            "request": {"text": "x"}, "checkpoint": {}, "history": [],
        }))
        lock = task_path.with_name(".task-0123456789.write.lock")
        target = self.base / "outside.lock"
        _write(target, "")
        lock.unlink(missing_ok=True)
        os.symlink(target, lock)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("symlink" in e for e in report["errors"]))

    def test_task_store_parent_symlink_is_blocked(self):
        task_dir = task_directory(self.state, self.project)
        if task_dir.exists():
            shutil.rmtree(task_dir)
        outside = self.base / "real-task-store"
        outside.mkdir()
        task_dir.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, task_dir)
        report = self.collect()
        self.assertEqual(report["state"], health.BLOCKED)
        self.assertTrue(any("task store path is a symlink" in e
                            for e in report["errors"]))

    def test_lock_held_by_live_worker_is_not_stale(self):
        directory = task_directory(self.state, self.project)
        directory.mkdir(parents=True, exist_ok=True)
        lock = directory / f".task-{TASK_ID}.write.lock"
        _write(lock, "")
        ready = self.base / "lock-ready"
        holder_code = (
            "import fcntl, os, time\n"
            f"fd = os.open({str(lock)!r}, os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            f"open({str(ready)!r}, 'w').write('ready')\n"
            "time.sleep(8)\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", holder_code])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        deadline = time.time() + 5
        while time.time() < deadline and not ready.exists():
            time.sleep(0.05)
        self.assertTrue(ready.exists(), "holder did not acquire the task lock")
        report = self.collect()
        self.assertTrue(report["ok"], report["errors"])
        self.assertFalse(any("stale task lock" in w for w in report["warnings"]))
        self.assertTrue(any("held by a live worker" in c["detail"]
                            for c in report["checks"] if c["name"].startswith("lock:")))


# ---------------------------------------------------------------------------
# Read-only guarantee and CLI contracts
# ---------------------------------------------------------------------------

class ReadonlyAndCliTests(HealthTestBase):
    def test_health_collect_does_not_modify_tree(self):
        make_task(self.state, self.project, extra={})
        before_root = snapshot(self.root)
        before_config = snapshot(self.config)
        before_state = snapshot(self.state)
        report = self.collect()
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(snapshot(self.root), before_root)
        self.assertEqual(snapshot(self.config), before_config)
        self.assertEqual(snapshot(self.state), before_state)
        self.assertFalse((self.root / "scripts" / "termux" / "__pycache__").exists())

    def test_cli_json_is_readonly_and_has_stable_contract(self):
        make_task(self.state, self.project, extra={})
        before = snapshot(self.state)
        result = self.run_cli("--root", str(self.root),
                             "--project-root", str(self.project),
                             "--config-dir", str(self.config),
                             "--state-dir", str(self.state), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        for key in ("root", "project_root", "config_dir", "state_dir", "state",
                    "ok", "ready", "running", "errors", "warnings", "checks"):
            self.assertIn(key, report)
        self.assertEqual(snapshot(self.state), before)

    def test_cli_exit_codes(self):
        missing = self.base / "does-not-exist"
        result = self.run_cli("--root", str(missing), "--json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["state"], health.UNAVAILABLE)

        (self.root / "scripts" / "termux" / "setup.sh").unlink()
        result = self.run_cli("--root", str(self.root),
                             "--project-root", str(self.project),
                             "--config-dir", str(self.config),
                             "--state-dir", str(self.state), "--json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["state"], health.BLOCKED)

    def test_human_output_has_state_and_no_secrets(self):
        secret = "ANOTHER-SECRET-xyz"
        _write(self.config / ".env", f"GEMINI_API_KEY={secret}\n", 0o600)
        result = self.run_cli("--root", str(self.root),
                             "--project-root", str(self.project),
                             "--config-dir", str(self.config),
                             "--state-dir", str(self.state))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CONFIGURED", result.stdout)
        self.assertNotIn(secret, result.stdout)


# ---------------------------------------------------------------------------
# Recovery evidence: checkpoint preservation, no duplicate dispatch
# ---------------------------------------------------------------------------

class RecoveryEvidenceTests(HealthTestBase):
    @classmethod
    def _orchestrator(cls):
        spec = importlib.util.spec_from_file_location(
            "ai_team_orchestrator_recovery_tests",
            REPO_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py",
        )
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def setUp(self):
        super().setUp()
        self.orchestrator = self._orchestrator()
        self.project_git = self.base / "git-project"
        self.project_git.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project_git)], check=True)
        old_xdg = os.environ.get("XDG_STATE_HOME")
        self.addCleanup(self._restore_xdg, old_xdg)
        os.environ["XDG_STATE_HOME"] = str(self.base / "task-state")
        from ai_team.task_store import TaskStore

        self.store = TaskStore(self.project_git)

    @staticmethod
    def _restore_xdg(value: str | None) -> None:
        if value is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = value

    def _active_task(self, with_checkpoint: bool = True) -> dict:
        item = self.store.create("Recovery fixture", "Verify checkpoint evidence.", [])
        item["status"] = "executing"
        item["active_stage"] = "execute"
        if with_checkpoint:
            item["checkpoint"] = {
                "stage": "execute",
                "revision": item["revision"],
                "result": "partial output preserved",
            }
        self.store.save(item)
        return item

    def _task_files(self) -> list[str]:
        return sorted(path.name for path in self.store.directory.glob("*.json"))

    def test_dead_owner_marks_interrupted_and_preserves_checkpoint(self):
        item = self._active_task()
        before = self._task_files()
        result = self.orchestrator.reconcile_task_workers(self.project_git)
        self.assertEqual(result["recovered"], 1)
        after = self.store.load(item["id"])
        self.assertEqual(after["status"], "interrupted")
        self.assertEqual(after["checkpoint"], item["checkpoint"])
        self.assertGreaterEqual(len(after.get("history", [])), 1)
        # No duplicate dispatch: same single task file, still not executing.
        self.assertEqual(self._task_files(), before)
        again = self.orchestrator.reconcile_task_workers(self.project_git)
        self.assertEqual(again["recovered"], 0)
        self.assertEqual(self.store.load(item["id"])["status"], "interrupted")
        self.assertEqual(self._task_files(), before)

    def test_live_lock_owner_is_not_reclaimed(self):
        item = self._active_task()
        # reconcile_task_workers uses state_dir/task-<id>.lock (not the
        # TaskStore write lock), so hold exactly that file.
        lock_path = self.store.directory / f"task-{item['id']}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.touch()
        ready = self.base / "recovery-lock-ready"
        code = (
            "import fcntl, os, time\n"
            f"fd = os.open({str(lock_path)!r}, os.O_RDWR)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            f"open({str(ready)!r}, 'w').write('ready')\n"
            "time.sleep(8)\n"
        )
        holder = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        deadline = time.time() + 5
        while time.time() < deadline and not ready.exists():
            time.sleep(0.05)
        self.assertTrue(ready.exists(), "holder did not acquire the task lock")
        result = self.orchestrator.reconcile_task_workers(self.project_git)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(self.store.load(item["id"])["status"], "executing")

    def test_health_only_reports_and_never_resumes_or_duplicates(self):
        item = self._active_task()
        path = self.store.task_path(item["id"])
        before = path.read_bytes()
        task_state = self.base / "task-state" / "ai-team"
        runtime_dir = task_state / "orchestrator" / _digest(self.project_git) / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        _write(runtime_dir / "dispatcher-runtime.json", json.dumps({
            "schema_version": 1,
            "state": "running",
            "pid": 999999,
            "pid_start_token": "dead",
            "heartbeat_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }))
        report = health.collect(
            self.root, config_dir=self.config, state_dir=task_state,
            project_root=self.project_git, now=time.time(),
        )
        self.assertFalse(report["ready"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self._task_files(), [f"{item['id']}.json"])


def make_fake_setup_root(base: Path, *, verdict: str = "ok", health_rc: int = 0,
                         autostart_rc: int = 0, healthy: bool = True,
                         status_rc: int = 1) -> Path:
    """A minimal AI TEAM tree for exercising setup.sh stage handling."""
    root = base / "fake-ai-team"
    (root / "ai_team").mkdir(parents=True, exist_ok=True)
    (root / "ai_team" / "__init__.py").write_text("", encoding="utf-8")
    (root / "ai_team" / "config_health.py").write_text(
        "def preflight_report():\n"
        "    return " + repr({
            "verdict": verdict,
            "policy_ok": verdict == "ok",
            "router_ok": verdict == "ok",
        }) + "\n"
        "def format_preflight(report):\n"
        "    return ['mock preflight']\n",
        encoding="utf-8",
    )
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "health_check.py").write_text(
        f"import sys\nsys.exit({health_rc})\n", encoding="utf-8"
    )
    if healthy:
        status_body = (
            'printf "%s\\n" "Диспетчер: ok" "Telegram: ok" "Статус: здоров."; exit 0'
        )
    else:
        status_body = f"exit {status_rc}"
    service = (
        "#!/bin/sh\n"
        'case "$3" in\n'
        f"  install-autostart) exit {autostart_rc} ;;\n"
        "  start) exit 0 ;;\n"
        f"  status) {status_body} ;;\n"
        "  logs) exit 0 ;;\n"
        "  doctor) exit 0 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    (root / "scripts" / "ai-team-service").write_text(service, encoding="utf-8")
    (root / "scripts" / "ai-team-service").chmod(0o755)
    return root


class SetupBootScriptTests(HealthTestBase):
    MINI_REQUIRED = [
        "AGENTS.md", "README.md",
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

    def _populate_mini_root(self, root: Path) -> None:
        for relative in self.MINI_REQUIRED:
            path = root / relative
            if relative == "tests":
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", encoding="utf-8")
        for relative in (
            "scripts/termux/setup.sh",
            "scripts/termux/validate.sh",
            "scripts/termux/boot/50-ai-team.sh",
            "scripts/ai-team-service",
        ):
            (root / relative).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        shutil.copy2(
            REPO_ROOT / "scripts" / "health_check.py",
            root / "scripts" / "health_check.py",
        )

    def test_health_check_script_passes_on_repo(self):
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(self.base / "hc-config")
        env["XDG_STATE_HOME"] = str(self.base / "hc-state")
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "health_check.py")],
            capture_output=True, text=True, env=env, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Termux executables", result.stdout)

    def test_health_check_rejects_non_executable_terminal_script(self):
        mini = self.base / "mini-health-root"
        self._populate_mini_root(mini)
        for relative in (
            "scripts/termux/setup.sh",
            "scripts/termux/validate.sh",
            "scripts/termux/boot/50-ai-team.sh",
            "scripts/ai-team-service",
        ):
            (mini / relative).chmod(0o644)
        result = subprocess.run(
            [sys.executable, str(mini / "scripts" / "health_check.py")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not executable", result.stdout)

    def _run_setup(self, root: Path, *args: str, prefix: str = "/usr",
                  timeout: int = 30) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.update({
            "AI_TEAM_ROOT": str(root),
            "PYTHON": sys.executable,
            "PREFIX": prefix,
            "XDG_CONFIG_HOME": str(self.base / "setup-config"),
            "XDG_STATE_HOME": str(self.base / "setup-state"),
        })
        env.pop("AI_TEAM_ENV_FILE", None)
        return subprocess.run(
            ["sh", str(REPO_ROOT / "scripts" / "termux" / "setup.sh"),
             "--no-pkg", *args],
            capture_output=True, text=True, env=env, cwd=str(root), timeout=timeout,
        )

    def test_setup_script_is_executable_and_valid_shell(self):
        script = REPO_ROOT / "scripts" / "termux" / "setup.sh"
        self.assertTrue(script.is_file())
        mode = stat.S_IMODE(script.stat().st_mode)
        self.assertTrue(mode & stat.S_IXUSR, f"setup.sh mode={mode:04o}")
        result = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_setup_reports_stage_and_preserves_autostart_failure(self):
        root = make_fake_setup_root(self.base, autostart_rc=17)
        result = self._run_setup(root, prefix="/data/data/com.termux/files/usr")
        self.assertEqual(result.returncode, 17, result.stdout + result.stderr)
        self.assertIn("stage=autostart", result.stderr)
        self.assertIn("install-autostart", result.stderr)

    def test_setup_fails_closed_on_invalid_required_config(self):
        root = make_fake_setup_root(self.base, verdict="errors")
        result = self._run_setup(root, prefix="/usr")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stage=config", result.stderr)
        self.assertIn("startup refused", result.stderr)

    def test_setup_health_stage_failure_preserves_exit_code(self):
        root = make_fake_setup_root(self.base, health_rc=23)
        result = self._run_setup(root, prefix="/usr")
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertIn("stage=health", result.stderr)

    def test_setup_readiness_timeout_is_bounded_and_fails(self):
        root = make_fake_setup_root(self.base, healthy=False, status_rc=1)
        result = self._run_setup(root, "--ready-timeout", "2", prefix="/usr")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("did not become healthy within 2 seconds", result.stderr)

    def test_setup_success_reaches_ready(self):
        root = make_fake_setup_root(self.base, healthy=True)
        result = self._run_setup(root, prefix="/usr")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Setup completed", result.stdout)
        self.assertIn("stages=start/readiness/status", result.stdout)

    def test_setup_no_start_is_idempotent_and_informational(self):
        root = make_fake_setup_root(self.base, healthy=True)
        first = self._run_setup(root, "--no-start", prefix="/usr")
        second = self._run_setup(root, "--no-start", prefix="/usr")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("Setup completed (--no-start)", first.stdout)
        self.assertIn("Setup completed (--no-start)", second.stdout)

    def test_setup_with_tests_missing_requirements_exits_1(self):
        root = make_fake_setup_root(self.base)
        result = self._run_setup(root, "--with-tests", prefix="/usr")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stage=deps", result.stderr)
        self.assertIn("requirements-dev.txt", result.stderr)

    def test_setup_root_and_project_root_options(self):
        root = make_fake_setup_root(self.base)
        result = self._run_setup(
            root, "--root", str(root), "--project-root", str(root), prefix="/usr"
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Setup completed", result.stdout)

    def test_setup_missing_project_root_exits_2(self):
        result = self._run_setup(
            self.root, "--project-root", str(self.base / "missing-project"),
            prefix="/usr",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("does not exist", result.stderr)

    def test_setup_root_must_be_a_checkout(self):
        not_a_checkout = self.base / "not-a-checkout"
        not_a_checkout.mkdir()
        (not_a_checkout / "README.md").write_text("x", encoding="utf-8")
        result = self._run_setup(
            self.root, "--root", str(not_a_checkout), prefix="/usr"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("stage=preflight", result.stderr)

    def test_setup_help_exits_0(self):
        result = self._run_setup(self.root, "--help", prefix="/usr")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--ready-timeout", result.stdout)

    def test_setup_invalid_ready_timeout_and_unknown_option_exit_2(self):
        bad_timeout = self._run_setup(self.root, "--ready-timeout", "0")
        self.assertEqual(bad_timeout.returncode, 2)
        self.assertIn("positive integer", bad_timeout.stderr)
        unknown = self._run_setup(self.root, "--definitely-not-an-option")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("Unknown option", unknown.stderr)

    def _run_boot(self, fake_root: Path, home: Path,
                 env_extra: dict | None = None,
                 path_extra: str | None = None) -> subprocess.CompletedProcess:
        home.mkdir(parents=True, exist_ok=True)
        (home / "project").mkdir(exist_ok=True)
        env = dict(os.environ)
        env.update({
            "HOME": str(home),
            "AI_TEAM_ROOT": str(fake_root),
            "AI_TEAM_PROJECT_ROOT": str(home / "project"),
        })
        env.pop("AI_TEAM_ENV_FILE", None)
        if env_extra:
            env.update(env_extra)
        if path_extra:
            env["PATH"] = path_extra + os.pathsep + env.get("PATH", "")
        return subprocess.run(
            ["sh", str(REPO_ROOT / "scripts" / "termux" / "boot" / "50-ai-team.sh")],
            capture_output=True, text=True, env=env, timeout=20,
        )

    def _fake_service(self, root: Path, body: str) -> Path:
        service = root / "scripts" / "ai-team-service"
        service.parent.mkdir(parents=True, exist_ok=True)
        service.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        service.chmod(0o755)
        return service

    def test_boot_hook_propagates_service_exit_code(self):
        fake_root = self.base / "boot-fail"
        self._fake_service(fake_root, "exit 23")
        home = self.base / "boot-home"
        result = self._run_boot(fake_root, home)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        log = (home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("start failed (exit 23)", log)

    def test_boot_hook_missing_service_exits_127(self):
        fake_root = self.base / "boot-missing"
        fake_root.mkdir()
        home = self.base / "boot-home-missing"
        result = self._run_boot(fake_root, home)
        self.assertEqual(result.returncode, 127, result.stdout + result.stderr)
        log = (home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("not found or not executable", log)

    def test_boot_hook_optional_wake_lock_failure_continues(self):
        fake_root = self.base / "boot-wake"
        self._fake_service(fake_root, "exit 0")
        fakebin = self.base / "fakebin"
        fakebin.mkdir()
        wake = fakebin / "termux-wake-lock"
        wake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        wake.chmod(0o755)
        home = self.base / "boot-home-wake"
        result = self._run_boot(fake_root, home, path_extra=str(fakebin))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log = (home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("WARNING: termux-wake-lock failed", log)
        self.assertIn("start command completed", log)

    def test_boot_hook_rotates_large_log(self):
        fake_root = self.base / "boot-rotate"
        self._fake_service(fake_root, "exit 0")
        home = self.base / "boot-home-rotate"
        home.mkdir(parents=True)
        log = home / ".ai-team-boot.log"
        log.write_text("x" * 2000000, encoding="utf-8")
        result = self._run_boot(fake_root, home)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((home / ".ai-team-boot.log.1").is_file())
        self.assertIn("start command completed", log.read_text(encoding="utf-8"))

    def _make_install_tree(self, hook_content: str) -> Path:
        root = self.base / "install-root"
        (root / "scripts" / "termux" / "boot").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            REPO_ROOT / "scripts" / "termux" / "install-boot.sh",
            root / "scripts" / "termux" / "install-boot.sh",
        )
        (root / "scripts" / "termux" / "boot" / "50-ai-team.sh").write_text(
            hook_content, encoding="utf-8"
        )
        (root / "scripts" / "termux" / "install-boot.sh").chmod(0o755)
        (root / "scripts" / "termux" / "boot" / "50-ai-team.sh").chmod(0o755)
        return root

    def _run_install(self, root: Path, home: Path) -> subprocess.CompletedProcess:
        home.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["HOME"] = str(home)
        return subprocess.run(
            ["sh", str(root / "scripts" / "termux" / "install-boot.sh")],
            capture_output=True, text=True, env=env, timeout=20,
        )

    def test_install_boot_installs_executable_hook(self):
        root = self._make_install_tree("#!/bin/sh\nexit 0\n")
        home = self.base / "install-home"
        result = self._run_install(root, home)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        target = home / ".termux" / "boot" / "50-ai-team.sh"
        self.assertTrue(target.is_file())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(target.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")

    def test_install_boot_is_atomic_on_syntax_error(self):
        hook = self._make_install_tree("#!/bin/sh\nexit 0\n")
        home = self.base / "install-home-atomic"
        first = self._run_install(hook, home)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        target = home / ".termux" / "boot" / "50-ai-team.sh"
        old = target.read_text(encoding="utf-8")

        (hook / "scripts" / "termux" / "boot" / "50-ai-team.sh").write_text(
            "if [ ; then\n", encoding="utf-8"
        )
        second = self._run_install(hook, home)
        self.assertEqual(second.returncode, 1, second.stdout + second.stderr)
        self.assertIn("stage=verify", second.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), old)
        self.assertFalse(list((home / ".termux" / "boot").glob(".50-ai-team.sh.*")))

    def test_install_boot_rejects_symlink_source(self):
        root = self._make_install_tree("#!/bin/sh\nexit 0\n")
        source = root / "scripts" / "termux" / "boot" / "50-ai-team.sh"
        target = self.base / "install-source-target.sh"
        target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        source.unlink()
        os.symlink(target, source)
        home = self.base / "install-home-symlink"
        result = self._run_install(root, home)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stage=preflight", result.stderr)
        self.assertFalse((home / ".termux" / "boot" / "50-ai-team.sh").exists())

    def test_install_boot_missing_source_is_blocked(self):
        root = self._make_install_tree("#!/bin/sh\nexit 0\n")
        (root / "scripts" / "termux" / "boot" / "50-ai-team.sh").unlink()
        home = self.base / "install-home-missing"
        result = self._run_install(root, home)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stage=preflight", result.stderr)
        self.assertFalse((home / ".termux" / "boot" / "50-ai-team.sh").exists())


if __name__ == "__main__":
    unittest.main()