#!/usr/bin/env python3
"""Small multi-provider text router for AI Team integrations; stdlib only.

This router is for application/API calls. It is not a replacement for Codex's
Responses API client and does not provide tool-calling or streaming.
"""
from __future__ import annotations

import argparse
import fcntl
import http.client
import inspect
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from ai_team.router_selection import classify_task_complexity, rank_free_routes
from ai_team.router_policy import confirmed_free_route
from ai_team.router_errors import (
    PlannerTokenLimit, RouterAuthError, RouterBillingError, RouterConfigError,
    RouterQuotaError, RouterRateLimitError, RouterTransientError,
    classify_router_error, is_uncertain_router_error,
)
from ai_team.router_limits import cap_output_tokens, cap_timeout_seconds
from ai_team.router_routes import free_route_decision
from ai_team.secret_scan import contains_secret_in_payload, contains_secret_like_text
from ai_team.provider_platform import (
    AdapterError, ProviderPlatformError, ProviderRegistry, ProviderRequest,
    SecretResolver, configured_provider_ids, configured_key_names,
    extract_http_diagnostics, network_error_classification,
)
from ai_team.router_diagnostics import (
    format_error as format_router_error,
    local_tpm_label,
    read_errors as read_router_errors,
    record_router_error,
)

# API credentials are deliberately environment-only in the standalone release.
# No helper module is imported from the target project or another application.
KEY_NAMES = ("OPENROUTER_API_KEY", "GEMINI_API_KEY")
PROVIDERS = {
    "openrouter": {"key": "OPENROUTER_API_KEY", "kind": "openai", "base": "https://openrouter.ai/api/v1", "label": "OpenRouter"},
    "gemini": {"key": "GEMINI_API_KEY", "kind": "gemini", "base": "https://generativelanguage.googleapis.com/v1beta", "label": "Gemini"},
}
ROLES = ("general", "planner", "coder", "reviewer", "tester")
TRANSIENT_HTTP = {408, 409, 425, 429, 500, 502, 503, 504}
MAX_ROUTE_AUDIT_EVENTS = 200
def config_path() -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return root / "ai-team" / "router.json"


def usage_path() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    return root / "ai-team" / "router-usage.json"


def route_audit_path() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    return root / "ai-team" / "router-audit.json"


def default_config() -> dict:
    return {
        "schema_version": 1,
        "roles": {role: [] for role in ROLES},
        "paid_roles": [],
        "limits": {
            "max_output_tokens": 1200,
            "timeout_seconds": 60,
            "retry_attempts": 1,
            "max_fallbacks": 2,
            "daily_request_limit": 0,
            "daily_token_limit": 0,
            "daily_budget_usd": 0.0,
        },
    }


def _atomic_json(path: Path, obj: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
        path.chmod(mode)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def load_config(path: Path | None = None) -> dict:
    path = path or config_path()
    if path.is_symlink():
        raise RuntimeError("Файл маршрутизации не должен быть символьной ссылкой")
    if not path.exists():
        return default_config()
    if path.stat().st_size > 512 * 1024:
        raise RuntimeError("Файл маршрутизации слишком большой")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Не удалось прочитать настройки маршрутизации: {exc.__class__.__name__}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RuntimeError("Неподдерживаемая версия настроек маршрутизации")
    cfg = default_config()
    raw_roles = data.get("roles", {})
    raw_limits = data.get("limits", {})
    if not isinstance(raw_roles, dict) or not isinstance(raw_limits, dict):
        raise RuntimeError("Неверная структура настроек маршрутизации")
    known_providers = set(PROVIDERS) | configured_provider_ids()
    raw_paid_roles = data.get("paid_roles", [])
    if not isinstance(raw_paid_roles, list) or any(
        not isinstance(role, str) or role not in ROLES for role in raw_paid_roles
    ):
        raise RuntimeError("paid_roles должен содержать только известные роли.")
    cfg["paid_roles"] = sorted(set(raw_paid_roles))
    for role in ROLES:
        routes = raw_roles.get(role, [])
        if not isinstance(routes, list):
            raise RuntimeError(f"Список маршрутов роли {role} должен быть массивом")
        clean = []
        seen = set()
        for item in routes:
            if not isinstance(item, dict):
                continue
            provider, model = item.get("provider"), item.get("model")
            if provider not in known_providers or not isinstance(model, str) or not model.strip() or len(model) > 180:
                continue
            ident = (provider, model.strip())
            if ident not in seen:
                clean.append({"provider": provider, "model": model.strip()})
                seen.add(ident)
        cfg["roles"][role] = clean
    for key, default in cfg["limits"].items():
        value = raw_limits.get(key, default)
        if key == "daily_budget_usd":
            if (
                isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or value < 0 or value > 1_000_000
            ):
                raise RuntimeError("daily_budget_usd должен быть числом от 0 до 1000000")
            cfg["limits"][key] = float(value)
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RuntimeError(f"Лимит {key} должен быть целым числом >= 0")
        cfg["limits"][key] = value
    if cfg["limits"]["max_output_tokens"] < 1:
        raise RuntimeError("max_output_tokens должен быть не меньше 1")
    if cfg["limits"]["timeout_seconds"] < 1:
        raise RuntimeError("timeout_seconds должен быть не меньше 1")
    return cfg


def save_config(cfg: dict, path: Path | None = None) -> Path:
    path = path or config_path()
    # Validate through the same parser before writing.
    normalized = {
        "schema_version": 1,
        "roles": cfg.get("roles", {}),
        "limits": cfg.get("limits", {}),
        # paid_roles is owner configuration; persisting it must never silently
        # drop role-level paid approvals.
        "paid_roles": cfg.get("paid_roles", []),
    }
    tmp = path.with_name(path.name + ".validate-tmp")
    try:
        _atomic_json(tmp, normalized)
        load_config(tmp)
        os.replace(tmp, path)
        path.chmod(0o600)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    return path


def _restore_config_bytes(path: Path, original: bytes | None) -> None:
    if original is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(original)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _locked_config_update(path: Path | None, mutate: Callable[[dict], dict],
                          audit: Callable[[], None] | None = None) -> dict:
    """Validate, write and—if any post-write step fails—restore Router config."""
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    if target.is_symlink() or lock_path.is_symlink():
        raise RouterConfigError("Файл Router config и его блокировка не должны быть symlink.")
    with lock_path.open("a+", encoding="utf-8") as stream:
        os.chmod(lock_path, 0o600)
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            original = target.read_bytes() if target.exists() else None
            config = load_config(target)
            candidate = mutate(config)
            if not isinstance(candidate, dict):
                raise RouterConfigError("Мутация Router config вернула некорректное значение.")
            normalized = {
                "schema_version": 1,
                "roles": candidate.get("roles", {}),
                "limits": candidate.get("limits", {}),
                "paid_roles": candidate.get("paid_roles", []),
            }
            validation = target.with_name(target.name + ".validate-tmp")
            try:
                _atomic_json(validation, normalized)
                load_config(validation)
            finally:
                try:
                    validation.unlink()
                except FileNotFoundError:
                    pass
            _atomic_json(target, normalized)
            try:
                if audit is not None:
                    audit()
            except Exception:
                _restore_config_bytes(target, original)
                raise RouterConfigError("Изменение Router config откачено после ошибки аудита.") from None
            return normalized
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def available_keys() -> dict[str, str]:
    """Read only explicitly exported provider keys; never persist or print values.

    Сначала поднимается единый локальный loader ключей (ai_team.config_health):
    сохранённые ранее ключи из .env подхватываются всеми компонентами
    (CLI, Supervisor, Dispatcher, Telegram) одинаково.
    """
    try:
        from ai_team.config_health import load_local_env
        load_local_env()
    except Exception:  # noqa: BLE001 — loader не должен ломать чтение окружения
        pass
    names = set(KEY_NAMES) | configured_key_names()
    return {
        name: value.strip()
        for name in names
        if isinstance((value := os.environ.get(name)), str) and value.strip()
    }


MAX_USD_VALUE = 1_000_000.0


def _validate_usd(value: Any, field_name: str, *, maximum: float = MAX_USD_VALUE) -> float:
    """Validate a financial input without accepting bool, NaN or infinities."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} должен быть конечным числом от 0 до {maximum:g} USD.")
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{field_name} должен быть конечным числом от 0 до {maximum:g} USD.") from None
    if not math.isfinite(numeric) or numeric < 0 or numeric > maximum:
        raise ValueError(f"{field_name} должен быть конечным числом от 0 до {maximum:g} USD.")
    return numeric


def _validate_stored_financial_state(data: dict) -> None:
    """Reject corrupt/non-finite money already persisted in the usage ledger."""
    for day in data.values():
        if not isinstance(day, dict):
            raise RuntimeError("Неверная запись дневного ledger Router.")
        for name in ("used_cost_usd", "reserved_cost_usd"):
            if name in day:
                value = day[name]
                try:
                    numeric = (
                        float(value)
                        if not isinstance(value, bool) and isinstance(value, (int, float))
                        else float("nan")
                    )
                except (OverflowError, ValueError):
                    numeric = float("nan")
                if not math.isfinite(numeric) or numeric < 0:
                    raise RuntimeError(f"Повреждено финансовое поле ledger Router: {name}.")
        events = day.get("events", [])
        if not isinstance(events, list):
            raise RuntimeError("Повреждён список событий ledger Router.")
        for event in events:
            if not isinstance(event, dict):
                raise RuntimeError("Повреждена запись события ledger Router.")
            for name in ("reserved_cost_usd", "cost_usd"):
                if name not in event:
                    continue
                value = event[name]
                try:
                    numeric = (
                        float(value)
                        if not isinstance(value, bool) and isinstance(value, (int, float))
                        else float("nan")
                    )
                except (OverflowError, ValueError):
                    numeric = float("nan")
                if not math.isfinite(numeric) or numeric < 0 or numeric > MAX_USD_VALUE:
                    raise RuntimeError(f"Повреждено финансовое поле события ledger Router: {name}.")


def today_key() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class CostBudgetExceeded(RuntimeError):
    """A paid route estimate exceeds the configured daily USD budget."""


class DailyBudgetExceeded(RuntimeError):
    """A local daily request/token limit is exhausted (free-router budget)."""


class ProviderRateLimitExceeded(RuntimeError):
    """A local provider/model RPM or TPM limit has been reached."""


class TokensPerMinuteExceeded(ProviderRateLimitExceeded):
    """The rolling local token window, independent of the request count."""


class BudgetLedger:
    """Atomic per-UTC-day request/token reservations; prompts are never logged."""
    def __init__(self, path: Path | None = None):
        self.path = path or usage_path()
        self.lock_path = self.path.with_suffix(".lock")

    def _locked(self):
        return _LedgerLock(self.path, self.lock_path)

    def reserve(self, estimate_tokens: int, limits: dict,
                provider: str | None = None, model: str | None = None, *,
                role: str | None = None, project_id: str | None = None,
                task_id: str | None = None, cost_estimate_usd: float | None = None,
                daily_budget_usd: float = 0.0, catalog_provider: bool = False,
                requests_per_minute: int | None = None,
                tokens_per_minute: int | None = None) -> str:
        reservation = f"{os.getpid()}-{time.time_ns()}"
        if daily_budget_usd is None:
            raise ValueError("daily_budget_usd должен быть конечным числом от 0 до 1000000 USD.")
        daily_budget_usd = _validate_usd(daily_budget_usd, "daily_budget_usd")
        if cost_estimate_usd is not None:
            cost_estimate_usd = _validate_usd(cost_estimate_usd, "cost_estimate_usd")
        now = datetime.now(timezone.utc)
        current_day = now.date().isoformat()
        with self._locked() as data:
            day = data.setdefault(current_day, {"requests": 0, "used_tokens": 0, "reserved_tokens": 0, "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": []})
            day.setdefault("used_cost_usd", 0.0)
            day.setdefault("reserved_cost_usd", 0.0)
            req_limit, token_limit = limits["daily_request_limit"], limits["daily_token_limit"]
            if req_limit and day["requests"] >= req_limit:
                raise DailyBudgetExceeded(f"Достигнут дневной лимит запросов: {req_limit}")
            if token_limit and day["used_tokens"] + day["reserved_tokens"] + estimate_tokens > token_limit:
                raise DailyBudgetExceeded(f"Запрос превысит дневной лимит токенов: {token_limit}")
            if daily_budget_usd and cost_estimate_usd is not None:
                if day["used_cost_usd"] + day["reserved_cost_usd"] + cost_estimate_usd > daily_budget_usd:
                    raise CostBudgetExceeded(f"Запрос превысит дневной бюджет Router: ${daily_budget_usd:.4f}")
            if requests_per_minute or tokens_per_minute:
                recent: list[dict[str, Any]] = []
                # The rolling 60-second window spans UTC date boundaries:
                # yesterday's last requests still count after midnight.
                for previous_day in data.values():
                    if not isinstance(previous_day, dict):
                        continue
                    for previous in previous_day.get("events", []):
                        if (
                            not isinstance(previous, dict)
                            or previous.get("provider") != provider
                            or previous.get("model") != model
                            or previous.get("status") == "released"
                        ):
                            continue
                        try:
                            stamp = datetime.fromisoformat(str(previous.get("at", "")).replace("Z", "+00:00"))
                            if stamp.tzinfo is None:
                                continue
                            age = (now - stamp).total_seconds()
                            if age < 0 or age > 60:
                                continue
                            recent.append(previous)
                        except (TypeError, ValueError, OverflowError):
                            continue
                if requests_per_minute and len(recent) >= requests_per_minute:
                    raise ProviderRateLimitExceeded(
                        f"{provider}/{model} достиг локального лимита {requests_per_minute} запросов в минуту."
                    )
                recent_tokens = sum(
                    int(item["tokens"])
                    if type(item.get("tokens")) is int and item["tokens"] >= 0
                    else int(item.get("reserved_tokens", 0))
                    for item in recent
                )
                if tokens_per_minute and recent_tokens + estimate_tokens > tokens_per_minute:
                    raise TokensPerMinuteExceeded(
                        f"{provider}/{model} достиг локального лимита {tokens_per_minute} токенов в минуту."
                    )
            event = {
                "id": reservation, "status": "reserved",
                "reserved_tokens": estimate_tokens, "day": current_day,
                "at": now.isoformat(timespec="seconds"),
            }
            # Provider/model IDs are bounded operational metadata, never prompt content.
            if isinstance(provider, str) and re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", provider) and (provider in {"gemini", "openrouter"} or catalog_provider):
                event["provider"] = provider
            if isinstance(model, str) and 0 < len(model) <= 180:
                event["model"] = model
            for field_name, value in (("role", role), ("project_id", project_id), ("task_id", task_id)):
                if isinstance(value, str) and 0 < len(value) <= 160 and not contains_secret_like_text(value):
                    event[field_name] = value
            if cost_estimate_usd is not None and isinstance(cost_estimate_usd, (int, float)) and not isinstance(cost_estimate_usd, bool) and 0 <= cost_estimate_usd <= 1_000_000:
                event["reserved_cost_usd"] = float(cost_estimate_usd)
                day["reserved_cost_usd"] += float(cost_estimate_usd)
            day["requests"] += 1
            day["reserved_tokens"] += estimate_tokens
            day["events"].append(event)
            day["events"] = [e for e in day["events"] if e.get("status") == "reserved"] + [e for e in day["events"] if e.get("status") != "reserved"][-1000:]
        return reservation

    def settle(self, reservation: str, actual_tokens: int | None, status: str,
               finish_reason: str | None = None, *, actual_cost_usd: float | None = None,
               error_category: str | None = None, error_status: int | None = None) -> None:
        if actual_cost_usd is not None and (
            isinstance(actual_cost_usd, bool)
            or not isinstance(actual_cost_usd, (int, float))
            or not math.isfinite(float(actual_cost_usd))
        ):
            raise ValueError("actual_cost_usd must be a finite number.")
        with self._locked() as data:
            event = None
            day = None
            for day_name, candidate in data.items():
                events = candidate.get("events", []) if isinstance(candidate, dict) else []
                match = next((e for e in reversed(events) if e.get("id") == reservation), None)
                if match:
                    day, event = candidate, match
                    break
            # A reservation may be settled only once. Unknown usage keeps its
            # estimate charged conservatively instead of silently releasing it.
            if not event or day is None or event.get("status") != "reserved":
                return
            event["status"] = status
            event["tokens"] = None if actual_tokens is None else max(0, int(actual_tokens))
            if isinstance(error_category, str) and re.fullmatch(r"[a-z_]{1,40}", error_category):
                event["error_category"] = error_category
            if isinstance(error_status, int) and not isinstance(error_status, bool) and 100 <= error_status <= 599:
                event["error_status"] = error_status
            reason = _safe_finish_reason(finish_reason)
            if reason:
                event["finish_reason"] = reason
            if actual_tokens is None:
                event["reservation_retained"] = True
                if actual_cost_usd is None:
                    event["cost_reservation_retained"] = True
                return
            reserved = int(event.get("reserved_tokens", 0))
            day["reserved_tokens"] = max(0, day["reserved_tokens"] - reserved)
            day["used_tokens"] += max(0, int(actual_tokens))
            event["reservation_retained"] = False
            reserved_cost = float(event.get("reserved_cost_usd", 0.0))
            if actual_cost_usd is not None:
                day["reserved_cost_usd"] = max(0.0, float(day["reserved_cost_usd"]) - reserved_cost)
                day["used_cost_usd"] = float(day["used_cost_usd"]) + actual_cost_usd
                event["cost_usd"] = actual_cost_usd
                event["cost_reservation_retained"] = False
            elif reserved_cost:
                event["cost_reservation_retained"] = True

    def release(self, reservation: str, reason: str | None = None) -> None:
        """Return an unused reservation only with explicit not-sent proof.

        ``reason="not_sent"`` is the caller's proof that no provider request
        was transmitted. The default is intentionally not a silent release:
        any other/missing reason is rejected and the reservation stays charged.
        """
        if reason != "not_sent":
            raise ValueError("release is allowed only with proven reason='not_sent'.")
        with self._locked() as data:
            event = None
            day = None
            for day_name, candidate in data.items():
                events = candidate.get("events", []) if isinstance(candidate, dict) else []
                match = next((e for e in reversed(events) if e.get("id") == reservation), None)
                if match:
                    day, event = candidate, match
                    break
            if not event or day is None or event.get("status") != "reserved":
                return
            reserved = int(event.get("reserved_tokens", 0))
            event["status"] = "released"
            event["release_reason"] = str(reason or "not_sent")[:80]
            day["reserved_tokens"] = max(0, int(day.get("reserved_tokens", 0)) - reserved)
            reserved_cost = float(event.get("reserved_cost_usd", 0.0))
            day["reserved_cost_usd"] = max(0.0, day.get("reserved_cost_usd", 0.0) - reserved_cost)
            day["requests"] = max(0, int(day.get("requests", 0)) - 1)

    def summary(self) -> dict:
        with self._locked() as data:
            day = dict(data.get(today_key(), {}))
        if not day:
            return {
                "requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                "used_cost_usd": 0.0, "reserved_cost_usd": 0.0,
                "events": [], "by_route": {}, "by_role": {},
                "by_project": {}, "by_task": {}, "errors": [],
            }
        by_route: dict[str, dict[str, Any]] = {}
        grouped: dict[str, dict[str, dict[str, Any]]] = {
            "by_role": {}, "by_project": {}, "by_task": {},
        }
        for event in day.get("events", []):
            if not isinstance(event, dict):
                continue
            provider, model = event.get("provider"), event.get("model")
            if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", provider) or not isinstance(model, str):
                continue
            if event.get("status") in {"reserved", "released"}:
                continue
            key = f"{provider}/{model}"
            item = by_route.setdefault(key, {"requests": 0, "success": 0, "failed": 0, "tokens": 0, "cost_usd": 0.0, "unknown_usage": 0})
            item["requests"] += 1
            if event.get("status") == "success":
                item["success"] += 1
            else:
                item["failed"] += 1
            tokens = event.get("tokens")
            if type(tokens) is int and tokens >= 0:
                item["tokens"] += tokens
            elif event.get("reservation_retained"):
                item["unknown_usage"] += 1
            if isinstance(event.get("cost_usd"), (int, float)) and not isinstance(event.get("cost_usd"), bool):
                item["cost_usd"] += float(event["cost_usd"])
            for field_name, destination in (
                ("role", "by_role"), ("project_id", "by_project"), ("task_id", "by_task"),
            ):
                label = event.get(field_name)
                if (
                    not isinstance(label, str) or not 0 < len(label) <= 160
                    or event.get("status") in {"reserved", "released"}
                ):
                    continue
                group = grouped[destination].setdefault(label, {
                    "requests": 0, "success": 0, "failed": 0, "tokens": 0, "cost_usd": 0.0,
                })
                group["requests"] += 1
                if event.get("status") == "success":
                    group["success"] += 1
                else:
                    group["failed"] += 1
                if type(event.get("tokens")) is int and event["tokens"] >= 0:
                    group["tokens"] += event["tokens"]
                if isinstance(event.get("cost_usd"), (int, float)) and not isinstance(event.get("cost_usd"), bool):
                    group["cost_usd"] += float(event["cost_usd"])
        day["by_route"] = by_route
        day.update(grouped)
        day["errors"] = [
            {
                "at": event.get("at"),
                "provider": event.get("provider"),
                "model": event.get("model"),
                "role": event.get("role"),
                "project_id": event.get("project_id"),
                "task_id": event.get("task_id"),
                "category": event.get("error_category", "provider_error"),
                "status": event.get("error_status"),
            }
            for event in day.get("events", [])
            if isinstance(event, dict) and event.get("status") not in {"reserved", "released", "success"}
        ][-100:]
        return day


class _LedgerLock:
    def __init__(self, path: Path, lock_path: Path):
        self.path, self.lock_path, self.data, self.stream = path, lock_path, {}, None
    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.parent.chmod(0o700)
        if self.path.is_symlink() or self.lock_path.is_symlink():
            raise RuntimeError("Файл статистики не должен быть символьной ссылкой")
        self.stream = self.lock_path.open("a+", encoding="utf-8")
        os.chmod(self.lock_path, 0o600)
        fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX)
        try:
            if self.path.exists():
                if self.path.stat().st_size > 2 * 1024 * 1024:
                    raise RuntimeError("Файл статистики слишком большой")
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(self.data, dict):
                    raise RuntimeError("Неверный формат файла статистики")
        except (OSError, json.JSONDecodeError, RuntimeError) as exc:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f"Не удалось прочитать статистику ({exc.__class__.__name__})") from None
        return self.data
    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                _atomic_json(self.path, self.data)
        finally:
            if self.stream:
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
                self.stream.close()
        return False


def _safe_diag_value(value, limit: int = 80) -> str | None:
    """Bounded single-line upstream diagnostic; secret-shaped text dropped."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    if not text or any(ord(char) < 32 for char in text):
        return None
    if contains_secret_like_text(text):
        return None
    return text[:limit]


def _safe_provider_error_text(exc: BaseException, limit: int = 300) -> str:
    """Render an exception message for user-facing errors.

    A secret-shaped message is replaced wholesale; otherwise it is bounded.
    Raw provider/platform text never reaches the final exhausted-routes error.
    """
    try:
        text = str(exc)
    except Exception:
        return "Provider operation failed."
    if contains_secret_like_text(text):
        return "Provider operation failed with a redacted diagnostic."
    return text[:limit]


def _safe_rate_limit_map(value) -> dict:
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    for key, item in list(value.items())[:8]:
        if not isinstance(key, str):
            continue
        name = key.strip().lower()
        if (
            not name or len(name) > 60
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,59}", name)
            or name in {"authorization", "proxy-authorization", "cookie", "set-cookie",
                        "x-goog-api-key", "x-api-key", "api-key"}
        ):
            continue
        text = _safe_diag_value(item, 40)
        if text is not None:
            cleaned[name] = text
    return cleaned


