"""Repro: CoordinationAdapter (#72) fails open on a done broad-scope task.

Run from the repository root AFTER merging PR #72:
    python docs/night/repro/repro_adapter_scope.py

Observed on the integrated tree:
  fixture A (active broad "ai_team/**", done narrow "ai_team/foo.py"):
      check_write("ai_team/foo.py") -> allowed=False, task=ACTIVE-2  (picks the broader/shorter scope)
  fixture B (done broad "ai_team/**", active narrow "ai_team/foo.py"):
      check_write("ai_team/foo.py") -> allowed=True, basis="task done; scope archived", task=OLD-1
Root cause: task_for_path uses min(len(pattern)) which prefers the SHORTEST (broadest)
pattern instead of the narrowest, and check_write returns "allowed" for a done task
before checking other tasks that also cover the path.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ai_team.coordination_adapter import CoordinationAdapter  # noqa: E402


def check(tasks: list[dict], path: str) -> str:
    root = Path(tempfile.mkdtemp())
    (root / "coordination").mkdir()
    (root / "coordination" / "state.json").write_text(
        json.dumps({"schema_version": 1, "tasks": tasks, "ownership": []}), encoding="utf-8"
    )
    report = CoordinationAdapter(root=root, actor="GPT-2").check_write(path)
    return f"allowed={report.allowed} basis={report.basis!r} task={report.task_id} owner={report.owner}"


def main() -> int:
    a = [
        {"id": "OLD-1", "assignee": "GPT-1", "status": "done", "allowed_scope": ["ai_team/foo.py"], "forbidden_scope": []},
        {"id": "ACTIVE-2", "assignee": "GPT-3", "status": "in_progress", "allowed_scope": ["ai_team/**"], "forbidden_scope": []},
    ]
    b = [
        {"id": "OLD-1", "assignee": "GPT-1", "status": "done", "allowed_scope": ["ai_team/**"], "forbidden_scope": []},
        {"id": "ACTIVE-2", "assignee": "GPT-3", "status": "in_progress", "allowed_scope": ["ai_team/foo.py"], "forbidden_scope": []},
    ]
    print("fixture A:", check(a, "ai_team/foo.py"))
    print("fixture B:", check(b, "ai_team/foo.py"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
