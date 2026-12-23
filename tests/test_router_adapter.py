from __future__ import annotations

from types import SimpleNamespace
from pathlib import Path

import pytest

from ai_team.model_catalog import ModelCatalog
from ai_team.quota_ledger import QuotaLedger
from ai_team.router_adapter import RouteNotApproved, SmartModelRouterAdapter
from ai_team.smart_model_manager import SelectionRequest, SmartModelManager


@pytest.fixture(autouse=True)
def _isolated_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))


class FakeSource:
    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self.mapping = mapping

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        return list(self.mapping.get(provider_id, []))


class FakeRouter:
    def __init__(self) -> None:
        self.config: dict | None = None
        self.calls: list[dict] = []

    def generate(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        return SimpleNamespace(
            text="ok",
            input_tokens=3,
            output_tokens=4,
            total_tokens=7,
            latency_ms=None,
            cost_usd=None,
            request_id=None,
            finish_reason=None,
        )


def make_env(tmp_path: Path, models: dict[str, list[str]] | None = None):
    models = models or {"free-a": ["m-a1"]}
    catalog = ModelCatalog(state_home=tmp_path / "catalog", source=FakeSource(models))
    for provider_id in models:
        catalog.upsert_provider(
            provider_id,
            label=provider_id,
            billing_type="paid" if provider_id == "paid-p" else "free",
            api_key_env=f"{provider_id.upper()}_KEY",
            protocol="openai-compatible",
            base_url=f"https://{provider_id}.invalid/v1",
            enabled=True,
            quotas=[{
                "period": "day",
                "unit": "token",
                "limit": 100_000,
                "remaining": 100_000,
                "source": "test-config",
            }],
        )
        catalog.discover_provider(provider_id)
    catalog.set_rating("coder", "free-a", "m-a1", 0.9, basis="measured", sample_size=10)
    catalog.set_rating("coder", "paid-p", "m-p1", 0.99, basis="measured", sample_size=10)
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    manager = SmartModelManager(catalog, ledger=ledger, default_concurrency=2)
    return catalog, manager


def test_adapter_narrows_config_and_passes_tools(tmp_path: Path, monkeypatch) -> None:
    import ai_team.router_policy as policy

    monkeypatch.setattr(policy, "confirmed_free_route", lambda provider, model: True)
    catalog, manager = make_env(tmp_path)
    catalog.configure_model(
        "free-a", "m-a1",
        capabilities=["chat", "tools"],
        capabilities_verified=True,
        capability_source="test",
    )
    created: list[FakeRouter] = []

    def factory(config: dict) -> FakeRouter:
        router = FakeRouter()
        router.config = config
        created.append(router)
        return router

    adapter = SmartModelRouterAdapter(
        manager, router_factory=factory,
        base_config={"roles": {"coder": []}, "limits": {"max_fallbacks": 3, "retry_attempts": 2}},
    )
    request = SelectionRequest(
        role="coder",
        prompt="do it",
        agent_id="a1",
        messages=({"role": "user", "content": "do it"},),
        tools=({"type": "function"},),
    )
    result = adapter.complete(request)
    assert result.route.key == ("free-a", "m-a1")
    assert len(created) == 1
    config = created[0].config
    assert config["roles"]["coder"] == [{"provider": "free-a", "model": "m-a1"}]
    assert config["limits"]["max_fallbacks"] == 0
    assert config["limits"]["retry_attempts"] == 0
    kwargs = created[0].calls[0]["kwargs"]
    assert kwargs["allow_paid"] is False
    assert kwargs["messages"] and kwargs["tools"]
    assert "tools" in kwargs["required_capabilities"]


def test_adapter_rejects_unconfirmed_free_route_before_execution(tmp_path: Path, monkeypatch) -> None:
    import ai_team.router_policy as policy

    # Ensure the real policy cannot accidentally confirm this unregistered pair.
    monkeypatch.setattr(policy, "confirmed_free_route", lambda provider, model: False)
    catalog, manager = make_env(tmp_path, {"unregistered": ["m"]})
    created: list[FakeRouter] = []

    def factory(config: dict) -> FakeRouter:
        router = FakeRouter()
        created.append(router)
        return router

    adapter = SmartModelRouterAdapter(
        manager, router_factory=factory,
        base_config={"roles": {"coder": []}, "limits": {}},
    )
    with pytest.raises(RouteNotApproved):
        adapter.complete(SelectionRequest(role="coder", prompt="x", agent_id="a1"))
    assert created == []

def test_adapter_executes_approved_paid_route_in_explicit_mode(
    tmp_path: Path, monkeypatch
) -> None:
    import ai_team.router_policy as policy

    monkeypatch.setattr(
        policy,
        "approved_paid_routes",
        lambda role, config=None: [{"provider": "paid-p", "model": "m-p1"}],
    )
    catalog, manager = make_env(tmp_path, {"paid-p": ["m-p1"]})
    created: list[FakeRouter] = []

    def factory(config: dict) -> FakeRouter:
        router = FakeRouter()
        router.config = config
        created.append(router)
        return router

    adapter = SmartModelRouterAdapter(
        manager, router_factory=factory,
        base_config={"roles": {"coder": []}, "limits": {}},
    )
    result = adapter.complete(
        SelectionRequest(role="coder", prompt="paid task", agent_id="a1"),
        mode="EXPLICIT",
        allow_paid=True,
    )
    assert result.route.key == ("paid-p", "m-p1")
    assert result.model["cost_class"] == "PAID"
    assert created[0].calls[0]["kwargs"]["allow_paid"] is True


def test_adapter_rejects_unapproved_fallback_before_calling_router(
    tmp_path: Path, monkeypatch
) -> None:
    import ai_team.router_policy as policy
    from ai_team.quota_ledger import QuotaLedger
    from ai_team.router_errors import RouterRateLimitError

    monkeypatch.setattr(
        policy, "confirmed_free_route", lambda provider, model: provider == "free-a"
    )
    catalog, manager = make_env(
        tmp_path, {"free-a": ["m-a1"], "free-b": ["m-b1"]}
    )
    created: list[object] = []

    class RateLimitedRouter:
        def __init__(self, config: dict) -> None:
            self.config = config
            self.calls: list[dict] = []

        def generate(self, *args, **kwargs):
            self.calls.append({"args": args, "kwargs": kwargs})
            raise RouterRateLimitError(
                provider="free-a", model="m-a1", retry_after=60
            )

    def factory(config: dict):
        router = RateLimitedRouter(config)
        created.append(router)
        return router

    adapter = SmartModelRouterAdapter(
        manager, router_factory=factory,
        base_config={"roles": {"coder": []}, "limits": {}},
    )
    with pytest.raises(RouteNotApproved):
        adapter.complete(SelectionRequest(role="coder", prompt="x", agent_id="a1"))
    # Only the initially approved route ever reached a router instance; the
    # unapproved fallback was rejected before model execution.
    assert len(created) == 1
    assert len(created[0].calls) == 1
    assert manager.ledger.current_quotas("free-b", "m-b1", "FREE-B_KEY")[0].remaining == 100_000


def test_adapter_extracts_usage_metadata_and_keeps_base_config_unchanged(
    tmp_path: Path, monkeypatch
) -> None:
    import ai_team.router_policy as policy

    monkeypatch.setattr(policy, "confirmed_free_route", lambda provider, model: True)
    catalog, manager = make_env(tmp_path)

    class MetadataRouter:
        def __init__(self, config: dict) -> None:
            self.config = config
            self.calls: list[dict] = []

        def generate(self, *args, **kwargs):
            self.calls.append({"args": args, "kwargs": kwargs})
            return SimpleNamespace(
                text="ok", input_tokens=3, output_tokens=4, total_tokens=7,
                latency_ms=12.5, cost_usd=0.02, request_id="req-1",
                finish_reason="stop", headers={"x-request-id": "req-1"},
            )

    created: list[MetadataRouter] = []

    def factory(config: dict):
        router = MetadataRouter(config)
        created.append(router)
        return router

    base_config = {
        "roles": {"coder": []},
        "limits": {"max_fallbacks": 3, "retry_attempts": 2},
    }
    adapter = SmartModelRouterAdapter(
        manager, router_factory=factory, base_config=base_config
    )
    result = adapter.complete(
        SelectionRequest(role="coder", prompt="do it", agent_id="a1")
    )
    assert result.route.key == ("free-a", "m-a1")
    assert result.cost_usd == 0.02
    assert result.latency_ms == 12.5
    assert base_config["roles"]["coder"] == []
    assert base_config["limits"]["max_fallbacks"] == 3
    assert created[0].config["limits"]["max_fallbacks"] == 0
    assert created[0].config["limits"]["retry_attempts"] == 0
    usage = manager.ledger.snapshot()["usage"][0]
    assert usage["cost_usd"] == 0.02
    assert usage["latency_ms"] == 12.5
    assert usage["input_tokens"] == 3
    assert usage["output_tokens"] == 4
    assert catalog.model("free-a", "m-a1")["last_cost_usd"] == 0.02
