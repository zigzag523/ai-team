"""Repro: Progress Dashboard (#71) false stage/percent signals for two real TaskStore states.

Run from the repository root AFTER merging PR #71:
    python docs/night/repro/repro_dashboard_states.py

Observed on the integrated tree (Python 3.11.18):
  * manual-pipeline task with status=reviewed: outcome=completed, is_final=True,
    percent=86, note="Этапы завершены: 6/7", done stage pending.
  * auto-pipeline task with status=planned (execution not started):
    percent=100, note="Все этапы завершены", current stage "Получение задания".
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ai_team.progress_dashboard import collect_task_progress, render_task_card  # noqa: E402
from ai_team.task_store import TaskStore  # noqa: E402


def main() -> int:
    td = tempfile.mkdtemp()
    os.environ["XDG_STATE_HOME"] = str(Path(td) / "state")
    root = Path(td) / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    store = TaskStore(root)

    manual = store.create("Ручная задача", "Сделать", [], isolate=True)
    manual["status"] = "reviewed"
    manual["review_report"] = "VERDICT: APPROVE\nok"
    manual["active_stage"] = ""
    manual["auto_pipeline"] = False
    store.save(manual)

    auto = store.create("Авто задача", "Сделать", [], isolate=True, auto_pipeline=True)
    auto["plan"] = "ПЛАН\n## Разрешённые к изменению файлы\n- a.txt"
    auto["status"] = "planned"
    auto["auto_pipeline"] = True
    store.save(auto)

    now = time.time()
    for item in (store.load(manual["id"]), store.load(auto["id"])):
        progress = collect_task_progress(item, [], now=now)
        print(
            f"{item['title']}: status={item['status']} outcome={progress.outcome} "
            f"is_final={progress.is_final} percent={progress.percent} note={progress.progress_note!r}"
        )
        print("   stages:", [(s.key, s.status) for s in progress.stages])
        card = render_task_card(progress, now=now)
        for line in card.splitlines():
            if any(marker in line for marker in ("Текущий этап:", "Прогресс:", "Все этапы", "Этапы:")):
                print("   card:", line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
