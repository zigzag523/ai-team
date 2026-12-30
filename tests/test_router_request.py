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

        def release(self, ticket, reason, *, not_sent=False):
            if reason == "not_sent" and not_sent is not True:
                raise ValueError("release допустим только при доказанном not-sent; передай not_sent=True.")
            self.released.append((ticket, reason, not_sent))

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

    def test_empty_text_falls_back_to_next_free_route(self):
        budget = fake_budget()
        transport = FakeTransport([
            TransportResponse("   \n\t ", {"total_tokens": 5}),
            TransportResponse("second", {"total_tokens": 7}),
        ])
        outcome = execute(request(max_attempts=2, budget=budget), transport=transport)
        assert outcome.status == "ok"
        assert outcome.result.text == "second"
        assert outcome.result.route == {"provider": "openrouter", "model": "openrouter/free"}
        assert outcome.result.attempts == 2
        assert len(transport.calls) == 2
        assert len(budget.settled) == 1
        assert budget.settled[0][1:] == (7, 2)

    def test_all_routes_empty_fails_and_keeps_reservation(self):
        budget = fake_budget()
        transport = FakeTransport([
            TransportResponse("", {"total_tokens": 5}),
            TransportResponse("  \n\t ", {"total_tokens": 6}),
        ])
        outcome = execute(request(max_attempts=2, budget=budget), transport=transport)
        assert outcome.status == "failed"
        assert outcome.failure.attempts == 2
        assert any("пустой ответ" in reason for reason in outcome.failure.reasons)
        assert budget.settled == []
        assert budget.released == []

    def test_empty_paid_route_fails_closed_without_fallback(self, monkeypatch):
        import ai_team.router_request as rr

        monkeypatch.setattr(
            rr,
            "approved_paid_routes",
            lambda role, config=None: [{"provider": "openai", "model": "gpt-4o"}],
        )
        monkeypatch.setattr(
            rr,
            "rank_free_routes",
            lambda *args, **kwargs: [
                {"provider": "openai", "model": "gpt-4o"},
                {"provider": "gemini", "model": "gemini-2.0-flash"},
            ],
        )
        budget = fake_budget()
        transport = FakeTransport([
            TransportResponse("", {"total_tokens": 5}),
            TransportResponse("must not be reached", {"total_tokens": 6}),
        ])
        config = {
            **CONFIG,
            "roles": {
                **CONFIG["roles"],
                "general": [
                    {"provider": "openai", "model": "gpt-4o"},
                    {"provider": "gemini", "model": "gemini-2.0-flash"},
                ],
            },
        }
        policy = {
            "router_free_routes": {
                "general": [{"provider": "gemini", "model": "gemini-2.0-flash"}],
                "coder": POLICY["router_free_routes"]["coder"],
            }
        }
        outcome = execute(
            request(
                role="general",
                prompt="hi",
                config=config,
                policy=policy,
                max_attempts=2,
                allow_paid=True,
                budget=budget,
            ),
            transport=transport,
        )
        assert outcome.status == "failed"
        assert outcome.failure.attempts == 1
        assert len(transport.calls) == 1
        assert any("пустой ответ" in reason for reason in outcome.failure.reasons)
        assert budget.settled == []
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


