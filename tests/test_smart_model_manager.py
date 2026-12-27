from __future__ import annotations

import threading
from pathlib import Path

import pytest

from ai_team.model_catalog import ModelCatalog
from ai_team.quota_ledger import QuotaLedger
from ai_team.router_errors import RouterAuthError, RouterBillingError, RouterSafetyError
from ai_team.router_errors import RouterRateLimitError
from ai_team.quota_ledger import QuotaError
from ai_team.smart_model_manager import (
    NoEligibleRoute,
    RunnerResult,
    SelectionRequest,
    SmartModelManager,
    UncertainResult,
    RouteUnavailable,
    RouteBlocked,
)


@pytest.fixture(autouse=True)
def _isolated_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The Router cooldown store is shared globally; isolate it per test.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))


class FakeSource:
    def __init__(self, mapping: dict[str, list[str]]) -> None:
        self.mapping = mapping

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        return list(self.mapping.get(provider_id, []))


class ScriptedRunner:
    def __init__(self, behaviors: dict[tuple[str, str], str]) -> None:
        self.behaviors = behaviors
        self.calls: list[tuple[str, str]] = []

    def run(self, route, request: SelectionRequest) -> RunnerResult:
        key = (route.provider_id, route.model_id)
        self.calls.append(key)
        behavior = self.behaviors.get(key, "ok")
        if behavior == "ok":
            return RunnerResult(
                text=f"ok:{route.model_id}",
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                latency_ms=50,
            )
        if behavior == "429":
            raise RouterRateLimitError(
                provider=route.provider_id,
                model=route.model_id,
                retry_after=300,
            )
        if behavior == "auth":
            raise RouterAuthError("bad credentials")
        if behavior == "uncertain":
            raise RouterSafetyError("timeout after send", uncertain_result=True, status=500)
        raise AssertionError(f"unknown behavior {behavior}")


def build_env(
    tmp_path: Path,
    *,
    models: dict[str, list[str]] | None = None,
    concurrency: int = 2,
) -> tuple[ModelCatalog, QuotaLedger, SmartModelManager, ScriptedRunner]:
    models = models or {
        "free-a": ["m-a1", "m-a2"],
        "free-b": ["m-b1"],
        "paid-p": ["m-p1"],
    }
    catalog = ModelCatalog(
        state_home=tmp_path / "catalog",
        source=FakeSource(models),
    )
    for provider_id, billing in (
        ("free-a", "free"),
        ("free-b", "free"),
        ("paid-p", "paid"),
    ):
        catalog.upsert_provider(
            provider_id,
            label=provider_id,
            billing_type=billing,
            api_key_env=provider_id.upper(),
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
    catalog.set_rating("coder", "free-a", "m-a1", 0.95, basis="measured", sample_size=20)
    catalog.set_rating("coder", "free-a", "m-a2", 0.90, basis="measured", sample_size=20)
    catalog.set_rating("coder", "free-b", "m-b1", 0.80, basis="measured", sample_size=20)
    catalog.set_rating("coder", "paid-p", "m-p1", 0.99, basis="measured", sample_size=20)
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    manager = SmartModelManager(
        catalog,
        ledger=ledger,
        default_concurrency=concurrency,
        max_fallbacks=2,
        max_total_attempts=4,
    )
    return catalog, ledger, manager, ScriptedRunner({})


def request(role: str = "coder", prompt: str = "do a task", **kwargs) -> SelectionRequest:
    kwargs.setdefault("agent_id", "agent-1")
    return SelectionRequest(role=role, prompt=prompt, **kwargs)


def test_route_guard_blocks_unallowlisted_free_candidate(tmp_path: Path) -> None:
    """An owner-policy guard supplied to the manager must block an un-allow-listed
    free candidate before it is executed. The guard is optional (None keeps the
    old behaviour); when set it is authoritative."""
    models = {"free-b": ["m-b1"]}
    catalog, ledger, _plain, runner = build_env(tmp_path, models=models)
    # Without a guard the only free route is selectable.
    assert _plain.select_route(request()).key == ("free-b", "m-b1")

    def guard(provider: str, model: str, cost_class: str) -> None:
        if (provider, model) == ("free-b", "m-b1"):
            raise RuntimeError("free-b/m-b1 not on owner allow-list")

    guarded = SmartModelManager(
        catalog,
        ledger=ledger,
        default_concurrency=2,
        max_fallbacks=2,
        max_total_attempts=4,
        route_guard=guard,
    )
    with pytest.raises(NoEligibleRoute):
        guarded.select_route(request())
    assert runner.calls == []


def test_route_guard_none_preserves_previous_behaviour(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("free-a", "m-a1"): "429", ("free-a", "m-a2"): "429",
                       ("free-b", "m-b1"): "ok"}
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-b", "m-b1")
    assert runner.calls == [("free-a", "m-a1"), ("free-a", "m-a2"), ("free-b", "m-b1")]


def test_free_first_uses_best_free_model_not_paid(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("paid-p", "m-p1"): "ok"}
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-a", "m-a1")
    assert result.route.key != ("paid-p", "m-p1")
    assert runner.calls == [("free-a", "m-a1")]
    assert result.model["cost_class"] == "DAILY_FREE"
    assert result.uncertain_result is False
    assert result.requires_user_action is False
    assert any(event.reason_code == "selected" for event in result.events)
    # The reservation was settled and the runtime quota is below its limit.
    quotas = ledger.current_quotas("free-a", "m-a1", "FREE-A")
    assert quotas[0].remaining is not None
    assert 0 < quotas[0].remaining < 100_000


def test_free_first_without_free_route_raises(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"paid-p": ["m-p1"]}
    )
    with pytest.raises(NoEligibleRoute) as excinfo:
        manager.select_route(request())
    assert excinfo.value.reason in {"no_free_route", "no_eligible_model"}


