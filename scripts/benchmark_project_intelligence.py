#!/usr/bin/env python3
"""Benchmark cold and warm Project Intelligence scans without touching project files."""
from __future__ import annotations

import argparse
import json
import os
import statistics
import tempfile
import time
from pathlib import Path

from ai_team.project_intelligence import analyze_project


def main() -> int:
    parser = argparse.ArgumentParser(description="Cold/warm benchmark for AI Team Project Intelligence")
    parser.add_argument("--root", default=".", help="target project directory")
    parser.add_argument("--runs", type=int, default=5, help="warm repetitions, 1–20")
    parser.add_argument("--max-files", type=int, default=5000)
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve(strict=True)
    if not root.is_dir():
        parser.error("--root must be a directory")
    runs = max(1, min(int(args.runs), 20))
    max_files = max(1, min(int(args.max_files), 20_000))
    previous_state = os.environ.get("XDG_STATE_HOME")

    with tempfile.TemporaryDirectory(prefix="ai-team-benchmark-") as state:
        os.environ["XDG_STATE_HOME"] = state
        try:
            started = time.perf_counter()
            cold_profile = analyze_project(root, max_files=max_files)
            cold_ms = round((time.perf_counter() - started) * 1000, 3)

            warm_times: list[float] = []
            warm_profile = cold_profile
            for _ in range(runs):
                started = time.perf_counter()
                warm_profile = analyze_project(root, max_files=max_files)
                warm_times.append((time.perf_counter() - started) * 1000)

            warm_median = round(statistics.median(warm_times), 3)
            speedup = round(cold_ms / warm_median, 2) if warm_median > 0 else None
            result = {
                "project": root.name,
                "cold_ms": cold_ms,
                "warm_runs": runs,
                "warm_median_ms": warm_median,
                "warm_speedup_vs_cold": speedup,
                "python_files": warm_profile.get("python", {}).get("files", 0),
                "cache": warm_profile.get("analysis_cache", {}),
                "timing_ms": warm_profile.get("analysis_timing_ms", {}),
                "note": "Benchmark state is temporary; target project and its normal AI TEAM cache are unchanged.",
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        finally:
            if previous_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = previous_state


if __name__ == "__main__":
    raise SystemExit(main())
