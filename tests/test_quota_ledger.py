from __future__ import annotations

import multiprocessing
import sqlite3
import threading
from pathlib import Path

import pytest

from ai_team.quota_ledger import (
    ConcurrencyExceeded,
    QuotaBucket,
    QuotaError,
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


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_wal_and_schema_version_fail_closed(tmp_path: Path) -> None:
    state = tmp_path / "ledger"
    ledger = QuotaLedger(state_home=state)
    try:
        mode = sqlite3.connect(ledger.db_path).execute(
            "PRAGMA journal_mode"
        ).fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        ledger.close()
    with sqlite3.connect(ledger.db_path) as conn:
        conn.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(QuotaError):
        QuotaLedger(state_home=state)


def test_corrupt_ledger_file_fails_closed(tmp_path: Path) -> None:
    state = tmp_path / "bad"
    db_dir = state / "ai-team" / "model-manager"
    db_dir.mkdir(parents=True, exist_ok=True)
    (db_dir / "quota.sqlite3").write_bytes(b"not a sqlite database")
    with pytest.raises(QuotaError):
        QuotaLedger(state_home=state)


def test_lease_expiry_refunds_only_never_sent_reservations(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    ledger = QuotaLedger(state_home=tmp_path / "ledger", clock=clock, lease_seconds=100)
    quotas = [bucket(1000)]
    never_sent = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=100, quotas=quotas, concurrency_limit=4,
    )
    sent = ledger.reserve(
        agent_id="a2", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=100, quotas=quotas, concurrency_limit=4,
    )
    ledger.mark_active(sent.id)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 800
    clock.now = 1200.0
    assert ledger.reclaim_expired() == 2
    snap = ledger.snapshot()
    states = {r["id"]: r["state"] for r in snap["reservations"]}
    assert states[never_sent.id] == "expired"
    assert states[sent.id] == "uncertain"
    # The never-sent reservation was refunded; the possibly-sent one holds quota.
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 900
    assert snap["uncertain_reservations"] == 1
    uncertain_usage = [u for u in snap["usage"] if u["status"] == "uncertain"]
    assert len(uncertain_usage) == 1
    assert uncertain_usage[0]["reservation_id"] == sent.id
    ledger.release_uncertain(sent.id)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000


def test_uncertain_reservation_cannot_be_released_accidentally(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    reservation = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=400, quotas=quotas, concurrency_limit=2,
    )
    ledger.mark_active(reservation.id)
    ledger.finish(reservation.id, success=False, error_code="timeout", uncertain=True)
    with pytest.raises(QuotaError):
        ledger.release(reservation.id)
    with pytest.raises(QuotaError):
        ledger.finish(reservation.id, success=False, error_code="late", uncertain=False)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 600
    ledger.release_uncertain(reservation.id)
    ledger.release_uncertain(reservation.id)  # idempotent
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000
    assert len(ledger.snapshot()["usage"]) == 1


def test_mark_active_rejects_expired_lease(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    ledger = QuotaLedger(state_home=tmp_path / "ledger", clock=clock, lease_seconds=10)
    reservation = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=200, quotas=[bucket(1000)], concurrency_limit=2,
    )
    clock.now = 1020.0
    with pytest.raises(QuotaError):
        ledger.mark_active(reservation.id)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 1000
    states = {r["id"]: r["state"] for r in ledger.snapshot()["reservations"]}
    assert states[reservation.id] == "expired"


def test_reset_window_refill_is_persisted_once(tmp_path: Path) -> None:
    clock = FakeClock(1000.0)
    ledger = QuotaLedger(state_home=tmp_path / "ledger", clock=clock)
    quota = QuotaBucket(
        period="day", unit="token", limit=100, remaining=100,
        reset_at=1010.0, source="test",
    )
    first = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=60, quotas=[quota], concurrency_limit=4,
    )
    ledger.finish(first.id, success=True, actual_tokens=40)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 60
    clock.now = 1020.0
    second = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=80, quotas=[quota], concurrency_limit=4,
    )
    assert second.id != first.id
    after = ledger.current_quotas("p", "m", "K")[0]
    assert after.remaining == 20
    assert after.reset_at is not None and after.reset_at > clock.now
    with pytest.raises(QuotaExhausted):
        ledger.reserve(
            agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
            planned_tokens=30, quotas=[quota], concurrency_limit=4,
        )


def test_finish_handles_partial_extra_and_unknown_usage(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    first = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=300, quotas=quotas, concurrency_limit=4,
    )
    ledger.finish(
        first.id, success=True, actual_tokens=100, input_tokens=60,
        output_tokens=40, cost_usd=0.01,
    )
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 900
    second = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=300, quotas=quotas, concurrency_limit=4,
    )
    ledger.finish(second.id, success=True, actual_tokens=450)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 450
    third = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=100, quotas=quotas, concurrency_limit=4,
    )
    ledger.finish(third.id, success=True, actual_tokens=None)
    # Unknown usage keeps the full planned reservation consumed.
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 350
    usage = ledger.snapshot()["usage"]
    by_reservation = {row["reservation_id"]: row for row in usage}
    assert by_reservation[first.id]["input_tokens"] == 60
    assert by_reservation[first.id]["output_tokens"] == 40
    assert by_reservation[first.id]["total_tokens"] == 100
    assert by_reservation[second.id]["total_tokens"] == 450
    assert by_reservation[third.id]["total_tokens"] is None
    assert by_reservation[third.id]["status"] == "success"


