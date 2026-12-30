"""One bounded Router request: eligibility, fallback, cooldown, budget, typed pause.

Slice 1 of ticket #111. The module composes the existing policy, cooldown and
budget primitives behind injected callables; it does not modify ModelRouter,
the orchestrator or the policy/cooldown/budget implementations in this slice.

All decisions are offline: :func:`plan` performs no provider call and only reads
the catalogue/policy through the injected readiness callable (default: an
offline ProviderRegistry check). :func:`execute` takes an injected transport and
is the only place a route can be dispatched.

Failure contract:
- unreadable/invalid ``router.json`` or ``ai-team-policy.json`` pauses with
  :attr:`PauseCause.CONFIG_INVALID` instead of raising (#199);
- a reservation is released only with proven ``not_sent=True`` (#198);
- an uncertain or terminal transport outcome (uncertain 5xx/timeout, auth,
  billing) never falls back to another route (#184);
- every public reason/failure string is redacted before it is stored (#205).
"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from ai_team.router_budget import (
    RouterBudgetError,
    release_router_budget,
    reserve_router_budget,
    settle_router_budget,
)
from ai_team.router_cooldowns import route_retry_at
from ai_team.router_errors import (
    RouterRateLimitError,
    RouterTransientError,
    classify_router_error,
    is_uncertain_router_error,
)
from ai_team.router_policy import approved_paid_routes, load_policy
from ai_team.router_selection import classify_task_complexity, rank_free_routes
from ai_team.secret_scan import contains_secret_like_text

VALID_CAPABILITIES = frozenset(
    {"chat", "streaming", "structured_output", "tools", "vision", "json_mode", "reasoning", "fast"}
)

DEFAULT_MAX_OUTPUT_TOKENS = 512


class PauseCause(str, Enum):
    NO_ELIGIBLE_ROUTE = "no_eligible_route"
    ROUTE_COOLDOWN = "route_cooldown"
    BUDGET_EXHAUSTED = "budget_exhausted"
    PAID_CONSENT_REQUIRED = "paid_consent_required"
    CAPABILITY_UNSUPPORTED = "capability_unsupported"
    TRANSPORT_UNAVAILABLE = "transport_unavailable"
    CONFIG_INVALID = "config_invalid"


Readiness = Callable[..., tuple[bool, tuple[str, ...], str | None]]
BudgetReserve = Callable[[int, int, int], dict]
BudgetSettle = Callable[[dict, int | None, int], None]
# A release is only valid for a proven not-sent reservation: the callable must
# accept ``not_sent=True`` (the real primitive is keyword-only).
BudgetRelease = Callable[..., None]

_REDACTED = "<redacted: secret-like diagnostic>"


class _ConfigLoadError(Exception):
    """External router configuration could not be read or validated (#199)."""


def _safe_exception_text(exc: BaseException, limit: int = 300) -> str:
    """Bounded exception text with secret-like content removed (#205)."""
    try:
        raw = str(exc)
    except Exception:  # noqa: BLE001 — a broken __str__ must not leak or crash
        raw = ""
    if raw and contains_secret_like_text(raw):
        raw = _REDACTED
    text = f"{type(exc).__name__}: {raw}" if raw else type(exc).__name__
    return text[:limit]


def _is_terminal_route_error(exc: BaseException) -> bool:
    """True when a transport failure must stop all further dispatch (#184).

    Uncertain outcomes (post-send 5xx/408/409/425, timeout, network-uncertain)
    and typed safety failures (auth, billing, quota, configuration) are
    terminal. A definite 429 is the only HTTP failure that may fall back.
    """
    if is_uncertain_router_error(exc):
        return True
    classified = classify_router_error(exc)
    if isinstance(classified, (RouterRateLimitError, RouterTransientError)):
        return False
    return classified is not None


@dataclass(frozen=True)
class TransportResponse:
    text: str
    usage: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class Transport(Protocol):
    def complete(
        self,
        route: Mapping[str, str],
        prompt: str,
        system: str,
        max_output_tokens: int,
    ) -> TransportResponse:
        """Complete one bounded request on ``route``; must not retry internally."""
        ...


@dataclass(frozen=True)
class RouteRequest:
    """The bounded unit: one role/prompt and at most ``max_attempts`` routes."""

    role: str
    prompt: str
    system: str = ""
    max_attempts: int = 3
    max_output_tokens: int | None = None
    required_capabilities: tuple[str, ...] = ("chat",)
    allow_paid: bool = False
    config: Mapping[str, Any] | None = None
    policy: Mapping[str, Any] | None = None
    clock: Callable[[], float] = time.time
    cooldown_lookup: Callable[[str, str], float | None] | None = None
    readiness: Readiness | None = None
    budget_reserve: BudgetReserve | None = None
    budget_settle: BudgetSettle | None = None
    budget_release: BudgetRelease | None = None
    transport: Transport | None = None
    task_id: str | None = None


@dataclass(frozen=True)
class RouteDecision:
    """Outcome of :func:`plan`: ordered candidates, selected routes and typed pause."""

    status: str  # "planned" | "paused"
    cause: PauseCause | None = None
    routes: tuple[dict[str, str], ...] = ()
    selected: tuple[dict[str, str], ...] = ()
    skipped: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    retry_at: float | None = None
    budget_ticket: dict[str, Any] | None = None


@dataclass(frozen=True)
class RouteResult:
    text: str
    route: dict[str, str]
    attempts: int
    usage: dict[str, Any]
    decision: RouteDecision


@dataclass(frozen=True)
class RouteFailure:
    reasons: tuple[str, ...]
    attempts: int
    decision: RouteDecision


@dataclass(frozen=True)
class RouteOutcome:
    status: str  # "ok" | "paused" | "failed"
    decision: RouteDecision
    result: RouteResult | None = None
    failure: RouteFailure | None = None


def _config_routes(request: RouteRequest) -> list[dict[str, str]]:
    if request.config is not None:
        config = request.config
    else:
        from llm_router import load_config

        try:
            config = load_config()
        except Exception as exc:  # noqa: BLE001 — any unreadable config becomes a typed pause
            raise _ConfigLoadError(f"router.json: {_safe_exception_text(exc)}") from exc
    roles = config.get("roles", {}) if isinstance(config, dict) else {}
    entries = roles.get(request.role, [])
    routes: list[dict[str, str]] = []
    for item in entries or []:
        if isinstance(item, dict) and isinstance(item.get("provider"), str) and isinstance(item.get("model"), str):
            routes.append({"provider": item["provider"], "model": item["model"]})
    return routes


def _policy_free_routes(request: RouteRequest) -> list[dict[str, str]]:
    if request.policy is not None:
        policy = request.policy
    else:
        try:
            policy = load_policy()
        except Exception as exc:  # noqa: BLE001 — any unreadable policy becomes a typed pause
            raise _ConfigLoadError(f"ai-team-policy.json: {_safe_exception_text(exc)}") from exc
    entries = (policy.get("router_free_routes") or {}).get(request.role, [])
    routes: list[dict[str, str]] = []
    for item in entries or []:
        if isinstance(item, dict) and isinstance(item.get("provider"), str) and isinstance(item.get("model"), str):
            routes.append({"provider": item["provider"], "model": item["model"]})
    return routes


def _candidate_routes(
    request: RouteRequest,
) -> tuple[list[dict[str, str]], tuple[str, ...], bool]:
    """Return (ranked-input candidates, reasons, all_configured_blocked_by_consent)."""
    configured = _config_routes(request)
    free = _policy_free_routes(request)
    free_pairs = {(route["provider"], route["model"]) for route in free}
    selected = [route for route in configured if (route["provider"], route["model"]) in free_pairs]
    unapproved = [route for route in configured if (route["provider"], route["model"]) not in free_pairs]
    reasons: list[str] = []

    if request.allow_paid:
        try:
            paid = [dict(route) for route in approved_paid_routes(request.role, request.config)]
        except Exception as exc:  # noqa: BLE001 — policy/registry failure fails closed
            reasons.append(f"paid routes unavailable: {_safe_exception_text(exc)}")
            paid = []
        paid_pairs = {(route["provider"], route["model"]) for route in paid}
        for route in paid:
            if route not in selected:
                selected.append(route)
        for route in unapproved:
            if (route["provider"], route["model"]) in paid_pairs:
                continue
            reasons.append(
                f"{route['provider']}/{route['model']}: not approved for paid use by the role/provider"
            )
    else:
        for route in unapproved:
            reasons.append(
                f"{route['provider']}/{route['model']}: route requires per-call paid consent "
                "or explicit owner approval"
            )

    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for route in selected:
        pair = (route["provider"], route["model"])
        if pair in seen:
            continue
        seen.add(pair)
        deduped.append(route)
    blocked_only = bool(unapproved) and not deduped
    return deduped, tuple(reasons), blocked_only


def _normalized_capabilities(request: RouteRequest) -> tuple[str, ...]:
    caps: list[str] = []
    for item in request.required_capabilities:
        if item not in caps:
            caps.append(item)
    if "chat" not in caps:
        caps.insert(0, "chat")
    return tuple(caps)


def _validate(request: RouteRequest) -> None:
    from llm_router import ROLES

    if not isinstance(request.role, str) or request.role not in ROLES:
        raise ValueError(f"Неизвестная роль {request.role!r}; выбери: {', '.join(ROLES)}")
    if not isinstance(request.prompt, str) or not request.prompt.strip():
        raise ValueError("prompt не должен быть пустым")
    if not isinstance(request.system, str):
        raise TypeError("system must be a string")
    if type(request.max_attempts) is not int or request.max_attempts < 1:
        raise ValueError("max_attempts must be an integer >= 1")
    if request.max_output_tokens is not None and (
        type(request.max_output_tokens) is not int or request.max_output_tokens < 1
    ):
        raise ValueError("max_output_tokens must be an integer >= 1 or None")
    if type(request.allow_paid) is not bool:
        raise TypeError("allow_paid must be boolean")
    if not isinstance(request.required_capabilities, (tuple, list)):
        raise TypeError("required_capabilities must be a sequence of capability names")
    caps: list[str] = []
    for item in request.required_capabilities:
        if not isinstance(item, str) or item not in VALID_CAPABILITIES:
            raise ValueError(f"Unknown required model capability: {item!r}")
        if item not in caps:
            caps.append(item)
    if not caps:
        caps.append("chat")


_READY_CONNECTION_STATES = frozenset({"configured", "available"})


def _connection_state_blocked(value: Any) -> bool:
    """True when connection_state is not a known-ready value (#136)."""
    if not isinstance(value, str) or not value.strip():
        return True
    return value.strip().lower() not in _READY_CONNECTION_STATES


def _connection_state_label(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return "invalid/missing"


def _default_readiness(request: RouteRequest) -> Readiness:
    """Offline catalogue check: enabled/billing, paid approval, capabilities, adapter."""

    def check(
        provider: str,
        model: str,
        required: tuple[str, ...],
    ) -> tuple[bool, tuple[str, ...], str | None]:
        try:
            from ai_team.provider_platform import ProviderRegistry

            registry = ProviderRegistry()
            provider_def = registry.provider(provider)
            if provider_def.get("enabled") is not True:
                return False, (f"{provider}/{model}: provider is disabled",), "unavailable"
            # #136: provider/model connection_state must be explicitly ready;
            # unavailable, unknown or malformed states fail closed.
            provider_state = provider_def.get("connection_state", "configured")
            if _connection_state_blocked(provider_state):
                return (
                    False,
                    (
                        f"{provider}/{model}: provider connection_state="
                        f"{_connection_state_label(provider_state)} (unavailable)",
                    ),
                    "unavailable",
                )
            billing = provider_def.get("billing_type", "unknown")
            if billing == "unknown":
                return False, (f"{provider}/{model}: billing type is unknown",), "unavailable"
            if billing == "paid":
                if request.allow_paid is not True:
                    return (
                        False,
                        (f"{provider}/{model}: paid route requires per-call allow_paid=True",),
                        "paid_consent",
                    )
                if provider_def.get("allow_paid") is not True:
                    return (
                        False,
                        (f"{provider}/{model}: paid provider is not owner-approved",),
                        "paid_consent",
                    )
                paid_roles = (request.config or {}).get("paid_roles", [])
                if request.role not in paid_roles:
                    return (
                        False,
                        (f"{provider}/{model}: role is not in paid_roles",),
                        "paid_consent",
                    )
            spec = registry.model(provider, model)
            model_state = getattr(spec, "connection_state", "configured")
            if _connection_state_blocked(model_state):
                return (
                    False,
                    (
                        f"{provider}/{model}: model connection_state="
                        f"{_connection_state_label(model_state)} (unavailable)",
                    ),
                    "unavailable",
                )
            missing = set(required) - set(spec.capabilities)
            if missing:
                return (
                    False,
                    (f"{provider}/{model}: missing capabilities {', '.join(sorted(missing))}",),
                    "capability",
                )
            if not registry.supports_request_capabilities(provider, required):
                return (
                    False,
                    (f"{provider}/{model}: adapter cannot execute all requested capabilities",),
                    "capability",
                )
            return True, (), None
        except Exception as exc:  # noqa: BLE001 — a broken catalogue must fail closed
            return False, (f"{provider}/{model}: readiness unavailable ({type(exc).__name__})",), "unavailable"

    return check


def _default_cooldown(provider: str, model: str) -> float | None:
    # Unreadable cooldown state is not silently treated as "not cooling" (#184):
    # the error propagates and plan() pauses conservatively.
    return route_retry_at(provider, model)


def _pick_cause(
    consent: list[tuple[str, str, float | None]],
    capability: list[tuple[str, str, float | None]],
    cooldown: list[tuple[str, str, float | None]],
    unavailable: list[tuple[str, str, float | None]] | None = None,
) -> tuple[PauseCause, float | None]:
    if consent:
        return PauseCause.PAID_CONSENT_REQUIRED, min((retry for _, _, retry in consent if retry is not None), default=None)
    if capability:
        return PauseCause.CAPABILITY_UNSUPPORTED, min((retry for _, _, retry in capability if retry is not None), default=None)
    if cooldown:
        return PauseCause.ROUTE_COOLDOWN, min(
            (retry for _, _, retry in cooldown if retry is not None), default=None
        )
    if unavailable:
        return PauseCause.TRANSPORT_UNAVAILABLE, None
    return PauseCause.NO_ELIGIBLE_ROUTE, None


def plan(request: RouteRequest) -> RouteDecision:
    """Select one bounded route request without dispatching or touching budget state."""
    _validate(request)
    now = request.clock()
    try:
        candidates, candidate_reasons, blocked_only = _candidate_routes(request)
    except _ConfigLoadError as exc:
        return RouteDecision(
            status="paused",
            cause=PauseCause.CONFIG_INVALID,
            reasons=(f"invalid router configuration: {exc}",),
        )
    if blocked_only and not request.allow_paid:
        return RouteDecision(
            status="paused",
            cause=PauseCause.PAID_CONSENT_REQUIRED,
            reasons=candidate_reasons
            or ("every configured route requires per-call paid consent or explicit owner approval",),
        )
    if not candidates:
        return RouteDecision(
            status="paused",
            cause=PauseCause.NO_ELIGIBLE_ROUTE,
            reasons=candidate_reasons or ("no configured route is approved for this role",),
        )

    try:
        complexity = classify_task_complexity(request.role, request.prompt, request.system)
        ranked = rank_free_routes(
            request.role,
            complexity,
            candidates,
            allowed_providers={route["provider"] for route in candidates},
        )
    except Exception:  # noqa: BLE001 — configured order is a safe fallback
        ranked = candidates

    readiness = request.readiness or _default_readiness(request)
    cooldown = request.cooldown_lookup or _default_cooldown
    required = _normalized_capabilities(request)

    ready: list[dict[str, str]] = []
    skipped: list[str] = []
    consent: list[tuple[str, str, float | None]] = []
    capability: list[tuple[str, str, float | None]] = []
    cooldown_hits: list[tuple[str, str, float | None]] = []
    unavailable: list[tuple[str, str, float | None]] = []

    for route in ranked:
        pair = (route["provider"], route["model"])
        ok, reasons, kind = readiness(route["provider"], route["model"], required)
        if not ok:
            label = f"{pair[0]}/{pair[1]}: " + "; ".join(reasons)
            skipped.append(label)
            if kind == "paid_consent":
                consent.append((pair[0], pair[1], None))
            elif kind == "capability":
                capability.append((pair[0], pair[1], None))
            elif kind == "unavailable":
                unavailable.append((pair[0], pair[1], None))
            continue
        try:
            retry_at = cooldown(pair[0], pair[1])
        except Exception as exc:  # noqa: BLE001 — unreadable cooldown state fails closed
            skipped.append(f"{pair[0]}/{pair[1]}: cooldown state unavailable ({_safe_exception_text(exc)})")
            cooldown_hits.append((pair[0], pair[1], None))
            continue
        if retry_at is not None and now < retry_at:
            skipped.append(f"{pair[0]}/{pair[1]}: active cooldown ({retry_at - now:.0f}s)")
            cooldown_hits.append((pair[0], pair[1], retry_at))
            continue
        ready.append(route)

    if not ready:
        cause, retry_at = _pick_cause(consent, capability, cooldown_hits, unavailable)
        details = tuple(skipped) or candidate_reasons
        return RouteDecision(
            status="paused",
            cause=cause,
            routes=tuple(ranked),
            skipped=tuple(skipped),
            reasons=details,
            retry_at=retry_at,
        )

    selected = tuple(ready[: max(1, request.max_attempts)])
    return RouteDecision(
        status="planned",
        routes=tuple(ranked),
        selected=selected,
        skipped=tuple(skipped),
        reasons=candidate_reasons,
    )


def _usage_total(usage: Mapping[str, Any] | None) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    for key in ("total_tokens", "totalTokens"):
        value = usage.get(key)
        if isinstance(value, (int, float)) and value >= 0:
            return int(value)
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    if isinstance(prompt, (int, float)) and isinstance(completion, (int, float)):
        return int(max(0, prompt) + max(0, completion))
    return None


def execute(request: RouteRequest, transport: Transport | None = None) -> RouteOutcome:
    """Plan and execute at most ``max_attempts`` routes with one budget reservation."""
    _validate(request)
    decision = plan(request)
    if decision.status == "paused":
        return RouteOutcome(status="paused", decision=decision)

    transport = transport if transport is not None else request.transport
    reserve = request.budget_reserve or reserve_router_budget
    settle = request.budget_settle or settle_router_budget
    release = request.budget_release or release_router_budget

    prompt_tokens = max(1, (len(request.prompt) + len(request.system) + 1) // 2)
    output_tokens = request.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS
    ticket: dict | None = None
    sent = False
    attempts = 0
    failures: list[str] = []

    try:
        try:
            ticket = reserve(prompt_tokens, output_tokens, len(decision.selected))
        except RouterBudgetError as exc:
            paused = replace(
                decision,
                status="paused",
                cause=PauseCause.BUDGET_EXHAUSTED,
                reasons=(_safe_exception_text(exc),) + decision.reasons,
            )
            return RouteOutcome(status="paused", decision=paused)

        if transport is None:
            reasons = ["transport is not configured"] + list(decision.reasons)
            if ticket is not None:
                try:
                    release(ticket, "not_sent", not_sent=True)
                except Exception as exc:  # noqa: BLE001 — never mask the pause, keep the reservation
                    reasons.append(f"budget release failed: {_safe_exception_text(exc)}")
                finally:
                    ticket = None
            paused = replace(
                decision,
                status="paused",
                cause=PauseCause.TRANSPORT_UNAVAILABLE,
                reasons=tuple(reasons),
            )
            return RouteOutcome(status="paused", decision=paused)

        # #137: revalidate every selected route immediately before dispatch so a
        # route that became unavailable between plan() and execute() is skipped.
        readiness = request.readiness or _default_readiness(request)
        cooldown = request.cooldown_lookup or _default_cooldown
        paid_routes: set[tuple[str, str]] | None = set()
        if request.allow_paid:
            try:
                paid_routes = {
                    (r["provider"], r["model"])
                    for r in approved_paid_routes(request.role, request.config)
                }
            except Exception:
                # Unknown paid scope: fail closed, never auto-switch away
                # from a paid route on an empty completion.
                paid_routes = None
        required = _normalized_capabilities(request)
        now = request.clock()
        revalidation_skips: list[str] = []
        saw_unavailable = False

        for route in decision.selected:
            pair = (route["provider"], route["model"])
            label = f"{pair[0]}/{pair[1]}"
            try:
                ok, reasons, kind = readiness(pair[0], pair[1], required)
            except Exception as exc:  # noqa: BLE001 — readiness failure fails closed
                ok = False
                reasons = (f"readiness unavailable ({_safe_exception_text(exc)})",)
                kind = "unavailable"
            if not ok:
                detail = "; ".join(reasons) or "route is no longer ready"
                revalidation_skips.append(f"{label}: {detail}")
                if kind == "unavailable":
                    saw_unavailable = True
                continue
            try:
                retry_at = cooldown(pair[0], pair[1])
            except Exception as exc:  # noqa: BLE001 — unreadable cooldown fails closed
                revalidation_skips.append(
                    f"{label}: cooldown state unavailable ({_safe_exception_text(exc)})"
                )
                continue
            if retry_at is not None and now < retry_at:
                revalidation_skips.append(
                    f"{label}: active cooldown ({retry_at - now:.0f}s)"
                )
                continue
            attempts += 1
            sent = True
            try:
                response = transport.complete(route, request.prompt, request.system, output_tokens)
            except Exception as exc:  # noqa: BLE001 — classify, then fall back or stop
                failures.append(f"{route['provider']}/{route['model']}: {_safe_exception_text(exc)}")
                if _is_terminal_route_error(exc):
                    # Uncertain or terminal outcome: never dispatch another route (#184).
                    # The reservation stays retained because a request was sent.
                    return RouteOutcome(
                        status="failed",
                        decision=decision,
                        failure=RouteFailure(reasons=tuple(failures), attempts=attempts, decision=decision),
                    )
                continue
            text = response.text or ""
            if not text.strip():
                # A completion without content carries no answer: for a
                # free route it is safe to fall through to the next
                # approved free route (same semantics as empty_response
                # in ModelRouter.generate). For a paid route the request
                # was transmitted and another paid route must not be
                # charged automatically: fail closed.
                failures.append(
                    f"{route['provider']}/{route['model']}: пустой ответ модели"
                )
                if paid_routes is None or (
                    route["provider"],
                    route["model"],
                ) in paid_routes:
                    return RouteOutcome(
                        status="failed",
                        decision=decision,
                        failure=RouteFailure(
                            reasons=tuple(failures),
                            attempts=attempts,
                            decision=decision,
                        ),
                    )
                continue
            usage = dict(getattr(response, "usage", None) or {})
            actual = _usage_total(usage)
            result_decision = decision
            if ticket is not None:
                try:
                    settle(ticket, actual, attempts)
                except Exception as exc:  # noqa: BLE001 — keep the successful response
                    result_decision = replace(
                        decision,
                        reasons=decision.reasons
                        + (f"budget settle failed: {_safe_exception_text(exc)}",),
                    )
            return RouteOutcome(
                status="ok",
                decision=result_decision,
                result=RouteResult(
                    text=response.text,
                    route=route,
                    attempts=attempts,
                    usage=usage,
                    decision=result_decision,
                ),
            )

        if attempts == 0:
            # Every selected route was skipped by revalidation: nothing was sent,
            # so the reservation is released in finally as proven not-sent.
            cause = (
                PauseCause.TRANSPORT_UNAVAILABLE if saw_unavailable
                else PauseCause.NO_ELIGIBLE_ROUTE
            )
            paused = replace(
                decision,
                status="paused",
                cause=cause,
                selected=(),
                skipped=decision.skipped + tuple(revalidation_skips),
                reasons=tuple(revalidation_skips) or decision.reasons,
            )
            return RouteOutcome(status="paused", decision=paused)

        return RouteOutcome(
            status="failed",
            decision=decision,
            failure=RouteFailure(reasons=tuple(failures), attempts=attempts, decision=decision),
        )
    finally:
        if ticket is not None and not sent:
            try:
                release(ticket, "not_sent", not_sent=True)
            except Exception:  # noqa: BLE001, S110 — never mask the original outcome
                pass