def test_explicit_mode_allows_paid_with_approval(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    # Free quota is exhausted, so EXPLICIT must be allowed to use the paid
    # route only with the owner's explicit approval.
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100, "remaining": 0, "source": "test"},
        model_id="m-a1",
    )
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100, "remaining": 0, "source": "test"},
        model_id="m-a2",
    )
    catalog.set_quota(
        "free-b",
        {"period": "day", "unit": "token", "limit": 100, "remaining": 0, "source": "test"},
        model_id="m-b1",
    )
    runner.behaviors = {("paid-p", "m-p1"): "ok"}
    result = manager.complete(
        request(), runner, mode="EXPLICIT", allow_paid=True,
    )
    assert result.route.key == ("paid-p", "m-p1")
    assert result.model["cost_class"] == "PAID"


def test_429_falls_back_to_next_free_route(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("free-a", "m-a1"): "429", ("free-a", "m-a2"): "ok"}
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-a", "m-a2")
    assert runner.calls == [("free-a", "m-a1"), ("free-a", "m-a2")]
    assert result.fallback_reason is not None
    assert "rate_limited" in result.fallback_reason
    assert result.attempts[0].outcome == "error"
    assert result.attempts[1].outcome == "success"
    # The rate-limited route is on cooldown; the next best free route wins.
    plan = manager.select_route(request())
    assert plan.route.key == ("free-a", "m-a2")
    assert any(item["provider_id"] == "free-a" and item["model_id"] == "m-a1"
               and item["reason"] == "cooldown"
               for item in plan.excluded)


def test_uncertain_result_is_never_retried_or_fallback(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {
        ("free-a", "m-a1"): "uncertain",
        ("free-a", "m-a2"): "ok",
        ("free-b", "m-b1"): "ok",
    }
    with pytest.raises(UncertainResult) as excinfo:
        manager.complete(request(), runner)
    assert excinfo.value.reason == "uncertain_result"
    assert runner.calls == [("free-a", "m-a1")]
    # Quota is held for the uncertain outcome, not released.
    quotas = ledger.current_quotas("free-a", "m-a1", "FREE-A")
    assert quotas[0].remaining is not None
    assert quotas[0].remaining < 100_000
    # The catalog records the uncertainty; no fallback was attempted.
    model = catalog.model("free-a", "m-a1")
    assert model is not None
    assert model["uncertain_results"] >= 1
    assert excinfo.value.attempts[0].outcome == "uncertain"


def test_auth_error_does_not_fallback(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("free-a", "m-a1"): "auth"}
    with pytest.raises(RouteBlocked) as excinfo:
        manager.complete(request(), runner)
    assert excinfo.value.requires_user_action is True
    assert runner.calls == [("free-a", "m-a1")]
    assert excinfo.value.attempts[0].outcome == "error"
    assert excinfo.value.attempts[0].error_code == "auth_required"


def test_quota_exhausted_skips_route_without_calling_it(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100, "remaining": 0, "source": "test"},
        model_id="m-a1",
    )
    result = manager.complete(request(), runner)
    assert result.route.key != ("free-a", "m-a1")
    assert runner.calls == [result.route.key]
    assert any(item["model_id"] == "m-a1" and item["quota_ok"] is False
               for item in result.selection.excluded)


