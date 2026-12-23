"""Contract tests for the offline acceptance runner itself (Issue #78, item 3).

These tests build throw-away git repositories and exercise
``scripts/night/offline_acceptance.py`` as a black box: missing refs, dirty
source work trees, failing/timed-out/crashing suites, cleanup and source
immutability, path safety, and report accuracy.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[2] / "scripts" / "night" / "offline_acceptance.py"
PYTHON = sys.executable


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def make_repo(tmp_path: Path, *, test_source: str, files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "qa@example.invalid")
    _git(repo, "config", "user.name", "QA Contract")
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "health_check.py").write_text("print('health ok')\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert 1 == 1\n", encoding="utf-8"
    )
    (repo / "tests" / "test_target.py").write_text(test_source, encoding="utf-8")
    for name, content in (files or {}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def write_profile(tmp_path: Path, ref: str, suites: list[str], **extra) -> Path:
    profile = {
        "id": "contract",
        "title": "Contract profile",
        "ref": ref,
        "suites": suites,
        "compile_targets": ["tests"],
        "health": "scripts/health_check.py",
        **extra,
    }
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile), encoding="utf-8")
    return path


def run_runner(tmp_path: Path, repo: Path, ref: str, suite: str, *extra: str) -> tuple[int, dict, Path]:
    out = tmp_path / "out"
    profile = write_profile(tmp_path, ref, [suite])
    cmd = [PYTHON, str(RUNNER), "--repo", str(repo), "--profile-json", str(profile),
           "--out", str(out), "--timeout", "60", *extra]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    reports = sorted(out.rglob("*.json")) if out.exists() else []
    assert reports, result.stdout + result.stderr
    report = json.loads(reports[-1].read_text(encoding="utf-8"))
    return result.returncode, report, out


def _stage(report: dict, name: str) -> dict:
    for stage in report["stages"]:
        if stage["name"] == name:
            return stage
    raise AssertionError(f"stage {name!r} missing from {[s['name'] for s in report['stages']]}")


# ---------------------------------------------------------------------------
# Ref resolution and source immutability
# ---------------------------------------------------------------------------


def test_missing_ref_is_blocked_and_creates_no_worktree(tmp_path):
    repo, sha = make_repo(tmp_path, test_source="def test_ok(): assert True\n")
    code, report, out = run_runner(tmp_path, repo, "no-such-ref-xyz", "tests/test_ok.py")
    assert code in (2, 3)
    assert report["status"] == "BLOCKED_MISSING_REF"
    assert any("no-such-ref-xyz" in blocker for blocker in report["blockers"])
    # Nothing may be created outside the report directory for a missing ref.
    assert not (tmp_path / "offline-acceptance-work").exists()


def test_dirty_source_is_refused_and_left_untouched(tmp_path):
    repo, sha = make_repo(tmp_path, test_source="def test_ok(): assert True\n")
    (repo / "tests" / "test_ok.py").write_text("def test_ok(): assert False\n", encoding="utf-8")
    before_head = _git(repo, "rev-parse", "HEAD")
    before_status = _git(repo, "status", "--porcelain")
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_ok.py")
    assert code in (1, 2)
    assert report["status"] in {"FAIL_LOCAL", "BLOCKED_DIRTY", "BLOCKED_DIRTY_WORKTREE"}
    assert any("dirty" in blocker.lower() for blocker in report["blockers"])
    assert _git(repo, "rev-parse", "HEAD") == before_head
    assert _git(repo, "status", "--porcelain") == before_status


def test_source_head_branch_and_worktrees_are_preserved_on_success(tmp_path):
    repo, sha = make_repo(tmp_path, test_source="def test_ok(): assert True\n")
    before = {
        "head": _git(repo, "rev-parse", "HEAD"),
        "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "status": _git(repo, "status", "--porcelain"),
        "worktrees": _git(repo, "worktree", "list", "--porcelain"),
    }
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_ok.py")
    assert code == 0
    assert report["status"] == "PASS_LOCAL"
    assert report["cleanup"]["worktree_removed"] is True
    assert report["cleanup"]["work_root_removed"] is True
    assert {
        "head": _git(repo, "rev-parse", "HEAD"),
        "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
        "status": _git(repo, "status", "--porcelain"),
        "worktrees": _git(repo, "worktree", "list", "--porcelain"),
    } == before


# ---------------------------------------------------------------------------
# Suite outcomes: failure, timeout, crash
# ---------------------------------------------------------------------------


def test_pytest_failure_is_fail_local_with_artifacts_and_cleanup(tmp_path):
    repo, sha = make_repo(
        tmp_path,
        test_source="def test_ok():\n    assert True\n\n\ndef test_fail():\n    assert 1 == 2, 'intentional failure'\n",
    )
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_target.py")
    assert code == 1
    assert report["status"] == "FAIL_LOCAL"
    stage = _stage(report, "pytest:suites:tests/test_target.py")
    assert stage["returncode"] != 0
    assert "1 failed" in stage["detail"]
    log = out / stage["log"]
    assert log.exists() and "test_fail" in log.read_text(encoding="utf-8")
    assert report["cleanup"]["worktree_removed"] is True
    assert _git(repo, "status", "--porcelain") == ""


def test_timeout_is_fail_local_and_kills_the_run(tmp_path):
    repo, sha = make_repo(
        tmp_path,
        test_source="import time\n\n\ndef test_slow():\n    time.sleep(60)\n",
    )
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_target.py", "--timeout", "2")
    assert code == 1
    assert report["status"] == "FAIL_LOCAL"
    stage = _stage(report, "pytest:suites:tests/test_target.py")
    assert stage["timed_out"] is True
    # The runner must not wait out the full 60s sleep.
    assert report["duration_s"] < 30
    assert report["cleanup"]["worktree_removed"] is True


def test_process_crash_is_fail_local_with_crashed_flag(tmp_path):
    repo, sha = make_repo(
        tmp_path,
        test_source="import os\n\n\ndef test_crash():\n    os._exit(7)\n",
    )
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_target.py")
    assert code == 1
    assert report["status"] == "FAIL_LOCAL"
    stage = _stage(report, "pytest:suites:tests/test_target.py")
    assert stage["crashed"] is True
    assert stage["returncode"] == 7
    assert report["cleanup"]["worktree_removed"] is True


# ---------------------------------------------------------------------------
# Report accuracy and cleanup options
# ---------------------------------------------------------------------------


def test_report_counts_match_pytest_and_status_is_earned(tmp_path):
    repo, sha = make_repo(
        tmp_path,
        test_source="def test_ok():\n    assert True\n\n\ndef test_fail():\n    assert False\n",
        files={"tests/test_target.py": "def test_ok():\n    assert True\n\n\ndef test_fail():\n    assert False\n"},
    )
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_target.py")
    assert code == 1
    assert report["status"] == "FAIL_LOCAL"
    assert report["exit_code"] == 1
    assert report["profile"]["ref"] == sha
    assert len(report["profile"]["ref"]) == 40
    stage = _stage(report, "pytest:suites:tests/test_target.py")
    assert "1 passed" in stage["detail"] and "1 failed" in stage["detail"]
    assert "test_fail" in stage["tail"]
    assert report["duration_s"] > 0
    # Every required stage must have a terminal status; nothing may be silently PASS.
    assert all(s["status"] in {"PASS_LOCAL", "FAIL_LOCAL", "NOT_RUN"} for s in report["stages"])
    assert report["summary"]["failed"] >= 1


def test_keep_worktree_keeps_only_its_own_worktree_and_leaves_source_clean(tmp_path):
    repo, sha = make_repo(tmp_path, test_source="def test_ok(): assert True\n")
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_ok.py", "--keep-worktree")
    assert code == 0
    assert report["status"] == "PASS_LOCAL"
    assert report["cleanup"]["worktree_kept"] is True
    assert report["cleanup"]["worktree_removed"] is False
    # The kept worktree lives under the runner's own work root and must be a
    # real worktree of the audited repo (and outside the source work tree).
    work_root = Path(report["cleanup"]["work_root"])
    assert work_root.exists()
    kept = work_root / "source"
    assert kept.exists()
    top = subprocess.run(["git", "-C", str(kept), "rev-parse", "--show-toplevel"],
                        capture_output=True, text=True).stdout.strip()
    assert Path(top).resolve() == kept.resolve()
    assert repo.resolve() not in kept.resolve().parents
    # The source itself must still be clean and at the same commit.
    assert _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "HEAD") == sha
    # Clean up the kept worktree so the test does not leak directories.
    _git(repo, "worktree", "remove", "--force", kept)


def test_offline_canary_runs_and_proves_egress_is_blocked(tmp_path):
    repo, sha = make_repo(tmp_path, test_source="def test_ok(): assert True\n")
    code, report, out = run_runner(tmp_path, repo, sha, "tests/test_ok.py")
    assert code == 0
    canary = _stage(report, "offline-canary")
    assert canary["status"] == "PASS_LOCAL"
    payload = json.loads(canary["tail"].strip().splitlines()[-1])
    assert payload["external_blocked"] is True
    assert payload["loopback_ok"] is True
    assert (out / canary["log"]).exists()


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------


def test_non_git_repo_is_rejected_without_writes(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "file.txt").write_text("x", encoding="utf-8")
    out = tmp_path / "out"
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"id": "p", "ref": "HEAD", "suites": ["file.txt"],
                                  "compile_targets": [], "health": ""}), encoding="utf-8")
    result = subprocess.run(
        [PYTHON, str(RUNNER), "--repo", str(plain), "--profile-json", str(profile),
         "--out", str(out), "--timeout", "30"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode in (2, 3)
    # The plain directory must remain untouched, and no source tree may be created.
    assert (plain / "file.txt").read_text(encoding="utf-8") == "x"
    if list(out.rglob("*.json")):
        report = json.loads(sorted(out.rglob("*.json"))[-1].read_text(encoding="utf-8"))
        assert report["status"] in {"NOT_RUN", "BLOCKED_MISSING_REF", "BLOCKED_INVALID_REF"}


def test_path_traversal_ref_is_not_honoured(tmp_path):
    repo, sha = make_repo(tmp_path, test_source="def test_ok(): assert True\n")
    code, report, out = run_runner(tmp_path, repo, "../../etc/passwd", "tests/test_ok.py")
    assert code in (2, 3)
    assert report["status"] in {"BLOCKED_INVALID_REF", "BLOCKED_MISSING_REF", "NOT_RUN"}