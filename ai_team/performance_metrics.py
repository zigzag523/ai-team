"""Private, low-cardinality timing metrics for AI Team task stages.

Only stage/mode/outcome and timestamps are recorded. Prompts, source text,
provider responses, paths, tokens and credentials are deliberately excluded.
"""
from __future__ import annotations

import statistics
import time
from datetime import datetime, timezone
from typing import Any

MAX_STAGE_METRICS = 100
STAGES = ("plan", "execute", "review")
# The orchestrator records the selected policy mode, not a model response or prompt.
MODES = ("auto", "router", "paid-router", "codex", "other")


def start_measurement() -> dict[str, Any]:
    return {
        "started_ns": time.perf_counter_ns(),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
    }


def record_measurement(
    item: dict[str, Any],
    stage: str,
    mode: str,
    measurement: dict[str, Any],
    outcome: str,
) -> dict[str, Any]:
    if stage not in STAGES or outcome not in {"success", "failed", "paused"}:
        raise ValueError("Invalid AI Team performance metric.")
    started_ns = measurement.get("started_ns")
    if type(started_ns) is not int:
        raise ValueError("Invalid measurement start.")
    finished_ns = time.perf_counter_ns()
    duration_ms = max(0, min(86_400_000, int((finished_ns - started_ns) / 1_000_000)))
    event = {
        "stage": stage,
        "mode": str(mode or "unknown")[:48],
        "started_at": str(measurement.get("started_at") or "")[:64],
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")[:64],
        "duration_ms": duration_ms,
        "outcome": outcome,
    }
    metrics = item.get("stage_metrics", [])
    if not isinstance(metrics, list):
        metrics = []
    item["stage_metrics"] = (metrics + [event])[-MAX_STAGE_METRICS:]
    return event


def _summarize_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    durations = sorted(event["duration_ms"] for event in events)
    if not durations:
        return {
            "count": 0, "success": 0, "failed": 0, "paused": 0,
            "avg_ms": 0, "median_ms": 0, "p95_ms": 0,
        }
    p95_index = max(0, min(len(durations) - 1, int((len(durations) * 0.95) + 0.999999) - 1))
    return {
        "count": len(events),
        "success": sum(event["outcome"] == "success" for event in events),
        "failed": sum(event["outcome"] == "failed" for event in events),
        "paused": sum(event["outcome"] == "paused" for event in events),
        "avg_ms": round(sum(durations) / len(durations), 1),
        "median_ms": round(statistics.median(durations), 1),
        "p95_ms": durations[p95_index],
    }


def summarize_performance(items: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {stage: [] for stage in STAGES}
    by_mode: dict[str, list[dict[str, Any]]] = {}
    for task in items:
        metrics = task.get("stage_metrics", [])
        if not isinstance(metrics, list):
            continue
        for metric in metrics:
            if not isinstance(metric, dict) or metric.get("stage") not in grouped:
                continue
            duration = metric.get("duration_ms")
            outcome = metric.get("outcome")
            if type(duration) is not int or duration < 0 or outcome not in {"success", "failed", "paused"}:
                continue
            grouped[metric["stage"]].append(metric)
            raw_mode = metric.get("mode")
            mode = raw_mode if isinstance(raw_mode, str) and raw_mode in MODES[:-1] else "other"
            by_mode.setdefault(mode, []).append(metric)

    stages = {stage: _summarize_events(events) for stage, events in grouped.items()}
    modes = {mode: _summarize_events(events) for mode, events in sorted(by_mode.items())}
    return {
        "tasks": len(items),
        "events": sum(stage["count"] for stage in stages.values()),
        "stages": stages,
        "modes": modes,
    }


def format_performance_summary(items: list[dict[str, Any]]) -> str:
    summary = summarize_performance(items)
    lines = [
        "=== Производительность AI TEAM ===",
        f"Задач в хранилище: {summary['tasks']}; измеренных этапов: {summary['events']}",
        "Время указано в миллисекундах; p95 — 95-й перцентиль.",
        "",
    ]
    labels = {"plan": "Планирование", "execute": "Выполнение", "review": "Ревью"}
    for stage in STAGES:
        data = summary["stages"][stage]
        lines.append(
            f"{labels[stage]}: n={data['count']}, avg={data['avg_ms']}, "
            f"median={data['median_ms']}, p95={data['p95_ms']}, "
            f"success={data['success']}, failed={data['failed']}, paused={data['paused']}"
        )
    if summary["modes"]:
        lines.extend(["", "По режимам задач:"])
        for mode, data in summary["modes"].items():
            lines.append(
                f"{mode}: n={data['count']}, avg={data['avg_ms']}, "
                f"p95={data['p95_ms']}, success={data['success']}, "
                f"failed={data['failed']}, paused={data['paused']}"
            )
    if not summary["events"]:
        lines.extend(["", "Метрик пока нет. Они начнут собираться для новых этапов после обновления AI TEAM."])
    lines.extend(["", "В метрики не записываются промпты, ответы моделей, исходники, ключи или токены."])
    return "\n".join(lines)
