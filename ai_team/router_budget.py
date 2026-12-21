"""Conservative local daily budget for AI Team calls through the text Router.

This is an additional guardrail, not a provider-quota meter. Failed or interrupted
requests are charged at their reserved maximum because provider usage may be unknown.

Production callers (verified 2026-12-20):
- ``.codex/tools/ai_team_orchestrator.py`` (``_router_generate_ex``): calls
  ``reserve_router_budget`` before every Router dispatch and
  ``settle_router_budget`` after every attempt — an active production path;
- ``ai_team/telegram_controller.py`` (``_read_router_guards``) and the
  orchestrator status command: call ``router_budget_status`` for the Telegram
  dashboard / status output.
``release_router_budget`` currently has NO production caller. It is kept (not
removed) as the explicit reservation-release API and is covered by regression
tests, including lock-release and idempotency guarantees.

The primary financial ledger is ``llm_router.BudgetLedger``; this module is an
additional per-day request/token guardrail on top of it and must never weaken
those protections.
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MAX_DAILY_REQUESTS = 30
MAX_DAILY_TOKENS = 30_000
MAX_COUNTER_VALUE = 10**15


class RouterBudgetError(RuntimeError):
    pass


def _base_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser() / "ai-team"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    if base.is_symlink():
        raise RouterBudgetError("Каталог статистики Router не должен быть symlink.")
    os.chmod(base, 0o700)
    return base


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
            except (OSError, ValueError):
                # ValueError covers JSONDecodeError, UnicodeDecodeError and the
                # CPython int-string limit (>4300 digits) raised as plain
                # ValueError by json.loads — all mean a corrupt budget file.
                raise RouterBudgetError("Файл бюджета Router повреждён; лимит не сброшен автоматически.") from None
            if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("days"), dict):
                raise RouterBudgetError("Неподдерживаемый формат бюджета Router.")
        return (stream, data)
    except BaseException:
        # Release the flock on ANY exception (incl. KeyboardInterrupt) so a
        # corrupt budget file can never leave the lock held.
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
            # allow_nan=False: a NaN/Infinity that slipped into memory must not
            # become non-standard JSON; the previous file stays untouched and
            # the flock is released by the finally block on any exception.
            json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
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


def _release_lock_quietly(stream: Any) -> None:
    """Best-effort unlock+close used by finally blocks (never raises)."""
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
    except Exception:
        pass


def _corrupt(field: str) -> RouterBudgetError:
    return RouterBudgetError(f"Повреждено поле {field} бюджета Router; операция отменена.")


def _coerce_count(value: Any, field: str) -> int:
    """Strict persisted-counter validation for the budget ledger.

    Persisted counters must be JSON integers in ``[0, 10**15]``. Bools,
    floats, numeric strings, negatives and oversized ints all indicate a
    corrupted ledger and become a fail-closed RouterBudgetError — never a
    silent ``int()`` coercion (``int(1.5)``/``int("5")`` would let a corrupt
    ledger keep counting, and ``int(-1)`` would subtract from other counters).
    """
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= MAX_COUNTER_VALUE):
        raise _corrupt(field)
    return value


def _positive_arg(value: Any, name: str) -> int:
    """Validate reserve_router_budget() arguments: positive bounded ints only."""
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= MAX_COUNTER_VALUE):
        raise ValueError(
            f"Параметры бюджета Router должны быть положительными ограниченными целыми числами: {name}.")
    return value


def reserve_router_budget(prompt_tokens: int, output_tokens: int, max_attempts: int) -> dict:
    prompt_tokens = _positive_arg(prompt_tokens, "prompt_tokens")
    output_tokens = _positive_arg(output_tokens, "output_tokens")
    max_attempts = _positive_arg(max_attempts, "max_attempts")
    reserved_tokens = (prompt_tokens + output_tokens) * max_attempts
    day = datetime.now(timezone.utc).date().isoformat()
    stream, data = _locked_state()
    saved = False
    try:
        days = data["days"]
        today = days.get(day, {"requests": 0, "tokens": 0})
        if not isinstance(today, dict):
            raise RouterBudgetError("Неверная запись дневного бюджета Router.")
        requests = _coerce_count(today.get("requests", 0), "requests")
        tokens = _coerce_count(today.get("tokens", 0), "tokens")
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
        saved = True
        return {
            "day": day,
            "ticket_id": f"{os.getpid()}-{time.time_ns()}",
            "reserved_tokens": reserved_tokens,
            "per_attempt_tokens": prompt_tokens + output_tokens,
            "reserved_attempts": max_attempts,
        }
    finally:
        # _save_and_unlock already released the lock on success; every other
        # exit (limit hit, corrupted counters, unexpected error) must release
        # it here — no bare return while the lock is held.
        if not saved:
            _release_lock_quietly(stream)


def settle_router_budget(ticket: dict, actual_tokens: int | None, actual_attempts: int) -> None:
    """Adjust a successful call; failures intentionally retain the full reservation."""
    if not isinstance(ticket, dict) or not isinstance(ticket.get("day"), str):
        raise ValueError("Некорректный ticket бюджета Router.")
    if ticket.get("adjusted") is True:
        return  # already settled/released once: never adjust the same ticket twice
    reserved = _coerce_count(ticket.get("reserved_tokens", 0), "reserved_tokens")
    max_attempts = _coerce_count(ticket.get("reserved_attempts", 0), "reserved_attempts")
    per_attempt = _coerce_count(ticket.get("per_attempt_tokens", 0), "per_attempt_tokens")
    if actual_tokens is None:
        # Failures keep the reservation charged; mark the ticket so a later
        # release() cannot silently un-charge a failed request.
        ticket["adjusted"] = True
        return
    # Overflow-safe input validation: int(float("inf")) raises OverflowError
    # and garbage types must not escape raw from settle (it is called from
    # exception handlers and finally blocks that mask the original error).
    if isinstance(actual_tokens, bool) or not isinstance(actual_tokens, (int, float)):
        raise RouterBudgetError("Некорректные токены запроса в бюджете Router.")
    try:
        tokens_value = int(actual_tokens)
    except (OverflowError, ValueError):
        raise RouterBudgetError("Некорректные токены запроса в бюджете Router.") from None
    if tokens_value < 0:
        return
    if tokens_value > MAX_COUNTER_VALUE:
        raise RouterBudgetError("Некорректные токены запроса в бюджете Router.")
    attempts = max(1, min(_coerce_count(actual_attempts, "actual_attempts"), max_attempts))
    consumed = max(1, tokens_value) + max(0, attempts - 1) * per_attempt
    stream, data = _locked_state()
    saved = False
    try:
        record = data.get("days", {}).get(ticket["day"])
        if not isinstance(record, dict):
            raise RouterBudgetError("Запись бюджета Router исчезла до завершения запроса.")
        # Persist the finalized ticket id so a re-loaded copy of the ticket
        # can never release() the already-settled reservation again.
        ticket_id = ticket.get("ticket_id")
        if isinstance(ticket_id, str) and 0 < len(ticket_id) <= 64:
            released_ids = record.get("released_ids")
            if not isinstance(released_ids, list):
                released_ids = []
            released_ids = [item for item in released_ids if isinstance(item, str)]
            if ticket_id not in released_ids:
                released_ids.append(ticket_id)
            record["released_ids"] = released_ids[-64:]
        record["tokens"] = max(0, _coerce_count(record.get("tokens", 0), "tokens") - reserved + consumed)
        record["requests"] = max(0, _coerce_count(record.get("requests", 0), "requests") - max_attempts + attempts)
        _save_and_unlock(stream, data)
        saved = True
        ticket["adjusted"] = True
    finally:
        if not saved:
            _release_lock_quietly(stream)


def release_router_budget(ticket: dict, reason: str = "not_sent") -> None:
    """Release a reservation when no provider call was actually attempted.

    Every exit after ``_locked_state()`` goes through the ``finally`` block
    below, so a missing day record, a non-dictionary day record, corrupted
    counters or a serialization failure can never leave the flock held.

    Repeated releases are idempotent: the in-memory ``adjusted`` marker stops
    same-object repeats and the persisted ``released_ids`` list (written for
    tickets that carry a ``ticket_id``) stops repeats through re-loaded or
    copied tickets, so accounting is subtracted at most once per reservation.
    """
    if not isinstance(ticket, dict) or not isinstance(ticket.get("day"), str):
        raise ValueError("Некорректный ticket бюджета Router.")
    if ticket.get("adjusted") is True:
        return  # already released/settled: never subtract twice
    reserved = _coerce_count(ticket.get("reserved_tokens", 0), "reserved_tokens")
    max_attempts = _coerce_count(ticket.get("reserved_attempts", 0), "reserved_attempts")
    if reserved <= 0 or max_attempts <= 0:
        return
    ticket_id = ticket.get("ticket_id")
    if not isinstance(ticket_id, str) or not (0 < len(ticket_id) <= 64):
        ticket_id = None
    stream, data = _locked_state()
    saved = False
    try:
        record = data.get("days", {}).get(ticket["day"])
        if isinstance(record, dict):
            released_ids = record.get("released_ids")
            if not isinstance(released_ids, list):
                released_ids = []
            released_ids = [item for item in released_ids if isinstance(item, str)]
            if ticket_id is None or ticket_id not in released_ids:
                record["tokens"] = max(0, _coerce_count(record.get("tokens", 0), "tokens") - reserved)
                record["requests"] = max(0, _coerce_count(record.get("requests", 0), "requests") - max_attempts)
                if ticket_id is not None:
                    released_ids.append(ticket_id)
                    record["released_ids"] = released_ids[-64:]
                _save_and_unlock(stream, data)
                saved = True
            ticket["adjusted"] = True
        # Missing or non-dictionary day record: nothing to adjust — fall
        # through so the finally block releases the lock (no bare return
        # while the lock is held).
    finally:
        if not saved:
            _release_lock_quietly(stream)


def router_budget_status() -> str:
    day = datetime.now(timezone.utc).date().isoformat()
    stream, data = _locked_state()
    try:
        record = data.get("days", {}).get(day, {"requests": 0, "tokens": 0})
        requests = _coerce_count(record.get("requests", 0), "requests")
        tokens = _coerce_count(record.get("tokens", 0), "tokens")
        return (
            f"Попытки: {requests}/{MAX_DAILY_REQUESTS}; "
            f"локальная оценка токенов: {tokens}/{MAX_DAILY_TOKENS}. "
            "Это внутренний предохранитель AI Team, не остаток квоты провайдера."
        )
    finally:
        _release_lock_quietly(stream)
