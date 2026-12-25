"""Offline regressions for capability readiness and connection_state.

The diagnostics must never report a free route as READY when the provider/model
catalogue says the connection is unavailable, and a broken/unreadable catalogue
must fail closed. No network traffic: the registry/policy/env seams are faked.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any

import pytest

from ai_team import provider_platform
from ai_team.provider_platform import ModelSpec
from ai_team.route_readiness import (
    VERDICT_READY,
    VERDICT_UNAVAILABLE,
    capability_readiness,
    format_readiness,
)


def _provider_and_model(
    provider_id: str,
    state: str,
    *,
    model_state: str | None = None,
) -> tuple[dict[str, Any], ModelSpec]:
    provider = {
        "id": provider_id,
        "enabled": True,
        "billing_type": "free",
        "protocol": "openai",
        "api_key_env": "FAKE_TEST_API_KEY",
        "connection_state": state,
    }
    spec = ModelSpec(
        provider=provider_id,
        model_id="vision-model",
        display_name="Fake Vision",
        protocol="openai",
        capabilities=frozenset({"vision"}),
        available=True,
        connection_state=model_state if model_state is not None else state,
    )
    return provider, spec


class _FakeRegistry:
    """Minimal ProviderRegistry-shaped fake with injectable entries."""

    def __init__(self, entries: dict[str, tuple[dict[str, Any], ModelSpec]]):
        self._entries = entries

    @property
    def provider_ids(self) -> set[str]:
        return set(self._entries)

    def provider(self, provider_id: str) -> dict[str, Any]:
        if provider_id not in self._entries:
            raise RuntimeError(f"unreadable provider {provider_id}")
        return self._entries[provider_id][0]

    def models(self, provider_id: str, *, include_disabled: bool = False) -> list[ModelSpec]:
        if provider_id not in self._entries:
            raise RuntimeError(f"unreadable models for {provider_id}")
        return [self._entries[provider_id][1]]

    def supports_request_capabilities(
        self, provider_id: str, required: set[str] | frozenset[str],
    ) -> bool:
        return True


def _install(
    monkeypatch: pytest.MonkeyPatch,
    entries: dict[str, tuple[dict[str, Any], ModelSpec]],
    *,
    policy: dict[str, Any] | None = None,
) -> None:
    monkeypatch.setattr(
        provider_platform, "ProviderRegistry",
        lambda *args, **kwargs: _FakeRegistry(entries),
    )
    if policy is None:
        first = next(iter(entries))
        policy = {
            "router_free_routes": {
                "planner": [{"provider": first, "model": "vision-model"}]
            }
        }
    monkeypatch.setattr(
        "ai_team.router_policy.load_policy",
        lambda *args, **kwargs: policy,
    )
    monkeypatch.setenv("FAKE_TEST_API_KEY", "synthetic-test-value")
    # Avoid touching the developer's .env during the offline test.
    monkeypatch.setattr("ai_team.config_health.load_local_env", lambda: [])


def _readiness() -> dict[str, Any]:
    return capability_readiness(os.getcwd(), "vision", roles=("planner",))


def _model(report: dict[str, Any]) -> dict[str, Any]:
    assert len(report["models"]) == 1
    return report["models"][0]


def test_unavailable_provider_is_not_ready_and_verdict_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "unavailable")
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    entry = _model(report)
    assert entry["ready"] is False
    assert entry["connection_state"] == "unavailable"
    assert any("fake/vision-model" in reason for reason in report["reasons"])
    assert any("connection_state=unavailable" in reason for reason in report["reasons"])
    text = "\n".join(format_readiness(report))
    assert "✔" not in text
    assert "fake/vision-model" in text


def test_available_provider_remains_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "configured")
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_READY
    assert _model(report)["ready"] is True
    assert any("✔ fake/vision-model" in line for line in format_readiness(report))


def test_mixed_unavailable_and_available_is_ready_when_one_route_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = {
        "bad": _provider_and_model("bad", "unavailable"),
        "good": _provider_and_model("good", "available"),
    }
    _install(
        monkeypatch,
        entries,
        policy={"router_free_routes": {"planner": [
            {"provider": "bad", "model": "vision-model"},
            {"provider": "good", "model": "vision-model"},
        ]}},
    )

    report = _readiness()

    assert report["verdict"] == VERDICT_READY
    assert any(entry["ready"] for entry in report["models"])
    assert any(not entry["ready"] for entry in report["models"])


def test_broken_registry_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenRegistry:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("catalog unreadable")

    monkeypatch.setattr(provider_platform, "ProviderRegistry", _BrokenRegistry)
    monkeypatch.setattr(
        "ai_team.router_policy.load_policy",
        lambda *args, **kwargs: {"router_free_routes": {}},
    )

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any("каталог" in reason for reason in report["reasons"])


def test_unreadable_catalog_entries_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _AllBrokenRegistry:
        @property
        def provider_ids(self) -> set[str]:
            return {"broken"}

        def provider(self, provider_id: str) -> dict[str, Any]:
            raise RuntimeError(f"unreadable provider {provider_id}")

        def models(self, provider_id: str, *, include_disabled: bool = False):
            raise RuntimeError(f"unreadable models for {provider_id}")

        def supports_request_capabilities(
            self, provider_id: str, required: set[str] | frozenset[str],
        ) -> bool:
            return True

    monkeypatch.setattr(
        provider_platform, "ProviderRegistry", _AllBrokenRegistry,
    )
    monkeypatch.setattr(
        "ai_team.router_policy.load_policy",
        lambda *args, **kwargs: {"router_free_routes": {}},
    )

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any("нечита" in reason for reason in report["reasons"])


def test_model_only_unavailable_blocks_even_if_provider_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model(
        "fake", "configured", model_state="unavailable")
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    entry = _model(report)
    assert entry["ready"] is False
    assert entry["connection_state"] == "unavailable"
    assert any("connection_state=unavailable" in reason for reason in report["reasons"])


def test_unknown_connection_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "weird")
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any("connection_state=weird" in reason for reason in report["reasons"])


def test_empty_connection_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "")
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any(
        "connection_state=invalid/missing" in reason
        for reason in report["reasons"]
    )


def test_partial_unreadable_catalog_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_provider, good_spec = _provider_and_model("good", "configured")
    paid_provider, paid_spec = _provider_and_model("paid", "configured")
    paid_provider["billing_type"] = "paid"

    class _PartialRegistry:
        @property
        def provider_ids(self) -> set[str]:
            return {"good", "paid", "broken"}

        def provider(self, provider_id: str) -> dict[str, Any]:
            if provider_id == "broken":
                raise RuntimeError("unreadable provider broken")
            if provider_id == "paid":
                return paid_provider
            return good_provider

        def models(
            self, provider_id: str, *, include_disabled: bool = False,
        ) -> list[ModelSpec]:
            if provider_id == "broken":
                raise RuntimeError("unreadable models broken")
            if provider_id == "paid":
                return [paid_spec]
            return [good_spec]

        def supports_request_capabilities(
            self, provider_id: str, required: set[str] | frozenset[str],
        ) -> bool:
            return True

    monkeypatch.setattr(
        provider_platform, "ProviderRegistry", _PartialRegistry,
    )
    monkeypatch.setattr(
        "ai_team.router_policy.load_policy",
        lambda *args, **kwargs: {"router_free_routes": {"planner": [
            {"provider": "good", "model": "vision-model"},
            {"provider": "paid", "model": "vision-model"},
            {"provider": "broken", "model": "vision-model"},
        ]}},
    )
    monkeypatch.setenv("FAKE_TEST_API_KEY", "synthetic-test-value")
    monkeypatch.setattr("ai_team.config_health.load_local_env", lambda: [])

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any("нечита" in reason for reason in report["reasons"])
    assert any("(1 запис(ей))" in reason for reason in report["reasons"])
    assert any(
        "paid/vision-model: не бесплатный маршрут" in reason
        for reason in report["reasons"]
    )
    assert all(entry["ready"] is False for entry in report["models"])


def test_missing_connection_state_uses_schema_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "configured")
    provider.pop("connection_state")
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_READY
    assert _model(report)["connection_state"] == "configured"


def test_non_string_provider_connection_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "configured")
    provider["connection_state"] = 5
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any(
        "connection_state=invalid/missing" in reason
        for reason in report["reasons"]
    )


def test_non_string_model_connection_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider, spec = _provider_and_model("fake", "configured")
    spec = replace(spec, connection_state=5)
    _install(monkeypatch, {"fake": (provider, spec)})

    report = _readiness()

    assert report["verdict"] == VERDICT_UNAVAILABLE
    assert any(
        "connection_state=invalid/missing" in reason
        for reason in report["reasons"]
    )
    assert _model(report)["connection_state"] == "invalid"
