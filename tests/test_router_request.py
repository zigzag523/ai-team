"""Offline tests for the bounded Router request slice (ticket #111, slice 1).

No live/paid providers, no network: policy/config are injected, readiness and
cooldown are faked, and transport is a fake. Real budget primitives are tested
once against an isolated XDG_STATE_HOME.
"""
from __future__ import annotations

import inspect

import pytest

import ai_team.router_request as rr
from ai_team.router_budget import RouterBudgetError, router_budget_status
from ai_team.router_request import (
    PauseCause,
    RouteRequest,
    TransportResponse,
    execute,
    plan,
)

CONFIG = {
    "roles": {
        "general": [
            {"provider": "gemini", "model": "gemini-2.0-flash"},
            {"provider": "openrouter", "model": "openrouter/free"},
            {"provider": "openrouter", "model": "openrouter/pro"},
        ],
        "coder": [
            {"provider": "gemini", "model": "gemini-2.0-flash"},
            {"provider": "openai", "model": "gpt-4o"},
        ],
    },
    "paid_roles": ["coder"],
    "limits": {"max_output_tokens": 1024, "retry_attempts": 3, "max_fallbacks": 2},
}

POLICY = {
    "router_free_routes": {
        "general": [
            {"provider": "gemini", "model": "gemini-2.0-flash"},
            {"provider": "openrouter", "model": "openrouter/free"},
            {"provider": "openrouter", "model": "openrouter/pro"},
        ],
        "coder": [
            {"provider": "gemini", "model": "gemini-2.0-flash"},
        ],
    }
}

PAID_ROUTE = {"provider": "openai", "model": "gpt-4o"}


def allow_all(kind=None):
    def check(provider, model, capabilities):
        return True, (), None

    return check


def allow_only(pairs, kind=None):
    allowed = set(pairs)

    def check(provider, model, capabilities):
        if (provider, model) in allowed:
            return True, (), None
        reason = f"{provider}/{model}: missing capabilities chat"
        return False, (reason,), kind or "capability"

    return check


def deny_all(kind="capability"):
    def check(provider, model, capabilities):
        return False, (f"{provider}/{model}: missing capabilities chat",), kind

    return check


def fake_budget(fail=False):
    class FakeBudget:
        def __init__(self):
            self.reserve_calls = []
            self.settled = []
            self.released = []

        def reserve(self, prompt_tokens, output_tokens, attempts):
            self.reserve_calls.append((prompt_tokens, output_tokens, attempts))
            if fail:
                raise RouterBudgetError("daily request limit reached")
            return {
                "day": "2026-12-24",
                "reserved_tokens": (prompt_tokens + output_tokens) * attempts,
                "per_attempt_tokens": prompt_tokens + output_tokens,
                "reserved_attempts": attempts,
            }

        def settle(self, ticket, actual_tokens, attempts):
            self.settled.append((ticket, actual_tokens, attempts))

        def release(self, ticket, reason):
            self.released.append((ticket, reason))

    return FakeBudget()


class FakeTransport:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def complete(self, route, prompt, system, max_output_tokens):
        self.calls.append(
            {
                "route": dict(route),
                "prompt": prompt,
                "system": system,
                "max_output_tokens": max_output_tokens,
            }
        )
        item = self._responses.pop(0) if self._responses else RuntimeError("no queued response")
        if isinstance(item, Exception):
            raise item
        return item


def request(**overrides):
    base = {
        "role": "general",
        "prompt": "explain this small thing",
        "config": CONFIG,
        "policy": POLICY,
        "readiness": allow_all(),
        "budget": fake_budget(),
    }
    base.update(overrides)
    budget = base.pop("budget")
    return RouteRequest(
        config=base.pop("config", CONFIG),
        policy=base.pop("policy", POLICY),
        readiness=base.pop("readiness", allow_all()),
        budget_reserve=budget.reserve,
        budget_settle=budget.settle,
        budget_release=budget.release,
        **base,
    )