def test_concurrency_blocks_second_agent_until_first_finishes(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, concurrency=1, models={"free-a": ["m-a1"], "paid-p": ["m-p1"]}
    )
    gate = threading.Event()
    started = threading.Event()
    results: list[object] = []
    errors: list[BaseException] = []

    class BlockingRunner:
        def run(self, route, request: SelectionRequest) -> RunnerResult:
            started.set()
            assert gate.wait(5)
            return RunnerResult(text="done", total_tokens=15, latency_ms=10)

    def first() -> None:
        try:
            results.append(manager.complete(request(agent_id="a1"), BlockingRunner()))
        except BaseException as exc:  # pragma: no cover - failure surfaced below
            errors.append(exc)

    thread = threading.Thread(target=first)
    thread.start()
    assert started.wait(5)
    with pytest.raises(RouteUnavailable) as excinfo:
        manager.complete(request(agent_id="a2"), ScriptedRunner({}))
    assert excinfo.value.reason == "quota_exhausted"
    assert any(item["reason"] == "concurrency_limit" for item in excinfo.value.excluded)
    gate.set()
    thread.join(5)
    assert not errors
    # After the first finishes, the second agent can be selected.
    plan = manager.select_route(request(agent_id="a2"))
    assert plan.route.key == ("free-a", "m-a1")


def test_restart_recovers_quotas_and_catalog(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("free-a", "m-a1"): "ok"}
    manager.complete(request(agent_id="a1"), runner)
    # Simulate a process restart with the same durable state.
    catalog2 = ModelCatalog(state_home=tmp_path / "catalog", source=FakeSource({
        "free-a": ["m-a1", "m-a2"], "free-b": ["m-b1"], "paid-p": ["m-p1"],
    }))
    catalog2.upsert_provider(
        "free-a", label="free-a", billing_type="free", api_key_env="FREE-A",
        protocol="openai-compatible", base_url="https://free-a.invalid/v1",
        enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 100_000,
                 "remaining": 100_000, "source": "test-config"}],
    )
    catalog2.discover_provider("free-a")
    catalog2.set_rating("coder", "free-a", "m-a1", 0.95, basis="measured", sample_size=20)
    catalog2.set_rating("coder", "free-a", "m-a2", 0.90, basis="measured", sample_size=20)
    catalog2.set_rating("coder", "free-b", "m-b1", 0.80, basis="measured", sample_size=20)
    ledger2 = QuotaLedger(state_home=tmp_path / "ledger")
    manager2 = SmartModelManager(catalog2, ledger=ledger2, default_concurrency=2)
    plan = manager2.select_route(request(agent_id="a2"))
    # The catalog quota was mirrored by the ledger sync, so m-a1 has reduced
    # remaining but still has headroom; selection remains valid and uses the
    # same best route.
    assert plan.route.key == ("free-a", "m-a1")
    assert plan.quota_known is True

def test_trial_credits_not_used_without_explicit_permission(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"], "paid-p": ["m-p1"]}
    )
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100000, "remaining": 100000,
         "trial": True, "source": "provider-trial"},
        model_id="m-a1",
    )
    catalog.set_rating("coder", "free-a", "m-a1", 0.99, basis="measured", sample_size=20)
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100000, "remaining": 100000,
         "trial": False, "source": "provider-free"},
        model_id="m-a2",
    )
    catalog.set_rating("coder", "free-a", "m-a2", 0.50, basis="measured", sample_size=20)
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-a", "m-a2")
    assert result.model["cost_class"] == "DAILY_FREE"


