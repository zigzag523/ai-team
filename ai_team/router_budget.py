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

Terminal-state idempotence: a ticket reaches exactly ONE terminal state —
successful settle, failed settle (``actual_tokens=None``/negative, full
reservation retained) or release — and every later settle/release attempt
with the same ticket, a copy of it, or a re-loaded ticket after a process
restart is a no-op. The check-and-mark happens under the same flock that
updates the counters and is persisted in the same atomic save
(``finalized_ids`` per day record; the legacy ``released_ids`` key written
by the previous version is honoured on load and migrated). Tickets issued
by ``reserve_router_budget`` always carry a ``ticket_id``; hand-made tickets
without one get only same-object idempotence (the in-memory ``adjusted``
marker) — cross-copy deduplication is impossible without a persistent id
and is not promised for them. A release whose day record has vanished
while the ticket was in flight persists a zero-counter tombstone carrying
the finalized ``ticket_id`` (the same mechanism as a failed settlement),
so a stale copy can never subtract a reservation created later under the
same UTC day; a non-dictionary day record instead fails closed with
``RouterBudgetError``, the file preserved byte-for-byte for manual
recovery by the operator (see ``release_router_budget``).

The primary financial ledger is ``llm_router.BudgetLedger``; this module is an
additional per-day request/token guardrail on top of it and must never weaken
those protections.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MAX_DAILY_REQUESTS = 30
MAX_DAILY_TOKENS = 30_000
MAX_COUNTER_VALUE = 10**15
MAX_TICKET_ID_LENGTH = 64
# Finalized ticket ids are remembered per day record for as long as that
# record is retained (the rolling 7-day window in reserve()). The cap is a
# fail-closed bound, never a silent truncation: legitimate traffic can
# finalize at most a few dozen tickets per day under the daily limits, and
# 256 ids/day * 7 days stays well inside the 128 KiB ledger size limit.
MAX_FINALIZED_IDS_PER_DAY = 256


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


def _valid_ticket_id(value: Any) -> str | None:
    """A usable persistent ticket id, or None for hand-made/legacy tickets."""
    if isinstance(value, str) and 0 < len(value) <= MAX_TICKET_ID_LENGTH:
        return value
    return None


def _ticket_day(ticket: Any) -> str:
    """Validate the ticket shape and its ISO day before any ledger access."""
    if not isinstance(ticket, dict) or not isinstance(ticket.get("day"), str):
        raise ValueError("Некорректный ticket бюджета Router.")
    day = ticket["day"]
    try:
        parsed = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise ValueError("Некорректный ticket бюджета Router.") from None
    if parsed.strftime("%Y-%m-%d") != day:
        raise ValueError("Некорректный ticket бюджета Router.")
    return day


def _finalized_ids(record: dict) -> list[str]:
    """Terminal ticket ids for one day record (new + legacy keys, in order).

    A non-list ``finalized_ids``/``released_ids`` field means the persisted
    dedupe state is corrupt: fail closed instead of silently forgetting
    every finalized ticket (which would let a stale copy adjust twice).
    """
    ids: list[str] = []
    for field in ("finalized_ids", "released_ids"):
        if field not in record:
            continue
        raw = record[field]
        if not isinstance(raw, list):
            raise _corrupt(field)
        for item in raw:
            if isinstance(item, str) and 0 < len(item) <= MAX_TICKET_ID_LENGTH and item not in ids:
                ids.append(item)
    return ids


def _append_finalized(record: dict, ticket_id: str) -> list[str]:
    """Mark ``ticket_id`` terminal in ``record`` (in memory; caller saves).

    Migrates the legacy ``released_ids`` key into ``finalized_ids`` and
    removes it. Raises fail-closed when the per-day cap is reached — needed
    ids are never silently truncated away while the day record lives.
    """
    ids = _finalized_ids(record)
    if ticket_id not in ids:
        if len(ids) >= MAX_FINALIZED_IDS_PER_DAY:
            raise RouterBudgetError(
                f"Превышен лимит завершённых билетов бюджета Router за день "
                f"({MAX_FINALIZED_IDS_PER_DAY}); операция отменена fail-closed.")
        ids.append(ticket_id)
    record["finalized_ids"] = ids
    record.pop("released_ids", None)
    return ids


