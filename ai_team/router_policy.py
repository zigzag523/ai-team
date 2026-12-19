"""Fail-closed exact allow-list for zero-cost Gemini and OpenRouter routes."""
from __future__ import annotations
import json
import os
import re
from pathlib import Path
from typing import Any

FREE_AUTO_PROVIDERS = frozenset({"gemini", "openrouter"})
FREE_GEMINI_MODELS = frozenset({"gemini-3.5-flash-lite"})
FREE_ROLES = frozenset({"general", "planner", "coder", "reviewer", "tester"})

class RouterPolicyError(RuntimeError):
    pass

def policy_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / "ai-team-policy.json"

def confirmed_free_route(provider: str, model: str) -> bool:
    """Public exact-pair check: is this legacy route owner-confirmed zero-cost?"""
    if not isinstance(provider, str) or not isinstance(model, str):
        return False
    return _is_confirmed_free(provider, model.strip())


def _is_confirmed_free(provider: str, model: str) -> bool:
    if provider == "gemini":
        return model in FREE_GEMINI_MODELS
    if provider == "openrouter":
        return model == "openrouter/free" or model.endswith(":free")
    # A user-registered provider is free only when its billing class and exact
    # model have been explicitly configured by the owner. Unknown/paid routes
    # never enter the automatic free policy.
    try:
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
        if provider not in registry.provider_ids:
            return False
        definition = registry.provider(provider)
        return (
            definition.get("enabled") is True
            and definition.get("billing_type") == "free"
            and any(item.model_id == model for item in registry.models(provider))
        )
    except Exception:
        return False

# Known paid-only provider IDs. They must never be presented as free choices
# in any UI, even if a stale policy entry mentions them.
PAID_PROVIDERS = frozenset({"tookenclub"})


def load_policy(path: Path | None = None) -> dict[str, Any]:
    source = path or policy_path()
    if source.is_symlink():
        raise RouterPolicyError("Файл AI Team policy не должен быть symlink.")
    if not source.exists():
        return {"schema_version": 1, "router_free_routes": {}}
    if source.stat().st_size > 32 * 1024:
        raise RouterPolicyError("Файл AI Team policy слишком большой.")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RouterPolicyError("Не удалось прочитать AI Team policy.") from None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RouterPolicyError("Неподдерживаемая схема AI Team policy.")
    if set(data) - {"schema_version", "router_free_routes"}:
        raise RouterPolicyError("В AI Team policy найдены неизвестные или запрещённые поля.")
    roles = data.get("router_free_routes", {})
    if not isinstance(roles, dict):
        raise RouterPolicyError("router_free_routes должен быть объектом.")
    cleaned: dict[str, list[dict[str, str]]] = {}
    for role, entries in roles.items():
        if role not in FREE_ROLES or not isinstance(entries, list):
            raise RouterPolicyError("Некорректная роль или список бесплатных маршрутов.")
        accepted: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"provider", "model"}:
                raise RouterPolicyError("Маршрут должен содержать только provider и model.")
            provider, model = entry.get("provider"), entry.get("model")
            if not isinstance(provider, str) or not isinstance(model, str):
                raise RouterPolicyError("Некорректная пара provider/model.")
            provider, model = provider.strip(), model.strip()
            if not model or len(model) > 180 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,179}", model):
                raise RouterPolicyError("Недопустимый ID модели.")
            if not _is_confirmed_free(provider, model):
                raise RouterPolicyError(f"Маршрут {provider}/{model} не входит в подтверждённый бесплатный allow-list.")
            pair = (provider, model)
            if pair not in seen:
                accepted.append({"provider": provider, "model": model})
                seen.add(pair)
        cleaned[role] = accepted
    return {"schema_version": 1, "router_free_routes": cleaned}

def approved_routes(role: str, path: Path | None = None) -> list[dict[str, str]]:
    policy = load_policy(path)
    routes = policy["router_free_routes"].get(role, [])
    if not routes:
        raise RouterPolicyError(f"Для роли {role} нет явно разрешённых бесплатных моделей. Настрой точные бесплатные пары в {policy_path()}.")
    return [dict(route) for route in routes]


def approved_paid_routes(role: str, config: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Paid models require provider-level and role-level owner approval."""
    if role not in {"general", "planner", "coder", "reviewer", "tester"}:
        raise RouterPolicyError("Unknown router role.")
    if config is None:
        from llm_router import load_config
        config = load_config()
    if role not in config.get("paid_roles", []):
        return []
    try:
        from ai_team.provider_platform import ProviderPlatformError, ProviderRegistry
        registry = ProviderRegistry()
        approved: list[dict[str, str]] = []
        for route in config.get("roles", {}).get(role, []):
            if not isinstance(route, dict):
                continue
            provider_id, model_id = route.get("provider"), route.get("model")
            if not isinstance(provider_id, str) or not isinstance(model_id, str):
                continue
            try:
                provider = registry.provider(provider_id)
                if (
                    provider.get("enabled") is True
                    and provider.get("billing_type") == "paid"
                    and provider.get("allow_paid") is True
                ):
                    registry.model(provider_id, model_id)
                    approved.append({"provider": provider_id, "model": model_id})
            except ProviderPlatformError:
                continue
        return approved
    except Exception:
        return []


def approved_routes_for_role(
    role: str, config: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Combine the free policy allow-list with explicitly approved paid role routes."""
    routes: list[dict[str, str]] = []
    try:
        routes.extend(approved_routes(role))
    except RouterPolicyError:
        pass
    routes.extend(approved_paid_routes(role, config))
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for route in routes:
        pair = (route["provider"], route["model"])
        if pair not in seen:
            result.append(dict(route))
            seen.add(pair)
    if not result:
        raise RouterPolicyError(
            f"Для роли {role} нет разрешённых маршрутов: настрой бесплатную policy "
            "или отдельно разреши платный доступ этой роли."
        )
    return result


def restrict_router_config(
    config: dict[str, Any], role: str, allowlist: list[dict[str, str]], *,
    allow_paid: bool = False,
) -> dict[str, Any]:
    allowed = {(item["provider"], item["model"]) for item in allowlist}
    if not allowed:
        raise RouterPolicyError("Для роли не настроены разрешённые модели.")
    paid_allowed = {
        (item["provider"], item["model"])
        for item in approved_paid_routes(role, config)
    } if allow_paid else set()
    invalid = [
        f"{provider}/{model}"
        for provider, model in allowed
        if not _is_confirmed_free(provider, model)
        and (provider, model) not in paid_allowed
    ]
    if invalid:
        raise RouterPolicyError(
            "Маршруты не подтверждены бесплатной policy или явным разрешением платной роли: "
            + ", ".join(invalid)
        )
    routes = config.get("roles", {}).get(role, [])
    filtered = [
        {"provider": route["provider"], "model": route["model"]}
        for route in routes
        if isinstance(route, dict) and (route.get("provider"), route.get("model")) in allowed
    ]
    if not filtered:
        raise RouterPolicyError(f"В router.json нет маршрутов роли {role}, совпадающих с разрешённой policy. Запрос не отправлен.")
    result = dict(config)
    result["roles"] = dict(config.get("roles", {}))
    result["roles"][role] = filtered
    return result