def test_explicit_allows_trial_with_separate_permission(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"], "paid-p": ["m-p1"]}
    )
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100000, "remaining": 100000,
         "trial": True, "source": "provider-trial"},
        model_id="m-a1",
    )
    catalog.set_rating("coder", "free-a", "m-a1", 0.99, basis="measured", sample_size=20)
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100000, "remaining": 100000,
         "trial": False, "source": "provider-free"},
        model_id="m-a2",
    )
    catalog.set_rating("coder", "free-a", "m-a2", 0.50, basis="measured", sample_size=20)
    result = manager.complete(
        request(allow_trial=True), runner, mode="EXPLICIT", allow_paid=False,
    )
    assert result.route.key == ("free-a", "m-a1")
    assert result.model["cost_class"] == "TRIAL_CREDITS"


def test_blocked_provider_never_enters_free_first(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    catalog.upsert_provider(
        "tookenclub", label="TokenClub", billing_type="free", api_key_env="TC_KEY",
        protocol="openai-compatible", base_url="https://tookenclub.invalid/v1",
        enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 100_000,
                 "remaining": 100_000, "source": "test-config"}],
    )
    catalog.discover_provider("tookenclub")
    catalog.set_rating("coder", "tookenclub", "t1", 0.99, basis="measured", sample_size=20)
    runner.behaviors = {("tookenclub", "t1"): "ok"}
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-a", "m-a1")
    assert ("tookenclub", "t1") not in runner.calls


class FixedRunner:
    def __init__(self, total_tokens: int = 600, cost_usd: float | None = None) -> None:
        self.total_tokens = total_tokens
        self.cost_usd = cost_usd
        self.calls: list[tuple[str, str]] = []

    def run(self, route, request: SelectionRequest) -> RunnerResult:
        self.calls.append((route.provider_id, route.model_id))
        return RunnerResult(
            text="ok",
            input_tokens=max(0, self.total_tokens - 100),
            output_tokens=100,
            total_tokens=self.total_tokens,
            latency_ms=10,
            cost_usd=self.cost_usd,
        )


def test_shared_token_quota_across_agents(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1"], "paid-p": ["m-p1"]}
    )
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 1300, "remaining": 1300,
         "source": "test"},
        model_id="m-a1",
    )
    prompt = "x" * 2000
    req = lambda agent_id: SelectionRequest(
        role="coder",
        prompt=prompt,
        agent_id=agent_id,
        max_output_tokens=100,
    )
    fixed = FixedRunner(total_tokens=600)
    manager.complete(req("a1"), fixed)
    manager.complete(req("a2"), fixed)
    # 1300 - 600 - 600 = 100 tokens remain; a third 600-token request cannot
    # be reserved and must fail closed without calling the provider.
    with pytest.raises(RouteUnavailable) as excinfo:
        manager.complete(req("a3"), ScriptedRunner({}))
    assert excinfo.value.reason == "quota_exhausted"
    assert fixed.calls == [("free-a", "m-a1"), ("free-a", "m-a1")]


def test_cost_and_usage_are_recorded_exactly(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("free-a", "m-a1"): "ok"}
    fixed = FixedRunner(total_tokens=15, cost_usd=0.0123)
    result = manager.complete(request(), fixed)
    assert result.cost_usd == 0.0123
    assert result.total_tokens == 15
    model = catalog.model("free-a", "m-a1")
    assert model is not None
    assert model["last_cost_usd"] == 0.0123
    usage = ledger.snapshot()["usage"]
    assert len(usage) == 1
    assert usage[0]["total_tokens"] == 15
    assert usage[0]["cost_usd"] == 0.0123
    assert usage[0]["status"] == "success"


def test_telegram_bridge_forwards_switch_and_escapes_secrets() -> None:
    from ai_team.model_events import (
        EVENT_MODEL_SWITCHED,
        ModelEventBus,
        make_event,
    )
    from ai_team.telegram_model_bridge import TelegramModelEventBridge

    bus = ModelEventBus()
    sent: list[str] = []
    bridge = TelegramModelEventBridge(sent.append).start(bus)
    event = make_event(
        EVENT_MODEL_SWITCHED,
        ts=1.0,
        agent_id="a1",
        task_id="t1",
        role="coder",
        from_provider_id="free-a",
        from_model_id="m-a1",
        to_provider_id="free-b",
        to_model_id="m-b1",
        reason="429 <script>alert(1)</script>",
        reason_code="rate_limited",
        data={"score": 80, "api_key": "SECRET_VALUE"},
    )
    bus.emit(event)
    assert len(sent) == 1
    text = sent[0]
    assert "free-a/m-a1" in text
    assert "free-b/m-b1" in text
    assert "&lt;script&gt;" in text
    assert "SECRET_VALUE" not in text
    bridge.stop()


