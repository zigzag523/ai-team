"""One fail-closed route decision for ask, diagnose, execution and watch."""
from __future__ import annotations

from typing import Any

from ai_team.router_errors import RouterConfigError
from ai_team.router_policy import (
    PAID_PROVIDERS, approved_paid_route, approved_routes, load_policy,
    restrict_router_config,
)

LOCAL_PURPOSES = frozenset({"diagnose", "watch"})
MODEL_PURPOSES = frozenset({"ask", "execution", "planner", "reviewer"})
PURPOSES = LOCAL_PURPOSES | MODEL_PURPOSES | frozenset({"paid"})


def free_route_decision(role: str, purpose: str, *, config: dict[str, Any] | None,
                        policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return only exact owner-approved free pairs from the installed Router config."""
    if purpose not in PURPOSES:
        raise RouterConfigError(f"Неизвестное назначение Router: {purpose}")
    if purpose in LOCAL_PURPOSES:
        # diagnose/watch are local checks; they must never initiate a paid call.
        return {"role": role, "purpose": purpose, "mode": "local", "routes": [], "paid": False}
    if purpose == "paid":
        raise RouterConfigError("paid требует явного режима paid-router, а не бесплатного решения.")
    from llm_router import load_config  # type: ignore

    cfg = config if config is not None else load_config()
    source = policy if policy is not None else load_policy()
    if source.get("router_paid_routes"):
        # Presence of a paid policy is fine; only exact free pairs are accepted here.
        pass
    allowed = approved_routes(role) if policy is None else _approved_from_policy(role, source)
    if any(route.get("provider") in PAID_PROVIDERS for route in allowed):
        raise RouterConfigError("Платный провайдер запрещён в бесплатном решении.")
    safe_config = restrict_router_config(cfg, role, allowed)
    routes = safe_config["roles"][role]
    return {
        "role": role,
        "purpose": purpose,
        "mode": "free",
        "routes": [dict(route) for route in routes],
        "paid": False,
        "config": safe_config,
    }


def paid_route_decision(role: str, *, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return exactly one explicit Tooken Club route for planner/reviewer only."""
    if role not in {"planner", "reviewer"}:
        raise RouterConfigError("Платный Router разрешён только для planner/reviewer.")
    route = (
        dict(policy["router_paid_routes"][role][0])
        if policy is not None and policy.get("router_paid_routes", {}).get(role)
        else approved_paid_route(role)
    )
    if route.get("provider") != "tookenclub" or len(route) != 2:
        raise RouterConfigError("Недопустимый платный маршрут.")
    return {
        "role": role,
        "purpose": "paid",
        "mode": "paid",
        "routes": [route],
        "paid": True,
    }


def _approved_from_policy(role: str, policy: dict[str, Any]) -> list[dict[str, str]]:
    entries = policy.get("router_free_routes", {}).get(role, [])
    if not entries:
        raise RouterConfigError(
            f"Для роли {role} нет явно подтверждённых бесплатных маршрутов."
        )
    return [dict(entry) for entry in entries]
