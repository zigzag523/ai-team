"""AUTONOMY 3.0 — CLI/service/Termux integration tests (Stage E)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TEAM_ROOT = Path(__file__).resolve().parents[1]
ORCHESTRATOR = TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


class OrchestratorSupervisorCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._old = {name: os.environ.get(name)
                     for name in ("XDG_STATE_HOME", "XDG_CONFIG_HOME")}
        os.environ["XDG_STATE_HOME"] = str(Path(self.temp.name) / "state")
        os.environ["XDG_CONFIG_HOME"] = str(Path(self.temp.name) / "config")

        def restore():
            for name, value in self._old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        subprocess.run(["git", "-C", str(self.root), "init"],
                       capture_output=True, check=True)
        self.orchestrator = load_module("ai_team_orchestrator_sup_cli", ORCHESTRATOR)

    def test_supervisor_subcommand_parses_and_delegates(self):
        parser = self.orchestrator.build_parser()
        for command in ("status", "doctor", "start", "stop", "restart", "logs", "run"):
            args = parser.parse_args(
                ["--root", str(self.root), "supervisor", command])
            self.assertEqual(args.func, self.orchestrator.supervisor_command,
                             command)

    def test_supervisor_status_runs_through_orchestrator_cli(self):
        parser = self.orchestrator.build_parser()
        args = parser.parse_args(["--root", str(self.root), "supervisor", "status"])
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = args.func(args)
        self.assertIn(code, (0, 1))
        output = buffer.getvalue()
        self.assertIn("Автономия", output)
        self.assertIn("Supervisor", output)

    def test_supervisor_doctor_runs_offline(self):
        parser = self.orchestrator.build_parser()
        args = parser.parse_args(["--root", str(self.root), "supervisor", "doctor"])
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = args.func(args)
        self.assertIn(code, (0, 1))
        self.assertIn("[OK] Python", buffer.getvalue())
        self.assertNotIn("http", buffer.getvalue().lower().replace("https", ""))


class ServiceScriptTests(unittest.TestCase):
    script = TEAM_ROOT / "scripts" / "ai-team-service"

    def test_service_script_is_executable_and_documents_commands(self):
        self.assertTrue(self.script.is_file())
        if os.name == "posix":
            self.assertTrue(os.access(self.script, os.X_OK))
        result = subprocess.run(["sh", str(self.script), "help"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("start", "stop", "status", "doctor", "recover",
                        "check-supervisor", "check-dispatcher"):
            self.assertIn(command, result.stdout)

    def test_service_script_rejects_unknown_command(self):
        result = subprocess.run(["sh", str(self.script), "fly-me-to-the-moon"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)

    def test_service_script_status_runs_against_temp_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            env = dict(os.environ)
            env["XDG_STATE_HOME"] = str(Path(td) / "state")
            env["XDG_CONFIG_HOME"] = str(Path(td) / "config")
            env["AI_TEAM_PROJECT_ROOT"] = str(root)
            result = subprocess.run(["sh", str(self.script), "status"],
                                    capture_output=True, text=True, timeout=60,
                                    env=env)
            self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
            self.assertIn("Автономия", result.stdout)


class TermuxScriptTests(unittest.TestCase):
    def test_doctor_recognizes_both_supported_boot_hook_names(self):
        from ai_team import supervisor

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            boot_dir = home / ".termux" / "boot"
            boot_dir.mkdir(parents=True)
            generated = boot_dir / "ai-team-service"
            generated.write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertEqual(supervisor._installed_termux_boot_hook(home), generated)

            generated.unlink()
            static = boot_dir / "50-ai-team.sh"
            static.write_text("#!/bin/sh\n", encoding="utf-8")
            self.assertEqual(supervisor._installed_termux_boot_hook(home), static)

            static.unlink()
            self.assertIsNone(supervisor._installed_termux_boot_hook(home))

    boot_script = TEAM_ROOT / "scripts" / "termux" / "boot" / "50-ai-team.sh"
    installer = TEAM_ROOT / "scripts" / "termux" / "install-boot.sh"

    def test_boot_hook_targets_termux_and_starts_service(self):
        self.assertTrue(self.boot_script.is_file())
        if os.name == "posix":
            self.assertTrue(os.access(self.boot_script, os.X_OK))
        content = self.boot_script.read_text(encoding="utf-8")
        self.assertIn("/data/data/com.termux/files/usr/bin/sh", content)
        self.assertIn("termux-wake-lock", content)
        self.assertIn("ai-team-service", content)
        self.assertIn("service.env", content)
        self.assertIn("AI_TEAM_PROJECT_ROOT", content)
        self.assertIn('--project-root "$AI_TEAM_PROJECT_ROOT"', content)
        self.assertIn("start", content)
        self.assertIn("start", self.installer.read_text(encoding="utf-8"))
        self.assertIn(".termux/boot", self.installer.read_text(encoding="utf-8"))

    def test_boot_hook_never_fails_hard_and_logs_honestly(self):
        content = self.boot_script.read_text(encoding="utf-8")
        self.assertIn("exit 0", content)
        # Honest documentation of Android limits must be present.
        self.assertIn("battery", content.lower())
        self.assertIn("guarantee", content.lower())

    def test_installer_is_executable(self):
        if os.name == "posix":
            self.assertTrue(os.access(self.installer, os.X_OK))


class HealthCheckTests(unittest.TestCase):
    def test_health_check_passes_with_autonomy_modules(self):
        result = subprocess.run(
            [sys.executable, str(TEAM_ROOT / "scripts" / "health_check.py")],
            capture_output=True, text=True, timeout=120, cwd=str(TEAM_ROOT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[OK] Required project files", result.stdout)

    def test_health_check_requires_autonomy_files(self):
        module = load_module("ai_team_health_check_autonomy",
                             TEAM_ROOT / "scripts" / "health_check.py")
        for required in ("ai_team/supervision.py", "ai_team/supervisor.py",
                         "ai_team/dispatcher.py", "ai_team/leases.py",
                         "ai_team/notify.py", "scripts/ai-team-service",
                         "scripts/termux/boot/50-ai-team.sh"):
            self.assertIn(required, module.REQUIRED)


if __name__ == "__main__":
    unittest.main()
