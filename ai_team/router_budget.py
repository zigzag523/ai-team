"""Conservative local daily budget for AI Team calls through the text Router.

This is an additional guardrail, not a provider-quota meter. Failed or interrupted
requests are charged at their reserved maximum because provider usage may be unknown.
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# Local guardrails are optional and disabled by default (PR #17). Provider-side
# free-tier quotas remain authoritative; HTTP 429/temporary failures are
# handled by cooldowns. A zero limit means "no AI Team hard cap".
MAX_DAILY_REQUESTS = 0
MAX_DAILY_TOKENS = 0
MAX_DAILY_REQUESTS_ENV = "AI_TEAM_ROUTER_MAX_DAILY_REQUESTS"
MAX_DAILY_TOKENS_ENV = "AI_TEAM_ROUTER_MAX_DAILY_TOKENS"


class RouterBudgetError(RuntimeError):
    pass


def _configured_limit(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise RouterBudgetError(f"Переменная {name} должна быть целым числом >= 0.") from None
    if value < 0:
        raise RouterBudgetError(f"Переменная {name} должна быть целым числом >= 0.")
    return value


def _daily_limits() -> tuple[int, int]:
    """Return optional local ceilings; zero means no AI Team hard cap."""
    return (
        _configured_limit(MAX_DAILY_REQUESTS_ENV, MAX_DAILY_REQUESTS),
        _configured_limit(MAX_DAILY_TOKENS_ENV, MAX_DAILY_TOKENS),
    )


def _base_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    path = base / "ai-team"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise RouterBudgetError("Каталог статистики Router не должен быть symlink.")
    os.chmod(path, 0o700)
    return path


def _locked_state() -> tuple[Any, dict]:
    base = _base_dir()
    lock_path = base / "ai-team-router-budget.lock"
    data_path = base / "ai-team-router-budget.json"
    if lock_path.is_symlink() or data_path.is_symlink():
        raise RouterBudgetError("Файлы бюджета Router не должны быть symlink.")
    stream = lock_path.open("a+", encoding="utf-8")
    os.chmod(lock_path, 0o600)
    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    try:
        if not data_path.exists():
            data = {"schema_version": 1, "days": {}}
        else:
            if data_path.stat().st_size > 128 * 1024:
                raise RouterBudgetError("Файл бюджета Router слишком большой.")
            try:
                data = json.loads(data_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raise RouterBudgetError("Файл бюджета Router повреждён; лимит не сброшен автоматически.") from None
            if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("days"), dict):
                raise RouterBudgetError("Неподдерживаемый формат бюджета Router.")
        return (stream, data)
    except Exception:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
        raise


def _save_and_unlock(stream: Any, data: dict) -> None:
    base = _base_dir()
    path = base / "ai-team-router-budget.json"
    fd, tmp_name = tempfile.mkstemp(prefix=".ai-team-router-budget.", dir=str(base))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


def reserve_router_budget(prompt_tokens: int, output_tokens: int, max_attempts: int) -> dict:
    if min(prompt_tokens, output_tokens, max_attempts) < 1:
        raise ValueError("Параметры бюджета Router должны быть положительными.")
    reserved_tokens = (prompt_tokens + output_tokens) * max_attempts
    # Invalid limit configuration fails closed before any state is touched.
    request_limit, token_limit = _daily_limits()
    day = datetime.now(timezone.utc).date().isoformat()
    stream, data = _locked_state()
    try:
        days = data["days"]
        today = days.get(day, {"requests": 0, "tokens": 0})
        if not isinstance(today, dict):
            raise RouterBudgetError("Неверная запись дневного бюджета Router.")
        requests = int(today.get("requests", 0))
        tokens = int(today.get("tokens", 0))
        if request_limit and requests + max_attempts > request_limit:
            raise RouterBudgetError(
                f"Достигнут локальный лимит AI Team Router: {request_limit} попыток в сутки "
                f"(настройка {MAX_DAILY_REQUESTS_ENV})."
            )
        if token_limit and tokens + reserved_tokens > token_limit:
            raise RouterBudgetError(
                f"Достигнут локальный лимит AI Team Router: {token_limit} токенов в сутки "
                f"(настройка {MAX_DAILY_TOKENS_ENV})."
            )
        today["requests"] = requests + max_attempts
        today["tokens"] = tokens + reserved_tokens
        days[day] = today
        # Keep a small rolling history, not an unbounded ledger.
        for old_day in sorted(days)[:-7]:
            days.pop(old_day, None)
        _save_and_unlock(stream, data)
        return {
            "day": day,
            "reserved_tokens": reserved_tokens,
            "per_attempt_tokens": prompt_tokens + output_tokens,
            "reserved_attempts": max_attempts,
        }
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def settle_router_budget(ticket: dict, actual_tokens: int | None, actual_attempts: int) -> None:
    """Adjust a successful call; failures intentionally retain the full reservation."""
    if not isinstance(ticket, dict) or not isinstance(ticket.get("day"), str):
        raise ValueError("Некорректный ticket бюджета Router.")
    reserved = int(ticket.get("reserved_tokens", 0))
    max_attempts = int(ticket.get("reserved_attempts", 0))
    per_attempt = int(ticket.get("per_attempt_tokens", 0))
    if actual_tokens is None or actual_tokens < 0:
        return
    attempts = max(1, min(actual_attempts, max_attempts))
    consumed = max(1, actual_tokens) + max(0, attempts - 1) * per_attempt
    stream, data = _locked_state()
    try:
        record = data.get("days", {}).get(ticket["day"])
        if not isinstance(record, dict):
            raise RouterBudgetError("Запись бюджета Router исчезла до завершения запроса.")
        record["tokens"] = max(0, int(record.get("tokens", 0)) - reserved + consumed)
        record["requests"] = max(0, int(record.get("requests", 0)) - max_attempts + attempts)
        _save_and_unlock(stream, data)
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def release_router_budget(ticket: dict, reason: str = "not_sent", *,
                          not_sent: bool = False) -> None:
    """Release a reservation only with explicit proof that nothing was sent.

    ``not_sent=True`` is the caller's proof that no provider request was
    attempted. Without it the call is rejected and the reservation remains
    charged. Releasing the same ticket twice (or after settle) is a no-op.
    """
    if not_sent is not True:
        raise ValueError("release допустим только при доказанном not-sent; передай not_sent=True.")
    if not isinstance(ticket, dict) or not isinstance(ticket.get("day"), str):
        raise ValueError("Некорректный ticket бюджета Router.")
    reserved = int(ticket.get("reserved_tokens", 0))
    max_attempts = int(ticket.get("reserved_attempts", 0))
    if reserved <= 0 or max_attempts <= 0:
        return
    stream, data = _locked_state()
    try:
        record = data.get("days", {}).get(ticket["day"])
        if not isinstance(record, dict):
            return
        record["tokens"] = max(0, int(record.get("tokens", 0)) - reserved)
        record["requests"] = max(0, int(record.get("requests", 0)) - max_attempts)
        _save_and_unlock(stream, data)
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def router_budget_status() -> str:
    day = datetime.now(timezone.utc).date().isoformat()
    request_limit, token_limit = _daily_limits()
    request_label = str(request_limit) if request_limit else "без лимита"
    token_label = str(token_limit) if token_limit else "без лимита"
    stream, data = _locked_state()
    try:
        record = data.get("days", {}).get(day, {"requests": 0, "tokens": 0})
        requests = int(record.get("requests", 0))
        tokens = int(record.get("tokens", 0))
        return (
            f"Попытки: {requests}/{request_label}; "
            f"локальная оценка токенов: {tokens}/{token_label}. "
            "Это локальная статистика AI Team, не остаток квоты провайдера."
        )
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
