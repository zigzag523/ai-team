"""Regression: `llm_router.py ask` must not leak a traceback on a terminal
ProviderError (e.g. malformed_json from a provider) and must exit non-zero.

The routing decision itself is unchanged: malformed_json stays terminal (no
fallback, no retry). This test only covers CLI presentation of that terminal
outcome.
"""
from __future__ import annotations

import sys

import llm_router


def _install_boom(monkeypatch, category="malformed_json"):
    class BoomRouter:
        def __init__(self, **kwargs):
            pass

        def generate(self, *args, **kwargs):
            raise llm_router.ProviderError(
                "mockone", "synthetic malformed json",
                category=category, uncertain_result=True,
            )

    class FakeRegistry:
        provider_ids = frozenset({"mockone"})

        def __init__(self, keys=None):
            pass

        def provider(self, provider_id):
            return {"billing_type": "free", "enabled": True}

    monkeypatch.setattr(llm_router, "ModelRouter", BoomRouter)
    monkeypatch.setattr(llm_router, "ProviderRegistry", FakeRegistry)
    monkeypatch.setattr(llm_router, "available_keys", lambda: {})
    monkeypatch.setattr(
        llm_router, "free_route_decision",
        lambda role, purpose, config=None, policy=None: {
            "config": {"roles": {role: [{"provider": "mockone", "model": "model-a"}]},
                       "limits": {}},
        },
    )
    monkeypatch.setattr(
        "ai_team.router_policy.load_policy",
        lambda: {"router_free_routes": {"planner": [{"provider": "mockone", "model": "model-a"}]}},
    )
    monkeypatch.setattr(
        llm_router, "load_config",
        lambda: {"roles": {"planner": [{"provider": "mockone", "model": "model-a"}]},
                 "limits": {}},
    )
    monkeypatch.setattr(sys, "argv",
                        ["llm_router.py", "ask", "--role", "planner", "--prompt", "hi"])


def test_ask_terminal_provider_error_prints_clean_error(capsys, monkeypatch):
    _install_boom(monkeypatch)
    rc = llm_router.main()
    err = capsys.readouterr().err
    assert rc == 1
    assert "Traceback" not in err
    assert "malformed_json" in err
    assert "Ошибка маршрутизации" in err