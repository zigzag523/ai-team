"""Repro: PR #70's v2 renderer drops the pre-existing output label asserted by PR #69's test.

Run from the repository root AFTER merging PR #69 and PR #70:
    python docs/night/repro/repro_pr70_label.py
Expected on the integrated tree: "has_legacy_label: False" (defect).
On main / PR #69 alone: "has_legacy_label: True".
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ai_team.project_intelligence import analyze_project, format_profile  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "service.py").write_text("def run(): pass\n", encoding="utf-8")
        (root / "other.py").write_text("def unrelated(): pass\n", encoding="utf-8")
        (root / "third.py").write_text("def third(): pass\n", encoding="utf-8")
        profile = analyze_project(root, max_files=2)
        rendered = format_profile(profile, query="run service")
    print("has_legacy_label:", "Кандидаты по тексту задачи" in rendered)
    print("has_v2_ranking:", "РАНЖИРОВАННЫЕ ФАЙЛЫ" in rendered)
    print("truncation_warning_preserved:", "Индекс ограничен" in rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
