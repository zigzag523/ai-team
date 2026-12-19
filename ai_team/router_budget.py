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


MAX_DAILY_REQUESTS = 30
MAX_DAILY_TOKENS = 30_000


class RouterBudgetError(RuntimeError):
    pass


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
    day = datetime.now(timezone.utc).date().isoformat()
    stream, data = _locked_state()
    try:
        days = data["days"]
        today = days.get(day, {"requests": 0, "tokens": 0})
        if not isinstance(today, dict):
            raise RouterBudgetError("Неверная запись дневного бюджета Router.")
        requests = int(today.get("requests", 0))
        tokens = int(today.get("tokens", 0))
        if requests + max_attempts > MAX_DAILY_REQUESTS:
            raise RouterBudgetError(f"Достигнут внутренний лимит AI Team Router: {MAX_DAILY_REQUESTS} попыток в сутки.")
        if tokens + reserved_tokens > MAX_DAILY_TOKENS:
            raise RouterBudgetError(f"Достигнут внутренний лимит AI Team Router: {MAX_DAILY_TOKENS} токенов в сутки.")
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


def release_router_budget(ticket: dict, reason: str = "not_sent") -> None:
    """Release a reservation when no provider call was actually attempted."""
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
    stream, data = _locked_state()
    try:
        record = data.get("days", {}).get(day, {"requests": 0, "tokens": 0})
        requests = int(record.get("requests", 0))
        tokens = int(record.get("tokens", 0))
        return (
            f"Попытки: {requests}/{MAX_DAILY_REQUESTS}; "
            f"локальная оценка токенов: {tokens}/{MAX_DAILY_TOKENS}. "
            "Это внутренний предохранитель AI Team, не остаток квоты провайдера."
        )
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
