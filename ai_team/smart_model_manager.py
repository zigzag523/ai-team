"""Intelligent, quota-aware model selection over the isolated catalog.

This module is not a second Router: it selects a route and delegates execution
to an injected runner (in production, the existing ModelRouter through
:class:`ai_team.router_adapter.SmartModelRouterAdapter`).  It implements the
policy layer the Router must not own: FREE_FIRST eligibility, role quality
ratings, quota reservations, 429/quota fallback, auth/billing stop conditions
and the uncertain-result rule.

Safety invariants:
* FREE_FIRST never selects PAID, TRIAL_CREDITS or UNKNOWN-cost models.
* 401/403/402 and billing errors stop immediately; no automatic paid or
  other-provider switch without an explicit owner decision.
* A transmitted request whose outcome is unknown is never retried or fallen
  back; its quota reservation is held.
* Quota/concurrency reservations are atomic and shared across agents.
* Unknown quality is a cautious prior, never presented as measured.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Protocol, Sequence

from ai_team.model_catalog import (
    BLOCKED_PROVIDER_IDS,
    FREE_CLASSES,
    TRIAL_CLASSES,
    ModelCatalog,
)
from ai_team.model_events import (
    EVENT_COMPLETION,
    EVENT_MODEL_SELECTED,
    EVENT_MODEL_SWITCHED,
    EVENT_QUOTA_EXHAUSTED,
    EVENT_ROUTE_BLOCKED,
    ModelEvent,
    ModelEventBus,
    make_event,
)
from ai_team.quota_ledger import (
    ConcurrencyExceeded,
    QuotaBucket,
    QuotaExhausted,
    QuotaLedger,
    QuotaError,
    Reservation,
)
from ai_team.router_cooldowns import (
    mark_route_failed,
    mark_route_network_failed,
    route_retry_at,
)
from ai_team.router_errors import classify_router_error, is_uncertain_router_error

ROLE_PROFILES: dict[str, dict[str, float]] = {
    # quality, fit, reliability, latency, cost, quota
    "planner": {"quality": 0.30, "fit": 0.15, "reliability": 0.20,
                "latency": 0.10, "cost": 0.10, "quota": 0.15},
    "coder": {"quality": 0.30, "fit": 0.25, "reliability": 0.15,
              "latency": 0.10, "cost": 0.10, "quota": 0.10},
    "reviewer": {"quality": 0.35, "fit": 0.15, "reliability": 0.25,
                 "latency": 0.05, "cost": 0.10, "quota": 0.10},
    "tester": {"quality": 0.20, "fit": 0.15, "reliability": 0.20,
               "latency": 0.30, "cost": 0.20, "quota": 0.15},
    "general": {"quality": 0.25, "fit": 0.20, "reliability": 0.20,
                "latency": 0.15, "cost": 0.15, "quota": 0.05},
}
ROLES = frozenset(ROLE_PROFILES)
COMPLEXITIES = frozenset({"simple", "normal", "complex"})
COST_LABELS = {
    "PERMANENT_FREE": "постоянно бесплатно",
    "DAILY_FREE": "бесплатно в день",
    "MONTHLY_FREE": "бесплатно в месяц",
    "TRIAL_CREDITS": "пробные кредиты",
    "PAID": "платно",
    "UNKNOWN": "стоимость неизвестна",
}


def _now(clock: Callable[[], float]) -> float:
    try:
        return float(clock())
    except Exception:
        return time.time()


def _utc_time(epoch: float | None) -> str:
    if epoch is None:
        return "unknown"
    try:
        return datetime.fromtimestamp(float(epoch), timezone.utc).strftime("%H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _safe_text(value: Any, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or any(ord(char) < 32 for char in value):
        return None
    return value[:limit]


def _estimate_tokens(prompt: str, system: str, max_output: int) -> int:
    # Deliberately conservative: 4 characters per token plus the full output
    # ceiling.  Actual usage is recorded after the call and quota headroom is
    # refunded when the request finishes.
    return max(1, (len(prompt or "") + len(system or "")) // 4) + max(1, int(max_output))


def _safe_positive_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _capabilities(model: Mapping[str, Any]) -> set[str]:
    result = set(str(item) for item in (model.get("capabilities") or []))
    if model.get("streaming") is True:
        result.add("streaming")
    if model.get("structured_output") is True:
        result.add("structured_output")
    return result


def _quota_bucket(row: Mapping[str, Any]) -> QuotaBucket:
    limit = row.get("limit")
    remaining = row.get("remaining")
    return QuotaBucket(
        period=str(row.get("period") or "unknown"),
        unit=str(row.get("unit") or "token"),
        limit=None if limit is None else int(limit),
        remaining=None if remaining is None else int(remaining),
        reset_at=float(row["reset_at"]) if row.get("reset_at") is not None else None,
        source=str(row.get("source") or "unknown"),
        scope="model" if str(row.get("scope") or "") == "model" else "shared",
    )


@dataclass(frozen=True)
class RouteRef:
    provider_id: str
    model_id: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.provider_id, self.model_id)

    def __str__(self) -> str:
        return f"{self.provider_id}/{self.model_id}"


@dataclass(frozen=True)
class SelectionRequest:
    role: str
    prompt: str = ""
    system: str = ""
    complexity: str | None = None
    required_capabilities: frozenset[str] = frozenset({"chat"})
    required_context_tokens: int | None = None
    required_max_output_tokens: int | None = None
    max_output_tokens: int | None = None
    agent_id: str | None = None
    task_id: str | None = None
    project_id: str | None = None
    mode: str = "FREE_FIRST"
    allow_paid: bool = False
    allow_trial: bool = False
    prefer_paid: bool = False
    allow_unverified: bool = True
    strict_freshness: bool = False
    excluded_routes: tuple[tuple[str, str], ...] = ()
    preferred_provider_ids: tuple[str, ...] = ()
    excluded_provider_ids: tuple[str, ...] = ()
    excluded_model_ids: tuple[str, ...] = ()
    messages: tuple[Mapping[str, Any], ...] = ()
    tools: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"Unknown role: {self.role}")
        if self.complexity is not None and self.complexity not in COMPLEXITIES:
            raise ValueError(f"Unknown complexity: {self.complexity}")
        if self.mode not in {"FREE_FIRST", "EXPLICIT"}:
            raise ValueError("mode must be FREE_FIRST or EXPLICIT")
        if self.allow_paid and self.mode != "EXPLICIT":
            raise ValueError("allow_paid requires EXPLICIT mode")
        for field_name in (
            "required_context_tokens",
            "required_max_output_tokens",
            "max_output_tokens",
        ):
            value = getattr(self, field_name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 1
            ):
                raise ValueError(f"{field_name} must be a positive integer")


@dataclass(frozen=True)
class Candidate:
    model: Mapping[str, Any]
    provider: Mapping[str, Any]
    rating: Mapping[str, Any]
    score: float
    components: Mapping[str, float]
    reasons: tuple[str, ...]
    reason_codes: tuple[str, ...]
    quota_ok: bool
    quota_known: bool
    quota_details: Mapping[str, Any]
    eligible: bool
    block_reason: str | None
    cost_class: str
    unverified: bool
    estimated_cost_usd: float | None
    active_calls: int = 0


@dataclass(frozen=True)
class SelectionResult:
    request: SelectionRequest
    mode: str
    route: RouteRef
    model: Mapping[str, Any]
    provider: Mapping[str, Any]
    score: float
    components: Mapping[str, float]
    reasons: tuple[str, ...]
    reason_codes: tuple[str, ...]
    alternatives: tuple[Candidate, ...]
    excluded: tuple[Mapping[str, Any], ...]
    quota: Mapping[str, Any]
    rating: Mapping[str, Any]
    estimated_cost_usd: float | None
    requires_owner_approval: bool
    approval_reason: str | None
    unverified: bool
    quota_known: bool
    selected_at: float

    @property
    def key(self) -> tuple[str, str]:
        return (self.route.provider_id, self.route.model_id)


class NoEligibleRoute(RuntimeError):
    def __init__(
        self,
        *,
        reason: str,
        mode: str,
        excluded: Sequence[Mapping[str, Any]] = (),
        paid_candidates: Sequence[Mapping[str, Any]] = (),
        cooldown_details: Sequence[Mapping[str, Any]] = (),
        request: SelectionRequest | None = None,
    ) -> None:
        self.reason = reason
        self.mode = mode
        self.excluded = tuple(excluded)
        self.paid_candidates = tuple(paid_candidates)
        self.cooldown_details = tuple(cooldown_details)
        self.request = request
        super().__init__(self._message())

    def _message(self) -> str:
        if self.reason == "quota_exhausted":
            return "Нет доступного маршрута: квоты/параллелизм исчерпаны."
        if self.reason == "all_routes_cooled":
            return "Все маршруты временно в cooldown; повторите после восстановления."
        if self.reason == "no_free_route":
            return "Нет подтверждённого бесплатного маршрута (FREE_FIRST)."
        return "Нет маршрута, подходящего под роль и требования задачи."


class RouteUnavailable(RuntimeError):
    def __init__(
        self,
        *,
        reason: str,
        attempts: Sequence["Attempt"] = (),
        last_plan: SelectionResult | None = None,
        cooldown_until: float | None = None,
        requires_user_action: bool = False,
        mode: str = "FREE_FIRST",
        excluded: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self.reason = reason
        self.attempts = tuple(attempts)
        self.last_plan = last_plan
        self.cooldown_until = cooldown_until
        self.requires_user_action = requires_user_action
        self.mode = mode
        self.excluded = tuple(excluded)
        super().__init__(self._message())

    def _message(self) -> str:
        if self.requires_user_action:
            return "Запрос остановлен: требуется решение владельца (авторизация/оплата)."
        if self.reason == "quota_exhausted":
            return "Все разрешённые маршруты исчерпали квоту или параллелизм."
        if self.reason == "all_routes_cooled":
            return "Все маршруты в cooldown; повторите после восстановления."
        return "Запрос не может быть выполнен на доступных маршрутах."


class RouteBlocked(RouteUnavailable):
    pass


class UncertainResult(RouteUnavailable):
    pass


@dataclass(frozen=True)
class RunnerResult:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: float | None = None
    cost_usd: float | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    request_id: str | None = None
    finish_reason: str | None = None


class RouteRunner(Protocol):
    def run(self, route: RouteRef, request: SelectionRequest) -> RunnerResult:
        ...


@dataclass(frozen=True)
class Attempt:
    index: int
    route: RouteRef
    outcome: str  # success | error | uncertain | not_sent
    error_code: str | None = None
    error: str | None = None
    uncertain: bool = False
    latency_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reservation_id: str | None = None
    cooldown_seconds: float | None = None
    quota_after: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CompletionResult:
    selection: SelectionResult
    attempts: tuple[Attempt, ...]
    text: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    latency_ms: float | None
    cost_usd: float | None
    uncertain_result: bool
    requires_user_action: bool
    fallback_reason: str | None
    events: tuple[ModelEvent, ...]
    mode: str

    @property
    def route(self) -> RouteRef:
        return self.selection.route

    @property
    def model(self) -> Mapping[str, Any]:
        return self.selection.model


class SmartModelManager:
    def __init__(
        self,
        catalog: ModelCatalog,
        ledger: QuotaLedger | None = None,
        *,
        clock: Callable[[], float] = time.time,
        max_fallbacks: int = 3,
        max_total_attempts: int = 6,
        default_concurrency: int = 1,
        event_bus: ModelEventBus | None = None,
        enable_quota: bool = True,
        route_guard: Callable[[str, str, str], None] | None = None,
    ) -> None:
        if max_fallbacks < 0:
            raise ValueError("max_fallbacks must be >= 0")
        if max_total_attempts < 1:
            raise ValueError("max_total_attempts must be >= 1")
        self.catalog = catalog
        self.ledger = ledger or QuotaLedger(
            state_home=catalog.state_home.parent / "model-manager",
            clock=clock,
        )
        self._clock = clock
        self.max_fallbacks = int(max_fallbacks)
        self.max_total_attempts = int(max_total_attempts)
        self.default_concurrency = int(default_concurrency)
        self.event_bus = event_bus
        self.enable_quota = enable_quota
        # Optional owner-policy gate applied to every free-class candidate,
        # independent of the injected runner. A guard raises to block.
        # The hook is optional and NOT wired by default: callers that need the
        # allow-list check must pass it explicitly. The router adapter enforces
        # its own policy separately (see _assert_route_approvable); it does not
        # inject a guard into this manager.
        self.route_guard = route_guard

    # ------------------------------------------------------------------ public

    def select_route(
        self,
        request: SelectionRequest,
        *,
        mode: str | None = None,
        allow_paid: bool | None = None,
        excluded_routes: Sequence[tuple[str, str]] = (),
    ) -> SelectionResult:
        mode = self._resolve_mode(request, mode, allow_paid)
        changes: dict[str, Any] = {}
        if allow_paid is not None:
            changes["allow_paid"] = bool(allow_paid)
        if mode == "EXPLICIT":
            changes["mode"] = "EXPLICIT"
        if changes:
            request = replace(request, **changes)
        candidates = self._build_candidates(request, mode)
        eligible = [item for item in candidates if item.eligible]
        if not eligible:
            raise self._no_route_error(request, mode, candidates)
        eligible.sort(key=lambda item: (
            -item.score,
            0 if item.cost_class in FREE_CLASSES else 1,
            item.components.get("latency", 0.5),
            item.model["provider_id"],
            item.model["model_id"],
        ))
        best = eligible[0]
        excluded = [
            {
                "provider_id": item.model["provider_id"],
                "model_id": item.model["model_id"],
                "cost_class": item.cost_class,
                "reason": item.block_reason or "not eligible",
                "quota_ok": item.quota_ok,
                "unverified": item.unverified,
            }
            for item in candidates
            if not item.eligible
        ]
        return SelectionResult(
            request=request,
            mode=mode,
            route=RouteRef(best.model["provider_id"], best.model["model_id"]),
            model=best.model,
            provider=best.provider,
            score=best.score,
            components=best.components,
            reasons=best.reasons,
            reason_codes=best.reason_codes,
            alternatives=tuple(eligible[1:4]),
            excluded=tuple(excluded),
            quota=best.quota_details,
            rating=best.rating,
            estimated_cost_usd=best.estimated_cost_usd,
            requires_owner_approval=best.cost_class not in FREE_CLASSES,
            approval_reason=(
                None
                if best.cost_class in FREE_CLASSES
                else f"Модель {best.cost_class}: требуется явное разрешение владельца."
            ),
            unverified=best.unverified,
            quota_known=best.quota_known,
            selected_at=_now(self._clock),
        )

    def complete(
        self,
        request: SelectionRequest,
        runner: RouteRunner,
        *,
        mode: str | None = None,
        allow_paid: bool | None = None,
        max_fallbacks: int | None = None,
    ) -> CompletionResult:
        mode = self._resolve_mode(request, mode, allow_paid)
        fallback_limit = self.max_fallbacks if max_fallbacks is None else int(max_fallbacks)
        if fallback_limit < 0:
            raise ValueError("max_fallbacks must be >= 0")
        excluded: list[tuple[str, str]] = list(request.excluded_routes)
        attempts: list[Attempt] = []
        events: list[ModelEvent] = []
        previous: SelectionResult | None = None
        last_plan: SelectionResult | None = None
        exhausted_reported = False
        last_error_code: str | None = None

        def excluded_details() -> list[dict[str, Any]]:
            return [
                {
                    "provider_id": attempt.route.provider_id,
                    "model_id": attempt.route.model_id,
                    "reason": attempt.error_code or attempt.outcome,
                    "error_code": attempt.error_code,
                    "outcome": attempt.outcome,
                }
                for attempt in attempts
            ]

        for index in range(1, self.max_total_attempts + 1):
            try:
                plan = self.select_route(
                    replace(request, excluded_routes=tuple(excluded)),
                    mode=mode,
                    allow_paid=allow_paid,
                )
            except NoEligibleRoute as exc:
                raise RouteUnavailable(
                    reason=exc.reason,
                    attempts=attempts,
                    last_plan=last_plan,
                    cooldown_until=(
                        exc.cooldown_details[0].get("retry_at")
                        if exc.cooldown_details
                        else None
                    ),
                    mode=mode,
                    excluded=exc.excluded,
                ) from exc
            last_plan = plan
            if previous is not None:
                events.append(self._event(
                    EVENT_MODEL_SWITCHED,
                    request=request,
                    provider_id=plan.route.provider_id,
                    model_id=plan.route.model_id,
                    from_provider_id=previous.route.provider_id,
                    from_model_id=previous.route.model_id,
                    reason=f"Переключение после попытки {index - 1}: "
                           f"{attempts[-1].error_code or attempts[-1].outcome}",
                    reason_code=attempts[-1].error_code or attempts[-1].outcome,
                    data={
                        "attempt": index - 1,
                        "score": plan.score,
                        "quota_known": plan.quota_known,
                    },
                ))
            else:
                events.append(self._event(
                    EVENT_MODEL_SELECTED,
                    request=request,
                    provider_id=plan.route.provider_id,
                    model_id=plan.route.model_id,
                    reason="; ".join(plan.reasons[:3]),
                    reason_code="selected",
                    data={
                        "score": plan.score,
                        "cost_class": plan.model.get("cost_class"),
                        "quota_known": plan.quota_known,
                        "unverified": plan.unverified,
                    },
                ))

            reservation: Reservation | None = None
            settled = False
            sent = False
            buckets: list[QuotaBucket] = []
            # Pre-send local preparation and atomic reservation.  Local ledger
            # failures must never be reported as provider uncertainty.
            try:
                buckets = self._effective_buckets(plan)
                planned = self._estimate_tokens(request, plan.model)
            except Exception as exc:
                raise RouteUnavailable(
                    reason="selection_internal_error",
                    attempts=attempts,
                    last_plan=last_plan,
                    mode=mode,
                    excluded=excluded_details(),
                ) from exc
            try:
                reservation = self.ledger.reserve(
                    agent_id=request.agent_id,
                    provider_id=plan.route.provider_id,
                    model_id=plan.route.model_id,
                    api_key_env=str(plan.provider.get("api_key_env") or ""),
                    planned_tokens=planned,
                    max_tokens=planned,
                    quotas=buckets,
                    concurrency_limit=self._concurrency_limit(plan),
                    request_id=request.task_id,
                )
            except (QuotaExhausted, ConcurrencyExceeded) as exc:
                code = (
                    "quota_exhausted"
                    if isinstance(exc, QuotaExhausted)
                    else "concurrency_limit"
                )
                attempts.append(Attempt(
                    index=index,
                    route=plan.route,
                    outcome="error",
                    error_code=code,
                    error=_safe_text(str(exc), 500) or code,
                    reservation_id=None,
                    quota_after=self._quota_summary(plan, buckets),
                ))
                excluded.append(plan.route.key)
                events.append(self._event(
                    EVENT_MODEL_SWITCHED,
                    request=request,
                    provider_id=plan.route.provider_id,
                    model_id=plan.route.model_id,
                    from_provider_id=plan.route.provider_id,
                    from_model_id=plan.route.model_id,
                    reason="Квота/параллелизм не позволяют выполнить запрос; переключение.",
                    reason_code=code,
                    data={"attempt": index, "quota_details": exc.details},
                ))
                if index >= self.max_total_attempts or index - 1 >= fallback_limit:
                    if not exhausted_reported:
                        events.append(self._event(
                            EVENT_QUOTA_EXHAUSTED,
                            request=request,
                            provider_id=plan.route.provider_id,
                            model_id=plan.route.model_id,
                            reason="Все попытки исчерпаны; квоты/параллелизм ограничивают маршруты.",
                            reason_code=code,
                            data={"attempts": len(attempts)},
                        ))
                        exhausted_reported = True
                    raise RouteUnavailable(
                        reason="quota_exhausted",
                        attempts=attempts,
                        last_plan=last_plan,
                        mode=mode,
                        excluded=excluded_details(),
                    ) from exc
                continue
            except QuotaError as exc:
                raise RouteUnavailable(
                    reason="quota_ledger_error",
                    attempts=attempts,
                    last_plan=last_plan,
                    mode=mode,
                    excluded=excluded_details(),
                ) from exc
            try:
                self.ledger.mark_active(reservation.id)
            except Exception as exc:
                try:
                    self.ledger.release(reservation.id, reason="mark_active_failed")
                except Exception:
                    pass
                raise RouteUnavailable(
                    reason="quota_ledger_error",
                    attempts=attempts,
                    last_plan=last_plan,
                    mode=mode,
                    excluded=excluded_details(),
                ) from exc

            started = _now(self._clock)
            sent = True
            try:
                try:
                    result = runner.run(plan.route, request)
                except Exception as exc:
                    if getattr(exc, "pre_send_rejection", False):
                        code = getattr(exc, "code", None) or "rejected_before_send"
                        error_text = _safe_text(str(exc), 500) or exc.__class__.__name__
                        if reservation is not None and not settled:
                            try:
                                self.ledger.finish(
                                    reservation.id,
                                    success=False,
                                    error_code=code,
                                    uncertain=False,
                                )
                                settled = True
                                self._sync_catalog_runtime_quota(plan, buckets)
                            except Exception:
                                pass
                        attempts.append(Attempt(
                            index=index,
                            route=plan.route,
                            outcome="error",
                            error_code=code,
                            error=error_text,
                            latency_ms=max(0.0, _now(self._clock) - started) * 1000,
                            reservation_id=reservation.id if reservation else None,
                            quota_after=self._quota_summary(plan, buckets),
                        ))
                        raise
                    classified = classify_router_error(exc)
                    uncertain = bool(getattr(exc, "uncertain_result", False))
                    if classified is None:
                        uncertain = True
                    else:
                        if getattr(classified, "uncertain_result", False):
                            uncertain = True
                        try:
                            if is_uncertain_router_error(exc):
                                uncertain = True
                        except Exception:
                            uncertain = True
                    code = getattr(classified, "code", None) or "provider_error"
                    status = getattr(classified, "status", None) or getattr(exc, "status", None)
                    retry_after = getattr(classified, "retry_after", None)
                    if retry_after is None:
                        retry_after = getattr(exc, "retry_after", None)
                    stop_requires_action = (
                        code in {"auth_required", "billing_required"}
                        or status in {401, 403, 402}
                        or (bool(getattr(classified, "requires_user_action", False)) and not uncertain)
                    )
                    if stop_requires_action:
                        # Auth/billing/config stops are definitive: they are
                        # never retried or auto-switched.
                        uncertain = False
                    error_text = _safe_text(str(exc), 500) or exc.__class__.__name__
                    finish_error: Exception | None = None
                    if reservation is not None and not settled:
                        try:
                            self.ledger.finish(
                                reservation.id,
                                success=False,
                                error_code=code,
                                uncertain=uncertain,
                                latency_ms=max(0.0, _now(self._clock) - started) * 1000,
                            )
                            settled = True
                            self._sync_catalog_runtime_quota(plan, buckets)
                        except Exception as settle_exc:
                            finish_error = settle_exc

                    if stop_requires_action or uncertain:
                        catalog_availability = (
                            "auth_error" if code == "auth_required" else
                            "billing_error" if code == "billing_required" else
                            "unknown"
                        )
                    elif code in {"quota_exhausted", "rate_limited", "provider_transient"} or status == 429:
                        catalog_availability = "rate_limited"
                    else:
                        catalog_availability = "unknown"
                    self._record_catalog_execution(
                        plan,
                        success=False,
                        error=error_text,
                        uncertain=uncertain,
                        availability=catalog_availability,
                    )
                    attempts.append(Attempt(
                        index=index,
                        route=plan.route,
                        outcome="uncertain" if uncertain else "error",
                        error_code=code,
                        error=error_text,
                        uncertain=uncertain,
                        latency_ms=max(0.0, _now(self._clock) - started) * 1000,
                        reservation_id=reservation.id if reservation else None,
                        quota_after=self._quota_summary(plan, buckets),
                    ))
                    previous = plan
                    last_error_code = code

                    if finish_error is not None:
                        raise RouteUnavailable(
                            reason="quota_ledger_error",
                            attempts=attempts,
                            last_plan=last_plan,
                            mode=mode,
                            excluded=excluded_details(),
                        ) from finish_error

                    if stop_requires_action:
                        events.append(self._event(
                            EVENT_ROUTE_BLOCKED,
                            request=request,
                            provider_id=plan.route.provider_id,
                            model_id=plan.route.model_id,
                            reason="Ошибка авторизации/оплаты: автоматический переход запрещён.",
                            reason_code=code,
                            data={"status": status},
                        ))
                        raise RouteBlocked(
                            reason=code,
                            attempts=attempts,
                            last_plan=last_plan,
                            requires_user_action=True,
                            mode=mode,
                            excluded=excluded_details(),
                        ) from exc

                    if uncertain:
                        events.append(self._event(
                            EVENT_ROUTE_BLOCKED,
                            request=request,
                            provider_id=plan.route.provider_id,
                            model_id=plan.route.model_id,
                            reason="Результат запроса не определён; повтор/фолбэк запрещены.",
                            reason_code="uncertain_result",
                            data={"reservation_id": reservation.id if reservation else None},
                        ))
                        raise UncertainResult(
                            reason="uncertain_result",
                            attempts=attempts,
                            last_plan=last_plan,
                            requires_user_action=False,
                            mode=mode,
                            excluded=excluded_details(),
                        ) from exc

                    # Definite rate limit/quota or pre-send transport failure:
                    # cooldown this route and try the next allowed route only.
                    if status == 429 or code in {"rate_limited", "quota_exhausted"}:
                        try:
                            mark_route_failed(
                                plan.route.provider_id,
                                plan.route.model_id,
                                429,
                                float(retry_after) if retry_after is not None else None,
                            )
                        except Exception:
                            pass
                        cooldown = self._cooldown_seconds(plan.route)
                    else:
                        try:
                            mark_route_network_failed(plan.route.provider_id, plan.route.model_id)
                        except Exception:
                            pass
                        cooldown = self._cooldown_seconds(plan.route)
                    excluded.append(plan.route.key)
                    events.append(self._event(
                        EVENT_MODEL_SWITCHED,
                        request=request,
                        provider_id=plan.route.provider_id,
                        model_id=plan.route.model_id,
                        from_provider_id=plan.route.provider_id,
                        from_model_id=plan.route.model_id,
                        reason=(
                            f"Исчерпан лимит/квота ({code}); переключение на следующий маршрут."
                            if status == 429 or code in {"rate_limited", "quota_exhausted"} else
                            f"Временный сетевой сбой ({code}); переключение на следующий маршрут."
                        ),
                        reason_code=code,
                        data={
                            "attempt": index,
                            "cooldown_seconds": cooldown,
                            "retry_after": retry_after,
                        },
                    ))
                    if index >= self.max_total_attempts or index - 1 >= fallback_limit:
                        cooldown_details = [
                            {"provider_id": provider_id, "model_id": model_id,
                             "retry_at": retry_at}
                            for provider_id, model_id in excluded
                            if (retry_at := route_retry_at(
                                provider_id, model_id, now=_now(self._clock)
                            )) is not None
                        ]
                        if not exhausted_reported:
                            events.append(self._event(
                                EVENT_QUOTA_EXHAUSTED,
                                request=request,
                                reason="Все попытки исчерпаны; квоты/cooldown ограничивают маршруты.",
                                reason_code="quota_or_cooldown_exhausted",
                                data={"attempts": len(attempts)},
                            ))
                            exhausted_reported = True
                        raise RouteUnavailable(
                            reason="quota_exhausted" if any(
                                item.error_code in {
                                    "quota_exhausted", "rate_limited", "concurrency_limit"
                                }
                                for item in attempts
                            ) else "all_routes_cooled",
                            attempts=attempts,
                            last_plan=last_plan,
                            cooldown_until=(
                                cooldown_details[0].get("retry_at") if cooldown_details else None
                            ),
                            mode=mode,
                            excluded=excluded_details(),
                        ) from exc
                    continue

                # Success path.  Post-execution bookkeeping must never trigger a
                # provider fallback or a second provider call.
                finished = _now(self._clock)
                if result.total_tokens is not None:
                    total = result.total_tokens
                elif result.input_tokens is not None or result.output_tokens is not None:
                    total = (result.input_tokens or 0) + (result.output_tokens or 0)
                else:
                    total = None
                if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
                    total = None
                try:
                    self.ledger.finish(
                        reservation.id,
                        success=True,
                        actual_tokens=total,
                        input_tokens=result.input_tokens,
                        output_tokens=result.output_tokens,
                        latency_ms=result.latency_ms,
                        cost_usd=result.cost_usd,
                    )
                    settled = True
                except Exception as exc:
                    # The provider answered, but local settlement failed.  Do
                    # not retry or release: the lease will become uncertain.
                    attempts.append(Attempt(
                        index=index,
                        route=plan.route,
                        outcome="uncertain",
                        error_code="quota_ledger_error",
                        error=_safe_text(str(exc), 500) or "quota_ledger_error",
                        uncertain=True,
                        reservation_id=reservation.id,
                        total_tokens=total,
                    ))
                    raise RouteUnavailable(
                        reason="quota_ledger_error",
                        attempts=attempts,
                        last_plan=last_plan,
                        mode=mode,
                        excluded=excluded_details(),
                    ) from exc
            finally:
                if reservation is not None and not settled:
                    try:
                        if sent:
                            # A transmitted request must never be released as a
                            # definite failure by cleanup code.
                            self.ledger.finish(
                                reservation.id,
                                success=False,
                                error_code="unsettled_result",
                                uncertain=True,
                            )
                        else:
                            self.ledger.release(reservation.id, reason="not_settled")
                    except Exception:
                        pass

            self._sync_catalog_runtime_quota(plan, buckets)
            self._record_catalog_execution(
                plan,
                success=True,
                latency_ms=result.latency_ms,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                cost_usd=result.cost_usd,
            )
            attempts.append(Attempt(
                index=index,
                route=plan.route,
                outcome="success",
                latency_ms=result.latency_ms,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                total_tokens=total,
                reservation_id=reservation.id,
                quota_after=self._quota_summary(plan, buckets),
            ))
            events.append(self._event(
                EVENT_COMPLETION,
                request=request,
                provider_id=plan.route.provider_id,
                model_id=plan.route.model_id,
                reason="Запрос выполнен",
                reason_code="success",
                data={
                    "attempts": len(attempts),
                    "total_tokens": total,
                    "cost_usd": result.cost_usd,
                },
            ))
            return CompletionResult(
                selection=plan,
                attempts=tuple(attempts),
                text=result.text,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                total_tokens=total,
                latency_ms=result.latency_ms,
                cost_usd=result.cost_usd,
                uncertain_result=False,
                requires_user_action=False,
                fallback_reason=(
                    f"Переключено с {previous.route} после {last_error_code or 'ошибкой'}"
                    if previous is not None else None
                ),
                events=tuple(events),
                mode=mode,
            )

        raise RouteUnavailable(
            reason="all_routes_cooled",
            attempts=attempts,
            last_plan=last_plan,
            mode=mode,
            excluded=excluded_details(),
        )

    # ---------------------------------------------------------------- internals

    def _resolve_mode(
        self,
        request: SelectionRequest,
        mode: str | None,
        allow_paid: bool | None,
    ) -> str:
        resolved = mode or request.mode
        if resolved not in {"FREE_FIRST", "EXPLICIT"}:
            raise ValueError(f"Unknown mode: {resolved}")
        paid = request.allow_paid if allow_paid is None else bool(allow_paid)
        if paid and resolved != "EXPLICIT":
            raise ValueError("allow_paid requires EXPLICIT mode")
        if resolved == "FREE_FIRST" and (
            request.allow_trial or request.prefer_paid
        ):
            raise ValueError("FREE_FIRST cannot allow trial or paid preference")
        return resolved

    def _concurrency_limit(self, plan: SelectionResult) -> int:
        value = plan.provider.get("concurrency_limit")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
            return value
        return self.default_concurrency

    def _effective_buckets(self, plan: SelectionResult) -> list[QuotaBucket]:
        return self._effective_buckets_for(
            plan.route.provider_id,
            plan.route.model_id,
            plan.provider,
            plan.model,
        )

    def _effective_buckets_for(
        self,
        provider_id: str,
        model_id: str,
        provider: Mapping[str, Any],
        model: Mapping[str, Any],
    ) -> list[QuotaBucket]:
        key = str(provider.get("api_key_env") or "")
        runtime = self.ledger.current_quotas(provider_id, model_id, key)
        runtime_model = {
            (bucket.period, bucket.unit): bucket
            for bucket in runtime
            if bucket.scope == "model"
        }
        runtime_shared = {
            (bucket.period, bucket.unit): bucket
            for bucket in runtime
            if bucket.scope != "model"
        }
        catalog_rows = model.get("quotas") or []
        merged: dict[tuple[str, str], QuotaBucket] = {}
        for row in catalog_rows:
            if not isinstance(row, Mapping):
                continue
            bucket = _quota_bucket(row)
            bucket_key = (bucket.period, bucket.unit)
            if bucket.scope == "model":
                merged[bucket_key] = runtime_model.get(bucket_key, bucket)
            else:
                merged[bucket_key] = runtime_shared.get(bucket_key, bucket)
        for bucket_key, bucket in runtime_model.items():
            merged.setdefault(bucket_key, bucket)
        for bucket_key, bucket in runtime_shared.items():
            merged.setdefault(bucket_key, bucket)
        return list(merged.values())

    def _quota_details(
        self,
        request: SelectionRequest,
        model: Mapping[str, Any],
        provider: Mapping[str, Any],
        buckets: Sequence[QuotaBucket],
    ) -> tuple[bool, bool, dict[str, Any]]:
        now = _now(self._clock)
        concurrency_value = provider.get("concurrency_limit")
        concurrency = (
            int(concurrency_value)
            if isinstance(concurrency_value, int) and not isinstance(concurrency_value, bool) and concurrency_value >= 1
            else self.default_concurrency
        )
        active = self.ledger.active_count(
            model["provider_id"],
            str(provider.get("api_key_env") or ""),
        )
        if active >= concurrency:
            return False, False, {
                "reason": "concurrency_limit",
                "active": active,
                "limit": concurrency,
            }
        finite = [bucket for bucket in buckets if bucket.limit is not None]
        if not finite:
            return True, False, {"reason": "quota_unknown", "active": active, "limit": concurrency}
        for bucket in finite:
            remaining = bucket.remaining if bucket.remaining is not None else bucket.limit
            if bucket.reset_at is not None and bucket.reset_at <= now:
                remaining = bucket.limit
            need = self._estimate_tokens(request, model)
            if bucket.unit == "request":
                need = 1
            if remaining is None or remaining < need:
                return False, True, {
                    "reason": "quota_exhausted",
                    "period": bucket.period,
                    "unit": bucket.unit,
                    "remaining": remaining,
                    "limit": bucket.limit,
                    "needed": need,
                    "reset_at": bucket.reset_at,
                }
        return True, True, {
            "reason": "ok",
            "buckets": [
                {
                    "period": bucket.period,
                    "unit": bucket.unit,
                    "limit": bucket.limit,
                    "remaining": bucket.remaining,
                    "reset_at": bucket.reset_at,
                }
                for bucket in finite
            ],
        }

    def _quota_score(self, buckets: Sequence[QuotaBucket]) -> float:
        finite = [bucket for bucket in buckets if bucket.limit is not None]
        if not finite:
            return 0.70
        ratios: list[float] = []
        now = _now(self._clock)
        for bucket in finite:
            remaining = bucket.remaining if bucket.remaining is not None else bucket.limit
            if bucket.reset_at is not None and bucket.reset_at <= now:
                ratios.append(1.0)
                continue
            if remaining is None:
                ratios.append(0.50)
                continue
            ratios.append(max(0.0, min(1.0, remaining / max(1, bucket.limit))))
        return max(0.0, min(1.0, min(ratios)))

    def _build_candidates(
        self, request: SelectionRequest, mode: str
    ) -> list[Candidate]:
        now = _now(self._clock)
        required_caps = set(request.required_capabilities) | {"chat"}
        if request.tools:
            required_caps.add("tools")
        for message in request.messages:
            if not isinstance(message, Mapping):
                continue
            content = message.get("content")
            if isinstance(content, list):
                if any(
                    isinstance(part, Mapping) and part.get("type") == "image_url"
                    for part in content
                ):
                    required_caps.add("vision")
                    break
        result: list[Candidate] = []
        for model in self.catalog.models(include_removed=False):
            provider = self.catalog.provider_record(model["provider_id"])
            if provider is None or provider.get("enabled") is False:
                continue
            provider_id = model["provider_id"]
            model_id = model["model_id"]
            api_key_env = str(provider.get("api_key_env") or "")
            if provider_id in BLOCKED_PROVIDER_IDS:
                result.append(self._blocked(
                    model, provider, "provider_blocked",
                    "Провайдер заблокирован политикой (например, TokenClub).",
                    None, False, False, {},
                ))
                continue
            if (provider_id, model_id) in request.excluded_routes:
                continue
            if provider_id in request.excluded_provider_ids:
                continue
            if model_id in request.excluded_model_ids:
                continue
            availability = model.get("availability")
            if availability in {"removed", "auth_error", "billing_error", "unavailable"}:
                continue
            if self.ledger.has_uncertain(provider_id, model_id, api_key_env):
                result.append(self._blocked(
                    model, provider, "uncertain_pending",
                    "Предыдущий запрос завершился неопределённо; маршрут "
                    "ждёт явного решения оператора (release_uncertain).",
                    None, False, False, {},
                ))
                continue
            retry_at = route_retry_at(provider_id, model_id, now=now)
            if retry_at is not None:
                result.append(self._blocked(
                    model, provider, "cooldown",
                    f"Маршрут временно в cooldown; повтор после "
                    f"{_utc_time(retry_at) if retry_at else 'неизвестного времени'}.",
                    {"reason": "cooldown", "retry_at": retry_at},
                    False,
                    model.get("verified") is not True,
                ))
                continue
            # A historical rate_limited marker is only blocking while the
            # shared cooldown is still active; after expiry the route may be
            # probed again and success will restore availability.
            caps = _capabilities(model)
            missing_caps = sorted(required_caps - caps)
            if missing_caps:
                result.append(self._blocked(
                    model, provider, f"missing_capabilities:{','.join(missing_caps)}",
                    "Не хватает обязательных возможностей: "
                    + ", ".join(missing_caps),
                    None, False, False, {},
                ))
                continue
            raw_context = model.get("context_window")
            context = _safe_positive_int(raw_context)
            context_unknown = False
            prompt_tokens = max(
                1, (len(request.prompt or "") + len(request.system or "")) // 4
            )
            if request.required_context_tokens is not None:
                if context is not None and context < int(request.required_context_tokens):
                    result.append(self._blocked(
                        model, provider, "context_too_small",
                        f"Контекст {context} меньше требуемого "
                        f"{request.required_context_tokens}.",
                        None, False, False, {},
                    ))
                    continue
                context_unknown = context is None
            elif context is not None and context < prompt_tokens:
                result.append(self._blocked(
                    model, provider, "context_too_small",
                    f"Контекст {context} меньше оценки промпта {prompt_tokens}.",
                    None, False, False, {},
                ))
                continue
            raw_max_output = model.get("max_output_tokens")
            max_output = _safe_positive_int(raw_max_output)
            if request.required_max_output_tokens is not None:
                if max_output is not None and max_output < int(request.required_max_output_tokens):
                    result.append(self._blocked(
                        model, provider, "max_output_too_small",
                        f"max_output_tokens {max_output} меньше требуемого "
                        f"{request.required_max_output_tokens}.",
                        None, False, False, {},
                    ))
                    continue
            if request.max_output_tokens is not None:
                if max_output is not None and max_output < int(request.max_output_tokens):
                    result.append(self._blocked(
                        model, provider, "max_output_too_small",
                        f"max_output_tokens {max_output} меньше запрошенного "
                        f"max_output_tokens={request.max_output_tokens}.",
                        None, False, False, {},
                    ))
                    continue
            max_output_unknown = max_output is None
            if not request.allow_unverified and model.get("verified") is not True:
                result.append(self._blocked(
                    model, provider, "unverified", "Модель не проверена выполнением.",
                    None, False, False, {},
                ))
                continue
            if model.get("stale") and request.strict_freshness:
                result.append(self._blocked(
                    model, provider, "stale_catalog", "Каталог устарел (strict_freshness).",
                    None, False, False, {},
                ))
                continue
            cost_class = str(model.get("cost_class") or "UNKNOWN")
            if cost_class in FREE_CLASSES and self.route_guard is not None:
                try:
                    self.route_guard(provider_id, model_id, cost_class)
                except Exception as exc:  # noqa: BLE001 — the guard's rejection is authoritative
                    result.append(self._blocked(
                        model, provider, "not_approved",
                        f"Маршрут не подтверждён бесплатной policy владельцем: "
                        f"{_safe_text(str(exc), 200) or exc.__class__.__name__}.",
                        None, False, False, {},
                    ))
                    continue
            if mode == "FREE_FIRST":
                if cost_class not in FREE_CLASSES:
                    result.append(self._blocked(
                        model, provider, "not_free_for_free_first",
                        f"Тариф {cost_class} не разрешён в FREE_FIRST.",
                        None, False, False, {},
                    ))
                    continue
            else:
                if cost_class == "PAID" and not request.allow_paid:
                    result.append(self._blocked(
                        model, provider, "paid_not_allowed",
                        "Платная модель требует явного разрешения.",
                        None, False, False, {},
                    ))
                    continue
                if cost_class == "TRIAL_CREDITS" and not request.allow_trial:
                    result.append(self._blocked(
                        model, provider, "trial_not_allowed",
                        "Пробные кредиты требуют отдельного разрешения.",
                        None, False, False, {},
                    ))
                    continue
            buckets = self._effective_buckets_for(
                provider_id, model_id, provider, model
            )
            quota_ok, quota_known, quota_details = self._quota_details(
                request, model, provider, buckets
            )
            if not quota_ok:
                result.append(self._blocked(
                    model, provider, str(quota_details.get("reason") or "quota_unavailable"),
                    "Квоты/параллелизм не позволяют выбрать модель.",
                    quota_details, quota_known, False,
                    {"quota": quota_details},
                ))
                continue
            rating = self.catalog.get_rating(request.role, provider_id, model_id)
            raw_quality = rating.get("quality")
            try:
                quality = 0.5 if raw_quality is None else float(raw_quality)
            except (TypeError, ValueError):
                quality = 0.5
            if not (0.0 <= quality <= 1.0) or quality != quality:
                quality = 0.5
            basis = str(rating.get("basis") or "prior")
            measured = bool(rating.get("measured")) or basis == "measured"
            success_calls = int(model.get("success_calls") or 0)
            error_calls = int(model.get("error_calls") or 0)
            total_calls = success_calls + error_calls
            if total_calls >= 2:
                reliability = success_calls / total_calls
            elif total_calls == 1:
                reliability = 1.0 if success_calls else 0.5
            else:
                reliability = 0.5
            latency_avg = model.get("latency_ms_avg")
            latency_score = (
                1.0 / (1.0 + float(latency_avg) / 1000.0)
                if latency_avg is not None and success_calls > 0
                else 0.5
            )
            cost_score = (
                1.0 if cost_class in FREE_CLASSES
                else 0.65 if cost_class == "TRIAL_CREDITS"
                else 0.10 if cost_class == "PAID"
                else 0.50
            )
            quota_score = self._quota_score(buckets)
            fit_score = 1.0 - (0.05 if (context_unknown or max_output_unknown) else 0.0)
            weights = ROLE_PROFILES[request.role]
            components = {
                "quality": quality,
                "fit": fit_score,
                "reliability": reliability,
                "latency": latency_score,
                "cost": cost_score,
                "quota": quota_score,
            }
            score = 100.0 * sum(
                weights[name] * components[name] for name in weights
            )
            reasons = self._reasons(
                request, model, rating, basis, measured, quality, reliability,
                latency_score, cost_class, quota_known, quota_score, context_unknown,
                max_output_unknown, buckets,
            )
            reason_codes = self._reason_codes(
                basis, measured, quality, cost_class, quota_known,
                context_unknown, max_output_unknown, model,
            )
            estimated = self._estimate_cost(model)
            result.append(Candidate(
                model=model,
                provider=provider,
                rating=rating,
                score=max(0.0, min(100.0, score)),
                components=components,
                reasons=reasons,
                reason_codes=reason_codes,
                quota_ok=True,
                quota_known=quota_known,
                quota_details=quota_details,
                eligible=True,
                block_reason=None,
                cost_class=cost_class,
                unverified=model.get("verified") is not True,
                estimated_cost_usd=estimated,
                active_calls=self.ledger.active_count(
                    provider_id,
                    str(provider.get("api_key_env") or ""),
                    model_id=model_id,
                ),
            ))
        return result

    def _blocked(
        self,
        model: Mapping[str, Any],
        provider: Mapping[str, Any],
        code: str,
        reason: str,
        quota_details: Mapping[str, Any] | None,
        quota_known: bool,
        unverified: bool,
        extra: Mapping[str, Any] | None = None,
    ) -> Candidate:
        return Candidate(
            model=model,
            provider=provider,
            rating={},
            score=0.0,
            components={},
            reasons=(reason,),
            reason_codes=(code,),
            quota_ok=False,
            quota_known=quota_known,
            quota_details=dict(quota_details or {}),
            eligible=False,
            block_reason=code,
            cost_class=str(model.get("cost_class") or "UNKNOWN"),
            unverified=unverified or model.get("verified") is not True,
            estimated_cost_usd=self._estimate_cost(model),
            active_calls=0,
        )

    def _reasons(
        self,
        request: SelectionRequest,
        model: Mapping[str, Any],
        rating: Mapping[str, Any],
        basis: str,
        measured: bool,
        quality: float,
        reliability: float,
        latency_score: float,
        cost_class: str,
        quota_known: bool,
        quota_score: float,
        context_unknown: bool,
        max_output_unknown: bool,
        buckets: Sequence[QuotaBucket],
    ) -> tuple[str, ...]:
        reasons = [
            f"качество {quality:.2f} "
            f"({'измерено, n=' + str(rating.get('sample_size')) if measured else 'осторожный резерв, не измерено'})",
            f"возможности: {', '.join(sorted(_capabilities(model)))}",
        ]
        if request.required_context_tokens is not None:
            context = model.get("context_window")
            if context is None:
                reasons.append(f"контекст не заявлен (требуется {request.required_context_tokens})")
            else:
                reasons.append(f"контекст {context} (требуется {request.required_context_tokens})")
        if quota_known:
            parts = []
            for bucket in buckets:
                if bucket.limit is None:
                    continue
                remaining = bucket.remaining if bucket.remaining is not None else bucket.limit
                if bucket.reset_at is not None and bucket.reset_at <= _now(self._clock):
                    remaining = bucket.limit
                parts.append(
                    f"{bucket.period} {remaining}/{bucket.limit} "
                    f"({remaining / max(1, bucket.limit):.0%})"
                )
            reasons.append("квота: " + ("; ".join(parts) if parts else "лимит без остатка"))
        else:
            reasons.append("квота не известна; действует ограничение параллельных запросов")
        reasons.append(f"стоимость: {COST_LABELS.get(cost_class, cost_class)}")
        if latency_score >= 0.9:
            reasons.append("низкая задержка")
        elif latency_score <= 0.6:
            reasons.append("высокая задержка")
        if model.get("verified") is not True:
            reasons.append("модель не проверена выполнением")
        if context_unknown or max_output_unknown:
            reasons.append("часть характеристик не заявлена (осторожно)")
        if model.get("availability") == "rate_limited":
            reasons.append("ранее был rate limit; cooldown истёк, требуется проверка вызовом")
        return tuple(reasons)

    def _reason_codes(
        self,
        basis: str,
        measured: bool,
        quality: float,
        cost_class: str,
        quota_known: bool,
        context_unknown: bool,
        max_output_unknown: bool,
        model: Mapping[str, Any],
    ) -> tuple[str, ...]:
        codes = ["selected"]
        codes.append("quality_measured" if measured else "quality_prior")
        if measured and quality < 0.6:
            codes.append("quality_below_threshold")
        codes.append("capabilities_ok")
        codes.append("cost_" + cost_class.lower())
        codes.append("quota_known" if quota_known else "quota_unknown")
        if context_unknown:
            codes.append("context_unverified")
        if max_output_unknown:
            codes.append("max_output_unverified")
        if model.get("verified") is not True:
            codes.append("unverified_model")
        return tuple(dict.fromkeys(codes))

    def _estimate_cost(self, model: Mapping[str, Any]) -> float | None:
        provider_id = model.get("provider_id")
        model_id = model.get("model_id")
        # Prices live on the model record; the provider record is not needed.
        input_price = model.get("input_price_per_million")
        output_price = model.get("output_price_per_million")
        if input_price is None and output_price is None:
            return None
        # Estimate with a 1k/1k token reference; exact usage comes from the runner.
        return round(
            (1000 * float(input_price or 0) + 1000 * float(output_price or 0)) / 1_000_000,
            9,
        )

    def _estimate_tokens(
        self, request: SelectionRequest, model: Mapping[str, Any]
    ) -> int:
        max_output = request.max_output_tokens or int(model.get("max_output_tokens") or 1024)
        return _estimate_tokens(request.prompt, request.system, max_output)

    def _no_route_error(
        self,
        request: SelectionRequest,
        mode: str,
        candidates: Sequence[Candidate],
    ) -> NoEligibleRoute:
        quota_blocked = [
            item for item in candidates
            if not item.eligible and item.quota_details.get("reason") in {
                "quota_exhausted", "concurrency_limit"
            }
        ]
        cooled = [
            item for item in candidates
            if not item.eligible and item.block_reason == "cooldown"
        ]
        if quota_blocked:
            reason = "quota_exhausted"
        elif cooled:
            reason = "all_routes_cooled"
        else:
            reason = "no_eligible_model"
        paid = [
            {
                "provider_id": item.model["provider_id"],
                "model_id": item.model["model_id"],
                "cost_class": item.cost_class,
                "reason": item.block_reason or "not eligible",
                "requires_owner_approval": item.cost_class not in FREE_CLASSES,
            }
            for item in candidates
            if item.cost_class not in FREE_CLASSES
            and item.block_reason in {None, "paid_not_allowed", "trial_not_allowed"}
        ]
        return NoEligibleRoute(
            reason=reason,
            mode=mode,
            excluded=[
                {
                    "provider_id": item.model["provider_id"],
                    "model_id": item.model["model_id"],
                    "reason": item.block_reason,
                    "quota_ok": item.quota_ok,
                }
                for item in candidates
            ],
            paid_candidates=paid,
            cooldown_details=[
                item.quota_details for item in candidates
                if item.block_reason == "cooldown"
            ],
            request=request,
        )

    def _cooldown_seconds(self, route: RouteRef) -> float | None:
        retry_at = route_retry_at(route.provider_id, route.model_id, now=_now(self._clock))
        if retry_at is None:
            return None
        return max(0.0, retry_at - _now(self._clock))

    def _cooldown_details(self) -> list[dict[str, Any]]:
        return []

    def _event(
        self,
        event_type: str,
        *,
        request: SelectionRequest,
        provider_id: str | None = None,
        model_id: str | None = None,
        from_provider_id: str | None = None,
        from_model_id: str | None = None,
        reason: str | None = None,
        reason_code: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> ModelEvent:
        event = make_event(
            event_type,
            ts=_now(self._clock),
            agent_id=request.agent_id,
            task_id=request.task_id,
            role=request.role,
            provider_id=provider_id,
            model_id=model_id,
            from_provider_id=from_provider_id,
            from_model_id=from_model_id,
            reason=reason,
            reason_code=reason_code,
            data=data,
        )
        if self.event_bus is not None:
            self.event_bus.emit(event)
        return event

    def _record_catalog_execution(
        self,
        plan: SelectionResult,
        *,
        success: bool,
        latency_ms: float | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        error: str | None = None,
        uncertain: bool = False,
        availability: str | None = None,
    ) -> None:
        """Update catalog telemetry without ever failing a completed work item."""
        try:
            self.catalog.record_execution(
                plan.route.provider_id,
                plan.route.model_id,
                success=success,
                latency_ms=latency_ms,
                error=error,
                uncertain=uncertain,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd,
                availability=availability,
            )
        except Exception:
            return

    def _sync_catalog_runtime_quota(self, plan: SelectionResult, buckets: Sequence[QuotaBucket]) -> None:
        """Mirror runtime quota usage back onto the catalog for observability.

        The ledger is authoritative for enforcement; the catalog is the
        human-facing snapshot.  A sync failure must not fail an execution, so
        it is deliberately non-throwing.
        """
        try:
            key = str(plan.provider.get("api_key_env") or "")
            runtime = self.ledger.current_quotas(
                plan.route.provider_id, plan.route.model_id, key
            )
            for bucket in runtime:
                if bucket.remaining is None:
                    continue
                self.catalog.set_quota_remaining(
                    plan.route.provider_id,
                    plan.route.model_id,
                    bucket.period,
                    bucket.unit,
                    bucket.remaining,
                    source="ai-team-ledger",
                )
        except Exception:
            return

    def _quota_summary(
        self, plan: SelectionResult, buckets: Sequence[QuotaBucket]
    ) -> dict[str, Any]:
        key = str(plan.provider.get("api_key_env") or "")
        try:
            runtime = self.ledger.current_quotas(
                plan.route.provider_id, plan.route.model_id, key
            )
        except Exception:
            runtime = []
        shown = runtime if runtime else list(buckets)
        return {
            "known": any(bucket.limit is not None for bucket in shown),
            "buckets": [
                {
                    "period": bucket.period,
                    "unit": bucket.unit,
                    "limit": bucket.limit,
                    "remaining": bucket.remaining,
                    "reset_at": bucket.reset_at,
                }
                for bucket in shown
            ],
        }