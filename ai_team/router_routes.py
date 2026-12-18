"""One fail-closed route decision for model calls and local diagnostics."""
from __future__ import annotations
from typing import Any
from ai_team.router_errors import RouterConfigError
from ai_team.router_policy import approved_routes, load_policy, restrict_router_config

LOCAL_PURPOSES = frozenset({"diagnose", "watch"})
MODEL_PURPOSES = frozenset({"ask", "execution", "planner", "reviewer"})

def free_route_decision(role: str, purpose: str, *, config: dict[str, Any] | None,
                        policy: dict[str, Any] | None = None) -> dict[str, Any]:
    if purpose not in LOCAL_PURPOSES | MODEL_PURPOSES:
        raise RouterConfigError(f"Недопустимое назначение Router: {purpose}")
    if purpose in LOCAL_PURPOSES:
        return {"role": role, "purpose": purpose, "mode": "local", "routes": [], "config": config}
    from llm_router import load_config
    cfg = config if config is not None else load_config()
    source = policy if policy is not None else load_policy()
    entries = source.get("router_free_routes", {}).get(role, [])
    allowed = [dict(item) for item in entries] if policy is not None else approved_routes(role)
    safe_config = restrict_router_config(cfg, role, allowed)
    return {
        "role": role, "purpose": purpose, "mode": "free",
        "routes": [dict(item) for item in safe_config["roles"][role]],
        "config": safe_config,
    }
