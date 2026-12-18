"""Fail-closed allow-lists for free and explicitly authorized paid Router routes.

This policy contains only provider/model identifiers, never API credentials.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any


class RouterPolicyError(RuntimeError):
    pass


# Tooken Club is the only explicitly paid provider in AI TEAM.  Its models
# belong to router_paid_routes and must never leak into the automatic free
# allow-list or into a free fallback chain.
PAID_PROVIDERS = frozenset({"tookenclub"})
FREE_AUTO_PROVIDERS = frozenset({"gemini", "openrouter"})


def policy_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / "ai-team-policy.json"


def load_policy(path: Path | None = None) -> dict[str, Any]:
    source = path or policy_path()
    if source.is_symlink():
        raise RouterPolicyError("Файл AI Team policy не должен быть symlink.")
    if not source.exists():
        return {
            "schema_version": 1,
            "router_free_routes": {},
            "router_paid_routes": {},
        }
    if source.stat().st_size > 32 * 1024:
        raise RouterPolicyError("Файл AI Team policy слишком большой.")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RouterPolicyError("Не удалось прочитать AI Team policy.") from None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RouterPolicyError("Неподдерживаемая схема AI Team policy.")

    roles = data.get("router_free_routes", {})
    if not isinstance(roles, dict):
        raise RouterPolicyError("router_free_routes должен быть объектом.")
    cleaned: dict[str, list[dict[str, str]]] = {}
    for role, entries in roles.items():
        if role not in {"general", "planner", "coder", "reviewer", "tester"}:
            continue
        if not isinstance(entries, list):
            raise RouterPolicyError(f"Список бесплатных маршрутов {role} должен быть массивом.")
        accepted: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            provider, model = entry.get("provider"), entry.get("model")
            if not isinstance(provider, str) or not isinstance(model, str):
                continue
            provider, model = provider.strip(), model.strip()
            if not provider or not model or len(provider) > 40 or len(model) > 180:
                continue
            if provider in PAID_PROVIDERS:
                raise RouterPolicyError(
                    "Платный провайдер tookenclub запрещён в router_free_routes. "
                    "Добавляй его только в router_paid_routes и запускай через явный paid-router."
                )
            if provider not in FREE_AUTO_PROVIDERS:
                raise RouterPolicyError(
                    f"Автоматические бесплатные маршруты разрешают только Gemini и OpenRouter; "
                    f"провайдер {provider!r} отклонён."
                )
            pair = (provider, model)
            if pair not in seen:
                accepted.append({"provider": provider, "model": model})
                seen.add(pair)
        cleaned[role] = accepted

    # Paid routes are intentionally separate and narrower: only Tooken Club,
    # only planning/review, and exactly one model per role (no paid fallback).
    paid_roles = data.get("router_paid_routes", {})
    if not isinstance(paid_roles, dict):
        raise RouterPolicyError("router_paid_routes должен быть объектом.")
    cleaned_paid: dict[str, list[dict[str, str]]] = {}
    for role, entries in paid_roles.items():
        if role not in {"planner", "reviewer"}:
            raise RouterPolicyError(
                f"Платные маршруты разрешены только для planner/reviewer; роль {role} отклонена."
            )
        if not isinstance(entries, list):
            raise RouterPolicyError(f"Список платных маршрутов {role} должен быть массивом.")
        accepted_paid: list[dict[str, str]] = []
        seen_paid: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise RouterPolicyError(f"Некорректная запись платного маршрута {role}.")
            provider, model = entry.get("provider"), entry.get("model")
            if not isinstance(provider, str) or not isinstance(model, str):
                raise RouterPolicyError(f"Некорректная пара provider/model для платной роли {role}.")
            provider, model = provider.strip(), model.strip()
            if provider != "tookenclub":
                raise RouterPolicyError(
                    "Платный Router сейчас разрешает только provider=tookenclub."
                )
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,179}", model):
                raise RouterPolicyError(f"Недопустимый ID платной модели для роли {role}.")
            pair = (provider, model)
            if pair not in seen_paid:
                accepted_paid.append({"provider": provider, "model": model})
                seen_paid.add(pair)
        if len(accepted_paid) > 1:
            raise RouterPolicyError(
                f"Для платной роли {role} разрешена только одна модель: "
                "автоматическое переключение платных моделей отключено."
            )
        cleaned_paid[role] = accepted_paid

    return {
        "schema_version": 1,
        "router_free_routes": cleaned,
        "router_paid_routes": cleaned_paid,
    }

def approved_routes(role: str, path: Path | None = None) -> list[dict[str, str]]:
    policy = load_policy(path)
    routes = policy["router_free_routes"].get(role, [])
    if not routes:
        raise RouterPolicyError(
            f"Для роли {role} нет явно подтверждённых бесплатных маршрутов. "
            f"Проверь тарифы у провайдера и добавь только бесплатные пары provider/model в {policy_path()}."
        )
    return routes



def approved_paid_route(role: str, path: Path | None = None) -> dict[str, str]:
    """Return one explicitly approved Tooken Club route; never falls back."""
    if role not in {"planner", "reviewer"}:
        raise RouterPolicyError("Платный Router разрешён только для ролей planner и reviewer.")
    policy = load_policy(path)
    routes = policy["router_paid_routes"].get(role, [])
    if len(routes) != 1:
        raise RouterPolicyError(
            f"Для платной роли {role} нет ровно одной явно разрешённой модели Tooken Club. "
            f"Проверь router_paid_routes в {policy_path()}."
        )
    return dict(routes[0])


def restrict_router_config(config: dict[str, Any], role: str,
                           allowlist: list[dict[str, str]]) -> dict[str, Any]:
    """Return a copy containing only exact provider/model pairs in allowlist."""
    allowed = {(item["provider"], item["model"]) for item in allowlist}
    if any(provider in PAID_PROVIDERS for provider, _model in allowed):
        raise RouterPolicyError(
            "Платный провайдер не может входить в бесплатный allowlist автоматического Router."
        )
    if any(provider not in FREE_AUTO_PROVIDERS for provider, _model in allowed):
        raise RouterPolicyError(
            "Бесплатный автоматический Router разрешает только Gemini и OpenRouter."
        )
    routes = config.get("roles", {}).get(role, [])
    filtered = [
        {"provider": route["provider"], "model": route["model"]}
        for route in routes
        if isinstance(route, dict)
        and (route.get("provider"), route.get("model")) in allowed
    ]
    if not filtered:
        raise RouterPolicyError(
            f"В текущем Router config нет маршрутов роли {role}, совпадающих с бесплатным allowlist. Запрос не отправлен."
        )
    result = dict(config)
    result["roles"] = dict(config.get("roles", {}))
    result["roles"][role] = filtered
    return result
