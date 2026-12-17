import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import importlib.util

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_router_patch_test", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)


class RouterPatchFlowTests(unittest.TestCase):
    def _repo(self, base: Path):
        root = base / "repo"
        root.mkdir()
        (root / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "module.py"], check=True)
        subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=AI Team Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline"],
            check=True,
        )
        return root

    def _planned_task(self, root: Path):
        store = team.TaskStore(root)
        item = store.create("Change constant", "Change VALUE to 2 in the approved module.", team.git_status_paths(root))
        item["status"] = "planned"
        item["plan"] = (
            "1. Понимание задачи\n2. Найденная архитектура\n"
            "3. Разрешённые к изменению файлы\n- `module.py`\n"
            "4. Этапы реализации\n5. Тесты\n"
        )
        store.save(item)
        return store, item

    def test_router_patch_draft_then_explicit_apply(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(Path(td))
            store, item = self._planned_task(root)
            patch_text = (
                "diff --git a/module.py b/module.py\n--- a/module.py\n+++ b/module.py\n"
                "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
            )
            args = SimpleNamespace(root=str(root), id=item["id"])
            with patch.object(team, "_router_generate", return_value=(patch_text, "fake-free/coder")) as router_call:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(team.draft_router_patch(args), 0)
                router_call.assert_called_once()
                self.assertEqual(router_call.call_args.args[1], "coder")
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "patch_ready")
            self.assertEqual((root / "module.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(team.apply_saved_router_patch(args), 0)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "executed")
            self.assertEqual((root / "module.py").read_text(encoding="utf-8"), "VALUE = 2\n")
            staged = subprocess.run(["git", "-C", str(root), "diff", "--cached", "--quiet"], check=False)
            self.assertEqual(staged.returncode, 0, "Router patch must not modify the Git index")

    def test_missing_coder_allowlist_does_not_fallback_to_codex(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_home = home / "config"
            policy_dir = config_home / "ai-team"
            policy_dir.mkdir(parents=True)
            (policy_dir / "ai-team-policy.json").write_text(
                '{"schema_version":1,"router_free_routes":{}}', encoding="utf-8"
            )
            state_home = home / "state"
            root = self._repo(home)
            with patch.dict(os.environ, {"XDG_STATE_HOME": str(state_home), "XDG_CONFIG_HOME": str(config_home)}):
                store, item = self._planned_task(root)
                args = SimpleNamespace(root=str(root), id=item["id"])
                with patch.object(team, "run_codex", side_effect=AssertionError("Codex fallback must not run")):
                    with self.assertRaises(team.RouterPausedError):
                        team.draft_router_patch(args)
                saved = store.load(item["id"])
                self.assertEqual(saved["status"], "planned")
                self.assertIn("coder", saved["error"])
                self.assertFalse(saved.get("router_patch"))
                self.assertEqual((root / "module.py").read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_patch_is_rejected_if_source_changes_after_router_draft(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}):
            root = self._repo(Path(td))
            store, item = self._planned_task(root)
            patch_text = (
                "diff --git a/module.py b/module.py\n--- a/module.py\n+++ b/module.py\n"
                "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
            )
            args = SimpleNamespace(root=str(root), id=item["id"])
            with patch.object(team, "_router_generate", return_value=(patch_text, "fake-free/coder")):
                with contextlib.redirect_stdout(io.StringIO()):
                    team.draft_router_patch(args)
            (root / "module.py").write_text("VALUE = 9\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "изменились"):
                team.apply_saved_router_patch(args)
            self.assertEqual((root / "module.py").read_text(encoding="utf-8"), "VALUE = 9\n")


if __name__ == "__main__":
    unittest.main()
