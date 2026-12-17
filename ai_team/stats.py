"""Task statistics helpers for the Telegram control panel."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

TERMINAL_STATUSES = {
    "reviewed", "changes_required", "review_incomplete", "execution_failed",
    "review_failed", "plan_failed", "cancelled",
}
PAUSED_STATUSES = {"interrupted", "quota_paused", "router_paused"}
ACTIVE_STATUSES = {"created", "planning", "executing", "reviewing"}


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def task_statistics(items: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    counts: dict[str, int] = {}
    recent = 0
    for item in items:
        status = str(item.get("status", "unknown"))
        counts[status] = counts.get(status, 0) + 1
        stamp = _parse_timestamp(item.get("updated_at") or item.get("created_at"))
        if stamp and current - timedelta(hours=24) <= stamp <= current:
            recent += 1
    return {
        "total": len(items),
        "statuses": counts,
        "active": sum(counts.get(status, 0) for status in ACTIVE_STATUSES),
        "paused": sum(counts.get(status, 0) for status in PAUSED_STATUSES),
        "terminal": sum(counts.get(status, 0) for status in TERMINAL_STATUSES),
        "recent_24h": recent,
    }


def format_task_stats(items: list[dict[str, Any]]) -> str:
    stats = task_statistics(items)
    if not stats["total"]:
        return "Задач пока нет."
    lines = [
        f"Всего задач: {stats['total']}",
        f"Активные: {stats['active']}",
        f"На паузе: {stats['paused']}",
        f"Завершённые/остановленные: {stats['terminal']}",
        f"Обновлялись за 24 часа: {stats['recent_24h']}",
        "",
        "По статусам:",
    ]
    lines.extend(f"• {name}: {count}" for name, count in sorted(stats["statuses"].items()))
    return "\n".join(lines)
