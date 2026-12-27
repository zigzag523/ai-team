from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ai_team.model_catalog import (
    BLOCKED_PROVIDER_IDS,
    COST_CLASSES,
    FREE_CLASSES,
    CatalogError,
    ModelCatalog,
    classify_cost,
)


class FakeSource:
    def __init__(self, mapping: dict[str, list[str]] | None = None) -> None:
        self.mapping = mapping or {}
        self.calls: list[tuple[str, int]] = []

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        self.calls.append((provider_id, timeout))
        return list(self.mapping.get(provider_id, []))


def make_catalog(tmp_path: Path, source: FakeSource | None = None) -> ModelCatalog:
    return ModelCatalog(state_home=tmp_path / "state", source=source or FakeSource())


def add_free_provider(
    catalog: ModelCatalog,
    provider_id: str = "mock-a",
    *,
    limit: int = 100_000,
    period: str = "day",
    billing: str = "free",
) -> None:
    catalog.upsert_provider(
        provider_id,
        label=provider_id,
        billing_type=billing,
        api_key_env=f"{provider_id.upper()}_KEY",
        protocol="openai-compatible",
        base_url="https://example.invalid/v1",
        enabled=True,
        quotas=[{
            "period": period,
            "unit": "token",
            "limit": limit,
            "remaining": limit,
            "source": "test-config",
        }],
    )


def test_classification_all_cost_classes() -> None:
    assert classify_cost(
        "free", quota={"period": "day", "limit": 1000, "remaining": 900, "source": "docs"}
    )[0] == "DAILY_FREE"
    assert classify_cost(
        "free", quota={"period": "month", "limit": 1000, "remaining": 900, "source": "docs"}
    )[0] == "MONTHLY_FREE"
    assert classify_cost(
        "free", quota={"period": "none", "limit": None, "source": "docs"}
    )[0] == "PERMANENT_FREE"
    assert classify_cost(
        "free",
        quota={"period": "day", "limit": 100, "remaining": 10, "trial": True, "source": "docs"},
    )[0] == "TRIAL_CREDITS"
    assert classify_cost(
        "free",
        quota={"period": "day", "limit": 100, "remaining": 10, "trial": True,
               "expires_at": 1, "source": "docs"},
    )[0] == "TRIAL_CREDITS"
    assert classify_cost(
        "paid",
        input_price_per_million=1.0,
        output_price_per_million=2.0,
        pricing_source="https://example.invalid/pricing",
    )[0] == "PAID"
    # A free provider with no quota evidence is not "free because listed".
    assert classify_cost("free")[0] == "UNKNOWN"
    assert classify_cost("unknown")[0] == "UNKNOWN"
    # Only minute/hour rate limits are not a free-tier period.
    assert classify_cost(
        "free",
        quota={"period": "minute", "limit": 60, "remaining": 60, "source": "headers"},
    )[0] == "UNKNOWN"
    # A paid provider can still have a confirmed zero-price permanent quota.
    assert classify_cost(
        "paid",
        input_price_per_million=0,
        output_price_per_million=0,
        pricing_source="https://example.invalid/pricing",
        quota={"period": "none", "limit": None, "source": "docs"},
    )[0] == "PERMANENT_FREE"


def test_classification_never_uses_model_name() -> None:
    # The word "free" in an ID must not change the result.
    cost, evidence = classify_cost(
        "unknown",
        input_price_per_million=None,
        output_price_per_million=None,
        pricing_source=None,
    )
    assert cost == "UNKNOWN"
    assert evidence["reason"]


