from __future__ import annotations

from pathlib import Path

from ai_team.model_catalog import ModelCatalog


class FakeRegistry:
    def __init__(self, results: dict[str, list[str]] | None = None) -> None:
        self.results = results or {}

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        return list(self.results.get(provider_id, []))


class FailingRegistry:
    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        raise TimeoutError("mock network failure")


def _model(catalog: ModelCatalog, provider_id: str, model_id: str):
    for model in catalog.models(include_removed=True):
        if model["provider_id"] == provider_id and model["model_id"] == model_id:
            return model
    return None


def make_catalog(
    tmp_path: Path, registry, *, missing_checks_limit: int = 2
) -> ModelCatalog:
    catalog = ModelCatalog(
        state_home=tmp_path / "state", registry=registry,
        missing_checks_limit=missing_checks_limit,
    )
    catalog.upsert_provider(
        "p",
        label="Mock P",
        billing_type="free",
        api_key_env="P_KEY",
        protocol="openai-compatible",
        base_url="https://p.invalid/v1",
        enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 1000,
                 "remaining": 1000, "source": "test"}],
    )
    return catalog


def test_registry_path_discovers_models_and_updates_status(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path, FakeRegistry({"p": ["m1", "m2"]}))
    result = catalog.discover_provider("p")
    assert result.ok is True
    assert set(result.model_ids) == {"m1", "m2"}
    assert catalog.counts().models == 2
    provider = catalog.provider_record("p")
    assert provider["last_status"] == "ok"
    assert provider["last_checked_at"] is not None
    for model_id in ("m1", "m2"):
        model = catalog.model("p", model_id)
        assert model is not None
        assert model["availability"] == "discovered"
        assert model["verified"] is not True
        assert model["last_checked_at"] is not None


def test_registry_missing_models_are_marked_removed(tmp_path: Path) -> None:
    registry = FakeRegistry({"p": ["m1", "m2"]})
    catalog = make_catalog(tmp_path, registry, missing_checks_limit=1)
    catalog.discover_provider("p")
    registry.results["p"] = ["m1"]
    result = catalog.discover_provider("p")
    assert result.ok is True
    assert "m2" in result.removed_models
    assert _model(catalog, "p", "m2")["removed_at"] is not None
    assert catalog.counts().removed_models == 1
    assert catalog.counts().models == 2  # removed rows remain visible
    assert catalog.counts().available_models == 0
    assert _model(catalog, "p", "m1") is not None


def test_registry_missing_models_use_grace_period(tmp_path: Path) -> None:
    registry = FakeRegistry({"p": ["m1", "m2"]})
    catalog = make_catalog(tmp_path, registry)
    catalog.discover_provider("p")
    registry.results["p"] = ["m1"]
    result = catalog.discover_provider("p")
    assert result.ok is True
    assert result.removed_models == ()
    model = _model(catalog, "p", "m2")
    assert model is not None and model["removed_at"] is None
    assert model["missing_checks"] == 1
    result = catalog.discover_provider("p")
    assert "m2" in result.removed_models
    assert catalog.counts().removed_models == 1


def test_discovery_failure_keeps_models_and_marks_provider_error(tmp_path: Path) -> None:
    catalog = make_catalog(tmp_path, FakeRegistry({"p": ["m1"]}))
    catalog.discover_provider("p")
    catalog.registry = FailingRegistry()
    result = catalog.discover_provider("p")
    assert result.ok is False
    assert "mock network failure" in (result.error or "")
    provider = catalog.provider_record("p")
    assert provider["last_status"] == "error"
    assert provider["last_error"]
    # A failed discovery must not erase known models.
    assert catalog.counts().models == 1
    assert _model(catalog, "p", "m1") is not None


def test_source_metadata_is_merged_into_catalog(tmp_path: Path) -> None:
    class MappingSource:
        def discover_models(self, provider_id: str, timeout: int = 15) -> list[dict]:
            return [
                {
                    "id": "m1",
                    "name": "Model One", "display_name": "Model One",
                    "capabilities": ["chat", "tools"],
                    "context_window": 128000,
                    "input_price_per_million": 0,
                    "output_price_per_million": 0,
                    "pricing_source": "catalog",
                }
            ]

    catalog = ModelCatalog(state_home=tmp_path / "state", source=MappingSource())
    catalog.upsert_provider(
        "p",
        label="Mock P",
        billing_type="free",
        api_key_env="P_KEY",
        protocol="openai-compatible",
        base_url="https://p.invalid/v1",
        enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 1000,
                 "remaining": 1000, "source": "test"}],
    )
    catalog.discover_provider("p")
    model = catalog.model("p", "m1")
    assert model is not None
    assert model["display_name"] == "Model One"
    assert "tools" in model["capabilities"]
    assert model["context_window"] == 128000
    assert model["pricing_source"] == "catalog"


def test_discovered_model_with_unknown_tariff_is_not_free(tmp_path: Path) -> None:
    catalog = ModelCatalog(
        state_home=tmp_path / "state",
        source=FakeRegistry({"p": ["free-model-name"]}),
    )
    catalog.upsert_provider(
        "p", label="Mock P", billing_type="unknown", api_key_env="P_KEY",
        protocol="openai-compatible", base_url="https://p.invalid/v1", enabled=True,
    )
    result = catalog.discover_provider("p")
    assert result.ok is True
    model = catalog.model("p", "free-model-name")
    assert model is not None
    assert model["cost_class"] == "UNKNOWN"
    assert model["availability"] == "discovered"
    assert model["verified"] is False


def test_disabled_provider_and_missing_credentials_do_not_discover(tmp_path: Path) -> None:
    class NoSecretResolver:
        def resolve(self, name: str):
            return ""

    class Registry(FakeRegistry):
        secret_resolver = NoSecretResolver()

    registry = Registry({"p": ["m1"]})
    catalog = make_catalog(tmp_path, registry)
    missing = catalog.discover_provider("p")
    assert missing.ok is False
    assert missing.error == "missing_credentials"
    catalog.configure_provider("p", enabled=False)
    disabled = catalog.discover_provider("p")
    assert disabled.ok is False
    assert disabled.error == "provider_disabled"


def test_discovery_metadata_cannot_claim_verified_or_available(tmp_path: Path) -> None:
    class OverOptimisticSource:
        def discover_models(self, provider_id: str, timeout: int = 15) -> list[dict]:
            return [{
                "id": "m1", "verified": True, "availability": "available",
                "capabilities": ["chat"], "capabilities_verified": True,
            }]

    catalog = ModelCatalog(
        state_home=tmp_path / "state", source=OverOptimisticSource()
    )
    catalog.upsert_provider(
        "p", label="Mock P", billing_type="free", api_key_env="P_KEY",
        protocol="openai-compatible", base_url="https://p.invalid/v1",
        enabled=True,
        quotas=[{"period": "day", "unit": "token", "limit": 1000,
                 "remaining": 1000, "source": "test"}],
    )
    result = catalog.discover_provider("p")
    assert result.ok is True
    model = catalog.model("p", "m1")
    assert model is not None
    assert model["verified"] is False
    assert model["availability"] == "discovered"
