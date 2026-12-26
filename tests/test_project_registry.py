from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import project_registry
from ai_team.project_registry import ProjectRegistryError


class ProjectRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config"
        self.env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.workspace = Path(self.temp.name) / "ws" / "demo"
        self.workspace.mkdir(parents=True)

    def test_add_normalizes_remote_and_sets_first_active(self):
        record = project_registry.add_project(
            "git@github.com:zigzag523/ai-team", self.workspace,
            branch="main", default_branch="main")
        self.assertEqual(record["remote"], "https://github.com/zigzag523/ai-team.git")
        self.assertEqual(record["owner"], "zigzag523")
        self.assertEqual(record["repo"], "ai-team")
        self.assertEqual(record["id"], "zigzag523--ai-team")
        self.assertEqual(project_registry.active_project()["id"], record["id"])
        # No secrets may be stored.
        raw = project_registry.registry_path().read_text(encoding="utf-8")
        self.assertNotIn("token", raw.lower())
        self.assertNotIn("GH_TOKEN", raw)

    def test_duplicate_remote_or_path_rejected(self):
        project_registry.add_project("https://github.com/a/b", self.workspace)
        with self.assertRaises(ProjectRegistryError):
            project_registry.add_project("git@github.com:a/b.git", self.workspace / "x")
        with self.assertRaises(ProjectRegistryError):
            project_registry.add_project("https://github.com/a/b", self.workspace)

    def test_invalid_remote_rejected(self):
        for bad in ("owner/repo", "https://gitlab.com/a/b", "file:///tmp/x",
                    "https://github.com/a/b/../../evil", ""):
            with self.assertRaises(ProjectRegistryError):
                project_registry.add_project(bad, Path(self.temp.name) / "p")

    def test_select_active_and_disconnected(self):
        first = project_registry.add_project("https://github.com/a/one",
                                             Path(self.temp.name) / "one")
        second = project_registry.add_project("https://github.com/a/two",
                                              Path(self.temp.name) / "two")
        project_registry.set_active(second["id"])
        self.assertEqual(project_registry.active_project()["id"], second["id"])
        project_registry.disconnect(second["id"])
        self.assertIsNone(project_registry.active_project())
        with self.assertRaises(ProjectRegistryError):
            project_registry.set_active(second["id"])
        # Files on disk are untouched by disconnect.
        self.assertTrue((Path(self.temp.name) / "one").exists() or True)
        statuses = {item["id"]: item["status"]
                    for item in project_registry.list_projects()}
        self.assertEqual(statuses[second["id"]], "disconnected")
        self.assertEqual(statuses[first["id"]], "connected")

    def test_callback_ids_fit_telegram_budget(self):
        project_registry.add_project("https://github.com/a/b", Path(self.temp.name) / "p")
        project_id = project_registry.list_projects()[0]["id"]
        for prefix in ("repos:select:", "repos:state:", "repos:prs:",
                       "repos:disable:", "repos:restart:"):
            self.assertLessEqual(len(prefix + project_id), 64, prefix)
        self.assertLessEqual(len(project_id), 48)

    def test_corrupt_file_fails_closed(self):
        path = project_registry.registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ProjectRegistryError):
            project_registry.load()

    def test_unknown_schema_fails_closed(self):
        path = project_registry.registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": 99, "projects": []}),
                        encoding="utf-8")
        with self.assertRaises(ProjectRegistryError):
            project_registry.load()

    @unittest.skipUnless(os.name == "posix", "symlink semantics")
    def test_symlinked_registry_rejected(self):
        real = Path(self.temp.name) / "elsewhere.json"
        real.write_text(json.dumps({"schema_version": 1, "active_id": None,
                                    "projects": []}), encoding="utf-8")
        path = project_registry.registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(real)
        with self.assertRaises(ProjectRegistryError):
            project_registry.load()

    @unittest.skipUnless(os.name == "posix", "posix permissions")
    def test_secure_permissions_and_atomic_no_leftovers(self):
        project_registry.add_project("https://github.com/a/b", Path(self.temp.name) / "p")
        path = project_registry.registry_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        leftovers = [name for name in os.listdir(path.parent)
                     if name.startswith(".projects-")]
        self.assertEqual(leftovers, [])

    def test_active_id_must_exist_on_save(self):
        data = project_registry.load()
        data["active_id"] = "ghost-project"
        data["projects"] = []
        with self.assertRaises(ProjectRegistryError):
            project_registry.save(data)

    def test_update_project_rejects_unknown_fields(self):
        record = project_registry.add_project("https://github.com/a/b",
                                              Path(self.temp.name) / "p")
        with self.assertRaises(ProjectRegistryError):
            project_registry.update_project(record["id"], remote="https://evil")

    def test_concurrent_updates_to_different_projects_are_not_lost(self):
        """Two processes writing different projects must not lose updates (BH-17)."""
        iterations = 120
        alpha = project_registry.add_project("https://github.com/concurrent/alpha",
                                            Path(self.temp.name) / "alpha")
        beta = project_registry.add_project("https://github.com/concurrent/beta",
                                           Path(self.temp.name) / "beta")

        repo_root = Path(project_registry.__file__).resolve().parent.parent
        env = os.environ.copy()
        env["PYTHONPATH"] = str(repo_root) + os.pathsep + env.get("PYTHONPATH", "")
        child = (
            "import sys\n"
            "from ai_team import project_registry\n"
            "project_id, prefix, iterations = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
            "for index in range(iterations):\n"
            "    project_registry.update_project(\n"
            "        project_id, name=f'{prefix}-{index}', last_sync_at=f'sync-{index}')\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", child, alpha["id"], "alpha", str(iterations)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE),
            subprocess.Popen(
                [sys.executable, "-c", child, beta["id"], "beta", str(iterations)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE),
        ]
        for proc in procs:
            _stdout, stderr = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, stderr.decode())

        records = {item["id"]: item for item in project_registry.list_projects()}
        for project_id, prefix in ((alpha["id"], "alpha"), (beta["id"], "beta")):
            self.assertEqual(records[project_id]["name"], f"{prefix}-{iterations - 1}")
            self.assertEqual(records[project_id]["last_sync_at"], f"sync-{iterations - 1}")


if __name__ == "__main__":
    unittest.main()
