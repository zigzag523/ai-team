"""Repro: SmartModelManager double-counts a 429 cooldown already recorded by the Router.

Run from the repository root AFTER merging PR #73:
    python docs/night/repro/repro_cooldown_double_mark.py

Observed on the integrated tree (Python 3.11.18):
  exception: RouteUnavailable no_eligible_model
  router calls: 1
  cooldown from now: 120.0 seconds (expected 60 for one 429)

ModelRouter.generate already calls mark_route_failed/mark_route_network_failed
for transient/uncertain/network errors (llm_router.py:1745-1782).
SmartModelRouterAdapter runs that router through _ModelRouterRunner and then
SmartModelManager.complete records the same failure again
(smart_model_manager.py:745-765). One real 429 increments the failure counter
twice; router_cooldowns._cooldown_delay is 60s * 2^(failures-1), so the route
stays blocked for 120s. The 45 model tests use fake runners that do not call
the real router and therefore do not cover this combined path.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()

from ai_team.model_catalog import ModelCatalog  # noqa: E402
from ai_team.quota_ledger import QuotaLedger  # noqa: E402
from ai_team.router_adapter import SmartModelRouterAdapter  # noqa: E402
from ai_team.router_cooldowns import mark_route_failed, route_retry_at  # noqa: E402
from ai_team.router_errors import RouterRateLimitError  # noqa: E402
from ai_team.smart_model_manager import SelectionRequest, SmartModelManager  # noqa: E402
import ai_team.router_policy as policy  # noqa: E402


class FakeSource:
    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        return ["m-a1"]


class RouterLike:
    """Stands in for ModelRouter: records the 429, then raises it (llm_router.py:1778-1782)."""

    def __init__(self, calls: list[int]) -> None:
        self.calls = calls

    def generate(self, *args, **kwargs):
        self.calls.append(1)
        mark_route_failed("free-a", "m-a1", 429, None)
        raise RouterRateLimitError("free-a", None, status=429, model="m-a1")


def main() -> int:
    policy.confirmed_free_route = lambda provider, model: True  # test-only allow-list bypass
    tmp = Path(tempfile.mkdtemp())
    catalog = ModelCatalog(state_home=tmp / "catalog", source=FakeSource())
    catalog.upsert_provider(
        "free-a", label="free-a", billing_type="free", api_key_env="FREE_A_KEY",
        protocol="openai-compatible", base_url="https://free-a.invalid/v1", enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 100000, "remaining": 100000, "source": "test"}],
    )
    catalog.discover_provider("free-a")
    catalog.configure_model("free-a", "m-a1", capabilities=["chat", "tools"],
                            capabilities_verified=True, capability_source="test")
    catalog.set_rating("coder", "free-a", "m-a1", 0.9, basis="measured", sample_size=10)
    manager = SmartModelManager(catalog, ledger=QuotaLedger(state_home=tmp / "ledger"), default_concurrency=2)
    calls: list[int] = []
    adapter = SmartModelRouterAdapter(
        manager,
        router_factory=lambda config: RouterLike(calls),
        base_config={"roles": {"coder": []}, "limits": {"max_fallbacks": 3, "retry_attempts": 2}},
    )
    request = SelectionRequest(
        role="coder", prompt="hi", agent_id="a", task_id="task-1",
        required_capabilities=frozenset({"chat"}),
    )
    try:
        adapter.complete(request)
    except Exception as exc:  # noqa: BLE001 — show the terminal state, not a traceback
        print("exception:", type(exc).__name__, str(getattr(exc, "reason", ""))[:80])
    print("router calls:", len(calls))
    retry_at = route_retry_at("free-a", "m-a1")
    print("cooldown from now:", round((retry_at or 0) - time.time(), 1), "seconds (expected 60 for one 429)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