def test_telegram_status_card_includes_counts_and_reasons(tmp_path: Path) -> None:
    from ai_team.model_report import render_status

    catalog, ledger, manager, runner = build_env(tmp_path)
    result = manager.complete(request(), FixedRunner(total_tokens=15, cost_usd=0.01))
    text = render_status(catalog, {"agent-1": result})
    assert "Провайдеры подключены" in text
    assert "Моделей обнаружено" in text
    assert "free-a/m-a1" in text
    assert "почему" in text
    assert "SECRET" not in text


def test_fallback_limit_is_respected(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {
        ("free-a", "m-a1"): "429",
        ("free-a", "m-a2"): "429",
        ("free-b", "m-b1"): "429",
    }
    with pytest.raises(RouteUnavailable):
        manager.complete(request(), runner, max_fallbacks=1)
    assert runner.calls == [("free-a", "m-a1"), ("free-a", "m-a2")]


def test_quota_exhaustion_fallback_never_uses_paid_in_free_first(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"], "paid-p": ["m-p1"]}
    )
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 100, "remaining": 0, "source": "test"},
        model_id="m-a2",
    )
    runner.behaviors = {("free-a", "m-a1"): "429", ("paid-p", "m-p1"): "ok"}
    with pytest.raises(RouteUnavailable):
        manager.complete(request(), runner)
    assert runner.calls == [("free-a", "m-a1")]
    assert ("paid-p", "m-p1") not in runner.calls


def test_billing_error_stops_and_refunds_without_fallback(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    calls: list[tuple[str, str]] = []

    class BillingRunner:
        def run(self, route, request: SelectionRequest) -> RunnerResult:
            calls.append((route.provider_id, route.model_id))
            raise RouterBillingError("payment required", status=402)

    with pytest.raises(RouteBlocked) as excinfo:
        manager.complete(request(), BillingRunner())
    assert excinfo.value.requires_user_action is True
    assert excinfo.value.attempts[0].error_code == "billing_required"
    assert calls == [("free-a", "m-a1")]
    assert ledger.current_quotas("free-a", "m-a1", "FREE-A")[0].remaining == 100_000


def test_unknown_timeout_is_uncertain_and_blocks_route_until_release(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"]}
    )
    calls: list[tuple[str, str]] = []

    class TimeoutRunner:
        def run(self, route, request: SelectionRequest) -> RunnerResult:
            calls.append((route.provider_id, route.model_id))
            raise TimeoutError("connection timed out after send")

    with pytest.raises(UncertainResult) as excinfo:
        manager.complete(request(), TimeoutRunner())
    assert calls == [("free-a", "m-a1")]
    reservation_id = excinfo.value.attempts[0].reservation_id
    assert reservation_id
    assert ledger.current_quotas("free-a", "m-a1", "FREE-A")[0].remaining < 100_000
    snapshot = ledger.snapshot()
    states = {row["id"]: row["state"] for row in snapshot["reservations"]}
    assert states[reservation_id] == "uncertain"
    plan = manager.select_route(request())
    assert plan.route.key == ("free-a", "m-a2")
    assert any(
        item["model_id"] == "m-a1" and item["reason"] == "uncertain_pending"
        for item in plan.excluded
    )
    ledger.release_uncertain(reservation_id)
    assert manager.select_route(request()).route.key == ("free-a", "m-a1")


def test_post_success_bookkeeping_failure_does_not_fallback(tmp_path: Path, monkeypatch) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)
    runner.behaviors = {("free-a", "m-a1"): "ok"}

    def broken_record(*args, **kwargs):
        raise RuntimeError("catalog telemetry write failed")

    def broken_sync(*args, **kwargs):
        raise RuntimeError("catalog quota sync failed")

    monkeypatch.setattr(catalog, "record_execution", broken_record)
    monkeypatch.setattr(catalog, "set_quota_remaining", broken_sync)
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-a", "m-a1")
    assert runner.calls == [("free-a", "m-a1")]
    assert len(result.attempts) == 1
    assert result.attempts[0].outcome == "success"