def test_duplicate_settlement_is_rejected_without_double_accounting(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    reservation = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=200, quotas=[bucket(1000)], concurrency_limit=2,
    )
    ledger.finish(reservation.id, success=True, actual_tokens=100, cost_usd=0.02)
    with pytest.raises(QuotaError):
        ledger.finish(reservation.id, success=True, actual_tokens=100, cost_usd=0.02)
    ledger.release(reservation.id, reason="late")
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 900
    assert len(ledger.snapshot()["usage"]) == 1


def test_invalid_bucket_and_limits_are_rejected(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    with pytest.raises(ValueError):
        ledger.reserve(
            agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
            planned_tokens=10,
            quotas=[QuotaBucket("day", "token", -1, -1)],
            concurrency_limit=1,
        )
    with pytest.raises(ValueError):
        ledger.reserve(
            agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
            planned_tokens=0, quotas=[bucket(100)], concurrency_limit=1,
        )
    with pytest.raises(ValueError):
        ledger.reserve(
            agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
            planned_tokens=10, quotas=[bucket(100)], concurrency_limit=0,
        )


def _race_worker(state: str, start, queue, index: int) -> None:
    from ai_team.quota_ledger import QuotaBucket, QuotaExhausted, QuotaLedger

    ledger = QuotaLedger(state_home=state)
    try:
        start.wait(timeout=10)
        try:
            reservation = ledger.reserve(
                agent_id=f"a{index}", provider_id="p", model_id="m",
                api_key_env="K", planned_tokens=200,
                quotas=[QuotaBucket("day", "token", 1000, 1000, None, "test")],
                concurrency_limit=10,
            )
            ledger.finish(reservation.id, success=True, actual_tokens=200)
            queue.put("ok")
        except QuotaExhausted:
            queue.put("exhausted")
        except BaseException as exc:  # pragma: no cover - surfaced in assertions
            queue.put(f"error:{type(exc).__name__}:{exc}")
    finally:
        ledger.close()


def test_process_race_never_double_spends_shared_quota(tmp_path: Path) -> None:
    try:
        ctx = multiprocessing.get_context("fork")
    except ValueError:  # pragma: no cover
        pytest.skip("fork multiprocessing unavailable")
    state = str(tmp_path / "ledger")
    start = ctx.Event()
    queue = ctx.Queue()
    processes = [
        ctx.Process(target=_race_worker, args=(state, start, queue, index))
        for index in range(4)
    ]
    for process in processes:
        process.start()
    start.set()
    for process in processes:
        process.join(timeout=15)
        assert process.exitcode == 0
    results = [queue.get(timeout=5) for _ in processes]
    assert results.count("ok") == 4
    # A fifth concurrent-ish process cannot exceed the shared 1000-token quota.
    ledger = QuotaLedger(state_home=state)
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 200
    with pytest.raises(QuotaExhausted):
        ledger.reserve(
            agent_id="a5", provider_id="p", model_id="m", api_key_env="K",
            planned_tokens=300,
            quotas=[QuotaBucket("day", "token", 1000, 1000, None, "test")],
            concurrency_limit=10,
        )
    assert ledger.current_quotas("p", "m", "K")[0].remaining == 200


def test_shared_provider_quota_is_shared_across_models_on_same_key(tmp_path: Path) -> None:
    ledger = QuotaLedger(state_home=tmp_path / "ledger")
    quotas = [bucket(1000)]
    first = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m1", api_key_env="K",
        planned_tokens=600, quotas=quotas, concurrency_limit=5,
    )
    with pytest.raises(QuotaExhausted):
        ledger.reserve(
            agent_id="a2", provider_id="p", model_id="m2", api_key_env="K",
            planned_tokens=600, quotas=quotas, concurrency_limit=5,
        )
    assert ledger.current_quotas("p", "m1", "K")[0].remaining == 400
    assert ledger.current_quotas("p", "m2", "K")[0].remaining == 400
    ledger.finish(first.id, success=True, actual_tokens=200)
    assert ledger.current_quotas("p", "m2", "K")[0].remaining == 800
    # Model-scoped buckets remain independent.
    model_quota = QuotaBucket("day", "token", 1000, 1000, None, "test", "model")
    m1 = ledger.reserve(
        agent_id="a1", provider_id="q", model_id="m1", api_key_env="K2",
        planned_tokens=600, quotas=[model_quota], concurrency_limit=5,
    )
    m2 = ledger.reserve(
        agent_id="a2", provider_id="q", model_id="m2", api_key_env="K2",
        planned_tokens=600, quotas=[model_quota], concurrency_limit=5,
    )
    assert m1.id != m2.id
    assert ledger.current_quotas("q", "m1", "K2")[0].remaining == 400
    assert ledger.current_quotas("q", "m2", "K2")[0].remaining == 400


def test_reopen_reclaims_crash_leftovers(tmp_path: Path) -> None:
    state = tmp_path / "ledger"
    clock = FakeClock(1000.0)
    ledger = QuotaLedger(state_home=state, clock=clock, lease_seconds=100)
    never_sent = ledger.reserve(
        agent_id="a1", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=100, quotas=[bucket(1000)], concurrency_limit=4,
    )
    sent = ledger.reserve(
        agent_id="a2", provider_id="p", model_id="m", api_key_env="K",
        planned_tokens=100, quotas=[bucket(1000)], concurrency_limit=4,
    )
    ledger.mark_active(sent.id)
    ledger.close()
    reopened = QuotaLedger(
        state_home=state, clock=FakeClock(1200.0), lease_seconds=100
    )
    snap = reopened.snapshot()
    states = {row["id"]: row["state"] for row in snap["reservations"]}
    assert states[never_sent.id] == "expired"
    assert states[sent.id] == "uncertain"
    assert reopened.current_quotas("p", "m", "K")[0].remaining == 900
    reopened.release_uncertain(sent.id)
    assert reopened.current_quotas("p", "m", "K")[0].remaining == 1000