class NoEligibleRouteError(RuntimeError):
    """Every configured route was locally ineligible; nothing was sent."""


class RouteRejectedError(RuntimeError):
    """Certain, non-retryable provider rejection on a single-route call.

    A RuntimeError subclass (backward compatible) carrying the safe route
    metadata (provider/status/category/finish_reason) so an orchestrator can
    advance to the next approved free route instead of aborting the request.
    """

    def __init__(self, message: str, *, provider: str | None = None,
                 status: int | None = None, category: str | None = None,
                 finish_reason: str | None = None) -> None:
        super().__init__(message)
        self.provider = provider if isinstance(provider, str) else None
        self.status = status if isinstance(status, int) and not isinstance(status, bool) else None
        self.category = category if isinstance(category, str) else None
        self.finish_reason = finish_reason if isinstance(finish_reason, str) else None
        self.uncertain_result = False


@dataclass
class ProviderError(Exception):
    provider: str
    message: str
    transient: bool = False
    status: int | None = None
    retry_after: float | None = None
    category: str = "provider_error"
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    finish_reason: str | None = None
    uncertain_result: bool = False
    # Bounded upstream diagnostics (provider_name/code, error_type,
    # generation/request id, rate-limit headers). Never response bodies
    # or credentials; populated only when the provider actually sent them.
    provider_name: str | None = None
    provider_code: str | int | float | None = None
    error_type: str | None = None
    generation_id: str | None = None
    rate_limits: dict = field(default_factory=dict)
    model: str | None = None
    not_sent: bool = False

    def __post_init__(self):
        self.uncertain_result = self.uncertain_result is True
        # Positive proof only: never infer "not sent" from
        # uncertain_result=False alone, and never combine it with a status
        # or an uncertain outcome.
        self.not_sent = self.not_sent is True and self.status is None and self.uncertain_result is not True
        self.provider_name = _safe_diag_value(self.provider_name, 80)
        self.provider_code = _safe_diag_value(self.provider_code, 40)
        self.error_type = _safe_diag_value(self.error_type, 80)
        self.generation_id = _safe_diag_value(self.generation_id, 80)
        self.rate_limits = _safe_rate_limit_map(self.rate_limits)
        self.model = _safe_diag_value(self.model, 120)

    @property
    def request_id(self) -> str | None:
        return self.generation_id

    def diagnostics_suffix(self) -> str:
        # Re-sanitize on render: attributes are plain fields and could have
        # been assigned after construction.
        parts: list[str] = []
        provider_name = _safe_diag_value(self.provider_name, 80)
        if provider_name:
            parts.append(f"provider_name={provider_name}")
        provider_code = _safe_diag_value(self.provider_code, 40)
        if provider_code is not None:
            parts.append(f"provider_code={provider_code}")
        error_type = _safe_diag_value(self.error_type, 80)
        if error_type:
            parts.append(f"error_type={error_type}")
        generation_id = _safe_diag_value(self.generation_id, 80)
        if generation_id:
            parts.append(f"generation_id={generation_id}")
        for name, value in sorted(_safe_rate_limit_map(self.rate_limits).items())[:4]:
            parts.append(f"{name}={value}")
        return (" (" + "; ".join(parts) + ")") if parts else ""

    def __str__(self):
        status = f" HTTP {self.status}" if self.status else ""
        reason = _safe_finish_reason(self.finish_reason)
        finish = f" (finish_reason={reason})" if reason else ""
        suffix = self.diagnostics_suffix()
        # Keep the whole rendered diagnostic bounded.
        rendered = f"{self.provider}{status} [{self.category}]: {self.message}{finish}{suffix}"
        return rendered[:600]


def _http_error_category(status: int, body: bytes | str = b"") -> tuple[str, str]:
    """Map provider HTTP errors to safe, fixed diagnostics; never return response text."""
    if isinstance(body, bytes):
        text = body[:16_384].decode("utf-8", errors="replace")
    else:
        text = str(body)[:16_384]
    hints: list[str] = []
    try:
        parsed = json.loads(text)
        def collect(value, depth=0):
            if depth > 4 or len(hints) >= 20:
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"message", "status", "reason", "code", "type"} and isinstance(item, str):
                        hints.append(item[:300])
                    elif isinstance(item, (dict, list)):
                        collect(item, depth + 1)
            elif isinstance(value, list):
                for item in value[:10]:
                    collect(item, depth + 1)
        collect(parsed)
    except (TypeError, ValueError):
        # Keep only a bounded internal hint for classification; never show it to the user.
        hints.append(text[:2_000])
    hint = " ".join(hints).lower()
    quota_words = ("quota", "billing", "insufficient_quota", "spend_limit", "resource exhausted", "credits")
    rate_words = ("rate limit", "rate_limit", "too many requests", "requests per minute", "rpm", "tpm")
    model_words = ("model not found", "unknown model", "model does not exist", "no such model", "unsupported model")
    key_words = ("invalid api key", "api key not valid", "unauthenticated", "invalid token", "incorrect api key")
    permission_words = ("permission denied", "access denied", "not authorized", "not have access")

    if status == 401 or any(word in hint for word in key_words):
        return "invalid_key", "ключ недействителен или не принят провайдером"
    if status == 402:
        return "billing_required", "провайдер требует оплату или доступный баланс"
    if status == 403:
        if any(word in hint for word in quota_words):
            return "quota_or_billing", "провайдер сообщил об ограничении квоты или оплаты"
        return "permission_denied", "доступ к API или выбранной модели запрещён"
    if status == 404:
        return "model_or_endpoint_not_found", "модель или API endpoint не найдены; проверь точный ID модели"
    if status == 400:
        if any(word in hint for word in model_words):
            return "model_not_supported", "модель не найдена или не поддерживает этот метод"
        if any(word in hint for word in permission_words):
            return "permission_denied", "доступ к API или выбранной модели запрещён"
        return "invalid_request", "провайдер отклонил формат запроса или параметры модели"
    if status == 413:
        return "request_too_large", "запрос или контекст превышает допустимый размер"
    if status == 429:
        if any(word in hint for word in quota_words):
            return "quota_exhausted", "провайдер сообщил об исчерпании квоты или баланса"
        if any(word in hint for word in rate_words):
            return "rate_limited", "провайдер временно ограничил частоту запросов"
        return "rate_limited_or_quota", "достигнут лимит запросов или квоты провайдера"
    if status in (408, 425):
        return "provider_busy", "провайдер временно не может обработать запрос"
    if status in (409,):
        return "provider_conflict", "провайдер сообщил о конфликте состояния запроса"
    if status >= 500:
        return "provider_unavailable", "временная ошибка на стороне провайдера"
    if any(word in hint for word in permission_words):
        # Например 451/400-класс и прочие статусы с телом «permission denied»:
        # категория permission_denied ведёт к RouterAuthError (пауза владельца),
        # а не к ложному ретраю/ cooldown.
        return "permission_denied", "доступ к API или выбранной модели запрещён"
    return "provider_error", "провайдер отклонил запрос; проверь ID модели и настройки доступа"


SENSITIVE_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "x-goog-api-key", "x-api-key", "api-key",
})


def _same_origin(left: str, right: str) -> bool:
    a, b = urllib.parse.urlsplit(left), urllib.parse.urlsplit(right)
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").lower() == (b.hostname or "").lower()
        and (a.port or (443 if a.scheme.lower() == "https" else 80))
        == (b.port or (443 if b.scheme.lower() == "https" else 80))
    )


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Drop Authorization/API-key headers when a redirect changes origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None or _same_origin(req.full_url, newurl):
            return redirected
        for store in (redirected.headers, redirected.unredirected_hdrs):
            for header in list(store):
                if header.lower() in SENSITIVE_HEADERS:
                    store.pop(header, None)
        return redirected


class _SafeOpener:
    """Callable with urlopen-compatible signature using the guarded opener."""

    def __init__(self, opener: urllib.request.OpenerDirector):
        self.opener = opener

    def __call__(self, request, timeout):
        return self.opener.open(request, timeout=timeout)


def _safe_opener() -> _SafeOpener:
    return _SafeOpener(urllib.request.build_opener(SafeRedirectHandler()))


