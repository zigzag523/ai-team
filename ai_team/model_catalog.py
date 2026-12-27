"""Unified provider/model catalog with explicit billing and availability state.

The catalog is deliberately separate from the Router policy.  It records what a
provider advertised, what was verified, what the tariff evidence says, and what
happened at runtime.  Presence in ``/models`` never implies that a model works
or that it is free.

Storage is SQLite (stdlib) for safe concurrent reservations/telemetry, with a
versioned JSON export for inspection and diagnostics.  All writes are atomic and
fail closed on corrupt state.  Secrets are never written: only the environment
variable name that holds an API key is stored.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import threading
import time

_BUSY_RETRIES = 6
_BUSY_SLEEP = 0.05
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

SCHEMA_VERSION = 1

COST_CLASSES = (
    "PERMANENT_FREE",
    "DAILY_FREE",
    "MONTHLY_FREE",
    "TRIAL_CREDITS",
    "PAID",
    "UNKNOWN",
)
FREE_CLASSES = frozenset(
    {"PERMANENT_FREE", "DAILY_FREE", "MONTHLY_FREE"}
)
TRIAL_CLASSES = frozenset({"TRIAL_CREDITS"})
PAID_CLASSES = frozenset({"PAID"})

AVAILABILITY = (
    "available",
    "discovered",
    "unavailable",
    "removed",
    "rate_limited",
    "auth_error",
    "billing_error",
    "unknown",
)
QUOTA_PERIODS = frozenset({"minute", "hour", "day", "month", "none", "unknown"})
QUOTA_UNITS = frozenset({"token", "request"})

# Providers that must never enter an automatic FREE_FIRST route, even if a
# stale configuration or catalog row claims otherwise.  TokenClub is paid and
# is kept out of the automatic free fallback by design.
BLOCKED_PROVIDER_IDS = frozenset({"tookenclub"})


class CatalogError(RuntimeError):
    """Raised when catalog state is missing, corrupt or unsafe to use."""


class ModelSource(Protocol):
    """Minimal discovery boundary used by :class:`ModelCatalog`."""

    def discover_models(self, provider_id: str, timeout: int = 15) -> list[str]:
        ...


@dataclass(frozen=True)
class DiscoveryResult:
    provider_id: str
    ok: bool
    model_ids: tuple[str, ...] = ()
    new_models: tuple[str, ...] = ()
    removed_models: tuple[str, ...] = ()
    error: str | None = None
    checked_at: float = 0.0
    duration_ms: int = 0


@dataclass(frozen=True)
class CatalogCounts:
    providers: int = 0
    enabled_providers: int = 0
    providers_with_credentials: int = 0
    models: int = 0
    available_models: int = 0
    unverified_models: int = 0
    removed_models: int = 0
    free_models: int = 0
    permanent_free: int = 0
    daily_free: int = 0
    monthly_free: int = 0
    trial_credits: int = 0
    paid: int = 0
    unknown_cost: int = 0
    quotas_known: int = 0
    quotas_unknown: int = 0


def _utc_iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    try:
        value = float(epoch)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def _epoch(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _load_row_data(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise CatalogError("Каталог повреждён: некорректные JSON-данные.") from exc
    if not isinstance(data, dict):
        raise CatalogError("Каталог повреждён: запись не является объектом.")
    return data


def _safe_text(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return None
    return value[:limit]


def _now(clock: Callable[[], float]) -> float:
    try:
        return float(clock())
    except Exception:
        return time.time()


def _clean_capabilities(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ()
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        item = item.strip().lower()
        if item and item not in result:
            result.append(item)
    return tuple(result)


_CAPABILITY_ALIASES = {
    "tool_calling": "tools",
    "function_calling": "tools",
    "tools": "tools",
    "vision": "vision",
    "image": "vision",
    "reasoning": "reasoning",
    "stream": "streaming",
    "streaming": "streaming",
    "structured": "structured_output",
    "structured_output": "structured_output",
    "json": "json_mode",
    "json_mode": "json_mode",
    "chat": "chat",
}


def _normalise_capabilities(value: Any) -> tuple[str, ...] | None:
    caps = _clean_capabilities(value)
    if not caps:
        return None
    normalised: list[str] = []
    for cap in caps:
        item = _CAPABILITY_ALIASES.get(cap, cap)
        if item not in normalised:
            normalised.append(item)
    return tuple(normalised)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return int(number)


def _non_negative_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _valid_quota_period(period: Any) -> str:
    value = str(period or "unknown").strip().lower()
    return value if value in QUOTA_PERIODS else "unknown"


def _valid_unit(unit: Any) -> str:
    value = str(unit or "token").strip().lower()
    return value if value in QUOTA_UNITS else "token"


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and value.is_integer():
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value.strip()))
        except ValueError:
            return None
    return None


def _quota_from_mapping(value: Mapping[str, Any] | Any) -> dict[str, Any] | None:
    """Normalize a quota mapping; returns None when no usable quota is present."""
    if not isinstance(value, Mapping):
        return None
    period = _valid_quota_period(value.get("period"))
    limit = _as_int(value.get("limit"))
    remaining = _as_int(value.get("remaining"))
    reset_at = _epoch(value.get("reset_at"))
    updated_at = _epoch(value.get("updated_at"))
    source = _safe_text(value.get("source"), 120) or "unknown"
    unit = _valid_unit(value.get("unit"))
    trial = value.get("trial") is True
    expires_at = _epoch(value.get("expires_at"))
    kind = str(value.get("kind") or ("trial" if trial else "free")).strip().lower()
    if kind not in {"free", "paid", "unknown", "trial"}:
        kind = "trial" if trial else "unknown"
    limitations = value.get("limitations")
    known_limits = value.get("known_limits")
    terms = value.get("terms")
    scope = value.get("scope") if value.get("scope") in {"provider", "model"} else None
    return {
        "period": period,
        "unit": unit,
        "limit": limit,
        "remaining": remaining,
        "reset_at": reset_at,
        "expires_at": expires_at,
        "trial": bool(trial),
        "kind": kind,
        "source": source,
        "scope": scope,
        "updated_at": updated_at,
        "limitations": [str(item) for item in limitations] if isinstance(limitations, list) else [],
        "known_limits": known_limits if isinstance(known_limits, dict) else {},
        "terms": _safe_text(terms, 1000),
    }


def _primary_quota(quotas: Iterable[Mapping[str, Any] | None]) -> dict[str, Any] | None:
    """Pick the quota that determines the billing period.

    Minute/hour rows are rate limits, not the free-tier allowance.  If only
    rate limits exist, billing remains UNKNOWN unless a free/permanent row is
    also present.
    """
    rows = [row for row in quotas if isinstance(row, Mapping)]
    if not rows:
        return None
    preferred = {"day": 0, "month": 1, "none": 2, "unknown": 3, "hour": 4, "minute": 5}
    rows = sorted(rows, key=lambda row: preferred.get(_valid_quota_period(row.get("period")), 9))
    return dict(rows[0])


def classify_cost(
    provider_billing_type: str,
    *,
    input_price_per_million: float | None = None,
    output_price_per_million: float | None = None,
    pricing_source: str | None = None,
    quota: Mapping[str, Any] | None = None,
    provider_confirmed_free: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Classify a model tariff without inferring it from a model name.

    Rules (in order):

    * a known positive price with a non-empty source is PAID;
    * an explicitly temporary/expiring quota is TRIAL_CREDITS, even when the
      provider account is otherwise free (trial credits are not permanent);
    * a free provider with a day/month/permanent quota becomes DAILY_FREE,
      MONTHLY_FREE or PERMANENT_FREE respectively;
    * a free provider with only rate limits (minute/hour) or no quota at all
      is UNKNOWN: presence in a catalog or a bare "free" flag is not enough;
    * unknown provider billing plus a known positive price is PAID; otherwise
      UNKNOWN unless an explicit free/permanent quota confirms it.

    The returned evidence dict is safe to store in the catalog.  It never
    contains credentials or raw provider response bodies.
    """
    billing = str(provider_billing_type or "unknown").strip().lower()
    if billing not in {"free", "paid", "unknown"}:
        billing = "unknown"
    price_input = _as_price(input_price_per_million)
    price_output = _as_price(output_price_per_million)
    source = _safe_text(pricing_source, 300)
    quota_row = _quota_from_mapping(quota) if isinstance(quota, Mapping) else None
    period = _valid_quota_period(quota_row.get("period")) if quota_row else "unknown"
    trial = bool(quota_row and quota_row.get("trial"))
    expires_at = quota_row.get("expires_at") if quota_row else None
    kind = str(quota_row.get("kind") or "unknown") if quota_row else "unknown"
    quota_limit = quota_row.get("limit") if quota_row else None
    quota_remaining = quota_row.get("remaining") if quota_row else None
    quota_source = quota_row.get("source") if quota_row else "unknown"

    positive_price = (
        (price_input is not None and price_input > 0)
        or (price_output is not None and price_output > 0)
    )
    zero_price = price_input == 0 and price_output == 0
    known_price = price_input is not None or price_output is not None

    limitations: list[str] = []
    known_limits: dict[str, Any] = {}
    if quota_row:
        if quota_row.get("limit") is not None:
            known_limits["limit"] = quota_row["limit"]
        if quota_row.get("remaining") is not None:
            known_limits["remaining"] = quota_row["remaining"]
        if quota_row.get("reset_at") is not None:
            known_limits["reset_at"] = _utc_iso(quota_row["reset_at"])
        if quota_row.get("expires_at") is not None:
            known_limits["expires_at"] = _utc_iso(quota_row["expires_at"])
        if quota_row.get("trial"):
            known_limits["trial"] = True
        limitations.extend(quota_row.get("limitations") or [])

    def evidence(reason: str, *, basis: str) -> dict[str, Any]:
        return {
            "source": _safe_text(quota_source if quota_row else source, 300) or "unknown",
            "billing_basis": basis,
            "reason": reason,
            "pricing_source": source,
            "price_per_million": {
                "input": price_input,
                "output": price_output,
            },
            "quota_period": period,
            "quota_reset_at": _utc_iso(quota_row.get("reset_at")) if quota_row else None,
            "quota_expires_at": _utc_iso(expires_at) if quota_row else None,
            "quota_limit": quota_limit,
            "quota_remaining": quota_remaining,
            "limitations": limitations,
            "known_limits": known_limits,
            "confidence": "low" if basis == "prior" else "medium",
        }

    # 1. A known positive price is paid, regardless of provider label.
    if positive_price and source:
        return "PAID", evidence("known positive price with a pricing source", basis="price")
    if positive_price and not source:
        limitations.append("positive price without pricing source")
        return "PAID", evidence("positive price but no pricing source", basis="price")

    quota_kind = str(quota_row.get("kind") or "unknown") if quota_row else "unknown"
    confirmed_quota_source = bool(quota_source) and quota_source not in {"unknown", ""}

    # 2. Trial credits / temporary expiring quotas always win over "free
    # provider" and are never permanent free.
    if trial or quota_kind == "trial" or (quota_row is not None and expires_at is not None):
        limitations.append("temporary trial credits/expires_at are not permanent free")
        return "TRIAL_CREDITS", evidence("temporary trial credits", basis="trial")

    # Conflicting explicit evidence (a paid quota on a free provider) is not free.
    if quota_row is not None and quota_kind == "paid":
        if billing == "paid" or billing == "unknown":
            limitations.append("quota kind is paid")
            return "PAID", evidence("quota kind is paid", basis="quota_paid")
        limitations.append("free provider but quota kind is paid (conflicting evidence)")
        return "UNKNOWN", evidence("conflicting free/paid quota evidence", basis="quota_conflict")

    # 3. A free provider with an explicit free quota and a confirmed source.
    if billing == "free" or provider_confirmed_free:
        if quota_row is None:
            limitations.append("free provider but no quota period/limits evidence")
            return "UNKNOWN", evidence(
                "free provider but quota terms were not confirmed", basis="free_unverified"
            )
        if not confirmed_quota_source:
            limitations.append("quota has no confirmed evidence source")
            return "UNKNOWN", evidence(
                "quota without a confirmed source", basis="unverified"
            )
        if quota_kind not in {"free", "trial"}:
            limitations.append("quota kind is not confirmed free")
            return "UNKNOWN", evidence("quota kind unknown", basis="quota_unknown")
        if period == "day" and quota_limit is not None:
            return "DAILY_FREE", evidence("daily free quota", basis="quota")
        if period == "month" and quota_limit is not None:
            return "MONTHLY_FREE", evidence("monthly free quota", basis="quota")
        if period == "none" and quota_limit is None and expires_at is None:
            return "PERMANENT_FREE", evidence(
                "free quota without an expiry period", basis="permanent_quota"
            )
        if period == "unknown" and quota_limit is None and expires_at is None:
            limitations.append("quota period is unknown")
            return "UNKNOWN", evidence("quota period unknown", basis="quota_unknown")
        # Rate limits only (minute/hour) or an otherwise unconfirmed row.
        limitations.append("only rate-limit quota evidence, no free-tier period")
        return "UNKNOWN", evidence("rate limits do not establish a free-tier period", basis="rate_limits")

    # 4. Unknown provider billing.
    if billing == "paid":
        # A paid provider can expose a zero-price model with its own quota.
        if (
            zero_price
            and source
            and quota_row is not None
            and quota_kind == "free"
            and confirmed_quota_source
        ):
            if period == "day" and quota_limit is not None:
                return "DAILY_FREE", evidence("free daily quota on a paid provider", basis="quota")
            if period == "month" and quota_limit is not None:
                return "MONTHLY_FREE", evidence("free monthly quota on a paid provider", basis="quota")
            if period == "none" and quota_limit is None and expires_at is None:
                return "PERMANENT_FREE", evidence(
                    "zero-price model with a confirmed permanent quota", basis="permanent_quota"
                )
        limitations.append("provider is paid; model is not confirmed free")
        return "PAID", evidence("paid provider without confirmed free quota", basis="provider_paid")

    # billing == "unknown"
    if known_price and not source:
        limitations.append("price without a pricing source")
    if quota_row is not None and quota_kind == "free" and confirmed_quota_source:
        if period == "day" and quota_limit is not None:
            return "DAILY_FREE", evidence("explicit daily free quota", basis="quota")
        if period == "month" and quota_limit is not None:
            return "MONTHLY_FREE", evidence("explicit monthly free quota", basis="quota")
        if period == "none" and quota_limit is None and expires_at is None:
            return "PERMANENT_FREE", evidence(
                "explicit permanent free quota", basis="permanent_quota"
            )
    limitations.append("provider billing and model tariff could not be confirmed")
    return "UNKNOWN", evidence("no sufficient tariff evidence", basis="unknown")


