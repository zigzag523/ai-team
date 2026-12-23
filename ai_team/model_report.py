"""Human-readable Telegram/diagnostic status for the model catalog.

The renderer is pure text assembly: it never performs network calls and never
invokes the Router.  It is safe to call on every dashboard refresh.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from ai_team.model_catalog import FREE_CLASSES, ModelCatalog
from ai_team.model_events import MODEL_EVENT_TYPES, ModelEvent


COST_LABELS = {
    "PERMANENT_FREE": "постоянно бесплатно",
    "DAILY_FREE": "бесплатно в день",
    "MONTHLY_FREE": "бесплатно в месяц",
    "TRIAL_CREDITS": "пробные кредиты",
    "PAID": "платно",
    "UNKNOWN": "стоимость неизвестна",
}

AVAILABILITY_LABELS = {
    "available": "доступна",
    "discovered": "обнаружена, не проверена",
    "unavailable": "недоступна",
    "removed": "удалена",
    "rate_limited": "лимит/cooling",
    "auth_error": "ошибка авторизации",
    "billing_error": "проблема оплаты",
    "unknown": "статус неизвестен",
}


def _route_of(result: Any) -> Any:
    for attr in ("route", "plan", "selection"):
        value = getattr(result, attr, None)
        if value is not None and hasattr(value, "provider_id") and hasattr(value, "model_id"):
            return value
    return None


def _selection_of(result: Any) -> Any:
    for attr in ("selection", "plan"):
        value = getattr(result, attr, None)
        if value is not None and hasattr(value, "reasons"):
            return value
    return None


def _model_label(model: Mapping[str, Any] | None) -> str:
    if not model:
        return "—"
    return f"{model.get('provider_id')}/{model.get('model_id')}"


def _quota_text(quotas: Iterable[Mapping[str, Any]]) -> str:
    parts = []
    for quota in quotas:
        limit = quota.get("limit")
        remaining = quota.get("remaining")
        if limit is None and remaining is None:
            continue
        left = f"{remaining}/{limit}" if remaining is not None and limit is not None else (
            str(remaining) if remaining is not None else "?"
        )
        reset = quota.get("reset_at")
        if reset:
            try:
                import datetime as _dt

                reset_value = float(reset)
                reset_text = _dt.datetime.fromtimestamp(
                    reset_value, _dt.timezone.utc
                ).strftime("%H:%M UTC")
            except (TypeError, ValueError, OverflowError, OSError):
                reset_text = ""
        else:
            reset_text = ""
        period = quota.get("period") or "?"
        parts.append(f"{period}: {left}" + (f" (сброс {reset_text})" if reset_text else ""))
    return "; ".join(parts) if parts else "неизвестна"


def _agent_line(agent_id: str, result: Any) -> str:
    route = _route_of(result)
    selection = _selection_of(result)
    if route is None:
        return f"• {agent_id}: модель не выбрана"
    provider = getattr(route, "provider_id", None)
    model = getattr(route, "model_id", None)
    model_record = getattr(result, "model", None)
    if model_record is None and selection is not None:
        model_record = getattr(selection, "model", None)
    cost_class = getattr(selection, "cost_class", None)
    if cost_class is None and model_record is not None:
        cost_class = model_record.get("cost_class")
    reasons = getattr(selection, "reasons", None)
    if reasons is None:
        reasons = getattr(result, "reasons", None)
    reason_text = "; ".join(str(item) for item in (reasons or [])) if reasons else "причины не записаны"
    text = f"• {agent_id}: {provider}/{model} — {COST_LABELS.get(cost_class, cost_class or '—')}"
    text += f"\n  почему: {reason_text}"
    uncertain = getattr(result, "uncertain_result", False)
    if uncertain:
        text += "\n  ВНИМАНИЕ: результат предыдущего запроса не определён; повтор не выполнялся."
    return text


def _event_field(event: Any, name: str, default: Any = None) -> Any:
    if isinstance(event, Mapping):
        return event.get(name, default)
    return getattr(event, name, default)


def _switch_line(event: ModelEvent | Mapping[str, Any]) -> str:
    event_type = _event_field(event, "type")
    agent_id = _event_field(event, "agent_id") or "agent"
    reason = _event_field(event, "reason") or _event_field(event, "reason_code")
    if event_type == "model.switched":
        return (
            f"• {agent_id}: {_event_field(event, 'from_provider_id')}/"
            f"{_event_field(event, 'from_model_id')} "
            f"→ {_event_field(event, 'to_provider_id')}/{_event_field(event, 'to_model_id')} — {reason}"
        )
    if event_type == "quota.exhausted":
        return (
            f"• {agent_id}: квота исчерпана "
            f"({_event_field(event, 'provider_id')}/{_event_field(event, 'model_id')}) — {reason}"
        )
    if event_type == "route.blocked":
        return (
            f"• {agent_id}: маршрут {_event_field(event, 'provider_id')}/"
            f"{_event_field(event, 'model_id')} заблокирован — {reason}"
        )
    return f"• {agent_id}: {event_type} — {reason or ''}"


def render_status(
    catalog: ModelCatalog,
    assignments: Mapping[str, Any] | Sequence[Any] = (),
    switches: Iterable[ModelEvent | Mapping[str, Any]] = (),
    *,
    limit: int = 4096,
    include_quota: bool = True,
) -> str:
    """Render a Telegram-safe status card (<= ``limit`` characters)."""
    if isinstance(assignments, Mapping):
        items = list(assignments.items())
    else:
        items = []
        for index, result in enumerate(assignments):
            agent_id = getattr(result, "agent_id", None) or f"agent_{index + 1}"
            items.append((agent_id, result))

    counts = catalog.counts()
    available_free = 0
    unavailable: list[str] = []
    quota_lines: list[str] = []
    for model in catalog.models(include_removed=False):
        if model.get("cost_class") in FREE_CLASSES and model.get("availability") == "available":
            available_free += 1
        if model.get("availability") in {
            "rate_limited", "auth_error", "billing_error", "unavailable"
        }:
            unavailable.append(
                f"{model['provider_id']}/{model['model_id']} "
                f"({AVAILABILITY_LABELS.get(model['availability'], model['availability'])})"
            )
        if include_quota and model.get("quotas"):
            quota_lines.append(
                f"{model['provider_id']}/{model['model_id']}: {_quota_text(model['quotas'])}"
            )

    lines = [
        "🤖 AI TEAM — модельный статус",
        f"Провайдеры подключены: {counts.providers_with_credentials} "
        f"(из {counts.enabled_providers} включены)",
        f"Моделей обнаружено: {counts.models} "
        f"(доступно/проверено: {counts.available_models}, не проверено: {counts.unverified_models})",
        f"Бесплатных: {counts.free_models} (доступны бесплатно: {available_free}); "
        f"пробных: {counts.trial_credits}; платных: {counts.paid}; "
        f"стоимость неизвестна: {counts.unknown_cost}",
        f"Удаленных: {counts.removed_models}; временно недоступны: {len(unavailable)}",
    ]
    if unavailable:
        lines.append("Недоступны: " + ", ".join(unavailable[:12]))
    if include_quota and quota_lines:
        lines.append("Квоты (остаток/лимит):")
        lines.extend(f"  {line}" for line in quota_lines[:15])
        if len(quota_lines) > 15:
            lines.append(f"  ... и ещё {len(quota_lines) - 15}")

    lines.append("Выбор по агентам:")
    if items:
        lines.extend(_agent_line(agent_id, result) for agent_id, result in items)
    else:
        lines.append("  агенты не назначены")

    switch_list = [
        event for event in switches
        if _event_field(event, "type") in MODEL_EVENT_TYPES
    ]
    if switch_list:
        lines.append("Последние переключения:")
        lines.extend(f"  {_switch_line(event)}" for event in list(switch_list)[-6:])
    if counts.free_models == 0:
        lines.append("⚠ Подтверждённых бесплатных маршрутов нет; платные маршруты не выбираются автоматически.")

    text = "\n".join(lines)
    limit = max(0, int(limit))
    if len(text) > limit:
        if limit <= 12:
            text = text[:limit]
        else:
            text = text[: limit - len("\n… (обрезано)")] + "\n… (обрезано)"
    return text


def render_catalog_summary(catalog: ModelCatalog, *, limit: int = 4096) -> str:
    counts = catalog.counts()
    lines = [
        "Каталог моделей AI TEAM",
        f"Провайдеры: {counts.providers} (включено: {counts.enabled_providers})",
        f"Модели: {counts.models} (доступно: {counts.available_models}, "
        f"не проверено: {counts.unverified_models}, удалено: {counts.removed_models})",
        f"Бесплатные: {counts.free_models} "
        f"(permanent {counts.permanent_free}, daily {counts.daily_free}, "
        f"monthly {counts.monthly_free}); trial {counts.trial_credits}; "
        f"paid {counts.paid}; unknown {counts.unknown_cost}",
        f"Квоты: известны у {counts.quotas_known} моделей, отсутствуют у {counts.quotas_unknown}",
    ]
    text = "\n".join(lines)
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text
    if limit <= 2:
        return text[:limit]
    return text[: limit - 2] + "\n…"