def _prune_days(data: dict) -> None:
    """Keep a small rolling history (newest 7 days), as reserve() always did.

    Finalized ids live inside their day record, so pruning a day also drops
    its ids — at that point no counter mutation against the ticket is
    possible anymore against a current-day record (a successful settle
    finds no record and fails closed; a release with a valid ticket_id
    recreates only a zero-counter tombstone for that same day, which a
    same-day reservation then preserves), which is exactly the lifetime
    the ids need to cover.
    """
    days = data.get("days")
    if isinstance(days, dict):
        for old_day in sorted(days)[:-7]:
            days.pop(old_day, None)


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
        _prune_days(data)
        _save_and_unlock(stream, data)
        saved = True
        return {
            "day": day,
            "ticket_id": f"{os.getpid()}-{time.time_ns()}-{secrets.token_hex(6)}",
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


def _finalize_failed_settlement(ticket: dict, day: str, ticket_id: str | None) -> None:
    """Terminal failure settlement: keep the full reservation, persist the mark.

    The counters are deliberately NOT changed (a failed or interrupted
    provider request may have consumed unknown usage), but the ticket_id is
    recorded under the flock in the same atomic save, so a later
    ``release_router_budget`` with a copy of this ticket cannot un-charge
    the failed request. The in-memory ``adjusted`` marker is set only after
    the save succeeds; if saving fails the exception propagates and the
    ticket stays non-terminal (a retry may still finalize it exactly once).
    Tickets without a valid ``ticket_id`` can only be marked in memory.
    """
    if ticket_id is None:
        ticket["adjusted"] = True
        return
    stream, data = _locked_state()
    saved = False
    try:
        record = data.get("days", {}).get(day)
        if record is None:
            # The day record vanished (manual deletion / pruning) while the
            # request was in flight. Recreate a zero stub carrying the
            # finalized id so a stale copy cannot subtract a reservation
            # created later under the same day.
            record = {"requests": 0, "tokens": 0}
            data["days"][day] = record
            _append_finalized(record, ticket_id)
            _prune_days(data)
            _save_and_unlock(stream, data)
            saved = True
        elif not isinstance(record, dict):
            raise RouterBudgetError("Неверная запись дневного бюджета Router.")
        elif ticket_id in _finalized_ids(record):
            ticket["adjusted"] = True
            return  # already terminal: finally block releases the flock
        else:
            _append_finalized(record, ticket_id)
            _save_and_unlock(stream, data)
            saved = True
        ticket["adjusted"] = True
    finally:
        if not saved:
            _release_lock_quietly(stream)


def settle_router_budget(ticket: dict, actual_tokens: int | None, actual_attempts: int) -> None:
    """Adjust a successful call; failures intentionally retain the full reservation.

    Idempotent: the first terminal transition (this settle, a failed settle
    with ``actual_tokens=None``/negative, or a release) wins; any later
    settle/release with the same ticket or a copy of it — in this process,
    another process, or after a restart — leaves the persisted counters
    untouched. The already-finalized check, the counter adjustment and the
    ``finalized_ids`` append happen in one locked section and one atomic
    save, so concurrent finalizers cannot double-adjust.
    """
    day = _ticket_day(ticket)
    if ticket.get("adjusted") is True:
        return  # already settled/released once: never adjust the same ticket twice
    reserved = _coerce_count(ticket.get("reserved_tokens", 0), "reserved_tokens")
    max_attempts = _coerce_count(ticket.get("reserved_attempts", 0), "reserved_attempts")
    per_attempt = _coerce_count(ticket.get("per_attempt_tokens", 0), "per_attempt_tokens")
    ticket_id = _valid_ticket_id(ticket.get("ticket_id"))
    if actual_tokens is None:
        _finalize_failed_settlement(ticket, day, ticket_id)
        return
    # Overflow-safe input validation: int(float("inf")) raises OverflowError
    # and garbage types must not escape raw from settle (it is called from
    # exception handlers and finally blocks that mask the original error).
    # Invalid input raises BEFORE any finalization, so the ticket remains
    # settleable with correct data.
    if isinstance(actual_tokens, bool) or not isinstance(actual_tokens, (int, float)):
        raise RouterBudgetError("Некорректные токены запроса в бюджете Router.")
    try:
        tokens_value = int(actual_tokens)
    except (OverflowError, ValueError):
        raise RouterBudgetError("Некорректные токены запроса в бюджете Router.") from None
    if tokens_value < 0:
        # Corrupt usage data: fail conservatively like a failed request —
        # keep the full reservation and finalize terminally, never raise
        # from what callers invoke in finally/except paths.
        _finalize_failed_settlement(ticket, day, ticket_id)
        return
    if tokens_value > MAX_COUNTER_VALUE:
        raise RouterBudgetError("Некорректные токены запроса в бюджете Router.")
    attempts = max(1, min(_coerce_count(actual_attempts, "actual_attempts"), max_attempts))
    consumed = max(1, tokens_value) + max(0, attempts - 1) * per_attempt
    stream, data = _locked_state()
    saved = False
    try:
        record = data.get("days", {}).get(day)
        if not isinstance(record, dict):
            raise RouterBudgetError("Запись бюджета Router исчезла до завершения запроса.")
        if ticket_id is not None and ticket_id in _finalized_ids(record):
            # Already terminal (settled/released/failed, possibly by another
            # process or before a restart): never adjust counters twice.
            ticket["adjusted"] = True
            return  # finally block releases the flock; file untouched
        # Validate both counters BEFORE mutating anything.
        tokens_now = _coerce_count(record.get("tokens", 0), "tokens")
        requests_now = _coerce_count(record.get("requests", 0), "requests")
        if ticket_id is not None:
            _append_finalized(record, ticket_id)
        record["tokens"] = max(0, tokens_now - reserved + consumed)
        record["requests"] = max(0, requests_now - max_attempts + attempts)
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

    Idempotent and terminal-aware: releasing is a terminal transition, so
    it is a no-op after a successful settle, after a failed settle
    (``actual_tokens=None`` — the retained reservation stays charged), and
    after an earlier release. The already-finalized check, the subtraction
    and the ``finalized_ids`` append happen in one locked section and one
    atomic save. Tickets without a valid ``ticket_id`` keep only the
    same-object ``adjusted`` protection (see module docstring).

    Missing day record: when the record for the ticket's day has vanished
    (manual deletion of that day entry while preserving the JSON schema)
    and the ticket carries a valid persistent ``ticket_id``, release
    persists a zero-counter tombstone record carrying the finalized id —
    the same mechanism ``_finalize_failed_settlement`` uses — under the
    same flock and atomic save, and only then marks the in-memory ticket.
    A later reservation on that day preserves the finalized id, so a stale
    copy of this ticket can never subtract the later reservation's
    counters. Without persisting this marker, the first release would be
    silently forgotten and a copied stale ticket could subtract a
    reservation created afterwards under the same day. Tickets without a
    valid ``ticket_id`` cannot be tombstoned (there is no persistent id to
    store) and get only the same-object in-memory marker, mirroring
    ``_finalize_failed_settlement``.

    Non-dictionary day record: fail closed. ``RouterBudgetError`` is
    raised, the ticket is NOT marked released, no successful release is
    reported, and the original file is preserved byte-for-byte (no
    overwrite, no silent repair). Recovery is manual and deliberate: the
    operator must back up the ledger and repair or remove the corrupt day
    record before any budget operation on that day can proceed — the code
    never guesses counters or finalized ids for a corrupt record, because
    silently resetting them would reopen exactly the replay / double-spend
    holes the finalized-id tombstones exist to close.
    """
    day = _ticket_day(ticket)
    if ticket.get("adjusted") is True:
        return  # already released/settled: never subtract twice
    reserved = _coerce_count(ticket.get("reserved_tokens", 0), "reserved_tokens")
    max_attempts = _coerce_count(ticket.get("reserved_attempts", 0), "reserved_attempts")
    if reserved <= 0 or max_attempts <= 0:
        return
    ticket_id = _valid_ticket_id(ticket.get("ticket_id"))
    stream, data = _locked_state()
    saved = False
    try:
        days = data.get("days", {})
        if not isinstance(days, dict):
            raise RouterBudgetError("Неподдерживаемый формат бюджета Router.")
        # ``day not in days`` (not ``record is None``): an explicit JSON null
        # day record EXISTS but is not a dictionary and must fail closed
        # below, not be mistaken for a missing record and overwritten.
        if day not in days:
            # Day record vanished while the request was in flight. Persist
            # a zero-counter tombstone carrying the finalized id (mirrors
            # _finalize_failed_settlement) so a stale copy cannot subtract
            # a reservation created later under the same day. The in-memory
            # marker is set only after the atomic save succeeds.
            if ticket_id is None:
                ticket["adjusted"] = True
                return  # no persistent id to save: finally releases the flock
            record = {"requests": 0, "tokens": 0}
            data["days"][day] = record
            _append_finalized(record, ticket_id)
            _prune_days(data)
            _save_and_unlock(stream, data)
            saved = True
            ticket["adjusted"] = True
        elif not isinstance(days[day], dict):
            # Corrupt day record: fail closed, never silently repair. The
            # finally block releases the flock; nothing is saved, so the
            # original file stays byte-for-byte intact for manual recovery.
            raise RouterBudgetError(
                "Неверная запись дневного бюджета Router; файл не изменён, "
                "требуется ручное восстановление записи дня.")
        elif ticket_id is not None and ticket_id in _finalized_ids(days[day]):
            ticket["adjusted"] = True
            return  # already terminal: finally releases the flock
        else:
            record = days[day]
            # Validate both counters BEFORE mutating anything.
            tokens_now = _coerce_count(record.get("tokens", 0), "tokens")
            requests_now = _coerce_count(record.get("requests", 0), "requests")
            if ticket_id is not None:
                _append_finalized(record, ticket_id)
            record["tokens"] = max(0, tokens_now - reserved)
            record["requests"] = max(0, requests_now - max_attempts)
            _save_and_unlock(stream, data)
            saved = True
            ticket["adjusted"] = True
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
