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
        if definition.get("billing_type") != "free":
            return False
        # Enabled state is an availability switch, not a billing change: a
        # temporarily disabled provider/model stays owner-confirmed free so
        # the policy keeps loading and other approved routes keep working.
        # Dispatch-time checks (provider()/model()/complete()) still refuse to
        # call a disabled provider or model.
        return any(
            item.model_id == model
            for item in registry.models(provider, include_disabled=True)
        )
    except Exception:
        return False

# Known paid-only provider IDs. They must never be presented as free choices
# in any UI, even if a stale policy entry mentions them.
PAID_PROVIDERS = frozenset({"tookenclub"})


def _load_policy_source(source: Path, *, missing_ok: bool) -> dict[str, Any]:
    if source.is_symlink():
        raise RouterPolicyError("Файл AI Team policy не должен быть symlink.")
    if not source.exists():
        if missing_ok:
            return {"schema_version": 1, "router_free_routes": {}}
        raise RouterPolicyError(
            f"Файл AI Team policy не найден: {source}. "
            "Бесплатная policy обязана быть явно настроена; платный fallback не применяется."
        )
    try:
        size = source.stat().st_size
    except OSError:
        raise RouterPolicyError("Не удалось прочитать AI Team policy.") from None
    if size > 32 * 1024:
        raise RouterPolicyError("Файл AI Team policy слишком большой.")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RouterPolicyError("Не удалось прочитать AI Team policy.") from None
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RouterPolicyError("Неподдерживаемая схема AI Team policy.")
    forbidden = sorted(set(data) - {"schema_version", "router_free_routes"})
    if forbidden:
        hint = ""
        if "router_paid_routes" in forbidden:
            hint = (" (легаси-поле router_paid_routes; выполните "
                    "`python llm_router.py policy-repair`, чтобы убрать его)")
        raise RouterPolicyError(
            "В AI Team policy найдены неизвестные или запрещённые поля: "
            + ", ".join(forbidden) + hint
        )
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
            if not model or len(model) > 180 or not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9._:/-]{0,179}|@(?:cf|hf)/[A-Za-z0-9][A-Za-z0-9._:/-]{0,175})", model):
                raise RouterPolicyError("Недопустимый ID модели.")
            if provider in PAID_PROVIDERS:
                raise RouterPolicyError(
                    f"Провайдер {provider} платный и не может быть в бесплатной policy."
                )
            if not _is_confirmed_free(provider, model):
                raise RouterPolicyError(f"Маршрут {provider}/{model} не входит в подтверждённый бесплатный allow-list.")
            pair = (provider, model)
            if pair not in seen:
                accepted.append({"provider": provider, "model": model})
                seen.add(pair)
        cleaned[role] = accepted
    return {"schema_version": 1, "router_free_routes": cleaned}


def load_policy(path: Path | None = None) -> dict[str, Any]:
    """Load the free policy; a missing file is treated as an empty policy.

    Lenient missing-file behaviour is kept for configuration-health probes.
    ``_load_policy_strict`` is used where a missing/invalid policy must be a
    hard error (approved_routes_for_role).
    """
    return _load_policy_source(path or policy_path(), missing_ok=True)


def _load_policy_strict(path: Path | None = None) -> dict[str, Any]:
    """Load the free policy or raise RouterPolicyError if it is missing/invalid."""
    return _load_policy_source(path or policy_path(), missing_ok=False)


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
    """Combine the free policy allow-list with explicitly approved paid role routes.

    FREE_FIRST requires a missing or invalid free policy to be a hard error: it
    must never silently fall back to paid routes. A valid policy that simply
    has no free route for the role may still be completed with explicitly
    approved paid routes when at least one paid route resolves.
    """
    # Strict single read: a missing/invalid policy raises here; there is no
    # second path lookup that could fall back to an empty policy.
    policy = _load_policy_strict()
    routes = [dict(route) for route in policy["router_free_routes"].get(role, [])]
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


# ---------------------------------------------------------------------------
# Официальные писатели policy: не создают невалидную схему и не ослабляют
# fail-closed проверки загрузки.
# ---------------------------------------------------------------------------

def _atomic_write_policy(data: dict[str, Any], path: Path | None = None) -> None:
    import tempfile
    target = path or policy_path()
    if target.is_symlink():
        raise RouterPolicyError("Файл AI Team policy не должен быть symlink.")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".ai-team-policy.", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
        target.chmod(0o600)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _validated_pair(provider: Any, model: Any) -> tuple[str, str]:
    """Проверка одной пары по тем же правилам, что и load_policy()."""
    if not isinstance(provider, str) or not isinstance(model, str):
        raise RouterPolicyError("Некорректная пара provider/model.")
    provider, model = provider.strip(), model.strip()
    if not model or len(model) > 180 or not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9._:/-]{0,179}|@(?:cf|hf)/[A-Za-z0-9][A-Za-z0-9._:/-]{0,175})", model):
        raise RouterPolicyError("Недопустимый ID модели.")
    if provider in PAID_PROVIDERS:
        raise RouterPolicyError(
            f"Провайдер {provider} платный и не может быть в бесплатной policy."
        )
    if not _is_confirmed_free(provider, model):
        raise RouterPolicyError(
            f"Маршрут {provider}/{model} не входит в подтверждённый бесплатный allow-list."
        )
    return provider, model