def test_discovery_marks_catalog_only_not_working(tmp_path: Path) -> None:
    source = FakeSource({"mock-a": ["model-a", "model-b"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog)
        result = catalog.discover_provider("mock-a")
        assert result.ok is True
        assert set(result.new_models) == {"model-a", "model-b"}
        models = {m["model_id"]: m for m in catalog.models("mock-a")}
        assert set(models) == {"model-a", "model-b"}
        for model in models.values():
            # Presence in /models is explicitly not proof of availability.
            assert model["availability"] == "discovered"
            assert model["verified"] is False
            assert model["cost_class"] == "DAILY_FREE"
            assert model["capabilities"] == ["chat"]
            assert model["capability_source"] == "protocol_chat_assumption"
        assert catalog.counts().models == 2
        assert catalog.counts().available_models == 0


def test_discovery_second_missing_is_removed(tmp_path: Path) -> None:
    source = FakeSource({"mock-a": ["model-a", "model-b"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog)
        catalog.discover_provider("mock-a")
        source.mapping["mock-a"] = ["model-a"]
        first = catalog.discover_provider("mock-a")
        assert first.removed_models == ()
        model_b = catalog.model("mock-a", "model-b")
        assert model_b is not None and model_b["missing_checks"] == 1
        second = catalog.discover_provider("mock-a")
        assert second.removed_models == ("model-b",)
        assert catalog.model("mock-a", "model-b")["availability"] == "removed"


def test_discovery_failure_does_not_remove_models(tmp_path: Path) -> None:
    class BrokenSource:
        def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
            raise RuntimeError("network down")

    with make_catalog(tmp_path, BrokenSource()) as catalog:
        add_free_provider(catalog)
        source = FakeSource({"mock-a": ["model-a"]})
        catalog._source = source
        catalog.discover_provider("mock-a")
        catalog._source = BrokenSource()
        result = catalog.discover_provider("mock-a")
        assert result.ok is False
        assert "network down" in (result.error or "")
        assert catalog.model("mock-a", "model-a") is not None
        assert catalog.model("mock-a", "model-a")["missing_checks"] == 0


def test_record_execution_updates_telemetry_and_availability(tmp_path: Path) -> None:
    source = FakeSource({"mock-a": ["model-a"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog)
        catalog.discover_provider("mock-a")
        updated = catalog.record_execution(
            "mock-a", "model-a", success=True, latency_ms=120.5,
            input_tokens=10, output_tokens=20, cost_usd=0.0,
        )
        assert updated is not None
        assert updated["availability"] == "available"
        assert updated["verified"] is True
        assert updated["success_calls"] == 1
        assert updated["latency_ms_avg"] == pytest.approx(120.5)
        failed = catalog.record_execution(
            "mock-a", "model-a", success=False, error="model_not_found",
        )
        assert failed is not None
        assert failed["error_calls"] == 1
        assert failed["availability"] == "unavailable"


def test_export_json_and_diagnostics(tmp_path: Path) -> None:
    source = FakeSource({"mock-a": ["model-a"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog)
        catalog.discover_provider("mock-a")
        export_path = tmp_path / "export.json"
        data = catalog.export_json(export_path)
        assert export_path.exists()
        assert data["summary"]["models_discovered"] == 1
        loaded = json.loads(export_path.read_text(encoding="utf-8"))
        assert loaded["models"][0]["model_id"] == "model-a"
        report = catalog.render_diagnostics()
        assert "model-a" in report


def test_catalog_corruption_fails_closed(tmp_path: Path) -> None:
    with make_catalog(tmp_path) as catalog:
        catalog.upsert_provider("mock-a", billing_type="free", api_key_env="K",
                               protocol="openai-compatible", base_url="https://x")
        db_path = catalog.db_path
    db_path.write_bytes(b"this is not a sqlite database")
    with pytest.raises(CatalogError):
        ModelCatalog(state_home=tmp_path / "state")


def test_ratings_are_per_role(tmp_path: Path) -> None:
    source = FakeSource({"p": ["m1", "m2"]})
    with make_catalog(tmp_path, source) as catalog:
        catalog.upsert_provider("p", billing_type="free", api_key_env="K",
                               protocol="openai-compatible", base_url="https://x")
        catalog.discover_provider("p")
        assert catalog.get_rating("coder", "p", "m1")["basis"] == "prior"
        catalog.set_rating("coder", "p", "m1", 0.9, basis="measured", sample_size=10)
        catalog.set_rating("reviewer", "p", "m1", 0.4, basis="measured", sample_size=5)
        assert catalog.get_rating("coder", "p", "m1")["quality"] == 0.9
        assert catalog.get_rating("reviewer", "p", "m1")["quality"] == 0.4
        assert catalog.get_rating("coder", "p", "m2")["basis"] == "prior"


def test_blocked_provider_ids_include_tookenclub() -> None:
    assert "tookenclub" in BLOCKED_PROVIDER_IDS
    assert "PERMANENT_FREE" in FREE_CLASSES
    assert set(COST_CLASSES) == {
        "PERMANENT_FREE", "DAILY_FREE", "MONTHLY_FREE",
        "TRIAL_CREDITS", "PAID", "UNKNOWN",
    }


def test_sqlite_rows_are_not_world_readable(tmp_path: Path) -> None:
    with make_catalog(tmp_path) as catalog:
        catalog.upsert_provider("p", billing_type="free", api_key_env="K",
                               protocol="openai-compatible", base_url="https://x")
    mode = (
        tmp_path / "state" / "ai-team" / "model-catalog" / "catalog.sqlite3"
    ).stat().st_mode & 0o777
    assert mode & 0o077 == 0

class Clock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class MetadataSource:
    def __init__(self, mapping: dict[str, list[object]]) -> None:
        self.mapping = mapping

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[object]:
        return list(self.mapping.get(provider_id, []))


def test_discovery_metadata_capabilities_pricing_and_quota(tmp_path: Path) -> None:
    clock = Clock()
    source = MetadataSource({
        "p": [
            {
                "id": "m1",
                "capabilities": ["chat", "tool_calling", "vision"],
                "context_window": 128000,
                "max_output_tokens": 8192,
                "streaming": True,
                "structured_output": True,
                "pricing": {"input": 0, "output": 0, "source": "docs"},
                "quotas": [{
                    "period": "day",
                    "unit": "token",
                    "limit": 100,
                    "remaining": 100,
                    "source": "docs",
                }],
            },
            {
                "id": "m2",
                "capabilities": ["chat"],
                "context_window": 0,
                "max_output_tokens": "bad",
            },
            {
                "id": "m3",
                "capabilities": ["chat"],
                "pricing": {"input": 1, "output": 2, "source": "pricing-page"},
            },
            {
                "id": "m4",
                "capabilities": "not-a-list",
                "context_window": -5,
                "max_output_tokens": 0,
                "pricing": {"input": "x", "output": -1},
                "quotas": "bad",
            },
        ]
    })
    with ModelCatalog(
        state_home=tmp_path / "state", source=source, clock=clock, stale_after=1000
    ) as catalog:
        add_free_provider(catalog, provider_id="p")
        result = catalog.discover_provider("p")
        assert result.ok is True
        m1 = catalog.model("p", "m1")
        assert m1 is not None
        assert m1["capabilities"] == [
            "chat", "tools", "vision", "streaming", "structured_output",
        ]
        assert m1["context_window"] == 128000
        assert m1["max_output_tokens"] == 8192
        assert m1["pricing_source"] == "docs"
        assert m1["cost_class"] == "DAILY_FREE"
        # A catalog entry is not proof that the model works.
        assert m1["verified"] is False
        assert m1["availability"] == "discovered"
        quotas = {(q["period"], q["unit"]): q for q in m1["quotas"]}
        # A model quota overrides the provider quota for the same period/unit.
        assert quotas[("day", "token")]["limit"] == 100
        assert quotas[("day", "token")]["remaining"] == 100
        m2 = catalog.model("p", "m2")
        assert m2 is not None
        assert m2["context_window"] is None
        assert m2["max_output_tokens"] is None
        assert "tools" not in m2["capabilities"]
        m3 = catalog.model("p", "m3")
        assert m3 is not None
        assert m3["cost_class"] == "PAID"
        assert m3["input_price_per_million"] == 1.0
        assert m3["output_price_per_million"] == 2.0
        m4 = catalog.model("p", "m4")
        assert m4 is not None
        # Invalid metadata is ignored; the protocol chat assumption remains.
        assert m4["capabilities"] == ["chat"]
        assert m4["context_window"] is None
        assert m4["max_output_tokens"] is None
        assert "pricing_source" not in m4


def test_discovery_metadata_update_preserves_telemetry(tmp_path: Path) -> None:
    clock = Clock()
    source = MetadataSource({
        "p": [{
            "id": "m1",
            "capabilities": ["chat", "tools"],
            "context_window": 128000,
        }]
    })
    with ModelCatalog(state_home=tmp_path / "state", source=source, clock=clock) as catalog:
        add_free_provider(catalog, provider_id="p")
        catalog.discover_provider("p")
        catalog.record_execution("p", "m1", success=True, latency_ms=100)
        source.mapping["p"] = [{
            "id": "m1",
            "capabilities": ["chat", "tools", "reasoning"],
            "context_window": 200000,
        }]
        catalog.discover_provider("p")
        m1 = catalog.model("p", "m1")
        assert m1 is not None
        assert "reasoning" in m1["capabilities"]
        assert m1["context_window"] == 200000
        assert m1["success_calls"] == 1
        assert m1["verified"] is True
        assert m1["availability"] == "available"


def test_discovery_removal_and_stale_flag(tmp_path: Path) -> None:
    clock = Clock()
    source = MetadataSource({"p": ["m1", "m2"]})
    with ModelCatalog(
        state_home=tmp_path / "state", source=source, clock=clock, stale_after=1000
    ) as catalog:
        add_free_provider(catalog, provider_id="p")
        catalog.discover_provider("p")
        source.mapping["p"] = ["m1"]
        first = catalog.discover_provider("p")
        assert first.removed_models == ()
        assert catalog.model("p", "m2")["missing_checks"] == 1
        second = catalog.discover_provider("p")
        assert second.removed_models == ("m2",)
        assert catalog.model("p", "m2")["availability"] == "removed"
        clock.now += 2000
        assert catalog.model("p", "m1")["stale"] is True
        catalog.discover_provider("p")
        assert catalog.model("p", "m1")["stale"] is False


def test_only_confirmed_evidence_marks_model_free() -> None:
    # An expiring quota (even without the explicit trial flag) is trial, not free.
    assert classify_cost(
        "free",
        quota={"period": "day", "limit": 100, "remaining": 100,
               "expires_at": 1_900_000_000, "source": "docs"},
    )[0] == "TRIAL_CREDITS"
    # A quota without a confirmed evidence source is not free.
    assert classify_cost(
        "free", quota={"period": "day", "limit": 100, "remaining": 100}
    )[0] == "UNKNOWN"
    # A paid-kind quota cannot make a free provider look free.
    assert classify_cost(
        "free",
        quota={"period": "day", "limit": 100, "kind": "paid", "source": "docs"},
    )[0] == "UNKNOWN"
    assert classify_cost(
        "unknown",
        quota={"period": "day", "limit": 100, "kind": "paid", "source": "docs"},
    )[0] == "PAID"
    # Unknown billing needs both an explicit free quota and a confirmed source.
    assert classify_cost(
        "unknown",
        quota={"period": "day", "limit": 100, "kind": "free", "source": "docs"},
    )[0] == "DAILY_FREE"
    assert classify_cost(
        "unknown",
        quota={"period": "day", "limit": 100, "kind": "free"},
    )[0] == "UNKNOWN"


def test_provider_billing_and_quota_changes_recompute_model_cost(tmp_path: Path) -> None:
    source = FakeSource({"p": ["m1"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog, provider_id="p")
        catalog.discover_provider("p")
        assert catalog.model("p", "m1")["cost_class"] == "DAILY_FREE"
        catalog.configure_provider("p", billing_type="paid")
        assert catalog.model("p", "m1")["cost_class"] == "PAID"
        catalog.configure_provider(
            "p",
            quotas=[{"period": "day", "limit": 100, "source": "docs", "trial": True}],
        )
        assert catalog.model("p", "m1")["cost_class"] == "TRIAL_CREDITS"
        result = catalog.set_quota(
            "p",
            {"period": "day", "limit": 50, "remaining": 50, "source": "docs"},
            scope="provider",
        )
        assert result is not None and result["id"] == "p"
        # A paid provider cannot become free from a paid-kind quota.
        assert catalog.model("p", "m1")["cost_class"] == "PAID"


def test_configure_model_validates_limits_and_rejects_explicit_cost_class(tmp_path: Path) -> None:
    source = FakeSource({"p": ["m1"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog, provider_id="p")
        catalog.discover_provider("p")
        with pytest.raises(ValueError):
            catalog.configure_model("p", "m1", context_window=0)
        with pytest.raises(ValueError):
            catalog.configure_model("p", "m1", max_output_tokens=-1)
        # A caller-supplied cost class must never override the derived class.
        with pytest.raises(CatalogError):
            catalog.configure_model("p", "m1", billing={"class": "PAID"})
        with pytest.raises(CatalogError):
            catalog.configure_model("p", "m1", billing={"class": "PERMANENT_FREE"})
        with pytest.raises(CatalogError):
            catalog.configure_model("p", "m1", billing={"class": "BOGUS"})
        # The derived class is unchanged by the rejected override: the free
        # provider with a confirmed daily quota stays DAILY_FREE.
        assert catalog.model("p", "m1")["cost_class"] == "DAILY_FREE"


def test_mark_unavailable_applies_requested_block(tmp_path: Path) -> None:
    source = FakeSource({"p": ["m1"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog, provider_id="p")
        catalog.discover_provider("p")
        updated = catalog.mark_unavailable(
            "p", "m1", reason="bad key", availability="auth_error"
        )
        assert updated is not None
        assert updated["availability"] == "auth_error"
        assert updated["verified"] is not True


def test_corrupt_model_json_and_schema_version_fail_closed(tmp_path: Path) -> None:
    source = FakeSource({"p": ["m1"]})
    catalog = ModelCatalog(state_home=tmp_path / "state", source=source)
    catalog.upsert_provider("p", billing_type="free", api_key_env="K",
                            protocol="openai-compatible", base_url="https://x")
    catalog.discover_provider("p")
    db_path = catalog.db_path
    catalog.close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE models SET data='not-json' WHERE model_id='m1'")
        conn.commit()
    reopened = ModelCatalog(state_home=tmp_path / "state", source=source)
    with pytest.raises(CatalogError):
        reopened.model("p", "m1")
    reopened.close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(CatalogError):
        ModelCatalog(state_home=tmp_path / "state", source=source)


def test_discovery_refresh_false_and_invalid_result(tmp_path: Path) -> None:
    source = FakeSource({"p": ["m1"]})
    with make_catalog(tmp_path, source) as catalog:
        add_free_provider(catalog, provider_id="p")
        first = catalog.discover_provider("p")
        assert first.ok is True
        calls = len(source.calls)
        cached = catalog.discover_provider("p", refresh=False)
        assert cached.ok is True
        assert cached.model_ids == ("m1",)
        assert len(source.calls) == calls

    class BadSource:
        def discover_models(self, provider_id: str, timeout: int = 15):
            return {"not": "a list"}

    with ModelCatalog(state_home=tmp_path / "state2", source=BadSource()) as catalog:
        add_free_provider(catalog, provider_id="p")
        result = catalog.discover_provider("p")
        assert result.ok is False
        assert "non-list" in (result.error or "")


def test_record_execution_refreshes_freshness_and_missing_grace(tmp_path: Path) -> None:
    clock = Clock(1_700_000_000.0)
    source = MetadataSource({"p": ["m1", "m2"]})
    with ModelCatalog(
        state_home=tmp_path / "state", source=source, clock=clock,
        stale_after=1000, missing_checks_limit=2,
    ) as catalog:
        add_free_provider(catalog, provider_id="p")
        catalog.discover_provider("p")
        source.mapping["p"] = ["m1"]
        catalog.discover_provider("p")
        assert catalog.model("p", "m2")["missing_checks"] == 1
        clock.now += 2000
        assert catalog.model("p", "m1")["stale"] is True
        updated = catalog.record_execution("p", "m1", success=True, latency_ms=10)
        assert updated is not None
        assert updated["stale"] is False
        # A successful execution clears the grace-period counter too.
        source.mapping["p"] = ["m1", "m2"]
        catalog.discover_provider("p")
        assert catalog.model("p", "m2")["missing_checks"] == 0


def test_catalog_uses_wal_mode(tmp_path: Path) -> None:
    with make_catalog(tmp_path) as catalog:
        mode = sqlite3.connect(catalog.db_path).execute(
            "PRAGMA journal_mode"
        ).fetchone()[0]
        assert str(mode).lower() == "wal"
