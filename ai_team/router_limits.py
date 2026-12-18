"""Consistent output-token caps for every Router caller."""
from __future__ import annotations

FREE_OUTPUT_CAPS = {
    "general": 1200,
    "planner": 1200,
    "coder": 3200,
    "reviewer": 900,
    "tester": 1200,
}
PAID_OUTPUT_CAPS = {"planner": 768, "reviewer": 512}
MAX_TIMEOUT_SECONDS = 60


def cap_output_tokens(role: str, requested: int, *, paid: bool = False,
                      configured: int | None = None) -> int:
    """Return a single bounded output-token value; fail closed on bad roles."""
    caps = PAID_OUTPUT_CAPS if paid else FREE_OUTPUT_CAPS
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


def cap_timeout_seconds(requested: int, configured: int | None = None) -> int:
    cap = MAX_TIMEOUT_SECONDS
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
