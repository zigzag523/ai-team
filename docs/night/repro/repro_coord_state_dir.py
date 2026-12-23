"""Repro: coordinator runtime state is written inside the project tree and is not gitignored.

Run from the repository root AFTER merging PR #72:
    python docs/night/repro/repro_coord_state_dir.py

Observed on the integrated tree:
  state_dir = <repo>/.ai-team-coordinator
  git status --porcelain -> "?? .ai-team-coordinator/"
  git check-ignore .ai-team-coordinator -> exit 1 (not ignored)
This violates AGENTS.md ("state inside ${XDG_STATE_HOME}/ai-team") and dirties the
repo baseline used by the orchestrator (git_status_paths / baseline hashes).
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ai_team.team_coordinator import TeamCoordinator  # noqa: E402


def main() -> int:
    root = Path(tempfile.mkdtemp()) / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    coordinator = TeamCoordinator(root)
    # Any created plan/run/log writes a real file here; simulate the first persisted record.
    (coordinator.plans_dir / "sample-plan.json").write_text("{}\n", encoding="utf-8")
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"], text=True, capture_output=True, check=False
    ).stdout.strip()
    ignored = subprocess.run(
        ["git", "-C", str(root), "check-ignore", ".ai-team-coordinator"],
        text=True, capture_output=True, check=False,
    )
    print("state_dir:", coordinator.state_dir)
    print("inside_root:", str(coordinator.state_dir).startswith(str(root)))
    print("git_status:", left_trim(status))
    print("check_ignore_exit:", ignored.returncode)
    return 0


def left_trim(text: str) -> str:
    return "\n".join(line for line in text.splitlines()[:5])


if __name__ == "__main__":
    raise SystemExit(main())
