"""Regression tests: `ai_team` must never be shadowed by the working directory.

Historical defect (2026-12-27): `python -m ai_team.*` puts the current working
directory first on sys.path, before PYTHONPATH.  Running `scripts/ai-team-service
status` from a project that contains its own `ai_team/` package imported that
package instead of the installed one:

    File "/tmp/shadow/ai_team/__init__.py", line 1, in <module>
    RuntimeError: shadowed

The wrappers now pass ``-P`` (Python 3.11+: do not prepend cwd/script dir to
sys.path) and the Supervisor/TaskControl child commands do the same.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ai_team import supervisor, task_control

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICE_SCRIPT = REPO_ROOT / "scripts" / "ai-team-service"


class TestPackageShadowing(unittest.TestCase):
    def test_supervisor_component_command_disables_cwd_on_sys_path(self):
        command = supervisor.component_command(Path("/tmp/some-project"), "dispatcher")
        self.assertEqual(command[0], sys.executable)
        self.assertIn("-P", command[:3])
        self.assertIn("ai_team.dispatcher", command)

    def test_service_status_survives_foreign_ai_team_package_in_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            shadow = Path(td) / "shadow"
            (shadow / "ai_team").mkdir(parents=True)
            (shadow / "ai_team" / "__init__.py").write_text(
                'raise RuntimeError("shadowed by the project working directory")\n',
                encoding="utf-8",
            )
            project = Path(td) / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            env = dict(os.environ)
            env.update({
                "XDG_STATE_HOME": str(Path(td) / "state"),
                "XDG_CONFIG_HOME": str(Path(td) / "config"),
                "AI_TEAM_PROJECT_ROOT": str(project),
            })
            result = subprocess.run(
                [str(SERVICE_SCRIPT), "status"],
                cwd=str(shadow),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            combined = result.stdout + result.stderr
            self.assertNotIn("shadowed by the project working directory", combined)
            self.assertNotIn("Traceback", combined)
            self.assertIn("Автономия AI Team", combined)

    def test_task_control_child_argv_disables_cwd_on_sys_path(self):
        # Every `python -m ai_team*` child command built by TaskControl uses -P.
        source = Path(task_control.__file__).read_text(encoding="utf-8")
        self.assertIn('sys.executable,\n            "-P",\n            "-m",', source)
        self.assertNotIn('sys.executable,\n            "-m",', source)


if __name__ == "__main__":
    unittest.main()