class TestPlanning:
    def test_validation_rejects_bad_role_prompt_attempts_caps_and_paid_flag(self):
        with pytest.raises(ValueError, match="Неизвестная роль"):
            plan(RouteRequest(role="unknown", prompt="x", config=CONFIG, policy=POLICY))
        with pytest.raises(ValueError, match="prompt"):
            plan(RouteRequest(role="general", prompt="   ", config=CONFIG, policy=POLICY))
        with pytest.raises(ValueError, match="max_attempts"):
            plan(RouteRequest(role="general", prompt="x", max_attempts=0, config=CONFIG, policy=POLICY))
        with pytest.raises(ValueError, match="capability"):
            plan(
                RouteRequest(
                    role="general",
                    prompt="x",
                    required_capabilities=("vision", "unknown"),
                    config=CONFIG,
                    policy=POLICY,
                )
            )
        with pytest.raises(TypeError, match="allow_paid"):
            plan(
                RouteRequest(
                    role="general",
                    prompt="x",
                    allow_paid=1,
                    config=CONFIG,
                    policy=POLICY,
                )
            )

    def test_simple_task_prefers_lightweight_free_route_and_is_bounded(self):
        decision = plan(request(max_attempts=2))
        assert decision.status == "planned"
        assert decision.selected[0] == {"provider": "gemini", "model": "gemini-2.0-flash"}
        assert len(decision.selected) == 2
        assert all(route in decision.routes for route in decision.selected)

    def test_complex_task_prefers_reasoning_route(self):
        decision = plan(
            request(
                prompt="design a distributed architecture and audit the race conditions",
                max_attempts=3,
            )
        )
        assert decision.status == "planned"
        assert decision.selected[0] == {"provider": "openrouter", "model": "openrouter/pro"}

    def test_no_eligible_route_pauses_with_typed_cause_and_reasons(self):
        decision = plan(request(readiness=deny_all("capability")))
        assert decision.status == "paused"
        assert decision.cause is PauseCause.CAPABILITY_UNSUPPORTED
        assert decision.selected == ()
        assert decision.retry_at is None
        assert any("missing capabilities" in reason for reason in decision.reasons)

    def test_cooldown_skips_blocked_route_and_uses_next(self):
        def cooldown(provider, model):
            return 100.0 if (provider, model) == ("gemini", "gemini-2.0-flash") else None

        decision = plan(request(cooldown_lookup=cooldown, clock=lambda: 0.0))
        assert decision.status == "planned"
        assert decision.selected[0] == {"provider": "openrouter", "model": "openrouter/free"}
        assert any("active cooldown" in reason for reason in decision.skipped)

    def test_all_routes_in_cooldown_pauses_with_earliest_retry_at(self):
        def cooldown(provider, model):
            return 50.0

        decision = plan(request(cooldown_lookup=cooldown, clock=lambda: 0.0))
        assert decision.status == "paused"
        assert decision.cause is PauseCause.ROUTE_COOLDOWN
        assert decision.retry_at == 50.0
        assert decision.selected == ()

    def test_paid_consent_required_when_only_unapproved_routes_exist(self):
        paid_only_config = {
            "roles": {"general": [PAID_ROUTE]},
            "paid_roles": ["general"],
            "limits": CONFIG["limits"],
        }
        paid_only_policy = {"router_free_routes": {"general": []}}
        decision = plan(
            request(
                role="general",
                config=paid_only_config,
                policy=paid_only_policy,
                allow_paid=False,
            )
        )
        assert decision.status == "paused"
        assert decision.cause is PauseCause.PAID_CONSENT_REQUIRED
        assert any("paid consent" in reason for reason in decision.reasons)

    def test_allow_paid_true_can_include_an_approved_paid_route(self, monkeypatch):
        monkeypatch.setattr(
            rr,
            "approved_paid_routes",
            lambda role, config: [dict(PAID_ROUTE)],
        )
        coder_config = {
            "roles": {"coder": [PAID_ROUTE]},
            "paid_roles": ["coder"],
            "limits": CONFIG["limits"],
        }
        decision = plan(
            request(
                role="coder",
                config=coder_config,
                policy={"router_free_routes": {"coder": []}},
                allow_paid=True,
            )
        )
        assert decision.status == "planned"
        assert PAID_ROUTE in decision.selected

    def test_plan_does_not_dispatch_or_reserve_budget(self):
        transport = FakeTransport([TransportResponse(text="should not happen")])
        budget = fake_budget()
        decision = plan(request(transport=transport, budget=budget))
        assert decision.status == "planned"
        assert transport.calls == []
        assert budget.reserve_calls == []

    def test_max_attempts_cannot_exceed_candidates(self):
        decision = plan(request(max_attempts=99))
        assert len(decision.selected) == len(CONFIG["roles"]["general"])