class TestHardening:
    """Regressions for #198 (release proof), #199 (typed config pause),
    #184 (terminal uncertain/typed failures) and #205 (redacted public reasons)."""

    def _write_config(self, tmp_path, name, content):
        target = tmp_path / "ai-team"
        target.mkdir(parents=True, exist_ok=True)
        (target / name).write_text(content, encoding="utf-8")

    def test_corrupt_router_json_pauses_with_config_invalid(self, tmp_path, monkeypatch):
        import json

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        self._write_config(tmp_path, "router.json", "{not json")
        self._write_config(tmp_path, "ai-team-policy.json", json.dumps(POLICY))
        budget = fake_budget()
        transport = FakeTransport([TransportResponse("never")])
        outcome = execute(request(config=None, policy=None, budget=budget), transport=transport)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.CONFIG_INVALID
        assert "router.json" in outcome.decision.reasons[0]
        assert transport.calls == []
        assert budget.reserve_calls == []
        assert budget.released == []

    def test_corrupt_policy_pauses_with_config_invalid(self, tmp_path, monkeypatch):
        import json

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        self._write_config(tmp_path, "router.json", json.dumps({
            "schema_version": 1,
            "roles": {"general": [{"provider": "gemini", "model": "gemini-2.0-flash"}]},
        }))
        self._write_config(tmp_path, "ai-team-policy.json", "{broken")
        budget = fake_budget()
        transport = FakeTransport([TransportResponse("never")])
        outcome = execute(request(config=None, policy=None, budget=budget), transport=transport)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.CONFIG_INVALID
        assert "ai-team-policy.json" in outcome.decision.reasons[0]
        assert transport.calls == []
        assert budget.released == []

    def test_unsupported_schema_and_explicit_paid_consent_still_pause(self, tmp_path, monkeypatch):
        import json

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        self._write_config(tmp_path, "router.json", json.dumps({"schema_version": 2}))
        self._write_config(tmp_path, "ai-team-policy.json", json.dumps(POLICY))
        transport = FakeTransport([TransportResponse("never")])
        outcome = execute(request(config=None, policy=None, allow_paid=True), transport=transport)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.CONFIG_INVALID
        assert transport.calls == []

    def test_missing_transport_releases_real_reservation(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        monkeypatch.delenv("AI_TEAM_ROUTER_MAX_DAILY_REQUESTS", raising=False)
        monkeypatch.delenv("AI_TEAM_ROUTER_MAX_DAILY_TOKENS", raising=False)
        real_request = RouteRequest(
            role="general",
            prompt="explain this small thing",
            config=CONFIG,
            policy=POLICY,
            readiness=allow_all(),
            max_attempts=1,
        )
        outcome = execute(real_request, transport=None)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.TRANSPORT_UNAVAILABLE
        status = router_budget_status()
        assert "токенов: 0/" in status
        assert "Попытки: 0/" in status

    def test_broken_release_keeps_pause_and_reports_reason(self):
        class BrokenReleaseBudget:
            def reserve(self, prompt_tokens, output_tokens, attempts):
                return {"reserved": (prompt_tokens + output_tokens) * attempts}

            def settle(self, ticket, actual_tokens, attempts):
                raise AssertionError("settle must not be called")

            def release(self, ticket, reason, *, not_sent=False):
                raise ValueError("ledger is unreadable")

        outcome = execute(request(max_attempts=1, budget=BrokenReleaseBudget()), transport=None)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.TRANSPORT_UNAVAILABLE
        assert any("budget release failed" in reason for reason in outcome.decision.reasons)

    def test_uncertain_transport_outcome_is_terminal_without_fallback(self):
        from ai_team.router_errors import RouterTransientError

        budget = fake_budget()
        transport = FakeTransport(
            [
                RouterTransientError("openrouter", 503, uncertain_result=True),
                TransportResponse("must not be reached"),
            ]
        )
        outcome = execute(request(max_attempts=2, budget=budget), transport=transport)
        assert outcome.status == "failed"
        assert outcome.failure.attempts == 1
        assert len(transport.calls) == 1
        assert budget.settled == []
        assert budget.released == []

    def test_auth_error_is_terminal_without_fallback(self):
        from ai_team.router_errors import RouterAuthError

        budget = fake_budget()
        transport = FakeTransport([RouterAuthError("bad key", status=401), TransportResponse("nope")])
        outcome = execute(request(max_attempts=2, budget=budget), transport=transport)
        assert outcome.status == "failed"
        assert len(transport.calls) == 1
        assert budget.released == []

    def test_definite_rate_limit_still_falls_back(self):
        from ai_team.router_errors import RouterTransientError

        budget = fake_budget()
        transport = FakeTransport([RouterTransientError("gemini", 429), TransportResponse("second")])
        outcome = execute(request(max_attempts=2, budget=budget), transport=transport)
        assert outcome.status == "ok"
        assert outcome.result.attempts == 2
        assert len(transport.calls) == 2

    def test_public_reasons_are_redacted_for_budget_and_transport_failures(self):
        token = "Bearer " + "A" * 36
        passphrase = "sk-" + "b" * 24

        class SecretBudget:
            def reserve(self, prompt_tokens, output_tokens, attempts):
                raise RouterBudgetError(f"quota exhausted for api_key={passphrase}")

            def settle(self, ticket, actual_tokens, attempts):
                raise AssertionError("settle must not be called")

            def release(self, ticket, reason, *, not_sent=False):
                raise AssertionError("release must not be called")

        paused = execute(request(max_attempts=1, budget=SecretBudget()), transport=FakeTransport([]))
        assert paused.status == "paused"
        joined = " ".join(paused.decision.reasons)
        assert passphrase not in joined
        assert "redacted" in joined

        budget = fake_budget()
        transport = FakeTransport([RuntimeError(f"upstream said: {token}")])
        failed = execute(request(max_attempts=1, budget=budget), transport=transport)
        assert failed.status == "failed"
        joined = " ".join(failed.failure.reasons)
        assert token not in joined
        assert "redacted" in joined
        assert "RuntimeError" in joined

    def test_settle_failure_keeps_successful_response(self):
        class FailingSettleBudget:
            def __init__(self):
                self.tickets = 0

            def reserve(self, prompt_tokens, output_tokens, attempts):
                self.tickets += 1
                return {"reserved": prompt_tokens + output_tokens}

            def settle(self, ticket, actual_tokens, attempts):
                raise RuntimeError("ledger write failed")

            def release(self, ticket, reason, *, not_sent=False):
                raise AssertionError("release must not be called")

        budget = FailingSettleBudget()
        transport = FakeTransport([TransportResponse("answer", {"total_tokens": 10})])
        outcome = execute(request(max_attempts=1, budget=budget), transport=transport)
        assert outcome.status == "ok"
        assert outcome.result.text == "answer"
        assert any("budget settle failed" in reason for reason in outcome.decision.reasons)

    def test_unreadable_cooldown_state_pauses_conservatively(self):
        def broken_cooldown(provider, model):
            raise RuntimeError("cooldown store unreadable")

        outcome = execute(
            request(max_attempts=1, cooldown_lookup=broken_cooldown),
            transport=FakeTransport([TransportResponse("never")]),
        )
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.ROUTE_COOLDOWN
        assert any("cooldown state unavailable" in reason for reason in outcome.decision.reasons)


class TestConnectionStateReadiness:
    """#134/#136/#137: connection_state readiness and pre-dispatch revalidation."""

    def _install_registry(self, monkeypatch, *, provider_state="configured",
                          model_state="configured"):
        from types import SimpleNamespace

        from ai_team import provider_platform

        class FakeRegistry:
            def provider(self, provider_id):
                return {
                    "enabled": True,
                    "billing_type": "free",
                    "connection_state": provider_state,
                }

            def model(self, provider, model):
                return SimpleNamespace(
                    capabilities=frozenset({"chat"}),
                    connection_state=model_state,
                )

            def supports_request_capabilities(self, provider, required):
                return True

        monkeypatch.setattr(provider_platform, "ProviderRegistry", FakeRegistry)

    def test_provider_unavailable_pauses_with_typed_cause(self, monkeypatch):
        self._install_registry(monkeypatch, provider_state="unavailable")
        budget = fake_budget()
        transport = FakeTransport([TransportResponse("never")])
        outcome = execute(request(readiness=None, budget=budget), transport=transport)
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.TRANSPORT_UNAVAILABLE
        joined = " ".join(outcome.decision.reasons)
        assert "connection_state=unavailable" in joined
        assert transport.calls == []
        assert budget.reserve_calls == []

    def test_model_unavailable_and_unknown_states_fail_closed(self, monkeypatch):
        for provider_state, model_state in (
            ("configured", "unavailable"),
            ("configured", "weird-state"),
            (None, "configured"),
            ("configured", None),
        ):
            self._install_registry(monkeypatch, provider_state=provider_state,
                                   model_state=model_state)
            decision = plan(request(readiness=None))
            assert decision.status == "paused", (provider_state, model_state)
            assert decision.cause is PauseCause.TRANSPORT_UNAVAILABLE, (provider_state, model_state)
            assert decision.selected == (), (provider_state, model_state)
            assert any("connection_state=" in reason for reason in decision.reasons), (
                provider_state, model_state, decision.reasons,
            )

    def test_ready_state_still_plans(self, monkeypatch):
        self._install_registry(monkeypatch, provider_state="available", model_state="available")
        decision = plan(request(readiness=None))
        assert decision.status == "planned"
        assert decision.selected

    def test_route_becoming_unavailable_before_dispatch_is_skipped(self):
        calls: list[tuple[str, str]] = []

        def flaky_readiness(provider, model, capabilities):
            calls.append((provider, model))
            if len(calls) <= 2:
                return True, (), None
            return False, (f"{provider}/{model}: provider connection_state=unavailable (unavailable)",), "unavailable"

        budget = fake_budget()
        transport = FakeTransport([TransportResponse("never")])
        outcome = execute(
            request(max_attempts=2, readiness=flaky_readiness, budget=budget),
            transport=transport,
        )
        assert outcome.status == "paused"
        assert outcome.decision.cause is PauseCause.TRANSPORT_UNAVAILABLE
        assert transport.calls == []
        assert budget.reserve_calls, "a reservation was taken before dispatch"
        assert len(budget.released) == 1 and budget.released[0][2] is True
        assert budget.settled == []
        assert any("connection_state=unavailable" in reason for reason in outcome.decision.reasons)

    def test_first_route_unavailable_second_dispatched_and_settled(self):
        calls: list[tuple[str, str]] = []

        def readiness(provider, model, capabilities):
            calls.append((provider, model))
            if len(calls) <= 2:
                return True, (), None  # plan()
            if len(calls) == 3:  # first route became unavailable after plan
                return False, (f"{provider}/{model}: provider connection_state=unavailable (unavailable)",), "unavailable"
            return True, (), None

        budget = fake_budget()
        transport = FakeTransport([TransportResponse("second route ok", {"total_tokens": 42})])
        outcome = execute(
            request(max_attempts=2, readiness=readiness, budget=budget),
            transport=transport,
        )
        assert outcome.status == "ok"
        assert outcome.result.attempts == 1
        assert len(transport.calls) == 1
        assert budget.settled[0][1:] == (42, 1)
        assert budget.released == []

    def test_successful_first_route_does_not_revalidate_later_routes(self):
        calls: list[tuple[str, str]] = []

        def readiness(provider, model, capabilities):
            calls.append((provider, model))
            return True, (), None

        transport = FakeTransport([TransportResponse("first ok", {"total_tokens": 7})])
        outcome = execute(
            request(max_attempts=2, readiness=readiness, budget=fake_budget()),
            transport=transport,
        )
        assert outcome.status == "ok"
        assert len(transport.calls) == 1
        # Plan checks the 3 ranked routes; execute revalidates only the first
        # selected route before dispatching it.
        assert len(calls) == 4
        assert calls[3] == calls[0]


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