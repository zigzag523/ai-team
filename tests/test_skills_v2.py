from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ai_team.skills_v2 import SkillError, SkillRegistryV2


class SkillsV2Tests(unittest.TestCase):
    def setUp(self):
        self.registry = SkillRegistryV2()
        self.registry.discover()

    def test_frontmatter_skills_index_evals_and_conflicts(self):
        self.assertIn("security-review", self.registry.skills)
        skill = self.registry.skills["security-review"]
        self.assertEqual(("reviewer", "planner"), skill.roles)
        self.assertTrue(skill.evals)
        self.assertEqual([], self.registry.conflicts())
        results = self.registry.run_evals(skill)
        self.assertTrue(all(case["ok"] for case in results))
        self.assertEqual(2, len(results))

    def test_selection_is_role_bounded_and_deterministic(self):
        first = self.registry.select("review an authorization diff for secrets", "reviewer", limit=2, max_chars=8000)
        second = self.registry.select("review an authorization diff for secrets", "reviewer", limit=2, max_chars=8000)
        self.assertEqual([skill.id for skill in first], [skill.id for skill in second])
        self.assertLessEqual(len(first), 2)
        self.assertIn("security-review", [skill.id for skill in first])
        self.assertIn("code-review", [skill.id for skill in first])

    def test_legacy_metadata_still_works(self):
        selected = self.registry.select("debug a failing test", "coder", limit=1, max_chars=4000)
        self.assertEqual(["debugging"], [skill.id for skill in selected])

    def test_oversized_skill_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "large-skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nid: large-skill\nname: Large\ndescription: Too large\nversion: 1.0.0\n"
                "roles: [coder]\ntriggers: [large]\n---\n" + "x" * 300_000,
                encoding="utf-8",
            )
            with self.assertRaises(SkillError):
                SkillRegistryV2([root]).discover()

    def test_executable_or_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad-skill"
            bad.mkdir()
            (bad / "SKILL.md").write_text(
                "---\nid: bad-skill\nname: Bad\ndescription: Bad\nversion: 1.0.0\n"
                "roles: [coder]\ntriggers: [bad]\n---\nBody\n",
                encoding="utf-8",
            )
            (bad / "run.py").write_text("print('no')\n", encoding="utf-8")
            with self.assertRaises(SkillError):
                SkillRegistryV2([root]).discover()


if __name__ == "__main__":
    unittest.main()

def _write_skill(root: Path, name: str, *, body: str = "Body\n", extra_meta: str = "") -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nid: {name}\nname: {name}\ndescription: test skill\nversion: 1.0.0\n"
        f'roles: ["coder"]\ntriggers: ["{name}"]\n{extra_meta}---\n{body}',
        encoding="utf-8",
    )
    return directory


def test_duplicate_skill_id_across_roots_is_rejected(tmp_path: Path):
    import pytest

    first = tmp_path / "a"
    second = tmp_path / "b"
    _write_skill(first, "dup-skill")
    _write_skill(second, "dup-skill")
    with pytest.raises(SkillError, match="Duplicate skill id"):
        SkillRegistryV2([first, second]).discover()


def test_selected_render_never_exceeds_max_chars_and_is_truncated(tmp_path: Path):
    root = tmp_path / "skills"
    _write_skill(root, "long-skill", body="A" * 5000 + "\n")
    registry = SkillRegistryV2([root])
    selected = registry.select("long-skill task", "coder", limit=1, max_chars=512)
    assert selected
    rendered = registry.render(selected)
    assert len(rendered) <= 512
    assert "обрезано" in selected[0].body


def test_oversized_or_invalid_evals_are_rejected(tmp_path: Path):
    import json
    import pytest

    root = tmp_path / "skills"
    directory = _write_skill(root, "eval-skill")
    (directory / "evals.json").write_text(
        json.dumps([{"input": "x", "expect_all": ["y"] * 100}]),
        encoding="utf-8",
    )
    with pytest.raises(SkillError, match="expect_all"):
        SkillRegistryV2([root]).discover()


def test_non_regular_file_in_skill_is_rejected(tmp_path: Path):
    import os
    import pytest

    root = tmp_path / "skills"
    directory = _write_skill(root, "fifo-skill")
    os.mkfifo(directory / "pipe.txt")
    with pytest.raises(SkillError, match="non-regular"):
        SkillRegistryV2([root]).discover()