def test_unknown_usage_keeps_full_reservation_and_partial_refunds(tmp_path: Path) -> None:
    catalog, ledger, manager, _ = build_env(
        tmp_path, models={"free-a": ["m-a1"]}
    )
    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 1000, "remaining": 1000, "source": "test"},
        model_id="m-a1",
    )
    req = SelectionRequest(
        role="coder", prompt="x" * 2000, agent_id="a1", max_output_tokens=100
    )

    class UnknownUsageRunner:
        def run(self, route, request: SelectionRequest) -> RunnerResult:
            return RunnerResult(text="ok", latency_ms=5)

    result = manager.complete(req, UnknownUsageRunner())
    assert result.total_tokens is None
    assert ledger.current_quotas("free-a", "m-a1", "FREE-A")[0].remaining == 400
    usage = ledger.snapshot()["usage"][0]
    assert usage["status"] == "success"
    assert usage["total_tokens"] is None

    class PartialRunner:
        def run(self, route, request: SelectionRequest) -> RunnerResult:
            return RunnerResult(
                text="ok", input_tokens=30, output_tokens=20, total_tokens=50,
                latency_ms=5,
            )

    catalog.set_quota(
        "free-a",
        {"period": "day", "unit": "token", "limit": 1000, "remaining": 1000, "source": "test"},
        model_id="m-a1",
    )
    # A fresh ledger entry starts from the catalog quota again after limit
    # reset; use a new ledger/model path to keep the assertion isolated.
    ledger2 = QuotaLedger(state_home=tmp_path / "ledger2")
    manager2 = SmartModelManager(catalog, ledger=ledger2, default_concurrency=2)
    result2 = manager2.complete(req, PartialRunner())
    assert result2.total_tokens == 50
    assert ledger2.current_quotas("free-a", "m-a1", "FREE-A")[0].remaining == 950
    row = ledger2.snapshot()["usage"][0]
    assert row["input_tokens"] == 30 and row["output_tokens"] == 20


def test_pre_send_ledger_and_prep_failures_are_not_uncertain(tmp_path: Path, monkeypatch) -> None:
    catalog, ledger, manager, runner = build_env(tmp_path)

    def reserve_boom(**kwargs):
        raise QuotaError("ledger database locked")

    monkeypatch.setattr(ledger, "reserve", reserve_boom)
    with pytest.raises(RouteUnavailable) as excinfo:
        manager.complete(request(), runner)
    assert excinfo.value.reason == "quota_ledger_error"
    assert runner.calls == []

    catalog2, ledger2, manager2, runner2 = build_env(tmp_path / "second")
    def prep_boom(plan):
        raise RuntimeError("catalog read failed")

    monkeypatch.setattr(manager2, "_effective_buckets", prep_boom)
    with pytest.raises(RouteUnavailable) as excinfo2:
        manager2.complete(request(), runner2)
    assert excinfo2.value.reason == "selection_internal_error"
    assert runner2.calls == []


def test_zero_measured_quality_is_not_treated_as_prior(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"]}
    )
    catalog.set_rating("coder", "free-a", "m-a1", 0.0, basis="measured", sample_size=5)
    catalog.set_rating("coder", "free-a", "m-a2", 0.5, basis="measured", sample_size=5)
    plan = manager.select_route(request())
    assert plan.route.key == ("free-a", "m-a2")
    assert plan.rating["quality"] == 0.5
    assert plan.alternatives[0].rating["quality"] == 0.0


def test_capabilities_vision_and_output_limits_are_enforced(tmp_path: Path) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"]}
    )
    catalog.configure_model(
        "free-a", "m-a1", capabilities=["chat"], max_output_tokens=100,
        context_window=100,
    )
    catalog.configure_model(
        "free-a", "m-a2", capabilities=["chat", "tools", "vision"],
        max_output_tokens=500, context_window=1000,
    )
    plan = manager.select_route(SelectionRequest(
        role="coder", prompt="x", agent_id="a1", max_output_tokens=200
    ))
    assert plan.route.key == ("free-a", "m-a2")
    plan_tools = manager.select_route(SelectionRequest(
        role="coder", prompt="x", agent_id="a1",
        tools=({"type": "function"},),
    ))
    assert plan_tools.route.key == ("free-a", "m-a2")
    image_message = {
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}],
    }
    plan_vision = manager.select_route(SelectionRequest(
        role="coder", prompt="", agent_id="a1", messages=(image_message,),
    ))
    assert plan_vision.route.key == ("free-a", "m-a2")


