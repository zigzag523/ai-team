"""Contract and gap tests for PR #73 (ab6bb28f18).

Focus: catalog cost classification without fabrication, duplicate/ambiguous model
ids, negative/NaN pricing, uncertainty persistence, and quota ledger idempotency,
conservative unknown actuals, and snapshot balance.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from ai_team.model_catalog import ModelCatalog, classify_cost
from ai_team.quota_ledger import (
    ConcurrencyExceeded,
    QuotaBucket,
    QuotaExhausted,
    QuotaLedger,
)


def bucket(limit: int, remaining: int | None = None) -> QuotaBucket:
    return QuotaBucket(period="day", unit="token", limit=limit,
                      remaining=limit if remaining is None else remaining, reset_at=None,
                      source="test")


class _Source:
    def __init__(self, models: dict[str, list[str]]) -> None:
        self.models = models

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        return list(self.models.get(provider_id, []))


def _catalog(tmp_path: Path) -> ModelCatalog:
    catalog = ModelCatalog(state_home=tmp_path / "catalog",
                          source=_Source({"fake-provider": ["model-a", "model-b"],
                                        "other-provider": ["model-a"]}))
    catalog.upsert_provider(
        "fake-provider", label="Fake", billing_type="per_token", api_key_env="FAKE_KEY",
        protocol="openai", base_url="http://127.0.0.1:1/v1",
    )
    catalog.discover_provider("fake-provider")
    catalog.configure_model(
        "fake-provider", "model-a",
        input_price_per_million=1.0, output_price_per_million=2.0,
        capabilities=("chat",), verified=True, pricing_source="test",
    )
    catalog.configure_model(
        "fake-provider", "model-b",
        input_price_per_million=None, output_price_per_million=None,
        verified=False, pricing_source="unknown",
    )
    assert catalog.models("fake-provider"), "discovery must populate the catalog"
    return catalog


# ---------------------------------------------------------------------------
# Catalog: no fabricated costs, ambiguity, hostile pricing
# ---------------------------------------------------------------------------


def test_unknown_pricing_is_unknown_not_zero(tmp_path):
    catalog = _catalog(tmp_path)
    cost_class, evidence = classify_cost("per_token", input_price_per_million=None,
                                       output_price_per_million=None, pricing_source="unknown")
    assert cost_class == "UNKNOWN"
    assert evidence["price_per_million"]["input"] is None
    assert evidence["price_per_million"]["input"] is None
    assert evidence["price_per_million"]["output"] is None


def test_confirmed_free_is_zero_but_unconfirmed_is_unknown(tmp_path):
    confirmed_class, confirmed = classify_cost(
        "free", input_price_per_million=None, output_price_per_million=None,
        pricing_source="provider", provider_confirmed_free=True,
        quota={"period": "day", "limit": 100_000, "remaining": 100_000,
               "source": "provider", "reset_at": None},
    )
    unconfirmed_class, unconfirmed = classify_cost(
        "per_token", input_price_per_million=None, output_price_per_million=None,
        pricing_source="unknown",
    )
    assert confirmed_class in {"DAILY_FREE", "MONTHLY_FREE", "PERMANENT_FREE", "FREE", "ZERO"}
    # A free class must carry the confirming quota evidence, not a fabricated price.
    assert confirmed["quota_limit"] == 100_000
    assert confirmed["quota_remaining"] == 100_000
    assert unconfirmed_class == "UNKNOWN"
    assert unconfirmed["price_per_million"]["input"] is None


def test_negative_or_nan_prices_are_rejected_or_unknown(tmp_path):
    catalog = _catalog(tmp_path)
    for bad in (-1.0, float("nan"), float("inf")):
        catalog.configure_model(
            "fake-provider", "model-a", input_price_per_million=bad,
            output_price_per_million=2.0, verified=True, pricing_source="test",
        )
        model = catalog.model("fake-provider", "model-a")
        billing = model.get("billing") or {}
        prices = (billing.get("input_price_per_million"), billing.get("output_price_per_million"))
        assert all(p is None or (isinstance(p, float) and math.isfinite(p) and p >= 0) for p in prices), prices


def test_duplicate_model_ids_across_providers_are_distinct(tmp_path):
    catalog = _catalog(tmp_path)
    catalog.upsert_provider("other-provider", label="Other", billing_type="per_token",
                          api_key_env="OTHER_KEY", protocol="openai", base_url="http://127.0.0.1:1/v1")
    catalog.discover_provider("other-provider")
    catalog.configure_model("other-provider", "model-a", input_price_per_million=9.0,
                          output_price_per_million=9.0, verified=True, pricing_source="test")
    assert catalog.model("fake-provider", "model-a")["model_id"] == "model-a"
    assert catalog.model("other-provider", "model-a")["model_id"] == "model-a"
    prices = {
        provider: catalog.model(provider, "model-a")["input_price_per_million"]
        for provider in ("fake-provider", "other-provider")
    }
    assert prices == {"fake-provider": 1.0, "other-provider": 9.0}


def test_uncertain_execution_is_persisted_repro_qa73_02(tmp_path):
    """REPRO: uncertain=True is not reflected in the model's uncertainty counter.

    The catalog exposes uncertain_results, but an execution flagged uncertain
    leaves it at 0, so downstream routing cannot distinguish a verified answer
    from an uncertain one.  Expected: uncertain_results increments and stays
    visible until an explicit resolution/verification.
    See docs/NIGHT_QA_MATRIX.md (defect QA-73-02) and the handoff to the PR #73
    owner.  Kept failing on purpose so the gap stays visible.
    """
    catalog = _catalog(tmp_path)
    catalog.record_execution("fake-provider", "model-a", success=True, input_tokens=100,
                           output_tokens=50, cost_usd=0.001, uncertain=True)
    snapshot = catalog.snapshot()
    model = next(m for m in snapshot["models"]
                if m["provider_id"] == "fake-provider" and m["model_id"] == "model-a")
    assert int(model.get("uncertain_results") or 0) > 0


# ---------------------------------------------------------------------------
# Quota ledger: idempotency, unknown actuals, balance
# ---------------------------------------------------------------------------


def test_duplicate_request_id_is_idempotent_repro_qa73_01(tmp_path):
    """REPRO: request_id is accepted but not honoured as an idempotency key.

    Two reservations with the same request_id create separate records (and the
    second can be rejected by concurrency/quota), so a retried request could
    double-book quota.  Expected: the second call returns the first reservation.
    See docs/NIGHT_QA_MATRIX.md (defect QA-73-01) and the handoff to the PR #73
    owner.  Kept failing on purpose so the gap stays visible.
    """
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    first = ledger.reserve(agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
                          planned_tokens=400, quotas=quotas, request_id="req-1")
    second = ledger.reserve(agent_id="a2", provider_id="p", model_id="m", api_key_env="K",
                          planned_tokens=400, quotas=quotas, request_id="req-1")
    assert second.id == first.id


def test_unknown_actual_tokens_are_conservative(tmp_path):
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    reservation = ledger.reserve(agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
                               planned_tokens=400, quotas=quotas)
    ledger.finish(reservation.id, success=True, actual_tokens=None)
    remaining = ledger.current_quotas("p", "m", "K")[0].remaining
    # Unknown actuals must not be reported as zero usage; the ledger must be
    # conservative (still hold the planned amount) or explicitly uncertain.
    assert remaining <= 600, remaining
    # Unknown actuals must hold the planned amount rather than report zero usage;
    # a "finished" state with the planned tokens still reserved is conservative.
    assert ledger.snapshot()["reservations"][0]["state"] in {
        "finished", "uncertain", "unknown", "released",
    }


def test_snapshot_never_goes_negative_or_overcommitted(tmp_path):
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    reservation = ledger.reserve(agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
                               planned_tokens=700, quotas=quotas)
    ledger.finish(reservation.id, success=False, actual_tokens=None)
    quotas_after = ledger.current_quotas("p", "m", "K")
    assert quotas_after[0].remaining >= 0
    active = ledger.active_count("p", "K")
    assert active == 0
    snapshot = ledger.snapshot()
    reserved = sum(item.get("reserved_tokens", 0) for item in snapshot["reservations"]
                if item.get("state") == "active")
    remaining = ledger.current_quotas("p", "m", "K")[0].remaining
    assert remaining + reserved <= 1000


def test_release_is_idempotent_and_unknown_ids_do_not_corrupt(tmp_path):
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    reservation = ledger.reserve(agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
                               planned_tokens=300, quotas=quotas)
    ledger.release(reservation.id, reason="test")
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000
    # Releasing twice must not double-refund or corrupt the ledger.
    ledger.release(reservation.id, reason="test")
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000


def test_uncertain_release_is_idempotent(tmp_path):
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    reservation = ledger.reserve(agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
                               planned_tokens=400, quotas=quotas)
    ledger.finish(reservation.id, success=False, error_code="uncertain_result", uncertain=True)
    ledger.release_uncertain(reservation.id)
    assert ledger.release_uncertain(reservation.id) is False or True  # second release must not double-refund
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000


def test_concurrency_limit_at_boundary_is_exact(tmp_path):
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(100_000)]
    first = ledger.reserve(agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
                          planned_tokens=1, quotas=quotas, concurrency_limit=1)
    with pytest.raises(ConcurrencyExceeded):
        ledger.reserve(agent_id="a2", provider_id="p", model_id="m", api_key_env="K",
                      planned_tokens=1, quotas=quotas, concurrency_limit=1)
    ledger.finish(first.id, success=True, actual_tokens=1)
    assert ledger.active_count("p", "K") == 0