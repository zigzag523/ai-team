"""Conservative local daily budget for AI Team calls through the text Router.

This is an additional guardrail, not a provider-quota meter. Failed or interrupted
requests are charged at their reserved maximum because provider usage may be unknown.

Accounting invariants (fail closed):

* only finite, non-bool integers >= 1 are accepted as reservation inputs;
* a ticket may be settled or released at most once (the ticket state is stored
  in the same locked ledger record), so repeated calls cannot move the budget
  twice or erase another in-flight reservation;
* ``release_router_budget`` requires an explicit ``not_sent=True`` proof: the
  caller may only release a reservation when it can prove no provider request
  was sent;
* corrupt or non-finite stored state raises ``RouterBudgetError`` instead of
  resetting the daily counters.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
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

# Hard sanity ceilings: a single reservation/ticket can never claim more than
# this, even when the daily limit is disabled. This rejects overflow-style or
# corrupted "over-limit" amounts instead of persisting them.
MAX_TICKET_TOKENS = 1_000_000_000
MAX_TICKET_ATTEMPTS = 1_000
MAX_TICKET_HISTORY = 2_000

_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TICKET_STATES = frozenset({"reserved", "settled", "released"})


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


def _strict_int(value: Any, name: str, *, minimum: int = 0,
                maximum: int | None = None) -> int:
    """Accept only finite, non-bool integers within bounds."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} должно быть целым числом.")
    if value < minimum:
        raise ValueError(f"{name} должно быть >= {minimum}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{name} должно быть <= {maximum}.")
    return value


def _reject_constant(value: str) -> None:
    raise RouterBudgetError("Файл бюджета Router содержит недопустимое число.")


