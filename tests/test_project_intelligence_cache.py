from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_team.project_intelligence as project_intelligence
from ai_team.project_intelligence import analyze_project, index_cache_path


class ProjectIntelligenceCacheTests(unittest.TestCase):
    def _project(self, root: Path) -> Path:
        package = root / "pkg"
        package.mkdir(parents=True)
        source = package / "service.py"
        source.write_text(
            "class Service:\\n    pass\\n\\ndef run():\\n    return Service()\\n",
            encoding="utf-8",
        )
        (package / "__init__.py").write_text("", encoding="utf-8")
        return source

    def test_second_scan_reuses_cached_ast_without_reparsing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            self._project(root)
            state = Path(td) / "state"
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
                with patch.object(
                    project_intelligence, "_python_imports",
                    wraps=project_intelligence._python_imports,
                ) as parser:
                    first = analyze_project(root)
                    first_calls = parser.call_count
                    second = analyze_project(root)
                self.assertEqual(first["analysis_cache"]["misses"], 2)
                self.assertEqual(first["analysis_cache"]["hits"], 0)
                self.assertEqual(second["analysis_cache"]["misses"], 0)
                self.assertEqual(second["analysis_cache"]["hits"], 2)
                self.assertEqual(parser.call_count, first_calls)
                self.assertEqual(first["python"]["symbols"], second["python"]["symbols"])

    def test_only_changed_file_is_reparsed_and_profile_is_updated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            source = self._project(root)
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
                first = analyze_project(root)
                self.assertEqual(first["analysis_cache"]["misses"], 2)
                source.write_text(
                    "class ServiceV2:\\n    pass\\n\\ndef run():\\n    return ServiceV2()\\n",
                    encoding="utf-8",
                )
                second = analyze_project(root)
                self.assertEqual(second["analysis_cache"]["hits"], 1)
                self.assertEqual(second["analysis_cache"]["misses"], 1)
                self.assertIn("ServiceV2@1", second["python"]["symbols"]["pkg/service.py"])

    def test_deleted_files_are_removed_from_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            source = self._project(root)
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
                analyze_project(root)
                source.unlink()
                analyze_project(root)
                cache = json.loads(index_cache_path(root).read_text(encoding="utf-8"))
                self.assertEqual(set(cache["files"]), {"pkg/__init__.py"})

    def test_corrupt_cache_is_rebuilt_and_cache_stores_no_source_text(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            source = self._project(root)
            secret_marker = "DO_NOT_PERSIST_SOURCE_83f2"
            source.write_text(
                f'API_TOKEN = "{secret_marker}"\\n\\ndef visible():\\n    pass\\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
                cache_path = index_cache_path(root)
                cache_path.write_text("{broken", encoding="utf-8")
                profile = analyze_project(root)
                saved = cache_path.read_text(encoding="utf-8")
                self.assertEqual(profile["analysis_cache"]["misses"], 2)
                self.assertNotIn(secret_marker, saved)
                self.assertNotIn("API_TOKEN", saved)
                self.assertNotIn("visible():", saved)
                self.assertFalse(cache_path.is_relative_to(root))
                if os.name == "posix":
                    self.assertEqual(cache_path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(cache_path.parent.stat().st_mode & 0o777, 0o700)

    def test_cache_write_failure_does_not_break_analysis(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            self._project(root)
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
                with patch.object(project_intelligence, "_save_analysis_cache", side_effect=OSError("read-only")):
                    profile = analyze_project(root)
                self.assertEqual(profile["python"]["files"], 2)
                self.assertEqual(profile["analysis_cache"]["misses"], 2)


if __name__ == "__main__":
    unittest.main()
