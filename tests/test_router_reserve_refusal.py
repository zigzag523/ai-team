"""Regression: every pinned route refused by the budget ledger at reserve time.

Before the fix, llm_router.generate raised RouterConfigError("Все маршруты
исчерпаны до отправки") and applied no cooldown, so a single-route caller (the
orchestrator) and the dispatcher hot-retried until the ledger window rolled.
Now the refused routes are cooled (rate limit ~60s, daily budget -> next UTC
midnight) and a typed RouterRateLimitError/RouterQuotaError is raised.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import llm_router
from ai_team.router_cooldowns import route_retry_at
from ai_team.router_errors import RouterQuotaError, RouterRateLimitError


class _FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.payload


class _RefusingLedger:
    """Stand-in for BudgetLedger whose per-pin reserve() is quota-exhausted."""

    def __init__(self, exc_factory):
        self.exc_factory = exc_factory
        self.calls = []

    def reserve(self, estimate_tokens, limits, provider=None, model=None, **kwargs):
        self.calls.append((provider, model))
        raise self.exc_factory(provider, model)

    def settle(self, *args, **kwargs):
        raise AssertionError("settle must not run when every reserve is refused")

    def release(self, *args, **kwargs):
        raise AssertionError("release must not run when every reserve is refused")


def _make_router(pins, ledger, monkeypatch):
    monkeypatch.setattr(llm_router, "confirmed_free_route", lambda provider, model: True)
    config = llm_router.default_config()
    config["roles"]["general"] = [{"provider": p, "model": m} for p, m in pins]
    config["limits"]["max_output_tokens"] = 16
    config["limits"]["retry_attempts"] = 0
    config["limits"]["max_fallbacks"] = 1
    return llm_router.ModelRouter(
        config=config,
        keys={llm_router.PROVIDERS[p]["key"]: "unit-test-key" for p, _ in pins},
        opener=lambda *a, **k: _FakeResponse({
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }),
        ledger=ledger,
    )


def _cooldowns(pins):
    return {
        (p, m): (route_retry_at(p, m) - time.time()) if route_retry_at(p, m) else None
        for p, m in pins
    }


def test_single_route_rate_refusal_cools_and_raises_typed(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pins = [("gemini", "gemini-3.5-flash-lite")]
    ledger = _RefusingLedger(
        lambda p, m: llm_router.ProviderRateLimitExceeded(f"{p}/{m} rpm")
    )
    router = _make_router(pins, ledger, monkeypatch)
    with pytest.raises(RouterRateLimitError) as caught:
        router.generate("general", "test")
    assert not isinstance(caught.value, llm_router.RouterConfigError)
    assert _cooldowns(pins)[pins[0]] is not None
    assert 55 <= _cooldowns(pins)[pins[0]] <= 65


def test_single_route_daily_refusal_cools_until_midnight_and_raises_quota(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pins = [("gemini", "gemini-3.5-flash-lite")]
    ledger = _RefusingLedger(
        lambda p, m: llm_router.DailyBudgetExceeded("Достигнут дневной лимит запросов: 1")
    )
    router = _make_router(pins, ledger, monkeypatch)
    with pytest.raises(RouterQuotaError) as caught:
        router.generate("general", "test")
    assert not isinstance(caught.value, llm_router.RouterConfigError)
    delay = _cooldowns(pins)[pins[0]]
    assert delay is not None and delay > 60  # next UTC midnight, not a 60s blip


def test_all_routes_rate_refused_cools_each_and_raises_typed(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pins = [
        ("gemini", "gemini-3.5-flash-lite"),
        ("openrouter", "free"),
    ]
    ledger = _RefusingLedger(
        lambda p, m: llm_router.ProviderRateLimitExceeded(f"{p}/{m} rpm")
    )
    router = _make_router(pins, ledger, monkeypatch)
    with pytest.raises(RouterRateLimitError) as caught:
        router.generate("general", "test")
    assert len(ledger.calls) == len(pins)
    delays = _cooldowns(pins)
    assert all(delay is not None and 55 <= delay <= 65 for delay in delays.values())


def test_all_routes_daily_refused_cools_each_until_midnight(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pins = [
        ("gemini", "gemini-3.5-flash-lite"),
        ("openrouter", "free"),
    ]
    ledger = _RefusingLedger(
        lambda p, m: llm_router.DailyBudgetExceeded("Достигнут дневной лимит запросов: 1")
    )
    router = _make_router(pins, ledger, monkeypatch)
    with pytest.raises(RouterQuotaError) as caught:
        router.generate("general", "test")
    assert len(ledger.calls) == len(pins)
    delays = _cooldowns(pins)
    assert all(delay is not None and delay > 60 for delay in delays.values())


def test_mixed_rate_and_daily_refusal_raises_quota_and_cools_all(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pins = [
        ("gemini", "gemini-3.5-flash-lite"),
        ("openrouter", "free"),
    ]
    refusals = [
        llm_router.ProviderRateLimitExceeded("gemini rpm"),
        llm_router.DailyBudgetExceeded("Достигнут дневной лимит запросов: 1"),
    ]

    class _MixedLedger(_RefusingLedger):
        def reserve(self, estimate_tokens, limits, provider=None, model=None, **kwargs):
            self.calls.append((provider, model))
            raise refusals[len(self.calls) - 1]

    router = _make_router(pins, _MixedLedger(None), monkeypatch)
    with pytest.raises(RouterQuotaError) as caught:
        router.generate("general", "test")
    delays = _cooldowns(pins)
    assert all(delay is not None and delay > 0 for delay in delays.values())