def _validated_day(name: str, record: Any) -> dict[str, Any]:
    if not isinstance(name, str) or not _DAY_RE.fullmatch(name):
        raise RouterBudgetError("Неподдерживаемый формат дня бюджета Router.")
    if not isinstance(record, dict):
        raise RouterBudgetError("Неверная запись дневного бюджета Router.")
    for field in ("requests", "tokens"):
        value = record.get(field, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RouterBudgetError("Повреждена запись дневного бюджета Router.")
    tickets = record.get("tickets", {})
    if not isinstance(tickets, dict):
        raise RouterBudgetError("Повреждён список заявок бюджета Router.")
    for ticket_id, state in tickets.items():
        if not isinstance(ticket_id, str) or state not in _TICKET_STATES:
            raise RouterBudgetError("Повреждено состояние заявки бюджета Router.")
    return record


def _validate_state(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("days"), dict):
        raise RouterBudgetError("Неподдерживаемый формат бюджета Router.")
    for name, record in data["days"].items():
        _validated_day(name, record)
    return data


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
            data: dict[str, Any] = {"schema_version": 1, "days": {}}
        else:
            if data_path.stat().st_size > 128 * 1024:
                raise RouterBudgetError("Файл бюджета Router слишком большой.")
            try:
                data = json.loads(
                    data_path.read_text(encoding="utf-8"),
                    parse_constant=_reject_constant,
                )
            except RouterBudgetError:
                raise
            except (OSError, json.JSONDecodeError):
                raise RouterBudgetError("Файл бюджета Router повреждён; лимит не сброшен автоматически.") from None
            _validate_state(data)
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


def _day_record(days: dict, day: str, *, create: bool) -> dict[str, Any] | None:
    record = days.get(day)
    if record is None:
        if not create:
            return None
        record = {"requests": 0, "tokens": 0, "tickets": {}}
        days[day] = record
    record = _validated_day(day, record)
    record.setdefault("tickets", {})
    return record


def _validated_ticket(ticket: dict) -> tuple[str, str, int, int, int]:
    if not isinstance(ticket, dict) or not isinstance(ticket.get("day"), str):
        raise ValueError("Некорректный ticket бюджета Router.")
    ticket_id = ticket.get("id")
    if not isinstance(ticket_id, str) or not re.fullmatch(r"[0-9a-f]{16,64}", ticket_id):
        raise ValueError("Ticket бюджета Router без корректного id.")
    day = ticket["day"]
    if not _DAY_RE.fullmatch(day):
        raise ValueError("Некорректный день ticket бюджета Router.")
    reserved = _strict_int(ticket.get("reserved_tokens"), "reserved_tokens",
                           minimum=0, maximum=MAX_TICKET_TOKENS)
    per_attempt = _strict_int(ticket.get("per_attempt_tokens"), "per_attempt_tokens",
                              minimum=0, maximum=MAX_TICKET_TOKENS)
    attempts = _strict_int(ticket.get("reserved_attempts"), "reserved_attempts",
                           minimum=1, maximum=MAX_TICKET_ATTEMPTS)
    if reserved != per_attempt * attempts:
        raise ValueError("Ticket бюджета Router не согласован.")
    return ticket_id, day, reserved, per_attempt, attempts


def reserve_router_budget(prompt_tokens: int, output_tokens: int, max_attempts: int) -> dict:
    prompt = _strict_int(prompt_tokens, "prompt_tokens", minimum=1, maximum=MAX_TICKET_TOKENS)
    output = _strict_int(output_tokens, "output_tokens", minimum=1, maximum=MAX_TICKET_TOKENS)
    attempts = _strict_int(max_attempts, "max_attempts", minimum=1, maximum=MAX_TICKET_ATTEMPTS)
    reserved_tokens = (prompt + output) * attempts
    if reserved_tokens > MAX_TICKET_TOKENS:
        raise ValueError("Резервирование бюджета Router превышает допустимый предел.")
    # Invalid limit configuration fails closed before any state is touched.
    request_limit, token_limit = _daily_limits()
    day = datetime.now(timezone.utc).date().isoformat()
    stream, data = _locked_state()
    try:
        days = data["days"]
        today = _day_record(days, day, create=True)
        assert today is not None
        requests = today["requests"]
        tokens = today["tokens"]
        if request_limit and requests + attempts > request_limit:
            raise RouterBudgetError(
                f"Достигнут локальный лимит AI Team Router: {request_limit} попыток в сутки "
                f"(настройка {MAX_DAILY_REQUESTS_ENV})."
            )
        if token_limit and tokens + reserved_tokens > token_limit:
            raise RouterBudgetError(
                f"Достигнут локальный лимит AI Team Router: {token_limit} токенов в сутки "
                f"(настройка {MAX_DAILY_TOKENS_ENV})."
            )
        ticket_id = secrets.token_hex(16)
        tickets = today.setdefault("tickets", {})
        tickets[ticket_id] = "reserved"
        while len(tickets) > MAX_TICKET_HISTORY:
            tickets.pop(next(iter(tickets)))
        today["requests"] = requests + attempts
        today["tokens"] = tokens + reserved_tokens
        # Keep a small rolling history, not an unbounded ledger.
        for old_day in sorted(days)[:-7]:
            if old_day != day:
                days.pop(old_day, None)
        _save_and_unlock(stream, data)
        return {
            "id": ticket_id,
            "day": day,
            "reserved_tokens": reserved_tokens,
            "per_attempt_tokens": prompt + output,
            "reserved_attempts": attempts,
            "state": "reserved",
        }
    except Exception:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
        except Exception:
            pass
        raise


def settle_router_budget(ticket: dict, actual_tokens: int | None, actual_attempts: int) -> None:
    """Adjust a successful call; failures intentionally retain the full reservation.

    ``actual_tokens=None`` means the real usage is unknown: the full reservation
    stays charged and the ticket is closed, so a later call cannot release it.
    A ticket is settled at most once; repeated calls are no-ops.
    """
    ticket_id, day, reserved, per_attempt, max_attempts = _validated_ticket(ticket)
    if actual_tokens is not None:
        actual_tokens = _strict_int(actual_tokens, "actual_tokens",
                                    minimum=0, maximum=MAX_TICKET_TOKENS)
    attempts = _strict_int(actual_attempts, "actual_attempts",
                           minimum=1, maximum=MAX_TICKET_ATTEMPTS)
    attempts = min(attempts, max_attempts)
    stream, data = _locked_state()
    try:
        record = _day_record(data.get("days", {}), day, create=False)
        if record is None:
            raise RouterBudgetError("Запись бюджета Router исчезла до завершения запроса.")
        tickets = record.setdefault("tickets", {})
        if tickets.get(ticket_id) != "reserved":
            # Already settled/released, or the ticket state is unknown after
            # pruning/restore: never move the budget a second time.
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
            return
        if actual_tokens is not None:
            consumed = max(1, actual_tokens) + max(0, attempts - 1) * per_attempt
            record["tokens"] = max(0, record["tokens"] - reserved + consumed)
            record["requests"] = max(0, record["requests"] - max_attempts + attempts)
        tickets[ticket_id] = "settled"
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
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 80:
        raise ValueError("reason должен быть непустой строкой до 80 символов.")
    ticket_id, day, reserved, _per_attempt, max_attempts = _validated_ticket(ticket)
    if reserved <= 0:
        return
    stream, data = _locked_state()
    try:
        record = _day_record(data.get("days", {}), day, create=False)
        if record is None:
            return
        tickets = record.setdefault("tickets", {})
        if tickets.get(ticket_id) != "reserved":
            return
        record["tokens"] = max(0, record["tokens"] - reserved)
        record["requests"] = max(0, record["requests"] - max_attempts)
        tickets[ticket_id] = "released"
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
        record = _day_record(data.get("days", {}), day, create=False)
        requests = int(record["requests"]) if record else 0
        tokens = int(record["tokens"]) if record else 0
        return (
            f"Попытки: {requests}/{request_label}; "
            f"локальная оценка токенов: {tokens}/{token_label}. "
            "Это локальная статистика AI Team, не остаток квоты провайдера."
        )
    finally:
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
