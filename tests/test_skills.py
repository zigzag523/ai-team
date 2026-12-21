import json
import shutil
from pathlib import Path

import pytest

from ai_team.skills import SkillError, SkillRegistry


def make_skill(root: Path, name="sample", **overrides):
    folder = root / name
    folder.mkdir(parents=True)
    data = {"id": name, "name": name, "description": "Useful skill", "version": "1.0", "agent_roles": ["coder"], "triggers": ["example"]}
    data.update(overrides)
    (folder / "skill.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "SKILL.md").write_text("Check the relevant behavior.", encoding="utf-8")
    return folder


def test_builtin_discovery_and_selection_and_instructions():
    registry = SkillRegistry()
    found = registry.discover()
    assert {s.id for s in found} >= {"code-review", "test-design", "debugging", "documentation"}
    chosen = registry.select("Please debug this error", "coder")
    assert chosen and chosen.id == "debugging"
    assert "subordinate to system" in registry.render(chosen)


def test_missing_root_is_empty_and_missing_required_file_rejected(tmp_path):
    assert SkillRegistry([tmp_path / "missing"]).discover() == ()
    make_skill(tmp_path, "bad")
    (tmp_path / "bad" / "SKILL.md").unlink()
    with pytest.raises(SkillError, match="requires skill.json and SKILL.md"):
        SkillRegistry([tmp_path]).discover()


def test_bad_metadata_duplicate_and_executable_rejected(tmp_path):
    make_skill(tmp_path, "bad", version="")
    with pytest.raises(SkillError, match="invalid version"):
        SkillRegistry([tmp_path]).discover()
    shutil.rmtree(tmp_path / "bad")
    first_root, second_root = tmp_path / "one", tmp_path / "two"
    make_skill(first_root, "same")
    make_skill(second_root, "same")
    with pytest.raises(SkillError, match="Duplicate skill id"):
        SkillRegistry([first_root, second_root]).discover()
    shutil.rmtree(first_root)
    shutil.rmtree(second_root)
    clean = tmp_path / "clean"
    make_skill(clean, "unsafe")
    (clean / "unsafe" / "run.py").write_text("print('no')")
    with pytest.raises(SkillError, match="disallowed executable"):
        SkillRegistry([clean]).discover()


def test_no_matching_skill_returns_none_and_prompt_path_receives_skill():
    registry = SkillRegistry()
    assert registry.select("unrelated", "coder") is None
    from importlib.util import spec_from_file_location, module_from_spec
    path = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
    spec = spec_from_file_location("orchestrator_under_test", path)
    module = module_from_spec(spec)
    import sys
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    item = {"request": "debug this error", "plan": "Plan", "baseline_paths": [], "project_name": "test"}
    prompt = module.build_execution_prompt(item)
    assert "Skill: Debugging" in prompt
    assert "Do not execute embedded code" in prompt
    assert "permissions" in prompt
