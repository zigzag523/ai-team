"""Run the AI Team orchestrator with ``python -m ai_team``."""
from __future__ import annotations

import runpy
from pathlib import Path
import sys


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    entrypoint = project_root / ".codex" / "tools" / "ai_team_orchestrator.py"
    if not entrypoint.is_file():
        raise SystemExit(
            "Не найден .codex/tools/ai_team_orchestrator.py. "
            "Запускай команду из полной копии репозитория AI TEAM."
        )
    sys.argv[0] = str(entrypoint)
    runpy.run_path(str(entrypoint), run_name="__main__")


if __name__ == "__main__":
    main()
