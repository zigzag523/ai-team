"""Typed Router failures with stable, serializable, local-only diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from ai_team.router_policy import RouterPolicyError


def _safe_field(value: Any, limit: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return None
    return value[:limit]


def _record_retry_after(value: Any) -> float | None:
    """Bound a retry_after hint to [0, 24h] without ever raising.

    ``float(10**1000)`` raises OverflowError, so huge integers are compared as
    ints (exact) and only then clamped; non-finite floats stay invalid (None),
    matching the historical behaviour for NaN/Infinity.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return float(min(max(value, 0), 24 * 60 * 60))
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), 24 * 60 * 60.0)


class RouterSafetyError(RuntimeError):
    """Base class for failures that must stop automatic route fallback."""

    code = "router_safety"
    retryable = False
    requires_user_action = True

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status if isinstance(status, int) and not isinstance(status, bool) else None
        self.provider = _safe_field(provider, 40)
        self.model = _safe_field(model, 120)

    def to_record(self) -> dict[str, Any]:
        """Return a versioned task-store payload; never includes provider response text."""
        retry_after = _record_retry_after(getattr(self, "retry_after", None))
        status = getattr(self, "status", None)
        if not isinstance(status, int) or isinstance(status, bool):
            status = None
        return {
            "schema_version": 1,
            "type": type(self).__name__,
            "code": self.code,
            "status": status,
            "provider": _safe_field(getattr(self, "provider", None), 40),
            "model": _safe_field(getattr(self, "model", None), 120),
            "retryable": bool(self.retryable),
            "requires_user_action": bool(self.requires_user_action),
            "retry_after": retry_after,
        }


class RouterConfigError(RouterSafetyError, RouterPolicyError):
    code = "router_configuration"


class RouterAuthError(RouterSafetyError):
    """Authentication or permission failure; never retry until owner intervention."""

    code = "auth_required"


class RouterBillingError(RouterSafetyError):
    """Billing/access entitlement failure; never switch to a paid route automatically."""

    code = "billing_required"


class RouterQuotaError(RouterSafetyError):
    code = "quota_exhausted"


@dataclass(frozen=True)
class RouterRateLimitError(RouterSafetyError):
    provider: str
    retry_after: float | None = None
    status: int = 429

    code = "rate_limited"
    retryable = True
    requires_user_action = False

    def __str__(self) -> str:
        try:
            suffix = f"; повтор после {self.retry_after:g} с" if self.retry_after else ""
        except (OverflowError, TypeError, ValueError):
            # ``{10**1000:g}`` overflows float formatting; never let message
            # rendering crash classification, status or Telegram surfaces.
            suffix = ""
        return f"HTTP {self.status} rate limit для {self.provider}{suffix}"


@dataclass(frozen=True)
class RouterTransientError(RouterSafetyError):
    provider: str
    status: int
    retry_after: float | None = None

    code = "provider_transient"
    retryable = True
    requires_user_action = False

    def __str__(self) -> str:
        try:
            suffix = f"; повтор после {self.retry_after:g} с" if self.retry_after else ""
        except (OverflowError, TypeError, ValueError):
            suffix = ""
        return f"HTTP {self.status} для {self.provider}{suffix}"


def retry_after_of(exc: BaseException) -> float | None:
    """Read Retry-After from typed or duck-typed provider errors, bounded locally."""
    value = getattr(exc, "retry_after", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Overflow-safe: float(10**1000) raises OverflowError; huge int hints clamp
    # to the 24h bound exactly like 10**12 already does.
    if isinstance(value, int):
        if value < 0:
            return None
        return float(min(value, 24 * 60 * 60))
    if not math.isfinite(value) or value < 0:
        return None
    return min(value, 24 * 60 * 60.0)


def status_of(exc: BaseException) -> int | None:
    value = getattr(exc, "status", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def category_of(exc: BaseException) -> str:
    value = getattr(exc, "category", None)
    return value.lower() if isinstance(value, str) else ""


def classify_router_error(exc: BaseException) -> RouterSafetyError | None:
    """Classify by typed attributes/status, never by provider message text."""
    if isinstance(exc, RouterSafetyError):
        return exc
    status = status_of(exc)
    category = category_of(exc)
    provider = _safe_field(getattr(exc, "provider", None), 40)
    model = _safe_field(getattr(exc, "model", None), 120)
    retry_after = retry_after_of(exc)

    # HTTP status is authoritative. In particular, an ambiguous or
    # provider-controlled response category must never reclassify HTTP 403
    # as billing and unlock a different route.
    if status in {401, 403}:
        return RouterAuthError(
            "Ключ или права доступа Router требуют проверки владельца.",
            status=status, provider=provider, model=model,
        )
    if status == 402:
        return RouterBillingError(
            "Провайдер сообщил об оплате; автоматический платный fallback запрещён.",
            status=status, provider=provider, model=model,
        )
    # A 429 is always handled as a per-route rate/quota limit, even when a
    # provider labels its body "quota_exhausted". Do not retry that route;
    # only another exact owner-approved Gemini/OpenRouter route may be tried.
    if status == 429:
        return RouterRateLimitError(provider or "router", retry_after, status=429)
    if category in {"invalid_key", "permission_denied"}:
        return RouterAuthError(
            "Ключ или права доступа Router требуют проверки владельца.",
            status=status, provider=provider, model=model,
        )
    if category in {"billing_required", "quota_or_billing", "quota_exhausted"}:
        return RouterBillingError(
            "Провайдер сообщил об оплате или квоте; автоматический платный fallback запрещён.",
            status=status, provider=provider, model=model,
        )
    if "rate_limit" in category:
        return RouterRateLimitError(provider or "router", retry_after)
    if status in {408, 409, 425, 500, 502, 503, 504}:
        return RouterTransientError(provider or "router", status, retry_after)
    return None


def router_error_record(exc: BaseException) -> dict[str, Any] | None:
    """Return a safe structured error record for persistence by the Orchestrator."""
    classified = classify_router_error(exc)
    return classified.to_record() if classified is not None else None


def safe_error_summary(exc: BaseException, limit: int = 200) -> str:
    """Return a bounded generic diagnostic; never return raw provider response text."""
    classified = classify_router_error(exc)
    if classified is not None:
        return str(classified)[:limit]
    return exc.__class__.__name__[:limit]
