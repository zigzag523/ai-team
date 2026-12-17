from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[1]


def make_repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "ai-team"
    shutil.copytree(
        SOURCE_ROOT,
        repo,
        ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "*.pyc"),
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "AI Team Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "ai-team-test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/zigzag523/ai-team.git"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "test fixture"], cwd=repo, check=True, capture_output=True)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gh = fake_bin / "gh"
    gh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    gh.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    return repo, env


def run_sync(repo: Path, env: dict[str, str], *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / "scripts" / "ai-sync"), *args],
        cwd=repo,
        env=env,
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
    )


def test_ai_sync_refuses_whole_repository_and_parent_paths(tmp_path: Path) -> None:
    repo, env = make_repo(tmp_path)

    whole = run_sync(repo, env, ".")
    parent = run_sync(repo, env, "../outside.txt")

    assert whole.returncode != 0
    assert "запрещено добавлять весь репозиторий" in whole.stderr
    assert parent.returncode != 0
    assert "выходит за пределы AI TEAM" in parent.stderr
    check = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo)
    assert check.returncode == 0


def test_ai_sync_requires_confirmation_and_unstages_on_decline(tmp_path: Path) -> None:
    repo, env = make_repo(tmp_path)
    (repo / "notes.txt").write_text("draft\n", encoding="utf-8")

    result = run_sync(repo, env, "notes.txt", stdin="no\n")

    assert result.returncode == 0
    assert "Отменено" in result.stdout
    staged = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=repo, check=True,
        capture_output=True, text=True,
    ).stdout
    assert staged == ""
    assert (repo / "notes.txt").is_file()
