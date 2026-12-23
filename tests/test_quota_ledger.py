from __future__ import annotations

import threading
from pathlib import Path

import pytest

from ai_team.quota_ledger import (
    ConcurrencyExceeded,
    QuotaBucket,
    QuotaExhausted,
    QuotaLedger,
)


def bucket(limit: int, remaining: int | None = None) -> QuotaBucket:
    return QuotaBucket(
        period="day",
        unit="token",
        limit=limit,
        remaining=limit if remaining is None else remaining,
        reset_at=None,
        source="test",
    )


def test_reservations_are_atomic_and_fail_closed(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1300)]
    first = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=600, quotas=quotas, concurrency_limit=4,
    )
    second = ledger.reserve(
        agent_id="a2", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=600, quotas=quotas, concurrency_limit=4,
    )
    assert first.id != second.id
    with pytest.raises(QuotaExhausted):
        ledger.reserve(
            agent_id="a3", provider_id="p", model_id="m", api_key_env="K",
            planned_tokens=600, quotas=quotas, concurrency_limit=4,
        )
    quotas_after = ledger.current_quotas("p", "m", "K")
    assert quotas_after[0].remaining == 100
    ledger.finish(first.id, success=True, actual_tokens=600)
    # The second reservation still holds its 600 tokens.
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 100


def test_uncertain_outcome_holds_quota_until_operator_release(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    reservation = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=400, quotas=quotas, concurrency_limit=2,
    )
    ledger.finish(
        reservation.id, success=False, error_code="uncertain_result", uncertain=True
    )
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 600
    assert ledger.snapshot()["reservations"][0]["state"] == "uncertain"
    ledger.release_uncertain(reservation.id)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000


def test_concurrency_limit_is_per_provider_key(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(10_000)]
    first = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m1", api_key_env="K",
        planned_tokens=10, quotas=quotas, concurrency_limit=1,
    )
    with pytest.raises(ConcurrencyExceeded):
        ledger.reserve(
            agent_id="a2", provider_id="p", model_id="m2", api_key_env="K",
            planned_tokens=10, quotas=quotas, concurrency_limit=1,
        )
    ledger.finish(first.id, success=True, actual_tokens=10)
    second = ledger.reserve(
        agent_id="a2", provider_id="p", model_id="m2", api_key_env="K",
        planned_tokens=10, quotas=quotas, concurrency_limit=1,
    )
    assert second.id != first.id


def test_restart_keeps_quotas_and_usage(tmp_path: Path) -> None:
    state = tmp_path / "ledger"
    ledger = QuotaLedger(state_home=state)
    reservation = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=300, quotas=[bucket(1000)], concurrency_limit=2,
    )
    ledger.finish(reservation.id, success=True, actual_tokens=300, cost_usd=0.01)
    reopened = QuotaLedger(state_home=state)
    assert reopened.current_quotas("p", "m", "K")[0].remaining == 700
    usage = reopened.snapshot()["usage"]
    assert len(usage) == 1
    assert usage[0]["total_tokens"] == 300
    assert usage[0]["cost_usd"] == 0.01


def test_concurrent_researchers_never_exceed_limit(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    results: list[str] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=5)
            reservation = ledger.reserve(
                agent_id=f"a{index}", provider_id="p", model_id="m",
                api_key_env="K", planned_tokens=200, quotas=quotas,
                concurrency_limit=8,
            )
            ledger.finish(reservation.id, success=True, actual_tokens=200)
            results.append(f"a{index}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    unexpected = [exc for exc in errors if not isinstance(exc, QuotaExhausted)]
    assert not unexpected
    # Five reservations of 200 fit exactly; the other three must fail closed.
    assert len(results) == 5
    assert sum(isinstance(exc, QuotaExhausted) for exc in errors) == 3
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 0
