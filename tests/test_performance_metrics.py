from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ai_team.performance_metrics import (
    format_performance_summary,
    record_measurement,
    start_measurement,
    summarize_performance,
)
from ai_team.task_store import TaskCorruptError, TaskStore


class PerformanceMetricsTests(unittest.TestCase):
    def test_stage_measurement_records_only_safe_low_cardinality_fields(self):
        item = {"stage_metrics": []}
        measurement = start_measurement()
        event = record_measurement(item, "plan", "router", measurement, "success")
        self.assertEqual(event["stage"], "plan")
        self.assertEqual(event["mode"], "router")
        self.assertEqual(event["outcome"], "success")
        self.assertGreaterEqual(event["duration_ms"], 0)
        self.assertEqual(
            set(event),
            {"stage", "mode", "started_at", "finished_at", "duration_ms", "outcome"},
        )

    def test_summary_calculates_avg_median_p95_and_outcomes(self):
        items = [
            {"stage_metrics": [
                {"stage": "plan", "duration_ms": 100, "outcome": "success"},
                {"stage": "plan", "duration_ms": 300, "outcome": "failed"},
                {"stage": "execute", "duration_ms": 500, "outcome": "paused"},
            ]},
        ]
        summary = summarize_performance(items)
        self.assertEqual(summary["events"], 3)
        self.assertEqual(summary["stages"]["plan"]["avg_ms"], 200)
        self.assertEqual(summary["stages"]["plan"]["median_ms"], 200)
        self.assertEqual(summary["stages"]["plan"]["p95_ms"], 300)
        self.assertEqual(summary["stages"]["plan"]["failed"], 1)
        self.assertEqual(summary["stages"]["execute"]["paused"], 1)
        self.assertIn("Планирование", format_performance_summary(items))

    def test_summary_groups_latency_and_outcomes_by_task_mode(self):
        items = [{
            "stage_metrics": [
                {"stage": "plan", "mode": "router", "duration_ms": 100, "outcome": "success"},
                {"stage": "review", "mode": "router", "duration_ms": 300, "outcome": "failed"},
                {"stage": "plan", "mode": "codex", "duration_ms": 500, "outcome": "paused"},
                {"stage": "execute", "mode": "unexpected-free-text", "duration_ms": 50, "outcome": "success"},
            ],
        }]
        summary = summarize_performance(items)
        self.assertEqual(summary["modes"]["router"]["count"], 2)
        self.assertEqual(summary["modes"]["router"]["avg_ms"], 200)
        self.assertEqual(summary["modes"]["router"]["p95_ms"], 300)
        self.assertEqual(summary["modes"]["router"]["failed"], 1)
        self.assertEqual(summary["modes"]["codex"]["paused"], 1)
        self.assertEqual(summary["modes"]["other"]["count"], 1)
        rendered = format_performance_summary(items)
        self.assertIn("По режимам задач", rendered)
        self.assertIn("router: n=2", rendered)
        self.assertNotIn("unexpected-free-text", rendered)

    def test_task_store_roundtrip_sanitizes_stage_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            store = TaskStore(root)
            item = store.create("metrics", "Check metric persistence", [])
            item["stage_metrics"] = [{
                "stage": "plan",
                "mode": "router",
                "started_at": "2026-12-18T00:00:00+00:00",
                "finished_at": "2026-12-18T00:00:01+00:00",
                "duration_ms": 1000,
                "outcome": "success",
                "unexpected_sensitive_field": "must-not-persist",
            }]
            store.save(item)
            saved = store.load(item["id"])
            self.assertNotIn("unexpected_sensitive_field", saved["stage_metrics"][0])
            self.assertEqual(saved["stage_metrics"][0]["duration_ms"], 1000)

    def test_task_store_rejects_invalid_stage_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            store = TaskStore(root)
            item = store.create("metrics", "Reject invalid metric", [])
            item["stage_metrics"] = [{
                "stage": ["not", "hashable"],
                "mode": "router",
                "started_at": "start",
                "finished_at": "finish",
                "duration_ms": 1,
                "outcome": "success",
            }]
            with self.assertRaises(TaskCorruptError):
                store.save(item)

    def test_old_task_without_stage_metrics_remains_readable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            store = TaskStore(root)
            item = store.create("legacy", "Compatibility check", [])
            path = store.task_path(item["id"])
            import json
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.pop("stage_metrics", None)
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(store.load(item["id"])["stage_metrics"], [])


if __name__ == "__main__":
    unittest.main()
