"""Consistent output-token caps for every Router caller."""
from __future__ import annotations

FREE_OUTPUT_CAPS = {
    "general": 1200,
    "planner": 4000,
    "coder": 3200,
    "reviewer": 900,
    "tester": 1200,
}
MAX_TIMEOUT_SECONDS = 60


def cap_output_tokens(role: str, requested: int, *, configured: int | None = None) -> int:
    """Return a single bounded output-token value; fail closed on bad roles."""
    caps = FREE_OUTPUT_CAPS
    if role not in caps:
        raise ValueError(f"Недопустимая роль Router: {role}")
    cap = caps[role]
    if configured is not None:
        try:
            cap = min(cap, max(1, int(configured)))
        except (TypeError, ValueError):
            raise ValueError("Некорректный лимит max_output_tokens в Router config.") from None
    try:
        value = int(requested)
    except (TypeError, ValueError):
        raise ValueError("Некорректный запрошенный лимит output tokens.") from None
    return min(max(1, value), cap)


def cap_timeout_seconds(requested: int, configured: int | None = None, *,
                        role: str | None = None) -> int:
    cap = 180 if role == "planner" else MAX_TIMEOUT_SECONDS
    if configured is not None:
        try:
            cap = min(cap, max(1, int(configured)))
        except (TypeError, ValueError):
            raise ValueError("Некорректный timeout_seconds в Router config.") from None
    try:
        value = int(requested)
    except (TypeError, ValueError):
        raise ValueError("Некорректный timeout Router.") from None
    return min(max(1, value), cap)