def repair_policy_file(path: Path | None = None) -> dict[str, Any]:
    """Привести легаси-файл policy к схеме v1, НЕ ослабляя проверки.

    * неизвестные/запрещённые верхние поля удаляются (их ИМЕНА возвращаются
      в отчёте; значения не читаются наружу);
    * неподдерживаемая схема (schema_version != 1) не чинится — ошибка;
    * пары в router_free_routes, не проходящие подтверждённый бесплатный
      allow-list, отбрасываются с явным отчётом (иначе файл не загрузился бы);
    * load_policy() после ремонта проходит строго; защитные проверки
      загрузки не отключаются.

    Возвращает отчёт {"changed": bool, "removed_fields": [...],
    "rejected_routes": [...], "kept_routes": {...}}.
    """
    source = path or policy_path()
    report: dict[str, Any] = {
        "changed": False,
        "removed_fields": [],
        "rejected_routes": [],
        "kept_routes": {},
    }
    if source.is_symlink():
        raise RouterPolicyError("Файл AI Team policy не должен быть symlink.")
    if not source.exists():
        return report
    if source.stat().st_size > 32 * 1024:
        raise RouterPolicyError("Файл AI Team policy слишком большой.")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RouterPolicyError("Не удалось прочитать AI Team policy.") from None
    if not isinstance(data, dict):
        raise RouterPolicyError("Неподдерживаемая схема AI Team policy.")
    if data.get("schema_version") != 1:
        raise RouterPolicyError("Неподдерживаемая схема AI Team policy.")
    forbidden = sorted(set(data) - {"schema_version", "router_free_routes"})
    report["removed_fields"] = forbidden
    roles = data.get("router_free_routes", {})
    if not isinstance(roles, dict):
        raise RouterPolicyError("router_free_routes должен быть объектом.")
    cleaned: dict[str, list[dict[str, str]]] = {}
    for role, entries in roles.items():
        if not isinstance(entries, list):
            report["rejected_routes"].append(
                {"role": role, "reason": "список маршрутов не массив"}
            )
            continue
        if role not in FREE_ROLES:
            report["rejected_routes"].append(
                {"role": role, "reason": "неизвестная роль"}
            )
            continue
        accepted: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"provider", "model"}:
                report["rejected_routes"].append(
                    {"role": role, "reason": "некорректная запись маршрута"}
                )
                continue
            try:
                provider, model = _validated_pair(
                    entry.get("provider"), entry.get("model")
                )
            except RouterPolicyError as exc:
                report["rejected_routes"].append(
                    {"role": role,
                     "provider": str(entry.get("provider", ""))[:80],
                     "model": str(entry.get("model", ""))[:80],
                     "reason": str(exc)}
                )
                continue
            if (provider, model) not in seen:
                accepted.append({"provider": provider, "model": model})
                seen.add((provider, model))
        cleaned[role] = accepted
    new_data: dict[str, Any] = {"schema_version": 1, "router_free_routes": cleaned}
    report["changed"] = bool(forbidden) or data != new_data
    # Атомарная запись канонической схемы (даже если «изменений» нет —
    # это приводит формат файла к детерминированному виду).
    _atomic_write_policy(new_data, source)
    report["kept_routes"] = cleaned
    return report


def allow_route(role: str, provider: str, model: str,
                path: Path | None = None) -> dict[str, str]:
    """Явное подтверждение владельцем бесплатной пары в policy.

    Пара обязана пройти подтверждённый бесплатный allow-list; платные и
    неизвестные маршруты отклоняются. Запись атомарна, права 0600.
    """
    if role not in FREE_ROLES:
        raise RouterPolicyError(f"Неизвестная роль policy: {role}.")
    pair = _validated_pair(provider, model)
    policy = load_policy(path)
    entries = policy["router_free_routes"].setdefault(role, [])
    entry = {"provider": pair[0], "model": pair[1]}
    if entry not in entries:
        entries.append(entry)
        _atomic_write_policy(policy, path)
    return entry


def revoke_route(role: str, provider: str, model: str,
                 path: Path | None = None) -> bool:
    """Удалить пару из бесплатной policy. True, если пара была удалена."""
    if role not in FREE_ROLES:
        raise RouterPolicyError(f"Неизвестная роль policy: {role}.")
    policy = load_policy(path)
    entries = policy["router_free_routes"].get(role, [])
    target = {"provider": str(provider).strip(), "model": str(model).strip()}
    if target not in entries:
        return False
    entries.remove(target)
    _atomic_write_policy(policy, path)
    return True
