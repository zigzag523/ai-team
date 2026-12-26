"""Persistent pause state and per-role execution statistics for AI Team."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback (single-process lock)
    fcntl = None  # type: ignore[assignment]

AGENT_ROLES = ("general", "planner", "coder", "reviewer", "tester")
AGENT_LABELS = {
    "general": "General",
    "planner": "Planner",
    "coder": "Coder",
    "reviewer": "Reviewer",
    "tester": "Tester",
}
AGENT_DESCRIPTIONS = {
    "general": "Общие ответы и координация.",
    "planner": "Создание плана задачи через разрешённый Router.",
    "coder": "Подготовка diff, выполнение и применение изменений.",
    "reviewer": "Независимое ревью результата.",
    "tester": "Проверки и тестирование проекта.",
}
AGENT_STAGE_MAP = {"plan": "planner", "execute": "coder", "review": "reviewer"}
STATE_SCHEMA_VERSION = 1
_MAX_STATE_BYTES = 128 * 1024
_LOCK = threading.RLock()


@contextmanager
def _state_lock(path: Path) -> Iterator[None]:
    """Serialize cross-process read-modify-write of the agent state file.

    A threading lock only protects threads inside one process.  The Telegram
    controller and a local worker can both update the same counters concurrently;
    without an inter-process lock the second read-modify-write loses the first
    update (both read the same old value and the last writer wins).
    """
    if fcntl is None:  # pragma: no cover - non-POSIX fallback
        with _LOCK:
            yield
        return
    lock_path = path.with_name(path.name + ".lock")
    parent = lock_path.parent
    if parent.is_symlink():
        raise RuntimeError("Небезопасный путь состояния агентов.")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink():
        raise RuntimeError("Небезопасный путь состояния агентов.")
    os.chmod(parent, 0o700)
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def agent_state_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / "agent-state.json"


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "agents": {
            role: {
                "paused": False,
                "paused_at": None,
                "pause_reason": "",
                "successes": 0,
                "failures": 0,
                "last_result_at": None,
                "last_error": "",
            }
            for role in AGENT_ROLES
        },
    }


def _validate_role(role: str) -> str:
    if role not in AGENT_ROLES:
        raise ValueError(f"Неизвестная роль агента: {role}")
    return role


def load_agent_state() -> dict[str, Any]:
    path = agent_state_path()
    if (path.is_symlink() or path.parent.is_symlink()
            or path.parent.parent.is_symlink()):
        raise RuntimeError("Файл состояния агентов или каталог не должен быть symlink.")
    if not path.exists():
        return _empty_state()
    if not path.is_file() or path.stat().st_size > _MAX_STATE_BYTES:
        raise RuntimeError("Файл состояния агентов недоступен или слишком большой.")
    if os.name == "posix" and (path.stat().st_mode & 0o077):
        raise RuntimeError("Небезопасные права agent-state.json. Требуются права 600.")
    if os.name == "posix" and (path.parent.stat().st_mode & 0o077):
        raise RuntimeError("Небезопасные права каталога состояния агентов. Требуются права 700.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RuntimeError("Файл состояния агентов повреждён.") from None
    if not isinstance(data, dict) or data.get("schema_version") != STATE_SCHEMA_VERSION:
        raise RuntimeError("Неизвестная схема состояния агентов.")
    raw_agents = data.get("agents")
    if not isinstance(raw_agents, dict):
        raise RuntimeError("Некорректный список агентов в файле состояния.")
    result = _empty_state()
    for role in AGENT_ROLES:
        raw = raw_agents.get(role, {})
        if not isinstance(raw, dict):
            raise RuntimeError(f"Некорректное состояние агента {role}.")
        paused = raw.get("paused", False)
        successes = raw.get("successes", 0)
        failures = raw.get("failures", 0)
        if not isinstance(paused, bool):
            raise RuntimeError(f"Некорректный флаг паузы агента {role}.")
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0
               for value in (successes, failures)):
            raise RuntimeError(f"Некорректная статистика агента {role}.")
        result["agents"][role].update({
            "paused": paused,
            "paused_at": raw.get("paused_at") if isinstance(raw.get("paused_at"), str) else None,
            "pause_reason": str(raw.get("pause_reason") or "")[:240],
            "successes": successes,
            "failures": failures,
            "last_result_at": raw.get("last_result_at") if isinstance(raw.get("last_result_at"), str) else None,
            "last_error": str(raw.get("last_error") or "")[:500],
        })
    return result


def save_agent_state(state: dict[str, Any]) -> None:
    # Validate by round-tripping through the same schema before writing.
    if not isinstance(state, dict) or state.get("schema_version") != STATE_SCHEMA_VERSION:
        raise RuntimeError("Отказ сохранения неизвестной схемы состояния агентов.")
    path = agent_state_path()
    if (path.parent.is_symlink() or path.is_symlink()
            or path.parent.parent.is_symlink()):
        raise RuntimeError("Небезопасный путь состояния агентов.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if (path.parent.is_symlink() or path.is_symlink()
            or path.parent.parent.is_symlink()):
        raise RuntimeError("Небезопасный путь состояния агентов.")
    os.chmod(path.parent, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=".agent-state-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def set_agent_paused(role: str, paused: bool, reason: str = "") -> dict[str, Any]:
    _validate_role(role)
    if not isinstance(paused, bool):
        raise ValueError("Параметр paused должен быть bool.")
    with _state_lock(agent_state_path()):
        state = load_agent_state()
        agent = state["agents"][role]
        agent["paused"] = paused
        agent["paused_at"] = datetime.now(timezone.utc).isoformat() if paused else None
        agent["pause_reason"] = str(reason or "")[:240] if paused else ""
        save_agent_state(state)
        return dict(agent)


def is_agent_paused(role: str) -> bool:
    _validate_role(role)
    with _LOCK:
        return bool(load_agent_state()["agents"][role]["paused"])


def record_agent_result(role: str, success: bool, error: str = "") -> dict[str, Any]:
    _validate_role(role)
    with _state_lock(agent_state_path()):
        state = load_agent_state()
        agent = state["agents"][role]
        key = "successes" if success else "failures"
        agent[key] += 1
        agent["last_result_at"] = datetime.now(timezone.utc).isoformat()
        agent["last_error"] = "" if success else str(error or "Операция завершилась с ошибкой.")[:500]
        save_agent_state(state)
        return dict(agent)


def active_task_for_role(items: list[dict[str, Any]], role: str) -> dict[str, Any] | None:
    _validate_role(role)
    for item in items:
        status = str(item.get("status", ""))
        stage = item.get("active_stage")
        if status in {"planning", "executing", "reviewing"} and not stage:
            stage = {"planning": "plan", "executing": "execute", "reviewing": "review"}.get(status)
        if status in {"interrupted", "quota_paused", "router_paused"}:
            stage = item.get("pause_stage") or item.get("interrupted_stage") or stage
        if AGENT_STAGE_MAP.get(str(stage)) == role:
            return item
    return None


def agent_summary(role: str) -> dict[str, Any]:
    _validate_role(role)
    data = load_agent_state()["agents"][role]
    return {
        "role": role,
        "label": AGENT_LABELS[role],
        "description": AGENT_DESCRIPTIONS[role],
        **data,
    }


def list_agent_summaries() -> list[dict[str, Any]]:
    return [agent_summary(role) for role in AGENT_ROLES]
