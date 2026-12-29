"""Typed Router failures with stable, serializable, local-only diagnostics."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
from typing import Any

from ai_team.router_policy import RouterPolicyError
from ai_team.secret_scan import contains_secret_like_text


def _safe_field(value: Any, limit: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return None
    if contains_secret_like_text(value):
        return None
    return value[:limit]


_SENSITIVE_DIAG_KEYS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "x-goog-api-key", "x-api-key", "api-key",
})


def _safe_code(value: Any) -> str | None:
    """Provider codes may be ints (e.g. 429) or short strings; bound both."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    if not text or len(text) > 40 or any(ord(char) < 32 for char in text):
        return None
    if contains_secret_like_text(text):
        return None
    return text


def _safe_rate_limits(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key, item in list(value.items())[:8]:
        if not isinstance(key, str):
            continue
        name = key.strip().lower()
        if (
            not name
            or len(name) > 60
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,59}", name)
            or name in _SENSITIVE_DIAG_KEYS
        ):
            continue
        text = _safe_code(item) if isinstance(item, (int, float)) and not isinstance(item, bool) else _safe_field(item, 40)
        if text is not None:
            cleaned[name] = text
    return cleaned


def _safe_retry_after(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return min(numeric, 24 * 60 * 60.0)


def _diagnostics_of(exc: BaseException) -> dict[str, Any]:
    """Read bounded upstream diagnostics from a typed/duck-typed error."""
    generation_id = _safe_field(getattr(exc, "generation_id", None), 80)
    if generation_id is None:
        generation_id = _safe_field(getattr(exc, "request_id", None), 80)
    return {
        "provider_name": _safe_field(getattr(exc, "provider_name", None), 80),
        "provider_code": _safe_code(getattr(exc, "provider_code", None)),
        "error_type": _safe_field(getattr(exc, "error_type", None), 80),
        "generation_id": generation_id,
        "rate_limits": _safe_rate_limits(getattr(exc, "rate_limits", None)),
    }


def _diagnostics_suffix(exc: Any) -> str:
    parts: list[str] = []
    provider_name = _safe_field(getattr(exc, "provider_name", None), 80)
    if provider_name:
        parts.append(f"provider_name={provider_name}")
    provider_code = _safe_code(getattr(exc, "provider_code", None))
    if provider_code:
        parts.append(f"provider_code={provider_code}")
    generation_id = _safe_field(getattr(exc, "generation_id", None), 80)
    if generation_id:
        parts.append(f"generation_id={generation_id}")
    return ("; " + "; ".join(parts)) if parts else ""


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
        provider_name: str | None = None,
        provider_code: str | int | float | None = None,
        error_type: str | None = None,
        generation_id: str | None = None,
        rate_limits: dict[str, Any] | None = None,
        uncertain_result: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status if isinstance(status, int) and not isinstance(status, bool) else None
        self.provider = _safe_field(provider, 40)
        self.model = _safe_field(model, 120)
        self.uncertain_result = uncertain_result is True
        # Bounded upstream diagnostics; never credentials or response text.
        self.provider_name = _safe_field(provider_name, 80)
        self.provider_code = _safe_code(provider_code)
        self.error_type = _safe_field(error_type, 80)
        self.generation_id = _safe_field(generation_id, 80)
        self.rate_limits = _safe_rate_limits(rate_limits)

    @property
    def request_id(self) -> str | None:
        return getattr(self, "generation_id", None)

    def to_record(self) -> dict[str, Any]:
        """Return a versioned task-store payload; never includes provider response text."""
        retry_after = getattr(self, "retry_after", None)
        if (
            isinstance(retry_after, bool)
            or not isinstance(retry_after, (int, float))
            or not math.isfinite(float(retry_after))
        ):
            retry_after = None
        else:
            retry_after = min(max(float(retry_after), 0.0), 24 * 60 * 60.0)
        status = getattr(self, "status", None)
        if not isinstance(status, int) or isinstance(status, bool):
            status = None
        diagnostics = _diagnostics_of(self)
        return {
            "schema_version": 1,
            "type": type(self).__name__,
            "code": self.code,
            "status": status,
            "provider": _safe_field(getattr(self, "provider", None), 40),
            "model": _safe_field(getattr(self, "model", None), 120),
            "provider_name": diagnostics["provider_name"],
            "provider_code": diagnostics["provider_code"],
            "error_type": diagnostics["error_type"],
            "generation_id": diagnostics["generation_id"],
            "rate_limits": diagnostics["rate_limits"],
            "retryable": bool(self.retryable),
            "requires_user_action": bool(self.requires_user_action),
            "uncertain_result": bool(getattr(self, "uncertain_result", False)),
            "retry_after": retry_after,
        }


class RouterConfigError(RouterSafetyError, RouterPolicyError):
    code = "router_configuration"


class PlannerTokenLimit(RouterConfigError):
    """A local ledger refusal, before any attempt on this route."""
    category = "rate_limit"
    not_sent = True
    code = "planner_local_tpm"

    def __init__(self, provider, model, estimate, limit):
        self.oversized = estimate > limit
        reason = "запрос не помещается" if self.oversized else "окно занято"
        super().__init__(
            f"Локальный TPM: {reason}, нужно {estimate}, лимит {limit} токенов/мин.",
            provider=provider, model=model,
            error_type="LocalTPMTooLarge" if self.oversized else "LocalTPMBusy",
        )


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
    model: str | None = None
    provider_name: str | None = None
    provider_code: str | int | float | None = None
    error_type: str | None = None
    generation_id: str | None = None
    rate_limits: dict[str, str] = field(default_factory=dict, compare=False, hash=False)
    uncertain_result: bool = field(default=False, compare=False, hash=False)
    # Optional local reason (e.g. "локальный лимит: ... токенов в минуту") for
    # typed rate-limit errors raised before any HTTP request; shown in __str__.
    detail: str | None = None

    code = "rate_limited"
    retryable = True
    requires_user_action = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", _safe_field(self.provider, 40) or "router")
        object.__setattr__(self, "retry_after", _safe_retry_after(self.retry_after))
        object.__setattr__(
            self, "status",
            self.status if isinstance(self.status, int) and not isinstance(self.status, bool) else 429,
        )
        object.__setattr__(self, "model", _safe_field(self.model, 120))
        object.__setattr__(self, "provider_name", _safe_field(self.provider_name, 80))
        object.__setattr__(self, "provider_code", _safe_code(self.provider_code))
        object.__setattr__(self, "error_type", _safe_field(self.error_type, 80))
        object.__setattr__(self, "generation_id", _safe_field(self.generation_id, 80))
        object.__setattr__(self, "rate_limits", _safe_rate_limits(self.rate_limits))
        object.__setattr__(self, "uncertain_result", self.uncertain_result is True)

    def __str__(self) -> str:
        suffix = f"; повтор после {self.retry_after:g} с" if self.retry_after else ""
        detail = f"; {self.detail}" if self.detail else ""
        return f"HTTP {self.status} rate limit для {self.provider}{suffix}{detail}{_diagnostics_suffix(self)}"


@dataclass(frozen=True)
class RouterTransientError(RouterSafetyError):
    provider: str
    status: int
    retry_after: float | None = None
    model: str | None = None
    provider_name: str | None = None
    provider_code: str | int | float | None = None
    error_type: str | None = None
    generation_id: str | None = None
    rate_limits: dict[str, str] = field(default_factory=dict, compare=False, hash=False)
    uncertain_result: bool = field(default=False, compare=False, hash=False)

    code = "provider_transient"
    retryable = True
    requires_user_action = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", _safe_field(self.provider, 40) or "router")
        object.__setattr__(
            self, "status",
            self.status if isinstance(self.status, int) and not isinstance(self.status, bool) else 503,
        )
        object.__setattr__(self, "retry_after", _safe_retry_after(self.retry_after))
        object.__setattr__(self, "model", _safe_field(self.model, 120))
        object.__setattr__(self, "provider_name", _safe_field(self.provider_name, 80))
        object.__setattr__(self, "provider_code", _safe_code(self.provider_code))
        object.__setattr__(self, "error_type", _safe_field(self.error_type, 80))
        object.__setattr__(self, "generation_id", _safe_field(self.generation_id, 80))
        object.__setattr__(self, "rate_limits", _safe_rate_limits(self.rate_limits))
        object.__setattr__(self, "uncertain_result", self.uncertain_result is True)

    def __str__(self) -> str:
        suffix = f"; повтор после {self.retry_after:g} с" if self.retry_after else ""
        return f"HTTP {self.status} для {self.provider}{suffix}{_diagnostics_suffix(self)}"


def retry_after_of(exc: BaseException) -> float | None:
    """Read Retry-After from typed or duck-typed provider errors, bounded locally."""
    value = getattr(exc, "retry_after", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return min(numeric, 24 * 60 * 60.0)


def status_of(exc: BaseException) -> int | None:
    value = getattr(exc, "status", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def category_of(exc: BaseException) -> str:
    value = getattr(exc, "category", None)
    return value.lower() if isinstance(value, str) else ""


def is_uncertain_router_error(exc: BaseException) -> bool:
    """True when a transmitted request's outcome cannot be known safely.

    Definite HTTP 429 remains certain (the provider answered and did not
    execute the request) and is the sole HTTP response that may fall back.
    Transmitted 408/409/425 and 5xx responses, timeouts and post-send
    transport/malformed-response failures are uncertain and must never be
    repeated or fallen back automatically. An uncertain 429 (flagged by
    the transport) is therefore terminal too.
    """
    if getattr(exc, "uncertain_result", False) is True:
        return True
    if category_of(exc) in {"timeout_uncertain", "network_uncertain"}:
        return True
    status = status_of(exc)
    return status is not None and status != 429 and (
        status in {408, 409, 425} or status >= 500
    )


def classify_router_error(exc: BaseException) -> RouterSafetyError | None:
    """Classify by typed attributes/status, never by provider message text."""
    if isinstance(exc, RouterSafetyError):
        return exc
    status = status_of(exc)
    category = category_of(exc)
    provider = _safe_field(getattr(exc, "provider", None), 40)
    model = _safe_field(getattr(exc, "model", None), 120)
    retry_after = retry_after_of(exc)
    diagnostics = _diagnostics_of(exc)
    uncertain = is_uncertain_router_error(exc)

    # HTTP status is authoritative. In particular, an ambiguous or
    # provider-controlled response category must never reclassify HTTP 403
    # as billing and unlock a different route.
    if status in {401, 403}:
        return RouterAuthError(
            "Ключ или права доступа Router требуют проверки владельца.",
            status=status, provider=provider, model=model,
            uncertain_result=uncertain, **diagnostics,
        )
    if status == 402:
        return RouterBillingError(
            "Провайдер сообщил об оплате; автоматический платный fallback запрещён.",
            status=status, provider=provider, model=model,
            uncertain_result=uncertain, **diagnostics,
        )
    # A definite 429 is handled as a per-route rate/quota limit, even when a
    # provider labels its body "quota_exhausted". Do not retry that route;
    # only another exact owner-approved Gemini/OpenRouter route may be tried.
    # The exact upstream cause (RPM/TPM/quota) is only reported when the
    # provider itself supplied it via the preserved diagnostic fields; a
    # bare 429 stays a generic rate-limit classification. An *uncertain*
    # 429 is different: classify as transient-but-uncertain so callers stop
    # instead of falling back.
    if status == 429 and not uncertain:
        return RouterRateLimitError(
            provider or "router", retry_after, status=429, model=model, **diagnostics,
        )
    if category in {"invalid_key", "permission_denied", "paid_permission_denied"}:
        return RouterAuthError(
            "Ключ или права доступа Router требуют проверки владельца.",
            status=status, provider=provider, model=model,
            uncertain_result=uncertain, **diagnostics,
        )
    if category in {"billing_required", "quota_or_billing", "quota_exhausted"}:
        return RouterBillingError(
            "Провайдер сообщил об оплате или квоте; автоматический платный fallback запрещён.",
            status=status, provider=provider, model=model,
            uncertain_result=uncertain, **diagnostics,
        )
    if "rate_limit" in category and not uncertain:
        return RouterRateLimitError(
            provider or "router", retry_after,
            status=status if status is not None else 429,
            model=model, **diagnostics,
        )
    if status in {408, 409, 425, 429, 500, 502, 503, 504}:
        return RouterTransientError(
            provider or "router", status, retry_after, model=model,
            uncertain_result=uncertain, **diagnostics,
        )
    if uncertain:
        return RouterTransientError(
            provider or "router", status if status is not None else 503,
            retry_after, model=model, uncertain_result=True, **diagnostics,
        )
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