def test_rate_limited_route_recovers_after_cooldown(tmp_path: Path, monkeypatch) -> None:
    catalog, ledger, manager, runner = build_env(
        tmp_path, models={"free-a": ["m-a1", "m-a2"]}
    )
    runner.behaviors = {("free-a", "m-a1"): "429", ("free-a", "m-a2"): "ok"}
    result = manager.complete(request(), runner)
    assert result.route.key == ("free-a", "m-a2")
    assert catalog.model("free-a", "m-a1")["availability"] == "rate_limited"
    monkeypatch.setattr(
        "ai_team.smart_model_manager.route_retry_at", lambda *args, **kwargs: None
    )
    plan = manager.select_route(request(excluded_routes=(("free-a", "m-a2"),)))
    assert plan.route.key == ("free-a", "m-a1")


def test_completion_event_bridge_redaction_idempotency_and_bounds(tmp_path: Path) -> None:
    from ai_team.model_events import (
        EVENT_COMPLETION,
        EVENT_MODEL_SELECTED,
        ModelEventBus,
        make_event,
        progress_event,
    )
    from ai_team.model_report import render_status
    from ai_team.telegram_model_bridge import (
        TelegramModelEventBridge,
        format_model_event,
    )

    completion = make_event(
        EVENT_COMPLETION, ts=1.0, agent_id="a1", provider_id="free-a",
        model_id="m-a1", reason="Запрос выполнен", reason_code="success",
        data={"total_tokens": 15, "cost_usd": 0.01},
    )
    payload = progress_event(completion)
    assert payload["event"] == "completion_completed"
    text = format_model_event(completion)
    assert "Задача завершена" in text
    assert "free-a/m-a1" in text

    log_path = tmp_path / "events.jsonl"
    bus = ModelEventBus(log_path)
    secret_event = make_event(
        EVENT_MODEL_SELECTED, ts=1.0, agent_id="a1", provider_id="p", model_id="m",
        reason="Bearer " + "sk-" + "A" * 24,
        data={
            "api_key": "SECRET_VALUE",
            "prompt": "private prompt",
            "score": 80,
            "nested": {"password": "hunter2", "ok": 1},
            "total_tokens": 10,
            "blob": "x" * 2000,
        },
    )
    bus.emit(secret_event)
    raw = log_path.read_text(encoding="utf-8")
    assert "SECRET_VALUE" not in raw
    assert "private prompt" not in raw
    assert "hunter2" not in raw
    assert "A" * 50 not in raw
    assert '"score": 80' in raw
    assert "total_tokens" in raw
    sanitized_payload = progress_event(secret_event)
    assert sanitized_payload["reason"] == "[redacted]"
    assert "api_key" not in sanitized_payload["data"]
    assert sanitized_payload["data"]["nested"] == {"ok": 1}
    assert len(sanitized_payload["data"]["blob"]) == 500

    sent: list[str] = []
    errors: list[Exception] = []

    def failing_sender(message: str) -> None:
        sent.append(message)
        raise RuntimeError("telegram down")

    bridge = TelegramModelEventBridge(failing_sender, on_error=errors.append)
    bridge.start(bus).start(bus)  # start twice must not duplicate delivery
    event = make_event(
        EVENT_MODEL_SELECTED, ts=1.0, agent_id="a1", provider_id="p", model_id="m",
        reason="ok",
    )
    bus.emit(event)
    bus.emit(event)  # duplicate event_id is ignored
    assert len(sent) == 1
    assert bridge.errors == 1
    assert len(errors) == 1
    bridge.stop()
    bridge.stop()  # idempotent

    catalog, ledger, manager, runner = build_env(tmp_path / "status")
    status_bridge = TelegramModelEventBridge(sent.append)
    status_bridge.send_status(catalog, {"<b>": None})
    assert "&lt;b&gt;" in sent[-1]
    callbacks_before = len(sent)
    status_bridge._sender = failing_sender
    status_bridge.send_status(catalog, {})
    assert status_bridge.errors == 1
    assert len(sent) == callbacks_before + 1

    bounded_status = render_status(catalog, {}, limit=10)
    assert len(bounded_status) <= 10
    from ai_team.model_report import render_catalog_summary
    assert len(render_catalog_summary(catalog, limit=5)) <= 5
