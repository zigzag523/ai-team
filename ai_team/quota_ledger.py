"""Atomic quota and concurrency reservations shared by all agents.

The ledger is intentionally separate from provider billing: it is a local,
fail-closed admission control.  A reservation decrements every applicable quota
bucket and holds a concurrency slot in one SQLite transaction.  Reservations
that never started (crash before ``mark_active``) are reclaimed and refunded.
Reservations whose request may already have been transmitted are converted to
``uncertain`` on lease expiry and keep their quota (and concurrency slot) until
an operator explicitly resolves them, because releasing them would allow a
retry to double-spend the provider quota.

Usage is recorded separately from reservations.  The ledger never guesses a
provider's billing policy; it only enforces quota rows supplied by the catalog.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SCHEMA_VERSION = 1
_BUSY_RETRIES = 6
_BUSY_SLEEP = 0.05

_PERIOD_SECONDS = {
    "minute": 60.0,
    "hour": 3600.0,
    "day": 86400.0,
    "month": 30.0 * 86400.0,
}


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
    # "shared" quotas are keyed by provider/API key (shared across agents and
    # models using that key); "model" quotas are specific to one model row.
    scope: str = "shared"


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


def _reservation_from_row(row: Any) -> Reservation:
    return Reservation(
        id=str(row["id"]),
        agent_id=row["agent_id"],
        provider_id=str(row["provider_id"]),
        model_id=str(row["model_id"]),
        api_key_env=str(row["api_key_env"]),
        planned_tokens=int(row["planned_tokens"]),
        max_tokens=int(row["max_tokens"]),
        created_at=float(row["created_at"]),
        expires_at=float(row["expires_at"]),
        started_at=float(row["started_at"]) if row["started_at"] is not None else None,
        state=str(row["state"]),
    )


def _epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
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


def _next_reset(period: str, now: float) -> float | None:
    delay = _PERIOD_SECONDS.get(period)
    if delay is None:
        return None
    return now + delay


def _safe_error_code(value: Any, limit: int = 120) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or any(ord(char) < 32 for char in text):
        return None
    try:
        from ai_team.secret_scan import contains_secret_like_text

        if contains_secret_like_text(text):
            return "redacted"
    except Exception:
        pass
    return text[:limit]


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
            or os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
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
        lease = _epoch(lease_seconds)
        if lease is None or lease <= 0:
            raise ValueError("lease_seconds must be positive and finite")
        self.lease_seconds = float(lease_seconds)
        self._lock = threading.RLock()
        self._in_tx = False
        self._conn = self._open()
        self._create_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        # Crash recovery: a reservation left reserved/active by a killed process
        # is reclaimed deterministically when the ledger is reopened.
        self.reclaim_expired()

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
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
        except sqlite3.Error:
            conn.close()
            raise QuotaError("Не удалось инициализировать квотный учёт.") from None
        return conn

    def _now(self) -> float:
        try:
            value = float(self._clock())
        except Exception:
            return time.time()
        if not math.isfinite(value):
            return time.time()
        return value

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
            state TEXT NOT NULL,            -- reserved | active | uncertain | finished | released | expired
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
            # Unique request_id enforces reservation idempotency across
            # processes; legacy databases with duplicates keep the in-code
            # check-before-insert path instead of failing to open.
            try:
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_reservations_request_id "
                    "ON reservations(request_id) WHERE request_id IS NOT NULL"
                )
            except sqlite3.DatabaseError:
                pass
            with self._write_transaction() as conn:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
                        (str(SCHEMA_VERSION),),
                    )
                else:
                    try:
                        version = int(str(row["value"]).strip())
                    except (TypeError, ValueError):
                        raise QuotaError(
                            "Квотный учёт повреждён: неизвестная версия схемы."
                        ) from None
                    if version > SCHEMA_VERSION:
                        raise QuotaError(
                            f"Версия схемы квотного учёта {version} новее поддерживаемой "
                            f"{SCHEMA_VERSION}; обновление остановлено."
                        )
                    if version < 1:
                        raise QuotaError("Квотный учёт повреждён: некорректная версия схемы.")
                    if version < SCHEMA_VERSION:
                        conn.execute(
                            "UPDATE meta SET value=? WHERE key='schema_version'",
                            (str(SCHEMA_VERSION),),
                        )
        except QuotaError:
            raise
        except (sqlite3.DatabaseError, ValueError) as exc:
            raise QuotaError("Квотный учёт повреждён.") from exc

    @contextmanager
    def _write_transaction(self):
        with self._lock:
            if self._in_tx:
                # Re-entrant use on the same connection cannot nest BEGIN.
                raise QuotaError("Nested quota ledger transaction.")
            last_error: sqlite3.Error | None = None
            for attempt in range(_BUSY_RETRIES):
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    last_error = exc
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        raise QuotaError("Не удалось начать транзакцию квотного учёта.") from exc
                    time.sleep(_BUSY_SLEEP * (attempt + 1))
            else:
                raise QuotaError("Квотный учёт занят другим процессом.") from last_error
            self._in_tx = True
            try:
                yield self._conn
                try:
                    self._conn.execute("COMMIT")
                except sqlite3.Error as exc:
                    raise QuotaError("Не удалось зафиксировать транзакцию квот.") from exc
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                self._in_tx = False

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

    def _load_deltas(self, raw: Any) -> list[dict[str, Any]]:
        try:
            deltas = json.loads(raw or "[]")
        except (TypeError, ValueError) as exc:
            raise QuotaError("Квотный учёт повреждён: reservations.deltas.") from exc
        if not isinstance(deltas, list):
            raise QuotaError("Квотный учёт повреждён: reservations.deltas.")
        result: list[dict[str, Any]] = []
        for delta in deltas:
            if not isinstance(delta, Mapping):
                raise QuotaError("Квотный учёт повреждён: reservations.deltas.")
            amount = _positive_int(delta.get("amount"))
            item = {
                "period": str(delta.get("period") or "unknown"),
                "unit": str(delta.get("unit") or "token"),
                "amount": amount,
            }
            if "quota_model" in delta:
                item["quota_model"] = str(delta.get("quota_model") or "")
            result.append(item)
        return result

    def _reclaim_expired_locked(self, conn: sqlite3.Connection, now: float) -> int:
        rows = conn.execute(
            "SELECT * FROM reservations "
            "WHERE state IN ('reserved','active') AND expires_at <= ?",
            (now,),
        ).fetchall()
        count = 0
        for row in rows:
            deltas = self._load_deltas(row["deltas"])
            if row["state"] == "active":
                # The request may have been transmitted before the crash.
                # Hold the quota and mark the outcome uncertain so no automatic
                # retry or fallback can double-spend the provider quota.
                conn.execute(
                    "UPDATE reservations SET state='uncertain', finished_at=?, "
                    "released_at=NULL, release_reason='lease_expired_uncertain' "
                    "WHERE id=?",
                    (now, row["id"]),
                )
                usage_id = _new_id()
                conn.execute(
                    "INSERT INTO usage(id, reservation_id, agent_id, provider_id, model_id, "
                    "status, input_tokens, output_tokens, total_tokens, latency_ms, error_code, "
                    "uncertain, cost_usd, created_at, finished_at) "
                    "VALUES (?, ?, ?, ?, ?, 'uncertain', NULL, NULL, NULL, NULL, ?, 1, NULL, ?, ?)",
                    (
                        usage_id,
                        row["id"],
                        row["agent_id"],
                        row["provider_id"],
                        row["model_id"],
                        "lease_expired_uncertain",
                        float(row["created_at"]),
                        now,
                    ),
                )
            else:
                # Reserved but never marked active: the request was never sent.
                for delta in deltas:
                    self._adjust_quota(
                        conn,
                        row["provider_id"],
                        row["model_id"],
                        row["api_key_env"],
                        delta,
                        amount=int(delta["amount"]),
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
        target_model = (
            str(delta.get("quota_model") or "")
            if "quota_model" in delta
            else model_id
        )
        row = conn.execute(
            "SELECT quota_limit, remaining FROM quota_state "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
            (provider_id, target_model, api_key_env, period, unit),
        ).fetchone()
        if row is None:
            return
        limit = max(0, int(row["quota_limit"]))
        new_remaining = int(row["remaining"]) + int(amount)
        # Never resurrect quota above the published limit and never go negative.
        new_remaining = max(0, min(new_remaining, limit))
        conn.execute(
            "UPDATE quota_state SET remaining=?, updated_at=? "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
            (new_remaining, self._now(), provider_id, target_model, api_key_env, period, unit),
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
        quota_model: str | None = None,
    ) -> int:
        """Return remaining for a bucket, seeding from catalog metadata once."""
        quota_key = model_id if quota_model is None else quota_model
        row = conn.execute(
            "SELECT quota_limit, remaining, reset_at, source FROM quota_state "
            "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
            (provider_id, quota_key, api_key_env, quota.period, quota.unit),
        ).fetchone()
        if row is not None:
            stored_limit = max(0, int(row["quota_limit"]))
            remaining = max(0, min(int(row["remaining"]), stored_limit))
            limit = stored_limit
            reset_at = _epoch(row["reset_at"])
            new_limit = int(quota.limit) if quota.limit is not None else stored_limit
            if new_limit != stored_limit:
                # Owner changed the published limit in the catalog: apply the
                # delta while keeping the ledger's runtime consumption.
                if new_limit > stored_limit:
                    remaining = min(new_limit, remaining + (new_limit - stored_limit))
                else:
                    remaining = min(new_limit, remaining)
                limit = new_limit
            if reset_at is not None and reset_at <= now:
                remaining = limit
                next_reset = quota.reset_at if quota.reset_at is not None and quota.reset_at > now else _next_reset(quota.period, now)
                conn.execute(
                    "UPDATE quota_state SET quota_limit=?, remaining=?, reset_at=?, "
                    "source=?, updated_at=? "
                    "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
                    (
                        limit, remaining, next_reset, quota.source or row["source"], now,
                        provider_id, quota_key, api_key_env, quota.period, quota.unit,
                    ),
                )
            elif new_limit != stored_limit:
                conn.execute(
                    "UPDATE quota_state SET quota_limit=?, remaining=?, source=?, updated_at=? "
                    "WHERE provider_id=? AND model_id=? AND api_key_env=? AND period=? AND unit=?",
                    (
                        limit, remaining, quota.source or row["source"], now,
                        provider_id, quota_key, api_key_env, quota.period, quota.unit,
                    ),
                )
            return int(remaining)

        remaining = quota.remaining if quota.remaining is not None else quota.limit
        if remaining is None or quota.limit is None:
            raise QuotaUnavailable(
                "quota has no limit/remaining",
                details={"provider_id": provider_id, "model_id": model_id,
                         "period": quota.period, "unit": quota.unit},
            )
        limit = max(0, int(quota.limit))
        remaining = max(0, min(int(remaining), limit))
        conn.execute(
            "INSERT INTO quota_state(provider_id, model_id, api_key_env, period, unit, "
            "quota_limit, remaining, reset_at, source, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(provider_id, model_id, api_key_env, period, unit) DO UPDATE SET "
            "quota_limit=excluded.quota_limit, remaining=excluded.remaining, "
            "reset_at=COALESCE(excluded.reset_at, quota_state.reset_at), "
            "source=excluded.source, updated_at=excluded.updated_at",
            (
                provider_id, quota_key, api_key_env, quota.period, quota.unit,
                limit, remaining,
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
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
                raise ValueError("request_id must be a non-empty string up to 200 chars")
            request_id = request_id.strip()
        ceiling = _positive_int(max_tokens if max_tokens is not None else planned)
        if ceiling < planned:
            ceiling = planned
        lease = self.lease_seconds if lease_seconds is None else _epoch(lease_seconds)
        if lease is None or lease <= 0:
            raise ValueError("lease_seconds must be positive and finite")
        if concurrency_limit is not None:
            if isinstance(concurrency_limit, bool) or int(concurrency_limit) < 1:
                raise ValueError("concurrency_limit must be >= 1")
            limit = int(concurrency_limit)
        else:
            limit = 1
        now = self._now()
        bucket_rows = [self._normalize_bucket(q) for q in quotas]
        with self._write_transaction() as conn:
            if request_id is not None:
                existing = conn.execute(
                    "SELECT * FROM reservations WHERE request_id=? LIMIT 1",
                    (request_id,),
                ).fetchone()
                if existing is not None:
                    # Same parameters -> idempotent replay; changed parameters
                    # under the same key are a caller error, not a new booking.
                    if (
                        str(existing["provider_id"]) != provider_id
                        or str(existing["model_id"]) != model_id
                        or str(existing["api_key_env"]) != api_key_env
                        or int(existing["planned_tokens"]) != planned
                        or int(existing["max_tokens"]) != ceiling
                    ):
                        raise QuotaError(
                            "request_id already used with different reservation parameters."
                        )
                    return _reservation_from_row(existing)
            self._reclaim_expired_locked(conn, now)
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM reservations "
                "WHERE provider_id=? AND api_key_env=? AND ("
                "state='uncertain' OR (state IN ('reserved','active') AND expires_at > ?))",
                (provider_id, api_key_env, now),
            ).fetchone()["n"]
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
                quota_key = model_id if quota.scope == "model" else ""
                remaining = self._seed_quota(
                    conn,
                    provider_id=provider_id,
                    model_id=model_id,
                    api_key_env=api_key_env,
                    quota=quota,
                    now=now,
                    quota_model=quota_key,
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
                    (need, now, provider_id, quota_key, api_key_env, quota.period, quota.unit),
                )
                deltas.append(
                    {
                        "period": quota.period,
                        "unit": quota.unit,
                        "amount": need,
                        "quota_model": quota_key,
                    }
                )
            reservation_id = _new_id()
            try:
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
            except sqlite3.IntegrityError:
                if request_id is not None:
                    existing = conn.execute(
                        "SELECT * FROM reservations WHERE request_id=? LIMIT 1",
                        (request_id,),
                    ).fetchone()
                    if existing is not None:
                        return _reservation_from_row(existing)
                raise QuotaError("reservation id conflict")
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
        expired = False
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise QuotaError("Unknown reservation.")
            if row["state"] != "reserved":
                raise QuotaError("Reservation is not reserved or no longer exists.")
            if float(row["expires_at"]) <= now:
                # The lease expired before transmission: release it fail-closed
                # and refuse to mark it active.  Commit the refund before
                # raising so the caller does not leak the reservation.
                for delta in self._load_deltas(row["deltas"]):
                    self._adjust_quota(
                        conn, row["provider_id"], row["model_id"], row["api_key_env"],
                        delta, amount=int(delta["amount"]),
                    )
                conn.execute(
                    "UPDATE reservations SET state='expired', finished_at=?, "
                    "released_at=?, release_reason='lease_expired' WHERE id=?",
                    (now, now, reservation_id),
                )
                expired = True
            else:
                conn.execute(
                    "UPDATE reservations SET state='active', started_at=? "
                    "WHERE id=? AND state='reserved'",
                    (now, reservation_id),
                )
        if expired:
            raise QuotaError("Reservation lease expired before start.")

    def finish(
        self,
        reservation_id: str,
        *,
        success: bool,
        actual_tokens: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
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
        the reservation and its quota (fail closed) until ``release_uncertain``
        is called; the caller must not retry the same request.  Duplicate
        settlement is rejected without touching quota or usage.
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
            if row["state"] == "uncertain":
                raise QuotaError(
                    "Reservation is held as uncertain; use release_uncertain()."
                )
            deltas = self._load_deltas(row["deltas"])
            uncertain = bool(uncertain)
            if success and not uncertain:
                state = "finished"
                release_reason = None
            elif uncertain:
                # Hold the reservation and the quota: the outcome is unknown,
                # so a retry/fallback could double-charge or double-execute.
                state = "uncertain"
                release_reason = "uncertain_result"
            else:
                state = "released"
                release_reason = _safe_error_code(error_code) or "failed"
            if success and not uncertain:
                if actual_tokens is not None:
                    actual = _positive_int(actual_tokens)
                    for delta in deltas:
                        if delta["unit"] != "token":
                            continue
                        reserved = int(delta["amount"])
                        if actual < reserved:
                            self._adjust_quota(
                                conn, row["provider_id"], row["model_id"],
                                row["api_key_env"], delta, amount=reserved - actual,
                            )
                        elif actual > reserved:
                            # Actual usage exceeded the conservative reservation:
                            # consume the extra headroom fail-closed.
                            self._adjust_quota(
                                conn, row["provider_id"], row["model_id"],
                                row["api_key_env"], delta, amount=-(actual - reserved),
                            )
                # When actual_tokens is None usage is unknown: keep the full
                # planned token reservation consumed rather than refunding it.
                # For request units the single reservation is consumed.
            else:
                if not uncertain:
                    # Definite pre-/post-send failure with a known outcome:
                    # refund the full reservation.
                    for delta in deltas:
                        self._adjust_quota(
                            conn, row["provider_id"], row["model_id"],
                            row["api_key_env"], delta, amount=int(delta["amount"]),
                        )
            usage_id = _new_id()
            total_for_usage = actual_tokens if (success and not uncertain) else None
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
                    input_tokens if (success and not uncertain) else None,
                    output_tokens if (success and not uncertain) else None,
                    total_for_usage,
                    latency_ms,
                    _safe_error_code(error_code),
                    1 if uncertain else 0,
                    cost_usd,
                    float(row["created_at"]),
                    now,
                ),
            )
            conn.execute(
                "UPDATE reservations SET state=?, finished_at=?, released_at=?, "
                "release_reason=? WHERE id=?",
                (
                    state,
                    now,
                    None if state == "uncertain" else now,
                    release_reason,
                    reservation_id,
                ),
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
            if row["state"] == "uncertain":
                raise QuotaError(
                    "Uncertain reservation must be resolved with release_uncertain()."
                )
            for delta in self._load_deltas(row["deltas"]):
                self._adjust_quota(
                    conn, row["provider_id"], row["model_id"], row["api_key_env"],
                    delta, amount=int(delta["amount"]),
                )
            conn.execute(
                "UPDATE reservations SET state='released', finished_at=?, released_at=?, "
                "release_reason=? WHERE id=?",
                (now, now, (_safe_error_code(reason) or "released")[:200], reservation_id),
            )

    def release_uncertain(
        self, reservation_id: str, *, reason: str = "operator_resolved"
    ) -> None:
        """Explicitly resolve/release a reservation held as uncertain."""
        now = self._now()
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE id=?", (reservation_id,)
            ).fetchone()
            if row is None or row["state"] in {"finished", "released", "expired"}:
                return
            if row["state"] != "uncertain":
                raise QuotaError("Reservation is not held as uncertain.")
            for delta in self._load_deltas(row["deltas"]):
                self._adjust_quota(
                    conn, row["provider_id"], row["model_id"], row["api_key_env"],
                    delta, amount=int(delta["amount"]),
                )
            conn.execute(
                "UPDATE reservations SET state='released', finished_at=?, released_at=?, "
                "release_reason=? WHERE id=?",
                (now, now, (_safe_error_code(reason) or "operator_resolved")[:200], reservation_id),
            )

    def reclaim_expired(self) -> int:
        """Reclaim expired reservations (safe to call after a crash)."""
        now = self._now()
        with self._write_transaction() as conn:
            return self._reclaim_expired_locked(conn, now)

    def current_quotas(
        self, provider_id: str, model_id: str, api_key_env: str
    ) -> list[QuotaBucket]:
        now = self._now()
        with self._lock:
            with self._write_transaction() as conn:
                rows = conn.execute(
                    "SELECT period, unit, quota_limit, remaining, reset_at, source, model_id "
                    "FROM quota_state "
                    "WHERE provider_id=? AND api_key_env=? AND model_id IN (?, '') "
                    "ORDER BY CASE WHEN model_id=? THEN 0 ELSE 1 END, period, unit",
                    (provider_id, api_key_env, model_id, model_id),
                ).fetchall()
                result: list[QuotaBucket] = []
                seen_scopes: set[tuple[str, str]] = set()
                updated: list[dict[str, Any]] = []
                for row in rows:
                    scope_key = (row["period"], row["unit"])
                    if scope_key in seen_scopes:
                        # A model-specific row overrides the shared provider
                        # row for the same period/unit.
                        continue
                    seen_scopes.add(scope_key)
                    limit = max(0, int(row["quota_limit"]))
                    remaining = max(0, min(int(row["remaining"]), limit))
                    reset_at = _epoch(row["reset_at"])
                    if reset_at is not None and reset_at <= now:
                        remaining = limit
                        next_reset = _next_reset(str(row["period"]), now)
                        conn.execute(
                            "UPDATE quota_state SET remaining=?, reset_at=?, updated_at=? "
                            "WHERE provider_id=? AND model_id=? AND api_key_env=? "
                            "AND period=? AND unit=?",
                            (
                                remaining, next_reset, now,
                                provider_id, row["model_id"], api_key_env,
                                row["period"], row["unit"],
                            ),
                        )
                        reset_at = next_reset
                    updated.append(
                        {
                            "period": row["period"],
                            "unit": row["unit"],
                            "limit": limit,
                            "remaining": remaining,
                            "reset_at": reset_at,
                            "source": row["source"],
                            "scope": "shared" if row["model_id"] == "" else "model",
                        }
                    )
            for item in updated:
                result.append(QuotaBucket(**item))
            return result

    def active_count(
        self, provider_id: str, api_key_env: str, *, model_id: str | None = None
    ) -> int:
        now = self._now()
        with self._lock:
            sql = (
                "SELECT COUNT(*) AS n FROM reservations "
                "WHERE provider_id=? AND api_key_env=? AND ("
                "state='uncertain' OR (state IN ('reserved','active') AND expires_at > ?))"
            )
            args: list[Any] = [provider_id, api_key_env, now]
            if model_id is not None:
                sql += " AND model_id=?"
                args.append(model_id)
            row = self._conn.execute(sql, tuple(args)).fetchone()
            return int(row["n"])

    def has_uncertain(
        self, provider_id: str, model_id: str, api_key_env: str
    ) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM reservations WHERE provider_id=? AND model_id=? "
                "AND api_key_env=? AND state='uncertain' LIMIT 1",
                (provider_id, model_id, api_key_env),
            ).fetchone()
            return row is not None

    def snapshot(self) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            reservations = self._conn.execute(
                "SELECT * FROM reservations ORDER BY created_at DESC LIMIT 200"
            ).fetchall()
            usage = self._conn.execute(
                "SELECT * FROM usage ORDER BY finished_at DESC LIMIT 200"
            ).fetchall()
            quotas = self._conn.execute(
                "SELECT * FROM quota_state ORDER BY provider_id, model_id, period, unit"
            ).fetchall()
            try:
                meta = self._conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
                schema_version = int(meta["value"]) if meta is not None else SCHEMA_VERSION
            except (sqlite3.Error, TypeError, ValueError):
                schema_version = SCHEMA_VERSION
        reservations_out = []
        for r in reservations:
            item = dict(r)
            item["deltas"] = self._load_deltas(r["deltas"])
            reservations_out.append(item)
        return {
            "schema_version": schema_version,
            "generated_at": _utc_iso(now),
            "active_reservations": sum(
                1 for r in reservations if r["state"] in {"reserved", "active"}
                and float(r["expires_at"]) > now
            ),
            "uncertain_reservations": sum(
                1 for r in reservations if r["state"] == "uncertain"
            ),
            "reservations": reservations_out,
            "usage": [dict(r) for r in usage],
            "quota_state": [dict(r) for r in quotas],
        }

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _normalize_bucket(value: QuotaBucket | Mapping[str, Any]) -> QuotaBucket:
        if isinstance(value, QuotaBucket):
            bucket = value
        elif isinstance(value, Mapping):
            period = str(value.get("period") or "unknown")
            unit = str(value.get("unit") or "token")
            limit = value.get("limit")
            remaining = value.get("remaining")
            try:
                limit = None if limit is None else int(limit)
                remaining = None if remaining is None else int(remaining)
            except (TypeError, ValueError) as exc:
                raise ValueError("Quota limit/remaining must be integers") from exc
            bucket = QuotaBucket(
                period=period,
                unit=unit,
                limit=limit,
                remaining=remaining,
                reset_at=_epoch(value.get("reset_at")),
                source=str(value.get("source") or "unknown"),
                scope="model" if value.get("scope") == "model" else "shared",
            )
        else:
            raise ValueError("Quota must be a QuotaBucket or mapping")
        if bucket.scope not in {"shared", "model"}:
            raise ValueError("Quota scope must be shared or model")
        if bucket.limit is not None and (isinstance(bucket.limit, bool) or bucket.limit < 0):
            raise ValueError("Quota limit must be >= 0")
        if bucket.remaining is not None and (
            isinstance(bucket.remaining, bool) or bucket.remaining < 0
        ):
            raise ValueError("Quota remaining must be >= 0")
        if not bucket.period or not bucket.unit:
            raise ValueError("Quota period/unit must be non-empty")
        return bucket


def _now() -> float:
    return time.time()


def _new_id() -> str:
    import uuid

    return uuid.uuid4().hex


def _utc_iso(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")