@dataclass
class Result:
    text: str
    provider: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    attempts: int
    # Normalized tool calls requested by the model (empty in text mode).
    tool_calls: tuple = ()


def _content_to_text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _usage_count(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _reported_usage_total(input_tokens, output_tokens, total_tokens) -> int | None:
    total = _usage_count(total_tokens)
    if total is not None:
        return total
    prompt = _usage_count(input_tokens)
    completion = _usage_count(output_tokens)
    if prompt is not None and completion is not None:
        return prompt + completion
    return None


def _safe_finish_reason(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = re.sub(r"[^A-Za-z0-9_.:-]+", "_", value.strip())[:80]
    return value or None


_EMPTY_NO_CONTENT_CATEGORIES = frozenset(
    {"empty_response", "invalid_response", "missing_choices"}
)


class ModelRouter:
    def __init__(self, config: dict | None = None, keys: dict[str, str] | None = None,
                 opener: Callable | None = None, ledger: BudgetLedger | None = None,
                 provider_registry: ProviderRegistry | None = None,
                 secret_resolver: SecretResolver | None = None):
        self.config = config or load_config()
        self.keys = keys if keys is not None else available_keys()
        self.opener = opener if opener is not None else _safe_opener()
        self.ledger = ledger or BudgetLedger()
        self.provider_registry = provider_registry or ProviderRegistry(
            keys=self.keys, opener=self.opener, secret_resolver=secret_resolver,
        )

    def _current_config(self) -> dict:
        """Re-read the persisted Router config for final permission checks.

        Falls back to the in-memory config when no config file exists yet so
        embedded/test usage keeps working; an existing but corrupt file fails
        closed.
        """
        path = config_path()
        if path.is_symlink():
            raise RuntimeError("Файл маршрутизации не должен быть символьной ссылкой")
        if not path.exists():
            return self.config
        return load_config(path)

    def _post_json(self, url: str, headers: dict, payload: dict, timeout: int, provider: str) -> dict:
        if contains_secret_in_payload(payload):
            raise ProviderError(
                provider, "сериализуемый payload содержит текст, похожий на секрет; запрос не отправлен"
            )
        request = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        try:
            with self.opener(request, timeout=timeout) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise ProviderError(
                        provider, "ответ больше 8 МБ",
                        category="invalid_response", uncertain_result=True,
                    )
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ProviderError(
                    provider, "неожиданный формат JSON",
                    category="invalid_response", uncertain_result=True,
                )
            return data
        except urllib.error.HTTPError as exc:
            transient = exc.code in TRANSIENT_HTTP
            retry_after = None
            if transient:
                header = exc.headers.get("Retry-After") if exc.headers else None
                if header:
                    try:
                        retry_after = max(0.0, float(header.strip()))
                    except (TypeError, ValueError):
                        try:
                            retry_date = parsedate_to_datetime(header)
                            if retry_date.tzinfo is None:
                                retry_date = retry_date.replace(tzinfo=timezone.utc)
                            retry_after = max(0.0, (retry_date - datetime.now(timezone.utc)).total_seconds())
                        except (TypeError, ValueError, OverflowError):
                            retry_after = None
            try:
                error_body = exc.read(16_384)
            except Exception:
                error_body = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            category, message = _http_error_category(exc.code, error_body)
            # Preserve bounded upstream diagnostics actually sent by the
            # provider (name/code/type/generation id/rate-limit headers);
            # the response body/message text itself is never propagated.
            diagnostics = extract_http_diagnostics(
                getattr(exc, "headers", None), error_body
            )
            raise ProviderError(
                provider, message, transient, exc.code, retry_after, category,
                # This helper only sends POST completions. A transient
                # response other than definite 429 (408/409/425 and 5xx)
                # may already have been processed remotely, so it is
                # uncertain and terminal; definite 429 stays certain and
                # may fall back after cooldown.
                uncertain_result=(transient or exc.code >= 500) and exc.code != 429,
                provider_name=diagnostics["provider_name"],
                provider_code=diagnostics["provider_code"],
                error_type=diagnostics["error_type"],
                generation_id=diagnostics["generation_id"],
                rate_limits=diagnostics["rate_limits"],
            ) from None
        except urllib.error.URLError as exc:
            # Only DNS/refused (provably before connect) stay certain; every
            # other transport failure after the POST was handed to the
            # opener may already have reached the provider.
            category, uncertain = network_error_classification(exc, sent=True)
            transport_cause = getattr(exc, "reason", None) or exc
            error_type = type(transport_cause).__name__
            if category == "timeout_uncertain":
                message = "тайм-аут; результат запроса может быть неизвестен"
            elif uncertain:
                message = "сетевая ошибка; результат запроса может быть неизвестен"
            else:
                reason = getattr(exc, "reason", None)
                reason_name = reason.__class__.__name__ if reason is not None else "NetworkError"
                message = f"сетевая ошибка ({reason_name})"
            raise ProviderError(
                provider, message, True,
                category=category, uncertain_result=uncertain,
                error_type=error_type,
            ) from None
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            category, uncertain = network_error_classification(exc, sent=True)
            error_type = type(exc).__name__
            if category == "timeout_uncertain":
                message = "тайм-аут; результат запроса может быть неизвестен"
            elif uncertain:
                message = "сетевая ошибка; результат запроса может быть неизвестен"
            else:
                message = f"сетевая ошибка ({exc.__class__.__name__})"
            raise ProviderError(
                provider, message, True,
                category=category, uncertain_result=uncertain,
                error_type=error_type,
            ) from None
        except UnicodeDecodeError:
            raise ProviderError(
                provider, "провайдер вернул некорректную кодировку",
                category="encoding_error", uncertain_result=True,
                error_type="UnicodeDecodeError",
            ) from None
        except json.JSONDecodeError:
            raise ProviderError(
                provider, "провайдер вернул некорректный JSON",
                category="malformed_json", uncertain_result=True,
                error_type="JSONDecodeError",
            ) from None

    def _call_legacy(self, provider: str, model: str, prompt: str, system: str, max_output: int, timeout: int) -> tuple[str, int | None, int | None, int | None]:
        meta = PROVIDERS[provider]
        key = self.keys.get(meta["key"])
        if not key:
            raise ProviderError(
                provider, "API-ключ не настроен", category="provider_configuration",
                error_type="MissingCredentials",
            )
        if meta["kind"] == "gemini":
            contents = [{"role": "user", "parts": [{"text": prompt}]}]
            body = {"contents": contents, "generationConfig": {"maxOutputTokens": max_output}}
            if system:
                body["systemInstruction"] = {"parts": [{"text": system}]}
            if model.startswith("models/"):
                model = model[len("models/"):]
            url = f"{meta['base']}/models/{urllib.parse.quote(model, safe='')}:generateContent"
            data = self._post_json(url, {"Content-Type": "application/json", "Accept": "application/json", "x-goog-api-key": key}, body, timeout, meta["label"])
            candidates = data.get("candidates")
            if not isinstance(candidates, list):
                candidates = []

            usage = data.get("usageMetadata")
            if not isinstance(usage, dict):
                usage = {}
            inp = _usage_count(usage.get("promptTokenCount"))
            out = _usage_count(usage.get("candidatesTokenCount"))
            total = _usage_count(usage.get("totalTokenCount"))

            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                candidate_content = candidate.get("content") or {}
                if not isinstance(candidate_content, dict):
                    continue
                candidate_text = _content_to_text(candidate_content.get("parts", []))
                if candidate_text.strip():
                    return candidate_text, inp, out, total

            reasons = [
                reason
                for candidate in candidates
                if isinstance(candidate, dict)
                if (reason := _safe_finish_reason(candidate.get("finishReason")))
            ]
            feedback = data.get("promptFeedback") or {}
            block_reason = feedback.get("blockReason") if isinstance(feedback, dict) else None

            details = [f"candidates={len(candidates)}"]
            if reasons:
                details.append("finishReason=" + ",".join(reasons))
            if block_reason:
                details.append(f"blockReason={block_reason}")

            safety_blocked = bool(block_reason) or any(
                reason and ("SAFETY" in reason.upper() or "BLOCK" in reason.upper())
                for reason in reasons
            )
            raise ProviderError(
                meta["label"],
                "модель не вернула текст (" + "; ".join(details) + ")",
                category="content_safety_block" if safety_blocked else "empty_response",
                uncertain_result=True,
                input_tokens=inp,
                output_tokens=out,
                total_tokens=total,
                finish_reason=",".join(reasons)[:80] if reasons else None,
            )
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        body = {"model": model, "messages": messages, "max_tokens": max_output, "stream": False}
        url = f"{meta['base']}/chat/completions"
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
        if provider == "openrouter":
            headers["HTTP-Referer"] = "https://localhost/ai-team"
            headers["X-Title"] = "AI Team"
        data = self._post_json(url, headers, body, timeout, meta["label"])
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        inp = _usage_count(usage.get("prompt_tokens"))
        out = _usage_count(usage.get("completion_tokens"))
        total = _usage_count(usage.get("total_tokens"))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError(
                meta["label"], "ответ не содержит choices",
                category="missing_choices", uncertain_result=True,
                input_tokens=inp, output_tokens=out, total_tokens=total,
            )
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message")
        if not isinstance(message, dict):
            message = {}
        text = _content_to_text(message.get("content"))
        finish_reason = _safe_finish_reason(
            choice.get("finish_reason") or choice.get("native_finish_reason")
        )
        if not text.strip():
            raise ProviderError(
                meta["label"], "пустой ответ модели",
                category="empty_response", uncertain_result=True,
                input_tokens=inp, output_tokens=out, total_tokens=total,
                finish_reason=finish_reason,
            )
        return text, inp, out, total

    def _paid_authorize_paid(self, role: str | None, allow_paid: bool) -> Callable[[], bool]:
        """Build the final paid-authorization callback for one dynamic route.

        The persisted config is re-read and strictly validated at every
        invocation (Registry revalidation after secret resolution and again
        inside the adapter dispatch guard). A missing file, a corrupt file,
        or a structurally invalid config is a denial — permission is never
        inherited from the long-lived in-memory config. A per-call owner
        consent (`allow_paid=True` without a role-level approval) is honored
        by the caller only for that single request; the callback itself
        requires the role to be currently listed in paid_roles.
        """
        def authorize() -> bool:
            if type(allow_paid) is not bool or allow_paid is not True:
                return False
            if not isinstance(role, str) or role not in ROLES:
                return False
            try:
                # Re-read via _current_config(): a missing file falls back
                # to the in-memory config (embedded/test usage), an existing
                # corrupt file raises and denies. Any exception denies.
                current = self._current_config()
                if (
                    type(current) is not dict
                    or type(current.get("schema_version")) is not int
                    or current.get("schema_version") != 1
                    or type(current.get("roles")) is not dict
                    or type(current.get("limits")) is not dict
                ):
                    return False
                paid_roles = current.get("paid_roles")
                if type(paid_roles) is not list or any(
                    type(item) is not str or item not in ROLES
                    for item in paid_roles
                ):
                    return False
                return role in paid_roles
            except Exception:
                return False

        return authorize

    def _call(self, provider: str, model: str, prompt: str, system: str,
              max_output: int, timeout: int,
              required_capabilities: Iterable[str] = ("chat",),
              *, allow_paid: bool = False,
              authorize_paid: Callable[[], bool] | None = None,
              role: str | None = None,
              messages: Sequence[Mapping[str, Any]] | None = None,
              tools: Sequence[Mapping[str, Any]] | None = None,
              ) -> tuple[str, int | None, int | None, int | None, tuple]:
        try:
            dynamic_ids = self.provider_registry.provider_ids
        except ProviderPlatformError:
            dynamic_ids = set()
        if provider not in dynamic_ids:
            try:
                text, inp, out, total = self._call_legacy(
                    provider, model, prompt, system, max_output, timeout)
            except ProviderError as exc:
                # Attach the exact route model (only known here) so the
                # Router classification keeps provider/model diagnostics.
                if getattr(exc, "model", None) is None:
                    exc.model = _safe_diag_value(model, 120)
                raise
            # Legacy providers never receive tools (routing rejects them
            # earlier); no hidden text-model fallback exists.
            return text, inp, out, total, ()
        # Dynamic-provider dispatch (PR #26): re-validate the live provider
        # definition and, for paid routes, the persisted role authorization
        # at the final boundary. A Registry whose complete() does not expose
        # the explicit allow_paid/authorize_paid parameters (e.g. a
        # **kwargs-only wrapper) can never prove it enforces them, so paid
        # dispatch fails closed before any network call.
        billing = "unknown"
        effective_authorize: Callable[[], bool] | None = authorize_paid
        try:
            # Lightweight registry doubles may only expose provider_ids and
            # complete(); the full revalidation below applies whenever the
            # registry can answer provider/model questions. A real
            # ProviderRegistry always can.
            _provider_fn = getattr(self.provider_registry, "provider", None)
            definition = _provider_fn(provider) if callable(_provider_fn) else None
            if isinstance(definition, Mapping):
                if definition.get("enabled") is not True:
                    raise ProviderError(
                        provider, "provider is disabled", category="provider_configuration"
                    )
                billing = definition.get("billing_type", "unknown")
                if billing == "paid" and definition.get("allow_paid") is not True:
                    raise ProviderError(
                        provider,
                        "paid provider approval is not currently enabled",
                        category="permission_denied",
                    )
                if billing not in {"free", "paid"}:
                    raise ProviderError(
                        provider,
                        "billing type is unknown or unsupported",
                        category="provider_configuration",
                    )
                _model_fn = getattr(self.provider_registry, "model", None)
                if callable(_model_fn):
                    current_spec = _model_fn(provider, model)
                    if getattr(current_spec, "connection_state", "configured") == "unavailable":
                        raise ProviderError(
                            provider, "provider model connection is unavailable",
                            category="provider_configuration", model=model, not_sent=True,
                        )
            elif allow_paid is True:
                # No provider definition available to revalidate: a paid
                # dispatch cannot be proven authorized here.
                billing = "paid"

            def _accepts_keyword(name: str) -> bool:
                try:
                    parameter = inspect.signature(
                        self.provider_registry.complete
                    ).parameters.get(name)
                except (TypeError, ValueError):
                    return False
                return parameter is not None and parameter.kind in {
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                }

            accepts_allow_paid = _accepts_keyword("allow_paid")
            accepts_authorize_paid = _accepts_keyword("authorize_paid")
            if billing == "paid":
                if not (accepts_allow_paid and accepts_authorize_paid):
                    raise ProviderError(
                        provider,
                        "ProviderRegistry lacks final paid authorization callback support",
                        category="permission_denied",
                    )
                if effective_authorize is None:
                    if authorize_paid is None and role is not None:
                        effective_authorize = self._paid_authorize_paid(role, allow_paid)
                # A role-level paid route re-reads the persisted config at
                # dispatch time; a per-call consent callback supplied by
                # generate() is kept as-is.
        except ProviderError:
            raise
        except ProviderPlatformError as exc:
            raise ProviderError(
                provider, _safe_provider_error_text(exc), False, category="provider_configuration", not_sent=True,
            ) from None
        try:
            result = self.provider_registry.complete(
                provider, ProviderRequest(
                    model=model, prompt=prompt, system=system,
                    max_output_tokens=max_output, timeout_seconds=timeout,
                    required_capabilities=frozenset(required_capabilities),
                    messages=tuple(messages) if messages else (),
                    tools=tuple(tools) if tools else (),
                ),
                allow_paid=allow_paid,
                authorize_paid=effective_authorize,
            )
            return (result.text, result.input_tokens, result.output_tokens,
                    result.total_tokens, tuple(getattr(result, "tool_calls", ()) or ()))
        except AdapterError as exc:
            raise ProviderError(
                provider, str(exc), exc.transient, exc.status, exc.retry_after,
                exc.category, uncertain_result=exc.uncertain_result,
                not_sent=getattr(exc, "not_sent", False) is True,
                provider_name=getattr(exc, "provider_name", None),
                provider_code=getattr(exc, "provider_code", None),
                error_type=getattr(exc, "error_type", None),
                generation_id=(
                    getattr(exc, "generation_id", None) or getattr(exc, "request_id", None)
                ),
                rate_limits=getattr(exc, "rate_limits", None) or {},
                finish_reason=getattr(exc, "finish_reason", None),
                model=model,
            ) from None
        except ProviderPlatformError as exc:
            category = (
                "permission_denied" if billing == "paid"
                else "provider_configuration"
            )
            raise ProviderError(
                provider, _safe_provider_error_text(exc), False, category=category,
                not_sent=getattr(exc, "not_sent", False) is True,
            ) from None
        except TypeError:
            # A wrapper that advertises keyword support but drops the
            # authorization arguments into an old complete() fails closed.
            category = (
                "permission_denied" if billing == "paid"
                else "provider_configuration"
            )
            raise ProviderError(
                provider,
                "ProviderRegistry authorization interface failed closed",
                False, category=category,
            ) from None

    def generate(self, role: str, prompt: str, system: str = "", max_output_tokens: int | None = None,
                 *, required_capabilities: Iterable[str] = ("chat",), allow_paid: bool = False,
                 project_id: str | None = None, task_id: str | None = None,
                 messages: Sequence[Mapping[str, Any]] | None = None,
                 tools: Sequence[Mapping[str, Any]] | None = None,
                 timeout_seconds: int | None = None) -> Result:
        if role not in ROLES:
            raise ValueError(f"Неизвестная роль {role}; выбери: {', '.join(ROLES)}")
        if (not prompt or not str(prompt).strip()) and not messages:
            raise ValueError("prompt не должен быть пустым")
        if type(allow_paid) is not bool:
            raise ValueError("allow_paid must be boolean")
        has_image = False
        if messages is not None:
            if not isinstance(messages, (list, tuple)) or not messages:
                raise ValueError("messages must be a non-empty sequence of message dicts")
            for item in messages:
                if (not isinstance(item, dict) or not isinstance(item.get("role"), str)
                        or item["role"] not in {"system", "developer", "user", "assistant", "tool"}):
                    raise ValueError("Нарушена контрактная схема сообщений (роли system/developer/user/assistant/tool)")
                content = item.get("content")
                if isinstance(content, list):
                    if not content:
                        raise ValueError("Пустой список частей сообщения")
                    for part in content:
                        if not isinstance(part, dict) or part.get("type") not in {"text", "image_url"}:
                            raise ValueError(
                                "Нарушена контрактная схема сообщений (части text/image_url)")
                        if part["type"] == "text" and not isinstance(part.get("text"), str):
                            raise ValueError("Некорректная текстовая часть сообщения")
                        if part["type"] == "image_url":
                            image = part.get("image_url")
                            url = image.get("url") if isinstance(image, dict) else None
                            if (not isinstance(url, str)
                                    or not (url.startswith("data:image/")
                                            or url.startswith("https://"))):
                                raise ValueError(
                                    "Некорректная часть изображения (image_url data:/https:)")
                            has_image = True
                elif content is not None and not isinstance(content, str):
                    raise ValueError("Некорректное содержимое сообщения")
        if tools is not None:
            if not isinstance(tools, (list, tuple)) or not tools:
                raise ValueError("tools must be a non-empty sequence of tool schemas")
            for item in tools:
                if (not isinstance(item, dict) or item.get("type") != "function"
                        or not isinstance(item.get("function"), dict)
                        or not isinstance(item["function"].get("name"), str)
                        or not isinstance(item["function"].get("parameters"), dict)):
                    raise ValueError("Некорректная схема инструмента (ожидается JSON Schema function)")
        scan_text = prompt or ""
        if messages:
            parts = []
            for item in messages:
                content = item.get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    parts.extend(str(part.get("text", "")) for part in content
                                 if isinstance(part, dict))
            scan_text = "\n".join(parts)
        initial_config = self._current_config()
        role_level_paid = role in initial_config.get("paid_roles", [])
        # PR #26 semantics: a paid route needs BOTH the owner role approval
        # AND the explicit per-call consent. Either one alone never routes
        # to a paid provider.
        role_paid_allowed = allow_paid is True and role_level_paid
        if contains_secret_like_text(scan_text + "\n" + system):
            raise ValueError("В финальном prompt обнаружен текст, похожий на секрет; запрос не отправлен")
        try:
            required = frozenset(required_capabilities)
        except TypeError:
            raise ValueError("required_capabilities must be an iterable of capability names") from None
        if any(not isinstance(value, str) or value not in {
            "chat", "streaming", "structured_output", "tools", "vision",
            "json_mode", "reasoning", "fast",
        } for value in required):
            raise ValueError("Unknown required model capability")
        required = required | {"chat"}
        if tools:
            # Tool turns always require the tools capability; routes/models
            # without verified support are rejected above with explicit
            # reasons — there is no silent text-model fallback.
            required = required | {"tools"}
        if has_image:
            # Images always require the vision capability. Routes without a
            # verified vision-capable model are rejected above with explicit
            # reasons — never a silent text-only or paid fallback.
            required = required | {"vision"}
        configured_routes = self.config["roles"].get(role, [])
        limits = self.config["limits"]
        complexity = classify_task_complexity(role, scan_text or prompt, system)
        requested = max_output_tokens if max_output_tokens is not None else limits["max_output_tokens"]
        max_output = cap_output_tokens(role, requested, configured=limits.get("max_output_tokens"))
        # Keep the configured limit within the role-specific ceiling.
        timeout = cap_timeout_seconds(
            limits["timeout_seconds"] if timeout_seconds is None else timeout_seconds,
            configured=limits["timeout_seconds"], role=role,
        )
        retry_attempts = limits["retry_attempts"]
        max_fallbacks = limits["max_fallbacks"]
        prompt_estimate = max(1, (len(scan_text) + len(system) + 1) // 2)

        try:
            dynamic_ids = self.provider_registry.provider_ids
        except ProviderPlatformError:
            dynamic_ids = set()
        eligible_provider_ids = set(PROVIDERS)
        dynamic_specs: dict[tuple[str, str], Any] = {}
        filtered: list[dict[str, str]] = []
        rejection_reasons: list[str] = []
        for route in configured_routes:
            provider, model = route.get("provider"), route.get("model")
            if provider in PROVIDERS:
                if required - {"chat"}:
                    rejection_reasons.append(f"{provider}/{model}: capabilities are not verified in the legacy catalogue")
                    continue
                # Legacy provider/model pairs must be owner-confirmed free
                # routes. An unconfirmed pair never reaches the network.
                confirmed_model = model
                if isinstance(confirmed_model, str) and provider == "gemini" and confirmed_model.startswith("models/"):
                    confirmed_model = confirmed_model[len("models/"):]
                if not confirmed_free_route(provider, confirmed_model):
                    rejection_reasons.append(
                        f"{provider}/{model}: маршрут не подтверждён бесплатным allow-list владельца"
                    )
                    continue
                filtered.append({"provider": provider, "model": model})
                continue
            if provider not in dynamic_ids:
                continue
            try:
                definition = self.provider_registry.provider(provider)
                if definition.get("enabled") is not True:
                    rejection_reasons.append(f"{provider}: provider is disabled")
                    continue
                billing = definition.get("billing_type", "unknown")
                if billing == "unknown":
                    rejection_reasons.append(f"{provider}: billing type is unknown")
                    continue
                if billing == "paid" and not (role_paid_allowed and definition.get("allow_paid") is True):
                    rejection_reasons.append(f"{provider}: paid route requires provider approval and allow_paid=True")
                    continue
                spec = self.provider_registry.model(provider, model)
                if getattr(spec, "connection_state", "configured") == "unavailable":
                    rejection_reasons.append(
                        f"{provider}/{model}: provider model connection is unavailable"
                    )
                    continue
                missing = required - set(spec.capabilities)
                if missing:
                    rejection_reasons.append(
                        f"{provider}/{model}: missing capabilities {','.join(sorted(missing))}"
                    )
                    continue
                if not self.provider_registry.supports_request_capabilities(provider, required):
                    rejection_reasons.append(
                        f"{provider}/{model}: adapter protocol cannot execute all requested capabilities"
                    )
                    continue
                if spec.context_window is not None and prompt_estimate + max_output > spec.context_window:
                    rejection_reasons.append(f"{provider}/{model}: context window is too small")
                    continue
                budget_limit = float(limits.get("daily_budget_usd", 0.0))
                if billing == "paid" and budget_limit > 0:
                    estimate_cost = spec.cost_usd(prompt_estimate, max_output)
                    if estimate_cost is None:
                        rejection_reasons.append(
                            f"{provider}/{model}: cannot enforce daily cost budget without verified input/output prices"
                        )
                        continue
                dynamic_specs[(provider, model)] = spec
                eligible_provider_ids.add(provider)
                filtered.append({"provider": provider, "model": model})
            except ProviderPlatformError as exc:
                rejection_reasons.append(f"{provider}/{model}: {_safe_provider_error_text(exc)}")
        if not filtered:
            detail = "; ".join(rejection_reasons[-5:])
            raise NoEligibleRouteError(
                f"Для роли {role} нет совместимых доступных маршрутов. "
                + (detail if detail else "Настрой провайдеров, модели и fallback.")
            )
        # Preserve the legacy complexity ranking when no extension provider is
        # configured. With custom providers, explicit route order is authoritative.
        if not any(route["provider"] in dynamic_ids for route in filtered):
            routes = rank_free_routes(role, complexity, filtered, allowed_providers=eligible_provider_ids)
        else:
            routes = filtered
        if not routes:
            raise NoEligibleRouteError(
                f"Для роли {role} нет разрешённых маршрутов с нужными возможностями.")
        selected_routes = routes[:max_fallbacks + 1]
        # Cross-provider reliability: within the configured fallback budget,
        # keep a direct Gemini route reachable whenever one was eligible.
        # Complexity ranking can otherwise demote the (lightweight) Gemini
        # model below several OpenRouter routes, making the mandated
        # OpenRouter -> Gemini transition unreachable. This never increases
        # the number of attempted routes (max_fallbacks is unchanged).
        if (
            max_fallbacks >= 1
            and selected_routes
            and not any(route["provider"] == "gemini" for route in selected_routes)
        ):
            for candidate in routes:
                if candidate["provider"] == "gemini" and candidate not in selected_routes:
                    selected_routes[-1] = candidate
                    break
        failures: list[str] = []
        attempts = 0
        last_provider_error: ProviderError | None = None
        try:
            from ai_team.router_cooldowns import (
                route_retry_at, mark_route_failed, mark_route_success,
                mark_route_network_failed,
            )
        except Exception:
            route_retry_at = mark_route_failed = mark_route_success = None
            mark_route_network_failed = None
        local_tpm = None
        local_rate_limit: tuple[str, str, Exception] | None = None
        reserve_refusals: list[tuple[str, str, Exception]] = []
        denied = None
        for route_index, route in enumerate(selected_routes):
            if denied is not None:
                # Standalone calls do not necessarily have an owner policy.
                # Require exact free approval for every route after an access or billing denial.
                from ai_team.router_policy import load_policy
                try:
                    approved = load_policy()["router_free_routes"].get(role, [])
                    if route not in approved or not confirmed_free_route(route["provider"], route["model"]):
                        continue
                except (OSError, RuntimeError, ValueError, KeyError):
                    raise denied from None
            provider, model = route["provider"], route["model"]
            if callable(route_retry_at):
                try:
                    retry_at = route_retry_at(provider, model)
                except Exception:
                    retry_at = None
                if retry_at is not None:
                    retry_delay = max(0.0, retry_at - time.time())
                    failures.append(f"{provider}/{model}: active cooldown ({retry_delay:.0f}s)")
                    last_provider_error = ProviderError(
                        provider, "route is in cooldown", True, 429,
                        retry_delay, "rate_limit",
                    )
                    continue
            spec = dynamic_specs.get((provider, model))
            # Free dynamic routes still receive an explicit callable
            # authorize_paid (PR #26): paid-aware registries require the
            # callback to be present to prove the dispatch boundary; the
            # callback itself denies paid use for free traffic.
            authorize_paid = self._paid_authorize_paid(role, allow_paid) if provider in dynamic_ids else None
            if provider in dynamic_ids:
                try:
                    definition = self.provider_registry.provider(provider)
                    # Pre-dispatch key availability check (secret resolution).
                    self.provider_registry._api_key(definition)
                    # Re-read after credential resolution: a model that became
                    # unavailable while the key was being resolved must never
                    # be dispatched. No reservation exists yet, so this is a
                    # pure pre-send skip with no budget movement.
                    current_spec = self.provider_registry.model(provider, model)
                    if getattr(current_spec, "connection_state", "configured") == "unavailable":
                        raise ProviderPlatformError("Provider model connection is unavailable.")
                except ProviderPlatformError as exc:
                    # Configuration/key resolution failure is recorded without
                    # forwarding the exception text or any secret-shaped value.
                    error = ProviderError(
                        provider, "Provider credentials or configuration are unavailable.",
                        category="provider_configuration", model=model,
                        error_type="ProviderConfigurationError",
                    )
                    record_router_error(
                        error, provider=provider, model=model, role=role,
                        task_id=task_id, phase="credential_resolution",
                    )
                    failures.append(f"{provider}: {_safe_provider_error_text(exc)}")
                    continue
                billing = definition.get("billing_type", "unknown")
                if billing == "paid":
                    # Final owner permission re-read immediately before dispatch.
                    current = self._current_config()
                    if role_level_paid:
                        if role not in current.get("paid_roles", []):
                            raise ProviderError(
                                provider,
                                "Платное разрешение роли отозвано перед отправкой; запрос не выполнен.",
                                False, category="paid_permission_denied",
                            )
                        # Strict revalidation callback (PR #26): re-reads and
                        # strictly validates the persisted config after the
                        # Registry resolves credentials and inside the adapter
                        # dispatch guard immediately before the network send.
                        # A corrupt/missing config is a denial, never permission
                        # inherited from the in-memory config.
                        authorize_paid = self._paid_authorize_paid(role, True)
                    else:
                        # No role-level approval: paid routes were already
                        # filtered out above, so this branch is unreachable
                        # for a paid dispatch. Keep a strict revalidation
                        # callback anyway (never a constant True): it re-reads
                        # the persisted config and denies.
                        authorize_paid = self._paid_authorize_paid(role, allow_paid)
            else:
                key_name = PROVIDERS[provider]["key"]
                if not self.keys.get(key_name):
                    error = ProviderError(
                        provider, "API-ключ не настроен",
                        category="provider_configuration", model=model,
                        error_type="MissingCredentials",
                    )
                    record_router_error(
                        error, provider=provider, model=model, role=role,
                        task_id=task_id, phase="credential_resolution",
                    )
                    failures.append(f"{provider}: ключ не настроен")
                    continue
                billing = "free"
            route_output = min(max_output, spec.max_output_tokens) if spec and spec.max_output_tokens else max_output
            # A later tools turn includes earlier tool results. Never truncate
            # instructions or history. Reduce only the maximum response size.
            planner_tpm = (spec.tokens_per_minute if spec and role == "planner"
                           and not allow_paid and billing == "free" else None)
            if planner_tpm:
                route_output = min(route_output, max(512, planner_tpm - prompt_estimate))
            estimated_cost = (
                spec.cost_usd(prompt_estimate, route_output)
                if spec is not None and billing == "paid" else None
            )
            final_retries = retry_attempts + 1
            for retry_index in range(final_retries):
                try:
                    reservation = self.ledger.reserve(
                        prompt_estimate + route_output, limits, provider=provider, model=model,
                        role=role, project_id=project_id, task_id=task_id,
                        cost_estimate_usd=estimated_cost,
                        daily_budget_usd=float(limits.get("daily_budget_usd", 0.0)),
                        catalog_provider=provider in dynamic_ids,
                        requests_per_minute=spec.requests_per_minute if spec is not None else None,
                        tokens_per_minute=spec.tokens_per_minute if spec is not None else None,
                    )
                except (CostBudgetExceeded, ProviderRateLimitExceeded, DailyBudgetExceeded) as exc:
                    failures.append(f"{provider}/{model}: {exc}")
                    reserve_refusals.append((provider, model, exc))
                    if isinstance(exc, TokensPerMinuteExceeded) and planner_tpm:
                        refusal = PlannerTokenLimit(provider, model, prompt_estimate + route_output,
                                                    planner_tpm)
                        if local_tpm is None or not refusal.oversized:
                            local_tpm = refusal
                        record_router_error(refusal, provider=provider, model=model,
                                            role=role, task_id=task_id, phase="local_budget")
                    elif isinstance(exc, ProviderRateLimitExceeded):
                        # Local RPM/TPM refusal: nothing was sent, and the
                        # caller may still try the next approved free route.
                        # Track it so a single-route call can surface a typed,
                        # fallback-able 429 instead of a generic config error.
                        local_rate_limit = (provider, model, exc)
                    # Another explicitly approved fallback may fit the budget.
                    break
                attempts += 1
                try:
                    text, inp, out, total, tool_calls = self._call(
                        provider, model, prompt, system, route_output, timeout, required,
                        allow_paid=(billing == "paid"),
                        authorize_paid=authorize_paid,
                        messages=messages,
                        tools=tools,
                    )
                    if not text.strip() and not tool_calls:
                        raise ProviderError(
                            PROVIDERS.get(provider, {}).get("label", provider),
                            "пустой ответ модели",
                            category="invalid_response", uncertain_result=True,
                            input_tokens=inp, output_tokens=out, total_tokens=total,
                        )
                    actual = _reported_usage_total(inp, out, total)
                    if actual is None:
                        estimated_input = _usage_count(inp)
                        estimated_output = _usage_count(out)
                        actual = (
                            estimated_input if estimated_input is not None else prompt_estimate
                        ) + (
                            estimated_output if estimated_output is not None else max(1, len(text) // 4)
                        )
                    actual_cost = spec.cost_usd(inp, out) if spec is not None else None
                    self.ledger.settle(
                        reservation, actual, "success", actual_cost_usd=actual_cost
                    )
                    if callable(mark_route_success):
                        try:
                            mark_route_success(provider, model)
                        except Exception:
                            pass
                    return Result(text, provider, model, inp, out, total, attempts,
                                  tool_calls=tool_calls)
                except ProviderError as exc:
                    if getattr(exc, "model", None) is None:
                        exc.model = _safe_diag_value(model, 120)
                    try:
                        record_router_error(
                            exc, provider=provider, model=model, role=role,
                            task_id=task_id, phase="provider_completion",
                        )
                    except Exception:
                        # Diagnostics must never alter routing, budget settlement,
                        # paid authorization, or the uncertain-result barrier.
                        pass
                    actual = _reported_usage_total(
                        exc.input_tokens, exc.output_tokens, exc.total_tokens
                    )
                    if (
                        getattr(exc, "not_sent", False) is True
                        and exc.status is None
                        and exc.uncertain_result is not True
                        and not is_uncertain_router_error(exc)
                    ):
                        # Positive proof that nothing was transmitted: return
                        # the reservation exactly once. Any other failure
                        # (including uncertain_result=False alone) keeps or
                        # settles the reservation conservatively.
                        self.ledger.release(reservation, reason="not_sent")
                    else:
                        self.ledger.settle(
                            reservation, actual, "failed", finish_reason=exc.finish_reason,
                            error_category=exc.category, error_status=exc.status,
                        )
                    failures.append(f"{provider}: {_safe_provider_error_text(exc)}")
                    last_provider_error = exc
                    classified = classify_router_error(exc)
                    if (isinstance(classified, (RouterAuthError, RouterBillingError))
                            and classified.status in {401, 402, 403}
                            and not allow_paid and billing == "free"
                            and not is_uncertain_router_error(exc)
                            and route_index + 1 < len(selected_routes)):
                        denied = classified
                        break
                    if isinstance(classified, (RouterAuthError, RouterBillingError)):
                        # Credentials, permissions and billing state require owner
                        # intervention. Stop the complete request immediately: even
                        # a different provider could incur an unintended paid charge.
                        # HTTP-level auth/billing denials surface as the typed
                        # safety error; a dispatch-guard permission denial
                        # (category permission_denied / paid_permission_denied
                        # without an HTTP status) stays a ProviderError so the
                        # revocation context is preserved verbatim.
                        if (
                            exc.status is not None
                            or exc.category not in {"permission_denied", "paid_permission_denied"}
                        ):
                            raise classified from None
                        raise exc
                    is_uncertain = (
                        is_uncertain_router_error(exc)
                        or bool(getattr(classified, "uncertain_result", False) is True)
                    )
                    # An empty completion (no text, no tool calls) is not a
                    # transport-uncertain outcome: the request produced no
                    # content to lose, so retrying this route and then moving
                    # to the next approved free route is safe. Transport
                    # timeouts/5xx/unknown remain terminal and never fall
                    # through (see the guard below).
                    empty_no_content = (
                        exc.category in _EMPTY_NO_CONTENT_CATEGORIES
                        and exc.status is None
                        and getattr(exc, "uncertain_result", False) is True
                        and billing == "free"
                    )
                    if empty_no_content:
                        if retry_index < retry_attempts:
                            continue
                        break
                    terminal_transient_http = (
                        exc.status is not None
                        and exc.status != 429
                        and (exc.status in TRANSIENT_HTTP or exc.status >= 500)
                    )
                    if is_uncertain or terminal_transient_http:
                        # The request was sent (or may have been sent) but its
                        # outcome is unknown: timeout awaiting a response,
                        # reset/TLS/disconnect during the exchange, a
                        # transient HTTP response other than definite 429
                        # (408/409/425/5xx), or a malformed/empty completion.
                        # NEVER repeat it -- not on this route, not on another
                        # route, and not via a cross-provider fallback (e.g.
                        # OpenRouter -> direct Gemini). Definite HTTP 429 is
                        # the sole HTTP fallback exception and is classified
                        # certain upstream.
                        # Cool the route down and surface the uncertainty.
                        exc.uncertain_result = True
                        if exc.status is not None and callable(mark_route_failed):
                            try:
                                mark_route_failed(provider, model, exc.status, exc.retry_after)
                            except Exception:
                                pass
                        elif callable(mark_route_network_failed):
                            try:
                                mark_route_network_failed(provider, model)
                            except Exception:
                                pass
                        raise exc
                    if billing == "paid":
                        # A paid request is transmitted exactly once: never retry
                        # the same paid POST and never fall back to another
                        # provider. When the request reached the network, surface
                        # the outcome as possibly unknown to the owner.
                        if exc.status is None or exc.status in TRANSIENT_HTTP:
                            exc.uncertain_result = True
                        raise exc
                    if exc.category in {"network", "network_error"}:
                        # Connection-level failures never produced a response;
                        # cool the route down instead of hammering it.
                        if callable(mark_route_network_failed):
                            try:
                                mark_route_network_failed(provider, model)
                            except Exception:
                                pass
                        break
                    if exc.transient:
                        cooldown_status = exc.status in {408, 409, 425, 429, 500, 502, 503, 504}
                        if callable(mark_route_failed) and cooldown_status:
                            try:
                                mark_route_failed(provider, model, exc.status, exc.retry_after)
                            except Exception:
                                pass
                        # A route that just returned a transient HTTP status
                        # must not be retried within this same call (429 or
                        # any other such status) — even if recording its
                        # cooldown failed. Move to the next approved route.
                        # Same-route retries remain only for transient errors
                        # with no HTTP status, no cooldown and a known-safe
                        # outcome (uncertain timeouts are handled above).
                        if isinstance(classified, RouterRateLimitError) or cooldown_status:
                            break
                        if retry_index < retry_attempts:
                            delay = exc.retry_after if exc.retry_after is not None else min(2 ** retry_index, 4)
                            if exc.retry_after is not None and delay > 5.0:
                                break
                            time.sleep(min(max(delay, 0.0), 5.0))
                            continue
                    break
                except RuntimeError:
                    self.ledger.settle(reservation, None, "failed")
                    raise
                except Exception:
                    self.ledger.settle(reservation, None, "internal_error")
                    raise
            if route_index >= max_fallbacks:
                break
        if denied is not None and last_provider_error is not None and last_provider_error.status in {401, 402, 403}:
            raise denied
        if last_provider_error is not None:
            if (
                last_provider_error.category in _EMPTY_NO_CONTENT_CATEGORIES
                and last_provider_error.status is None
                and getattr(last_provider_error, "uncertain_result", False) is True
            ):
                # No content and no alternative route: keep the original,
                # specific error instead of a generic transient wrapper.
                raise last_provider_error from None
            classified = classify_router_error(last_provider_error)
            if isinstance(classified, (RouterRateLimitError, RouterTransientError)):
                raise classified from None
            if (
                not is_uncertain_router_error(last_provider_error)
                and getattr(last_provider_error, "status", None) is not None
            ):
                # Certain, non-retryable provider rejection (HTTP 400/404/413/
                # 422/...): keep the safe route metadata on a RuntimeError
                # subclass so the orchestrator can advance to the next approved
                # free route instead of treating it as an opaque internal error.
                raise RouteRejectedError(
                    "Все маршруты исчерпаны: " + "; ".join(failures[-6:]),
                    provider=getattr(last_provider_error, "provider", None),
                    status=getattr(last_provider_error, "status", None),
                    category=getattr(last_provider_error, "category", None),
                    finish_reason=getattr(last_provider_error, "finish_reason", None),
                ) from None
        detail = "; ".join(failures[-6:]) or "нет доступных настроенных провайдеров"
        if attempts == 0:
            if local_tpm is not None:
                raise local_tpm
            if reserve_refusals and len(reserve_refusals) == len(selected_routes):
                # Every selected route was refused by the budget ledger before
                # any send. Cool them (rate limit -> ~60s, daily budget -> next
                # UTC midnight) so the caller and the dispatcher wait for the
                # real window instead of hot-retrying, and raise a typed
                # quota/rate-limit error instead of RouterConfigError.
                rate_only = all(
                    isinstance(exc, (ProviderRateLimitExceeded, TokensPerMinuteExceeded))
                    for _, _, exc in reserve_refusals
                )
                now_utc = datetime.now(timezone.utc)
                midnight = datetime.combine(
                    now_utc.date() + timedelta(days=1),
                    datetime.min.time(), tzinfo=timezone.utc,
                )
                wait_seconds = max(1.0, (midnight - now_utc).total_seconds())
                for ref_provider, ref_model, ref_exc in reserve_refusals:
                    if callable(mark_route_failed):
                        try:
                            if isinstance(ref_exc, (ProviderRateLimitExceeded, TokensPerMinuteExceeded)):
                                mark_route_failed(ref_provider, ref_model, 429, 60)
                            else:
                                mark_route_failed(ref_provider, ref_model, 429, wait_seconds)
                        except Exception:
                            pass
                details = "; ".join(
                    f"{p}/{m}: {str(exc)[:200]}" for p, m, exc in reserve_refusals
                )
                if rate_only:
                    first_provider, first_model, _ = reserve_refusals[0]
                    raise RouterRateLimitError(
                        first_provider, model=first_model, retry_after=60,
                        detail="локальный лимит Router: " + details,
                    ) from None
                raise RouterQuotaError(
                    "Все маршруты исчерпаны до отправки (лимит Router): " + details,
                ) from None
            if local_rate_limit is not None:
                rprovider, rmodel, rexc = local_rate_limit
                # Single-route callers (the orchestrator dispatches one route
                # per call) cannot fall through inside ModelRouter: surface a
                # typed, fallback-able 429 with the local reason so the
                # orchestrator can try the next approved free route instead
                # of pausing the task.
                raise RouterRateLimitError(
                    rprovider, model=rmodel,
                    detail=f"локальный лимит: {str(rexc)[:200]}",
                ) from None
            # Nothing was sent to any provider (only local skips/configuration
            # failures): surface a typed configuration error so callers do not
            # mistake this certain pre-send failure for an uncertain result.
            raise RouterConfigError("Все маршруты исчерпаны до отправки: " + detail)
        raise RuntimeError("Все маршруты исчерпаны: " + detail)


def _record_route_audit(action: str, role: str, provider: str, model: str,
                        **details: int | str) -> None:
    """Append a local route-change event without secrets, prompts or keys."""
    path = route_audit_path()
    lock_path = path.with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink() or lock_path.is_symlink():
            return
        os.chmod(path.parent, 0o700)
        with lock_path.open("a+", encoding="utf-8") as stream:
            os.chmod(lock_path, 0o600)
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                data = {"schema_version": 1, "events": []}
                if path.exists():
                    if path.stat().st_size > 512 * 1024:
                        return
                    try:
                        loaded = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        return
                    if not isinstance(loaded, dict) or not isinstance(loaded.get("events"), list):
                        return
                    data = loaded
                event = {
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "action": action,
                    "role": role,
                    "provider": provider,
                    "model": model,
                }
                for key in ("index", "direction", "previous_index", "new_index"):
                    if key in details:
                        event[key] = details[key]
                data["schema_version"] = 1
                data["events"] = (data.get("events", []) + [event])[-MAX_ROUTE_AUDIT_EVENTS:]
                _atomic_json(path, data)
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    except (OSError, ValueError, json.JSONDecodeError):
        # Audit is local observability; a filesystem failure must not corrupt routing.
        return


def recent_route_audit(limit: int = 10) -> list[dict]:
    """Return up to `limit` newest local route-change events."""
    path = route_audit_path()
    if limit < 1 or path.is_symlink() or not path.is_file():
        return []
    try:
        if path.stat().st_size > 512 * 1024:
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        return []
    events = data.get("events")
    if not isinstance(events, list):
        return []
    valid = [event for event in events if isinstance(event, dict)
             and isinstance(event.get("action"), str)
             and isinstance(event.get("role"), str)
             and isinstance(event.get("provider"), str)
             and isinstance(event.get("model"), str)]
    return list(reversed(valid[-limit:]))


def _normalize_route(role: str, provider: str, model: str) -> dict[str, str]:
    if role not in ROLES:
        raise RuntimeError(f"Роль должна быть одной из: {', '.join(ROLES)}")
    model = model.strip()
    if provider == "gemini" and model.startswith("models/"):
        model = model[len("models/"):]
    if not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9._:/-]{0,179}|@(?:cf|hf)/[A-Za-z0-9][A-Za-z0-9._:/-]{0,175})", model):
        raise RuntimeError("Недопустимый ID модели")
    if provider not in PROVIDERS:
        try:
            ProviderRegistry().model(provider, model)
        except ProviderPlatformError:
            raise RuntimeError("Неизвестный provider или модель отсутствует в каталоге провайдеров.") from None
    return {"provider": provider, "model": model}

def add_route(role: str, provider: str, model: str, path: Path | None = None) -> None:
    route = _normalize_route(role, provider, model)
    audit: dict[str, int] = {}

    def mutate(cfg: dict) -> dict:
        candidate = dict(cfg)
        candidate["roles"] = dict(cfg.get("roles", {}))
        routes = list(candidate["roles"].get(role, []))
        if route not in routes:
            routes.append(route)
        candidate["roles"][role] = routes
        audit["index"] = len(routes)
        return candidate

    _locked_config_update(
        path, mutate,
        lambda: _record_route_audit(
            "add-route", role, route["provider"], route["model"], index=audit["index"]
        ),
    )


def set_primary_route(role: str, provider: str, model: str,
                      path: Path | None = None) -> None:
    """Make an explicitly selected free route primary while preserving fallbacks."""
    route = _normalize_route(role, provider, model)
    audit: dict[str, int] = {}

    def mutate(cfg: dict) -> dict:
        candidate = dict(cfg)
        candidate["roles"] = dict(cfg.get("roles", {}))
        previous = list(candidate["roles"].get(role, []))
        audit["previous_index"] = next(
            (position for position, item in enumerate(previous, 1)
             if item.get("provider") == route["provider"] and item.get("model") == route["model"]),
            0,
        )
        candidate["roles"][role] = [route] + [item for item in previous if item != route]
        return candidate

    _locked_config_update(
        path, mutate,
        lambda: _record_route_audit(
            "set-primary", role, route["provider"], route["model"],
            previous_index=audit["previous_index"], new_index=1,
        ),
    )


def discover_models(opener: Callable | None = None) -> int:
    """Discover model IDs with provider GET endpoints; credentials stay in headers."""
    keys = available_keys()
    if not keys:
        print("Ключи не найдены. Экспортируй нужные переменные окружения; см. .env.example.")
        return 2
    request_opener = opener or _safe_opener()
    failed = 0
    for slug, meta in PROVIDERS.items():
        key = keys.get(meta["key"])
        if not key:
            continue
        headers = {"Accept": "application/json"}
        if meta["kind"] == "gemini":
            headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(f"{meta['base']}/models", headers=headers, method="GET")
        try:
            with request_opener(request, timeout=15) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError("response_too_large")
            payload = json.loads(raw.decode("utf-8"))
            if slug == "gemini":
                entries = payload.get("models", []) if isinstance(payload, dict) else []
                model_ids = [
                    item.get("name", "").removeprefix("models/")
                    for item in entries if isinstance(item, dict)
                    and isinstance(item.get("name"), str)
                    and "generateContent" in item.get("supportedGenerationMethods", [])
                ]
            else:
                entries = payload.get("data", []) if isinstance(payload, dict) else []
                model_ids = [item["id"] for item in entries if isinstance(item, dict)
                             and isinstance(item.get("id"), str) and item["id"].strip()]
            print(f"\n{meta['label']}: моделей найдено {len(model_ids)}")
            for model_id in sorted(set(model_ids)):
                print(f"  {model_id}")
        except urllib.error.HTTPError as exc:
            print(f"\n{meta['label']}: HTTP {exc.code}; проверь ключ и доступ провайдера.")
            failed += 1
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            reason = "ответ слишком большой" if str(exc) == "response_too_large" else type(exc).__name__
            print(f"\n{meta['label']}: не удалось получить список моделей ({reason}).")
            failed += 1
    return 1 if failed else 0


def sync_routes_with_policy(path: Path | None = None) -> dict[str, Any]:
    """Синхронизировать router.json с бесплатной policy по всем пять ролям.

    Источник истины — строгая ``load_policy()``: в router.json попадают
    ровно подтверждённые бесплатные пары каждой роли (отсутствующие
    добавляются, чужие удаляются). Платные/неподтверждённые пары попасть
    не могут: policy их не содержит, а ``load_policy`` их отклоняет.
    Возвращает отчёт ``{"path", "roles": {role: {added, removed, total}}}``.
    """
    from ai_team.router_policy import (
        FREE_ROLES, RouterPolicyError, load_policy, policy_path,
    )
    target = path or config_path()
    if not policy_path().exists():
        raise RouterPolicyError(
            f"Файл policy отсутствует ({policy_path()}). Синхронизация "
            "отклонена, чтобы не затереть router.json: сначала подтверди "
            "пары командой allow-route."
        )
    policy = load_policy()
    configured_any = False
    if target.exists():
        try:
            existing = load_config(target)
            configured_any = any(existing["roles"].get(role)
                                 for role in FREE_ROLES)
        except RuntimeError:
            configured_any = True  # нечитаемый конфиг — не трогаем молча
    if configured_any and not any(
        policy.get("router_free_routes", {}).get(role) for role in FREE_ROLES
    ):
        raise RouterPolicyError(
            "policy пуста, а в router.json маршруты есть: синхронизация "
            "отклонена, чтобы не затереть настройки. Подтверди пары "
            "командой allow-route и повтори sync-routes."
        )
    report: dict[str, Any] = {"path": str(target), "roles": {}}
    changes: list[tuple[str, str, str, str]] = []  # (action, role, provider, model)

    def mutate(cfg: dict) -> dict:
        roles = dict(cfg.get("roles", {}))
        for role in sorted(FREE_ROLES):
            wanted: list[dict[str, str]] = []
            for entry in policy.get("router_free_routes", {}).get(role, []):
                pair = {"provider": str(entry["provider"]), "model": str(entry["model"])}
                if pair not in wanted:
                    wanted.append(pair)
            current = [dict(item) for item in roles.get(role, [])]
            added = [item for item in wanted if item not in current]
            removed = [item for item in current if item not in wanted]
            roles[role] = wanted
            report["roles"][role] = {
                "added": added, "removed": removed, "total": len(wanted),
            }
            for item in added:
                changes.append(("sync-routes+add", role, item["provider"], item["model"]))
            for item in removed:
                changes.append(("sync-routes-remove", role, item["provider"], item["model"]))
        candidate = dict(cfg)
        candidate["roles"] = roles
        return candidate

    def audit() -> None:
        for action, role, provider, model in changes:
            _record_route_audit(action, role, provider, model)

    _locked_config_update(target, mutate, audit)
    return report


def check_gemini_access(opener: Callable | None = None) -> int:
    """Реальная проверка доступа к Gemini API БЕЗ платных запросов.

    Выполняется только бесплатный ``GET /v1beta/models`` (метаданные
    моделей): генерации (generateContent) и любые платные вызовы не
    выполняются. Ключ не печатается — только имя переменной и статус.
    """
    from ai_team.router_policy import RouterPolicyError, load_policy
    keys = available_keys()
    key = keys.get("GEMINI_API_KEY")
    if not key:
        print("GEMINI_API_KEY не найден в окружении и .env — запрос к API не выполнялся.")
        print("Проверь наличие ключа: python llm_router.py diagnose")
        return 2
    meta = PROVIDERS["gemini"]
    request = urllib.request.Request(
        f"{meta['base']}/models",
        headers={"x-goog-api-key": key, "Accept": "application/json"},
        method="GET",
    )
    request_opener = opener or _safe_opener()
    try:
        with request_opener(request, timeout=15) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("response_too_large")
        payload = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        hint = {401: "ключ отклонён", 403: "доступ запрещён",
                429: "квота исчерпана"}.get(exc.code, "ошибка доступа")
        print(f"Gemini API: HTTP {exc.code} ({hint}); генерации не выполнялись.")
        return 1
    except ValueError:
        print("Gemini API: ответ слишком большой; генерации не выполнялись.")
        return 1
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"Gemini API: недоступен ({exc.__class__.__name__}); "
              "генерации не выполнялись.")
        return 1
    entries = payload.get("models", []) if isinstance(payload, dict) else []
    model_ids = {
        item.get("name", "").removeprefix("models/")
        for item in entries if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and "generateContent" in item.get("supportedGenerationMethods", [])
    }
    print(f"Gemini API: ключ принят; моделей с generateContent: {len(model_ids)}. "
          "Выполнен только бесплатный GET /models — генерации не выполнялись.")
    try:
        policy = load_policy()
    except RouterPolicyError as exc:
        print(f"Policy не читается, сверка маршрутов невозможна: {exc}")
        return 1
    checked = 0
    missing = 0
    for role in sorted(policy.get("router_free_routes", {})):
        for entry in policy["router_free_routes"][role]:
            if not isinstance(entry, dict) or entry.get("provider") != "gemini":
                continue
            checked += 1
            model = str(entry.get("model", ""))
            found = model in model_ids
            print(f"  [{role}] {model}: "
                  f"{'найдена в списке API' if found else 'НЕ найдена в списке API'}")
            if not found:
                missing += 1
    if checked == 0:
        print("В policy нет gemini-пар для сверки.")
    return 0 if missing == 0 else 1


def move_route(role: str, index: int, direction: str,
               path: Path | None = None) -> dict[str, str]:
    """Move a configured route one position up or down inside a role chain."""
    if role not in ROLES:
        raise RuntimeError(f"Роль должна быть одной из: {', '.join(ROLES)}")
    if direction not in {"up", "down"}:
        raise RuntimeError("Направление должно быть up или down")
    moved: dict[str, str] = {}
    target = -1

    def mutate(cfg: dict) -> dict:
        nonlocal moved, target
        candidate = dict(cfg)
        candidate["roles"] = dict(cfg.get("roles", {}))
        routes = list(candidate["roles"].get(role, []))
        if index < 1 or index > len(routes):
            raise RuntimeError(f"Нет маршрута с номером {index} для роли {role}")
        target = index - 2 if direction == "up" else index
        if target < 0 or target >= len(routes):
            raise RuntimeError("Маршрут уже находится на границе списка")
        routes[index - 1], routes[target] = routes[target], routes[index - 1]
        candidate["roles"][role] = routes
        moved = dict(routes[target])
        return candidate

    _locked_config_update(
        path, mutate,
        lambda: _record_route_audit(
            "move-route", role, moved["provider"], moved["model"],
            index=index, direction=direction, new_index=target + 1,
        ),
    )
    return moved


def remove_route(role: str, index: int, path: Path | None = None) -> None:
    if role not in ROLES:
        raise RuntimeError(f"Роль должна быть одной из: {', '.join(ROLES)}")
    removed: dict[str, str] = {}

    def mutate(cfg: dict) -> dict:
        nonlocal removed
        candidate = dict(cfg)
        candidate["roles"] = dict(cfg.get("roles", {}))
        routes = list(candidate["roles"].get(role, []))
        if index < 1 or index > len(routes):
            raise RuntimeError(f"Нет маршрута с номером {index} для роли {role}")
        removed = dict(routes.pop(index - 1))
        candidate["roles"][role] = routes
        return candidate

    _locked_config_update(
        path, mutate,
        lambda: _record_route_audit(
            "remove-route", role, removed["provider"], removed["model"], index=index
        ),
    )
    print(f"Удалён маршрут {role}: {removed['provider']}/{removed['model']}")


def set_limit(name: str, value: int, path: Path | None = None) -> None:
    def mutate(cfg: dict) -> dict:
        candidate = dict(cfg)
        limits = dict(cfg.get("limits", {}))
        if name not in limits:
            raise RuntimeError("Неизвестный лимит")
        if value < 0 or (name in ("max_output_tokens", "timeout_seconds") and value == 0):
            raise RuntimeError("Значение лимита недопустимо")
        limits[name] = value
        candidate["limits"] = limits
        return candidate

    _locked_config_update(path, mutate)
    print(f"Установлен лимит {name} = {value}")


def render_diagnostics(config: dict | None = None, keys: dict[str, str] | None = None,
                        policy: dict | None = None, policy_error: str | None = None) -> str:
    """Local-only readiness check for the exact free allow-list."""
    cfg = config if config is not None else load_config()
    key_map = keys if keys is not None else available_keys()
    policy_missing = False
    if policy is None and policy_error is None:
        try:
            from ai_team.router_policy import load_policy, policy_path
            policy_missing = not policy_path().is_file()
            policy = load_policy()
        except Exception as exc:
            policy_error = type(exc).__name__
    approved = (policy or {}).get("router_free_routes", {}) if isinstance(policy, dict) else {}
    lines = ["Локальная диагностика Router", ""]
    limits = cfg.get("limits", {})
    tokens = cap_output_tokens("planner", limits.get("max_output_tokens", 1200))
    seconds = cap_timeout_seconds(limits.get("timeout_seconds", 60), role="planner")
    lines.append(f"Planner до ограничений модели: {tokens} токенов, {seconds} с")
    lines.append("Последние ошибки Planner (сначала новые):")
    try:
        recent = read_router_errors(role="planner", limit=5, strict=True)
    except (OSError, ValueError, TypeError):
        lines.append("Журнал router-errors.json недоступен или повреждён.")
    else:
        if not recent:
            lines.append("Нет записей Planner в локальном журнале.")
        for row in recent:
            if local_tpm_label(row):
                lines.append(format_router_error(row))
                continue
            lines.append(
                f"{row['occurred_at']} {row['provider']}/{row['model']} "
                f"task={row['task_id'] or '-'} HTTP {row['http_status'] or '-'} "
                f"{row['error_category']} finish={row['finish_reason'] or '-'}"
            )
    if policy_error:
        lines.append(f"AI Team policy недоступна ({policy_error}); маршруты заблокированы.")
    elif policy_missing:
        lines.append("AI Team policy не найдена; fail-closed блокирует все маршруты.")
    else:
        lines.append("AI Team policy прочитана.")
    available = {name for name, value in key_map.items() if isinstance(value, str) and value.strip()}
    lines.append("Наличие ключей: " + ", ".join(sorted(available)) if available else "API-ключи не найдены.")
    try:
        registry = ProviderRegistry(keys=key_map)
    except Exception:
        registry = None
    for role in ROLES:
        entries = approved.get(role, []) if isinstance(approved, dict) else []
        configured = cfg.get("roles", {}).get(role, [])
        pairs = {(e.get("provider"), e.get("model")) for e in entries if isinstance(e, dict)}
        matches = [r for r in configured if (r.get("provider"), r.get("model")) in pairs]
        lines.append(f"\n{role}:")
        if not matches:
            lines.append("  нет совпадающего разрешённого бесплатного маршрута")
            # Честно объясняем, какой половине двойной конфигурации не хватает.
            router_pairs = {(r.get("provider"), r.get("model"))
                            for r in configured if isinstance(r, dict)}
            policy_only = sorted(p for p in pairs - router_pairs if p[0])
            router_only = sorted(p for p in router_pairs - pairs if p[0])
            for provider, model in policy_only[:4]:
                lines.append(f"    есть в policy, нет в router.json: {provider}/{model}"
                             " (set-route)")
            for provider, model in router_only[:4]:
                lines.append(f"    есть в router.json, нет в policy: {provider}/{model}"
                             " (allow-route)")
        for route in matches:
            provider = route["provider"]
            if provider in PROVIDERS:
                key = PROVIDERS[provider]["key"]
            elif registry is not None:
                try:
                    definition = registry.provider(provider)
                    key = definition.get("api_key_env") or ""
                    if definition.get("billing_type") not in (None, "free"):
                        lines.append(f"  не бесплатный маршрут (billing="
                                     f"{definition.get('billing_type')}): "
                                     f"{provider}/{route['model']}")
                        continue
                    if definition.get("enabled") is not True:
                        lines.append(f"  провайдер отключён: {provider}/{route['model']}")
                        continue
                except ProviderPlatformError:
                    lines.append(f"  каталог недоступен: {provider}/{route['model']}")
                    continue
            else:
                lines.append(f"  каталог недоступен: {provider}/{route['model']}")
                continue
            cooldown_note = ""
            try:
                from ai_team.router_cooldowns import route_retry_at
                retry_at = route_retry_at(provider, route["model"])
                import time as _time
                if retry_at is not None and retry_at > _time.time():
                    cooldown_note = f" (cooldown {int(retry_at - _time.time())} с)"
            except Exception:  # noqa: BLE001
                cooldown_note = ""
            if cooldown_note:
                lines.append(f"  не готов{cooldown_note}: {provider}/{route['model']}")
            elif key in available:
                note = ""
                if role == "planner":
                    note = " (только текст)"
                    if provider not in PROVIDERS and registry:
                        try:
                            spec = registry.model(provider, route["model"])
                            if {"chat", "tools"} <= spec.capabilities and registry.supports_request_capabilities(provider, {"tools"}):
                                note = " (tools по каталогу)"
                        except ProviderPlatformError:
                            lines.append(f"  модель недоступна: {provider}/{route['model']}")
                            continue
                lines.append(f"  готов: {provider}/{route['model']}{note}")
            else:
                lines.append(f"  нет ключа ({key or 'api_key_env не указан'}): "
                             f"{provider}/{route['model']}")
    lines.extend(["", "Проверка локальная; API-запросы не выполнялись.",
                  "Ключ и allow-list не подтверждают доступность free tier конкретного аккаунта."])
    return "\n".join(lines)

def diagnose() -> int:
    try:
        output = render_diagnostics()
    except Exception as exc:  # noqa: BLE001
        print(f"Локальная диагностика Router не завершена: {type(exc).__name__}.")
        print("Сетевые запросы не выполнялись.")
        return 2
    print(output)
    return 0


def show_routes() -> int:
    cfg = load_config()
    for role in ROLES:
        print(f"\n{role}:")
        routes = cfg["roles"][role]
        if not routes:
            print("  (не настроено)")
        for index, route in enumerate(routes, 1):
            print(f"  {index}. {route['provider']} / {route['model']}")
    print("\nЛимиты:")
    for key, value in cfg["limits"].items():
        print(f"  {key}: {value}")
    return 0


def _protected_prompt_path(path_str: str) -> bool:
    """Те же классы защищённых файлов, что у create-plan --task-file.

    Канонический полный список — is_protected_path в оркестраторе; здесь
    локальное зеркало основных правил, чтобы llm_router оставался
    самодостаточным CLI.
    """
    normalized = path_str.replace("\\", "/").lower().strip("/")
    parts = normalized.split("/")
    if any(part in {"secret_store", "cookies", "sessions", "private_logs", "logs"}
           for part in parts):
        return True
    name = parts[-1] if parts else normalized
    if name.startswith(".env") or name.endswith(".env") or ".env." in name:
        return True
    if "cookie" in name or "credential" in name or "token" in name or "secret" in name:
        return True
    if name in {"assistant.db", "credentials.json", "session.json", "auth.json"}:
        return True
    if name.endswith((".log", ".log.1", ".db", ".db-wal", ".db-shm",
                      ".sqlite", ".sqlite3")) or ".sqlite" in name:
        return True
    if normalized == ".codex/config.toml" or name == "llm_router.py":
        return True
    return False


def show_usage() -> int:
    usage = BudgetLedger().summary()
    print(f"UTC day: {today_key()}")
    print(f"API attempts: {usage.get('requests', 0)}")
    print(f"Tokens used: {usage.get('used_tokens', 0)}")
    print(f"Tokens reserved now: {usage.get('reserved_tokens', 0)}")
    print(f"Cost used today: {usage.get('used_cost_usd', 0.0):.6f} USD")
    print(f"Cost reserved now: {usage.get('reserved_cost_usd', 0.0):.6f} USD")
    by_route = usage.get("by_route", {})
    if by_route:
        print("\nUsage by provider/model:")
        for route, item in sorted(by_route.items()):
            print(
                f"  {route}: requests={item['requests']}, success={item['success']}, "
                f"failed={item['failed']}, tokens={item['tokens']}, "
                f"cost={item.get('cost_usd', 0.0):.6f} USD, "
                f"unknown_usage={item['unknown_usage']}"
            )
    for group_name, title in (("by_role", "role"), ("by_project", "project"), ("by_task", "task")):
        group = usage.get(group_name, {})
        if group:
            print(f"\nUsage by {title}:")
            for key, item in sorted(group.items()):
                print(
                    f"  {key}: requests={item['requests']}, success={item['success']}, "
                    f"failed={item['failed']}, tokens={item['tokens']}, "
                    f"cost={item.get('cost_usd', 0.0):.6f} USD"
                )
    print("Prompts and API keys are not stored in the usage log.")
    return 0


def show_errors(args: argparse.Namespace | None = None) -> int:
    """Show structured diagnostics plus backward-compatible budget-ledger errors."""
    args = args or argparse.Namespace(
        provider=None, model=None, role=None, task_id=None, limit=30,
    )
    limit = max(1, min(int(getattr(args, "limit", 30) or 30), 300))
    filters = {
        "provider": getattr(args, "provider", None),
        "model": getattr(args, "model", None),
        "role": getattr(args, "role", None),
        "task_id": getattr(args, "task_id", None),
    }
    records = read_router_errors(limit=limit, **filters)
    legacy = BudgetLedger().summary().get("errors", [])
    for field, expected in filters.items():
        if expected is not None:
            legacy = [item for item in legacy if item.get(field) == expected]
    if not records and not legacy:
        print("No recorded provider errors match the requested filters.")
        return 0
    print("Router diagnostics:")
    for item in records:
        print(format_router_error(item))
    if legacy:
        print("\nLegacy budget-ledger errors (compatible history):")
        for item in legacy[-limit:]:
            scope = "/".join(
                value for value in (item.get("role"), item.get("project_id"), item.get("task_id"))
                if isinstance(value, str) and value
            )
            provider = item.get("provider") or "unknown-provider"
            model = item.get("model") or "unknown-model"
            status = f" HTTP {item['status']}" if item.get("status") else " HTTP null"
            print(
                f"{item.get('at', '?')}  {provider}/{model}{status} "
                f"[{item.get('category', 'provider_error')}] role/task={scope or 'null'}"
            )
    print("\nOnly bounded allow-listed metadata is shown; prompts, response bodies, "
          "Authorization headers and API keys are never stored.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Маршрутизатор LLM-провайдеров для AI Team и Python-интеграций")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("providers", help="список поддерживаемых провайдеров")
    sub.add_parser("discover", help="получить список моделей по сохранённым ключам (GET)")
    add = sub.add_parser("set-route", help="добавить приоритетный маршрут для роли")
    add.add_argument("--role", required=True, choices=ROLES)
    add.add_argument("--provider", required=True, help="ID встроенного или зарегистрированного провайдера")
    add.add_argument("--model", required=True)
    primary = sub.add_parser("set-primary", help="назначить основную модель роли, сохранив fallback")
    primary.add_argument("--role", required=True, choices=ROLES)
    primary.add_argument("--provider", required=True, help="ID встроенного или зарегистрированного провайдера")
    primary.add_argument("--model", required=True)
    sub.add_parser("show-routes", help="показать назначения ролей и fallback-порядок")
    audit = sub.add_parser("audit-log", help="показать последние локальные изменения маршрутов")
    audit.add_argument("--limit", type=int, default=20)
    sub.add_parser("diagnose", help="локально проверить policy, маршруты и наличие ключей без API-запросов")
    sub.add_parser("sync-routes", help="синхронизировать router.json с бесплатной policy по всем пять ролям")
    sub.add_parser("check-gemini", help="реальная проверка доступа Gemini API бесплатным GET /models (без генераций)")
    allow = sub.add_parser("allow-route", help="подтвердить бесплатную пару в ai-team-policy.json (валидный писатель policy)")
    allow.add_argument("--role", required=True, choices=ROLES)
    allow.add_argument("--provider", required=True)
    allow.add_argument("--model", required=True)
    revoke = sub.add_parser("revoke-route", help="удалить пару из бесплатной policy")
    revoke.add_argument("--role", required=True, choices=ROLES)
    revoke.add_argument("--provider", required=True)
    revoke.add_argument("--model", required=True)
    sub.add_parser("policy-repair", help="починить легаси-файл policy (убрать запрещённые поля); проверки загрузки не ослабляются")
    remove = sub.add_parser("remove-route", help="удалить маршрут по номеру из show-routes")
    remove.add_argument("--role", required=True, choices=ROLES)
    remove.add_argument("--index", required=True, type=int)
    move = sub.add_parser("move-route", help="переместить маршрут вверх или вниз в цепочке fallback")
    move.add_argument("--role", required=True, choices=ROLES)
    move.add_argument("--index", required=True, type=int)
    move.add_argument("--direction", required=True, choices=("up", "down"))
    limit = sub.add_parser("set-limit", help="изменить безопасный лимит маршрутизатора")
    limit.add_argument("--name", required=True, choices=("max_output_tokens", "timeout_seconds", "retry_attempts", "max_fallbacks", "daily_request_limit", "daily_token_limit"))
    limit.add_argument("--value", required=True, type=int)
    sub.add_parser("usage", help="показать счётчик запросов, токенов и расходов за UTC-сутки")
    errors_cmd = sub.add_parser("errors", help="показать подробную безопасную историю ошибок провайдеров")
    errors_cmd.add_argument("--provider", help="фильтр по ID провайдера")
    errors_cmd.add_argument("--model", help="фильтр по model ID")
    errors_cmd.add_argument("--role", choices=ROLES, help="фильтр по роли")
    errors_cmd.add_argument("--task-id", help="фильтр по ID задачи")
    errors_cmd.add_argument("--limit", type=int, default=30, help="число записей, максимум 300")
    ask = sub.add_parser("ask", help="выполнить один текстовый запрос по разрешённым бесплатным маршрутам с fallback")
    ask.add_argument("--role", choices=ROLES, default="general")
    src = ask.add_mutually_exclusive_group(required=True)
    src.add_argument("--prompt")
    src.add_argument("--prompt-file")
    ask.add_argument("--system", default="")
    ask.add_argument("--max-output-tokens", type=int)
    ask.add_argument("--allow-paid", action="store_true", help="разрешить платные маршруты, только если они отдельно одобрены в каталоге провайдеров")
    ask.add_argument("--require-capability", action="append", default=[], choices=("chat", "streaming", "structured_output", "tools", "vision", "json_mode", "reasoning", "fast"))
    ask.add_argument("--project-id")
    ask.add_argument("--task-id")
    from ai_team.provider_presets import PRESETS
    preset = sub.add_parser("setup-provider", help="подключить модель из профиля без сетевых запросов")
    preset.add_argument("provider", choices=PRESETS)
    preset.add_argument("--model", required=True)
    preset.add_argument("--role", choices=ROLES)
    preset.add_argument("--tools", action="store_true")
    preset.add_argument("--save-key", action="store_true")
    preset.add_argument("--account-id")
    billing = preset.add_mutually_exclusive_group(required=True)
    billing.add_argument("--confirm-free", action="store_true")
    billing.add_argument("--allow-paid", action="store_true")

    add_provider = sub.add_parser("add-provider", help="зарегистрировать новый API-провайдер")
    add_provider.add_argument("--id", required=True)
    add_provider.add_argument("--label", required=True)
    add_provider.add_argument("--protocol", default="openai-compatible")
    add_provider.add_argument("--base-url", required=True)
    add_provider.add_argument("--api-key-env", required=True)
    add_provider.add_argument("--billing-type", choices=("free", "paid", "unknown"), default="unknown")
    add_provider.add_argument("--allow-paid", action="store_true", help="явно разрешить платные вызовы этого провайдера")

    add_model = sub.add_parser("add-model", help="добавить модель в каталог провайдера")
    add_model.add_argument("--provider", required=True)
    add_model.add_argument("--model", required=True)
    add_model.add_argument("--name")
    add_model.add_argument("--capabilities", default="chat", help="через запятую: chat,reasoning,fast,structured_output,tools,vision,streaming")
    add_model.add_argument("--context-window", type=int)
    add_model.add_argument("--max-output-tokens", type=int)
    add_model.add_argument("--input-price-per-million", type=float)
    add_model.add_argument("--output-price-per-million", type=float)
    add_model.add_argument("--pricing-source", help="URL or owner-verified reference; required when prices are configured")
    add_model.add_argument("--requests-per-minute", type=int)
    add_model.add_argument("--tokens-per-minute", type=int)

    check_provider = sub.add_parser("check-provider", help="проверить подключение провайдера через его API")
    check_provider.add_argument("--provider", required=True)
    discover_provider = sub.add_parser("discover-provider", help="получить список model IDs без автоматического добавления характеристик")
    discover_provider.add_argument("--provider", required=True)
    for command_name, help_text in (("disable-provider", "отключить провайдера"), ("enable-provider", "включить провайдера")):
        command = sub.add_parser(command_name, help=help_text)
        command.add_argument("--provider", required=True)
    models = sub.add_parser("models", help="показать каталог моделей и проверенные характеристики")
    models.add_argument("--provider")
    budget = sub.add_parser("set-budget", help="установить общий дневной бюджет Router в USD; 0 отключает ограничение")
    budget.add_argument("--usd", required=True, type=float)
    configure_provider = sub.add_parser("configure-provider", help="изменить настройки существующего провайдера")
    configure_provider.add_argument("--provider", required=True)
    configure_provider.add_argument("--label")
    configure_provider.add_argument("--base-url")
    configure_provider.add_argument("--api-key-env")
    configure_provider.add_argument("--protocol")
    configure_provider.add_argument("--billing-type", choices=("free", "paid", "unknown"))
    configure_provider.add_argument(
        "--set-api-key", action="store_true",
        help="ввести ключ скрыто и сохранить в .env (права 0600); значение не отображается")
    provider_paid = configure_provider.add_mutually_exclusive_group()
    provider_paid.add_argument("--allow-paid", action="store_true")
    provider_paid.add_argument("--disallow-paid", action="store_true")

    configure_model = sub.add_parser("configure-model", help="обновить характеристики модели")
    configure_model.add_argument("--provider", required=True)
    configure_model.add_argument("--model", required=True)
    configure_model.add_argument("--name")
    configure_model.add_argument("--capabilities", help="через запятую")
    configure_model.add_argument("--context-window", type=int)
    configure_model.add_argument("--max-output-tokens", type=int)
    configure_model.add_argument("--requests-per-minute", type=int)
    configure_model.add_argument("--tokens-per-minute", type=int)
    configure_model.add_argument("--input-price-per-million", type=float)
    configure_model.add_argument("--output-price-per-million", type=float)
    configure_model.add_argument("--pricing-source")

    for command_name, help_text in (
        ("enable-model", "включить модель"),
        ("disable-model", "отключить модель"),
    ):
        command = sub.add_parser(command_name, help=help_text)
        command.add_argument("--provider", required=True)
        command.add_argument("--model", required=True)

    paid_role = sub.add_parser("set-paid-role", help="явно разрешить или запретить платные маршруты для роли")
    paid_role.add_argument("--role", required=True, choices=ROLES)
    paid_mode = paid_role.add_mutually_exclusive_group(required=True)
    paid_mode.add_argument("--allow", action="store_true", help="разрешить платные маршруты этой роли")
    paid_mode.add_argument("--revoke", action="store_true", help="запретить платные маршруты этой роли")

    args = parser.parse_args()
    if args.cmd == "providers":
        for slug, item in PROVIDERS.items():
            print(f"{slug}: {item['label']} ({item['key']}) — legacy/{item['kind']}")
        registry = ProviderRegistry(keys=available_keys())
        for item in registry.providers():
            key_present = bool(registry.secret_resolver.resolve(item["api_key_env"]))
            print(
                f"{item['id']}: {item['label']} — {item['protocol']}; "
                f"billing={item['billing_type']}; enabled={item['enabled']}; "
                f"key={'configured' if key_present else 'missing'}; "
                f"adapter={'available' if item.get('adapter_available') else 'unavailable'}; "
                f"connection={item.get('connection_state', 'configured')}"
            )
        print("Ключи и prompts не выводятся. Платный вызов требует разрешения провайдера и paid_roles для роли либо разового --allow-paid.")
        return 0
    if args.cmd == "models":
        registry = ProviderRegistry(keys=available_keys())
        listed = registry.models(args.provider)
        for model in listed:
            caps = ",".join(sorted(model.capabilities))
            if model.input_price_per_million is not None and model.output_price_per_million is not None:
                prices = f"input rate={model.input_price_per_million:g}/M output rate={model.output_price_per_million:g}/M USD"
            else:
                prices = "pricing=unknown"
            if model.pricing_source:
                prices += f"; source={model.pricing_source}"
            api_limits = f"rpm={model.requests_per_minute or 'unknown'} tpm={model.tokens_per_minute or 'unknown'}"
            context = model.context_window if model.context_window is not None else "unknown"
            output = model.max_output_tokens if model.max_output_tokens is not None else "unknown"
            print(f"{model.provider}/{model.model_id} — {model.display_name}; protocol={model.protocol}; capabilities={caps}; context={context}; max_output={output}; {api_limits}; {prices}; state={model.connection_state}")
        if not listed:
            print("В каталоге пока нет моделей.")
        return 0
    if args.cmd == "setup-provider":
        from ai_team.provider_presets import setup
        key = setup(args, ProviderRegistry())
        if args.role:
            from ai_team.router_policy import allow_route
            allow_route(args.role, args.provider, args.model)
            set_primary_route(args.role, args.provider, args.model)
        print(f"{args.provider}/{args.model}: профиль настроен, переменная {key}. "
              "Доступ к API не проверялся.")
        return 0
    if args.cmd == "add-provider":
        registry = ProviderRegistry(keys=available_keys())
        item = registry.add_provider(
            args.id, args.label, protocol=args.protocol, base_url=args.base_url,
            api_key_env=args.api_key_env, billing_type=args.billing_type,
            allow_paid=args.allow_paid,
        )
        print(f"Провайдер {item['id']} зарегистрирован. Секрет хранится вне каталога: {item['api_key_env']}.")
        return 0
    if args.cmd == "configure-provider":
        if args.set_api_key:
            import getpass as _getpass
            if not args.api_key_env:
                print("--set-api-key требует --api-key-env (имя переменной окружения).")
                return 1
            try:
                typed = _getpass.getpass(
                    f"Значение {args.api_key_env} (ввод скрыт, не отображается): "
                ).strip()
            except (_getpass.GetPassWarning, EOFError, OSError):
                print("Ввод недоступен в этом окружении — ключ не сохранён.")
                return 1
            if not typed:
                print("Пустой ключ не сохранён.")
                return 1
            from ai_team.config_health import env_file_path, load_local_env, save_env_value
            try:
                status = save_env_value(args.api_key_env, typed)
            except ValueError as exc:
                print(f"Ключ не сохранён: {exc}")
                return 1
            finally:
                typed = ""
            if status == "exists":
                print(f"Переменная {args.api_key_env} уже сохранена в {env_file_path()} "
                      "— существующий секрет не перезаписан.")
            else:
                print(f"Ключ сохранён в {env_file_path()} "
                      f"(переменная {args.api_key_env}, права 0600). Значение не отображается.")
            try:
                load_local_env(force=True)
            except Exception:  # noqa: BLE001 — повторная загрузка не критична
                pass
        registry = ProviderRegistry(keys=available_keys())
        allow_paid = True if args.allow_paid else False if args.disallow_paid else None
        item = registry.update_provider(
            args.provider, label=args.label, base_url=args.base_url,
            api_key_env=args.api_key_env, protocol=args.protocol,
            billing_type=args.billing_type, allow_paid=allow_paid,
        )
        print(f"Настройки провайдера {item['id']} обновлены. Значения секретов не отображаются.")
        return 0
    if args.cmd == "configure-model":
        registry = ProviderRegistry(keys=available_keys())
        caps = None if args.capabilities is None else [
            value.strip() for value in args.capabilities.split(",") if value.strip()
        ]
        old_model = None
        try:
            old_model = registry.model(args.provider, args.model)
        except Exception:
            old_model = None
        model = registry.update_model(
            args.provider, args.model, display_name=args.name, capabilities=caps,
            context_window=args.context_window, max_output_tokens=args.max_output_tokens,
            requests_per_minute=args.requests_per_minute,
            tokens_per_minute=args.tokens_per_minute,
            input_price_per_million=args.input_price_per_million,
            output_price_per_million=args.output_price_per_million,
            pricing_source=args.pricing_source,
        )
        # A cooldown was computed for the previous limits. If the owner raised
        # RPM/TPM the entry is stale and would block a valid retry, so drop it.
        if args.tokens_per_minute is not None or args.requests_per_minute is not None:
            old_tpm = old_model.tokens_per_minute if old_model is not None else None
            old_rpm = old_model.requests_per_minute if old_model is not None else None
            tpm_risen = args.tokens_per_minute is not None and (
                old_tpm is None or args.tokens_per_minute > old_tpm)
            rpm_risen = args.requests_per_minute is not None and (
                old_rpm is None or args.requests_per_minute > old_rpm)
            if tpm_risen or rpm_risen:
                try:
                    from ai_team.router_cooldowns import clear_route_cooldown
                    clear_route_cooldown(args.provider, args.model)
                except Exception:
                    pass
        print(f"Характеристики {model['provider']}/{model['model_id']} обновлены.")
        return 0
    if args.cmd in {"enable-model", "disable-model"}:
        registry = ProviderRegistry(keys=available_keys())
        registry.set_model_enabled(args.provider, args.model, args.cmd == "enable-model")
        print(f"Модель {args.provider}/{args.model}: {'включена' if args.cmd == 'enable-model' else 'отключена'}.")
        return 0
    if args.cmd == "add-model":
        registry = ProviderRegistry(keys=available_keys())
        capabilities = [value.strip() for value in args.capabilities.split(",") if value.strip()]
        model = registry.add_model(
            args.provider, args.model, display_name=args.name,
            capabilities=capabilities, context_window=args.context_window,
            max_output_tokens=args.max_output_tokens,
            input_price_per_million=args.input_price_per_million,
            output_price_per_million=args.output_price_per_million,
            pricing_source=args.pricing_source,
            requests_per_minute=args.requests_per_minute,
            tokens_per_minute=args.tokens_per_minute,
        )
        print(f"Модель {model['provider']}/{model['model_id']} добавлена. Указывай только проверенные характеристики и цены.")
        return 0
    if args.cmd == "check-provider":
        registry = ProviderRegistry(keys=available_keys())
        ok = registry.health_check(args.provider)
        if not ok:
            print(f"Подключение {args.provider}: недоступно.")
            return 1
        print(f"Подключение {args.provider}: успешно.")
        return 0
    if args.cmd == "discover-provider":
        registry = ProviderRegistry(keys=available_keys())
        for model_id in registry.discover_models(args.provider):
            print(model_id)
        print("Обнаружение не назначает capabilities, context window или цены.")
        return 0
    if args.cmd in {"enable-provider", "disable-provider"}:
        registry = ProviderRegistry(keys=available_keys())
        registry.set_provider_enabled(args.provider, args.cmd == "enable-provider")
        print(f"Провайдер {args.provider}: {'включён' if args.cmd == 'enable-provider' else 'отключён'}.")
        return 0
    if args.cmd == "set-paid-role":
        def mutate_paid_roles(cfg: dict) -> dict:
            candidate = dict(cfg)
            paid_roles = set(cfg.get("paid_roles", []))
            if args.allow:
                paid_roles.add(args.role)
            else:
                paid_roles.discard(args.role)
            candidate["paid_roles"] = sorted(paid_roles)
            return candidate
        _locked_config_update(None, mutate_paid_roles)
        print(f"Платные маршруты для роли {args.role}: {'разрешены' if args.allow else 'запрещены'}.")
        return 0
    if args.cmd == "set-budget":
        if args.usd < 0 or args.usd > 1_000_000:
            raise RuntimeError("Бюджет должен быть от 0 до 1000000 USD.")
        def mutate_budget(cfg: dict) -> dict:
            candidate = dict(cfg)
            limits = dict(cfg.get("limits", {}))
            limits["daily_budget_usd"] = float(args.usd)
            candidate["limits"] = limits
            return candidate
        _locked_config_update(None, mutate_budget)
        print(f"Дневной бюджет Router установлен: {args.usd:.4f} USD.")
        return 0
    if args.cmd == "discover": return discover_models()
    if args.cmd == "set-route":
        add_route(args.role, args.provider, args.model)
        print(f"Добавлен маршрут для {args.role}: {args.provider}/{args.model}")
        try:
            from ai_team.router_policy import confirmed_free_route, load_policy
            policy = load_policy()
            in_policy = {"provider": args.provider, "model": args.model} in (
                policy.get("router_free_routes", {}).get(args.role) or []
            )
            if in_policy:
                pass  # обе половины настроены — use_router_mode не поставит паузу
            elif confirmed_free_route(args.provider, args.model):
                print("Внимание: пара ещё не подтверждена в policy — задачи "
                      f"этой роли будут ставиться на паузу. Подтверди: "
                      f"python llm_router.py allow-route --role {args.role} "
                      f"--provider {args.provider} --model {args.model}")
            else:
                print("Внимание: пара не входит в подтверждённый бесплатный "
                      "allow-list; use_router_mode будет ставить задачи на паузу.")
        except Exception:  # noqa: BLE001 — предупреждение не должно ломать set-route
            print("Внимание: policy не прочитана — проверь её командой diagnose.")
        return 0
    if args.cmd == "set-primary":
        set_primary_route(args.role, args.provider, args.model)
        print(f"Основной маршрут {args.role}: {args.provider}/{args.model}; fallback сохранены")
        return 0
    if args.cmd == "show-routes": return show_routes()
    if args.cmd == "audit-log":
        events = recent_route_audit(max(1, min(args.limit, MAX_ROUTE_AUDIT_EVENTS)))
        if not events:
            print("Локальный аудит изменений маршрутов пока пуст.")
        for event in events:
            suffix = ""
            if event.get("direction"):
                suffix = f" ({event['direction']})"
            elif event.get("index") is not None:
                suffix = f" (позиция {event['index']})"
            print(f"{event.get('at', '?')}  {event['action']}  {event['role']}: "
                  f"{event['provider']}/{event['model']}{suffix}")
        print("Аудит хранится локально; ключи и промпты не записываются.")
        return 0
    if args.cmd == "diagnose": return diagnose()
    if args.cmd == "sync-routes":
        from ai_team.router_policy import RouterPolicyError
        try:
            report = sync_routes_with_policy()
        except (RouterPolicyError, RuntimeError) as exc:
            print(f"Синхронизация не выполнена: {exc}")
            return 1
        for role in sorted(report["roles"]):
            info = report["roles"][role]
            print(f"[{role}] маршрутов: {info['total']}; "
                  f"добавлено {len(info['added'])}, удалено {len(info['removed'])}")
            for item in info["added"]:
                print(f"  + {item['provider']}/{item['model']}")
            for item in info["removed"]:
                print(f"  - {item['provider']}/{item['model']}")
        print(f"router.json синхронизирован с policy: {report['path']}")
        return 0
    if args.cmd == "check-gemini": return check_gemini_access()
    if args.cmd == "allow-route":
        from ai_team.router_policy import RouterPolicyError, allow_route
        try:
            entry = allow_route(args.role, args.provider, args.model)
        except RouterPolicyError as exc:
            print(f"Пару не добавлено: {exc}")
            return 1
        print(f"Добавлено в бесплатную policy [{args.role}]: "
              f"{entry['provider']}/{entry['model']}")
        print("Затем выполни `python llm_router.py sync-routes`, "
              "чтобы пара попала в router.json по всем ролям.")
        return 0
    if args.cmd == "revoke-route":
        from ai_team.router_policy import RouterPolicyError, revoke_route
        try:
            removed = revoke_route(args.role, args.provider, args.model)
        except RouterPolicyError as exc:
            print(f"Не удалось удалить: {exc}")
            return 1
        print("Пара удалена из policy." if removed else "Пары не было в policy.")
        if removed:
            print("Затем выполни `python llm_router.py sync-routes`, "
                  "чтобы убрать пару и из router.json.")
        return 0
    if args.cmd == "policy-repair":
        from ai_team.router_policy import RouterPolicyError, repair_policy_file
        try:
            report = repair_policy_file()
        except RouterPolicyError as exc:
            print(f"Ремонт policy не выполнен: {exc}")
            return 1
        if not report["changed"] and not report["removed_fields"] and not report["rejected_routes"]:
            print("Policy уже в канонической схеме v1; изменений нет.")
            return 0
        if report["removed_fields"]:
            print("Удалены запрещённые поля: " + ", ".join(report["removed_fields"]))
        for item in report["rejected_routes"]:
            print(f"Отброшен маршрут {item.get('role')}: "
                  f"{item.get('provider', '')}/{item.get('model', '')} — {item.get('reason')}")
        print("Policy приведена к схеме v1; строгие проверки загрузки сохранены.")
        return 0
    if args.cmd == "remove-route":
        remove_route(args.role, args.index)
        return 0
    if args.cmd == "move-route":
        moved = move_route(args.role, args.index, args.direction)
        print(f"Маршрут {args.role}: {moved['provider']}/{moved['model']} перемещён ({args.direction})")
        return 0
    if args.cmd == "set-limit":
        old_limit = None
        try:
            old_limit = (load_config().get("limits") or {}).get(args.name)
        except Exception:
            old_limit = None
        set_limit(args.name, args.value)
        # A cooldown was computed for the previous daily limit (often until the
        # next UTC midnight). If the owner raised that limit the entry is stale
        # and would block every new task for the rest of the day, so drop it.
        # Lower/equal keeps the cooldown (same rule as configure-model).
        if args.name in ("daily_request_limit", "daily_token_limit") and (
                old_limit is None or args.value > old_limit):
            try:
                from ai_team.router_cooldowns import clear_all_cooldowns
                clear_all_cooldowns()
            except Exception:
                pass
        return 0
    if args.cmd == "usage": return show_usage()
    if args.cmd == "errors": return show_errors(args)
    if args.cmd == "ask":
        from ai_team.router_policy import load_policy, RouterPolicyError
        if args.prompt_file:
            prompt_path = Path(args.prompt_file).expanduser()
            if _protected_prompt_path(str(prompt_path)):
                raise RuntimeError(
                    "Защищённый файл (.env, секреты, токены, базы, логи) "
                    "нельзя использовать как источник prompt.")
            if prompt_path.is_symlink() or not prompt_path.is_file():
                raise RuntimeError("Файл prompt не найден или является символьной ссылкой.")
            if prompt_path.stat().st_size > 2_000_000:
                raise RuntimeError("Файл prompt слишком большой (максимум 2 МБ).")
            prompt = prompt_path.read_text(encoding="utf-8")
        else:
            prompt = args.prompt
        config = load_config()
        registry = ProviderRegistry(keys=available_keys())
        try:
            policy = load_policy()
            safe_config = free_route_decision(
                args.role, "ask", config=config, policy=policy
            )["config"]
        except RouterPolicyError:
            policy = {"schema_version": 1, "router_free_routes": {}}
            safe_config = dict(config)
            safe_config["roles"] = dict(config.get("roles", {}))
            safe_config["roles"][args.role] = []
        # Контракт команды — «по разрешённым маршрутам»: и legacy-, и
        # динамические бесплатные пары должны быть подтверждены в policy
        # (тот же двойной гейт, что у оркестратора/диспетчера). Платные
        # добавляются только явным флагом --allow-paid владельца.
        policy_pairs = {
            (str(entry.get("provider")), str(entry.get("model")))
            for entry in policy.get("router_free_routes", {}).get(args.role, [])
            if isinstance(entry, dict)
        }
        selected = list(safe_config["roles"].get(args.role, []))
        seen_pairs = {(r.get("provider"), r.get("model")) for r in selected}
        for route in config.get("roles", {}).get(args.role, []):
            if route.get("provider") not in registry.provider_ids:
                continue
            pair = (route.get("provider"), route.get("model"))
            if pair in seen_pairs:
                continue  # не дублируем пару, уже прошедшую restrict
            definition = registry.provider(route["provider"])
            if definition.get("billing_type") == "free" and definition.get("enabled") is True:
                if pair not in policy_pairs:
                    continue  # неподтверждённая владельцем пара не используется
                selected.append(dict(route))
                seen_pairs.add(pair)
            elif (
                args.allow_paid and definition.get("billing_type") == "paid"
                and definition.get("allow_paid") is True
            ):
                selected.append(dict(route))
                seen_pairs.add(pair)
        safe_config["roles"] = dict(safe_config.get("roles", {}))
        safe_config["roles"][args.role] = selected
        try:
            result = ModelRouter(config=safe_config, provider_registry=registry).generate(
                args.role, prompt, args.system, args.max_output_tokens,
                required_capabilities=set(args.require_capability) | {"chat"},
                allow_paid=args.allow_paid, project_id=args.project_id, task_id=args.task_id,
            )
        except ProviderError as exc:
            # Terminal provider outcome (e.g. malformed_json) must not leak a
            # traceback from the CLI: print a clean error and exit non-zero.
            print(f"Ошибка маршрутизации: {exc}", file=sys.stderr)
            return 1
        print(result.text)
        print(f"\n[route={result.provider}/{result.model}; attempts={result.attempts}; tokens={result.total_tokens if result.total_tokens is not None else 'n/a'}]", file=sys.stderr)
        return 0
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        raise SystemExit(2)
