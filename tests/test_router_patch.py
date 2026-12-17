import hashlib
import tempfile
import unittest
from pathlib import Path

from ai_team.router_patch import (
    RouterPatchError,
    apply_router_patch,
    target_hashes,
    validate_and_stage_patch,
)


class RouterPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        self.source = self.root / "module.py"
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.patch = (
            "diff --git a/module.py b/module.py\n"
            "--- a/module.py\n"
            "+++ b/module.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 1\n"
            "+VALUE = 2\n"
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_stages_and_validates_without_touching_project(self):
        base = target_hashes(self.root, ["module.py"])
        paths, outputs, checks = validate_and_stage_patch(
            self.root, self.patch, ["module.py"], [], base
        )
        self.assertEqual(paths, ["module.py"])
        self.assertEqual(outputs["module.py"], b"VALUE = 2\n")
        self.assertIn("AST OK: module.py", checks)
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 1\n")

    def test_apply_rechecks_and_changes_only_target(self):
        base = target_hashes(self.root, ["module.py"])
        paths, checks = apply_router_patch(
            self.root, self.patch, ["module.py"], [], base
        )
        self.assertEqual(paths, ["module.py"])
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 2\n")
        self.assertTrue(any("AST OK" in check for check in checks))

    def test_new_file_is_allowed_only_in_plan(self):
        new_patch = (
            "diff --git a/new_module.py b/new_module.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/new_module.py\n"
            "@@ -0,0 +1 @@\n"
            "+VALUE = 3\n"
        )
        base = target_hashes(self.root, ["new_module.py"])
        paths, outputs, _ = validate_and_stage_patch(
            self.root, new_patch, ["new_module.py"], [], base
        )
        self.assertEqual(paths, ["new_module.py"])
        self.assertEqual(outputs["new_module.py"], b"VALUE = 3\n")
        self.assertFalse((self.root / "new_module.py").exists())

    def test_rejects_unapproved_path(self):
        bad = self.patch.replace("module.py", "other.py")
        with self.assertRaisesRegex(RouterPatchError, "вне разрешённого"):
            validate_and_stage_patch(self.root, bad, ["module.py"], [])

    def test_rejects_path_traversal_before_git_apply(self):
        bad = self.patch.replace("module.py", "../module.py")
        with self.assertRaises(RouterPatchError):
            validate_and_stage_patch(self.root, bad, ["../module.py"], [])

    def test_rejects_protected_path(self):
        bad = self.patch.replace("module.py", "secret_store/key.txt")
        with self.assertRaisesRegex(RouterPatchError, "Защищённый путь"):
            validate_and_stage_patch(self.root, bad, ["secret_store/key.txt"], [])

    def test_rejects_router_and_codex_core_configuration(self):
        for path in ("llm_router.py", ".codex/config.toml"):
            bad = self.patch.replace("module.py", path)
            with self.assertRaises(RouterPatchError):
                validate_and_stage_patch(self.root, bad, [path], [])

    def test_rejects_deletion_and_rename(self):
        deletion = self.patch.replace("+++ b/module.py", "+++ /dev/null")
        with self.assertRaises(RouterPatchError):
            validate_and_stage_patch(self.root, deletion, ["module.py"], [])
        rename = self.patch.replace("b/module.py", "b/renamed.py")
        with self.assertRaises(RouterPatchError):
            validate_and_stage_patch(self.root, rename, ["module.py", "renamed.py"], [])

    def test_rejects_binary_patch_and_markdown_fences(self):
        binary = self.patch + "GIT binary patch\n"
        with self.assertRaises(RouterPatchError):
            validate_and_stage_patch(self.root, binary, ["module.py"], [])
        with self.assertRaisesRegex(RouterPatchError, "Markdown"):
            validate_and_stage_patch(self.root, "```diff\n" + self.patch + "```", ["module.py"], [])

    def test_rejects_control_characters(self):
        bad = self.patch.replace("VALUE = 2", "VALUE = 2\x1b[2J")
        with self.assertRaisesRegex(RouterPatchError, "Управляющие символы"):
            validate_and_stage_patch(self.root, bad, ["module.py"], [])

    def test_rejects_stale_file_hash(self):
        stale = {"module.py": "0" * 64}
        with self.assertRaisesRegex(RouterPatchError, "изменился"):
            validate_and_stage_patch(self.root, self.patch, ["module.py"], [], stale)

    def test_rejects_preexisting_dirty_paths(self):
        with self.assertRaisesRegex(RouterPatchError, "изменённый до задачи"):
            validate_and_stage_patch(self.root, self.patch, ["module.py"], ["module.py"])

    def test_rejects_secret_like_content(self):
        bad = self.patch.replace("VALUE = 2", "API_KEY = 'sk-12345678901234567890'")
        with self.assertRaisesRegex(RouterPatchError, "секрет"):
            validate_and_stage_patch(self.root, bad, ["module.py"], [])

    def test_rejects_invalid_python_syntax(self):
        bad = self.patch.replace("VALUE = 2", "def broken(:")
        with self.assertRaisesRegex(RouterPatchError, "syntax check"):
            validate_and_stage_patch(self.root, bad, ["module.py"], [])

    def test_rejects_invalid_json(self):
        target = self.root / "data.json"
        target.write_text('{"ok": true}\n', encoding="utf-8")
        bad = (
            "diff --git a/data.json b/data.json\n"
            "--- a/data.json\n+++ b/data.json\n"
            "@@ -1 +1 @@\n-{\"ok\": true}\n+{invalid}\n"
        )
        with self.assertRaisesRegex(RouterPatchError, "JSON check"):
            validate_and_stage_patch(self.root, bad, ["data.json"], [])

    def test_rejects_symlink_paths(self):
        outside = self.root.parent / "outside.py"
        outside.write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "link.py").symlink_to(outside)
        bad = self.patch.replace("module.py", "link.py")
        with self.assertRaisesRegex(RouterPatchError, "symlink"):
            validate_and_stage_patch(self.root, bad, ["link.py"], [])

    def test_rejects_symlink_and_submodule_index_modes(self):
        for mode in ("120000", "160000"):
            bad = self.patch.replace("diff --git", f"diff --git", 1).replace(
                "--- a/module.py", f"index aaaaaaa..bbbbbbb {mode}\n--- a/module.py", 1
            )
            with self.assertRaisesRegex(RouterPatchError, "symlink и Git submodule"):
                validate_and_stage_patch(self.root, bad, ["module.py"], [])

    def test_rejects_duplicate_file_sections(self):
        with self.assertRaisesRegex(RouterPatchError, "повторяется"):
            validate_and_stage_patch(self.root, self.patch + self.patch, ["module.py"], [])


if __name__ == "__main__":
    unittest.main()
