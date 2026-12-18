"""Typed Router failures with stable, local-only diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ai_team.router_policy import RouterPolicyError


class RouterSafetyError(RuntimeError):
    """Base class for errors that must pause the pipeline instead of falling back."""


class RouterConfigError(RouterSafetyError, RouterPolicyError):
    pass


class RouterAuthError(RouterSafetyError):
    pass


class RouterBillingError(RouterSafetyError):
    pass


class RouterQuotaError(RouterSafetyError):
    pass


@dataclass(frozen=True)
class RouterRateLimitError(RouterSafetyError):
    provider: str
    retry_after: float | None = None
    status: int = 429

    def __str__(self) -> str:
        suffix = f"; повтор после {self.retry_after:g} с" if self.retry_after else ""
        return f"HTTP {self.status} rate limit для {self.provider}{suffix}"


@dataclass(frozen=True)
class RouterTransientError(RouterSafetyError):
    provider: str
    status: int
    retry_after: float | None = None

    def __str__(self) -> str:
        suffix = f"; повтор после {self.retry_after:g} с" if self.retry_after else ""
        return f"HTTP {self.status} для {self.provider}{suffix}"


def retry_after_of(exc: BaseException) -> float | None:
    """Read Retry-After from typed or duck-typed provider errors, bounded locally."""
    value = getattr(exc, "retry_after", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if numeric < 0 or numeric != numeric or numeric == float("inf"):
        return None
    return min(numeric, 24 * 60 * 60.0)


def status_of(exc: BaseException) -> int | None:
    value = getattr(exc, "status", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def category_of(exc: BaseException) -> str:
    value = getattr(exc, "category", None)
    return value.lower() if isinstance(value, str) else ""


def classify_router_error(exc: BaseException) -> RouterSafetyError | None:
    """Convert a provider error into an AI Team safety error without exposing response text."""
    if isinstance(exc, RouterSafetyError):
        return exc
    status = status_of(exc)
    category = category_of(exc)
    provider = str(getattr(exc, "provider", "router"))[:40]
    retry_after = retry_after_of(exc)
    if status == 401 or category in {"invalid_key", "permission_denied"}:
        return RouterAuthError("Ключ или права доступа Router требуют проверки владельца.")
    # HTTP 429 remains a retryable route-level quota/rate signal. The
    # orchestrator records its cooldown and may try another approved free route;
    # if none are ready, the task pauses until the stored retry time.
    if status == 429:
        return RouterRateLimitError(provider, retry_after, status=429)
    if status == 402 or category in {"billing_required", "quota_or_billing", "quota_exhausted"}:
        return RouterBillingError("Провайдер сообщил об оплате или квоте; автоматический платный fallback запрещён.")
    if "rate_limit" in category:
        return RouterRateLimitError(provider, retry_after)
    if status in {408, 409, 425, 500, 502, 503, 504}:
        return RouterTransientError(provider, status or 500, retry_after)
    return None


def safe_error_summary(exc: BaseException, limit: int = 200) -> str:
    """Return a bounded generic diagnostic; never return raw provider response text."""
    classified = classify_router_error(exc)
    if classified is not None:
        return str(classified)[:limit]
    name = exc.__class__.__name__
    return name[:limit]
