"""Atomic quota and concurrency reservations shared by all agents.

The ledger is intentionally separate from provider billing: it is a local,
fail-closed admission control.  A reservation decrements every applicable quota
bucket and holds a concurrency slot in one SQLite transaction.  Expired
reservations (for example after a crash) are reclaimed and their quota returned,
so a killed process cannot permanently consume a free quota.

Usage is recorded separately from reservations.  The ledger never guesses a
provider's billing policy; it only enforces quota rows supplied by the catalog.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1


class QuotaError(RuntimeError):
    """Base class for quota ledger errors."""


class QuotaUnavailable(QuotaError):
    def __init__(self, reason: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.details = dict(details or {})


class QuotaExhausted(QuotaUnavailable):
    pass


class ConcurrencyExceeded(QuotaUnavailable):
    pass


@dataclass(frozen=True)
class QuotaBucket:
    period: str          # minute | hour | day | month | none | unknown
    unit: str            # token | request
    limit: int | None
    remaining: int | None
    reset_at: float | None = None
    source: str = "unknown"


@dataclass(frozen=True)
class Reservation:
    id: str
    agent_id: str | None
    provider_id: str
    model_id: str
    api_key_env: str
    planned_tokens: int
    max_tokens: int
    created_at: float
    expires_at: float
    started_at: float | None = None
    state: str = "reserved"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "agent_id": self.agent_id,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "api_key_env": self.api_key_env,
            "planned_tokens": self.planned_tokens,
            "max_tokens": self.max_tokens,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "started_at": self.started_at,
            "state": self.state,
        }


def _epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _positive_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, number)


class QuotaLedger:
    def __init__(
        self,
        *,
        state_home: Path | str | None = None,
        clock: Callable[[], float] = time.time,
        lease_seconds: float = 300,
    ) -> None:
        self.state_home = Path(
            state_home
            or __import__("os").environ.get(
                "XDG_STATE_HOME", str(Path.home() / ".local/state")
            )
        ).expanduser() / "ai-team" / "model-manager"
        self.state_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.state_home.is_symlink():
            raise QuotaError("Quota ledger directory must not be a symlink.")
        try:
            os.chmod(self.state_home, 0o700)
        except OSError:
            pass
        self.db_path = self.state_home / "quota.sqlite3"
        self._clock = clock
        self.lease_seconds = float(lease_seconds)
        self._lock = threading.RLock()
        self._conn = self._open()
        self._create_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _open(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
            str(self.db_path), timeout=10, isolation_level=None,
            check_same_thread=False,
        )
        except sqlite3.Error as exc:
            raise QuotaError("Не удалось открыть квотный учёт.") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error:
            conn.close()
            raise QuotaError("Не удалось инициализировать квотный учёт.") from None
        return conn

    def _now(self) -> float:
        try:
            return float(self._clock())
        except Exception:
            return time.time()

    def _create_schema(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS quota_state (
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            api_key_env TEXT NOT NULL,
            period TEXT NOT NULL,
            unit TEXT NOT NULL,
            quota_limit INTEGER NOT NULL,
            remaining INTEGER NOT NULL,
            reset_at REAL,
            source TEXT NOT NULL DEFAULT 'unknown',
            updated_at REAL NOT NULL,
            PRIMARY KEY (provider_id, model_id, api_key_env, period, unit)
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id TEXT PRIMARY KEY,
            agent_id TEXT,
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            api_key_env TEXT NOT NULL,
            planned_tokens INTEGER NOT NULL,
            max_tokens INTEGER NOT NULL,
            deltas TEXT NOT NULL,           -- JSON: [{period, unit, amount}]
            state TEXT NOT NULL,            -- reserved | active | finished | released | expired
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            started_at REAL,
            finished_at REAL,
            released_at REAL,
            release_reason TEXT,
            request_id TEXT
        );
        CREATE TABLE IF NOT EXISTS usage (
            id TEXT PRIMARY KEY,
            reservation_id TEXT,
            agent_id TEXT,
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            status TEXT NOT NULL,           -- success | error | uncertain
            input_tokens INTEGER,
            output_tokens INTEGER,
            total_tokens INTEGER,
            latency_ms REAL,
            error_code TEXT,
            uncertain INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL,
            created_at REAL NOT NULL,
            finished_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_reservations_active
            ON reservations(state, expires_at);
        CREATE INDEX IF NOT EXISTS idx_usage_route ON usage(provider_id, model_id, created_at);
        """
        try:
            self._conn.executescript(schema)
            with self._write_transaction() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
        except sqlite3.DatabaseError as exc:
            raise QuotaError("Квотный учёт повреждён.") from exc

    @contextmanager
    def _write_transaction(self):
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def __enter__(self) -> "QuotaLedger":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------ internals

    def _reclaim_expired_locked(self, conn: sqlite3.Connection, now: float) -> int:
        rows = conn.execute(
            "SELECT id, deltas, max_tokens FROM reservations "
            "WHERE state IN ('reserved','active') AND expires_at <= ?",
            (now,),
        ).fetchall()
        count = 0
        for row in rows:
            deltas = json.loads(row["deltas"] or "[]")
            for delta in deltas:
                self._adjust_quota(
                    conn,
                    row["provider_id"],
                    row["model_id"],
                    row["api_key_env"],
                    delta,
                    amount=int(delta.get("amount", 0)),
                )
            conn.execute(
                "UPDATE reservations SET state='expired', finished_at=?, "
                "released_at=?, release_reason='lease_expired' WHERE id=?",
                (now, now, row["id"]),
            )
            count += 1
        return count

    def _adjust_quota(
        self,
        conn: sqlite3.Connection,
        provider_id: str,
        model_id: str,
        api_key_env: str,
        delta: Mapping[str, Any],
        *,
        amount: int,
    ) -> None:
        period = str(delta.get("period") or "unknown")
        unit = str(delta.get("unit") or "token")
        row = conn.execute(
            "SELECT quota_limit, remaining FROM quota_state "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
            (provider_id, model_id, api_key_env, period, unit),
        ).fetchone()
        if row is None:
            return
        new_remaining = int(row["remaining"]) + amount
        # Never resurrect quota above the published limit on adjustment.
        new_remaining = min(new_remaining, int(row["quota_limit"]))
        conn.execute(
            "UPDATE quota_state SET remaining=?, updated_at=? "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
            (new_remaining, self._now(), provider_id, model_id, api_key_env, period, unit),
        )

    def _seed_quota(
        self,
        conn: sqlite3.Connection,
        *,
        provider_id: str,
        model_id: str,
        api_key_env: str,
        quota: QuotaBucket,
        now: float,
    ) -> int:
        """Return remaining for a bucket, seeding from catalog metadata once."""
        row = conn.execute(
            "SELECT quota_limit, remaining, reset_at FROM quota_state "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
            (provider_id, model_id, api_key_env, quota.period, quota.unit),
        ).fetchone()
        if row is not None:
            reset_at = _epoch(row["reset_at"])
            if reset_at is not None and reset_at <= now:
                # Refill to the limit after the reset window.
                remaining = int(row["quota_limit"])
            else:
                remaining = int(row["remaining"])
            return remaining
        remaining = quota.remaining if quota.remaining is not None else quota.limit
        if remaining is None or quota.limit is None:
            raise QuotaUnavailable(
                "quota has no limit/remaining",
                details={"provider_id": provider_id, "model_id": model_id,
                         "period": quota.period, "unit": quota.unit},
            )
        conn.execute(
            "INSERT INTO quota_state(provider_id, model_id, api_key_env, period, unit, "
            "quota_limit, remaining, reset_at, source, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(provider_id, model_id, api_key_env, period, unit) DO UPDATE SET "
            "quota_limit=excluded.quota_limit, remaining=excluded.remaining, "
            "reset_at=COALESCE(excluded.reset_at, quota_state.reset_at), "
            "source=excluded.source, updated_at=excluded.updated_at",
            (
                provider_id, model_id, api_key_env, quota.period, quota.unit,
                int(quota.limit), int(remaining),
                quota.reset_at, quota.source, now,
            ),
        )
        return int(remaining)

    # ----------------------------------------------------------- public API

    def reserve(
        self,
        *,
        agent_id: str | None,
        provider_id: str,
        model_id: str,
        api_key_env: str,
        planned_tokens: int,
        max_tokens: int | None = None,
        quotas: Sequence[QuotaBucket | Mapping[str, Any]] = (),
        concurrency_limit: int | None = None,
        request_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> Reservation:
        """Reserve quota and a concurrency slot atomically.

        Raises ``QuotaExhausted`` or ``ConcurrencyExceeded`` without holding a
        reservation when admission fails.  The caller must release/finish the
        reservation after the attempt.
        """
        planned = _positive_int(planned_tokens)
        if planned < 1:
            raise ValueError("planned_tokens must be >= 1")
        ceiling = _positive_int(max_tokens if max_tokens is not None else planned)
        if ceiling < planned:
            ceiling = planned
        lease = self.lease_seconds if lease_seconds is None else float(lease_seconds)
        if lease != lease or lease <= 0:
            raise ValueError("lease_seconds must be positive and finite")
        now = self._now()
        bucket_rows = [self._normalize_bucket(q) for q in quotas]
        with self._write_transaction() as conn:
            self._reclaim_expired_locked(conn, now)
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM reservations "
                "WHERE state IN ('reserved','active') AND expires_at > ? "
                "AND provider_id=? AND api_key_env=?",
                (now, provider_id, api_key_env),
            ).fetchone()["n"]
            limit = int(concurrency_limit or 1)
            if int(active) >= limit:
                raise ConcurrencyExceeded(
                    "concurrency limit reached",
                    details={"provider_id": provider_id, "model_id": model_id,
                             "active": int(active), "limit": limit},
                )
            deltas: list[dict[str, Any]] = []
            for quota in bucket_rows:
                if quota.limit is None:
                    # Unknown/unbounded quota: concurrency is the only guard.
                    continue
                remaining = self._seed_quota(
                    conn,
                    provider_id=provider_id,
                    model_id=model_id,
                    api_key_env=api_key_env,
                    quota=quota,
                    now=now,
                )
                need = planned if quota.unit == "token" else 1
                if remaining < need:
                    raise QuotaExhausted(
                        "quota exhausted",
                        details={
                            "provider_id": provider_id,
                            "model_id": model_id,
                            "period": quota.period,
                            "unit": quota.unit,
                            "remaining": remaining,
                            "needed": need,
                            "limit": quota.limit,
                        },
                    )
                conn.execute(
                    "UPDATE quota_state SET remaining=remaining-?, updated_at=? "
                    "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
                    (need, now, provider_id, model_id, api_key_env, quota.period, quota.unit),
                )
                deltas.append(
                    {"period": quota.period, "unit": quota.unit, "amount": need}
                )
            reservation_id = _new_id()
            conn.execute(
                "INSERT INTO reservations(id, agent_id, provider_id, model_id, api_key_env, "
                "planned_tokens, max_tokens, deltas, state, created_at, expires_at, request_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)",
                (
                    reservation_id, agent_id, provider_id, model_id, api_key_env,
                    planned, ceiling, json.dumps(deltas, ensure_ascii=False),
                    now, now + lease, request_id,
                ),
            )
            return Reservation(
                id=reservation_id,
                agent_id=agent_id,
                provider_id=provider_id,
                model_id=model_id,
                api_key_env=api_key_env,
                planned_tokens=planned,
                max_tokens=ceiling,
                created_at=now,
                expires_at=now + lease,
            )

    def mark_active(self, reservation_id: str) -> None:
        now = self._now()
        with self._write_transaction() as conn:
            cur = conn.execute(
                "UPDATE reservations SET state='active', started_at=? "
                "WHERE id=? AND state='reserved'",
                (now, reservation_id),
            )
            if cur.rowcount != 1:
                raise QuotaError("Reservation is not active/reserved or no longer exists.")

    def finish(
        self,
        reservation_id: str,
        *,
        success: bool,
        actual_tokens: int | None = None,
        latency_ms: float | None = None,
        error_code: str | None = None,
        uncertain: bool = False,
        cost_usd: float | None = None,
        agent_id: str | None = None,
        provider_id: str | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        """Settle a reservation and append an immutable usage row.

        Definite failures release the full reservation.  Uncertain outcomes keep
        the reservation (fail closed) until the lease expires or an operator
        resolves it; the caller must not retry the same request.
        """
        now = self._now()
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise QuotaError("Unknown reservation.")
            if row["state"] in {"finished", "released", "expired"}:
                raise QuotaError("Reservation already settled.")
            if success:
                state = "finished"
                release_reason = None
            elif uncertain:
                # Hold the reservation and the quota: the outcome is unknown,
                # so a retry/fallback could double-charge or double-execute.
                state = "uncertain"
                release_reason = "uncertain_result"
            else:
                state = "released"
                release_reason = error_code or "failed"
            deltas = json.loads(row["deltas"] or "[]")
            if success:
                actual = _positive_int(actual_tokens)
                if actual > 0:
                    # Refund unused headroom from the max reservation.
                    for delta in deltas:
                        if delta["unit"] == "token":
                            refund = max(0, int(delta["amount"]) - actual)
                            if refund:
                                self._adjust_quota(
                                    conn, row["provider_id"], row["model_id"],
                                    row["api_key_env"], delta, amount=refund,
                                )
                # For request units the single reservation is consumed.
            else:
                if not uncertain:
                    # Uncertain outcomes keep the reservation and the quota:
                    # releasing them would allow a retry/fallback to double-spend.
                    for delta in deltas:
                        self._adjust_quota(
                            conn, row["provider_id"], row["model_id"],
                            row["api_key_env"], delta, amount=int(delta["amount"]),
                        )
            usage_id = _new_id()
            conn.execute(
                "INSERT INTO usage(id, reservation_id, agent_id, provider_id, model_id, "
                "status, input_tokens, output_tokens, total_tokens, latency_ms, error_code, "
                "uncertain, cost_usd, created_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    usage_id,
                    reservation_id,
                    row["agent_id"],
                    row["provider_id"],
                    row["model_id"],
                    "uncertain" if uncertain else ("success" if success else "error"),
                    None,
                    None,
                    actual_tokens if success else None,
                    latency_ms,
                    error_code,
                    1 if uncertain else 0,
                    cost_usd,
                    float(row["created_at"]),
                    now,
                ),
            )
            conn.execute(
                "UPDATE reservations SET state=?, finished_at=?, released_at=?, "
                "release_reason=? WHERE id=?",
                (state, now, now if state != "active" else None, release_reason, reservation_id),
            )
            return {
                "reservation_id": reservation_id,
                "usage_id": usage_id,
                "state": state,
                "release_reason": release_reason,
            }

    def release(self, reservation_id: str, *, reason: str = "released") -> None:
        now = self._now()
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None or row["state"] in {"finished", "released", "expired"}:
                return
            if row["state"] == "active" and row["finished_at"] is None:
                # Explicitly released before completion; refund all deltas.
                pass
            for delta in json.loads(row["deltas"] or "[]"):
                self._adjust_quota(
                    conn, row["provider_id"], row["model_id"], row["api_key_env"],
                    delta, amount=int(delta["amount"]),
                )
            conn.execute(
                "UPDATE reservations SET state='released', finished_at=?, released_at=?, "
                "release_reason=? WHERE id=?",
                (now, now, reason[:200], reservation_id),
            )

    def current_quotas(
        self, provider_id: str, model_id: str, api_key_env: str
    ) -> list[QuotaBucket]:
        now = self._now()
        rows = self._conn.execute(
            "SELECT period, unit, quota_limit, remaining, reset_at, source FROM quota_state "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? "
            "ORDER BY period, unit",
            (provider_id, model_id, api_key_env),
        ).fetchall()
        result = []
        for row in rows:
            remaining = int(row["remaining"])
            reset_at = _epoch(row["reset_at"])
            if reset_at is not None and reset_at <= now:
                remaining = int(row["quota_limit"])
            result.append(
                QuotaBucket(
                    period=row["period"],
                    unit=row["unit"],
                    limit=int(row["quota_limit"]),
                    remaining=remaining,
                    reset_at=reset_at,
                    source=row["source"],
                )
            )
        return result

    def release_uncertain(self, reservation_id: str, *, reason: str = "operator_resolved") -> None:
        """Explicitly release a reservation held by an uncertain outcome."""
        self.release(reservation_id, reason=reason)

    def active_count(
        self, provider_id: str, api_key_env: str, *, model_id: str | None = None
    ) -> int:
        now = self._now()
        if model_id is None:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM reservations "
                "WHERE state IN ('reserved','active') AND expires_at > ? "
                "AND provider_id=? AND api_key_env=?",
                (now, provider_id, api_key_env),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM reservations "
                "WHERE state IN ('reserved','active') AND expires_at > ? "
                "AND provider_id=? AND api_key_env=? AND model_id=?",
                (now, provider_id, api_key_env, model_id),
            ).fetchone()
        return int(row["n"])

    def snapshot(self) -> dict[str, Any]:
        now = self._now()
        reservations = self._conn.execute(
            "SELECT * FROM reservations ORDER BY created_at DESC LIMIT 200"
        ).fetchall()
        usage = self._conn.execute(
            "SELECT * FROM usage ORDER BY finished_at DESC LIMIT 200"
        ).fetchall()
        quotas = self._conn.execute(
            "SELECT * FROM quota_state ORDER BY provider_id, model_id, period, unit"
        ).fetchall()
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": _utc_iso(now),
            "active_reservations": sum(
                1 for r in reservations if r["state"] in {"reserved", "active"}
                and float(r["expires_at"]) > now
            ),
            "reservations": [dict(r) | {"deltas": json.loads(r["deltas"] or "[]")} for r in reservations],
            "usage": [dict(r) for r in usage],
            "quota_state": [dict(r) for r in quotas],
        }

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _normalize_bucket(value: QuotaBucket | Mapping[str, Any]) -> QuotaBucket:
        if isinstance(value, QuotaBucket):
            return value
        if not isinstance(value, Mapping):
            raise ValueError("Quota must be a QuotaBucket or mapping")
        period = str(value.get("period") or "unknown")
        unit = str(value.get("unit") or "token")
        limit = value.get("limit")
        remaining = value.get("remaining")
        return QuotaBucket(
            period=period,
            unit=unit,
            limit=None if limit is None else int(limit),
            remaining=None if remaining is None else int(remaining),
            reset_at=_epoch(value.get("reset_at")),
            source=str(value.get("source") or "unknown"),
        )


def _now() -> float:
    return time.time()


def _new_id() -> str:
    import uuid

    return uuid.uuid4().hex


def _utc_iso(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")