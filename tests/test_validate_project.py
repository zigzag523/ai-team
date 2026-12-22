from scripts.validate_project import select_affected_tests, validation_env


def test_changed_test_file_is_run_directly():
    selected, needs_full = select_affected_tests(
        ["tests/test_skills.py"],
        ["tests/test_skills.py", "tests/test_router.py"],
    )

    assert selected == ["tests/test_skills.py"]
    assert not needs_full


def test_source_module_selects_related_tests():
    selected, needs_full = select_affected_tests(
        ["ai_team/agent_result.py"],
        ["tests/test_agent_result.py", "tests/test_skills.py"],
    )

    assert selected == ["tests/test_agent_result.py"]
    assert not needs_full


def test_cross_cutting_aliases_include_router_regressions():
    selected, needs_full = select_affected_tests(
        ["llm_router.py"],
        [
            "tests/test_llm_router_usage.py",
            "tests/test_universal_router.py",
            "tests/test_router_reliability.py",
            "tests/test_skills.py",
        ],
    )

    assert selected == [
        "tests/test_llm_router_usage.py",
        "tests/test_router_reliability.py",
        "tests/test_universal_router.py",
    ]
    assert not needs_full


def test_unknown_production_module_falls_back_to_full_suite():
    selected, needs_full = select_affected_tests(
        ["ai_team/new_security_boundary.py"],
        ["tests/test_skills.py"],
    )

    assert selected == []
    assert needs_full


def test_docs_only_change_does_not_run_unrelated_tests():
    selected, needs_full = select_affected_tests(
        ["docs/architecture.md", "README.md"],
        ["tests/test_skills.py"],
    )

    assert selected == []
    assert not needs_full


def test_project_test_configuration_change_requires_full_suite():
    selected, needs_full = select_affected_tests(
        ["pyproject.toml"],
        ["tests/test_skills.py"],
    )

    assert selected == []
    assert needs_full


def test_validation_environment_does_not_inherit_owner_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-propagate")
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-propagate")
    monkeypatch.setenv("GITHUB_TOKEN", "must-not-propagate")
    monkeypatch.setenv("PATH", "/usr/bin")

    env = validation_env(tmp_path)

    assert env["PATH"] == "/usr/bin"
    assert env["HOME"].startswith(str(tmp_path))
    assert env["XDG_CONFIG_HOME"].startswith(str(tmp_path))
    assert env["PYTHONPATH"] == str(tmp_path)
    assert "OPENROUTER_API_KEY" not in env
    assert "GEMINI_API_KEY" not in env
    assert "GITHUB_TOKEN" not in env


def test_unknown_nested_production_module_falls_back_to_full_suite():
    selected, needs_full = select_affected_tests(
        ["modules/new_runtime_component.py"],
        ["tests/test_skills.py"],
    )

    assert selected == []
    assert needs_full


def test_parse_git_version_accepts_termux_version_output():
    from scripts.validate_project import parse_git_version

    assert parse_git_version("git version 2.52.0") == (2, 52, 0)
    assert parse_git_version("git version 2.38") == (2, 38, 0)
