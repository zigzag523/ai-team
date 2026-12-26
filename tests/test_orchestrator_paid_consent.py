"""Regressions for #120/#173: FREE_FIRST per-call paid consent in the orchestrator.

Role membership in ``paid_roles`` must never be interpreted as per-call paid
consent. ``_router_generate_ex`` accepts ``allow_paid`` (default False) and is
the only source of that consent.
"""
from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_paid_consent", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)

PAID_ROUTE = {"provider": "paid-api", "model": "model-a"}
CONFIG = {
    "schema_version": 1,
    "roles": {"planner": [dict(PAID_ROUTE)]},
    "paid_roles": ["planner"],
    "limits": {"max_fallbacks": 0},
}


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("FAKELLM_API_KEY", raising=False)


def test_signature_defaults_to_no_paid_consent():
    signature = inspect.signature(team._router_generate_ex)
    assert "allow_paid" in signature.parameters
    assert signature.parameters["allow_paid"].default is False


def test_source_does_not_derive_consent_from_role_membership():
    source = inspect.getsource(team)
    assert "role_paid_enabled" not in source


def _patch_router(monkeypatch, calls):
    import llm_router
    import ai_team.router_policy as router_policy

    class FakeModelRouter:
        def __init__(self, config=None):
            self.config = config

        def generate(self, role, prompt, system="", max_output_tokens=None, **kwargs):
            calls.append({"role": role, "config": self.config, **kwargs})
            return SimpleNamespace(
                text="router answer",
                provider=PAID_ROUTE["provider"],
                model=PAID_ROUTE["model"],
                total_tokens=12,
                attempts=1,
                tool_calls=(),
                input_tokens=4,
                output_tokens=8,
            )

    monkeypatch.setattr(llm_router, "load_config", lambda *a, **k: dict(CONFIG))
    monkeypatch.setattr(llm_router, "ModelRouter", FakeModelRouter)
    monkeypatch.setattr(router_policy, "approved_routes_for_role", lambda role, cfg=None: [dict(PAID_ROUTE)])
    monkeypatch.setattr(router_policy, "approved_paid_routes", lambda role, cfg=None: [dict(PAID_ROUTE)])


def test_paid_role_without_explicit_consent_never_dispatches_paid(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    calls: list[dict] = []
    _patch_router(monkeypatch, calls)
    with pytest.raises(team.RouterPausedError):
        team._router_generate_ex(tmp_path, "planner", "do the thing", "", 64)
    assert calls == []


def test_explicit_allow_paid_true_is_passed_through(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    calls: list[dict] = []
    _patch_router(monkeypatch, calls)
    text, identity, tool_calls, in_tokens, out_tokens = team._router_generate_ex(
        tmp_path, "planner", "do the thing", "", 64, allow_paid=True,
    )
    assert text == "router answer"
    assert "paid-api/model-a" in identity
    assert len(calls) == 1
    assert calls[0]["allow_paid"] is True


def test_default_call_passes_allow_paid_false_to_model_router(monkeypatch, tmp_path):
    """With a free + paid config, the default call must pass allow_paid=False."""
    _isolate(monkeypatch, tmp_path)
    free_route = {"provider": "openrouter", "model": "openrouter/free"}
    calls: list[dict] = []
    import llm_router
    import ai_team.router_policy as router_policy

    config = {
        "schema_version": 1,
        "roles": {"planner": [dict(free_route)]},
        "paid_roles": ["planner"],
        "limits": {"max_fallbacks": 0},
    }

    class FakeModelRouter:
        def __init__(self, config=None):
            self.config = config

        def generate(self, role, prompt, system="", max_output_tokens=None, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                text="free answer", provider=free_route["provider"], model=free_route["model"],
                total_tokens=8, attempts=1, tool_calls=(), input_tokens=3, output_tokens=5,
            )

    monkeypatch.setattr(llm_router, "load_config", lambda *a, **k: dict(config))
    monkeypatch.setattr(llm_router, "ModelRouter", FakeModelRouter)
    monkeypatch.setattr(router_policy, "approved_routes_for_role", lambda role, cfg=None: [dict(free_route)])
    monkeypatch.setattr(router_policy, "approved_paid_routes", lambda role, cfg=None: [])
    text, _identity, _tool_calls, _in_tokens, _out_tokens = team._router_generate_ex(
        tmp_path, "planner", "do the thing", "", 64,
    )
    assert text == "free answer"
    assert len(calls) == 1
    assert calls[0]["allow_paid"] is False


def test_non_boolean_consent_is_rejected(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    calls: list[dict] = []
    _patch_router(monkeypatch, calls)
    with pytest.raises(team.RouterPausedError):
        team._router_generate_ex(tmp_path, "planner", "do the thing", "", 64, allow_paid="yes")  # type: ignore[arg-type]
    assert calls == []
