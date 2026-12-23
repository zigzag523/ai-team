import importlib.util
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "scripts/termux/health.py"
spec = importlib.util.spec_from_file_location("termux_health", MODULE)
health = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(health)

Usage = namedtuple("Usage", "total used free")


class TermuxHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "ai-team"
        for relative in (
            "ai_team/__init__.py",
            ".codex/tools/ai_team_orchestrator.py",
            "scripts/ai-team-service",
            "scripts/termux/setup.sh",
            "scripts/termux/validate.sh",
        ):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_healthy_check(self):
        with patch.object(health.shutil, "disk_usage", return_value=Usage(1000, 100, 900)):
            report = health.collect(self.root, disk_limit=90)
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual([], report["missing"])
        self.assertAlmostEqual(10.0, report["disk"]["used_percent"])

    def test_disk_limit_is_reported(self):
        with patch.object(health.shutil, "disk_usage", return_value=Usage(1000, 950, 50)):
            report = health.collect(self.root, disk_limit=90)
        self.assertFalse(report["ok"])
        self.assertTrue(any("disk" in error for error in report["errors"]))
        self.assertAlmostEqual(95.0, report["disk"]["used_percent"])

    def test_missing_required_file_is_reported(self):
        (self.root / "scripts/termux/validate.sh").unlink()
        with patch.object(health.shutil, "disk_usage", return_value=Usage(1000, 100, 900)):
            report = health.collect(self.root, disk_limit=90)
        self.assertFalse(report["ok"])
        self.assertIn("scripts/termux/validate.sh", report["missing"][0])


if __name__ == "__main__":
    unittest.main()