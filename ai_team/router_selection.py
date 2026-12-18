"""Deterministic task-aware ranking for explicitly approved free Router routes."""
from __future__ import annotations

from typing import Any

FREE_AUTO_PROVIDERS = frozenset({"gemini", "openrouter"})
COMPLEXITY = frozenset({"simple", "normal", "complex"})


def classify_task_complexity(role: str, prompt: str, system: str = "") -> str:
    """Conservative local heuristic; never sends text to a model for classification."""
    text = (prompt + "\n" + system).lower()
    length = len(text)
    complex_markers = (
        "architecture", "security audit", "refactor", "race condition",
        "root cause", "multi-step", "integration", "regression", "архитектур",
        "безопасност", "аудит", "рефактор", "интеграц", "регрес",
        "несколько модул", "зависимост", "производительност",
    )
    simple_markers = (
        "classify", "translate", "summarize", "short answer", "extract",
        "переведи", "кратко", "определи", "извлеки",
    )
    if any(marker in text for marker in complex_markers) or length >= 12_000:
        return "complex"
    if any(marker in text for marker in simple_markers) and length < 4_000:
        return "simple"
    if length < 1_200 and role in {"general", "tester"}:
        return "simple"
    return "normal"


def rank_free_routes(role: str, complexity: str,
                     routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prefer model IDs that match task needs while preserving stable configured order."""
    if complexity not in COMPLEXITY:
        raise ValueError("Unknown Router task complexity.")
    safe = [
        (index, dict(route))
        for index, route in enumerate(routes)
        if isinstance(route, dict)
        and route.get("provider") in FREE_AUTO_PROVIDERS
        and isinstance(route.get("model"), str)
        and route["model"].strip()
    ]

    def score(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
        index, route = item
        model = route["model"].lower()
        lightweight = any(token in model for token in ("flash", "lite", "mini", "small", "fast"))
        reasoning = any(token in model for token in ("pro", "reason", "thinking", "deep", "large"))

        if complexity == "simple":
            preference = 0 if lightweight else 1 if not reasoning else 2
        elif complexity == "complex":
            preference = 0 if reasoning else 1 if not lightweight else 2
        else:
            preference = 0 if not lightweight and not reasoning else 1

        # Planner/reviewer work benefits from stronger reasoning models even
        # for medium-sized tasks. This role tie-break is deliberately local
        # and only ranks already-approved Gemini/OpenRouter routes.
        role_preference = 0
        if role in {"planner", "reviewer"} and complexity == "normal":
            if reasoning:
                preference = 0
            role_preference = 0 if reasoning else 1

        return preference, role_preference, index

    return [route for _, route in sorted(safe, key=score)]
