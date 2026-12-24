"""Adapter between the Smart Model Manager and the existing ModelRouter.

The adapter does not implement routing policy and does not modify ``router.json``
or ``ai-team-policy.json``.  It asks the manager for a route, verifies that the
route is allowed by the existing Router Policy (free allow-list or explicit
paid role approval), then executes exactly that route through the existing
``ModelRouter`` with a narrowed in-memory config and fallback/retry disabled so
the manager remains the only fallback/quota decision maker.

If full integration needs protected components changed, this adapter plus
``docs/MODEL_CATALOG_SMART_MANAGER.md`` is the hand-off for GPT-2.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

from ai_team.model_catalog import FREE_CLASSES, ModelCatalog
from ai_team.smart_model_manager import (
    CompletionResult,
    RouteRef,
    RouteRunner,
    RunnerResult,
    SelectionRequest,
    SelectionResult,
    SmartModelManager,
)


class RouteNotApproved(RuntimeError):
    """The selected route is not allowed by the existing Router Policy."""

    code = "route_not_approved"
    not_sent = True
    pre_send_rejection = True
    requires_user_action = True


class SmartModelRouterAdapter:
    def __init__(
        self,
        manager: SmartModelManager,
        *,
        router_factory: Callable[[dict[str, Any]], Any] | None = None,
        base_config: dict[str, Any] | None = None,
    ) -> None:
        self.manager = manager
        self._router_factory = router_factory or self._default_router
        self._base_config = base_config

    @staticmethod
    def _default_router(config: dict[str, Any]) -> Any:
        from llm_router import ModelRouter

        return ModelRouter(config=config)

    # ---------------------------------------------------------------- selection

    def select(
        self,
        request: SelectionRequest,
        *,
        mode: str | None = None,
        allow_paid: bool | None = None,
        allow_trial: bool | None = None,
    ) -> SelectionResult:
        if allow_trial is not None:
            request = replace(request, allow_trial=bool(allow_trial))
        plan = self.manager.select_route(
            request, mode=mode, allow_paid=allow_paid
        )
        self._assert_approvable(plan, request, allow_paid=allow_paid)
        return plan

    # ----------------------------------------------------------------- execution

    def complete(
        self,
        request: SelectionRequest,
        *,
        mode: str | None = None,
        allow_paid: bool | None = None,
        allow_trial: bool | None = None,
        messages: Sequence[Mapping[str, Any]] | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
    ) -> CompletionResult:
        if allow_trial is not None:
            request = replace(request, allow_trial=bool(allow_trial))
        resolved_mode = mode or request.mode
        paid = request.allow_paid if allow_paid is None else bool(allow_paid)
        extra_caps: set[str] = set(request.required_capabilities)
        messages_all = tuple(request.messages) + tuple(messages or ())
        tools_all = tuple(request.tools) + tuple(tools or ())
        if tools_all:
            extra_caps.add("tools")
        if messages_all:
            for message in messages_all:
                content = message.get("content")
                if isinstance(content, list):
                    if any(
                        isinstance(part, dict) and part.get("type") == "image_url"
                        for part in content
                    ):
                        extra_caps.add("vision")
        augmented = replace(
            request,
            required_capabilities=frozenset(extra_caps),
            messages=messages_all,
            tools=tools_all,
        )
        # Fail closed before any reservation/execution if the best route is not
        # allowed by the existing policy.
        initial = self.manager.select_route(
            augmented, mode=resolved_mode, allow_paid=paid
        )
        self._assert_approvable(initial, augmented, allow_paid=paid)
        runner = _ModelRouterRunner(self, augmented, allow_paid=paid)
        return self.manager.complete(
            augmented, runner, mode=resolved_mode, allow_paid=paid
        )

    # ---------------------------------------------------------------- internals

    def _assert_approvable(
        self,
        plan: SelectionResult,
        request: SelectionRequest,
        *,
        allow_paid: bool | None,
    ) -> None:
        self._assert_route_approvable(
            plan.route.provider_id,
            plan.route.model_id,
            plan.model.get("cost_class"),
            request,
            allow_paid=allow_paid,
        )

    def _assert_route_approvable(
        self,
        provider: str,
        model: str,
        cost_class: Any,
        request: SelectionRequest,
        *,
        allow_paid: bool | None,
    ) -> None:
        from ai_team.router_policy import approved_paid_routes, confirmed_free_route

        if cost_class in FREE_CLASSES:
            if not confirmed_free_route(provider, model):
                raise RouteNotApproved(
                    f"Маршрут {provider}/{model} не подтверждён бесплатной policy. "
                    "Зарегистрируйте модель и явно добавьте пару в policy "
                    "(owner-действие), затем повторите. Адаптер не меняет policy."
                )
            return
        paid = request.allow_paid if allow_paid is None else bool(allow_paid)
        trial = request.allow_trial
        if cost_class == "TRIAL_CREDITS":
            if not trial:
                raise RouteNotApproved(
                    f"Пробные кредиты {provider}/{model} требуют отдельного разрешения "
                    "(allow_trial=True); они не считаются постоянным бесплатным тарифом."
                )
            return
        if not paid:
            raise RouteNotApproved(
                f"Маршрут {provider}/{model} не является подтверждённым бесплатным; "
                "используйте FREE_FIRST или явное разрешение платного маршрута."
            )
        try:
            approved = approved_paid_routes(request.role)
        except Exception:
            approved = []
        approved_pairs: set[tuple[Any, Any]] = set()
        for item in approved:
            if isinstance(item, Mapping):
                approved_pairs.add((item.get("provider"), item.get("model")))
        if (provider, model) not in approved_pairs:
            raise RouteNotApproved(
                f"Платный маршрут {provider}/{model} не имеет явного разрешения роли "
                f"{request.role!r} в Router Policy."
            )

    def _narrow_config(
        self, route: RouteRef, request: SelectionRequest
    ) -> dict[str, Any]:
        base = self._base_config_or_load()
        config = copy.deepcopy(base)
        config.setdefault("roles", {})
        config["roles"][request.role] = [
            {"provider": route.provider_id, "model": route.model_id}
        ]
        limits = config.setdefault("limits", {})
        # The manager owns fallback/quota; ModelRouter must not retry or walk
        # other routes behind the manager's back.
        limits["max_fallbacks"] = 0
        limits["retry_attempts"] = 0
        return config

    @staticmethod
    def _load_base_config() -> dict[str, Any]:
        from llm_router import load_config

        return load_config()

    def _base_config_or_load(self) -> dict[str, Any]:
        if self._base_config is not None:
            return self._base_config
        self._base_config = self._load_base_config()
        return self._base_config


class _ModelRouterRunner:
    def __init__(
        self,
        adapter: SmartModelRouterAdapter,
        request: SelectionRequest,
        *,
        allow_paid: bool,
    ) -> None:
        self.adapter = adapter
        self.request = request
        self.allow_paid = allow_paid

    def run(self, route: RouteRef, request: SelectionRequest) -> RunnerResult:
        # The adapter augments the request with tools/vision/messages before
        # selection; the manager passes its own (possibly trimmed) request to
        # the runner, so use the augmented copy for the actual ModelRouter call.
        request = self.request
        model_record = self.adapter.manager.catalog.model(
            route.provider_id, route.model_id
        )
        if model_record is None:
            raise RouteNotApproved(
                f"Маршрут {route.provider_id}/{route.model_id} отсутствует в каталоге."
            )
        # Every fallback route must satisfy the same Router Policy/paid approval
        # checks as the initially selected route.
        self.adapter._assert_route_approvable(
            route.provider_id,
            route.model_id,
            model_record.get("cost_class"),
            request,
            allow_paid=self.allow_paid,
        )
        config = self.adapter._narrow_config(route, request)
        router = self.adapter._router_factory(config)
        result = router.generate(
            request.role,
            request.prompt,
            request.system,
            max_output_tokens=request.max_output_tokens,
            required_capabilities=request.required_capabilities,
            allow_paid=self.allow_paid,
            project_id=request.project_id,
            task_id=request.task_id,
            messages=list(request.messages) or None,
            tools=list(request.tools) or None,
        )
        return RunnerResult(
            text=result.text,
            input_tokens=getattr(result, "input_tokens", None),
            output_tokens=getattr(result, "output_tokens", None),
            total_tokens=getattr(result, "total_tokens", None),
            latency_ms=getattr(result, "latency_ms", None),
            cost_usd=getattr(result, "cost_usd", None),
            headers=getattr(result, "headers", None) or {},
            request_id=getattr(result, "request_id", None),
            finish_reason=getattr(result, "finish_reason", None),
            cached_tokens=getattr(result, "cached_tokens", None),
        )