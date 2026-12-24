#!/usr/bin/env python3
"""Route readiness diagnostics for capability-gated features (Vision 1.1 / O3).

Answers one question without any network traffic: *could this project
currently send requests that require a given capability (e.g. ``vision``,
``tools``) through an owner-approved FREE route?*

Rules enforced here (never inferred, never automatic):

- the capability must be explicitly declared on the model in the Provider
  Platform catalogue — never derived from a model name;
- the provider's adapter protocol must declare the capability;
- the provider/model pair must be present in the owner's free allow-list
  (``router_free_routes``) for at least one of the queried roles;
- the provider must be enabled, billed as ``free`` and its API-key
  environment variable must be *present* (fact only — values are never
  read into the report, logs or stdout);
- a paid or unapproved model can never be reported as ready;
- the provider/model `connection_state` must not report an unhealthy or
  unavailable connection; unknown/malformed values fail closed (not READY).

The module performs NO API requests by default. An explicit probe (opt-in)
sends one tiny request to the first ready model only.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

VERDICT_READY = "READY"
VERDICT_NOT_CONFIGURED = "NOT_CONFIGURED"
VERDICT_UNAVAILABLE = "UNAVAILABLE"

_ADD_MODEL_HINT = (
    "настрой модель: python llm_router.py add-model <provider> <model> "
    "--capabilities chat,{capability} — и добавь пару в бесплатный "
    "allow-list роли (раздел «Модели» Telegram-меню)"
)

# connection_state values that mean "reachable / not reported unhealthy".
# Anything else — including a future or malformed value — fails closed and is
# never reported READY. "available" is written by health_check(); the default
# "configured" means not yet probed.
_READY_CONNECTION_STATES = frozenset({"configured", "available"})


def _is_ready_connection_state(state: str) -> bool:
    return str(state or "").strip().lower() in _READY_CONNECTION_STATES


_MISSING = object()


def _normalise_connection_state(
    value: Any, *, default: str = "configured",
) -> str:
    """Return a lowercased state, or "" for a present but malformed value.

    A missing catalogue key uses the schema default ("configured"); a present
    null/empty/non-string value is malformed and fails closed instead of being
    silently upgraded to the ready default.
    """
    if value is _MISSING:
        return default
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return ""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _key_presence(provider: dict[str, Any]) -> tuple[bool, str]:
    """Return (present, env_var_name). The key VALUE is never inspected."""
    env_name = provider.get("api_key_env")
    if not isinstance(env_name, str) or not env_name:
        return False, ""
    try:
        # Единый discovery ключей: сохранённый .env поднимается перед
        # проверкой присутствия (иначе readiness ложно сообщает об отсутствии
        # ключа, который владелец уже сохранил).
        from ai_team.config_health import load_local_env
        load_local_env()
    except Exception:  # noqa: BLE001 — loader не должен ломать диагностику
        pass
    try:
        value = os.environ.get(env_name)
    except (TypeError, ValueError, OSError):  # hostile env entries
        return False, env_name
    return bool(isinstance(value, str) and value.strip()), env_name


def capability_readiness(
    root: Path,
    capability: str,
    *,
    roles: Sequence[str] = ("planner",),
) -> dict[str, Any]:
    """Classify capability readiness for this project. No network I/O.

    Returns a report::

        {"capability", "roles", "verdict", "reasons", "models", "checked_at",
         "root"}

    ``verdict`` is one of READY / NOT_CONFIGURED / UNAVAILABLE. ``models``
    contains one entry per catalogue model declaring the capability with
    per-condition booleans and human-readable reasons; each entry also carries
    ``connection_state`` and ``provider_connection_state``.
    """
    del root  # readiness is read from the owner's XDG config + env, not the repo
    report: dict[str, Any] = {
        "capability": str(capability),
        "roles": [str(role) for role in roles],
        "verdict": VERDICT_UNAVAILABLE,
        "reasons": [],
        "models": [],
        "checked_at": _utc_now(),
    }

    try:
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
    except Exception as exc:  # noqa: BLE001 — corrupt catalogue must not crash
        report["reasons"] = [
            f"каталог провайдеров недоступен ({type(exc).__name__}); "
            "проверь конфигурацию Provider Platform"
        ]
        return report

    try:
        from ai_team.router_policy import load_policy
        policy = load_policy()
    except Exception as exc:  # noqa: BLE001
        report["reasons"] = [
            f"бесплатная policy недоступна ({type(exc).__name__}); "
            "проверь файл router policy"
        ]
        return report

    free_routes = policy.get("router_free_routes", {})
    if not isinstance(free_routes, dict):
        report["reasons"] = ["повреждён список router_free_routes в policy"]
        return report

    allowed: dict[tuple[str, str], list[str]] = {}
    for role in report["roles"]:
        entries = free_routes.get(role)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            provider_id, model_id = entry.get("provider"), entry.get("model")
            if isinstance(provider_id, str) and isinstance(model_id, str):
                allowed.setdefault((provider_id, model_id), []).append(role)

    candidates: list[dict[str, Any]] = []
    unreadable_entries = 0
    try:
        provider_ids = sorted(registry.provider_ids)
    except Exception as exc:  # noqa: BLE001 — corrupt catalogue must not crash
        report["reasons"] = [f"каталог провайдеров повреждён ({type(exc).__name__})"]
        return report

    for provider_id in provider_ids:
        try:
            provider = registry.provider(provider_id)
            specs = registry.models(provider_id, include_disabled=True)
        except Exception:  # noqa: BLE001 — keep diagnosis, fail closed if nothing readable
            unreadable_entries += 1
            continue
        provider_state = _normalise_connection_state(
            provider.get("connection_state", _MISSING))
        for spec in specs:
            if capability not in set(spec.capabilities):
                continue
            reasons: list[str] = []
            enabled = provider.get("enabled") is True and spec.available
            if not enabled:
                reasons.append("провайдер или модель отключены")
            billing = str(provider.get("billing_type") or "unknown")
            if billing != "free":
                reasons.append(f"не бесплатный маршрут (billing={billing})")
            model_state = _normalise_connection_state(spec.connection_state)
            blocked_state = next(
                (state for state in (provider_state, model_state)
                 if not state or not _is_ready_connection_state(state)),
                None,
            )
            if blocked_state is not None:
                reasons.append(
                    "провайдер/модель недоступен "
                    f"(connection_state={blocked_state or 'invalid/missing'})"
                )
            try:
                adapter_ok = registry.supports_request_capabilities(
                    provider_id, {capability})
            except Exception:  # noqa: BLE001
                adapter_ok = False
            if not adapter_ok:
                reasons.append(
                    f"адаптер протокола {provider.get('protocol', '?')} "
                    f"не поддерживает capability '{capability}'")
            roles_hit = allowed.get((provider_id, spec.model_id), [])
            in_policy = bool(roles_hit)
            if not in_policy:
                roles_text = ", ".join(report["roles"])
                reasons.append(
                    f"нет в бесплатном allow-list роли ({roles_text})")
            key_ok, env_name = _key_presence(provider)
            if not key_ok:
                reasons.append(
                    f"API-ключ не задан ({env_name or 'api_key_env не указан'})")
            entry = {
                "provider": provider_id,
                "model": spec.model_id,
                "billing": billing,
                "enabled": bool(enabled),
                "capability_declared": True,
                "adapter_ok": bool(adapter_ok),
                "in_free_policy": in_policy,
                "free_roles": roles_hit,
                "key_present": bool(key_ok),
                "key_env": env_name,
                "connection_state": model_state or "invalid",
                "provider_connection_state": provider_state or "invalid",
                "ready": not reasons,
                "reasons": reasons,
            }
            candidates.append(entry)
            report["models"].append(entry)

    if unreadable_entries:
        reasons = [
            f"каталог/реестр провайдеров нечитаем ({unreadable_entries} "
            "запис(ей)); отказ, не READY"
        ]
        for entry in candidates:
            entry["ready"] = False
            entry["reasons"].append(
                "каталог/реестр нечитаем; вердикт UNAVAILABLE")
        for entry in candidates:
            for reason in entry["reasons"]:
                label = f"{entry['provider']}/{entry['model']}: {reason}"
                if label not in reasons:
                    reasons.append(label)
        report["verdict"] = VERDICT_UNAVAILABLE
        report["reasons"] = reasons[:8]
        return report

    if not candidates:
        report["verdict"] = VERDICT_NOT_CONFIGURED
        report["reasons"] = [
            f"в каталоге нет моделей с явно заявленной capability "
            f"'{capability}'",
            _ADD_MODEL_HINT.format(capability=capability),
        ]
        return report

    if any(entry["ready"] for entry in candidates):
        report["verdict"] = VERDICT_READY
        report["reasons"] = []
        return report

    report["verdict"] = VERDICT_UNAVAILABLE
    seen: list[str] = []
    for entry in candidates:
        for reason in entry["reasons"]:
            label = f"{entry['provider']}/{entry['model']}: {reason}"
            if label not in seen:
                seen.append(label)
    report["reasons"] = seen[:8]
    return report


def probe_ready_model(report: dict[str, Any], *, timeout_seconds: int = 20) -> dict[str, Any]:
    """Send ONE tiny request to the first ready model. Opt-in, free-only.

    Never probes when the readiness verdict is not READY, so a paid or
    unconfigured model can not be contacted accidentally.
    """
    result: dict[str, Any] = {"probed": False}
    if report.get("verdict") != VERDICT_READY:
        result["skipped"] = "нет модели, прошедшей все проверки готовности"
        return result
    ready = next((m for m in report.get("models", []) if m.get("ready")), None)
    if ready is None:
        result["skipped"] = "нет готовой модели"
        return result
    result["probed"] = True
    result["provider"] = ready["provider"]
    result["model"] = ready["model"]
    try:
        from ai_team.provider_platform import ProviderRegistry, ProviderRequest
        registry = ProviderRegistry()
        capability = str(report.get("capability") or "chat")
        allowed_caps = {capability} & {"chat", "vision", "tools",
                                       "structured_output", "json_mode"}
        response = registry.complete(
            ready["provider"],
            ProviderRequest(
                model=ready["model"],
                prompt="Reply with the single word: ok",
                max_output_tokens=8,
                timeout_seconds=max(5, min(int(timeout_seconds), 60)),
                required_capabilities=frozenset(allowed_caps or {"chat"}),
            ),
        )
        result["ok"] = True
        result["request_id"] = response.request_id
    except Exception as exc:  # noqa: BLE001 — sanitized, never includes secrets
        result["ok"] = False
        result["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return result


def format_readiness(report: dict[str, Any], *, title: str | None = None) -> list[str]:
    """Render a report as stdout/dashboard lines. No secret values.

    ``title=None`` renders the default capability header; ``title=""``
    suppresses it (the caller already prints its own status line).
    """
    capability = str(report.get("capability") or "capability")
    verdict = str(report.get("verdict") or VERDICT_UNAVAILABLE)
    header = (f"CAPABILITY {capability}: {verdict}" if title is None else title)
    lines = [header] if header else []
    if verdict == VERDICT_READY:
        ready = [m for m in report.get("models", []) if m.get("ready")]
        for entry in ready:
            roles = ", ".join(entry.get("free_roles") or []) or "?"
            adapter_note = ("adapter: ok" if entry.get("adapter_ok")
                            else "adapter: нет")
            env_name = str(entry.get("key_env") or "?")
            lines.append(
                f"✔ {entry['provider']}/{entry['model']} — free, "
                f"ключ: есть ({env_name}), allow-list: {roles}, {adapter_note}")
    else:
        for reason in report.get("reasons", []):
            lines.append(f"✖ {reason}")
    return lines


def vision_status_lines(root: Path, *, hint: bool = True) -> list[str]:
    """C3: one/two dashboard lines for Telegram. Never prints secrets.

    Labels: Vision: READY / NOT CONFIGURED / VISION_UNAVAILABLE with a
    concrete reason (missing capability, free route, adapter or key env).
    """
    report = capability_readiness(root, "vision", roles=("planner",))
    verdict = str(report.get("verdict") or VERDICT_UNAVAILABLE)
    label = (
        "READY" if verdict == VERDICT_READY
        else "NOT_CONFIGURED" if verdict == "NOT_CONFIGURED"
        else "VISION_UNAVAILABLE"
    )
    if verdict == VERDICT_READY:
        ready = next((m for m in report.get("models", []) if m.get("ready")), None)
        if ready:
            return [
                f"Vision: READY — {ready['provider']}/{ready['model']} "
                "(free, allow-list planner, ключ задан)"
            ]
        return ["Vision: READY"]
    reason = str((report.get("reasons") or ["причина неизвестна"])[0])[:170]
    lines = [f"Vision: {label} — {reason}"]
    if hint:
        lines.append(
            "Настройка: capability vision + allow-list planner + ключ провайдера."
        )
    return lines
