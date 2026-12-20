"""Прямые тесты ai_team/stats.py (сводка задач для Telegram-панели)."""
from __future__ import annotations

import unittest
from datetime import UTC, datetime

from ai_team.stats import (
    ACTIVE_STATUSES,
    PAUSED_STATUSES,
    TERMINAL_STATUSES,
    format_task_stats,
    task_statistics,
)


class TaskStatisticsTests(unittest.TestCase):
    def test_buckets_are_disjoint_and_cover_known_statuses(self):
        """Статусы-ведёрки не пересекаются: иначе двойной счёт в сводке."""
        self.assertFalse(ACTIVE_STATUSES & PAUSED_STATUSES)
        self.assertFalse(ACTIVE_STATUSES & TERMINAL_STATUSES)
        self.assertFalse(PAUSED_STATUSES & TERMINAL_STATUSES)

    def test_counts_by_status_and_buckets(self):
        items = [
            {"status": "planning"},
            {"status": "executing"},
            {"status": "quota_paused"},
            {"status": "router_paused"},
            {"status": "reviewed"},
            {"status": "plan_failed"},
            {"status": "cancelled"},
            {"status": "some_future_status"},  # неизвестный статус считается только в statuses
        ]
        stats = task_statistics(items, now=datetime(2026, 12, 20, tzinfo=UTC))
        self.assertEqual(stats["total"], 8)
        self.assertEqual(stats["active"], 2)
        self.assertEqual(stats["paused"], 2)
        self.assertEqual(stats["terminal"], 3)
        self.assertEqual(stats["statuses"]["some_future_status"], 1)
        self.assertEqual(
            sum(stats["statuses"].values()), stats["total"],
            "каждая задача должна попать ровно в один счётчик статуса",
        )

    def test_recent_24h_uses_updated_at_and_excludes_future_stamps(self):
        now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
        items = [
            {"status": "reviewed", "updated_at": "2026-12-20T01:00:00+00:00"},   # 11 ч назад — в окне
            {"status": "reviewed", "updated_at": "2026-12-18T01:00:00+00:00"},   # 2 суток — вне окна
            {"status": "reviewed", "updated_at": "2026-12-21T01:00:00+00:00"},   # будущее — вне окна
            {"status": "reviewed", "created_at": "2026-12-20T06:00:00Z"},        # fallback на created_at
            {"status": "reviewed", "updated_at": "not-a-date"},                   # битый штамп — не роняет
        ]
        stats = task_statistics(items, now=now)
        self.assertEqual(stats["recent_24h"], 2)

    def test_parse_timestamp_normalizes_to_utc(self):
        from ai_team.stats import _parse_timestamp
        naive = _parse_timestamp("2026-12-20T12:00:00")
        self.assertIsNotNone(naive)
        self.assertEqual(naive.tzinfo, UTC)
        zulu = _parse_timestamp("2026-12-20T12:00:00Z")
        self.assertEqual(naive, zulu)
        self.assertIsNone(_parse_timestamp(""))
        self.assertIsNone(_parse_timestamp(None))
        self.assertIsNone(_parse_timestamp(12345))
        self.assertIsNone(_parse_timestamp("20.12.2026"))

    def test_format_empty_and_nonempty(self):
        self.assertEqual(format_task_stats([]), "Задач пока нет.")
        text = format_task_stats([{"status": "planned"}])
        self.assertIn("Всего задач: 1", text)
        self.assertIn("• planned: 1", text)
        self.assertIn("По статусам", text)


if __name__ == "__main__":
    unittest.main()
