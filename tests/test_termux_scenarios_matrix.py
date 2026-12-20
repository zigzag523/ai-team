"""18 local counterparts for docs/TERMUX_18_SCENARIOS.md (п.9 Termux).

Honest scope: Android/Termux hardware is NOT present here, so every scenario on a
real device remains `DEVICE VERIFIED=нет`. These tests exercise the REAL POSIX sh
scripts (`scripts/termux/boot/50-ai-team.sh`, `scripts/termux/install-boot.sh`) via
`/bin/sh` in isolated temporary HOME/XDG directories with a recorder stub instead
of starting real daemons, plus read-only `scripts/ai-team-service status/doctor`
and offline `scripts/health_check.py`. No network, no real Telegram/LLM, no daemons.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import pytest

from ai_team import service as legacy_service

pytestmark = pytest.mark.integration

TEAM_ROOT = Path(__file__).resolve().parents[1]
BOOT_SRC = TEAM_ROOT / "scripts" / "termux" / "boot" / "50-ai-team.sh"
INSTALLER_SRC = TEAM_ROOT / "scripts" / "termux" / "install-boot.sh"
SERVICE_SCRIPT = TEAM_ROOT / "scripts" / "ai-team-service"

RECORDER_BODY = """#!/bin/sh
{
  echo "---CALL---"
  echo "CWD=$(pwd)"
  printf 'ARG=%s\\n' "$@"
  echo "ENV_AI_TEAM_ROOT=${AI_TEAM_ROOT:-<unset>}"
  echo "ENV_PROJECT_ROOT=${AI_TEAM_PROJECT_ROOT:-<unset>}"
} >> "$BOOT_TEST_RECORD"
exit 0
"""


class TermuxScenariosMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.xdg_cfg = self.base / "xdg-config"
        self.xdg_state = self.base / "xdg-state"
        self.xdg_cfg.mkdir()
        self.xdg_state.mkdir()
        self.record_file = self.base / "recorder.log"
        self.fake_bin = self.base / "fake-bin"
        self.fake_bin.mkdir()

    def _base_env(self, extra: dict[str, str] | None = None, with_wake_lock: bool = False) -> dict[str, str]:
        env = {
            "PATH": (str(self.fake_bin) + ":" if with_wake_lock else "") + "/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg_cfg),
            "XDG_STATE_HOME": str(self.xdg_state),
            "PYTHON": sys.executable,
            "BOOT_TEST_RECORD": str(self.record_file),
        }
        if extra:
            env.update(extra)
        return env

    def _make_install(self, location: Path, with_service: bool = True) -> Path:
        install = location
        (install / "scripts").mkdir(parents=True, exist_ok=True)
        if with_service:
            script = install / "scripts" / "ai-team-service"
            script.write_text(RECORDER_BODY, encoding="utf-8")
            script.chmod(0o700)
        return install

    def _run_boot(self, script: Path, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
        # Run via `sh <file>`: Termux shebang /data/... is not executable on Linux, POSIX body is identical.
        return subprocess.run(
            ["sh", str(script)], cwd=str(cwd), env=env,
            capture_output=True, text=True, timeout=15,
        )

    def _calls(self) -> list[dict]:
        if not self.record_file.exists():
            return []
        blocks = self.record_file.read_text(encoding="utf-8").split("---CALL---\n")[1:]
        out = []
        for b in blocks:
            lines = b.strip("\n").splitlines()
            args = [line[4:] for line in lines if line.startswith("ARG=")]
            kv = {}
            for line in lines:
                if "=" in line and not line.startswith("ARG="):
                    k, v = line.split("=", 1)
                    kv[k] = v
            out.append({"args": args, "kv": kv})
        return out

    # --- 1..3: Pre-flight, syntax, honesty ---
    def test_01_health_check_offline_green(self):
        proc = subprocess.run(
            [sys.executable, str(TEAM_ROOT / "scripts" / "health_check.py")],
            cwd=str(TEAM_ROOT), env=self._base_env(),
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("[OK] Required project files", proc.stdout)

    def test_02_scripts_posix_syntax_and_executable(self):
        for script in (BOOT_SRC, INSTALLER_SRC, SERVICE_SCRIPT):
            self.assertTrue(os.access(script, os.X_OK), f"{script} must be executable")
            proc = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, f"sh -n failed for {script}: {proc.stderr}")

    def test_03_boot_script_declares_android_limits_and_termux_shebang(self):
        text = BOOT_SRC.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/data/data/com.termux/files/usr/bin/sh"))
        self.assertIn("termux-wake-lock", text)
        self.assertIn("ai-team-service", text)
        self.assertIn("exit 0", text)
        self.assertIn("battery", text.lower())
        self.assertIn("guarantee", text.lower())

    # --- 4..6: Installation ---
    def test_04_install_boot_creates_hook_0700_in_home_boot(self):
        proc = subprocess.run(
            ["sh", str(INSTALLER_SRC)], cwd=str(self.base), env=self._base_env(),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        boot_dir = self.home / ".termux" / "boot"
        installed = boot_dir / "50-ai-team.sh"
        self.assertTrue(boot_dir.is_dir() and not boot_dir.is_symlink())
        self.assertEqual(boot_dir.stat().st_mode & 0o777, 0o700)
        self.assertTrue(installed.is_file() and os.access(installed, os.X_OK))
        self.assertEqual(installed.stat().st_mode & 0o777, 0o700)
        self.assertEqual(installed.read_text(encoding="utf-8"), BOOT_SRC.read_text(encoding="utf-8"))

    def test_05_install_boot_project_root_saves_private_service_env_without_clobber(self):
        proj = self.base / "termux-project"
        proj.mkdir()
        proc1 = subprocess.run(
            ["sh", str(INSTALLER_SRC), "--project-root", str(proj)],
            cwd=str(self.base), env=self._base_env(), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        env_file = self.xdg_cfg / "ai-team" / "service.env"
        self.assertTrue(env_file.is_file())
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        content = env_file.read_text(encoding="utf-8")
        self.assertIn(f'AI_TEAM_PROJECT_ROOT="{proj}"', content)
        self.assertIn(f'AI_TEAM_ROOT="{TEAM_ROOT}"', content)
        for forbidden in ("token", "secret", "api_key", "bot"):
            self.assertNotIn(forbidden, content.lower())
        # Re-running installer without --project-root preserves the saved service.env:
        proc2 = subprocess.run(
            ["sh", str(INSTALLER_SRC)], cwd=str(self.base),
            env=self._base_env({"AI_TEAM_PROJECT_ROOT": ""}),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(env_file.read_text(encoding="utf-8"), content)

    def test_06_install_autostart_compat_writes_valid_hook_and_service_env(self):
        proj = self.base / "compat-project"
        proj.mkdir()
        boot_dir = self.home / ".termux" / "boot"
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.xdg_cfg), "HOME": str(self.home)}):
            rc = legacy_service.install_autostart(proj, boot_dir=boot_dir)
        self.assertEqual(rc, 0)
        script_path = boot_dir / "ai-team-service"
        env_file = self.xdg_cfg / "ai-team" / "service.env"
        self.assertTrue(script_path.is_file())
        self.assertEqual(script_path.stat().st_mode & 0o777, 0o700)
        self.assertTrue(env_file.is_file())
        self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
        self.assertIn(f'AI_TEAM_PROJECT_ROOT="{proj}"', env_file.read_text(encoding="utf-8"))
        proc = subprocess.run(["sh", "-n", str(script_path)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = script_path.read_text(encoding="utf-8")
        self.assertIn("service.env", text)
        self.assertIn("termux-wake-lock", text)

    # --- 7..16: Boot hook execution with recorder stub (never real daemons) ---
    def test_07_cold_boot_noninteractive_ignores_pwd_and_uses_home_ai_team(self):
        default_install = self._make_install(self.home / "ai-team")
        boot_copy = self.base / "50-ai-team.sh"
        shutil.copy2(BOOT_SRC, boot_copy)
        unrelated = self.base / "unrelated-pwd"
        unrelated.mkdir()
        proc = self._run_boot(boot_copy, cwd=unrelated, env=self._base_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = self._calls()
        self.assertEqual(len(calls), 1, f"log: {(self.home / '.ai-team-boot.log').read_text()}")
        self.assertEqual(calls[0]["args"], ["start"])
        self.assertEqual(calls[0]["kv"]["CWD"], str(default_install.resolve()))
        boot_log = (self.home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("AI Team Termux:Boot: starting supervisor", boot_log)

    def test_08_custom_ai_team_root_with_space(self):
        custom_root = self._make_install(self.base / "custom ai team")
        boot_copy = self.base / "50-custom.sh"
        shutil.copy2(BOOT_SRC, boot_copy)
        proc = self._run_boot(boot_copy, cwd=self.home, env=self._base_env({"AI_TEAM_ROOT": str(custom_root)}))
        self.assertEqual(proc.returncode, 0)
        calls = self._calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["kv"]["CWD"], str(custom_root.resolve()))
        self.assertEqual(calls[0]["args"], ["start"])

    def test_09_ai_team_project_root_env_reaches_service(self):
        install = self._make_install(self.home / "ai-team")
        proj = self.base / "target-git-project"
        proj.mkdir()
        proc = self._run_boot(
            BOOT_SRC, cwd=self.home,
            env=self._base_env({"AI_TEAM_ROOT": str(install), "AI_TEAM_PROJECT_ROOT": str(proj)}),
        )
        self.assertEqual(proc.returncode, 0)
        calls = self._calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"], ["--project-root", str(proj.resolve()), "start"])
        self.assertEqual(calls[0]["kv"]["CWD"], str(proj.resolve()))
        self.assertEqual(calls[0]["kv"]["ENV_PROJECT_ROOT"], str(proj.resolve()))
        self.assertIn(f"project root: {proj.resolve()}", (self.home / ".ai-team-boot.log").read_text(encoding="utf-8"))

    def test_10_project_root_from_service_env_works_without_env_var(self):
        install = self._make_install(self.home / "ai-team")
        proj = self.base / "saved-by-service-env"
        proj.mkdir()
        env_dir = self.xdg_cfg / "ai-team"
        env_dir.mkdir(parents=True, exist_ok=True)
        service_env = env_dir / "service.env"
        service_env.write_text(f'AI_TEAM_PROJECT_ROOT="{proj}"\n', encoding="utf-8")
        service_env.chmod(0o600)
        # Environment does NOT have AI_TEAM_PROJECT_ROOT — exactly like non-interactive Termux:Boot:
        env = self._base_env({"AI_TEAM_ROOT": str(install)})
        self.assertNotIn("AI_TEAM_PROJECT_ROOT", env)
        proc = self._run_boot(BOOT_SRC, cwd=self.home, env=env)
        self.assertEqual(proc.returncode, 0)
        calls = self._calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"], ["--project-root", str(proj.resolve()), "start"])

    def test_11_project_path_with_multiple_spaces_not_split(self):
        install = self._make_install(self.home / "ai-team")
        proj = self.base / "мой  проект   2026"
        proj.mkdir()
        proc = self._run_boot(
            BOOT_SRC, cwd=self.home,
            env=self._base_env({"AI_TEAM_ROOT": str(install), "AI_TEAM_PROJECT_ROOT": str(proj)}),
        )
        self.assertEqual(proc.returncode, 0)
        calls = self._calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"], ["--project-root", str(proj.resolve()), "start"],
                         f"path must arrive as ONE argv element: {calls}")

    def test_12_service_env_priority_and_env_fallback_documented_consistently(self):
        install_a = self._make_install(self.base / "team-a")
        proj_env = self.base / "proj-from-env"
        proj_env.mkdir()
        proj_saved = self.base / "proj-from-service-env"
        proj_saved.mkdir()
        env_file = self.xdg_cfg / "ai-team" / "service.env"
        # Case 1: service.env present -> its values win:
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(f'AI_TEAM_PROJECT_ROOT="{proj_saved}"\n', encoding="utf-8")
        env_file.chmod(0o600)
        proc1 = self._run_boot(
            BOOT_SRC, cwd=self.home,
            env=self._base_env({"AI_TEAM_ROOT": str(install_a), "AI_TEAM_PROJECT_ROOT": str(proj_env)}),
        )
        self.assertEqual(proc1.returncode, 0)
        self.assertEqual(self._calls()[0]["args"], ["--project-root", str(proj_saved.resolve()), "start"])
        # Case 2: remove service.env -> environment is honoured:
        self.record_file.unlink()
        env_file.unlink()
        proc2 = self._run_boot(
            BOOT_SRC, cwd=self.home,
            env=self._base_env({"AI_TEAM_ROOT": str(install_a), "AI_TEAM_PROJECT_ROOT": str(proj_env)}),
        )
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(self._calls()[0]["args"], ["--project-root", str(proj_env.resolve()), "start"])

    def test_13_symlinked_service_env_is_refused(self):
        install = self._make_install(self.home / "ai-team")
        evil_target = self.base / "evil.env"
        marker = self.base / "SHOULD_NOT_BE_CREATED"
        evil_target.write_text(f"touch '{marker}'\n", encoding="utf-8")
        env_dir = self.xdg_cfg / "ai-team"
        env_dir.mkdir(parents=True)
        os.symlink(str(evil_target), str(env_dir / "service.env"))
        proc = self._run_boot(BOOT_SRC, cwd=self.home, env=self._base_env({"AI_TEAM_ROOT": str(install)}))
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(marker.exists(), "symlinked service.env must NEVER be sourced!")
        boot_log = (self.home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("symlink skipped", boot_log)
        self.assertEqual(len(self._calls()), 1, "service still starts with safe defaults")

    def test_14_wake_lock_optional_and_used_when_present(self):
        install = self._make_install(self.home / "ai-team")
        # (a) without termux-wake-lock:
        proc1 = self._run_boot(BOOT_SRC, cwd=self.home, env=self._base_env({"AI_TEAM_ROOT": str(install)}))
        self.assertEqual(proc1.returncode, 0)
        log = (self.home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("termux-wake-lock: not available (continuing without it)", log)
        self.assertEqual(len(self._calls()), 1)
        # (b) with fake termux-wake-lock on PATH:
        wl_marker = self.base / "wake-lock-called"
        wl = self.fake_bin / "termux-wake-lock"
        wl.write_text(f"#!/bin/sh\ntouch '{wl_marker}'\nexit 0\n", encoding="utf-8")
        wl.chmod(0o700)
        proc2 = self._run_boot(
            BOOT_SRC, cwd=self.home,
            env=self._base_env({"AI_TEAM_ROOT": str(install)}, with_wake_lock=True),
        )
        self.assertEqual(proc2.returncode, 0)
        self.assertTrue(wl_marker.exists(), "termux-wake-lock must be invoked when available on PATH")
        log2 = (self.home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("termux-wake-lock: held", log2)
        self.assertEqual(len(self._calls()), 2)

    def test_15_nonexistent_project_root_blocks_service_start_and_exits_zero(self):
        install = self._make_install(self.home / "ai-team")
        missing = self.base / "does-not-exist-12345"
        proc = self._run_boot(
            BOOT_SRC, cwd=self.home,
            env=self._base_env({"AI_TEAM_ROOT": str(install), "AI_TEAM_PROJECT_ROOT": str(missing)}),
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self._calls(), [], "service must NOT start when project root does not exist")
        log = (self.home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertIn("ERROR: AI_TEAM_PROJECT_ROOT is not an existing directory", log)

    def test_16_missing_service_script_exits_zero_with_honest_log(self):
        incomplete = self._make_install(self.base / "incomplete-team", with_service=False)
        # Also test non-executable service script:
        non_exec = self.base / "nonexec-team"
        self._make_install(non_exec, with_service=True)
        script_ne = non_exec / "scripts" / "ai-team-service"
        script_ne.chmod(0o600)
        for bad_root in (incomplete, non_exec):
            proc = self._run_boot(
                BOOT_SRC, cwd=self.home,
                env=self._base_env({"AI_TEAM_ROOT": str(bad_root), "AI_TEAM_PROJECT_ROOT": str(self.base)}),
            )
            self.assertEqual(proc.returncode, 0)
        log = (self.home / ".ai-team-boot.log").read_text(encoding="utf-8")
        self.assertGreaterEqual(log.count("not found or not executable"), 2)
        self.assertEqual(self._calls(), [])

    # --- 17: Real read-only CLI status + doctor on temp git project ---
    def test_17_real_service_status_and_doctor_offline_on_temp_project(self):
        proj = self.base / "cli-project"
        proj.mkdir()
        subprocess.run(["git", "init", "-q", str(proj)], check=True, env=self._base_env())
        env = self._base_env({
            "AI_TEAM_PROJECT_ROOT": str(proj),
            "PYTHON": sys.executable,
        })
        st = subprocess.run(
            ["sh", str(SERVICE_SCRIPT), "status"], cwd=str(proj), env=env,
            capture_output=True, text=True, timeout=45,
        )
        self.assertIn(st.returncode, (0, 1), st.stdout + st.stderr)
        self.assertIn("Автономия", st.stdout)
        doc = subprocess.run(
            ["sh", str(SERVICE_SCRIPT), "doctor"], cwd=str(proj), env=env,
            capture_output=True, text=True, timeout=60,
        )
        self.assertIn(doc.returncode, (0, 1), doc.stdout + doc.stderr)
        self.assertIn("Сетевых проверок и обращений к моделям не выполнялось.", doc.stdout)
        self.assertNotIn("Termux environment: обнаружен", doc.stdout)

    # --- 18: Integrity of the 18-scenario document itself ---
    def test_18_doc_lists_exactly_18_scenarios_with_device_verified_net(self):
        doc = (TEAM_ROOT / "docs" / "TERMUX_18_SCENARIOS.md").read_text(encoding="utf-8")
        heads = re.findall(r"^## Сценарий (\d+) — .+$", doc, flags=re.M)
        self.assertEqual(heads, [str(i) for i in range(1, 19)])
        sections = re.split(r"^## Сценарий \d+ — ", doc, flags=re.M)[1:]
        self.assertEqual(len(sections), 18)
        for idx, sec in enumerate(sections, start=1):
            self.assertIn("DEVICE VERIFIED=нет", sec, f"Сценарий {idx} must state DEVICE VERIFIED=нет")
            self.assertIn(f"test_{idx:02d}", sec)
        for forbidden in ("DEPLOYMENT READY", "DEPLOYED AND RUNNING", "CODE COMPLETE", "TESTS PASSED", "Remaining work"):
            self.assertNotIn(forbidden, doc)
        self.assertNotIn("проверено на Android", doc.lower())


if __name__ == "__main__":
    unittest.main()