class TestExecution:
    def test_success_settles_budget_with_actual_tokens(self):
        budget = fake_budget()
        transport = FakeTransport([TransportResponse("hello", {"total_tokens": 250})])
        outcome = execute(
            request(max_attempts=2, budget=budget),
            transport=transport,
        )
        assert outcome.status == "ok"
        assert outcome.result.text == "hello"
        assert outcome.result.route == {"provider": "gemini", "model": "gemini-2.0-flash"}
        assert outcome.result.attempts == 1
        assert budget.reserve_calls == [(12, 512, 2)]  # prompt/system estimate + 2 selected routes
        assert len(budget.settled) == 1
        assert budget.settled[0][1:] == (250, 1)
        assert budget.released == []

    def test_budget_exhausted_pauses_before_any_transport_call(self):
        budget = fake_budget(fail=True)
        transport = FakeTransport([TransportResponse("nope")])
        outcome = execute(request(budget=budget), transport=transport)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.BUDGET_EXHAUSTED
        assert transport.calls == []
        assert budget.settled == []
        assert budget.released == []

    def test_missing_transport_pauses_and_releases_reservation(self):
        budget = fake_budget()
        outcome = execute(request(budget=budget), transport=None)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.TRANSPORT_UNAVAILABLE
        assert len(budget.released) == 1
        assert budget.released[0][1] == "not_sent"
        assert budget.settled == []

    def test_transport_failure_falls_back_and_settles_with_attempts(self):
        budget = fake_budget()
        transport = FakeTransport(
            [
                RuntimeError("first route down"),
                TransportResponse("second", {"prompt_tokens": 10, "completion_tokens": 5}),
            ]
        )
        outcome = execute(
            request(max_attempts=2, budget=budget),
            transport=transport,
        )
        assert outcome.status == "ok"
        assert outcome.result.attempts == 2
        assert outcome.result.route == {"provider": "openrouter", "model": "openrouter/free"}
        assert budget.settled == [(budget.settled[0][0], 15, 2)]
        assert budget.released == []

    def test_all_routes_fail_keeps_conservative_reservation(self):
        budget = fake_budget()
        transport = FakeTransport([RuntimeError("down"), RuntimeError("still down")])
        outcome = execute(request(max_attempts=2, budget=budget), transport=transport)
        assert outcome.status == "failed"
        assert outcome.failure.attempts == 2
        assert len(outcome.failure.reasons) == 2
        assert budget.settled == []
        assert budget.released == []  # failures retain the reserved maximum

    def test_plan_without_transport_then_execute_uses_injected_transport(self):
        transport = FakeTransport([TransportResponse("ok")])
        outcome = execute(request(max_attempts=1), transport=transport)
        assert outcome.status == "ok"
        assert len(transport.calls) == 1
        assert transport.calls[0]["prompt"] == "explain this small thing"

    def test_real_budget_primitives_settle_success(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
        monkeypatch.delenv("AI_TEAM_ROUTER_MAX_DAILY_REQUESTS", raising=False)
        monkeypatch.delenv("AI_TEAM_ROUTER_MAX_DAILY_TOKENS", raising=False)
        transport = FakeTransport([TransportResponse("ok", {"total_tokens": 250})])
        real_request = RouteRequest(
            role="general",
            prompt="explain this small thing",
            config=CONFIG,
            policy=POLICY,
            readiness=allow_all(),
            max_attempts=1,
        )
        outcome = execute(real_request, transport=transport)
        assert outcome.status == "ok"
        status = router_budget_status()
        assert "токенов: 250/без лимита" in status
        assert "Попытки: 1/без лимита" in status


class TestLegacyCompatibility:
    def test_modelrouter_generate_signature_is_unchanged(self):
        from llm_router import ModelRouter

        signature = inspect.signature(ModelRouter.generate)
        assert list(signature.parameters) == [
            "self",
            "role",
            "prompt",
            "system",
            "max_output_tokens",
            "required_capabilities",
            "allow_paid",
            "project_id",
            "task_id",
            "messages",
            "tools",
            "timeout_seconds",
        ]
        assert signature.parameters["allow_paid"].default is False
        assert tuple(signature.parameters["required_capabilities"].default) == ("chat",)

    def test_module_does_not_replace_modelrouter_generate(self):
        from llm_router import ModelRouter

        assert rr.__name__ != "llm_router"
        assert ModelRouter.generate.__module__ == "llm_router"
        assert ModelRouter.generate.__qualname__ == "ModelRouter.generate"