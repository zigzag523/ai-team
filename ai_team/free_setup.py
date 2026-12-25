"""One-step setup of confirmed free routes for every AI TEAM role.

The Router needs four things to agree before it sends anything: an API key,
the provider catalogue, the free policy and ``router.json``. This module fills
in only what is missing and never removes or reorders the owner's settings.
It makes no network requests and never enables a paid provider.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# Providers whose free plan answers HTTP 429 at its limit instead of charging.
# Checked 2026-12-25: https://console.groq.com/docs/rate-limits and
# https://console.groq.com/docs/billing-faqs. Billing starts only if the owner
# upgrades the account by hand.
FREE_PRESETS: dict[str, dict[str, Any]] = {
    "groq": {
        "label": "Groq (Free plan)",
        "base_url": "https://api.groq.com/openai/v1",
        "key": "GROQ_API_KEY",
        "models": (
            {"model_id": "openai/gpt-oss-120b", "context_window": 131072,
             "requests_per_minute": 10, "tokens_per_minute": 8000},
            {"model_id": "openai/gpt-oss-20b", "context_window": 131072,
             "requests_per_minute": 10, "tokens_per_minute": 8000},
        ),
        "capabilities": ("chat", "tools"),
    },
}

# OpenRouter's free router always costs zero, so it goes first.
BUILTIN_ROUTES: tuple[tuple[str, str, str], ...] = (
    ("openrouter", "openrouter/free", "OPENROUTER_API_KEY"),
    ("gemini", "gemini-3.5-flash-lite", "GEMINI_API_KEY"),
)

KEY_VARIABLES = {
    **{provider: key for provider, _model, key in BUILTIN_ROUTES},
    **{provider: preset["key"] for provider, preset in FREE_PRESETS.items()},
}


def _has_key(name: str) -> bool:
    return bool(os.environ.get(name, "").strip())


def _register_presets() -> list[str]:
    from ai_team.provider_platform import ProviderRegistry

    registry = ProviderRegistry()
    added = []
    for provider, preset in FREE_PRESETS.items():
        if not _has_key(preset["key"]) or provider in registry.provider_ids:
            continue
        registry.add_provider(
            provider, preset["label"], base_url=preset["base_url"],
            api_key_env=preset["key"], billing_type="free",
        )
        for model in preset["models"]:
            registry.add_model(provider, capabilities=preset["capabilities"], **model)
        added.append(provider)
    return added


def _candidate_routes() -> list[dict[str, str]]:
    """Free routes whose key is present, in the order they should be tried."""
    from ai_team.provider_platform import ProviderRegistry

    routes = [{"provider": provider, "model": model}
              for provider, model, key in BUILTIN_ROUTES if _has_key(key)]
    registry = ProviderRegistry()
    for definition in registry.providers():
        if (definition.get("enabled") is not True
                or definition.get("billing_type") != "free"
                or definition.get("connection_state") == "unavailable"
                or not _has_key(str(definition.get("api_key_env") or ""))):
            continue
        for model in registry.models(definition["id"]):
            if "chat" in model.capabilities:
                routes.append({"provider": definition["id"], "model": model.model_id})
    return routes


def setup_free_routes(config_file: Path | None = None,
                      add_provider: str | None = None) -> dict[str, Any]:
    """Give every role its missing free routes; keep all existing settings.

    Raises ``RouterPolicyError``/``RuntimeError`` when an existing settings file
    is unreadable: a damaged file is reported, never replaced.
    """
    from ai_team.config_health import load_local_env
    from ai_team.router_policy import allow_route, confirmed_free_route, load_policy
    from llm_router import ROLES, _locked_config_update, _record_route_audit, load_config

    load_local_env()
    load_policy()
    config = load_config(config_file)
    report: dict[str, Any] = {"registered": _register_presets(), "roles": {}}
    candidates = _candidate_routes()
    additions: dict[str, list[dict[str, str]]] = {}
    for role in ROLES:
        configured = [
            {"provider": route["provider"], "model": route["model"]}
            for route in config["roles"].get(role, [])
            if confirmed_free_route(route["provider"], route["model"])
        ]
        approved = [dict(route) for route in
                    load_policy()["router_free_routes"].get(role, [])]
        wanted = list(approved)
        # A role that already works keeps exactly its routes. Only a provider
        # the owner just added joins, at the end of the fallback order.
        usable = [route for route in approved if route in candidates]
        extra = candidates if not usable else [
            route for route in candidates
            if route["provider"] in {*report["registered"], add_provider}
        ]
        for route in (configured if not approved else []) + extra:
            if route not in wanted:
                wanted.append(route)
        for route in wanted:
            if route not in approved:
                allow_route(role, route["provider"], route["model"])
        additions[role] = [route for route in wanted if route not in configured]
        report["roles"][role] = {"total": len(wanted), "added": additions[role]}

    if any(additions.values()):
        def mutate(current: dict) -> dict:
            updated = dict(current)
            updated["roles"] = dict(current.get("roles", {}))
            for role, routes in additions.items():
                existing = [dict(route) for route in updated["roles"].get(role, [])]
                free = [route for route in existing
                        if confirmed_free_route(route["provider"], route["model"])]
                paid = [route for route in existing if route not in free]
                new = [dict(route) for route in routes if route not in existing]
                updated["roles"][role] = free + new + paid
            return updated

        def audit() -> None:
            for role, routes in additions.items():
                for route in routes:
                    _record_route_audit("setup-free", role, route["provider"], route["model"])

        _locked_config_update(config_file, mutate, audit)
    report["candidates"] = candidates
    return report


def run_setup(key_provider: str | None = None) -> int:
    """CLI entry: optionally save one key, then complete the free setup."""
    from ai_team.config_health import (
        env_file_path, load_local_env, only_cooling_down, preflight_report, save_env_value,
    )
    if key_provider is not None:
        import getpass
        name = KEY_VARIABLES[key_provider]
        try:
            typed = getpass.getpass(f"Значение {name} (ввод скрыт): ").strip()
            status = save_env_value(name, typed)
        except (EOFError, OSError):
            print("Ввод недоступен; ключ не сохранён.")
            return 1
        except ValueError as exc:
            print(f"Ключ не сохранён: {exc}")
            return 1
        if status == "exists":
            print(f"{name} уже сохранён и не изменён. Чтобы заменить ключ, отредактируй "
                  f"{env_file_path()}")
        else:
            print(f"Ключ {name} сохранён в {env_file_path()} (права 0600).")
        load_local_env(force=True)
    try:
        report = setup_free_routes(add_provider=key_provider)
    except RuntimeError as exc:
        print(f"Настройка остановлена, существующие файлы не изменены: {exc}")
        return 1
    for provider in report["registered"]:
        print(f"Добавлен провайдер: {provider}")
    for role, info in report["roles"].items():
        added = ", ".join(f"{r['provider']}/{r['model']}" for r in info["added"])
        print(f"[{role}] бесплатных маршрутов: {info['total']}"
              + (f"; добавлено: {added}" if added else "; без изменений"))
    health = preflight_report()
    waiting = [role for role, value in health["roles"].items()
               if not value["ready"] and not only_cooling_down(value)]
    if waiting:
        print("\nНе готовы роли: " + ", ".join(waiting))
        for role in waiting:
            print(f"  {role}: " + "; ".join(health["roles"][role]["problems"]))
        if not report["candidates"]:
            print("Не найден ни один ключ. Сохрани любой бесплатный ключ, например:\n"
                  "  python llm_router.py setup-free --key openrouter\n"
                  "Доступны: " + ", ".join(sorted(KEY_VARIABLES)))
        return 1
    print("\nВсе роли настроены. Проверка локальная: запросы к провайдерам не отправлялись.")
    if any(route["provider"] in {"gemini", *FREE_PRESETS} for route in report["candidates"]):
        print("Gemini и Groq бесплатны, пока в их аккаунте не включена оплата; "
              "OpenRouter openrouter/free бесплатен всегда.")
    return 0
