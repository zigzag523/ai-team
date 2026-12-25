from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.project_intelligence import analyze_project, format_profile, profile_path, save_profile


class ProjectIntelligenceTests(unittest.TestCase):
    def _project(self, root: Path) -> None:
        (root / "pkg").mkdir(parents=True)
        (root / "tests").mkdir()
        (root / "README.md").write_text("# Demo\n", encoding="utf-8")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\ndependencies = ["aiogram>=3.0", "pydantic>=2"]\n'
            '[project.optional-dependencies]\ndev = ["pytest>=8"]\n',
            encoding="utf-8",
        )
        (root / "main.py").write_text(
            "from pkg.service import run\n\n"
            "def main():\n    return run()\n\n"
            'if __name__ == "__main__":\n    main()\n',
            encoding="utf-8",
        )
        (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (root / "pkg" / "service.py").write_text(
            "class Service:\n    pass\n\ndef run():\n    return Service()\n",
            encoding="utf-8",
        )
        (root / "tests" / "test_main.py").write_text(
            "def test_smoke():\n    assert True\n", encoding="utf-8"
        )
        (root / ".env").write_text(
            "PLAYEROK_TOKEN=not-a-real-secret-value\n", encoding="utf-8"
        )
        (root / "config.py").write_text(
            'API_TOKEN = "not-a-real-secret-value"\n', encoding="utf-8"
        )

    def test_builds_project_map_and_detects_python_dependencies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            self._project(root)

            profile = analyze_project(root)

            self.assertEqual(profile["schema_version"], 1)
            self.assertEqual(profile["python"]["files"], 5)
            self.assertEqual(profile["tests"]["files"], 1)
            self.assertIn("pytest", profile["dependency_names"])
            self.assertIn("aiogram", profile["dependency_names"])
            self.assertIn("aiogram (Telegram bot framework)", profile["frameworks"])
            self.assertIn("main.py", [item["path"] for item in profile["entrypoints"]])
            self.assertIn(
                {"from": "main", "to": "pkg.service"},
                profile["python"]["edges"],
            )
            self.assertTrue(any(item["path"] == "tests" for item in profile["architecture"]))

    def test_profile_never_contains_secret_values_or_source_text(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            self._project(root)

            profile = analyze_project(root)
            rendered = format_profile(profile)
            self.assertNotIn("not-a-real-secret-value", rendered)
            self.assertNotIn("PLAYEROK_TOKEN", rendered)
            self.assertNotIn("return Service()", rendered)

            with patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
                target = save_profile(root, profile)
                saved = target.read_text(encoding="utf-8")
                self.assertNotIn("not-a-real-secret-value", saved)
                self.assertNotIn("PLAYEROK_TOKEN", saved)
                self.assertFalse(target.is_relative_to(root))
                self.assertEqual(target, profile_path(root))
                if os.name == "posix":
                    self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_task_context_is_hard_bounded_and_prioritizes_relevant_symbols(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            for index in range(80):
                (root / f"module_{index:02d}.py").write_text(
                    f"class Module{index}:\n    pass\n\ndef run_{index}():\n    return None\n",
                    encoding="utf-8",
                )
            (root / "router_service.py").write_text(
                "class RouterService:\n    pass\n\ndef cooldown_route():\n    return None\n",
                encoding="utf-8",
            )
            profile = analyze_project(root)
            rendered = format_profile(profile, max_chars=99_999, query="router cooldown")

            self.assertLessEqual(len(rendered), 12_000)
            self.assertIn("router_service.py", rendered)
            symbol_section = rendered.split("Ключевые Python-файлы и символы:", 1)[1]
            self.assertIn("router_service.py", symbol_section)
            self.assertNotIn("module_00.py", symbol_section)
            self.assertLessEqual(len(format_profile(profile, max_chars=2_000)), 2_000)

    def test_profile_context_rejects_invalid_character_budget(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "main.py").write_text("def main():\n    pass\n", encoding="utf-8")
            profile = analyze_project(root)
            for value in (0, -1, True, "1000"):
                with self.subTest(max_chars=value), self.assertRaises(ValueError):
                    format_profile(profile, max_chars=value)

    def test_skips_secret_named_files_and_symlink_directories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            outside = Path(td) / "outside"
            outside.mkdir()
            (outside / "leak.py").write_text("def hidden(): pass\n", encoding="utf-8")
            (root / "api_token.py").write_text("def secret(): pass\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=private\n", encoding="utf-8")
            try:
                (root / "linked").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                pass

            profile = analyze_project(root)
            paths = profile["file_paths"]
            self.assertNotIn("api_token.py", paths)
            self.assertNotIn(".env", paths)
            self.assertNotIn("linked/leak.py", paths)
            self.assertEqual(profile["python"]["files"], 0)

    def test_scanner_does_not_modify_target_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            self._project(root)
            before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
            analyze_project(root)
            after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
            self.assertEqual(before, after)

    def test_file_limit_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("a.py", "b.py", "c.py"):
                (root / name).write_text("x = 1\n", encoding="utf-8")
            profile = analyze_project(root, max_files=1)
            self.assertEqual(profile["inventory"]["files"], 1)
            self.assertTrue(profile["inventory"]["truncated"])


if __name__ == "__main__":
    unittest.main()