def _as_price(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return None
    return round(number, 10)


def _iso_or_none(value: Any) -> str | None:
    return _utc_iso(_epoch(value))


def _merge_quota_rows(
    model_rows: Sequence[Mapping[str, Any] | None],
    provider_rows: Sequence[Mapping[str, Any] | None],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in list(model_rows) + list(provider_rows):
        if not isinstance(row, Mapping):
            continue
        normalized = _quota_from_mapping(row)
        if normalized is None:
            continue
        key = (normalized["period"], normalized["unit"])
        if key in seen:
            continue
        seen.add(key)
        result.append(normalized)
    return result


class ModelCatalog:
    """Versioned catalog with SQLite runtime state and JSON export.

    Parameters
    ----------
    state_home:
        Directory for ``catalog.sqlite3`` and the default JSON export.  Defaults
        to ``$XDG_STATE_HOME/ai-team/model-catalog`` (or
        ``~/.local/state/ai-team/model-catalog``).
    registry:
        Existing :class:`ai_team.provider_platform.ProviderRegistry`.  It is
        used to enumerate configured providers and resolve API keys for
        discovery.  It is never modified by this module.
    source:
        Optional discovery source.  By default the registry adapter's
        ``/models`` implementation is used.
    clock:
        Injective clock for tests and deterministic expiry.
    """

    def __init__(
        self,
        *,
        state_home: Path | str | None = None,
        registry: Any | None = None,
        source: ModelSource | None = None,
        clock: Callable[[], float] = time.time,
        stale_after: float = 24 * 60 * 60,
        missing_checks_limit: int = 2,
    ) -> None:
        if missing_checks_limit < 1:
            raise ValueError("missing_checks_limit must be >= 1")
        self.state_home = Path(
            state_home
            or os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
        ).expanduser() / "ai-team" / "model-catalog"
        self.state_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.state_home.is_symlink():
            raise CatalogError("Catalog state directory must not be a symlink.")
        try:
            os.chmod(self.state_home, 0o700)
        except OSError:
            pass
        self.db_path = self.state_home / "catalog.sqlite3"
        self.export_path = self.state_home / "catalog-export.json"
        self.registry = registry
        self._source = source
        self._clock = clock
        self.stale_after = float(stale_after)
        self.missing_checks_limit = int(missing_checks_limit)
        self._lock = threading.RLock()
        self._in_tx = False
        self._conn = self._open_db()
        self._create_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    # ------------------------------------------------------------------ setup

    def _open_db(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                str(self.db_path), timeout=10, isolation_level=None,
                check_same_thread=False,
            )
        except sqlite3.Error as exc:
            raise CatalogError("Не удалось открыть каталог: база недоступна.") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
        except sqlite3.Error:
            conn.close()
            raise CatalogError("Не удалось инициализировать каталог.") from None
        return conn

    def _create_schema(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS providers (
            id TEXT PRIMARY KEY,
            data TEXT NOT NULL,
            first_seen_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            last_checked_at REAL,
            last_status TEXT NOT NULL DEFAULT 'unknown',
            last_error TEXT,
            missing_checks INTEGER NOT NULL DEFAULT 0,
            removed_at REAL
        );
        CREATE TABLE IF NOT EXISTS models (
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            data TEXT NOT NULL,
            first_seen_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            last_checked_at REAL,
            missing_checks INTEGER NOT NULL DEFAULT 0,
            removed_at REAL,
            PRIMARY KEY (provider_id, model_id)
        );
        CREATE TABLE IF NOT EXISTS quotas (
            scope TEXT NOT NULL,             -- provider | model
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL DEFAULT '',
            period TEXT NOT NULL,
            unit TEXT NOT NULL,
            quota_limit INTEGER,
            remaining INTEGER,
            reset_at REAL,
            expires_at REAL,
            trial INTEGER NOT NULL DEFAULT 0,
            kind TEXT NOT NULL DEFAULT 'unknown',
            source TEXT NOT NULL DEFAULT 'unknown',
            updated_at REAL NOT NULL,
            PRIMARY KEY (scope, provider_id, model_id, period, unit)
        );
        CREATE TABLE IF NOT EXISTS ratings (
            role TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            data TEXT NOT NULL,
            PRIMARY KEY (role, provider_id, model_id)
        );
        CREATE TABLE IF NOT EXISTS meta_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            type TEXT NOT NULL,
            payload TEXT NOT NULL
        );
        """
        try:
            self._conn.executescript(schema)
            with self._write_transaction() as conn:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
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
                        raise CatalogError(
                            "Каталог повреждён: неизвестная версия схемы."
                        ) from None
                    if version > SCHEMA_VERSION:
                        raise CatalogError(
                            f"Версия схемы каталога {version} новее поддерживаемой "
                            f"{SCHEMA_VERSION}; обновление остановлено."
                        )
                    if version < 1:
                        raise CatalogError("Каталог повреждён: некорректная версия схемы.")
                    if version < SCHEMA_VERSION:
                        conn.execute(
                            "UPDATE meta SET value=? WHERE key='schema_version'",
                            (str(SCHEMA_VERSION),),
                        )
        except CatalogError:
            raise
        except sqlite3.DatabaseError as exc:
            raise CatalogError("Каталог повреждён; схема не создана.") from exc

    @contextmanager
    def _write_transaction(self):
        with self._lock:
            if self._in_tx:
                raise CatalogError("Nested catalog transaction.")
            last_error: sqlite3.Error | None = None
            for attempt in range(_BUSY_RETRIES):
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    last_error = exc
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        raise CatalogError("Не удалось начать транзакцию каталога.") from exc
                    time.sleep(_BUSY_SLEEP * (attempt + 1))
            else:
                raise CatalogError("Каталог занят другим процессом.") from last_error
            self._in_tx = True
            try:
                yield self._conn
                try:
                    self._conn.execute("COMMIT")
                except sqlite3.Error as exc:
                    raise CatalogError("Не удалось зафиксировать транзакцию каталога.") from exc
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

    def __enter__(self) -> "ModelCatalog":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------- providers

    def sync_providers(self) -> int:
        """Mirror configured provider metadata (never secrets or models)."""
        if self.registry is None:
            return 0
        try:
            providers = self.registry.providers(include_disabled=True)
        except Exception:
            return 0
        count = 0
        for item in providers:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            self.upsert_provider(
                item["id"],
                label=item.get("label", ""),
                billing_type=item.get("billing_type", "unknown"),
                api_key_env=item.get("api_key_env", ""),
                protocol=item.get("protocol", ""),
                base_url=item.get("base_url", ""),
                enabled=item.get("enabled", True) is True,
            )
            count += 1
        return count

    def upsert_provider(
        self,
        provider_id: str,
        *,
        label: str = "",
        billing_type: str = "unknown",
        api_key_env: str = "",
        protocol: str = "",
        base_url: str = "",
        enabled: bool = True,
        concurrency_limit: int | None = None,
        quotas: Sequence[Mapping[str, Any] | None] = (),
        terms: str | None = None,
        limitations: Sequence[str] | None = None,
        known_limits: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise CatalogError("Invalid provider id.")
        provider_id = provider_id.strip()
        now = _now(self._clock)
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT data FROM providers WHERE id = ?", (provider_id,)
            ).fetchone()
            data = _load_row_data(row["data"]) if row else {}
            data.update(
                {
                    "id": provider_id,
                    "label": _safe_text(label, 120) or provider_id,
                    "billing_type": str(billing_type or "unknown"),
                    "api_key_env": _safe_text(api_key_env, 120) or "",
                    "protocol": _safe_text(protocol, 80) or "",
                    "base_url": _safe_text(base_url, 500) or "",
                    "enabled": bool(enabled),
                    "concurrency_limit": concurrency_limit,
                    "terms": _safe_text(terms, 2000),
                    "limitations": list(limitations or []),
                    "known_limits": dict(known_limits or {}),
                }
            )
            if quotas:
                for quota in quotas:
                    self._upsert_quota_row(
                        conn, "provider", provider_id, "", quota, now
                    )
            if row is None:
                conn.execute(
                    "INSERT INTO providers(id, data, first_seen_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?)",
                    (provider_id, json.dumps(data, ensure_ascii=False, sort_keys=True), now, now),
                )
            else:
                conn.execute(
                    "UPDATE providers SET data=?, last_seen_at=? WHERE id=?",
                    (json.dumps(data, ensure_ascii=False, sort_keys=True), now, provider_id),
                )
            self._recompute_provider_costs_locked(conn, provider_id, data, now)
            return self._provider_from_row(provider_id, data, now)

    def configure_provider(
        self,
        provider_id: str,
        *,
        label: str | None = None,
        billing_type: str | None = None,
        concurrency_limit: int | None = None,
        quotas: Sequence[Mapping[str, Any] | None] | None = None,
        terms: str | None = None,
        limitations: Sequence[str] | None = None,
        known_limits: Mapping[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Owner-curated provider metadata (quota terms, limits, concurrency).

        This never reads or writes API keys.  ``quotas`` replaces the provider's
        quota rows when provided.
        """
        current = self.provider_record(provider_id)
        if current is None:
            raise CatalogError(f"Unknown provider: {provider_id}")
        if concurrency_limit is not None and (isinstance(concurrency_limit, bool) or concurrency_limit < 1):
            raise ValueError("concurrency_limit must be a positive integer")
        with self._write_transaction() as conn:
            row = conn.execute("SELECT data FROM providers WHERE id=?", (provider_id,)).fetchone()
            data = _load_row_data(row["data"]) if row else {}
            if label is not None:
                data["label"] = _safe_text(label, 120) or provider_id
            if billing_type is not None:
                data["billing_type"] = str(billing_type)
            if enabled is not None:
                data["enabled"] = bool(enabled)
            if concurrency_limit is not None:
                data["concurrency_limit"] = int(concurrency_limit)
            if quotas is not None:
                conn.execute(
                    "DELETE FROM quotas WHERE scope='provider' AND provider_id=?",
                    (provider_id,),
                )
                now = _now(self._clock)
                for quota in quotas:
                    self._upsert_quota_row(conn, "provider", provider_id, "", quota, now)
            if terms is not None:
                data["terms"] = _safe_text(terms, 2000)
            if limitations is not None:
                data["limitations"] = [str(item) for item in limitations]
            if known_limits is not None:
                data["known_limits"] = dict(known_limits)
            conn.execute(
                "UPDATE providers SET data=? WHERE id=?",
                (json.dumps(data, ensure_ascii=False, sort_keys=True), provider_id),
            )
            now = _now(self._clock)
            self._recompute_provider_costs_locked(conn, provider_id, data, now)
            return self._provider_from_row(provider_id, data, now)

    def providers(self, *, include_removed: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM providers ORDER BY id").fetchall()
            result = [
                self._provider_from_row(row["id"], _load_row_data(row["data"]), row["last_seen_at"], row)
                for row in rows
            ]
        if not include_removed:
            result = [item for item in result if item.get("removed_at") is None]
        return result

    def provider_record(self, provider_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM providers WHERE id=?", (provider_id,)
            ).fetchone()
            if row is None:
                return None
            return self._provider_from_row(
                provider_id, _load_row_data(row["data"]), row["last_seen_at"], row
            )

    def _provider_from_row(
        self, provider_id: str, data: dict[str, Any], last_seen_at: float,
        row: sqlite3.Row | None = None,
    ) -> dict[str, Any]:
        if row is None:
            row = self._conn.execute(
                "SELECT * FROM providers WHERE id=?", (provider_id,)
            ).fetchone()
        if row is None:
            row = {"last_status": "unknown", "last_checked_at": None,
                   "last_error": None, "missing_checks": 0, "removed_at": None}
        quotas = self._quota_rows("provider", provider_id, "")
        result = dict(data)
        result["id"] = provider_id
        result["quotas"] = quotas
        result["last_seen_at"] = last_seen_at
        result["removed"] = row["removed_at"] is not None
        result["last_status"] = row["last_status"]
        result["last_checked_at"] = row["last_checked_at"]
        result["last_error"] = row["last_error"]
        result["missing_checks"] = row["missing_checks"]
        result["removed_at"] = row["removed_at"]
        return result

    # ---------------------------------------------------------------- models

    def models(
        self,
        provider_id: str | None = None,
        *,
        include_removed: bool = False,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM models"
        args: tuple[Any, ...] = ()
        if provider_id is not None:
            sql += " WHERE provider_id = ?"
            args = (provider_id,)
        sql += " ORDER BY provider_id, model_id"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
            result = []
            for row in rows:
                if not include_removed and row["removed_at"] is not None:
                    continue
                result.append(self._model_from_row(row))
        return result

    def model(self, provider_id: str, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM models WHERE provider_id=? AND model_id=?",
                (provider_id, model_id),
            ).fetchone()
            if row is None:
                return None
            return self._model_from_row(row)

    def _model_from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        data = _load_row_data(row["data"])
        data["provider_id"] = row["provider_id"]
        data["model_id"] = row["model_id"]
        data["first_seen_at"] = row["first_seen_at"]
        data["last_seen_at"] = row["last_seen_at"]
        data["last_checked_at"] = row["last_checked_at"]
        data["missing_checks"] = row["missing_checks"]
        data["removed_at"] = row["removed_at"]
        model_quotas = self._quota_rows("model", row["provider_id"], row["model_id"])
        provider_quotas = self._quota_rows("provider", row["provider_id"], "")
        data["quotas"] = _merge_quota_rows(model_quotas, provider_quotas)
        data["removed"] = row["removed_at"] is not None
        data["stale"] = self._is_stale(data.get("last_checked_at"), row["last_seen_at"])
        data["selectable"] = self._selectable(data)
        return data

    def _is_stale(self, last_checked: Any, last_seen: Any) -> bool:
        checked = _epoch(last_checked)
        reference = checked if checked is not None else _epoch(last_seen)
        if reference is None:
            return True
        return (_now(self._clock) - reference) > self.stale_after

    @staticmethod
    def _selectable(data: Mapping[str, Any]) -> bool:
        if data.get("removed_at") is not None:
            return False
        if data.get("enabled") is False:
            return False
        availability = data.get("availability")
        if availability in {"removed", "auth_error", "billing_error"}:
            return False
        if availability == "rate_limited":
            # Cooldown state is runtime; the catalog exposes the marker but
            # the manager consults the shared cooldown store.
            return True
        return availability in {"available", "discovered", "unavailable", "unknown"}

    def configure_model(
        self,
        provider_id: str,
        model_id: str,
        *,
        display_name: str | None = None,
        capabilities: Sequence[str] | None = None,
        capability_source: str | None = None,
        capabilities_verified: bool | None = None,
        context_window: int | None = None,
        max_output_tokens: int | None = None,
        streaming: bool | None = None,
        structured_output: bool | None = None,
        quotas: Sequence[Mapping[str, Any] | None] | None = None,
        billing: Mapping[str, Any] | None = None,
        availability: str | None = None,
        verified: bool | None = None,
        pricing_source: str | None = None,
        input_price_per_million: float | None = None,
        output_price_per_million: float | None = None,
        terms: str | None = None,
        limitations: Sequence[str] | None = None,
        known_limits: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update metadata for a known model; unknown values stay unknown."""
        record = self.model(provider_id, model_id)
        if record is None:
            raise CatalogError(f"Unknown model: {provider_id}/{model_id}")
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT data FROM models WHERE provider_id=? AND model_id=?",
                (provider_id, model_id),
            ).fetchone()
            data = _load_row_data(row["data"])
            if display_name is not None:
                data["display_name"] = _safe_text(display_name, 200) or model_id
            if capabilities is not None:
                data["capabilities"] = list(_clean_capabilities(capabilities))
                data["capability_source"] = _safe_text(capability_source, 120) or "owner"
                data["capabilities_verified"] = True if capabilities_verified is None else bool(capabilities_verified)
            if capability_source is not None:
                data["capability_source"] = _safe_text(capability_source, 120) or "unknown"
            if capabilities_verified is not None:
                data["capabilities_verified"] = bool(capabilities_verified)
            if context_window is not None:
                value = _positive_int(context_window)
                if value is None:
                    raise ValueError("context_window must be a positive integer")
                data["context_window"] = value
            if max_output_tokens is not None:
                value = _positive_int(max_output_tokens)
                if value is None:
                    raise ValueError("max_output_tokens must be a positive integer")
                data["max_output_tokens"] = value
            if streaming is not None:
                data["streaming"] = bool(streaming)
            if structured_output is not None:
                data["structured_output"] = bool(structured_output)
            if availability is not None:
                if availability not in AVAILABILITY:
                    raise CatalogError(f"Unknown availability: {availability}")
                data["availability"] = availability
            if verified is not None:
                data["verified"] = bool(verified)
            if pricing_source is not None:
                data["pricing_source"] = _safe_text(pricing_source, 300)
            if input_price_per_million is not None:
                data["input_price_per_million"] = _as_price(input_price_per_million)
            if output_price_per_million is not None:
                data["output_price_per_million"] = _as_price(output_price_per_million)
            if quotas is not None:
                conn.execute(
                    "DELETE FROM quotas WHERE scope='model' AND provider_id=? AND model_id=?",
                    (provider_id, model_id),
                )
                now = _now(self._clock)
                for quota in quotas:
                    self._upsert_quota_row(conn, "model", provider_id, model_id, quota, now)
            if billing is not None:
                # A caller must never override the derived cost class: letting
                # `billing={"class": "PERMANENT_FREE"}` set the class directly
                # would bypass classify_cost and let a priced model be marked
                # free. Fail closed on any explicit class override.
                billing_copy = dict(billing)
                if "class" in billing_copy or "cost_class" in billing_copy:
                    raise CatalogError(
                        "cost_class выводится из billing_type провайдера, цен, "
                        "квоты и pricing_source; прямой класс не задаётся."
                    )
                data["billing"] = {**data.get("billing", {}), **billing_copy}
            if (
                pricing_source is not None
                or input_price_per_million is not None
                or output_price_per_million is not None
                or quotas is not None
            ):
                provider = self.provider_record(provider_id) or {}
                model_rows = self._quota_dicts(
                    conn, "model", provider_id, model_id
                )
                provider_rows = self._quota_dicts(conn, "provider", provider_id, "")
                primary = _primary_quota(_merge_quota_rows(model_rows, provider_rows))
                data["cost_class"], derived = classify_cost(
                    str(provider.get("billing_type") or "unknown"),
                    input_price_per_million=data.get("input_price_per_million"),
                    output_price_per_million=data.get("output_price_per_million"),
                    pricing_source=data.get("pricing_source"),
                    quota=primary,
                    provider_confirmed_free=False,
                )
                # Derived evidence is authoritative for the class decision;
                # any owner-supplied billing metadata is preserved but never
                # reclassifies the model.
                data["billing"] = {**data.get("billing", {}), **derived}
            if terms is not None:
                data["terms"] = _safe_text(terms, 2000)
            if limitations is not None:
                data["limitations"] = [str(item) for item in limitations]
            if known_limits is not None:
                data["known_limits"] = dict(known_limits)
            conn.execute(
                "UPDATE models SET data=? WHERE provider_id=? AND model_id=?",
                (json.dumps(data, ensure_ascii=False, sort_keys=True), provider_id, model_id),
            )
            return self._model_from_row(
                conn.execute(
                    "SELECT * FROM models WHERE provider_id=? AND model_id=?",
                    (provider_id, model_id),
                ).fetchone()
            )

    # ---------------------------------------------------------------- quotas

    def _quota_dicts(
        self,
        conn: sqlite3.Connection,
        scope: str,
        provider_id: str,
        model_id: str,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT period, unit, quota_limit, remaining, reset_at, expires_at, trial, kind, "
            "source, updated_at, scope FROM quotas WHERE scope=? AND provider_id=? AND model_id=? "
            "ORDER BY period, unit",
            (scope, provider_id, model_id),
        ).fetchall()
        result = []
        for row in rows:
            result.append(
                {
                    "period": row["period"],
                    "unit": row["unit"],
                    "limit": row["quota_limit"],
                    "remaining": row["remaining"],
                    "reset_at": row["reset_at"],
                    "expires_at": row["expires_at"],
                    "trial": bool(row["trial"]),
                    "kind": row["kind"],
                    "source": row["source"],
                    "scope": row["scope"],
                    "updated_at": row["updated_at"],
                }
            )
        return result

    def _upsert_quota_row(
        self,
        conn: sqlite3.Connection,
        scope: str,
        provider_id: str,
        model_id: str,
        quota: Mapping[str, Any] | None,
        updated_at: float,
    ) -> None:
        normalized = _quota_from_mapping(quota)
        if normalized is None:
            return
        if normalized["limit"] is not None and normalized["remaining"] is None:
            normalized["remaining"] = normalized["limit"]
        if normalized["reset_at"] is None and normalized["period"] not in {"none", "unknown"}:
            normalized["reset_at"] = updated_at + {
                "minute": 60,
                "hour": 3600,
                "day": 86400,
                "month": 30 * 86400,
            }.get(normalized["period"], 86400)
        conn.execute(
            "INSERT INTO quotas(scope, provider_id, model_id, period, unit, quota_limit, remaining, "
            "reset_at, expires_at, trial, kind, source, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(scope, provider_id, model_id, period, unit) DO UPDATE SET "
            "quota_limit=excluded.quota_limit, remaining=excluded.remaining, reset_at=excluded.reset_at, "
            "expires_at=excluded.expires_at, trial=excluded.trial, kind=excluded.kind, "
            "source=excluded.source, updated_at=excluded.updated_at",
            (
                scope,
                provider_id,
                model_id,
                normalized["period"],
                normalized["unit"],
                normalized["limit"],
                normalized["remaining"],
                normalized["reset_at"],
                normalized["expires_at"],
                1 if normalized["trial"] else 0,
                normalized["kind"],
                normalized["source"],
                updated_at,
            ),
        )

    def _recompute_model_cost_locked(
        self,
        conn: sqlite3.Connection,
        provider_id: str,
        model_id: str,
        provider_data: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> None:
        row = conn.execute(
            "SELECT data FROM models WHERE provider_id=? AND model_id=?",
            (provider_id, model_id),
        ).fetchone()
        if row is None:
            return
        data = _load_row_data(row["data"])
        if provider_data is None:
            prow = conn.execute(
                "SELECT data FROM providers WHERE id=?", (provider_id,)
            ).fetchone()
            provider_data = _load_row_data(prow["data"]) if prow else {}
        model_rows = self._quota_dicts(conn, "model", provider_id, model_id)
        provider_rows = self._quota_dicts(conn, "provider", provider_id, "")
        primary = _primary_quota(_merge_quota_rows(model_rows, provider_rows))
        cost, billing = classify_cost(
            str(provider_data.get("billing_type") or "unknown"),
            input_price_per_million=data.get("input_price_per_million"),
            output_price_per_million=data.get("output_price_per_million"),
            pricing_source=data.get("pricing_source"),
            quota=primary,
            provider_confirmed_free=False,
        )
        data["cost_class"] = cost
        data["billing"] = billing
        conn.execute(
            "UPDATE models SET data=? WHERE provider_id=? AND model_id=?",
            (json.dumps(data, ensure_ascii=False, sort_keys=True), provider_id, model_id),
        )

    def _recompute_provider_costs_locked(
        self,
        conn: sqlite3.Connection,
        provider_id: str,
        provider_data: Mapping[str, Any],
        now: float,
    ) -> None:
        rows = conn.execute(
            "SELECT model_id FROM models WHERE provider_id=?", (provider_id,)
        ).fetchall()
        for row in rows:
            self._recompute_model_cost_locked(
                conn, provider_id, row["model_id"], provider_data, now
            )

    def _recompute_model_cost(
        self, provider_id: str, model_id: str
    ) -> dict[str, Any] | None:
        with self._write_transaction() as conn:
            self._recompute_model_cost_locked(
                conn, provider_id, model_id, None, _now(self._clock)
            )
        return self.model(provider_id, model_id)

    def set_quota(
        self,
        provider_id: str,
        quota: Mapping[str, Any] | None,
        *,
        model_id: str | None = None,
        scope: str = "auto",
    ) -> dict[str, Any] | None:
        """Set a quota for a provider (``model_id=None``) or a model."""
        if scope not in {"provider", "model", "auto"}:
            raise ValueError("scope must be provider, model or auto")
        if scope == "auto":
            scope = "model" if model_id else "provider"
        if scope == "model" and not model_id:
            raise ValueError("model_id is required for a model quota")
        if not self.model(provider_id, model_id or "") and scope == "model":
            # Allow configuring quotas before a model row exists?  Fail closed:
            # quotas must attach to a known catalog entry.
            raise CatalogError(f"Unknown model: {provider_id}/{model_id}")
        normalized = _quota_from_mapping(quota)
        if normalized is None:
            return None
        if normalized["limit"] is not None and normalized["remaining"] is None:
            # A newly configured bucket starts at its published limit; a
            # provider-reported remaining always wins over this default.
            normalized["remaining"] = normalized["limit"]
        if normalized["reset_at"] is None and normalized["period"] not in {"none", "unknown"}:
            base = _now(self._clock)
            normalized["reset_at"] = base + {
                "minute": 60,
                "hour": 3600,
                "day": 86400,
                "month": 30 * 86400,
            }.get(normalized["period"], 86400)
        now = _now(self._clock)
        with self._write_transaction() as conn:
            self._upsert_quota_row(
                conn, scope, provider_id, model_id or "", normalized, now
            )
            if scope == "model":
                self._recompute_model_cost_locked(
                    conn, provider_id, model_id or "", None, now
                )
            else:
                prow = conn.execute(
                    "SELECT data FROM providers WHERE id=?", (provider_id,)
                ).fetchone()
                if prow is not None:
                    self._recompute_provider_costs_locked(
                        conn, provider_id, _load_row_data(prow["data"]), now
                    )
        if scope == "model":
            return self.model(provider_id, model_id or "")
        return self.provider_record(provider_id)

    def quotas(self, provider_id: str, model_id: str | None = None) -> list[dict[str, Any]]:
        if model_id is None:
            return self._quota_rows("provider", provider_id, "")
        return self._quota_rows("model", provider_id, model_id)

    def set_quota_remaining(
        self,
        provider_id: str,
        model_id: str,
        period: str,
        unit: str,
        remaining: int | None,
        *,
        source: str = "ai-team-ledger",
        scope: str = "auto",
    ) -> bool:
        """Update one runtime quota bucket's remaining value (observability)."""
        if scope not in {"auto", "model", "provider"}:
            raise ValueError("scope must be auto, model or provider")
        now = _now(self._clock)
        with self._write_transaction() as conn:
            scopes = [scope] if scope != "auto" else ["model", "provider"]
            for current in scopes:
                target_model = "" if current == "provider" else model_id
                cursor = conn.execute(
                    "UPDATE quotas SET remaining=?, source=?, updated_at=? "
                    "WHERE scope=? AND provider_id=? AND model_id=? "
                    "AND period=? AND unit=?",
                    (
                        remaining,
                        source,
                        now,
                        current,
                        provider_id,
                        target_model,
                        period,
                        unit,
                    ),
                )
                if cursor.rowcount > 0:
                    return True
            return False

    def _quota_rows(self, scope: str, provider_id: str, model_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM quotas WHERE scope=? AND provider_id=? AND model_id=? "
                "ORDER BY period, unit",
                (scope, provider_id, model_id),
            ).fetchall()
        result = []
        for row in rows:
            result.append(
                {
                    "period": row["period"],
                    "unit": row["unit"],
                    "limit": row["quota_limit"],
                    "remaining": row["remaining"],
                    "reset_at": row["reset_at"],
                    "expires_at": row["expires_at"],
                    "trial": bool(row["trial"]),
                    "kind": row["kind"],
                    "source": row["source"],
                    "scope": row["scope"],
                    "updated_at": row["updated_at"],
                }
            )
        return result

    # ------------------------------------------------------------- discovery

    def discover_provider(
        self,
        provider_id: str,
        *,
        timeout: int = 15,
        refresh: bool = True,
    ) -> DiscoveryResult:
        provider = self.provider_record(provider_id)
        if provider is None:
            raise CatalogError(f"Unknown provider: {provider_id}")
        if provider.get("removed_at") is not None:
            return DiscoveryResult(provider_id, False, error="provider_removed")
        if provider.get("enabled") is False:
            self._touch_provider_status(provider_id, "disabled", None)
            return DiscoveryResult(provider_id, False, error="provider_disabled")
        if not self._has_credentials(provider):
            self._touch_provider_status(provider_id, "no_credentials", "missing API key")
            return DiscoveryResult(provider_id, False, error="missing_credentials")
        if not refresh:
            cached_ids = tuple(
                item["model_id"] for item in self.models(provider_id, include_removed=False)
            )
            return DiscoveryResult(
                provider_id,
                bool(provider.get("last_checked_at") is not None),
                model_ids=cached_ids,
                error=None if provider.get("last_checked_at") is not None else "not_checked",
                checked_at=float(provider.get("last_checked_at") or 0.0),
                duration_ms=0,
            )
        started = _now(self._clock)
        try:
            model_ids, metadata = self._discover(provider_id, timeout)
        except Exception as exc:
            message = _safe_text(str(exc), 300) or exc.__class__.__name__
            self._touch_provider_status(provider_id, "error", message)
            return DiscoveryResult(
                provider_id, False, error=message, checked_at=_now(self._clock),
                duration_ms=int((_now(self._clock) - started) * 1000),
            )
        checked_at = _now(self._clock)
        new_models, removed_models = self._apply_model_ids(
            provider_id, model_ids, checked_at, metadata
        )
        self._touch_provider_status(provider_id, "ok", None, checked_at=checked_at)
        return DiscoveryResult(
            provider_id,
            True,
            model_ids=tuple(model_ids),
            new_models=tuple(new_models),
            removed_models=tuple(removed_models),
            checked_at=checked_at,
            duration_ms=int((checked_at - started) * 1000),
        )

    def _has_credentials(self, provider: Mapping[str, Any]) -> bool:
        resolver = getattr(self.registry, "secret_resolver", None) if self.registry else None
        env_name = provider.get("api_key_env") or ""
        if resolver is None:
            # Standalone catalog: assume the owner configured credentials.
            return True
        resolve = getattr(resolver, "resolve", None)
        if resolve is None:
            return True
        try:
            key = resolve(env_name)
        except Exception:
            return False
        return isinstance(key, str) and bool(key.strip())

    def _discover(
        self, provider_id: str, timeout: int
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        if self._source is not None:
            result = self._source.discover_models(provider_id, timeout=timeout)
        elif self.registry is not None:
            discover = getattr(self.registry, "discover_models", None)
            if discover is None:
                raise CatalogError("Provider registry has no discovery source.")
            result = discover(provider_id, timeout=timeout)
        else:
            raise CatalogError("No model discovery source configured.")
        if not isinstance(result, (list, tuple)):
            raise CatalogError("Discovery source returned a non-list result.")
        ids: list[str] = []
        metadata: dict[str, dict[str, Any]] = {}
        for item in result:
            if isinstance(item, str):
                model_id = item.strip()
                entry: dict[str, Any] = {}
            elif isinstance(item, Mapping):
                raw_id = item.get("id") or item.get("model_id") or item.get("name")
                if not isinstance(raw_id, (str, int)) or isinstance(raw_id, bool):
                    continue
                model_id = str(raw_id).strip()
                entry = {
                    key: value
                    for key, value in item.items()
                    if key not in {"id", "model_id", "name"}
                }
            else:
                continue
            if not model_id:
                continue
            if model_id not in ids:
                ids.append(model_id)
            metadata[model_id] = {**metadata.get(model_id, {}), **entry}
        return ids, metadata

    def _apply_model_ids(
        self,
        provider_id: str,
        model_ids: Sequence[str],
        checked_at: float,
        metadata: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[list[str], list[str]]:
        now = _now(self._clock)
        model_ids = list(model_ids)
        metadata = metadata or {}
        new_models: list[str] = []
        removed_models: list[str] = []
        with self._write_transaction() as conn:
            existing_rows = conn.execute(
                "SELECT model_id, data FROM models WHERE provider_id=?",
                (provider_id,),
            ).fetchall()
            existing = {
                row["model_id"]: _load_row_data(row["data"]) for row in existing_rows
            }
            prow = conn.execute(
                "SELECT data FROM providers WHERE id=?", (provider_id,)
            ).fetchone()
            provider = _load_row_data(prow["data"]) if prow else {}
            for model_id in model_ids:
                if model_id not in existing:
                    record = self._new_model_record(
                        provider_id, model_id, provider, metadata.get(model_id), conn
                    )
                    conn.execute(
                        "INSERT INTO models(provider_id, model_id, data, first_seen_at, "
                        "last_seen_at, last_checked_at, missing_checks) VALUES (?, ?, ?, ?, ?, ?, 0)",
                        (
                            provider_id,
                            model_id,
                            json.dumps(record, ensure_ascii=False, sort_keys=True),
                            now,
                            now,
                            checked_at,
                        ),
                    )
                    new_models.append(model_id)
                else:
                    data = existing[model_id]
                    data["last_seen_at"] = now
                    data["last_checked_at"] = checked_at
                    data["missing_checks"] = 0
                    if data.get("removed_at") is not None:
                        # It came back; restore a catalog state, not a false
                        # "verified" claim.
                        data["removed_at"] = None
                        if data.get("verified") is not True:
                            data["availability"] = "discovered"
                        else:
                            data["availability"] = "available"
                    entry_metadata = metadata.get(model_id)
                    if entry_metadata:
                        data = self._apply_model_metadata(
                            data, entry_metadata, conn, provider_id, model_id, "model", provider
                        )
                    conn.execute(
                        "UPDATE models SET data=?, last_seen_at=?, last_checked_at=?, "
                        "missing_checks=0, removed_at=NULL WHERE provider_id=? AND model_id=?",
                        (
                            json.dumps(data, ensure_ascii=False, sort_keys=True),
                            now,
                            checked_at,
                            provider_id,
                            model_id,
                        ),
                    )
            for model_id, data in existing.items():
                if model_id in model_ids:
                    continue
                missing = int(data.get("missing_checks", 0)) + 1
                data["missing_checks"] = missing
                if missing >= self.missing_checks_limit and data.get("removed_at") is None:
                    data["removed_at"] = now
                    data["availability"] = "removed"
                    removed_models.append(model_id)
                conn.execute(
                    "UPDATE models SET data=?, missing_checks=?, removed_at=? "
                    "WHERE provider_id=? AND model_id=?",
                    (
                        json.dumps(data, ensure_ascii=False, sort_keys=True),
                        missing,
                        data.get("removed_at"),
                        provider_id,
                        model_id,
                    ),
                )
        return new_models, removed_models

    @staticmethod
    def _pricing_from_metadata(
        metadata: Mapping[str, Any],
    ) -> tuple[float | None, float | None, str | None]:
        pricing = metadata.get("pricing")
        if isinstance(pricing, Mapping):
            inp = _non_negative_number(
                pricing.get("input_price_per_million", pricing.get("input"))
            )
            out = _non_negative_number(
                pricing.get("output_price_per_million", pricing.get("output"))
            )
            source = _safe_text(
                pricing.get("source") or pricing.get("pricing_source"), 200
            ) or _safe_text(metadata.get("pricing_source"), 200)
            return inp, out, source
        inp = _non_negative_number(metadata.get("input_price_per_million"))
        out = _non_negative_number(metadata.get("output_price_per_million"))
        source = _safe_text(metadata.get("pricing_source"), 200)
        return inp, out, source

    def _apply_model_metadata(
        self,
        data: dict[str, Any],
        meta: Mapping[str, Any],
        conn: sqlite3.Connection,
        provider_id: str,
        model_id: str,
        scope: str,
        provider: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Merge verified catalog metadata without touching telemetry counters."""
        if not isinstance(meta, Mapping):
            return data
        display = _safe_text(meta.get("display_name") or meta.get("name"), 200)
        if display:
            data["display_name"] = display
        caps = _normalise_capabilities(meta.get("capabilities"))
        if caps is not None:
            data["capabilities"] = list(caps)
            data["capability_source"] = (
                _safe_text(meta.get("capability_source"), 120) or "provider_catalog"
            )
            data["capabilities_verified"] = bool(
                meta.get("capabilities_verified", meta.get("verified", False))
            )
        context = _positive_int(meta.get("context_window"))
        if context is not None:
            data["context_window"] = context
        output = _positive_int(meta.get("max_output_tokens"))
        if output is not None:
            data["max_output_tokens"] = output
        if isinstance(meta.get("streaming"), bool):
            data["streaming"] = meta["streaming"]
        if isinstance(meta.get("structured_output"), bool):
            data["structured_output"] = meta["structured_output"]
        if data.get("streaming") and "streaming" not in data["capabilities"]:
            data["capabilities"].append("streaming")
        if data.get("structured_output") and "structured_output" not in data["capabilities"]:
            data["capabilities"].append("structured_output")
        inp, out, source = self._pricing_from_metadata(meta)
        if inp is not None or out is not None or source:
            data["input_price_per_million"] = inp
            data["output_price_per_million"] = out
            data["pricing_source"] = source or "provider_catalog"
        applied: list[dict[str, Any]] = []
        quotas = meta.get("quotas")
        if isinstance(quotas, list):
            for row in quotas:
                normalized = _quota_from_mapping(row)
                if normalized is None:
                    continue
                normalized["scope"] = scope
                self._upsert_quota_row(
                    conn,
                    scope,
                    provider_id,
                    model_id if scope == "model" else "",
                    normalized,
                    _now(self._clock),
                )
                applied.append(normalized)
        provider_rows = self._quota_rows("provider", provider_id, "")
        data["quotas"] = _merge_quota_rows(
            list(data.get("quotas") or []) + applied, provider_rows
        )
        availability = _safe_text(meta.get("availability"), 40)
        if availability and availability.lower() in AVAILABILITY:
            lowered = availability.lower()
            # Discovery metadata is not execution proof: it cannot claim a
            # model is available/verified.  Negative states remain useful.
            if lowered in {
                "unavailable", "removed", "rate_limited", "auth_error",
                "billing_error", "unknown", "discovered",
            }:
                data["availability"] = lowered
        # ``verified`` means execution-verified; discovery metadata must never
        # upgrade it (a model listed by /models is still unverified).
        limitations = meta.get("limitations")
        if isinstance(limitations, list):
            data["limitations"] = [
                str(item) for item in limitations if isinstance(item, str)
            ][:20]
        known_limits = meta.get("known_limits")
        if isinstance(known_limits, Mapping):
            data["known_limits"] = {
                str(key): value for key, value in list(known_limits.items())[:20]
            }
        terms = _safe_text(meta.get("terms"), 2000)
        if terms:
            data["terms"] = terms
        cost, billing = classify_cost(
            str(provider.get("billing_type") or "unknown"),
            input_price_per_million=inp,
            output_price_per_million=out,
            pricing_source=source or data.get("pricing_source"),
            quota=_primary_quota(data.get("quotas")),
            provider_confirmed_free=False,
        )
        data["cost_class"] = cost
        data["billing"] = billing
        return data

    def _new_model_record(
        self,
        provider_id: str,
        model_id: str,
        provider: Mapping[str, Any],
        metadata: Mapping[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        now = _now(self._clock)
        # The OpenAI-compatible /models endpoint is a chat-model catalog in this
        # platform.  A bare "chat" assumption is recorded explicitly; it is not
        # evidence for tools/vision/reasoning/streaming.
        capabilities = ["chat"] if provider.get("protocol") in {"openai-compatible", "openai"} else []
        quota_rows = self._quota_rows("provider", provider_id, "")
        primary = _primary_quota(quota_rows)
        cost_class, billing = classify_cost(
            str(provider.get("billing_type") or "unknown"),
            input_price_per_million=None,
            output_price_per_million=None,
            pricing_source=None,
            quota=primary,
            provider_confirmed_free=False,
        )
        record = {
            "provider_id": provider_id,
            "model_id": model_id,
            "display_name": model_id,
            "protocol": provider.get("protocol", ""),
            "capabilities": capabilities,
            "capability_source": "protocol_chat_assumption" if capabilities else "unknown",
            "capabilities_verified": False,
            "context_window": None,
            "max_output_tokens": None,
            "streaming": False,
            "structured_output": False,
            "cost_class": cost_class,
            "billing": billing,
            "availability": "discovered",
            "verified": False,
            "success_calls": 0,
            "error_calls": 0,
            "uncertain_results": 0,
            "latency_total_ms": 0.0,
            "latency_ms_avg": None,
            "last_success_at": None,
            "last_error": None,
            "last_error_at": None,
            "terms": provider.get("terms"),
            "limitations": list(provider.get("limitations") or []),
            "known_limits": dict(provider.get("known_limits") or {}),
        }
        if metadata and conn is not None:
            return self._apply_model_metadata(
                record, metadata, conn, provider_id, model_id, "model", provider
            )
        return record

    def discover_all(
        self,
        *,
        timeout: int = 15,
        include_disabled: bool = False,
    ) -> list[DiscoveryResult]:
        self.sync_providers()
        results: list[DiscoveryResult] = []
        for provider in self.providers(include_removed=True):
            if not include_disabled and provider.get("enabled") is False:
                continue
            if provider.get("removed_at") is not None:
                continue
            results.append(self.discover_provider(provider["id"], timeout=timeout))
        return results

    # ------------------------------------------------------- runtime records

    def record_execution(
        self,
        provider_id: str,
        model_id: str,
        *,
        success: bool,
        latency_ms: float | None = None,
        error: str | None = None,
        uncertain: bool = False,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        availability: str | None = None,
    ) -> dict[str, Any] | None:
        """Update counters/availability after one execution (success or failure)."""
        if availability is not None and availability not in AVAILABILITY:
            raise CatalogError(f"Unknown availability: {availability}")
        with self._write_transaction() as conn:
            row = conn.execute(
                "SELECT data, missing_checks FROM models WHERE provider_id=? AND model_id=?",
                (provider_id, model_id),
            ).fetchone()
            if row is None:
                return None
            now = _now(self._clock)
            latency = _as_positive_float(latency_ms)
            data = _load_row_data(row["data"])
            data["last_seen_at"] = now
            data["last_checked_at"] = now
            cleared_missing = False
            if success:
                data["success_calls"] = int(data.get("success_calls", 0)) + 1
                data["last_success_at"] = now
                data["availability"] = "available"
                data["verified"] = True
                data["last_error"] = None
                data["last_error_at"] = None
                data["missing_checks"] = 0
                cleared_missing = True
            else:
                data["error_calls"] = int(data.get("error_calls", 0)) + 1
                data["uncertain_results"] = int(data.get("uncertain_results", 0)) + (1 if uncertain else 0)
                data["last_error"] = _safe_text(error, 300)
                data["last_error_at"] = now
                if uncertain:
                    # Do not claim the model is broken; the outcome is unknown.
                    data["availability"] = "unknown"
                elif str(error or "").startswith("auth:"):
                    data["availability"] = "auth_error"
                elif str(error or "").startswith("billing:"):
                    data["availability"] = "billing_error"
                else:
                    data["availability"] = "unavailable"
            if availability is not None:
                data["availability"] = availability
            if latency is not None:
                data["latency_total_ms"] = float(data.get("latency_total_ms", 0)) + latency
                # Use a simple average over all calls that reported latency.
                reported = int(data.get("latency_samples", 0)) + 1
                data["latency_samples"] = reported
                data["latency_ms_avg"] = round(
                    float(data.get("latency_total_ms", 0)) / reported, 3
                )
            if input_tokens is not None or output_tokens is not None:
                data["last_input_tokens"] = input_tokens
                data["last_output_tokens"] = output_tokens
            safe_cost = _non_negative_number(cost_usd)
            if safe_cost is not None:
                data["last_cost_usd"] = safe_cost
            conn.execute(
                "UPDATE models SET data=?, last_seen_at=?, last_checked_at=?, "
                "missing_checks=? WHERE provider_id=? AND model_id=?",
                (
                    json.dumps(data, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                    0 if cleared_missing else int(row["missing_checks"] or 0),
                    provider_id,
                    model_id,
                ),
            )
        return self.model(provider_id, model_id)

    def mark_unavailable(
        self, provider_id: str, model_id: str, *, reason: str, availability: str = "unavailable"
    ) -> dict[str, Any] | None:
        if availability not in {"unavailable", "auth_error", "billing_error"}:
            raise ValueError("Invalid availability")
        return self.record_execution(
            provider_id,
            model_id,
            success=False,
            error=reason,
            uncertain=False,
            availability=availability,
        )

    def clear_block(self, provider_id: str, model_id: str) -> dict[str, Any] | None:
        """Explicit owner action: clear auth/billing block, not a cooldown."""
        record = self.model(provider_id, model_id)
        if record is None:
            return None
        return self.configure_model(
            provider_id,
            model_id,
            availability="discovered" if record.get("verified") is not True else "available",
            verified=record.get("verified") is True,
        )

    # -------------------------------------------------------------- ratings

    def get_rating(self, role: str, provider_id: str, model_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM ratings WHERE role=? AND provider_id=? AND model_id=?",
                (role, provider_id, model_id),
            ).fetchone()
        if row is None:
            return {
                "role": role,
                "provider_id": provider_id,
                "model_id": model_id,
                "quality": 0.5,
                "basis": "prior",
                "measured": False,
                "sample_size": 0,
                "measured_at": None,
                "notes": "",
            }
        data = _load_row_data(row["data"])
        data.setdefault("measured", data.get("basis") == "measured")
        data.setdefault("sample_size", 0)
        return data

    def set_rating(
        self,
        role: str,
        provider_id: str,
        model_id: str,
        quality: float,
        *,
        basis: str,
        sample_size: int = 0,
        measured_at: float | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if role not in {"planner", "coder", "reviewer", "tester", "general"}:
            raise ValueError(f"Unknown role: {role}")
        if basis not in {"measured", "benchmark", "owner", "prior"}:
            raise ValueError(f"Unknown rating basis: {basis}")
        try:
            score = float(quality)
        except (TypeError, ValueError):
            raise ValueError("quality must be numeric") from None
        if score != score or score in (float("inf"), float("-inf")) or not 0 <= score <= 1:
            raise ValueError("quality must be between 0 and 1")
        if basis == "measured" and sample_size < 1:
            raise ValueError("measured ratings require sample_size >= 1")
        now = _now(self._clock)
        data = {
            "role": role,
            "provider_id": provider_id,
            "model_id": model_id,
            "quality": round(score, 6),
            "basis": basis,
            "measured": basis == "measured",
            "sample_size": int(sample_size),
            "measured_at": measured_at if measured_at is not None else now,
            "notes": _safe_text(notes, 1000) or "",
        }
        with self._write_transaction() as conn:
            conn.execute(
                "INSERT INTO ratings(role, provider_id, model_id, data) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(role, provider_id, model_id) DO UPDATE SET data=excluded.data",
                (role, provider_id, model_id, json.dumps(data, ensure_ascii=False, sort_keys=True)),
            )
        return data

    def ratings(self, role: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT data FROM ratings"
        args: tuple[Any, ...] = ()
        if role is not None:
            sql += " WHERE role=?"
            args = (role,)
        sql += " ORDER BY role, provider_id, model_id"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [_load_row_data(row["data"]) for row in rows]

    # --------------------------------------------------------------- export

    def counts(self) -> CatalogCounts:
        models = self.models(include_removed=True)
        providers = self.providers(include_removed=True)
        free = [m for m in models if m.get("cost_class") in FREE_CLASSES]
        return CatalogCounts(
            providers=len(providers),
            enabled_providers=sum(1 for p in providers if p.get("enabled") is True),
            providers_with_credentials=sum(
                1
                for p in providers
                if p.get("enabled") is True and self._has_credentials(p)
            ),
            models=len(models),
            available_models=sum(1 for m in models if m.get("availability") == "available"),
            unverified_models=sum(1 for m in models if m.get("verified") is not True),
            removed_models=sum(1 for m in models if m.get("removed_at") is not None),
            free_models=len(free),
            permanent_free=sum(1 for m in free if m.get("cost_class") == "PERMANENT_FREE"),
            daily_free=sum(1 for m in free if m.get("cost_class") == "DAILY_FREE"),
            monthly_free=sum(1 for m in free if m.get("cost_class") == "MONTHLY_FREE"),
            trial_credits=sum(1 for m in models if m.get("cost_class") == "TRIAL_CREDITS"),
            paid=sum(1 for m in models if m.get("cost_class") == "PAID"),
            unknown_cost=sum(1 for m in models if m.get("cost_class") == "UNKNOWN"),
            quotas_known=sum(1 for m in models if m.get("quotas")),
            quotas_unknown=sum(
                1 for m in models if not m.get("quotas")
            ),
        )

    def snapshot(self) -> dict[str, Any]:
        providers = self.providers(include_removed=True)
        models = self.models(include_removed=True)
        counts = self.counts()
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": _utc_iso(_now(self._clock)),
            "state_home": str(self.state_home),
            "summary": {
                **counts.__dict__,
                "providers_configured": len(providers),
                "providers_enabled": counts.enabled_providers,
                "providers_with_credentials": counts.providers_with_credentials,
                "models_discovered": counts.models,
                "models_available": counts.available_models,
                "models_unverified": counts.unverified_models,
                "free_models": counts.free_models,
                "removed_models": counts.removed_models,
                "quotas_known": counts.quotas_known,
                "quotas_unknown": counts.quotas_unknown,
            },
            "providers": [
                {
                    "provider_id": p.get("id"),
                    "label": p.get("label"),
                    "protocol": p.get("protocol"),
                    "base_url": p.get("base_url"),
                    "api_key_env": p.get("api_key_env"),
                    "billing_type": p.get("billing_type"),
                    "enabled": p.get("enabled"),
                    "concurrency_limit": p.get("concurrency_limit"),
                    "connection_state": p.get("last_status", "unknown"),
                    "last_checked_at": _utc_iso(p.get("last_checked_at")),
                    "last_error": p.get("last_error"),
                    "missing_checks": p.get("missing_checks", 0),
                    "removed_at": _utc_iso(p.get("removed_at")),
                    "terms": p.get("terms"),
                    "limitations": p.get("limitations") or [],
                    "known_limits": p.get("known_limits") or {},
                    "quotas": p.get("quotas") or [],
                    "models": [
                        m for m in models if m.get("provider_id") == p.get("id")
                    ],
                }
                for p in providers
            ],
            "models": models,
            "ratings": self.ratings(),
        }

    def export_json(self, path: Path | str | None = None) -> dict[str, Any]:
        target = Path(path) if path is not None else self.export_path
        data = self.snapshot()
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.is_symlink():
            raise CatalogError("Catalog export path must not be a symlink.")
        fd, temp_name = tempfile.mkstemp(prefix=".catalog-export.", dir=str(target.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
            os.chmod(target, 0o600)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        return data

    def diagnostics(self) -> dict[str, Any]:
        models = self.models(include_removed=True)
        providers = self.providers(include_removed=True)
        unknown_pricing = [
            f"{m['provider_id']}/{m['model_id']}"
            for m in models
            if m.get("cost_class") == "UNKNOWN"
        ]
        unverified = [
            f"{m['provider_id']}/{m['model_id']}"
            for m in models
            if m.get("verified") is not True
        ]
        removed = [
            f"{m['provider_id']}/{m['model_id']}"
            for m in models
            if m.get("removed_at") is not None
        ]
        stale = [
            f"{m['provider_id']}/{m['model_id']}"
            for m in models
            if m.get("stale") and m.get("removed_at") is None
        ]
        quota_unknown = [
            f"{m['provider_id']}/{m['model_id']}"
            for m in models
            if not m.get("quotas")
        ]
        provider_errors = [
            {
                "provider_id": p.get("id"),
                "status": p.get("last_status"),
                "error": p.get("last_error"),
            }
            for p in providers
            if p.get("last_status") not in {None, "ok", "disabled", "no_credentials"}
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": _utc_iso(_now(self._clock)),
            "counts": self.counts().__dict__,
            "unknown_pricing": unknown_pricing,
            "unverified_models": unverified,
            "removed_models": removed,
            "stale_models": stale,
            "models_without_quota": quota_unknown,
            "provider_errors": provider_errors,
            "rating_count": len(self.ratings()),
        }

    def render_diagnostics(self) -> str:
        data = self.diagnostics()
        counts = data["counts"]
        lines = [
            "AI Team model catalog diagnostics",
            f"Generated: {data['generated_at']}",
            f"Providers: {counts['providers']} "
            f"(enabled {counts['enabled_providers']}, with credentials {counts['providers_with_credentials']})",
            f"Models: {counts['models']} "
            f"(available {counts['available_models']}, unverified {counts['unverified_models']}, "
            f"removed {counts['removed_models']})",
            f"Cost: permanent-free {counts['permanent_free']}, daily-free {counts['daily_free']}, "
            f"monthly-free {counts['monthly_free']}, trial {counts['trial_credits']}, "
            f"paid {counts['paid']}, unknown {counts['unknown_cost']}",
            f"Quotas: known on {counts['quotas_known']} models, missing on {counts['quotas_unknown']}",
        ]
        if data["unverified_models"]:
            lines.append(f"Unverified models ({len(data['unverified_models'])}): "
                         + ", ".join(data["unverified_models"][:20]))
        if data["unknown_pricing"]:
            lines.append(f"Unknown pricing ({len(data['unknown_pricing'])}): "
                         + ", ".join(data["unknown_pricing"][:20]))
        if data["models_without_quota"]:
            lines.append(f"No quota data ({len(data['models_without_quota'])}): "
                         + ", ".join(data["models_without_quota"][:20]))
        if data["stale_models"]:
            lines.append(f"Stale models ({len(data['stale_models'])}): "
                         + ", ".join(data["stale_models"][:20]))
        if data["removed_models"]:
            lines.append(f"Removed models ({len(data['removed_models'])}): "
                         + ", ".join(data["removed_models"][:20]))
        if data["provider_errors"]:
            lines.append("Provider errors:")
            lines.extend(
                f"- {item['provider_id']}: {item['status']} — {item['error']}"
                for item in data["provider_errors"][:20]
            )
        return "\n".join(lines)

    # --------------------------------------------------------------- helpers

    def _touch_provider_status(
        self,
        provider_id: str,
        status: str,
        error: str | None,
        *,
        checked_at: float | None = None,
    ) -> None:
        now = _now(self._clock)
        with self._write_transaction() as conn:
            conn.execute(
                "UPDATE providers SET last_status=?, last_error=?, "
                "last_checked_at=COALESCE(?, ?), last_seen_at=MAX(last_seen_at, ?) "
                "WHERE id=?",
                (
                    status,
                    _safe_text(error, 500),
                    checked_at,
                    now,
                    now,
                    provider_id,
                ),
            )

    def _discover_source_for_test(self) -> ModelSource | None:
        return self._source


def _as_positive_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return None
    return number