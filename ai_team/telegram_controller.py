#!/usr/bin/env python3
"""Private Telegram control panel for AI Team Orchestrator v2.3.

Uses only the Python standard library and the existing AI Team CLI.  The bot is
intentionally a separate Telegram bot/token, isolated from other bot sessions.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_team.agent_registry import (
    AGENT_ROLES, AGENT_LABELS, AGENT_STAGE_MAP,
    set_agent_paused, list_agent_summaries, agent_summary,
    record_agent_result, is_agent_paused, active_task_for_role,
)
from ai_team.stats import format_task_stats
from ai_team.task_store import TaskConflictError, TaskStore
from ai_team.task_store import TaskStoreError  # noqa: F401 — module-level re-export used by callers/tests
from ai_team.runtime_monitor import RuntimeMonitor, event_metrics, format_duration
from ai_team.router_policy import PAID_PROVIDERS, load_policy
from ai_team.supervision import collect_autonomy_status, write_heartbeat
from ai_team.supervisor import format_autonomy_report, supervisor_log_path

TEAM_ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "AI Team Control"
SCHEMA_VERSION = 1
MAX_TELEGRAM_TEXT = 3900
TASK_ID_RE = re.compile(r"^[a-f0-9]{10}$")
JOB_ID_RE = re.compile(r"^[a-f0-9]{16}$")
JOB_SCHEMA_VERSION = 1
MAX_QUEUE_RECORDS = 100
MAX_TASK_CONFIRMATIONS = 200
MAX_PENDING_JOBS = 50
INBOX_SCHEMA_VERSION = 1
INBOX_STATUSES = frozenset({"received", "queued", "processed", "failed", "interrupted"})
INBOX_MAX_RECORDS = 200
MAX_QUEUED_PLAN_CHARS = 50_000
TASK_PAGE_SIZE = 8
TASK_FILTER_STATUSES = {
    "all": None,
    "active": frozenset({"created", "planning", "executing", "reviewing"}),
    "action": frozenset({
        "planned", "patch_ready", "executed", "changes_required", "review_incomplete",
        "interrupted", "quota_paused", "router_paused", "plan_failed",
        "execution_failed", "review_failed",
    }),
    "finished": frozenset({"reviewed", "cancelled"}),
}
MODEL_ROLE_LABELS = {
    "general": "General", "planner": "Planner", "coder": "Coder",
    "reviewer": "Reviewer", "tester": "Tester",
}

# Commands advertised via Telegram setMyCommands. Every entry must have a real
# handler in handle_message; tests dispatch each command to keep the menu and
# the handlers in sync.
BOT_COMMANDS: list[tuple[str, str]] = [
    ("start", "Открыть панель управления"),
    ("help", "Список команд и краткая справка"),
    ("dashboard", "Реальное состояние автономной системы"),
    ("events", "История событий проекта"),
    ("autonomy", "Состояние Supervisor и Dispatcher AUTONOMY 3.0"),
    ("status", "Сводка AI Team"),
    ("supervisor", "Состояние автономной системы (Supervisor/Dispatcher)"),
    ("tasks", "Список задач с фильтрами"),
    ("list", "Алиас /tasks — список задач"),
    ("models", "Модели и API: allow-list маршруты"),
    ("search", "Поиск задачи по тексту, ID или ошибке"),
    ("agents", "Состояние и управление агентами"),
    ("stats", "Статистика AI Team"),
    ("queue", "Очередь операций"),
    ("routes", "Маршруты Router"),
    ("routercheck", "Локальная диагностика Router"),
    ("quota", "Квота Codex"),
    ("doctor", "Диагностика установки"),
    ("new", "Создать задачу через Router"),
    ("cancel", "Отменить ввод задачи"),
]
TASK_FILTER_LABELS = {
    "all": "Все",
    "active": "Активные",
    "action": "Нужна реакция",
    "finished": "Завершённые",
}
TASK_PAUSABLE_STATUSES = frozenset({
    "planning", "planned", "executing", "executed", "reviewing", "reviewed",
})
TASK_ACTIVE_STATUSES = frozenset({"planning", "executing", "reviewing"})
TASK_RETRYABLE_STATUSES = {
    "plan_failed": "planner",
    "execution_failed": "coder",
    "review_failed": "reviewer",
}
TASK_LOG_SECTIONS = {
    "history": "История",
    "plan": "Планировщик",
    "execution": "Исполнитель",
    "review": "Ревьюер",
    "error": "Ошибки",
}
TASK_LOG_PAGE_CHARS = 2600
TASK_CANCELLABLE_STATUSES = frozenset({
    "created", "planned", "patch_ready", "executed", "changes_required",
    "review_incomplete", "interrupted", "quota_paused", "router_paused",
    "plan_failed", "execution_failed", "review_failed",
})
BOT_TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")


def config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / "telegram-controller.json"


def state_base() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()


def project_root(value: str | None = None) -> Path:
    """Return the target Git workspace; AI Team code is loaded from this install."""
    root = Path(value).expanduser().resolve() if value else Path(__file__).resolve().parents[1]
    if not root.is_dir():
        raise RuntimeError("Каталог целевого проекта недоступен.")
    team_root = TEAM_ROOT
    required = (
        team_root / ".codex" / "tools" / "ai_team_orchestrator.py",
        team_root / "llm_router.py",
        team_root / "ai_team" / "router_patch.py",
    )
    if not all(path.is_file() for path in required):
        raise RuntimeError("Установка AI Team неполная: проверь исходники в каталоге AI TEAM.")
    return root


def load_config(path: Path | None = None) -> tuple[str, int]:
    source = path or config_path()
    if source.is_symlink() or source.parent.is_symlink():
        raise RuntimeError("Путь к настройкам Telegram содержит symlink; запуск остановлен.")
    if not source.is_file():
        raise RuntimeError(f"Не найден файл настроек {source}. Сначала запусти scripts/configure_telegram.py.")
    if source.stat().st_size > 16_384:
        raise RuntimeError("Файл настроек Telegram слишком большой.")
    if os.name == "posix" and source.stat().st_mode & 0o077:
        raise RuntimeError("Небезопасные права файла настроек. Выполни chmod 600 для telegram-controller.json.")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RuntimeError("Не удалось прочитать настройки Telegram.") from None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise RuntimeError("Неизвестная схема настроек Telegram.")
    token = data.get("bot_token")
    owner_id = data.get("owner_telegram_id")
    if not isinstance(token, str) or not BOT_TOKEN_RE.fullmatch(token):
        raise RuntimeError("В настройках указан некорректный Telegram Bot API token.")
    if isinstance(owner_id, bool) or not isinstance(owner_id, int) or owner_id <= 0:
        raise RuntimeError("В настройках некорректный owner_telegram_id.")
    return token, owner_id


def task_state_dir(root: Path) -> Path:
    """Return the authoritative TaskStore directory (kept for inbox compatibility)."""
    return TaskStore(root).directory


def job_queue_path(root: Path) -> Path:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:20]
    return state_base() / "ai-team" / "telegram-controller" / digest / "jobs.json"


def list_tasks(root: Path) -> list[dict[str, Any]]:
    """Read validated task records through the shared revision-aware store."""
    return TaskStore(root).list()


def load_task(root: Path, task_id: str) -> dict[str, Any]:
    """Load one validated task through TaskStore; never read task JSON directly."""
    return TaskStore(root).load(task_id)


def save_task(root: Path, item: dict[str, Any]) -> None:
    """Persist a task using TaskStore revision checks and its per-record write lock."""
    TaskStore(root).save(item)


def chunks(text: str, limit: int = MAX_TELEGRAM_TEXT) -> list[str]:
    value = str(text or "").strip() or "(пустой ответ)"
    result: list[str] = []
    while len(value) > limit:
        cut = value.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        result.append(value[:cut].strip())
        value = value[cut:].strip()
    if value:
        result.append(value)
    return result


def main_keyboard() -> dict[str, Any]:
    return {"inline_keyboard": [
        [{"text": "📊 Сводка", "callback_data": "home:dashboard"},
         {"text": "📋 Задачи", "callback_data": "home:tasks"}],
        [{"text": "➕ Новая задача", "callback_data": "home:new"},
         {"text": "⚙️ Автономность", "callback_data": "home:autonomy"}],
        [{"text": "🤖 Агенты", "callback_data": "home:agents"},
         {"text": "🧠 Память проекта", "callback_data": "home:memory"}],
        [{"text": "🎛 Модели и API", "callback_data": "home:models"},
         {"text": "📦 Результаты", "callback_data": "home:results"}],
        [{"text": "📈 Аналитика", "callback_data": "home:stats"},
         {"text": "⚙️ Настройки", "callback_data": "home:settings"}],
        [{"text": "🛰 События системы", "callback_data": "home:events"},
         {"text": "📜 Логи Supervisor", "callback_data": "home:syslogs"}],
        [{"text": "🧠 Маршруты", "callback_data": "home:routes"},
         {"text": "🧭 Проверка Router", "callback_data": "home:router-check"}],
        [{"text": "🩺 Диагностика", "callback_data": "home:doctor"},
         {"text": "📉 Квоты Codex", "callback_data": "home:quota"}],
        [{"text": "📥 Очередь операций", "callback_data": "home:queue"},
         {"text": "📁 Репозитории", "callback_data": "home:repos"}],
        [{"text": "🛰 Автономия", "callback_data": "home:supervisor"}],
    ]}


def _repos_back_keyboard(project_id: str | None = None) -> dict[str, Any]:
    rows: list[list[dict[str, Any]]] = []
    if project_id:
        rows.append([
            {"text": "🔍 Состояние", "callback_data": f"repos:state:{project_id}"},
            {"text": "🔀 PR", "callback_data": f"repos:prs:{project_id}"},
        ])
    rows.append([{"text": "📁 К списку репозиториев", "callback_data": "home:repos"}])
    rows.append([{"text": "🏠 Главное меню", "callback_data": "home:menu"}])
    return {"inline_keyboard": rows}


def autonomy_keyboard(refresh_callback: str = "home:autonomy") -> dict[str, Any]:
    """Read-only controls for AUTONOMY 3.0.

    Dispatcher lifecycle is owned exclusively by the independent Supervisor.
    The legacy watch-all launcher must never be exposed in Telegram.
    """
    return {"inline_keyboard": [
        [
            {"text": "🔄 Обновить", "callback_data": refresh_callback},
            {"text": "📊 Dashboard", "callback_data": "home:dashboard"},
        ],
        [
            {"text": "🛰 События", "callback_data": "home:events"},
        ],
        [
            {"text": "🏠 Главное меню", "callback_data": "home:menu"},
        ],
    ]}


def task_keyboard(item: dict[str, Any]) -> dict[str, Any]:
    task_id = str(item.get("id", ""))
    status = str(item.get("status", ""))
    rows: list[list[dict[str, str]]] = []
    if status == "planned":
        rows.append([{"text": "🧩 Получить diff через бесплатный Router", "callback_data": f"do:patch:{task_id}"}])
        rows.append([{"text": "⚠️ Подготовить запуск Codex", "callback_data": f"ask:exec:{task_id}"}])
    elif status == "patch_ready":
        rows.append([{"text": "👀 Показать diff", "callback_data": f"view:diff:{task_id}"}])
        rows.append([{"text": "⚠️ Подготовить применение diff", "callback_data": f"ask:apply:{task_id}"}])
    elif status == "executed":
        rows.append([{"text": "🔎 Ревью бесплатным Router", "callback_data": f"do:review:{task_id}"}])
    if item.get("pause_requested"):
        if status in TASK_ACTIVE_STATUSES:
            rows.append([{"text": "⏳ Пауза ожидает контрольной точки", "callback_data": f"task:{task_id}"}])
        else:
            rows.append([{"text": "▶️ Продолжить после паузы", "callback_data": f"resume:{task_id}"}])
    elif status in TASK_PAUSABLE_STATUSES and not item.get("auto_pipeline_complete"):
        if status in TASK_ACTIVE_STATUSES or item.get("auto_pipeline"):
            rows.append([{"text": "⏸ Пауза на контрольной точке", "callback_data": f"pause:{task_id}"}])
    if status in TASK_CANCELLABLE_STATUSES:
        rows.append([{"text": "⛔ Отменить задачу", "callback_data": f"ask:cancel:{task_id}"}])
    if status in {"interrupted", "quota_paused", "router_paused", "changes_required"}:
        rows.append([{"text": "▶️ Продолжить задачу", "callback_data": f"resume:{task_id}"}])
    elif status in TASK_RETRYABLE_STATUSES:
        rows.append([{"text": "🔁 Повторить упавший этап", "callback_data": f"retry:{task_id}"}])
    if status not in {"created", "planning", "executing", "reviewing"}:
        rows.append([{"text": "🗑 Удалить задачу", "callback_data": f"ask:delete:{task_id}"}])
    rows.append([{"text": "📜 Логи и отчёты этапов", "callback_data": f"logs:{task_id}:history:0"}])
    rows.append([{"text": "🛰 Хронология событий", "callback_data": f"events:task:{task_id}:0"}])
    rows.append([{"text": "🔄 Обновить задачу", "callback_data": f"task:{task_id}"}])
    rows.append([{"text": "⬅️ К списку задач", "callback_data": "home:tasks"},
                 {"text": "🏠 Главное меню", "callback_data": "home:menu"}])
    return {"inline_keyboard": rows}


def agent_list_keyboard(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    for item in summaries:
        role = item["role"]
        label = str(item["label"])
        state = "⏸" if item["paused"] else "🟢"
        rows.append([{"text": f"{state} {label}", "callback_data": f"agent:view:{role}"}])
    rows.append([{"text": "🏠 Главное меню", "callback_data": "home:menu"}])
    return {"inline_keyboard": rows}


def agent_detail_keyboard(role: str, paused: bool) -> dict[str, Any]:
    action = "resume" if paused else "pause"
    label = "▶️ Возобновить агента" if paused else "⏸ Приостановить агента"
    return {"inline_keyboard": [
        [{"text": label, "callback_data": f"agent:{action}:{role}"}],
        [{"text": "⬅️ К агентам", "callback_data": "home:agents"}],
        [{"text": "🏠 Главное меню", "callback_data": "home:menu"}],
    ]}


def confirm_keyboard(action: str, task_id: str, token: str) -> dict[str, Any]:
    labels = {
        "exec": "Да, запустить Codex",
        "apply": "Да, применить проверенный diff",
        "delete": "Да, удалить задачу",
        "cancel": "Да, отменить задачу",
    }
    return {"inline_keyboard": [
        [{"text": labels[action], "callback_data": f"yes:{action}:{token}"}],
        [{"text": "Отмена", "callback_data": f"task:{task_id}"}],
    ]}


def task_summary(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "Без названия")[:180]
    lines = [f"📌 {title}", f"ID: {item.get('id')}", f"Статус: {item.get('status', '?')}"]
    source = item.get("plan_source") or item.get("execution_source") or item.get("router_patch_source")
    if source:
        lines.append(f"Источник: {str(source)[:100]}")
    if item.get("active_stage"):
        lines.append(f"Этап: {str(item['active_stage'])[:80]}")
    if item.get("router_patch_paths"):
        lines.append("Файлы diff: " + ", ".join(str(x) for x in item["router_patch_paths"][:20]))
    if item.get("error"):
        lines.extend(["", "⚠️ Последняя ошибка:", str(item["error"])[:900]])
    if item.get("plan"):
        lines.extend(["", "План:", str(item["plan"])[:1500]])
    if item.get("execution_report"):
        lines.extend(["", "Отчёт:", str(item["execution_report"])[:1000]])
    if item.get("review_report"):
        lines.extend(["", "Ревью:", str(item["review_report"])[:1000]])
    if item.get("repair_cycles") is not None:
        lines.append(f"Циклы исправления: {item.get('repair_cycles', 0)}")
    if item.get("pause_requested"):
        lines.append("⏸ Пауза запрошена: исполнитель остановится после текущего этапа.")
    if item.get("auto_pipeline"):
        lines.append("Автопроцесс: включён" + (" · изолированный worktree" if item.get("isolate") else ""))
    stage = item.get("active_stage") or item.get("interrupted_stage") or item.get("pause_stage")
    if stage:
        lines.append(f"Текущий/прерванный этап: {str(stage)[:80]}")
    history = item.get("history")
    if isinstance(history, list) and history:
        lines.extend(["", "📍 История переходов:"])
        for event in history[-6:]:
            if not isinstance(event, dict):
                continue
            previous = event.get("from") or "—"
            following = event.get("to") or "?"
            stamp = str(event.get("at") or "")[:19].replace("T", " ")
            lines.append(f"• {previous} → {following}" + (f" · {stamp}" if stamp else ""))
    return "\n".join(lines)


def task_logs_keyboard(
    task_id: str,
    section: str,
    page: int,
    page_count: int,
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    section_buttons = []
    for key, label in TASK_LOG_SECTIONS.items():
        text = ("✓ " if key == section else "") + label
        section_buttons.append({
            "text": text,
            "callback_data": f"logs:{task_id}:{key}:0",
        })
    rows.extend([section_buttons[:3], section_buttons[3:]])
    navigation = []
    if page > 0:
        navigation.append({
            "text": "◀️ Назад",
            "callback_data": f"logs:{task_id}:{section}:{page - 1}",
        })
    if page + 1 < page_count:
        navigation.append({
            "text": "Вперёд ▶️",
            "callback_data": f"logs:{task_id}:{section}:{page + 1}",
        })
    if navigation:
        rows.append(navigation)
    rows.append([
        {"text": "⬅️ К задаче", "callback_data": f"task:{task_id}"},
        {"text": "🏠 Меню", "callback_data": "home:menu"},
    ])
    return {"inline_keyboard": rows}


class TelegramAPI:
    def __init__(self, token: str):
        self._token = token
        self._base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 45) -> Any:
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._base + method, data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            error = RuntimeError(f"Telegram API вернул HTTP {exc.code} для {method}.")
            retry_after = self._retry_after_from_body(exc)
            if retry_after is not None:
                error.retry_after = retry_after  # type: ignore[attr-defined]
            raise error from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            raise RuntimeError(f"Не удалось связаться с Telegram API ({method}).") from None
        if not isinstance(result, dict) or not result.get("ok"):
            code = result.get("error_code", "unknown") if isinstance(result, dict) else "unknown"
            error = RuntimeError(f"Telegram API отклонил {method} (код {code}).")
            parameters = result.get("parameters") if isinstance(result, dict) else None
            if isinstance(parameters, dict) and isinstance(parameters.get("retry_after"), (int, float)):
                try:
                    # Overflow-safe: float(10**1000) raises OverflowError and
                    # must not escape the Telegram call path as a raw crash.
                    error.retry_after = min(float(parameters["retry_after"]), 86_400.0)  # type: ignore[attr-defined]
                except (OverflowError, ValueError):
                    error.retry_after = None  # type: ignore[attr-defined]
            raise error
        return result.get("result")

    def download(self, file_id: str, max_bytes: int) -> bytes:
        """Download a Telegram file with a hard byte cap.

        The bot token never appears in raised errors: failures are re-raised
        as generic RuntimeErrors with `from None`.
        """
        if not isinstance(file_id, str) or not file_id or len(file_id) > 128:
            raise RuntimeError("Некорректный file_id.")
        body = json.dumps({"file_id": file_id}).encode("utf-8")
        request = urllib.request.Request(
            self._base + "getFile", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            raise RuntimeError("Не удалось запросить файл у Telegram API.") from None
        file_path = None
        if isinstance(result, dict) and result.get("ok"):
            payload = result.get("result")
            if isinstance(payload, dict) and isinstance(payload.get("file_path"), str):
                file_path = payload["file_path"]
        if (not file_path or len(file_path) > 256
                or ".." in file_path.split("/") or file_path.startswith("/")):
            raise RuntimeError("Telegram API не вернул корректный путь файла.")
        url = f"https://api.telegram.org/file/bot{self._token}/{file_path}"
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, method="GET"), timeout=60) as response:
                chunks_list: list[bytes] = []
                total = 0
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("Файл превышает лимит размера.")
                    chunks_list.append(chunk)
        except RuntimeError:
            raise
        except (urllib.error.URLError, TimeoutError):
            raise RuntimeError("Не удалось скачать файл из Telegram.") from None
        return b"".join(chunks_list)

    @staticmethod
    def _retry_after_from_body(exc: urllib.error.HTTPError) -> float | None:
        try:
            detail = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        parameters = detail.get("parameters") if isinstance(detail, dict) else None
        if isinstance(parameters, dict) and isinstance(parameters.get("retry_after"), (int, float)):
            try:
                # Overflow-safe: a hostile/corrupt Retry-After must not crash
                # polling; non-finite or huge values fall back to backoff.
                value = float(parameters["retry_after"])
            except (OverflowError, ValueError):
                return None
            if not math.isfinite(value):
                return None
            return min(max(value, 0.0), 86_400.0)
        return None

    def send(self, chat_id: int, text: str, keyboard: dict[str, Any] | None = None) -> dict[str, Any] | None:
        parts = chunks(text)
        last = None
        for index, part in enumerate(parts):
            payload: dict[str, Any] = {"chat_id": chat_id, "text": part, "disable_web_page_preview": True}
            if keyboard and index == len(parts) - 1:
                payload["reply_markup"] = keyboard
            last = self.call("sendMessage", payload)
        return last if isinstance(last, dict) else None

    def edit(self, chat_id: int, message_id: int, text: str, keyboard: dict[str, Any] | None = None) -> None:
        part = chunks(text)[0]
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": part,
                                   "disable_web_page_preview": True}
        if keyboard:
            payload["reply_markup"] = keyboard
        try:
            self.call("editMessageText", payload)
        except RuntimeError as exc:
            # It is safe to fall back to a new message when Telegram rejects an unchanged/old message.
            if "код 400" in str(exc) or "HTTP 400" in str(exc):
                self.send(chat_id, text, keyboard)
            else:
                raise

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:180]
        try:
            self.call("answerCallbackQuery", payload)
        except RuntimeError:
            pass


def _task_counts(items: list[dict[str, Any]]) -> str:
    if not items:
        return "Задач пока нет."
    counts: dict[str, int] = {}
    for item in items:
        status = str(item.get("status", "unknown"))
        counts[status] = counts.get(status, 0) + 1
    labels = [f"{name}: {count}" for name, count in sorted(counts.items())]
    return "\n".join(labels)


def _read_router_guards(root: Path) -> list[str]:
    lines: list[str] = []
    try:
        sys.path.insert(0, str(TEAM_ROOT))
        from ai_team.router_budget import router_budget_status  # type: ignore
        lines.append(str(router_budget_status()))
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Внутренний бюджет: недоступен ({type(exc).__name__}).")
    try:
        from ai_team.router_cooldowns import cooldown_status  # type: ignore
        lines.append(str(cooldown_status()))
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Cooldown: недоступен ({type(exc).__name__}).")
    return lines


def _run_cli(root: Path, *args: str, timeout: int = 1800) -> tuple[int, str]:
    script = TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"
    command = [sys.executable, str(script), "--root", str(root), *args]
    try:
        proc = subprocess.run(command, cwd=root, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, "Операция превысила установленный лимит времени. Состояние задачи сохранено оркестратором; проверь её в списке."
    except OSError as exc:
        return 127, f"Не удалось запустить локальный оркестратор: {type(exc).__name__}."
    output = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    output = _redact_secrets(output)
    return proc.returncode, output or "Команда завершилась без текстового вывода."


def _redact_secrets(value: str, limit: int | None = None) -> str:
    """Hide API-key and Telegram-token formats BEFORE applying any length limit."""
    from ai_team.secret_scan import SECRET_PATTERNS
    result = value
    extra_patterns = (
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
        re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"),
    )
    for pattern in (*SECRET_PATTERNS, *extra_patterns):
        result = pattern.sub("[секрет скрыт]", result)
    if limit is not None and limit >= 0:
        result = result[:limit]
    return result


def _render_tasks(
    items: list[dict[str, Any]],
    status_filter: str = "all",
    page: int = 0,
    query: str = "",
) -> tuple[str, dict[str, Any] | None]:
    """Render a searchable, filterable task page with bounded Telegram buttons."""
    if status_filter not in TASK_FILTER_STATUSES:
        status_filter = "all"
    statuses = TASK_FILTER_STATUSES[status_filter]
    filtered = [
        item for item in items
        if (statuses is None or item.get("status") in statuses)
        and (
            not query
            or query.casefold() in " ".join(
                str(item.get(key) or "")
                for key in ("id", "title", "request", "status", "error")
            ).casefold()
        )
    ]
    page_count = max(1, (len(filtered) + TASK_PAGE_SIZE - 1) // TASK_PAGE_SIZE)
    try:
        page = max(0, min(int(page), page_count - 1))
    except (TypeError, ValueError):
        page = 0
    visible = filtered[page * TASK_PAGE_SIZE:(page + 1) * TASK_PAGE_SIZE]
    lines = [
        "📋 Задачи AI Team",
        f"Фильтр: {TASK_FILTER_LABELS[status_filter]}",
        f"Найдено: {len(filtered)}",
    ]
    if query:
        lines.append(f"Поиск: {query[:100]}")
    if visible:
        lines.extend(["Страница " + str(page + 1) + "/" + str(page_count), ""])
        for item in visible:
            title = str(item.get("title") or "Без названия")[:48]
            lines.append(f"• {title}\n  {item.get('id')} · {str(item.get('status', '?'))[:28]}")
    else:
        lines.extend(["", "По этому фильтру ничего не найдено."])

    rows: list[list[dict[str, str]]] = []
    filter_buttons = []
    for key in ("all", "active", "action", "finished"):
        label = TASK_FILTER_LABELS[key]
        if key == status_filter:
            label = "✓ " + label
        filter_buttons.append({"text": label, "callback_data": f"tasks:filter:{key}"})
    rows.extend([filter_buttons[:2], filter_buttons[2:]])
    for item in visible:
        task_id = str(item["id"])
        title = str(item.get("title") or "Без названия")[:28]
        status = str(item.get("status", "?"))[:12]
        rows.append([{"text": f"{title} · {status}", "callback_data": f"task:{task_id}"}])
    search_row = [{"text": "🔎 Поиск", "callback_data": "tasks:search"}]
    if query:
        search_row.append({"text": "✖️ Сбросить поиск", "callback_data": "tasks:clear"})
    rows.append(search_row)
    if page_count > 1:
        navigation = []
        if page > 0:
            navigation.append({"text": "◀️ Назад", "callback_data": f"tasks:page:{page - 1}"})
        if page + 1 < page_count:
            navigation.append({"text": "Вперёд ▶️", "callback_data": f"tasks:page:{page + 1}"})
        if navigation:
            rows.append(navigation)
    rows.append([
        {"text": "➕ Новая задача", "callback_data": "home:new"},
        {"text": "🏠 Главное меню", "callback_data": "home:menu"},
    ])
    return "\n".join(lines), {"inline_keyboard": rows}

class Controller:
    def __init__(self, root: Path, api: TelegramAPI, owner_id: int):
        self.root = root
        self.api = api
        self.owner_id = owner_id
        self.pending_new_task = False
        self.pending_task_search = False
        self.pending_repo_add = False
        # Images received but not yet bound to a task (staging store).
        try:
            from ai_team import attachments as _attachment_store
            self.pending_images: list[dict[str, Any]] = _attachment_store.load_pending(root)
        except Exception:  # noqa: BLE001 — a corrupt pending file must not kill the controller
            self.pending_images = []
        self.task_filter = "all"
        self.task_page = 0
        self.task_search = ""
        self.task_view_message_id: int | None = None
        self.task_view_chat_id: int | None = None
        # One-shot tokens for the model management menu: every action button
        # carries an opaque id and is re-validated against policy before use.
        self._model_actions: dict[str, dict[str, str]] = {}
        self._model_choices: dict[str, dict[str, str]] = {}
        # One-shot, revision-bound confirmations. Tokens live only for this
        # controller process; old Telegram messages fail closed after restart.
        self._task_confirmations: dict[str, dict[str, Any]] = {}
        self.offset_path = state_base() / "ai-team" / "telegram-controller" / "offset.json"
        self.offset = self._load_offset()
        self.inbox_path = state_base() / "ai-team" / "telegram-controller" / "inbox.json"
        self._inbox: dict[str, dict[str, Any]] = self._load_inbox()
        self._poll_lock_stream = None
        self.monitor = RuntimeMonitor(TaskStore(root).directory)
        self.events = self.monitor.events
        self.event_cursor = self.events.load_cursor()
        if not (self.monitor.runtime_directory / "telegram-events.cursor").exists():
            latest = self.events.tail(1)
            if latest:
                self.event_cursor = int(latest[-1].get("id", 0) or 0)
                self.events.save_cursor(self.event_cursor)
        self.queue_path = job_queue_path(root)
        self._queue_lock = threading.RLock()
        self._queue_shutdown = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._jobs = self._load_job_queue()
        # Recovery changes persistent queue state and must run only after the
        # controller has acquired the process-wide polling lock.
        self._recovered_jobs: list[dict[str, Any]] = []

    def _task_confirmation_keyboard(self, action: str, item: dict[str, Any]) -> dict[str, Any]:
        task_id = str(item.get("id") or "")
        revision = item.get("revision")
        status = item.get("status")
        if (
            action not in {"exec", "apply", "delete", "cancel"}
            or not task_id
            or isinstance(revision, bool)
            or not isinstance(revision, int)
            or not isinstance(status, str)
        ):
            raise RuntimeError("Нельзя создать подтверждение для некорректного состояния задачи.")
        while len(self._task_confirmations) >= MAX_TASK_CONFIRMATIONS:
            self._task_confirmations.pop(next(iter(self._task_confirmations)))
        token = secrets.token_urlsafe(9)
        while token in self._task_confirmations:
            token = secrets.token_urlsafe(9)
        self._task_confirmations[token] = {
            "action": action,
            "task_id": task_id,
            "revision": revision,
            "status": status,
        }
        return confirm_keyboard(action, task_id, token)

    def _consume_task_confirmation(self, action: str, token: str) -> dict[str, Any]:
        confirmation = self._task_confirmations.pop(token, None)
        if not isinstance(confirmation, dict) or confirmation.get("action") != action:
            raise RuntimeError("Подтверждение устарело или уже использовано. Открой задачу заново.")
        item = TaskStore(self.root).load(confirmation["task_id"])
        if (
            item.get("revision") != confirmation.get("revision")
            or item.get("status") != confirmation.get("status")
        ):
            raise RuntimeError("Состояние задачи изменилось; подтверждение больше недействительно.")
        return item

    def _load_job_queue(self) -> list[dict[str, Any]]:
        path = self.queue_path
        if path.is_symlink() or path.parent.is_symlink():
            raise RuntimeError("Файл или каталог очереди Telegram не должен быть symlink.")
        if not path.exists():
            return []
        if not path.is_file() or path.stat().st_size > 512 * 1024:
            raise RuntimeError("Файл очереди Telegram недоступен или слишком большой.")
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise RuntimeError("Небезопасные права файла очереди Telegram. Требуются права 600.")
        if os.name == "posix" and path.parent.stat().st_mode & 0o077:
            raise RuntimeError("Небезопасные права каталога очереди Telegram. Требуются права 700.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError("Файл очереди Telegram повреждён; автоматический запуск остановлен.") from None
        if not isinstance(data, dict) or data.get("schema_version") != JOB_SCHEMA_VERSION:
            raise RuntimeError("Неизвестная схема файла очереди Telegram.")
        jobs = data.get("jobs")
        if not isinstance(jobs, list) or len(jobs) > MAX_QUEUE_RECORDS:
            raise RuntimeError("Некорректный список операций в очереди Telegram.")
        allowed_kinds = {"cli", "plan", "routes", "router-diagnose", "repo", "vision"}
        allowed_statuses = {"queued", "running", "completed", "failed", "interrupted"}
        validated: list[dict[str, Any]] = []
        for item in jobs:
            if not isinstance(item, dict):
                raise RuntimeError("Обнаружена некорректная запись очереди Telegram.")
            job_id = item.get("id")
            kind = item.get("kind")
            status = item.get("status")
            chat_id = item.get("chat_id")
            label = item.get("label")
            payload = item.get("payload")
            if (not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id)
                    or not isinstance(kind, str) or kind not in allowed_kinds
                    or not isinstance(status, str) or status not in allowed_statuses
                    or isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id <= 0
                    or not isinstance(label, str) or len(label) > 160
                    or not isinstance(payload, dict)):
                raise RuntimeError("Запись очереди Telegram не прошла проверку структуры.")
            message_id = item.get("message_id")
            if message_id is not None and (isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0):
                raise RuntimeError("Некорректный message_id в очереди Telegram.")
            if kind == "cli":
                args = payload.get("args")
                timeout = payload.get("timeout")
                task_id = payload.get("task_id")
                if (not isinstance(args, list) or len(args) > 12
                        or any(not isinstance(arg, str) or len(arg) > 500 for arg in args)
                        or isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 3600
                        or (task_id is not None and (not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id)))
                        or (payload.get("agent_role") is not None and payload.get("agent_role") not in AGENT_ROLES)):
                    raise RuntimeError("Некорректная CLI-команда в очереди Telegram.")
            elif kind == "plan":
                request = payload.get("request")
                if not isinstance(request, str) or not request.strip() or len(request) > MAX_QUEUED_PLAN_CHARS:
                    raise RuntimeError("Некорректный текст задачи в очереди Telegram.")
            elif kind == "vision":
                instruction = payload.get("instruction")
                paths = payload.get("paths")
                if (set(payload) - {"instruction", "paths"}
                        or not isinstance(instruction, str) or not instruction.strip()
                        or len(instruction) > 4000
                        or not isinstance(paths, list) or not 1 <= len(paths) <= 6
                        or any(not isinstance(item, str) or not item or len(item) > 500
                               for item in paths)):
                    raise RuntimeError("Некорректная vision-запись в очереди Telegram.")
            elif kind in {"routes", "router-diagnose"} and payload:
                raise RuntimeError("Некорректная запись локальной проверки Router в очереди Telegram.")
            elif kind == "repo":
                from ai_team.project_registry import REMOTE_RE
                remote = payload.get("remote")
                if (set(payload) - {"action", "remote"}
                        or payload.get("action") != "clone"
                        or not isinstance(remote, str) or len(remote) > 300
                        or not REMOTE_RE.fullmatch(remote.strip())):
                    raise RuntimeError("Некорректная запись подключения репозитория в очереди Telegram.")
            validated.append(dict(item))
        return validated

    def _save_job_queue_locked(self) -> None:
        path = self.queue_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Небезопасный путь к очереди Telegram.")
        os.chmod(path.parent, 0o700)
        fd, temp_name = tempfile.mkstemp(prefix=".jobs-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"schema_version": JOB_SCHEMA_VERSION, "jobs": self._jobs}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # The file itself is fsynced; some Android filesystems reject directory fsync.
                pass
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def _recover_interrupted_jobs(self) -> list[dict[str, Any]]:
        recovered: list[dict[str, Any]] = []
        changed = False
        now = datetime.now(timezone.utc).isoformat()
        with self._queue_lock:
            for job in self._jobs:
                if job.get("status") in {"queued", "running"}:
                    job["status"] = "interrupted"
                    job["updated_at"] = now
                    job["error"] = "Контроллер перезапустился. Автоматический повтор запрещён во избежание дублирования действий."
                    recovered.append(dict(job))
                    changed = True
            if changed:
                self._save_job_queue_locked()
        return recovered

    def _enqueue_job(self, kind: str, chat_id: int, message_id: int | None, label: str,
                     payload: dict[str, Any]) -> str:
        with self._queue_lock:
            duplicate = next((item for item in self._jobs
                              if item.get("status") in {"queued", "running"}
                              and item.get("kind") == kind
                              and item.get("chat_id") == chat_id
                              and item.get("payload") == payload), None)
            if duplicate is not None:
                raise RuntimeError(
                    "Такая операция уже ожидает или выполняется. "
                    f"Проверь /queue (ID {duplicate['id'][:8]})."
                )
            pending = sum(job.get("status") in {"queued", "running"} for job in self._jobs)
            if pending >= MAX_PENDING_JOBS:
                raise RuntimeError("Очередь заполнена. Дождись завершения текущих операций.")
            previous_jobs = list(self._jobs)
            while len(self._jobs) >= MAX_QUEUE_RECORDS:
                removable = next((index for index, job in enumerate(self._jobs)
                                  if job.get("status") in {"completed", "failed", "interrupted"}), None)
                if removable is None:
                    raise RuntimeError("История очереди заполнена; новые операции временно заблокированы.")
                self._jobs.pop(removable)
            job = {
                "id": secrets.token_hex(8),
                "kind": kind,
                "chat_id": chat_id,
                "message_id": message_id,
                "label": label[:160],
                "payload": payload,
                "status": "queued",
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self._jobs.append(job)
            try:
                self._save_job_queue_locked()
            except Exception:
                # Restore history evictions as well as removing the new job: the
                # durable file still contains the pre-enqueue snapshot.
                self._jobs[:] = previous_jobs
                raise
        notifier = threading.Thread(
            target=self._send_queue_notice,
            args=(chat_id, job["id"], pending + 1),
            name="ai-team-telegram-queue-notice",
            daemon=True,
        )
        try:
            notifier.start()
        except RuntimeError as exc:
            print(f"Не удалось запустить уведомление очереди: {type(exc).__name__}.")
        with self._queue_lock:
            try:
                self._ensure_queue_worker_locked()
            except Exception:
                stored = next((item for item in self._jobs if item.get("id") == job["id"]), None)
                if stored is not None:
                    stored["status"] = "failed"
                    stored["error"] = "Не удалось запустить фоновый обработчик очереди."
                    stored["updated_at"] = datetime.now(timezone.utc).isoformat()
                    self._save_job_queue_locked()
                raise
        return job["id"]

    def _send_queue_notice(self, chat_id: int, job_id: str, position: int) -> None:
        try:
            self.api.send(
                chat_id,
                f"📥 Операция добавлена в очередь.\nID: {job_id[:8]}\nПозиция: {position}\nПосмотреть: /queue",
                main_keyboard(),
            )
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось отправить уведомление очереди: {type(exc).__name__}.")

    def _ensure_queue_worker_locked(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        worker = threading.Thread(target=self._queue_worker, name="ai-team-telegram-queue", daemon=True)
        self._worker_thread = worker
        worker.start()

    def _queue_worker(self) -> None:
        while True:
            with self._queue_lock:
                if self._queue_shutdown.is_set():
                    changed = False
                    for queued in self._jobs:
                        if queued.get("status") == "queued":
                            queued["status"] = "interrupted"
                            queued["updated_at"] = datetime.now(timezone.utc).isoformat()
                            queued["error"] = "Контроллер останавливается; операция не запускалась. Повтор требует явного действия владельца."
                            changed = True
                    if changed:
                        self._save_job_queue_locked()
                    self._worker_thread = None
                    return
                job = next((item for item in self._jobs if item.get("status") == "queued"), None)
                if job is None:
                    self._worker_thread = None
                    return
                job["status"] = "running"
                job["started_at"] = datetime.now(timezone.utc).isoformat()
                job["updated_at"] = job["started_at"]
                try:
                    self._save_job_queue_locked()
                except Exception as exc:
                    job["status"] = "queued"
                    job["error"] = f"Не удалось сохранить состояние перед запуском: {type(exc).__name__}."
                    self._worker_thread = None
                    return
                current = dict(job)
            try:
                code = self._execute_job(current)
                status = "completed" if code == 0 else "failed"
                error = None if code == 0 else f"Команда завершилась с кодом {code}."
            except Exception as exc:  # noqa: BLE001
                status = "failed"
                error = f"{type(exc).__name__}: {_redact_secrets(str(exc))[:300]}"
                try:
                    self._reply(current["chat_id"], current.get("message_id"),
                                f"⚠️ Операция «{current['label']}» завершилась ошибкой: {error}", main_keyboard())
                except Exception:
                    pass
            with self._queue_lock:
                stored = next((item for item in self._jobs if item.get("id") == current["id"]), None)
                if stored is not None:
                    stored["status"] = status
                    stored["updated_at"] = datetime.now(timezone.utc).isoformat()
                    stored["finished_at"] = stored["updated_at"]
                    if error:
                        stored["error"] = error
                    try:
                        self._save_job_queue_locked()
                    except Exception as exc:
                        # On-disk "running" is intentionally recovered as interrupted after restart.
                        print(f"Не удалось записать результат очереди: {type(exc).__name__}.")

    def _execute_job(self, job: dict[str, Any]) -> int:
        kind = job["kind"]
        chat_id = job["chat_id"]
        message_id = job.get("message_id")
        label = job["label"]
        payload = job["payload"]
        if kind == "cli":
            role = payload.get("agent_role")
            if role:
                self._require_agent(role)
            return self._perform_sync(chat_id, message_id, label, *payload["args"],
                                      timeout=payload["timeout"], task_id=payload.get("task_id"),
                                      agent_role=role)
        if kind == "plan":
            self._require_agent("planner")
            return self._create_plan_sync(chat_id, payload["request"])
        if kind == "vision":
            return self._vision_sync(chat_id, payload)
        if kind == "routes":
            return self._show_routes_sync(chat_id, message_id)
        if kind == "router-diagnose":
            return self._show_router_diagnostics_sync(chat_id, message_id)
        if kind == "repo":
            return self._connect_repo_sync(chat_id, payload)
        raise RuntimeError("Неизвестный тип операции в очереди.")

    def _show_queue(self, chat_id: int, message_id: int | None = None) -> None:
        with self._queue_lock:
            jobs = [dict(item) for item in self._jobs[-8:]]
        inbox_labels = {"received": "📥 Получено", "queued": "⚙️ В обработке",
                        "processed": "✅ Обработано", "failed": "⚠️ Ошибка обработки",
                        "interrupted": "⛔ Прервано перезапуском"}
        inbox_records = [
            record for record in self._inbox.values()
            if record.get("status") in {"received", "queued", "failed", "interrupted"}
        ]
        if not jobs and not inbox_records:
            text = "📥 Очередь операций пуста."
        else:
            labels = {"queued": "🕒 В очереди", "running": "⚙️ Выполняется",
                      "completed": "✅ Завершено", "failed": "⚠️ Ошибка",
                      "interrupted": "⛔ Прервано после перезапуска"}
            lines = ["📥 Очередь операций AI Team", ""]
            for item in reversed(jobs):
                lines.append(f"{labels[item['status']]} · {item['id'][:8]}\n{item['label'][:100]}")
                if item.get("error"):
                    lines.append(str(item["error"])[:180])
                lines.append("")
            if inbox_records:
                lines.extend(["📨 Inbox входящих команд:", ""])
                for record in sorted(inbox_records, key=lambda item: str(item.get("created_at") or ""))[-6:]:
                    update = record.get("update") or {}
                    message = update.get("message") or update.get("callback_query") or {}
                    caption = str(message.get("text") or message.get("data") or "команда")[:60]
                    lines.append(
                        f"{inbox_labels.get(record.get('status'), record.get('status'))} · "
                        f"update {record.get('update_id')}: {caption}"
                    )
                    if record.get("error"):
                        lines.append(str(record["error"])[:160])
                lines.append("")
            text = "\n".join(lines).strip()
        rows = [[{"text": "🔄 Обновить очередь", "callback_data": "home:queue"}]]
        retry_records = [
            record for record in inbox_records
            if record.get("status") in {"interrupted", "failed"}
        ]
        for record in retry_records[:4]:
            rows.append([{
                "text": f"🔁 Повторить update {record.get('update_id')}",
                "callback_data": f"inbox:retry:{record.get('update_id')}",
            }])
        rows.append([{"text": "🏠 Главное меню", "callback_data": "home:menu"}])
        self._reply(chat_id, message_id, text, {"inline_keyboard": rows})

    def _notify_recovered_jobs(self) -> None:
        if not self._recovered_jobs:
            return
        lines = ["⚠️ После перезапуска обнаружены незавершённые операции:"]
        for job in self._recovered_jobs[:8]:
            lines.append(f"• {job['label'][:90]} — не повторялась автоматически (ID {job['id'][:8]}).")
        lines.append("Проверь /queue и /tasks перед повторным запуском.")
        try:
            self.api.send(self.owner_id, "\n".join(lines), main_keyboard())
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось отправить уведомление о восстановлении очереди: {type(exc).__name__}.")

    def _acquire_polling_lock(self) -> None:
        """Enforce a single active poller before reading or processing updates."""
        path = state_base() / "ai-team" / "telegram-controller" / "polling.lock"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Lock polling Telegram не должен находиться в symlink.")
        os.chmod(path.parent, 0o700)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            stream = os.fdopen(descriptor, "r+")
        except Exception:
            os.close(descriptor)
            raise
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise RuntimeError("Другой Telegram controller уже выполняет polling.") from None
            raise
        self._poll_lock_stream = stream

    def _release_polling_lock(self) -> None:
        stream = self._poll_lock_stream
        self._poll_lock_stream = None
        if stream is None:
            return
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

    def _load_offset(self) -> int:
        path = self.offset_path
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Файл или каталог offset Telegram не должен быть symlink.")
        if not path.exists():
            return 0
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            raise RuntimeError("Файл offset Telegram недоступен или слишком большой.")
        if os.name == "posix":
            if path.parent.stat().st_mode & 0o077 or path.stat().st_mode & 0o077:
                raise RuntimeError("Небезопасные права offset Telegram; требуются каталог 700 и файл 600.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError("Offset Telegram повреждён; polling остановлен без сброса offset.") from None
        value = data.get("next_offset") if isinstance(data, dict) else None
        if type(value) is not int or value < 0:
            raise RuntimeError("Offset Telegram имеет некорректную схему; polling остановлен.")
        return value

    def _save_offset(self, value: int) -> None:
        if type(value) is not int or value < 0:
            raise RuntimeError("Некорректное значение offset Telegram.")
        if value < self.offset:
            # Telegram offsets are a monotonic watermark. Never let a stale or
            # reordered update move the durable cursor backwards.
            return
        path = self.offset_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Небезопасный каталог состояния Telegram.")
        os.chmod(path.parent, 0o700)
        fd, temp_name = tempfile.mkstemp(prefix=".offset-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"next_offset": value}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # Some Android filesystems do not support directory fsync.
                pass
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        self.offset = value

    # ------------------------------------------------------------------
    # Durable inbox for incoming Telegram updates.
    #
    # Flow per update: durable "received" record → advance offset →
    # "queued" (handler is about to run) → "processed" | "failed".
    # After a crash, "received" records are replayed safely (their handler
    # never ran), while records stuck in "queued" have an uncertain outcome
    # and become "interrupted": they are never re-executed automatically,
    # only by an explicit owner action. Delivery is deduplicated by
    # update_id, so redelivered updates cannot enqueue the same work twice.
    # ------------------------------------------------------------------

    def _load_inbox(self) -> dict[str, dict[str, Any]]:
        path = self.inbox_path
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Файл или каталог inbox Telegram не должен быть symlink.")
        if not path.exists():
            return {}
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise RuntimeError("Файл inbox Telegram недоступен или слишком большой.")
        if os.name == "posix":
            if path.parent.stat().st_mode & 0o077:
                raise RuntimeError("Небезопасные права каталога inbox Telegram. Требуются права 700.")
            if path.stat().st_mode & 0o077:
                raise RuntimeError("Небезопасные права файла inbox Telegram. Требуются права 600.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError("Файл inbox Telegram повреждён; автоматический запуск остановлен.") from None
        if not isinstance(data, dict) or data.get("schema_version") != INBOX_SCHEMA_VERSION:
            raise RuntimeError("Неподдерживаемая схема inbox Telegram.")
        records = data.get("records")
        if not isinstance(records, dict) or len(records) > INBOX_MAX_RECORDS:
            raise RuntimeError("Файл inbox Telegram повреждён или превышает лимит записей.")
        validated: dict[str, dict[str, Any]] = {}
        for key, record in records.items():
            update = record.get("update") if isinstance(record, dict) else None
            update_id = update.get("update_id") if isinstance(update, dict) else None
            if (
                not isinstance(key, str) or len(key) > 20 or not key.isascii() or not key.isdigit()
                or (len(key) > 1 and key.startswith("0"))
                or not isinstance(record, dict)
                or record.get("status") not in INBOX_STATUSES
                or not isinstance(update, dict)
                or type(update_id) is not int or update_id < 0 or str(update_id) != key
                or record.get("update_id") != key
                or not isinstance(record.get("created_at"), str)
                or not isinstance(record.get("updated_at"), str)
                or ("error" in record and (
                    not isinstance(record.get("error"), str) or len(record["error"]) > 400
                ))
            ):
                raise RuntimeError("Некорректная запись inbox Telegram; запуск остановлен без потери dedup state.")
            validated[key] = record
        return validated

    def _save_inbox(self) -> None:
        path = self.inbox_path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Небезопасный каталог состояния Telegram.")
        # Bound the file: evict the oldest terminal records first, never
        # touch records that still require processing.
        os.chmod(path.parent, 0o700)
        if len(self._inbox) > INBOX_MAX_RECORDS:
            evictable = sorted(
                (key for key, record in self._inbox.items()
                 if record.get("status") in {"processed", "failed", "interrupted"}),
                key=lambda key: str(self._inbox[key].get("updated_at") or ""),
            )
            for key in evictable[: len(self._inbox) - INBOX_MAX_RECORDS]:
                self._inbox.pop(key, None)
            if len(self._inbox) > INBOX_MAX_RECORDS:
                raise RuntimeError("Лимит inbox достигнут активными записями; новые updates остановлены без потери состояния.")
        fd, temp_name = tempfile.mkstemp(prefix=".inbox-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({
                    "schema_version": INBOX_SCHEMA_VERSION,
                    "records": self._inbox,
                }, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # Some Android filesystems do not support directory fsync.
                pass
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def _inbox_put(self, key: str, status: str, *, update: dict[str, Any] | None = None,
                   error: str | None = None) -> dict[str, Any]:
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # _save_inbox may evict terminal records before writing. Preserve a
        # shallow snapshot so an I/O failure cannot leave memory claiming a
        # receipt/status transition that was never durably committed.
        snapshot = {item_key: dict(item) for item_key, item in self._inbox.items()}
        record = self._inbox.get(key)
        if record is None:
            if update is None:
                raise RuntimeError("Запись inbox отсутствует.")
            record = {
                "update_id": key,
                "update": update,
                "created_at": stamp,
            }
            self._inbox[key] = record
        record["status"] = status
        record["updated_at"] = stamp
        if error:
            record["error"] = error[:400]
        elif status == "processed":
            record.pop("error", None)
        try:
            self._save_inbox()
        except Exception:
            self._inbox = snapshot
            raise
        return record

    def _recover_inbox(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Classify unfinished updates after a restart.

        Returns (safe_replays, interrupted). "received" records never reached
        their handler and are safe to replay; "queued" records have an
        uncertain outcome and are only marked as interrupted.
        """
        replays: list[dict[str, Any]] = []
        interrupted: list[dict[str, Any]] = []
        changed = False
        for key, record in self._inbox.items():
            status = record.get("status")
            if status == "received":
                replays.append(dict(record))
            elif status == "queued":
                record["status"] = "interrupted"
                record["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                record["error"] = "Обработка была прервана перезапуском; исход неизвестен."
                interrupted.append(dict(record))
                changed = True
        if changed:
            self._save_inbox()
        return replays, interrupted

    def _run_inbox_update(self, key: str) -> None:
        record = self._inbox.get(key)
        if record is None:
            raise RuntimeError("Запись inbox не найдена.")
        self._inbox_put(key, "queued")
        try:
            self.process_update(record["update"])
        except Exception as exc:  # noqa: BLE001
            self._inbox_put(key, "failed", error=f"{type(exc).__name__}: {str(exc)[:300]}")
            raise
        self._inbox_put(key, "processed")

    def _ingest_update(self, update: dict[str, Any]) -> None:
        raw_id = update.get("update_id")
        if type(raw_id) is not int or raw_id < 0 or len(str(raw_id)) > 20:
            # Production updates must carry a genuine integer ID so durable
            # receipt, replay detection and offset ordering remain effective.
            # Never process an unidentifiable command outside the inbox.
            raise RuntimeError("Telegram update lacks a valid integer update_id; update rejected.")
        key = str(raw_id)
        if raw_id < self.offset:
            # A previously acknowledged update may be redelivered after its
            # terminal inbox record was evicted. The offset remains the durable
            # dedup watermark; do not replay or regress it.
            return
        record = self._inbox.get(key)
        if record is not None and record.get("status") in {
            "queued", "processed", "failed", "interrupted",
        }:
            # Already handed to a handler (or terminal): never run twice.
            self._save_offset(raw_id + 1)
            return
        ok, chat_id = self.authorized(update)
        if not ok or chat_id is None:
            self._save_offset(raw_id + 1)
            return
        if record is None:
            self._inbox_put(key, "received", update=update)
        # The receipt is durable now, so advancing the offset cannot lose the
        # update: recovery replays "received" records after a crash.
        self._save_offset(raw_id + 1)
        self._run_inbox_update(key)

    def authorized(self, update: dict[str, Any]) -> tuple[bool, int | None]:
        message = update.get("message") or update.get("callback_query") or {}
        user = message.get("from") or {}
        chat = message.get("chat") or (message.get("message") or {}).get("chat") or {}
        user_id = user.get("id")
        chat_id = chat.get("id")
        authorized = (
            type(self.owner_id) is int and self.owner_id > 0
            and type(user_id) is int and type(chat_id) is int
            and user_id == self.owner_id == chat_id
            and chat.get("type") == "private"
        )
        return authorized, chat_id if type(chat_id) is int else None

    def _require_agent(self, role: str) -> None:
        if role not in AGENT_ROLES:
            raise RuntimeError("Неизвестная роль агента.")
        if is_agent_paused(role):
            raise RuntimeError(f"Агент {AGENT_LABELS[role]} приостановлен. Возобнови его в разделе «🤖 Агенты».")

    def _show_agents(self, chat_id: int, message_id: int | None = None) -> None:
        items = list_tasks(self.root)
        summaries = list_agent_summaries()
        lines = ["🤖 Агенты AI Team", ""]
        for summary in summaries:
            role = summary["role"]
            status = "⏸ ПАУЗА" if summary["paused"] else "🟢 Активен"
            lines.append(f"{status} · {summary['label']}")
            active = active_task_for_role(items, role)
            if active:
                lines.append(f"  Задача: {str(active.get('title') or active.get('id'))[:90]} ({active.get('status')})")
                stage = active.get("active_stage") or active.get("interrupted_stage") or active.get("pause_stage")
                if stage:
                    lines.append(f"  Этап: {str(stage)[:60]}")
                lines.append(f"  Обновлено: {str(active.get('updated_at') or '')[:19].replace('T', ' ')}")
            lines.append(f"  Успехи: {summary['successes']} · Ошибки: {summary['failures']}")
        self._reply(chat_id, message_id, "\n".join(lines), agent_list_keyboard(summaries))

    def _show_agent_detail(self, chat_id: int, message_id: int | None, role: str) -> None:
        summary = agent_summary(role)
        active = active_task_for_role(list_tasks(self.root), role)
        status = "⏸ Приостановлен" if summary["paused"] else "🟢 Активен"
        lines = [f"🤖 {summary['label']}", status, "", summary["description"], "",
                 f"Успешно: {summary['successes']}", f"С ошибкой: {summary['failures']}"]
        if summary.get("paused_at"):
            lines.append(f"На паузе с: {summary['paused_at']}")
        if summary.get("last_result_at"):
            lines.append(f"Последний результат: {summary['last_result_at']}")
        if summary.get("last_error"):
            lines.extend(["", "Последняя ошибка:", summary['last_error'][:400]])
        if active:
            lines.extend(["", "Связанная задача:", task_summary(active)[:1000]])
            stage = active.get("active_stage") or active.get("interrupted_stage") or active.get("pause_stage")
            if stage:
                lines.append(f"Текущий этап: {str(stage)[:80]}")
        self._reply(chat_id, message_id, "\n".join(lines), agent_detail_keyboard(role, summary["paused"]))

    def _pause_agent(self, chat_id: int, message_id: int | None, role: str) -> None:
        set_agent_paused(role, True, "Приостановлен владельцем через Telegram")
        self._reply(chat_id, message_id,
                    f"⏸ Агент {AGENT_LABELS[role]} приостановлен. Новые операции этой роли не начнутся.",
                    agent_detail_keyboard(role, True))

    def _resume_agent(self, chat_id: int, message_id: int | None, role: str) -> None:
        set_agent_paused(role, False)
        self._reply(chat_id, message_id,
                    f"▶️ Агент {AGENT_LABELS[role]} возобновлён.",
                    agent_detail_keyboard(role, False))

    def _show_stats(self, chat_id: int, message_id: int | None = None) -> None:
        items = list_tasks(self.root)
        lines = ["📈 Статистика AI Team", "", format_task_stats(items), "", "По агентам:"]
        for summary in list_agent_summaries():
            state = "⏸ пауза" if summary["paused"] else "активен"
            lines.append(
                f"• {summary['label']}: {state}; успехи {summary['successes']}; ошибки {summary['failures']}"
            )
        metrics = event_metrics(self.events.tail(1000))
        lines.extend([
            "", "Измерения по журналу событий:",
            f"Успешно завершено: {metrics['tasks_completed']}",
            f"Ошибки: {metrics['tasks_failed']}",
            f"Повторные попытки: {metrics['retries']}",
            f"Router запросы/ошибки: {metrics['router_requests']}/{metrics['router_failures']}",
        ])
        if metrics["stage_durations"]:
            lines.append("Среднее время этапов:")
            for stage, values in sorted(metrics["stage_durations"].items()):
                lines.append(
                    f"• {stage}: {format_duration(values['average_seconds'])} "
                    f"({values['count']} замеров)"
                )
        else:
            lines.append("Времена этапов пока не измерены: недостаточно пар start/completed.")
        if metrics["average_task_seconds"] is not None:
            lines.append(f"Среднее время задачи: {format_duration(metrics['average_task_seconds'])}")
        else:
            lines.append("Среднее время задачи: пока нет завершённых замеров в журнале.")
        if metrics["average_queue_wait_seconds"] is not None:
            lines.append(f"Среднее ожидание перед запуском: {format_duration(metrics['average_queue_wait_seconds'])}")
        else:
            lines.append("Время ожидания в очереди: пока нет замеров.")
        if metrics["average_router_latency_seconds"] is not None:
            lines.append(f"Средняя задержка Router: {format_duration(metrics['average_router_latency_seconds'])}")
        if metrics["measured_router_tokens"] is not None:
            lines.append(f"Фактически полученные Router tokens: {metrics['measured_router_tokens']}")
        if metrics["worker_performance"]:
            lines.append("Производительность по ролям:")
            for role, values in sorted(metrics["worker_performance"].items()):
                lines.append(
                    f"• {role}: {values['completed_stages']} этапов; "
                    f"среднее {format_duration(values['average_stage_seconds'])}"
                )
        if metrics["router_models"]:
            lines.append("Router модели (только собранные данные):")
            for model, values in sorted(metrics["router_models"].items()):
                lines.append(
                    f"• {model}: {values['calls']} вызовов; {values['tokens']} tokens"
                )
        lines.append("Стоимость не показывается: достоверная цена провайдера не измеряется.")
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": [
            [{"text": "🔄 Обновить", "callback_data": "home:stats"},
             {"text": "📊 Dashboard", "callback_data": "home:dashboard"}],
            [{"text": "🏠 Меню", "callback_data": "home:menu"}],
        ]})


    def _home(self, chat_id: int, message_id: int | None = None) -> None:
        text = (
            "🤖 AI TEAM · CONTROL CENTER\n\n"
            "Управление задачами, автономным dispatcher и наблюдение за реальными событиями проекта.\n"
            "Все разделы показывают реальные данные локальных компонентов; секреты не выводятся.\n\n"
            "Выбери раздел:"
        )
        if message_id is None:
            self.api.send(chat_id, text, main_keyboard())
        else:
            self.api.edit(chat_id, message_id, text, main_keyboard())

    def _autonomy_status_block(self) -> list[str]:
        """Single read-only source for /supervisor, autonomy screen and dashboard.

        Never substitutes legacy RuntimeMonitor state for Supervisor state; when
        Supervisor state is unavailable the UI says so honestly and still opens.
        """
        try:
            status = collect_autonomy_status(self.root)
            report = format_autonomy_report(status)
            if not isinstance(report, str) or not report.strip():
                raise RuntimeError("пустой отчёт автономности")
            return report.splitlines()
        except Exception:  # noqa: BLE001 — панель обязана открываться при сбое state
            return [
                "🛰 Автономия AI Team", "",
                "Состояние автономии временно недоступно (ошибка чтения Supervisor state).",
                "Локально проверь: scripts/ai-team-service doctor",
            ]

    def _show_status(self, chat_id: int, message_id: int | None = None) -> None:
        self._show_dashboard(chat_id, message_id)

    def _show_dashboard(self, chat_id: int, message_id: int | None = None) -> None:
        items = list_tasks(self.root)
        snapshot = self.monitor.snapshot(items)
        events = self.events.tail(100)
        active = [item for item in items if item.get("status") in TASK_ACTIVE_STATUSES]
        completed = sum(1 for item in items if item.get("status") == "reviewed" and (
            item.get("auto_pipeline") is not True or item.get("auto_pipeline_complete") is True
        ))
        errors = sum(1 for item in items if item.get("status") in TASK_RETRYABLE_STATUSES)
        lines = [
            "📊 AI TEAM · DASHBOARD", "",
            f"Проект: {self.root.name}",
            f"Путь: {self.root}",
        ]
        lines.extend(self._autonomy_status_block())
        lines.extend([
            "",
            f"Активные задачи: {len(active)}",
            f"Завершённые: {completed}",
            f"Ошибки: {errors}",
            "",
            "Дополнительная диагностика старого RuntimeMonitor (не источник статуса AUTONOMY 3.0):",
        ])
        heartbeat = snapshot.get("heartbeat_at")
        if heartbeat:
            lines.append(
                f"Heartbeat: {str(heartbeat)[:19].replace('T', ' ')} "
                f"({format_duration(snapshot.get('heartbeat_age_seconds'))} назад)"
            )
        if snapshot.get("last_error"):
            lines.extend(["", "Последняя ошибка dispatcher:", snapshot["last_error"][:350]])
        try:
            from ai_team.route_readiness import vision_status_lines
            lines.extend(vision_status_lines(self.root))
        except Exception:  # noqa: BLE001 — dashboard must not fail on config
            lines.append("Vision: VISION_UNAVAILABLE (диагностика недоступна)")
        workers_detail = snapshot.get("workers_detail") or []
        if workers_detail:
            lines.extend(["", "Воркеры:"])
            status_marks = {
                "working": "🟢", "slow": "🟠", "stale_heartbeat": "🟡",
                "dead": "⚫", "unknown": "❓",
            }
            for rec in workers_detail[:8]:
                mark = status_marks.get(str(rec.get("status")), "•")
                task_ref = str(rec.get("task_id") or "—")
                lines.append(
                    f"{mark} {rec.get('kind')} {task_ref} · "
                    f"{str(rec.get('stage') or '?')} · "
                    f"пульс {format_duration(rec.get('heartbeat_age_seconds'))} · "
                    f"живёт {format_duration(rec.get('duration_seconds'))} · "
                    f"lock {'да' if rec.get('lock_held') else 'нет'}"
                )
        pending_recovery = snapshot.get("pending_recovery") or []
        if pending_recovery:
            lines.extend(["", "Ожидают восстановления (lock свободен):"])
            for entry in pending_recovery[:5]:
                lines.append(
                    f"• {entry.get('id')} · {entry.get('stage')} · "
                    f"{format_duration(entry.get('age_seconds'))}"
                )
        hung_tasks = snapshot.get("hung_tasks") or []
        if hung_tasks:
            lines.extend(["", "Долгие этапы с живым lock (slow/stuck):"])
            for entry in hung_tasks[:3]:
                lines.append(
                    f"• {entry.get('id')} · {entry.get('stage')} · "
                    f"{format_duration(entry.get('age_seconds'))}"
                )
        recovery = snapshot.get("recovery")
        if isinstance(recovery, dict) and recovery.get("last_run_at"):
            lines.append(
                f"Последнее восстановление: {str(recovery.get('last_run_at'))[:19].replace('T', ' ')} "
                f"(восстановлено {recovery.get('recovered', 0)}, "
                f"уведомлений о зависших: {recovery.get('hung_notified', 0)})"
            )
        lines.extend(["", "Текущая работа:"])
        for item in active[:5]:
            stage = str(item.get("active_stage") or item.get("status"))
            role = {"plan": "planner", "execute": "coder", "review": "reviewer"}.get(stage, "agent")
            stage_events = [
                event for event in events
                if event.get("task_id") == item.get("id")
                and event.get("type") == "task.stage_started"
                and (event.get("payload") or {}).get("stage") == stage
            ]
            elapsed = None
            if stage_events:
                try:
                    began = datetime.fromisoformat(str(stage_events[-1]["at"]).replace("Z", "+00:00"))
                    elapsed = max(0, (datetime.now(timezone.utc) - began).total_seconds())
                except (KeyError, TypeError, ValueError):
                    pass
            if elapsed is None:
                try:
                    updated = datetime.fromisoformat(str(item.get("updated_at")).replace("Z", "+00:00"))
                    elapsed = max(0, (datetime.now(timezone.utc) - updated).total_seconds())
                except (TypeError, ValueError):
                    elapsed = None
            lines.append(
                f"• {str(item.get('title') or item.get('id'))[:70]} · {role}/{stage} · "
                f"{format_duration(elapsed)} · {item.get('id')}"
            )
        if not active:
            lines.append("• Нет выполняющихся TaskStore этапов.")
        if snapshot.get("long_running_tasks"):
            lines.extend(["", "⚠️ Долгие этапы (более 15 минут):"])
            lines.extend(
                f"• {item['id']} · {item['stage']} · {format_duration(item['age_seconds'])} · "
                f"{'lock удерживается' if item['lock_held'] else 'lock свободен — возможно зависание'}"
                for item in snapshot["long_running_tasks"][:5]
            )
        router_events = [event for event in events if str(event.get("type", "")).startswith("router.")]
        router_failures = sum(1 for event in router_events if event.get("type") == "router.failed")
        router_installed = (TEAM_ROOT / "llm_router.py").is_file()
        last_router = router_events[-1] if router_events else None
        if not router_installed:
            router_state = "модуль не найден"
        elif last_router and last_router.get("type") == "router.failed":
            router_state = "последний запрос завершился ошибкой"
        elif last_router and last_router.get("type") == "router.completed":
            router_state = "последний запрос успешно завершён"
        else:
            router_state = "нет измеренных запросов в текущей истории"
        router_detail = ""
        if last_router:
            router_payload = last_router.get("payload") if isinstance(last_router.get("payload"), dict) else {}
            router_detail = str(
                router_payload.get("error")
                or (str(router_payload.get("provider") or "") + "/" + str(router_payload.get("model") or "")).strip("/")
            )
        lines.extend([
            "",
            f"Router: {router_state}; ошибки в последних событиях: {router_failures}",
            f"Последний результат Router: {router_detail[:140] or '—'}",
            "Доступность удалённых provider endpoint в данный момент не проверяется сетевым probe.",
        ])
        latest = events[-1] if events else None
        if latest:
            payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
            summary = payload.get("error") or payload.get("title") or payload.get("stage") or payload.get("agent") or ""
            lines.extend(["", f"Последнее событие: #{latest.get('id')} {latest.get('type')} · {str(summary)[:120]}"])
        else:
            lines.extend(["", "Системных событий пока нет."])
        keyboard = {"inline_keyboard": [
            [{"text": "🔄 Обновить", "callback_data": "home:dashboard"},
             {"text": "🛰 События", "callback_data": "home:events"}],
            [{"text": "⚙️ Автономность", "callback_data": "home:autonomy"},
             {"text": "⚠️ Зависшие", "callback_data": "home:stale"}],
            [{"text": "📋 Задачи", "callback_data": "home:tasks"},
             {"text": "🏠 Меню", "callback_data": "home:menu"}],
        ]}
        self._reply(chat_id, message_id, "\n".join(lines), keyboard)

    def _show_autonomy(self, chat_id: int, message_id: int | None = None) -> None:
        lines = [
            "⚙️ АВТОНОМНОСТЬ · AUTONOMY 3.0",
            "",
            "\n".join(self._autonomy_status_block()),
            "",
            "Состояние берётся из единого Supervisor state; PID и heartbeat проверяются по процессам.",
            "Запуск, остановка и перезапуск выполняются локально на устройстве:",
            "./scripts/ai-team-service start | stop | restart",
            "",
            "Старые кнопки watch-all отключены: они не должны запускать второй Dispatcher.",
        ]
        self._reply(chat_id, message_id, "\n".join(lines), autonomy_keyboard())

    def _show_events(
        self, chat_id: int, message_id: int | None = None, page: int = 0,
        task_id: str | None = None,
    ) -> None:
        items = self.events.tail(250)
        if task_id:
            items = [event for event in items if event.get("task_id") == task_id]
        items.reverse()
        page_size = 8
        total_pages = max(1, (len(items) + page_size - 1) // page_size)
        page = max(0, min(page, total_pages - 1))
        selected = items[page * page_size:(page + 1) * page_size]
        title = f"🛰 СОБЫТИЯ ЗАДАЧИ {task_id}" if task_id else "🛰 СИСТЕМНЫЕ СОБЫТИЯ"
        lines = [title, f"Страница {page + 1}/{total_pages}", ""]
        if not selected:
            lines.append("Событий для этого фильтра нет.")
        for event in selected:
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            detail = (
                payload.get("error") or payload.get("title") or payload.get("stage")
                or payload.get("agent") or payload.get("reason") or payload.get("state") or ""
            )
            stamp = str(event.get("at") or "")[:19].replace("T", " ")
            lines.append(
                f"#{event.get('id')} · {stamp}\n{event.get('type')} · "
                f"{str(detail)[:180]} · task {event.get('task_id') or '—'}"
            )
        if task_id:
            rows = [[
                {"text": "⬅️ Назад", "callback_data": f"task:{task_id}"},
                {"text": "🔄 Обновить", "callback_data": f"events:task:{task_id}:{page}"},
            ]]
        else:
            rows = [[
                {"text": "⬅️", "callback_data": f"events:page:{max(0, page - 1)}"},
                {"text": f"{page + 1}/{total_pages}", "callback_data": f"events:page:{page}"},
                {"text": "➡️", "callback_data": f"events:page:{min(total_pages - 1, page + 1)}"},
            ]]
        rows.extend([
            [{"text": "🔄 Обновить", "callback_data": "home:events"},
             {"text": "📊 Dashboard", "callback_data": "home:dashboard"}],
            [{"text": "🏠 Меню", "callback_data": "home:menu"}],
        ])
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    def _show_system_log(self, chat_id: int, message_id: int | None = None) -> None:
        keyboard = {"inline_keyboard": [
            [{"text": "🔄 Обновить", "callback_data": "home:syslogs"},
             {"text": "🛰 Автономность", "callback_data": "home:autonomy"}],
            [{"text": "🏠 Меню", "callback_data": "home:menu"}],
        ]}
        unavailable_text = (
            "📜 ЖУРНАЛ SUPERVISOR · AUTONOMY 3.0\n\n"
            "Журнал Supervisor недоступен: путь или каталог состояния небезопасны "
            "(symlink) либо не читаются."
        )
        try:
            path = supervisor_log_path(self.root)
            if path.is_symlink() or path.parent.is_symlink():
                self._reply(chat_id, message_id, unavailable_text, keyboard)
                return
            if not path.exists() and not path.is_symlink():
                content = "Журнал Supervisor ещё не создан. Проверь scripts/ai-team-service status и doctor."
                self._reply(chat_id, message_id, "📜 ЖУРНАЛ SUPERVISOR · AUTONOMY 3.0\n\n" + content, keyboard)
                return
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(str(path), flags)
            try:
                st_info = os.fstat(fd)
                import stat as _stat
                if not _stat.S_ISREG(st_info.st_mode):
                    self._reply(chat_id, message_id, unavailable_text, keyboard)
                    return
                size = st_info.st_size
                if size == 0:
                    content = "Журнал Supervisor пока пуст."
                else:
                    window = min(size, 16384)
                    os.lseek(fd, size - window, os.SEEK_SET)
                    raw = bytearray()
                    while len(raw) < window:
                        chunk_bytes = os.read(fd, window - len(raw))
                        if not chunk_bytes:
                            break
                        raw.extend(chunk_bytes)
                    decoded = bytes(raw).decode("utf-8", errors="replace")
                    if size > window and "\n" in decoded:
                        decoded = decoded.split("\n", 1)[1]
                    safe_text = _redact_secrets(decoded)
                    lines = [line for line in safe_text.splitlines() if line.strip()]
                    chosen: list[str] = []
                    total_chars = 0
                    for line in reversed(lines):
                        if len(line) > 1500:
                            line = line[:1500] + "…"
                        extra = len(line) + (1 if chosen else 0)
                        if chosen and total_chars + extra > 3000:
                            break
                        chosen.append(line)
                        total_chars += extra
                    content = "\n".join(reversed(chosen)) if chosen else "Журнал Supervisor пока пуст."
            finally:
                os.close(fd)
        except (OSError, RuntimeError):
            self._reply(chat_id, message_id, unavailable_text, keyboard)
            return
        self._reply(chat_id, message_id, "📜 ЖУРНАЛ SUPERVISOR · AUTONOMY 3.0\n\n" + content[:3200], keyboard)

    def _show_stale_tasks(self, chat_id: int, message_id: int | None = None) -> None:
        snapshot = self.monitor.snapshot(list_tasks(self.root))
        lines = ["⚠️ ПРОВЕРКА ЗАВИСШИХ ЗАДАЧ", ""]
        for item in snapshot["long_running_tasks"]:
            note = "lock удерживается; возможно медленный или зависший этап" if item["lock_held"] else "lock свободен; вероятна остановка процесса"
            lines.append(
                f"• {item['id']} · {item['stage']} · {format_duration(item['age_seconds'])} назад · {note}"
            )
        if not snapshot["long_running_tasks"]:
            lines.append("Этапов старше 15 минут не обнаружено.")
        lines.append("Статус основан на TaskStore, heartbeat и проверке межпроцессной блокировки.")
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": [
            [{"text": "🔄 Обновить", "callback_data": "home:stale"},
             {"text": "📊 Dashboard", "callback_data": "home:dashboard"}],
            [{"text": "🏠 Меню", "callback_data": "home:menu"}],
        ]})

    def _poll_system_events(self) -> None:
        control = self.monitor.read_control()
        try:
            self.monitor.note_dispatcher_stall()
        except (OSError, RuntimeError, ValueError):
            pass
        events = self.events.read_events(self.event_cursor, limit=100)
        if not events:
            return
        last_cursor = int(events[-1].get("id", self.event_cursor) or self.event_cursor)
        next_cursor = last_cursor
        if control.get("notifications"):
            important = [
                event for event in events
                if event.get("type") in {
                    "task.failed", "task.completed", "task.paused", "router.failed",
                    "worker.recovered", "worker.hung", "dispatcher.stalled",
                }
            ]
            if important:
                # Keep a Telegram post compact. Unsent events remain behind the durable
                # cursor and will be delivered in a later poll rather than being dropped.
                batch = important[:6]
                lines = ["🔔 AI TEAM · СОБЫТИЯ"]
                for event in batch:
                    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
                    kind = str(event.get("type"))
                    icon = (
                        "❌" if kind in {"task.failed", "router.failed"}
                        else "✅" if kind == "task.completed"
                        else "🔄" if kind == "worker.recovered"
                        else "⚠️" if kind in {"worker.hung", "dispatcher.stalled"}
                        else "⏸"
                    )
                    title = str(payload.get("title") or event.get("task_id") or "Задача")
                    detail = str(payload.get("error") or payload.get("reason") or payload.get("stage") or "")
                    lines.append(f"{icon} {title[:100]} · {kind}")
                    if detail:
                        lines.append(detail[:220])
                remaining = len(important) - len(batch)
                batch_cursor = int(batch[-1].get("id", self.event_cursor) or self.event_cursor)
                lines.append(
                    f"Открой «Системные события» для полной хронологии. "
                    f"Новые события до #{batch_cursor}."
                )
                if remaining:
                    lines.append(f"В очереди уведомлений осталось: {remaining}.")
                    next_cursor = batch_cursor
                self.api.send(self.owner_id, "\n".join(lines), main_keyboard())
        self.events.save_cursor(next_cursor)
        self.event_cursor = next_cursor


    def _show_supervisor(self, chat_id: int, message_id: int | None = None) -> None:
        text = "\n".join(self._autonomy_status_block())
        text += (
            "\n\nКоманды: /status — полная сводка, /queue — очередь операций. "
            "Локально: scripts/ai-team-service status | doctor | logs"
        )
        self._reply(chat_id, message_id, text, autonomy_keyboard("home:supervisor"))

    def _show_tasks(
        self, chat_id: int, message_id: int | None = None, *, reset: bool = False,
    ) -> None:
        if reset:
            self.task_filter, self.task_page, self.task_search = "all", 0, ""
        if message_id is not None:
            self.task_view_message_id, self.task_view_chat_id = message_id, chat_id
        elif self.task_view_chat_id != chat_id:
            self.task_view_message_id, self.task_view_chat_id = None, chat_id
        items = list_tasks(self.root)
        statuses = TASK_FILTER_STATUSES[self.task_filter]
        count = sum(
            1 for item in items
            if (statuses is None or item.get("status") in statuses)
            and (not self.task_search or self.task_search.casefold() in " ".join(
                str(item.get(key) or "") for key in ("id", "title", "request", "status", "error")
            ).casefold())
        )
        self.task_page = min(self.task_page, max(0, (count - 1) // TASK_PAGE_SIZE))
        text, keyboard = _render_tasks(items, self.task_filter, self.task_page, self.task_search)
        self._reply(chat_id, self.task_view_message_id, text, keyboard)

    def _show_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        item = load_task(self.root, task_id)
        self._reply(chat_id, message_id, task_summary(item), task_keyboard(item))

    def _show_task_logs(
        self,
        chat_id: int,
        message_id: int | None,
        task_id: str,
        section: str,
        page: int = 0,
    ) -> None:
        if section not in TASK_LOG_SECTIONS:
            raise RuntimeError("Неизвестный раздел журналов задачи.")
        item = load_task(self.root, task_id)
        if section == "history":
            events = item.get("history", [])
            content = "\n".join(
                f"{event.get('revision', '?')} · {event.get('from') or '—'} → "
                f"{event.get('to', '?')} · {str(event.get('at') or '')[:19]}"
                for event in events if isinstance(event, dict)
            )
        elif section == "plan":
            content = str(item.get("plan") or "")
        elif section == "execution":
            content = str(item.get("execution_report") or "")
        elif section == "review":
            content = str(item.get("review_report") or "")
        else:
            content = str(item.get("error") or "")
        content = _redact_secrets(content.strip())
        if not content:
            content = "Для этого этапа пока нет сохранённого содержимого."
        page_count = max(1, (len(content) + TASK_LOG_PAGE_CHARS - 1) // TASK_LOG_PAGE_CHARS)
        page = max(0, min(int(page), page_count - 1))
        excerpt = content[page * TASK_LOG_PAGE_CHARS:(page + 1) * TASK_LOG_PAGE_CHARS]
        updated = str(item.get("updated_at") or "")[:19].replace("T", " ")
        header = (
            f"📜 {TASK_LOG_SECTIONS[section]} · {str(item.get('title') or task_id)[:100]}\n"
            f"ID: {task_id} · Статус: {item.get('status', '?')}\n"
            f"Обновлено: {updated or '—'} · Страница {page + 1}/{page_count}\n\n"
        )
        self._reply(
            chat_id, message_id, header + excerpt,
            task_logs_keyboard(task_id, section, page, page_count),
        )

    def _reply(self, chat_id: int, message_id: int | None, text: str,
               keyboard: dict[str, Any] | None) -> None:
        if message_id is None or len(text) > MAX_TELEGRAM_TEXT:
            self.api.send(chat_id, text, keyboard)
        else:
            self.api.edit(chat_id, message_id, text, keyboard)

    def _perform(self, chat_id: int, message_id: int | None, label: str,
                 *args: str, timeout: int = 1800, task_id: str | None = None,
                 agent_role: str | None = None) -> None:
        if agent_role:
            self._require_agent(agent_role)
        self._enqueue_job("cli", chat_id, message_id, label,
                          {"args": list(args), "timeout": timeout, "task_id": task_id,
                           "agent_role": agent_role})

    def _perform_sync(self, chat_id: int, message_id: int | None, label: str,
                      *args: str, timeout: int = 1800, task_id: str | None = None,
                      agent_role: str | None = None) -> int:
        self._reply(chat_id, message_id, f"⏳ {label}. Оркестратор выполняет операцию на устройстве…", None)
        code, output = _run_cli(self.root, *args, timeout=timeout)
        if agent_role:
            record_agent_result(agent_role, code == 0, "" if code == 0 else output[:500])
        result = ("✅ Готово" if code == 0 else f"⚠️ Операция завершилась с кодом {code}") + "\n\n" + output[:1700]
        if task_id:
            try:
                item = load_task(self.root, task_id)
                combined = result + "\n\n" + task_summary(item)[:1700]
                self._reply(chat_id, message_id, combined, task_keyboard(item))
                return code
            except Exception:
                pass
        self._reply(chat_id, message_id, result, main_keyboard())
        return code

    def _new_task(self, chat_id: int) -> None:
        self.pending_task_search = False
        if is_agent_paused("planner"):
            self.api.send(chat_id, "⏸ Planner приостановлен. Возобнови агента в разделе «🤖 Агенты».", main_keyboard())
            return
        self.pending_new_task = True
        self.api.send(
            chat_id,
            "➕ Новая задача\n\n"
            "Одним сообщением опиши, что нужно сделать в проекте.\n"
            "Сначала будет создан только план через разрешённый бесплатный Router. Codex не запускается, файлы проекта не меняются.\n\n"
            "Отправь /cancel, чтобы отменить ввод. Не вставляй API-ключи, пароли и токены.",
        )

    def _create_plan(self, chat_id: int, request: str, *, from_user: bool = True) -> str | None:
        self._require_agent("planner")
        maximum = 4000 if from_user else MAX_QUEUED_PLAN_CHARS
        if not request.strip() or len(request) > maximum:
            if from_user:
                self.api.send(chat_id, "Текст задачи должен содержать от 1 до 4000 символов. Попробуй ещё раз или /cancel.")
                return None
            raise RuntimeError(f"Текст повторной задачи должен содержать от 1 до {maximum} символов.")
        return self._enqueue_job("plan", chat_id, None, "Создание плана", {"request": request})

    def _create_plan_sync(self, chat_id: int, request: str) -> int:
        self._require_agent("planner")
        directory = task_state_dir(self.root) / "telegram-inbox"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.is_symlink():
            raise RuntimeError("Каталог входящих задач не должен быть symlink.")
        title = next((line.strip() for line in request.splitlines() if line.strip()), "Задача из Telegram")[:180]
        fd, filename = tempfile.mkstemp(prefix="telegram-task-", suffix=".txt", dir=directory)
        task_file = Path(filename)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(request)
                stream.flush()
                os.fsync(stream.fileno())
            before = {item["id"] for item in list_tasks(self.root)}
            progress = self.api.send(chat_id, "⏳ Создаю план через Router. Codex не используется, файлы проекта не изменяются…")
            progress_id = progress.get("message_id") if isinstance(progress, dict) else None
            code, output = _run_cli(
                self.root, "plan", "--title", title, "--task-file", str(task_file),
                "--planner", "router", "--reviewer", "router", timeout=1800,
            )
            record_agent_result("planner", code == 0, "" if code == 0 else output[:500])
            current = list_tasks(self.root)
            created = next((item for item in current if item["id"] not in before), None)
            if created:
                # Vision 1.0: staged images become part of the task record so
                # they survive restarts and remain available to agents.
                try:
                    self._attach_pending_images(chat_id, created["id"])
                except Exception as exc:  # noqa: BLE001
                    self.api.send(chat_id, f"Изображения не прикреплены: "
                                           f"{type(exc).__name__}: {str(exc)[:200]}")
            result = ("✅ Планирование завершено" if code == 0 else f"⚠️ Планирование остановлено (код {code})")
            if created:
                final_text = result + "\n\n" + output[:1300] + "\n\n" + task_summary(created)[:1900]
                self._reply(chat_id, progress_id, final_text, task_keyboard(created))
            else:
                self._reply(chat_id, progress_id, result + "\n\n" + output[:3500], main_keyboard())
            return code
        finally:
            try:
                task_file.unlink(missing_ok=True)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Vision 1.0: Telegram image intake → private staging store → Router
    # vision analysis → plan with attached images. No text/paid fallback.
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_image(message: dict[str, Any]) -> tuple[str, str | None, str] | None:
        """Return (file_id, declared_mime, kind) for photo/ image documents."""
        photo = message.get("photo")
        if isinstance(photo, list) and photo:
            chosen: tuple[int, dict[str, Any]] | None = None
            for entry in photo:
                if not isinstance(entry, dict) or not isinstance(entry.get("file_id"), str):
                    continue
                area = (entry.get("width") or 0) * (entry.get("height") or 0)
                if chosen is None or area > chosen[0]:
                    chosen = (area, entry)
            if chosen is not None:
                file_id = chosen[1]["file_id"]
                if 0 < len(file_id) <= 128:
                    return file_id, None, "photo"
        document = message.get("document")
        if isinstance(document, dict):
            mime = document.get("mime_type")
            file_id = document.get("file_id")
            if (isinstance(mime, str) and mime.startswith("image/")
                    and mime != "image/svg+xml"
                    and isinstance(file_id, str) and 0 < len(file_id) <= 128):
                return file_id, mime, "document"
        return None

    def _receive_image(self, message: dict[str, Any], chat_id: int) -> None:
        from ai_team import attachments as attachment_store

        extracted = self._extract_image(message)
        if extracted is None:
            return
        file_id, declared_mime, kind = extracted
        if len(self.pending_images) >= attachment_store.MAX_ATTACHMENTS_PER_TASK:
            self.api.send(
                chat_id,
                f"Достигнут лимит изображений на задачу "
                f"({attachment_store.MAX_ATTACHMENTS_PER_TASK}). Создай задачу "
                "или /cancel.",
                main_keyboard())
            return
        data = self.api.download(file_id, attachment_store.MAX_IMAGE_BYTES + 1)
        if len(data) > attachment_store.MAX_IMAGE_BYTES:
            self.api.send(
                chat_id,
                f"Изображение слишком большое "
                f"(лимит {attachment_store.MAX_IMAGE_BYTES // (1024 * 1024)} МБ).")
            return
        actual_mime = attachment_store.sniff_image(data)
        if actual_mime is None:
            self.api.send(
                chat_id,
                "Файл не распознан как изображение (jpeg/png/webp/gif) "
                "или повреждён.")
            return
        sender = message.get("from")
        origin_id = sender.get("id") if isinstance(sender, dict) else "unknown"
        record = attachment_store.save_image(
            self.root, "staging", data,
            declared_mime=declared_mime,
            source="telegram",
            origin=f"telegram:{origin_id}",
            note=f"kind={kind};declared={declared_mime or 'photo'}",
        )
        self.pending_images.append(record)
        attachment_store.save_pending(self.root, self.pending_images)
        caption = str(message.get("caption") or "").strip()
        size_kb = max(1, int(record["bytes"]) // 1024)
        if caption:
            self.api.send(
                chat_id,
                f"🖼 Изображение принято ({record['mime']}, {size_kb} КБ). "
                "Анализирую через Router…")
            paths = [str(attachment_store.pending_file(self.root, rec))
                     for rec in self.pending_images]
            self._enqueue_job(
                "vision", chat_id, None, "Анализ изображения",
                {"instruction": caption[:4000], "paths": paths},
            )
        else:
            self.api.send(
                chat_id,
                f"🖼 Изображение принято ({record['mime']}, {size_kb} КБ; "
                f"{len(self.pending_images)}/{attachment_store.MAX_ATTACHMENTS_PER_TASK}).\n"
                "Пришли текстом, что с ним сделать — задача создастся с анализом "
                "изображения. /cancel — отменить.",
                main_keyboard())

    def _begin_vision_with_instruction(self, chat_id: int, instruction: str) -> None:
        from ai_team import attachments as attachment_store

        if not self.pending_images:
            return
        paths = [str(attachment_store.pending_file(self.root, rec))
                 for rec in self.pending_images]
        try:
            self._enqueue_job(
                "vision", chat_id, None, "Анализ изображения",
                {"instruction": instruction[:4000], "paths": paths},
            )
        except Exception as exc:  # noqa: BLE001
            self.api.send(chat_id, f"Не удалось поставить анализ в очередь: "
                                   f"{type(exc).__name__}: {str(exc)[:200]}")
            return
        self.api.send(
            chat_id,
            f"🖼 Принял инструкцию к {len(paths)} изображению(ям). Анализ через "
            "Router и создание задачи — отдельными сообщениями; очередь: /queue.")

    def _vision_sync(self, chat_id: int, payload: dict[str, Any]) -> int:
        from ai_team import attachments as attachment_store

        instruction = str(payload.get("instruction") or "").strip()
        # Payload paths are the enqueue-time snapshot; the staging store is
        # the source of truth at execution time (images may have arrived
        # after the job was queued).
        paths = [str(item) for item in payload.get("paths") or []]
        try:
            for record in attachment_store.load_pending(self.root):
                candidate = str(attachment_store.pending_file(self.root, record))
                if candidate not in paths:
                    paths.append(candidate)
        except attachment_store.AttachmentError:
            pass
        paths = [path for path in paths if Path(path).is_file()][:6]
        if not instruction or not paths:
            self.api.send(chat_id, "Пустой vision-запрос. Изображения сохранены — "
                                   "отправь инструкцию ещё раз или /cancel.")
            return 1
        progress = self.api.send(
            chat_id, f"🖼 Анализирую {len(paths)} изображение(я) через Router…")
        progress_id = progress.get("message_id") if isinstance(progress, dict) else None
        image_args = [flag for path in paths for flag in ("--image", path)]
        try:
            code, output = _run_cli(
                self.root, "vision",
                "--prompt", instruction[:4000], "--role", "planner",
                *image_args, timeout=600,
            )
        except Exception as exc:  # noqa: BLE001
            self.api.send(chat_id, f"Не удалось запустить анализ изображений: "
                                   f"{type(exc).__name__}: {str(exc)[:300]}")
            return 1
        output = _redact_secrets(output)
        if code == 0:
            analysis = output.strip()[:6000]
            request = (
                f"Задача из Telegram (изображений: {len(paths)})\n\n"
                f"Инструкция владельца:\n{instruction[:2000]}\n\n"
                f"АНАЛИЗ ИЗОБРАЖЕНИЙ (vision-модель Router):\n{analysis}")
            self._reply(chat_id, progress_id,
                        "✅ Анализ получен — создаю задачу с изображениями…",
                        main_keyboard())
            return self._create_plan(chat_id, request)
        if code == 2:
            self.api.send(
                chat_id,
                "🖼 Vision недоступен: подтверждённая бесплатная vision-модель "
                "не настроена. Изображения и инструкция сохранены — повтори "
                "позже. Перехода на текстовую или платную модель не выполняется. "
                "/cancel — отменить.")
            return code
        self.api.send(
            chat_id,
            f"⚠️ Анализ изображений остановлен (код {code}). Изображения "
            "сохранены; повтори позже или /cancel.")
        return code

    def _attach_pending_images(self, chat_id: int, task_id: str) -> int:
        """Bind staged images to a newly created task record (never lost)."""
        from ai_team import attachments as attachment_store
        from ai_team.task_store import TaskStore as _TaskStore

        if not self.pending_images:
            return 0
        store = _TaskStore(self.root)
        item = store.load(task_id)
        existing = list(item.get("attachments") or [])
        moved: list[dict[str, Any]] = []
        for record in list(self.pending_images):
            if len(existing) + len(moved) >= attachment_store.MAX_ATTACHMENTS_PER_TASK:
                break
            try:
                moved.append(attachment_store.rehome_record(
                    self.root, record, task_id))
            except attachment_store.AttachmentError:
                continue
        if not moved:
            return 0
        item["attachments"] = existing + moved
        store.save(item)
        moved_ids = {record["id"] for record in moved}
        self.pending_images = [record for record in self.pending_images
                               if record["id"] not in moved_ids]
        attachment_store.save_pending(self.root, self.pending_images)
        self.api.send(
            chat_id,
            f"🖼 Изображений прикреплено к задаче {task_id}: {len(moved)}.")
        return len(moved)

    def handle_message(self, message: dict[str, Any], chat_id: int) -> None:
        if self._extract_image(message) is not None:
            # Image intake comes before text: photo/documents are stored in
            # the private staging store and then chained to analysis/plan.
            try:
                self._receive_image(message, chat_id)
            except Exception as exc:  # noqa: BLE001 — never crash the update loop
                self.api.send(chat_id, f"Не удалось принять изображение: "
                                       f"{type(exc).__name__}: {str(exc)[:300]}")
            return
        text = str(message.get("text") or "").strip()
        if not text:
            document = message.get("document")
            if (isinstance(document, dict)
                    and isinstance(document.get("mime_type"), str)
                    and document["mime_type"].startswith("image/")):
                self.api.send(chat_id, "Файл-изображение не распознан (SVG или "
                                       "повреждён). Отправь обычное фото или PNG/JPEG/WebP/GIF.")
            return
        if text.startswith("/cancel"):
            self.pending_new_task = False
            self.pending_task_search = False
            self.pending_repo_add = False
            cleared = len(self.pending_images)
            self.pending_images = []
            if cleared:
                try:
                    from ai_team import attachments as attachment_store
                    attachment_store.discard_pending(self.root)
                except Exception:  # noqa: BLE001
                    pass
            self.api.send(
                chat_id,
                "Текущий ввод отменён."
                + (" Отложенные изображения удалены." if cleared else ""),
                main_keyboard())
            return
        if text.startswith("/"):
            command = text.split()[0].split("@", 1)[0].lower()
            if command not in {"/search", "/new"}:
                self.pending_new_task = False
                self.pending_task_search = False
                if command not in {"/repoadd"}:
                    self.pending_repo_add = False
            if command in {"/start", "/menu"}:
                self._home(chat_id)
            elif command == "/help":
                self._show_help(chat_id)
            elif command in {"/dashboard", "/status"}:
                self._show_dashboard(chat_id)
            elif command == "/supervisor":
                self._show_supervisor(chat_id)
            elif command == "/events":
                self._show_events(chat_id)
            elif command == "/autonomy":
                self._show_autonomy(chat_id)
            elif command in {"/tasks", "/list"}:
                self.pending_new_task = False
                self.pending_task_search = False
                self._show_tasks(chat_id, reset=True)
            elif command == "/search":
                query = text.partition(" ")[2].strip()
                if not query:
                    self.pending_new_task = False
                    self.pending_task_search = True
                    self.api.send(chat_id, "🔎 Поиск задач\n\nОтправь название, ID, статус или фрагмент ошибки. /cancel — отмена.")
                else:
                    self.pending_new_task = False
                    self.pending_task_search = False
                    self.task_search = query[:100]
                    self.task_page = 0
                    self._show_tasks(chat_id)
            elif command == "/agents":
                self._show_agents(chat_id)
            elif command == "/stats":
                self._show_stats(chat_id)
            elif command == "/queue":
                self._show_queue(chat_id)
            elif command == "/models":
                self._show_models(chat_id)
            elif command == "/routes":
                self.show_routes(chat_id)
            elif command == "/routercheck":
                self.show_router_diagnostics(chat_id)
            elif command == "/quota":
                self._perform(chat_id, None, "Читаю квоту Codex", "quota", timeout=30)
            elif command == "/doctor":
                self._perform(chat_id, None, "Проверяю локальную установку", "doctor", timeout=60)
            elif command == "/new":
                self._new_task(chat_id)
            else:
                self.api.send(chat_id, "Команды: /start, /help, /dashboard, /status, /events, /autonomy, /tasks, /list, /models, /agents, /stats, /queue, /routes, /routercheck, /quota, /doctor, /new, /cancel")
            return
        if self.pending_repo_add:
            self.pending_repo_add = False
            from ai_team.project_registry import SLUG_RE
            remote = text.strip()[:300]
            if SLUG_RE.fullmatch(remote):
                remote = f"https://github.com/{remote}"
            try:
                self._enqueue_job(
                    "repo", chat_id, None, f"Подключение репозитория {remote[:100]}",
                    {"action": "clone", "remote": remote},
                )
                self.api.send(
                    chat_id,
                    "⏳ Клонирую репозиторий через GitHub CLI. Результат придёт отдельным "
                    "сообщением; проверить очередь можно через /queue.",
                )
            except Exception as exc:  # noqa: BLE001
                self.api.send(chat_id, f"Не удалось поставить клонирование в очередь: "
                                       f"{type(exc).__name__}: {str(exc)[:300]}")
        elif self.pending_task_search:
            self.pending_task_search = False
            self.task_search = text.strip()[:100]
            self.task_page = 0
            self._show_tasks(chat_id, self.task_view_message_id if self.task_view_chat_id == chat_id else None)
        elif self.pending_new_task:
            self.pending_new_task = False
            if self.pending_images:
                # Text after images = the instruction for those images.
                self._begin_vision_with_instruction(chat_id, text)
            else:
                try:
                    self._create_plan(chat_id, text)
                except Exception as exc:  # noqa: BLE001
                    self.api.send(chat_id, f"Не удалось создать задачу: {type(exc).__name__}: {str(exc)[:300]}", main_keyboard())
        elif self.pending_images:
            self._begin_vision_with_instruction(chat_id, text)
        else:
            self.api.send(chat_id, "Нажми «Новая задача» или отправь /start, чтобы открыть панель.", main_keyboard())

    def show_routes(self, chat_id: int, message_id: int | None = None) -> None:
        self._enqueue_job("routes", chat_id, message_id, "Чтение маршрутов", {})

    def _show_routes_sync(self, chat_id: int, message_id: int | None = None) -> int:
        script = TEAM_ROOT / "llm_router.py"
        try:
            proc = subprocess.run([sys.executable, str(script), "show-routes"], cwd=self.root,
                                  capture_output=True, text=True, timeout=30, check=False)
            code = proc.returncode
            output = "\n".join(x for x in (proc.stdout.strip(), proc.stderr.strip()) if x)
        except (OSError, subprocess.TimeoutExpired) as exc:
            code, output = 1, f"Не удалось прочитать маршруты: {type(exc).__name__}."
        self._reply(chat_id, message_id, ("🧠 Маршруты Router\n\n" if code == 0 else "⚠️ Ошибка чтения маршрутов\n\n") + (output or "Нет вывода."), main_keyboard())
        return code

    def show_router_diagnostics(self, chat_id: int, message_id: int | None = None) -> None:
        self._enqueue_job("router-diagnose", chat_id, message_id, "Локальная диагностика Router", {})

    def _show_router_diagnostics_sync(self, chat_id: int, message_id: int | None = None) -> int:
        script = TEAM_ROOT / "llm_router.py"
        try:
            proc = subprocess.run([sys.executable, str(script), "diagnose"], cwd=self.root,
                                  capture_output=True, text=True, timeout=30, check=False)
            code = proc.returncode
            output = "\n".join(x for x in (proc.stdout.strip(), proc.stderr.strip()) if x)
        except (OSError, subprocess.TimeoutExpired) as exc:
            code, output = 1, f"Не удалось выполнить локальную диагностику Router: {type(exc).__name__}."
        output = _redact_secrets(output)
        title = "🧭 Диагностика Router (без API-запросов)\n\n" if code == 0 else "⚠️ Диагностика Router не завершена\n\n"
        self._reply(chat_id, message_id, title + (output or "Нет вывода."), main_keyboard())
        return code

    # ------------------------------------------------------------------
    # Models & API menu (free allow-list management; never touches policy
    # and never issues paid requests).
    # ------------------------------------------------------------------

    def _load_model_context(self):
        """Load the installed Router and owner-approved route policy without network calls."""
        router_path = TEAM_ROOT / "llm_router.py"
        spec = importlib.util.spec_from_file_location("_ai_team_managed_llm_router", router_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Не удалось загрузить LLM Router из установки AI Team.")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module, module.load_config(), load_policy(), module.available_keys()

    @staticmethod
    def _free_policy_pairs(policy: dict[str, Any], role: str) -> list[dict[str, str]]:
        entries = policy.get("router_free_routes", {}).get(role, []) if isinstance(policy, dict) else []
        pairs: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            provider, model = entry.get("provider"), entry.get("model")
            if not isinstance(provider, str) or not isinstance(model, str):
                continue
            if provider in PAID_PROVIDERS:
                continue
            pair = (provider, model)
            if pair not in seen:
                pairs.append({"provider": provider, "model": model})
                seen.add(pair)
        return pairs

    def _remember_model_action(self, role: str, provider: str, model: str) -> str:
        while len(self._model_actions) >= 200:
            self._model_actions.pop(next(iter(self._model_actions)))
        token = secrets.token_hex(4)
        while token in self._model_actions or token in self._model_choices:
            token = secrets.token_hex(4)
        self._model_actions[token] = {"role": role, "provider": provider, "model": model}
        return token

    def _validate_free_action(self, action: dict[str, str], router: Any, policy: dict[str, Any],
                              keys: dict[str, str], *, require_key: bool = False) -> tuple[str, str, str]:
        role, provider, model = action.get("role"), action.get("provider"), action.get("model")
        if role not in router.ROLES:
            raise RuntimeError("Неизвестная роль модели.")
        if provider in PAID_PROVIDERS or provider not in router.PROVIDERS:
            raise RuntimeError("Платный или неизвестный провайдер запрещён для управления из Telegram.")
        approved = self._free_policy_pairs(policy, role)
        if not any(item["provider"] == provider and item["model"] == model for item in approved):
            raise RuntimeError("Этот маршрут не разрешён в бесплатной policy. Изменение отменено.")
        if require_key:
            meta = router.PROVIDERS.get(provider)
            if not isinstance(meta, dict) or not keys.get(meta.get("key", "")):
                raise RuntimeError("Ключ выбранного провайдера не найден. Изменение отменено.")
        return role, provider, model

    def _run_router_config_command(self, chat_id: int, message_id: int | None,
                                   arguments: list[str], success_text: str) -> None:
        command = [sys.executable, str(TEAM_ROOT / "llm_router.py"), *arguments]
        try:
            proc = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Не удалось сохранить настройки Router ({type(exc).__name__}).") from None
        output = _redact_secrets("\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part))[:1200]
        if proc.returncode != 0:
            raise RuntimeError(output or f"Router завершился с кодом {proc.returncode}.")
        self._reply(chat_id, message_id,
                    success_text + ("\n\n" + output if output else ""), main_keyboard())

    def _show_models(self, chat_id: int, message_id: int | None = None) -> None:
        try:
            router, config, policy, keys = self._load_model_context()
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, message_id,
                        f"⚠️ Не удалось прочитать настройки моделей ({type(exc).__name__}).",
                        main_keyboard())
            return
        labels = MODEL_ROLE_LABELS
        lines = [
            "🎛 МОДЕЛИ AI TEAM", "",
            "Основная модель и fallback-цепочка меняются только среди пар из бесплатного allow-list.",
            "Платные маршруты не меняются и не запускаются из этого меню.",
            "", "Основные модели по ролям:",
        ]
        rows: list[list[dict[str, str]]] = []
        for role in router.ROLES:
            routes = config["roles"].get(role, [])
            approved = {
                (item.get("provider"), item.get("model"))
                for item in policy.get("router_free_routes", {}).get(role, [])
                if isinstance(item, dict) and item.get("provider") not in PAID_PROVIDERS
            }
            if routes:
                first = routes[0]
                marker = "✅" if (first.get("provider"), first.get("model")) in approved else "⚠️ не в allow-list"
                lines.append(f"• {labels.get(role, role)}: {first['provider']}/{first['model']} — {marker}")
                if len(routes) > 1:
                    lines.append(f"  Fallback-маршрутов: {len(routes) - 1}")
            else:
                lines.append(f"• {labels.get(role, role)}: не настроена")
            rows.append([
                {"text": f"🎯 {labels.get(role, role)}", "callback_data": f"models:role:{role}"},
                {"text": f"🔁 Fallback {labels.get(role, role)}", "callback_data": f"models:fallbacks:{role}"},
            ])
        lines.extend(["", "Провайдеры с найденными ключами:"])
        available = [meta["label"] for meta in router.PROVIDERS.values() if keys.get(meta.get("key", ""))]
        lines.append(", ".join(available) if available else "Ключи не найдены в окружении процесса.")
        try:
            from ai_team.provider_platform import ProviderRegistry
            registry = ProviderRegistry()
            paid_providers = [p for p in registry.providers(include_disabled=True)
                              if p.get("billing_type") == "paid"]
        except Exception:  # noqa: BLE001
            paid_providers = []
        lines.extend(["", "Платные провайдеры (каталог платформы; только явное разрешение):"])
        if paid_providers:
            for entry in paid_providers:
                state = "разрешён" if entry.get("allow_paid") else "запрещён"
                lines.append(f"• {entry.get('id')} — {state}")
        else:
            lines.append("• зарегистрированных платных провайдеров нет")
        audit_reader = getattr(router, "recent_route_audit", None)
        recent = audit_reader(3) if callable(audit_reader) else []
        if recent:
            lines.extend(["", "Последние изменения router.json:"])
            for event in recent:
                lines.append(
                    f"• {str(event.get('at', '?'))[:32]} — {event.get('action', '?')} "
                    f"{event.get('role', '?')}: {event.get('provider', '?')}/{event.get('model', '?')}"
                )
        else:
            lines.extend(["", "Локальный аудит изменений маршрутов пока пуст."])
        lines.extend(["", "Меню не меняет policy, не проверяет тарифы и не отправляет API-запросы."])
        rows.append([{"text": "🕘 История маршрутов", "callback_data": "home:models-audit"}])
        rows.append([{"text": "🔄 Обновить", "callback_data": "home:models"},
                     {"text": "🏠 Главное меню", "callback_data": "home:menu"}])
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    def _show_route_audit(self, chat_id: int, message_id: int | None = None) -> None:
        try:
            router, _config, _policy, _keys = self._load_model_context()
            reader = getattr(router, "recent_route_audit", None)
            events = reader(20) if callable(reader) else []
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, message_id,
                        f"⚠️ Не удалось прочитать аудит маршрутов ({type(exc).__name__}).",
                        main_keyboard())
            return
        lines = ["🕘 ИСТОРИЯ ИЗМЕНЕНИЙ МАРШРУТОВ", ""]
        if not events:
            lines.append("Изменений через Router CLI/Telegram пока нет.")
        for event in events:
            suffix = ""
            if event.get("direction"):
                suffix = f" ({event['direction']})"
            elif event.get("index") is not None:
                suffix = f" (позиция {event['index']})"
            lines.append(
                f"• {str(event.get('at', '?'))[:32]} · {event.get('action', '?')} · "
                f"{event.get('role', '?')}: {event.get('provider', '?')}/"
                f"{event.get('model', '?')}{suffix}"
            )
        lines.extend([
            "",
            "Хранятся только действие, роль, provider/model и локальное время. "
            "Ключи, промпты и тексты задач не записываются.",
        ])
        keyboard = {"inline_keyboard": [[{"text": "⬅️ К моделям", "callback_data": "home:models"}]]}
        self._reply(chat_id, message_id, "\n".join(lines), keyboard)

    def _show_model_choices(self, chat_id: int, message_id: int | None, role: str) -> None:
        router, config, policy, keys = self._load_model_context()
        if role not in router.ROLES:
            raise RuntimeError("Неизвестная роль модели.")
        labels = MODEL_ROLE_LABELS
        entries = self._free_policy_pairs(policy, role)
        current = config["roles"].get(role, [])
        current_primary = current[0] if current else None
        rows: list[list[dict[str, str]]] = []
        self._model_choices.clear()
        visible = 0
        skipped_no_key = 0
        lines = [f"🎛 Выбор основной модели · {labels.get(role, role)}", "",
                 "Доступны только пары provider/model из бесплатного allow-list."]
        for entry in entries:
            provider, model = entry.get("provider"), entry.get("model")
            if provider not in router.PROVIDERS or not isinstance(model, str):
                continue
            meta = router.PROVIDERS[provider]
            if not keys.get(meta.get("key", "")):
                skipped_no_key += 1
                continue
            token = secrets.token_hex(4)
            self._model_choices[token] = {"role": role, "provider": provider, "model": model}
            selected = current_primary == {"provider": provider, "model": model}
            caption = f"{'✅ ' if selected else ''}{meta.get('label', provider)} · {model}"
            rows.append([{"text": caption[:60], "callback_data": f"models:select:{token}"}])
            visible += 1
            if visible >= 20:
                break
        if not visible:
            lines.extend(["", "Нет вариантов одновременно с настроенным ключом и разрешением policy."])
        if skipped_no_key:
            lines.append(f"Пропущено вариантов без ключа провайдера: {skipped_no_key}.")
        lines.extend(["", "Нажатие назначит модель основной, сохранив остальные маршруты как fallback."])
        rows.append([{"text": "⬅️ К моделям", "callback_data": "home:models"}])
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    def _stale_model_action(self, chat_id: int, message_id: int | None) -> None:
        self._reply(chat_id, message_id,
                    "Эта кнопка устарела. Открой раздел «Модели» и выбери вариант заново.",
                    main_keyboard())

    def _show_fallbacks(self, chat_id: int, message_id: int | None, role: str) -> None:
        router, config, policy, keys = self._load_model_context()
        if role not in router.ROLES:
            raise RuntimeError("Неизвестная роль модели.")
        labels = MODEL_ROLE_LABELS
        approved = self._free_policy_pairs(policy, role)
        approved_pairs = {(item["provider"], item["model"]) for item in approved}
        routes = config["roles"].get(role, [])
        lines = [
            f"🔁 Fallback-цепочка · {labels.get(role, role)}", "",
            "Менять можно только пары из бесплатного allow-list. Платные маршруты и policy не изменяются.",
        ]
        rows: list[list[dict[str, str]]] = []
        configured_pairs: set[tuple[str, str]] = set()
        for index, route in enumerate(routes[:12], 1):
            provider, model = route.get("provider"), route.get("model")
            if not isinstance(provider, str) or not isinstance(model, str):
                continue
            configured_pairs.add((provider, model))
            meta = router.PROVIDERS.get(provider)
            label = meta["label"] if isinstance(meta, dict) else str(provider)
            if (provider, model) not in approved_pairs:
                status = "⛔ не в бесплатном allow-list"
            elif not isinstance(meta, dict) or not keys.get(meta.get("key", "")):
                status = "⚠️ нет ключа провайдера"
            else:
                status = "✅ бесплатный allow-list и ключ"
            lines.append(f"{index}. {label} / {model} — {status}")
            if (provider, model) in approved_pairs:
                token = self._remember_model_action(role, provider, model)
                rows.append([
                    {"text": f"⬆️ {index}", "callback_data": f"models:move:{token}:up"},
                    {"text": f"⬇️ {index}", "callback_data": f"models:move:{token}:down"},
                    {"text": f"🗑 {index}", "callback_data": f"models:askremove:{token}"},
                ])
        if not routes:
            lines.extend(["", "Маршруты роли не настроены."])
        elif len(routes) > 12:
            lines.append(f"… и ещё {len(routes) - 12} маршрутов (показаны первые 12).")
        addable: list[dict[str, str]] = []
        skipped_no_key = 0
        for entry in approved:
            pair = (entry["provider"], entry["model"])
            if pair in configured_pairs:
                continue
            meta = router.PROVIDERS.get(entry["provider"])
            if not isinstance(meta, dict):
                continue
            if not keys.get(meta.get("key", "")):
                skipped_no_key += 1
                continue
            addable.append(entry)
        if addable:
            lines.extend(["", "Добавить из бесплатного allow-list:"])
            for entry in addable[:10]:
                token = self._remember_model_action(role, entry["provider"], entry["model"])
                meta = router.PROVIDERS[entry["provider"]]
                caption = f"➕ {meta.get('label', entry['provider'])} · {entry['model']}"[:60]
                rows.append([{"text": caption, "callback_data": f"models:add:{token}"}])
        else:
            lines.extend(["", "Новых бесплатных маршрутов с доступным ключом нет."])
        if skipped_no_key:
            lines.append(f"Пропущено разрешённых маршрутов без ключа: {skipped_no_key}.")
        lines.extend(["", "Перемещение и удаление меняют только локальный router.json."])
        rows.append([{"text": "⬅️ К моделям", "callback_data": "home:models"}])
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    def _add_model_route(self, chat_id: int, message_id: int | None, token: str) -> None:
        action = self._model_actions.pop(token, None)
        if action is None:
            self._stale_model_action(chat_id, message_id)
            return
        router, config, policy, keys = self._load_model_context()
        role, provider, model = self._validate_free_action(
            action, router, policy, keys, require_key=True
        )
        current = config["roles"].get(role, [])
        if any(item.get("provider") == provider and item.get("model") == model for item in current):
            raise RuntimeError("Этот маршрут уже настроен для роли.")
        self._run_router_config_command(
            chat_id, message_id,
            ["set-route", "--role", role, "--provider", provider, "--model", model],
            f"✅ Маршрут добавлен в конец fallback-цепочки: {provider}/{model}",
        )
        self._show_fallbacks(chat_id, None, role)

    def _move_model_route(self, chat_id: int, message_id: int | None, token: str,
                          direction: str) -> None:
        action = self._model_actions.pop(token, None)
        if action is None:
            self._stale_model_action(chat_id, message_id)
            return
        if direction not in {"up", "down"}:
            raise RuntimeError("Некорректное направление перемещения.")
        router, config, policy, keys = self._load_model_context()
        role, provider, model = self._validate_free_action(action, router, policy, keys)
        routes = config["roles"].get(role, [])
        index = next((position for position, item in enumerate(routes, 1)
                      if item.get("provider") == provider and item.get("model") == model), None)
        if index is None:
            raise RuntimeError("Маршрут больше не настроен; открой раздел «Модели» заново.")
        self._run_router_config_command(
            chat_id, message_id,
            ["move-route", "--role", role, "--index", str(index), "--direction", direction],
            f"↕️ Маршрут перемещён ({direction}): {provider}/{model}",
        )
        self._show_fallbacks(chat_id, None, role)

    def _ask_remove_model_route(self, chat_id: int, message_id: int | None, token: str) -> None:
        action = self._model_actions.pop(token, None)
        if action is None:
            self._stale_model_action(chat_id, message_id)
            return
        router, config, policy, keys = self._load_model_context()
        role, provider, model = self._validate_free_action(action, router, policy, keys)
        routes = config["roles"].get(role, [])
        if not any(item.get("provider") == provider and item.get("model") == model for item in routes):
            raise RuntimeError("Маршрут больше не настроен; открой раздел «Модели» заново.")
        confirm_token = self._remember_model_action(role, provider, model)
        keyboard = {"inline_keyboard": [
            [{"text": "✅ Удалить маршрут", "callback_data": f"models:yesremove:{confirm_token}"}],
            [{"text": "⬅️ Отмена", "callback_data": f"models:fallbacks:{role}"}],
        ]}
        self._reply(
            chat_id, message_id,
            f"⚠️ Удалить маршрут {provider}/{model} из роли {MODEL_ROLE_LABELS.get(role, role)}?\n"
            "Изменяется только локальный router.json; policy и платные маршруты не затрагиваются.",
            keyboard,
        )

    def _remove_model_route(self, chat_id: int, message_id: int | None, token: str) -> None:
        action = self._model_actions.pop(token, None)
        if action is None:
            self._stale_model_action(chat_id, message_id)
            return
        router, config, policy, keys = self._load_model_context()
        role, provider, model = self._validate_free_action(action, router, policy, keys)
        routes = config["roles"].get(role, [])
        index = next((position for position, item in enumerate(routes, 1)
                      if item.get("provider") == provider and item.get("model") == model), None)
        if index is None:
            raise RuntimeError("Маршрут больше не настроен; открой раздел «Модели» заново.")
        self._run_router_config_command(
            chat_id, message_id,
            ["remove-route", "--role", role, "--index", str(index)],
            f"🗑 Маршрут удалён: {provider}/{model}",
        )
        self._show_fallbacks(chat_id, None, role)

    def _select_model_route(self, chat_id: int, message_id: int | None, token: str) -> None:
        choice = self._model_choices.pop(token, None)
        if choice is None:
            self._stale_model_action(chat_id, message_id)
            return
        role, provider, model = choice["role"], choice["provider"], choice["model"]
        router, _config, policy, keys = self._load_model_context()
        approved = self._free_policy_pairs(policy, role)
        if not any(item["provider"] == provider and item["model"] == model for item in approved):
            raise RuntimeError("Эта модель больше не разрешена в бесплатной policy. Маршрут не изменён.")
        meta = router.PROVIDERS.get(provider)
        if not meta or not keys.get(meta.get("key", "")):
            raise RuntimeError("Ключ выбранного провайдера не найден. Маршрут не изменён.")
        command = [
            sys.executable, str(TEAM_ROOT / "llm_router.py"), "set-primary",
            "--role", role, "--provider", provider, "--model", model,
        ]
        try:
            proc = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Не удалось сохранить выбранную модель ({type(exc).__name__}).") from None
        output = _redact_secrets("\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part))[:1200]
        if proc.returncode != 0:
            raise RuntimeError(output or f"Router завершился с кодом {proc.returncode}.")
        self._reply(chat_id, message_id,
                    f"✅ Основная модель роли {MODEL_ROLE_LABELS.get(role, role)} обновлена: {provider}/{model}",
                    main_keyboard())

    def _show_help(self, chat_id: int, message_id: int | None = None) -> None:
        text = (
            "ℹ️ СПРАВКА AI TEAM\n\n"
            "/start — открыть панель\n"
            "/status — состояние и активность\n"
            "/supervisor — автономия: Supervisor, Dispatcher, перезапуски, паузы\n"
            "/tasks или /list — список задач\n"
            "/new — создать задачу через бесплатный Router\n"
            "/models — выбор основной модели и безопасное управление fallback из бесплатного allow-list\n"
            "/routes — текущие маршруты Router\n"
            "/routercheck — локальная проверка ключей, policy и маршрутов\n"
            "/agents — управление агентами\n"
            "/stats — статистика\n"
            "/queue — очередь операций\n"
            "/quota — квота Codex\n"
            "/doctor — диагностика установки\n"
            "/cancel — отменить ввод новой задачи\n\n"
            "Выбор в /models не добавляет модель в allow-list и не запускает платные запросы."
        )
        self._reply(chat_id, message_id, text, main_keyboard())

    # ------------------------------------------------------------------
    # Project Memory menu (real ProjectMemoryStore actions; pending entries
    # become context only after the owner approves them).
    # ------------------------------------------------------------------

    def _show_memory(self, chat_id: int, message_id: int | None = None) -> None:
        try:
            from ai_team.project_memory import ProjectMemoryStore
            store = ProjectMemoryStore(self.root)
            pending = store.list_pending()
            approved = store.search("", statuses=("approved",), limit=100)
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, message_id,
                        f"⚠️ Не удалось прочитать Project Memory ({type(exc).__name__}).",
                        main_keyboard())
            return
        lines = [
            "🧠 PROJECT MEMORY", "",
            f"Одобрено: {len(approved)} · Ожидают подтверждения: {len(pending)}", "",
            "В контекст Planner попадают только одобренные записи. "
            "Предложения из ревью становятся записями pending и не используются, пока ты их не подтвердишь.",
        ]
        rows: list[list[dict[str, str]]] = []
        if pending:
            lines.extend(["", "Ожидают подтверждения:"])
            for item in pending[:6]:
                content = str(item.get("content", "")).replace("\n", " ")[:120]
                lines.append(f"• [{item.get('category', '?')}] {content}")
                rows.append([
                    {"text": "✅ Одобрить", "callback_data": f"memory:approve:{item['id']}"},
                    {"text": "❌ Отклонить", "callback_data": f"memory:reject:{item['id']}"},
                ])
            if len(pending) > 6:
                lines.append(f"… и ещё {len(pending) - 6} предложений.")
        else:
            lines.extend(["", "Предложений на подтверждение нет."])
        rows.append([{"text": "👁 Контекст для задач", "callback_data": "memory:context"}])
        rows.append([{"text": "🔄 Обновить", "callback_data": "home:memory"},
                     {"text": "🏠 Главное меню", "callback_data": "home:menu"}])
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    def _memory_transition(self, chat_id: int, message_id: int | None,
                           entry_id: str, action: str) -> None:
        from ai_team.project_memory import ProjectMemoryStore
        store = ProjectMemoryStore(self.root)
        if action == "approve":
            store.approve(entry_id)
        elif action == "reject":
            store.reject(entry_id)
        else:
            raise RuntimeError("Неизвестное действие Project Memory.")
        self._show_memory(chat_id, message_id)

    def _show_memory_context(self, chat_id: int, message_id: int | None = None) -> None:
        try:
            from ai_team.project_memory import ProjectMemoryStore
            store = ProjectMemoryStore(self.root)
            context = store.get_context("")
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, message_id,
                        f"⚠️ Не удалось собрать контекст Project Memory ({type(exc).__name__}).",
                        main_keyboard())
            return
        text = ("🧠 КОНТЕКСТ PROJECT MEMORY (только одобренные записи)\n\n"
                + (context or "Одобренных записей пока нет.")
                + "\n\nЭтот текст читает Planner перед планированием.")
        keyboard = {"inline_keyboard": [[{"text": "⬅️ К памяти", "callback_data": "home:memory"}]]}
        self._reply(chat_id, message_id, text[:4000], keyboard)

    def _show_settings(self, chat_id: int, message_id: int | None = None) -> None:
        try:
            from ai_team.router_policy import load_policy, policy_path
            snapshot = self.monitor.snapshot(list_tasks(self.root))
            control = snapshot.get("control") or {}
            policy = load_policy()
            free_counts = {
                role: len(entries)
                for role, entries in sorted(policy.get("router_free_routes", {}).items())
                if entries
            }
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
            router_path = base / "ai-team" / "router.json"
            paid_roles: list[str] = []
            if router_path.is_file() and not router_path.is_symlink():
                try:
                    raw = json.loads(router_path.read_text(encoding="utf-8"))
                    if isinstance(raw.get("paid_roles"), list):
                        paid_roles = [str(item) for item in raw["paid_roles"]]
                except (OSError, json.JSONDecodeError):
                    paid_roles = []
        except Exception as exc:  # noqa: BLE001
            self._reply(chat_id, message_id,
                        f"⚠️ Не удалось прочитать настройки ({type(exc).__name__}).",
                        main_keyboard())
            return
        free_summary = ", ".join(f"{role}: {count}" for role, count in free_counts.items()) or "нет подтверждённых пар"
        lines = [
            "⚙️ НАСТРОЙКИ AI TEAM", "",
            f"Проект: {self.root}",
            f"Owner chat ID: {self.owner_id}",
            f"Dispatcher: {snapshot.get('state', '—')}",
            f"Уведомления: {'включены' if control.get('notifications', True) else 'отключены'}",
            "",
            "Бесплатная policy (подтверждённые пары):",
            f"• {free_summary}",
            "Платные роли router: " + (", ".join(paid_roles) if paid_roles else "не разрешены"),
            "",
            f"Файл policy: {policy_path()}",
            f"Файл router.json: {router_path}",
            "",
            "Настройки только отображаются: изменения маршрутов — в разделе «Модели», "
            "автономности — в разделе автономности. Ключи и секреты здесь не показываются.",
        ]
        rows = [
            [{"text": "🎛 Модели и API", "callback_data": "home:models"},
             {"text": "🧠 Память проекта", "callback_data": "home:memory"}],
            [{"text": "🧭 Автономность", "callback_data": "home:autonomy"},
             {"text": "🏠 Главное меню", "callback_data": "home:menu"}],
        ]
        self._reply(chat_id, message_id, "\n".join(lines), {"inline_keyboard": rows})

    # ── Репозитории: подключение и переключение проектов ──────────────

    def _workspaces_root(self) -> Path:
        base = Path(os.environ.get(
            "XDG_STATE_HOME", str(Path.home() / ".local" / "state"))).expanduser()
        return base / "ai-team" / "workspaces"

    def _show_repos(self, chat_id: int, message_id: int | None = None) -> None:
        from ai_team import project_registry
        projects = project_registry.list_projects()
        active_id = project_registry.load().get("active_id")
        lines = ["📁 Репозитории", ""]
        if not projects:
            lines.append("Пока не подключено. Нажми «➕ Подключить» и пришли owner/repo "
                         "или ссылку на GitHub-репозиторий.")
        else:
            for item in projects[:20]:
                marker = "🟢" if item["id"] == active_id else "⚪"
                state = item["status"]
                if state == "disconnected":
                    state_text = "отключён"
                elif state == "error":
                    state_text = "⚠️ ошибка"
                else:
                    state_text = "подключён"
                branch = item.get("branch") or item.get("default_branch") or "—"
                lines.append(f"{marker} <b>{item['name']}</b> · {state_text} · {branch}")
            lines.append("")
            lines.append("🟢 — активный проект. Данные задач, память и очередь "
                         "переключаются вместе с ним.")
        keyboard: list[list[dict[str, Any]]] = []
        for item in projects[:20]:
            rows = [[
                {"text": f"🔍 {item['name'][:24]}", "callback_data": f"repos:state:{item['id']}"},
                {"text": "PR", "callback_data": f"repos:prs:{item['id']}"},
            ]]
            if item["id"] != active_id and item["status"] != "disconnected":
                rows[0].append({"text": "✅ Выбрать",
                                "callback_data": f"repos:select:{item['id']}"})
            if item["status"] != "disconnected":
                rows.append([{"text": "⏏️ Отключить",
                              "callback_data": f"repos:disable:{item['id']}"}])
            keyboard.extend(rows)
        keyboard.append([{"text": "➕ Подключить", "callback_data": "repos:add"}])
        keyboard.append([{"text": "🏠 Главное меню", "callback_data": "home:menu"}])
        self.api.send(chat_id, "\n".join(lines)[:MAX_TELEGRAM_TEXT],
                      keyboard={"inline_keyboard": keyboard})

    def _ask_repo_add(self, chat_id: int, message_id: int | None = None) -> None:
        self.pending_repo_add = True
        self.pending_new_task = False
        self.pending_task_search = False
        self.api.send(
            chat_id,
            "➕ Подключение репозитория\n\nПришли одно из:\n"
            "• owner/repo\n• https://github.com/owner/repo\n• git@github.com:owner/repo\n\n"
            "Нужен авторизованный GitHub CLI (gh auth login). Токены в чат не отправляй — "
            "gh использует своё хранилище. /cancel — отмена.",
        )

    def _connect_repo_sync(self, chat_id: int, payload: dict[str, Any]) -> int:
        from ai_team import github_host, project_registry
        remote = str(payload.get("remote", "")).strip()
        try:
            auth = github_host.auth_status()
            if not auth["authorized"]:
                self.api.send(
                    chat_id,
                    "❌ GitHub CLI не авторизован. Выполни <code>gh auth login</code> "
                    "в терминале устройства и повтори подключение.",
                )
                return 1
            match = project_registry.REMOTE_RE.fullmatch(remote)
            if match is None:
                self.api.send(chat_id, "❌ Некорректный адрес репозитория.")
                return 1
            owner_repo = f"{match.group(1)}/{match.group(2)}"
            slug = project_registry.slug_for(remote)
            dest = self._workspaces_root() / slug
            github_host.clone_repository(owner_repo, dest)
            state = github_host.repository_state(dest)
            record = project_registry.add_project(
                remote, dest,
                branch=state.get("branch"),
                default_branch=state.get("branch"),
                status="connected",
            )
            project_registry.update_project(
                record["id"],
                last_sync_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                checkout_state=json.dumps({
                    "branch": state.get("branch"),
                    "dirty_count": state.get("dirty_count"),
                }, ensure_ascii=False)[:2000],
            )
            self.api.send(
                chat_id,
                f"✅ Подключено: <b>{owner_repo}</b>\n"
                f"Ветка: {state.get('branch') or '—'}\n"
                f"Путь: <code>{dest}</code>",
                keyboard=_repos_back_keyboard(),
            )
            return 0
        except Exception as exc:  # noqa: BLE001
            self.api.send(
                chat_id,
                f"❌ Не удалось подключить репозиторий: {type(exc).__name__}: {str(exc)[:400]}",
                keyboard=_repos_back_keyboard(),
            )
            return 1

    def _require_project_record(self, project_id: str) -> dict[str, Any]:
        from ai_team import project_registry
        try:
            return project_registry.get_project(project_id)
        except project_registry.ProjectRegistryError as exc:
            raise RuntimeError(str(exc)) from exc

    def _show_repo_state(self, chat_id: int, message_id: int | None, project_id: str) -> None:
        from ai_team import github_host
        record = self._require_project_record(project_id)
        try:
            state = github_host.repository_state(Path(record["local_path"]))
        except Exception as exc:  # noqa: BLE001
            self.api.send(chat_id, f"❌ Состояние репозитория недоступно: "
                                   f"{type(exc).__name__}: {str(exc)[:300]}",
                          keyboard=_repos_back_keyboard())
            return
        dirty = state.get("dirty_count") or 0
        # Sync check refreshes the registry's view of the checkout (O4).
        try:
            from ai_team import project_registry as _registry
            _registry.update_project(
                project_id,
                branch=state.get("branch"),
                last_sync_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                checkout_state=json.dumps({
                    "branch": state.get("branch"),
                    "dirty_count": dirty,
                    "ahead": state.get("ahead"),
                    "behind": state.get("behind"),
                }, ensure_ascii=False)[:2000],
            )
        except Exception:  # noqa: BLE001 — a stale registry field must not break the view
            pass
        lines = [
            f"🔍 {record['name']}",
            f"Ветка: {state.get('branch') or '—'}",
            f"Изменений локально: {dirty}",
        ]
        if state.get("ahead") is not None:
            lines.append(f"Впереди origin: {state['ahead']}, позади: {state.get('behind')}")
        if state.get("last_commit"):
            lines.append(f"Последний коммит: {state['last_commit']}")
        if state.get("dirty_files"):
            lines.append("Файлы:")
            lines.extend(f"• {name}" for name in state["dirty_files"][:15])
        lines.append("")
        lines.append("Реестр: " + record["remote"])
        self.api.send(chat_id, "\n".join(lines)[:MAX_TELEGRAM_TEXT],
                      keyboard=_repos_back_keyboard(project_id))

    def _show_repo_prs(self, chat_id: int, message_id: int | None, project_id: str) -> None:
        from ai_team import github_host
        record = self._require_project_record(project_id)
        slug = f"{record['owner']}/{record['repo']}"
        try:
            pulls = github_host.open_pull_requests(slug)
        except Exception as exc:  # noqa: BLE001
            self.api.send(chat_id, f"❌ Список PR недоступен: {type(exc).__name__}: "
                                   f"{str(exc)[:300]}", keyboard=_repos_back_keyboard(project_id))
            return
        if not pulls:
            self.api.send(chat_id, f"Открытых PR в {slug} нет.",
                          keyboard=_repos_back_keyboard(project_id))
            return
        lines = [f"🔀 Открытые PR · {slug}", ""]
        for item in pulls[:20]:
            lines.append(f"#{item['number']} {item['title']}")
            if item.get("url"):
                lines.append(item["url"])
        self.api.send(chat_id, "\n".join(lines)[:MAX_TELEGRAM_TEXT],
                      keyboard=_repos_back_keyboard(project_id))

    def _supervisor_autonomy_status(self) -> dict[str, Any] | None:
        """Use the AUTONOMY 3.0 state source when installed, otherwise legacy service PIDs."""
        try:
            from ai_team.supervision import collect_autonomy_status
        except ModuleNotFoundError as exc:
            if exc.name == "ai_team.supervision":
                return None
            raise
        status = collect_autonomy_status(self.root)
        if not isinstance(status, dict):
            raise RuntimeError("Supervisor вернул некорректное состояние.")
        return status

    def _managed_service_running(self) -> bool:
        status = self._supervisor_autonomy_status()
        if status is None:
            from ai_team import service as service_module
            return (
                service_module.component_pid("telegram") is not None
                or service_module.component_pid("dispatcher") is not None
            )
        supervisor = status.get("supervisor")
        components = status.get("components")
        if not isinstance(supervisor, dict) or not isinstance(components, dict):
            raise RuntimeError("Состояние Supervisor не содержит сведения о процессах.")
        return supervisor.get("alive") is True or any(
            isinstance(record, dict) and record.get("alive") is True
            for record in components.values()
        )

    def _select_repo(self, chat_id: int, message_id: int | None, project_id: str) -> None:
        from ai_team import project_registry
        record = self._require_project_record(project_id)
        active_statuses = {"created", "planning", "executing", "reviewing",
                           "interrupted", "quota_paused", "router_paused"}
        busy = [item for item in list_tasks(self.root)
                if item.get("status") in active_statuses]
        if busy:
            self.api.send(
                chat_id,
                f"⛔ Сейчас идёт выполнение ({len(busy)} активных задач). "
                "Переключение откладывается до завершения или паузы.",
            )
            return
        try:
            project_registry.set_active(project_id)
        except project_registry.ProjectRegistryError as exc:
            self.api.send(chat_id, f"❌ {str(exc)[:300]}")
            return
        under_service = self._managed_service_running()
        keyboard = None
        text = f"✅ Активный проект: <b>{record['name']}</b>"
        if under_service:
            text += ("\n\nСервис ещё работает со старым проектом. Нажми кнопку ниже, "
                     "чтобы перезапустить его с новым.")
            keyboard = {"inline_keyboard": [
                [{"text": "🔄 Перезапустить сервис",
                  "callback_data": f"repos:restart:{project_id}"}],
                [{"text": "🏠 Главное меню", "callback_data": "home:menu"}],
            ]}
        else:
            text += "\nПри следующем запуске сервиса подхватится этот проект."
        self.api.send(chat_id, text, keyboard=keyboard)

    def _restart_service_for_repo(self, chat_id: int, message_id: int | None,
                                  project_id: str) -> None:
        record = self._require_project_record(project_id)
        running = self._managed_service_running()
        if not running:
            command = (
                f"sh {shlex.quote(str(TEAM_ROOT / 'scripts' / 'ai-team-service'))} start "
                f"--project-root {shlex.quote(str(record['local_path']))}"
            )
            self.api.send(
                chat_id,
                "Сервис не запущен. Запусти его в терминале из этой установки AI Team:\n"
                f"{command}",
            )
            return
        wrapper = Path(self.root).parent / "scripts" / "ai-team-service"
        if not wrapper.is_file():
            wrapper = Path(__file__).resolve().parents[1] / "scripts" / "ai-team-service"
        try:
            subprocess.Popen(
                ["sh", str(wrapper), "restart", "--project-root", record["local_path"]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except OSError as exc:
            self.api.send(chat_id, f"❌ Не удалось запустить перезапуск: {type(exc).__name__}")
            return
        self.api.send(
            chat_id,
            f"⏳ Перезапускаю сервис с проектом <b>{record['name']}</b>. "
            "Контрольная панель вернётся через несколько секунд — отправь /start, "
            "если сообщение не появится.",
        )

    def _disable_repo(self, chat_id: int, message_id: int | None, project_id: str) -> None:
        from ai_team import project_registry
        record = self._require_project_record(project_id)
        try:
            project_registry.disconnect(project_id)
        except project_registry.ProjectRegistryError as exc:
            self.api.send(chat_id, f"❌ {str(exc)[:300]}")
            return
        self.api.send(
            chat_id,
            f"⏏️ Проект <b>{record['name']}</b> отключён из реестра. "
            "Локальные файлы не удалены; подключить снова можно командой «➕ Подключить».",
            keyboard=_repos_back_keyboard(),
        )

    def handle_callback(self, callback: dict[str, Any], chat_id: int) -> None:
        callback_id = str(callback.get("id", ""))
        data = str(callback.get("data", ""))
        message = callback.get("message") or {}
        message_id = message.get("message_id")
        self.api.answer_callback(callback_id)
        parts = data.split(":")
        try:
            if data == "home:menu":
                self._home(chat_id, message_id)
            elif data == "tasks:search":
                self.pending_new_task = False
                self.pending_task_search = True
                self.task_view_message_id, self.task_view_chat_id = message_id, chat_id
                self.api.send(chat_id, "🔎 Поиск задач\n\nОтправь название, ID, статус или фрагмент ошибки. /cancel — отмена.")
            elif data == "tasks:clear":
                self.task_search, self.task_page = "", 0
                self._show_tasks(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "tasks" and parts[1] == "filter":
                if parts[2] not in TASK_FILTER_STATUSES:
                    raise RuntimeError("Неизвестный фильтр задач.")
                self.task_filter, self.task_page = parts[2], 0
                self._show_tasks(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "tasks" and parts[1] == "page":
                try:
                    page = int(parts[2])
                except ValueError:
                    raise RuntimeError("Некорректный номер страницы.") from None
                if page < 0 or page > 10_000:
                    raise RuntimeError("Некорректный номер страницы.")
                self.task_page = page
                self._show_tasks(chat_id, message_id)
            elif data in {"home:dashboard", "home:status"}:
                self._show_dashboard(chat_id, message_id)
            elif data == "home:supervisor":
                self._show_supervisor(chat_id, message_id)
            elif data == "home:autonomy":
                self._show_autonomy(chat_id, message_id)
            elif data == "home:events":
                self._show_events(chat_id, message_id)
            elif data == "home:stale":
                self._show_stale_tasks(chat_id, message_id)
            elif data == "home:syslogs":
                self._show_system_log(chat_id, message_id)
            elif data == "home:memory":
                self._show_memory(chat_id, message_id)
            elif data == "memory:context":
                self._show_memory_context(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "memory" and parts[1] in {"approve", "reject"}:
                self._memory_transition(chat_id, message_id, parts[2], parts[1])
            elif data == "home:models":
                self._show_models(chat_id, message_id)
            elif data == "home:models-audit":
                self._show_route_audit(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "models" and parts[1] == "role":
                self._show_model_choices(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "models" and parts[1] == "select":
                self._select_model_route(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "models" and parts[1] == "fallbacks":
                self._show_fallbacks(chat_id, message_id, parts[2])
            elif len(parts) == 4 and parts[0] == "models" and parts[1] == "move":
                self._move_model_route(chat_id, message_id, parts[2], parts[3])
            elif len(parts) == 3 and parts[0] == "models" and parts[1] == "add":
                self._add_model_route(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "models" and parts[1] == "askremove":
                self._ask_remove_model_route(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "models" and parts[1] == "yesremove":
                self._remove_model_route(chat_id, message_id, parts[2])
            elif data == "home:settings":
                self._show_settings(chat_id, message_id)
            elif data == "home:repos":
                self._show_repos(chat_id, message_id)
            elif data == "repos:add":
                self._ask_repo_add(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "repos" and parts[1] == "select":
                self._select_repo(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "repos" and parts[1] == "state":
                self._show_repo_state(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "repos" and parts[1] == "prs":
                self._show_repo_prs(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "repos" and parts[1] == "disable":
                self._disable_repo(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "repos" and parts[1] == "restart":
                self._restart_service_for_repo(chat_id, message_id, parts[2])
            elif data == "home:results":
                self.task_filter, self.task_page, self.task_search = "finished", 0, ""
                self._show_tasks(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "events" and parts[1] == "page":
                self._show_events(chat_id, message_id, int(parts[2]))
            elif len(parts) == 4 and parts[0] == "events" and parts[1] == "task":
                self._show_events(chat_id, message_id, int(parts[3]), parts[2])
            elif parts and parts[0] == "autonomy":
                raise RuntimeError(
                    "Старые команды управления watch-all отключены. "
                    "AUTONOMY 3.0 управляется Supervisor; используй "
                    "./scripts/ai-team-service start | stop | restart на устройстве."
                )
            elif data == "home:tasks":
                self._show_tasks(chat_id, message_id)
            elif len(parts) == 3 and parts[0] == "inbox" and parts[1] == "retry":
                # Explicit owner action: re-run an interrupted/failed update.
                # Never triggered automatically because the original outcome
                # of an interrupted update is unknown.
                key = parts[2]
                record = self._inbox.get(key)
                if record is None or record.get("status") not in {"interrupted", "failed"}:
                    raise RuntimeError("Эта запись inbox не требует повтора.")
                self._run_inbox_update(key)
                self._reply(chat_id, message_id,
                            f"✅ Update {key} обработан повторно.", main_keyboard())
            elif data == "home:queue":
                self._show_queue(chat_id, message_id)
            elif data == "home:agents":
                self._show_agents(chat_id, message_id)
            elif data == "home:stats":
                self._show_stats(chat_id, message_id)
            elif data == "home:routes":
                self.show_routes(chat_id, message_id)
            elif data == "home:router-check":
                self.show_router_diagnostics(chat_id, message_id)
            elif data == "home:doctor":
                self._perform(chat_id, message_id, "Проверяю установку", "doctor", timeout=60)
            elif data == "home:quota":
                self._perform(chat_id, message_id, "Читаю квоту Codex", "quota", timeout=30)
            elif data == "home:new":
                self._new_task(chat_id)
            elif len(parts) == 3 and parts[0] == "agent" and parts[1] == "view":
                self._show_agent_detail(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "agent" and parts[1] == "pause":
                self._pause_agent(chat_id, message_id, parts[2])
            elif len(parts) == 3 and parts[0] == "agent" and parts[1] == "resume":
                self._resume_agent(chat_id, message_id, parts[2])
            elif len(parts) == 2 and parts[0] == "task":
                self._show_task(chat_id, message_id, parts[1])
            elif len(parts) == 4 and parts[0] == "logs":
                try:
                    page = int(parts[3])
                except ValueError:
                    raise RuntimeError("Некорректный номер страницы журнала.") from None
                if page < 0 or page > 1000:
                    raise RuntimeError("Некорректный номер страницы журнала.")
                self._show_task_logs(chat_id, message_id, parts[1], parts[2], page)
            elif len(parts) == 2 and parts[0] == "pause":
                self._pause_task(chat_id, message_id, parts[1])
            elif len(parts) == 2 and parts[0] == "resume":
                self._resume_task(chat_id, message_id, parts[1])
            elif len(parts) == 2 and parts[0] == "retry":
                self._retry_task(chat_id, message_id, parts[1])
            elif len(parts) == 3 and parts[0] == "ask" and parts[1] == "cancel":
                item = load_task(self.root, parts[2])
                if item.get("status") not in TASK_CANCELLABLE_STATUSES:
                    raise RuntimeError("Эту задачу нельзя отменить в текущем состоянии.")
                self.api.edit(chat_id, message_id,
                              f"⛔ Отменить задачу {parts[2]}? Активные этапы не прерываются этой кнопкой; отмена доступна после завершения этапа.",
                              self._task_confirmation_keyboard("cancel", item))
            elif len(parts) == 3 and parts[0] == "yes" and parts[1] == "cancel":
                item = self._consume_task_confirmation("cancel", parts[2])
                self._cancel_task(chat_id, message_id, item["id"])
            elif len(parts) == 3 and parts[0] == "ask" and parts[1] == "delete":
                item = load_task(self.root, parts[2])
                if item.get("status") in {"created", "planning", "executing", "reviewing"}:
                    raise RuntimeError("Нельзя удалить задачу в активном состоянии.")
                self.api.edit(chat_id, message_id,
                              f"⚠️ Удаление задачи {parts[2]}.\n\nФайл задачи будет удалён безвозвратно. Изменения в проекте не откатываются.",
                              self._task_confirmation_keyboard("delete", item))
            elif len(parts) == 3 and parts[0] == "yes" and parts[1] == "delete":
                item = self._consume_task_confirmation("delete", parts[2])
                self._delete_task(chat_id, item["id"])
            elif len(parts) == 3 and parts[0] == "view" and parts[1] == "diff":
                item = load_task(self.root, parts[2])
                if item.get("status") != "patch_ready" or not item.get("router_patch"):
                    raise RuntimeError("Готовый diff для этой задачи отсутствует.")
                self.api.send(chat_id, "👀 Проверенный Router diff (ещё не применён):\n\n" + str(item["router_patch"])[:12000], task_keyboard(item))
            elif len(parts) == 3 and parts[0] == "do" and parts[1] == "patch":
                self._require_agent("coder")
                item = load_task(self.root, parts[2])
                if item.get("status") != "planned":
                    raise RuntimeError("Получить diff можно только для задачи со статусом planned.")
                self._perform(chat_id, message_id, "Запрашиваю diff у бесплатного Router; проект не изменяется",
                              "router-patch", parts[2], timeout=600, task_id=parts[2], agent_role="coder")
            elif len(parts) == 3 and parts[0] == "do" and parts[1] == "review":
                self._require_agent("reviewer")
                item = load_task(self.root, parts[2])
                if item.get("status") != "executed":
                    raise RuntimeError("Ревью доступно только после статуса executed.")
                self._perform(chat_id, message_id, "Провожу ревью через Router без Codex",
                              "review", parts[2], "--reviewer", "router", timeout=900,
                              task_id=parts[2], agent_role="reviewer")
            elif len(parts) == 3 and parts[0] == "ask" and parts[1] in {"exec", "apply"}:
                self._require_agent("coder")
                item = load_task(self.root, parts[2])
                action = parts[1]
                expected = "planned" if action == "exec" else "patch_ready"
                if item.get("status") != expected:
                    raise RuntimeError("Статус задачи изменился; открой её заново.")
                if action == "exec":
                    warning = ("⚠️ Подтверждение запуска Codex\n\n"
                               "Codex начнёт вносить изменения в файлы по утверждённому плану. Это расходует квоту Codex.\n"
                               "Запуск не будет заменён бесплатным Router.")
                else:
                    warning = ("⚠️ Подтверждение применения diff\n\n"
                               "Оркестратор повторно проверит хэши и применит подготовленный diff локально к файлам проекта.\n"
                               "Провайдеру новый запрос не отправляется.")
                self.api.edit(
                    chat_id, message_id, warning,
                    self._task_confirmation_keyboard(action, item),
                )
            elif len(parts) == 3 and parts[0] == "yes" and parts[1] in {"exec", "apply"}:
                self._require_agent("coder")
                action = parts[1]
                item = self._consume_task_confirmation(action, parts[2])
                expected = "planned" if action == "exec" else "patch_ready"
                if item.get("status") != expected:
                    raise RuntimeError("Статус задачи изменился; действие заблокировано.")
                if action == "exec":
                    self._perform(chat_id, message_id, "Запускаю Codex по утверждённому плану",
                                  "execute", parts[2], timeout=3600, task_id=parts[2], agent_role="coder")
                else:
                    self._perform(chat_id, message_id, "Применяю локально проверенный diff",
                                  "apply-router-patch", parts[2], timeout=300, task_id=parts[2], agent_role="coder")
            else:
                raise RuntimeError("Кнопка устарела. Открой /start заново.")
        except TaskConflictError as exc:
            self.api.send(
                chat_id,
                "⚠️ Задача была изменена параллельно другим процессом AI Team. "
                "Действие не применено; открой карточку заново, чтобы загрузить актуальную ревизию.\n\n"
                + str(exc)[:300],
                main_keyboard(),
            )
        except Exception as exc:  # noqa: BLE001
            self.api.send(chat_id, f"⚠️ {type(exc).__name__}: {str(exc)[:500]}", main_keyboard())

    def _pause_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        store = TaskStore(self.root)
        item = store.load(task_id)
        status = str(item.get("status", ""))
        if status not in TASK_PAUSABLE_STATUSES or item.get("auto_pipeline_complete"):
            raise RuntimeError("Пауза доступна только до завершения текущего цикла задачи.")
        if status not in TASK_ACTIVE_STATUSES and not item.get("auto_pipeline"):
            raise RuntimeError("Эта задача уже ждёт ручного действия и не имеет следующего автоматического этапа.")
        latest = store.set_pause_requested(
            task_id, True, expected_revision=item["revision"],
        )
        active = latest.get("status") in TASK_ACTIVE_STATUSES
        message = (
            "⏸ Запрос паузы сохранён в TaskStore. Текущий вызов агента не прерывается; "
            "исполнитель остановится на ближайшей безопасной контрольной точке."
            if active
            else "⏸ Задача приостановлена на границе этапов. Следующий этап не запустится, пока не нажмёшь Resume."
        )
        self._reply(chat_id, message_id, message + "\n\n" + task_summary(latest), task_keyboard(latest))

    def _resume_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        item = load_task(self.root, task_id)
        if item.get("pause_requested"):
            if item.get("status") in TASK_ACTIVE_STATUSES:
                raise RuntimeError(
                    "Запрос паузы ещё ожидает завершения текущего этапа. Обнови карточку после контрольной точки."
                )
            role = {
                "planned": "coder",
                "executed": "reviewer",
                "reviewed": "coder" if item.get("auto_pipeline") else None,
            }.get(str(item.get("status")))
            if role:
                self._require_agent(role)
            self._perform(
                chat_id, message_id, "Снимаю кооперативную паузу и продолжаю с сохранённого этапа",
                "resume", task_id, timeout=3600, task_id=task_id, agent_role=role,
            )
            return
        if item.get("status") not in {"interrupted", "quota_paused", "router_paused", "changes_required"}:
            raise RuntimeError(
                "Продолжить можно только задачу после паузы, прерывания, quota, Router cooldown "
                "или с правками по ревью (changes_required)."
            )
        stage = item.get("pause_stage") or item.get("interrupted_stage")
        if item.get("status") == "changes_required" and not stage:
            stage = "execute"
        role = AGENT_STAGE_MAP.get(str(stage))
        if role is None:
            raise RuntimeError("Не удалось определить роль агента для продолжения этапа.")
        self._require_agent(role)
        self._perform(
            chat_id, message_id, f"Продолжаю этап {stage} через оркестратор",
            "resume", task_id, timeout=3600, task_id=task_id, agent_role=role,
        )

    def _retry_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        item = load_task(self.root, task_id)
        role = TASK_RETRYABLE_STATUSES.get(str(item.get("status", "")))
        if role is None:
            raise RuntimeError("Повтор доступен только для задач с ошибкой plan, execute или review.")
        self._require_agent(role)
        labels = {
            "planner": "Повторяю планирование",
            "coder": "Повторяю реализацию с сохранённого состояния",
            "reviewer": "Повторяю независимое ревью",
        }
        self._perform(
            chat_id, message_id, labels[role],
            "retry", task_id, timeout=3600, task_id=task_id, agent_role=role,
        )

    def _cancel_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        if not TASK_ID_RE.fullmatch(task_id):
            raise RuntimeError("Некорректный ID задачи.")
        store = TaskStore(self.root)
        lock_path = store.directory / f"task-{task_id}.lock"
        lock_stream = None
        try:
            with self._queue_lock:
                pending = any(
                    job.get("status") in {"queued", "running"}
                    and job.get("kind") == "cli"
                    and job.get("payload", {}).get("task_id") == task_id
                    for job in self._jobs
                )
                if pending:
                    raise RuntimeError("Для этой задачи ещё выполняется операция Telegram; отмена запрещена.")
                if lock_path.is_symlink():
                    raise RuntimeError("Файл блокировки задачи не должен быть symlink.")
                descriptor = os.open(
                    lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600,
                )
                os.fchmod(descriptor, 0o600)
                lock_stream = os.fdopen(descriptor, "a+")
                try:
                    fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Задача сейчас выполняется оркестратором; отмена запрещена.") from None
                item = store.load(task_id)
                if item.get("status") not in TASK_CANCELLABLE_STATUSES:
                    raise RuntimeError("Нельзя отменить задачу: статус изменился или уже завершён.")
                item["status"] = "cancelled"
                item["error"] = "Отменена владельцем через Telegram."
                store.save(item)
        except OSError as exc:
            raise RuntimeError(f"Не удалось безопасно отменить задачу ({type(exc).__name__}).") from None
        finally:
            if lock_stream is not None:
                try:
                    fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_stream.close()
        latest = store.load(task_id)
        self._reply(
            chat_id, message_id,
            f"⛔ Задача {task_id} отменена. Существующие файлы и worktree не удалялись.",
            task_keyboard(latest),
        )

    def _delete_task(self, chat_id: int, task_id: str) -> None:
        if not TASK_ID_RE.fullmatch(task_id):
            raise RuntimeError("Некорректный ID задачи.")
        store = TaskStore(self.root)
        lock_path = store.directory / f"task-{task_id}.lock"
        lock_stream = None
        # Keep the in-process queue lock until TaskStore has completed the
        # revision-checked delete, so a new operation cannot race this action.
        with self._queue_lock:
            pending = any(
                job.get("status") in {"queued", "running"}
                and job.get("payload", {}).get("task_id") == task_id
                for job in self._jobs
            )
            if pending:
                raise RuntimeError("Для этой задачи ещё есть операция в очереди или в работе.")
            if lock_path.is_symlink():
                raise RuntimeError("Файл блокировки задачи не должен быть symlink.")
            try:
                flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(lock_path, flags, 0o600)
                os.fchmod(descriptor, 0o600)
                lock_stream = os.fdopen(descriptor, "a+", encoding="utf-8")
                try:
                    fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Задача сейчас выполняется другим процессом; удаление запрещено.") from None
                # Read only after acquiring the same process lock used by the orchestrator.
                item = store.load(task_id)
                if item.get("status") in {"created", "planning", "executing", "reviewing"}:
                    raise RuntimeError("Нельзя удалить задачу в активном состоянии.")
                store.delete(task_id, expected_revision=item["revision"])
            except OSError as exc:
                raise RuntimeError(f"Не удалось безопасно удалить задачу ({type(exc).__name__}).") from None
            finally:
                if lock_stream is not None:
                    try:
                        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_stream.close()
        # The per-task lock file is intentionally retained: unlinking a flocked
        # inode could let another process create a new, unlocked inode.
        self.api.send(
            chat_id,
            f"🗑 Задача {task_id} удалена через TaskStore. Изменения в файлах проекта не откатывались.",
            main_keyboard(),
        )

    def process_update(self, update: dict[str, Any]) -> None:
        ok, chat_id = self.authorized(update)
        if not ok or chat_id is None:
            return
        if "message" in update:
            self.handle_message(update["message"], chat_id)
        elif "callback_query" in update:
            self.handle_callback(update["callback_query"], chat_id)

    def _consume_stop_request(self) -> bool:
        stop_flag = state_base() / "ai-team" / "telegram-controller" / "stop_requested"
        if not stop_flag.exists() or stop_flag.is_symlink():
            return False
        try:
            stop_flag.unlink()
        except OSError:
            pass
        return True

    def _signal_queue_shutdown(self) -> None:
        """Close the queue handoff at the stop decision's linearization point."""
        with self._queue_lock:
            self._queue_shutdown.set()

    def _shutdown_queue_worker(self) -> None:
        with self._queue_lock:
            self._queue_shutdown.set()
            worker = self._worker_thread
        if worker is not None and worker is not threading.current_thread():
            worker.join()
        with self._queue_lock:
            changed = False
            for job in self._jobs:
                if job.get("status") in {"queued", "running"}:
                    job["status"] = "interrupted"
                    job["updated_at"] = datetime.now(timezone.utc).isoformat()
                    job["error"] = "Контроллер завершился до фиксации результата; повтор требует явного действия владельца."
                    changed = True
            if changed:
                self._save_job_queue_locked()
            self._worker_thread = None

    def _start_heartbeat(self) -> None:
        """Heartbeat для hang-детекта Supervisor (AUTONOMY 3.0), останавливаемый при выходе."""
        stop_event = getattr(self, "_heartbeat_stop", None)
        if stop_event is None:
            stop_event = self._heartbeat_stop = threading.Event()
        thread = getattr(self, "_heartbeat_thread", None)
        if thread is not None and thread.is_alive():
            return

        def beat() -> None:
            while not stop_event.is_set():
                try:
                    write_heartbeat(self.root, "telegram", os.getpid())
                except Exception:  # noqa: BLE001 — heartbeat не должен ломать polling
                    pass
                stop_event.wait(15)

        stop_event.clear()
        try:
            write_heartbeat(self.root, "telegram", os.getpid())
        except Exception:  # noqa: BLE001 — фоновый цикл повторит попытку
            pass
        thread = threading.Thread(
            target=beat, name="ai-team-telegram-heartbeat", daemon=True
        )
        self._heartbeat_thread = thread
        thread.start()

    def _stop_heartbeat(self) -> None:
        stop_event = getattr(self, "_heartbeat_stop", None)
        if stop_event is not None:
            stop_event.set()
        thread = getattr(self, "_heartbeat_thread", None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._heartbeat_thread = None

    def run(self) -> None:
        self._acquire_polling_lock()
        self._queue_shutdown.clear()
        try:
            self._run_locked()
        finally:
            try:
                self._shutdown_queue_worker()
            finally:
                try:
                    self._stop_heartbeat()
                finally:
                    self._release_polling_lock()

    def _run_locked(self) -> None:
        self._start_heartbeat()
        self._recovered_jobs = self._recover_interrupted_jobs()
        self.api.call("setMyCommands", {"commands": [
            {"command": command, "description": description}
            for command, description in BOT_COMMANDS
        ]})
        print("AI Team Telegram controller запущен. Разрешён только настроенный owner ID.")
        # Consume a stale stop flag left by a previous run so it cannot
        # immediately terminate this instance.
        stale_flag = state_base() / "ai-team" / "telegram-controller" / "stop_requested"
        if stale_flag.exists() and not stale_flag.is_symlink():
            try:
                stale_flag.unlink()
            except OSError:
                pass
        self._notify_recovered_jobs()
        replays, interrupted = self._recover_inbox()
        for record in replays:
            try:
                self._run_inbox_update(str(record["update_id"]))
            except Exception as exc:  # noqa: BLE001
                print(f"Inbox recovery: update {record['update_id']} не восстановлен ({type(exc).__name__}).")
        if interrupted:
            self._notify_interrupted_updates(interrupted)
        attempt = 0
        while True:
            try:
                # Cooperative stop: ai-team service stop writes this flag; the
                # controller exits between polls without starting new work.
                if self._consume_stop_request():
                    self._signal_queue_shutdown()
                    print("AI Team Telegram controller остановлен по флагу сервиса.")
                    return
                updates = self.api.call("getUpdates", {
                    "offset": self.offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                }, timeout=40) or []
                attempt = 0
                # A stop flag may arrive while getUpdates is in its long poll.
                # Do not begin work from that response; unchanged offset makes
                # Telegram redeliver it safely to the next controller instance.
                if self._consume_stop_request():
                    self._signal_queue_shutdown()
                    print("AI Team Telegram controller остановлен по флагу сервиса.")
                    return
                for update in updates:
                    if self._consume_stop_request():
                        self._signal_queue_shutdown()
                        print("AI Team Telegram controller остановлен по флагу сервиса.")
                        return
                    self._ingest_update(update)
                self._poll_system_events()
            except KeyboardInterrupt:
                self._signal_queue_shutdown()
                print("AI Team Telegram controller остановлен.")
                return
            except Exception as exc:  # noqa: BLE001
                attempt += 1
                delay = self._poll_retry_delay(exc, attempt)
                print(
                    f"Ошибка Telegram controller: {type(exc).__name__}: {str(exc)[:200]} "
                    f"— повтор через {delay:.1f} с (попытка {attempt})."
                )
                if self._wait_for_retry(delay):
                    self._signal_queue_shutdown()
                    print("AI Team Telegram controller остановлен по флагу сервиса.")
                    return

    def _wait_for_retry(self, delay: float) -> bool:
        """Wait with bounded stop checks so service stop interrupts long backoff."""
        deadline = time.monotonic() + max(0.0, delay)
        while True:
            if self._consume_stop_request():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(1.0, remaining))

    @staticmethod
    def _poll_retry_delay(exc: BaseException, attempt: int) -> float:
        """Bounded delay: honor Telegram retry_after, otherwise exponential
        backoff with jitter. Never sleeps longer than 180 seconds."""
        retry_after = getattr(exc, "retry_after", None)
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            try:
                return min(float(retry_after), 180.0)
            except (OverflowError, ValueError):
                # float(10**1000) overflows: the hint is absurdly large anyway,
                # so cap at the same 180s ceiling instead of crashing polling.
                return 180.0
        base = min(60.0, 2.0 ** min(max(attempt, 1), 6))
        return round(base + random.uniform(0.0, min(base * 0.25, 5.0)), 2)

    def _notify_interrupted_updates(self, interrupted: list[dict[str, Any]]) -> None:
        lines = [
            "⚠️ После перезапуска прерваны обработки Telegram-команд:",
            "",
        ]
        keyboard_rows: list[list[dict[str, str]]] = []
        for record in interrupted[:6]:
            update = record.get("update") or {}
            message = update.get("message") or update.get("callback_query") or {}
            text = str(message.get("text") or message.get("data") or "команда")[:80]
            lines.append(f"• update {record.get('update_id')}: {text}")
            keyboard_rows.append([
                {"text": f"🔁 Повторить update {record.get('update_id')}",
                 "callback_data": f"inbox:retry:{record.get('update_id')}"},
            ])
        lines.extend([
            "",
            "Исход неизвестен, автоматический повтор не выполнялся. "
            "Повтори только если убедился, что команда не была выполнена.",
        ])
        keyboard_rows.append([{"text": "📥 Очередь", "callback_data": "home:queue"}])
        try:
            self.api.send(self.owner_id, "\n".join(lines),
                          {"inline_keyboard": keyboard_rows})
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось уведомить о прерванных updates: {type(exc).__name__}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Личный Telegram-пульт AI Team Orchestrator")
    parser.add_argument("--root", help="Корень самостоятельного проекта AI Team")
    args = parser.parse_args(argv)
    try:
        root = project_root(args.root)
        token, owner_id = load_config()
        Controller(root, TelegramAPI(token), owner_id).run()
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"Ошибка запуска AI Team Telegram: {type(exc).__name__}: {_redact_secrets(str(exc))[:400]}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
