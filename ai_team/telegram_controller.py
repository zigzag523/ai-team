#!/usr/bin/env python3
"""Private Telegram control panel for AI Team Orchestrator v2.3.

Uses only the Python standard library and the existing AI Team CLI.  The bot is
intentionally a separate Telegram bot/token, isolated from other bot sessions.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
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
    AGENT_ROLES, AGENT_LABELS, AGENT_DESCRIPTIONS, AGENT_STAGE_MAP,
    set_agent_paused, list_agent_summaries, agent_summary,
    record_agent_result, is_agent_paused, active_task_for_role,
)
from ai_team.stats import format_task_stats
from ai_team.task_store import TaskStore, TaskStoreError
from ai_team.router_policy import PAID_PROVIDERS, load_policy

TEAM_ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "AI Team Control"
SCHEMA_VERSION = 1
MAX_TELEGRAM_TEXT = 3900
TASK_ID_RE = re.compile(r"^[a-f0-9]{10}$")
JOB_ID_RE = re.compile(r"^[a-f0-9]{16}$")
JOB_SCHEMA_VERSION = 1
MAX_QUEUE_RECORDS = 100
MAX_PENDING_JOBS = 50
MAX_QUEUED_PLAN_CHARS = 50_000
BOT_TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{20,}$")
MODEL_ROLE_LABELS = {
    "general": "General", "planner": "Planner", "coder": "Coder",
    "reviewer": "Reviewer", "tester": "Tester",
}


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


def _reject_symlink_components(path: Path) -> None:
    """Fail closed when any existing path component is a symbolic link.

    Checking only the file and its immediate parent leaves ancestor links
    (for example a symlinked XDG_CONFIG_HOME) able to redirect config reads.
    """
    current = path
    while True:
        if current.is_symlink():
            raise RuntimeError("Путь к настройкам Telegram содержит symlink; запуск остановлен.")
        if current.parent == current:
            return
        current = current.parent


def load_config(path: Path | None = None) -> tuple[str, int]:
    source = path or config_path()
    _reject_symlink_components(source)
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
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:20]
    path = state_base() / "ai-team" / "orchestrator" / digest
    if path.is_symlink():
        raise RuntimeError("Каталог задач AI Team не должен быть symlink.")
    return path


def job_queue_path(root: Path) -> Path:
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:20]
    return state_base() / "ai-team" / "telegram-controller" / digest / "jobs.json"


def list_tasks(root: Path) -> list[dict[str, Any]]:
    return TaskStore(root).list()


def load_task(root: Path, task_id: str) -> dict[str, Any]:
    return TaskStore(root).load(task_id)


def save_task(root: Path, item: dict[str, Any]) -> None:
    store = TaskStore(root)
    if not store.task_path(str(item.get("id", ""))).is_file():
        raise RuntimeError("Файл задачи недоступен для безопасного обновления.")
    store.save(item)


def _utf16_units(value: str) -> int:
    """Telegram counts message length in UTF-16 code units, not Python characters."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in value)


def chunks(text: str, limit: int = MAX_TELEGRAM_TEXT) -> list[str]:
    value = str(text or "").strip() or "(пустой ответ)"
    if limit < 2:
        raise ValueError("Лимит Telegram-сообщения должен быть не меньше 2 UTF-16 единиц.")
    result: list[str] = []
    start = 0
    while start < len(value):
        end = start
        units = 0
        while end < len(value):
            char_units = 2 if ord(value[end]) > 0xFFFF else 1
            if units + char_units > limit:
                break
            units += char_units
            end += 1
        if end < len(value):
            preferred = value.rfind("\n", start + max(1, limit // 3), end)
            if preferred >= start:
                end = preferred + 1
        if end == start:
            # A supplementary character needs two UTF-16 units; the minimum
            # limit check above guarantees it always fits.
            end += 1
        result.append(value[start:end])
        start = end
    return result


def main_keyboard() -> dict[str, Any]:
    return {"inline_keyboard": [
        [{"text": "📊 Сводка", "callback_data": "home:status"},
         {"text": "📋 Задачи", "callback_data": "home:tasks"}],
        [{"text": "🧠 Маршруты", "callback_data": "home:routes"},
         {"text": "🧭 Проверка Router", "callback_data": "home:router-check"}],
        [{"text": "🎛 Модели", "callback_data": "home:models"}],
        [{"text": "🩺 Диагностика", "callback_data": "home:doctor"},
         {"text": "📉 Квоты Codex", "callback_data": "home:quota"}],
        [{"text": "➕ Новая задача", "callback_data": "home:new"}],
        [{"text": "🤖 Агенты", "callback_data": "home:agents"},
         {"text": "📈 Статистика", "callback_data": "home:stats"}],
        [{"text": "📥 Очередь операций", "callback_data": "home:queue"}],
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
    if status in {"interrupted", "quota_paused", "router_paused"}:
        rows.append([{"text": "▶️ Продолжить задачу", "callback_data": f"resume:{task_id}"}])
    elif status == "plan_failed":
        rows.append([{"text": "🔁 Повторить планирование", "callback_data": f"retry:{task_id}"}])
    if status not in {"created", "planning", "executing", "reviewing"}:
        rows.append([{"text": "🗑 Удалить задачу", "callback_data": f"ask:delete:{task_id}"}])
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
    """Build a confirmation keyboard whose approve button carries a one-time token."""
    labels = {
        "exec": "Да, запустить Codex",
        "apply": "Да, применить проверенный diff",
        "delete": "Да, удалить задачу",
    }
    return {"inline_keyboard": [
        [{"text": labels[action], "callback_data": f"yes:{action}:{task_id}:{token}"}],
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
    return "\n".join(lines)


MAX_TELEGRAM_RESPONSE_BYTES = 1_048_576


def _retry_after_from_payload(payload: Any) -> float | None:
    if not isinstance(payload, dict):
        return None
    parameters = payload.get("parameters")
    value = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0:
        return None
    return min(numeric, 3600.0)


class TelegramAPIError(RuntimeError):
    def __init__(self, message: str, error_code: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


def polling_retry_delay(failure_count: int, error: BaseException) -> float:
    """Bounded reconnect delay; prefer Telegram's explicit flood-control value."""
    if isinstance(error, TelegramAPIError) and error.retry_after is not None:
        return min(max(error.retry_after, 1.0), 60.0)
    exponent = min(max(int(failure_count) - 1, 0), 5)
    return float(min(2 ** exponent, 30))


class TelegramAPI:
    def __init__(self, token: str):
        self._base = f"https://api.telegram.org/bot{token}/"

    @staticmethod
    def _decode_error(raw: bytes, fallback_code: int | None = None) -> tuple[int | None, float | None]:
        try:
            payload = json.loads(raw[:16_384].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        code = payload.get("error_code") if isinstance(payload, dict) else None
        if isinstance(code, bool) or not isinstance(code, int):
            code = fallback_code
        return code, _retry_after_from_payload(payload)

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 45) -> Any:
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._base + method, data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(MAX_TELEGRAM_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                error_body = exc.read(16_384)
            except Exception:
                error_body = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            code, retry_after = self._decode_error(error_body, exc.code)
            raise TelegramAPIError(
                f"Telegram API вернул HTTP {exc.code} для {method}.",
                error_code=code, retry_after=retry_after,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RuntimeError(f"Не удалось связаться с Telegram API ({method}).") from None
        if len(raw) > MAX_TELEGRAM_RESPONSE_BYTES:
            raise RuntimeError(f"Ответ Telegram API ({method}) превышает допустимый размер.")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RuntimeError(f"Telegram API вернул некорректный JSON ({method}).") from None
        if not isinstance(result, dict) or not result.get("ok"):
            code, retry_after = self._decode_error(raw)
            if code is None:
                code = "unknown"
            raise TelegramAPIError(
                f"Telegram API отклонил {method} (код {code}).",
                error_code=code if isinstance(code, int) else None,
                retry_after=retry_after,
            )
        return result.get("result")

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


def _redact_secrets(value: str) -> str:
    """Hide common API-key and Telegram-token formats before Telegram output."""
    value = re.sub(r"\bAIza[0-9A-Za-z_-]{20,}\b", "[секрет скрыт]", value)
    value = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "[секрет скрыт]", value)
    value = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b", "[секрет скрыт]", value)
    return value


def _render_tasks(items: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    if not items:
        return "📋 Задачи AI Team\n\nЗадач пока нет. Нажми «Новая задача», чтобы отправить запрос планировщику.", main_keyboard()
    lines = ["📋 Задачи AI Team", ""]
    rows: list[list[dict[str, str]]] = []
    for item in items[:20]:
        task_id = str(item["id"])
        title = str(item.get("title") or "Без названия")[:48]
        status = str(item.get("status", "?"))[:28]
        lines.append(f"• {title}\n  {task_id} · {status}")
        rows.append([{"text": f"{title[:30]} · {status[:16]}", "callback_data": f"task:{task_id}"}])
    rows.append([{"text": "➕ Новая задача", "callback_data": "home:new"},
                 {"text": "🏠 Главное меню", "callback_data": "home:menu"}])
    return "\n".join(lines), {"inline_keyboard": rows}


class Controller:
    def __init__(self, root: Path, api: TelegramAPI, owner_id: int):
        self.root = root
        self.api = api
        self.owner_id = owner_id
        self.pending_new_task = False
        self._model_choices: dict[str, dict[str, str]] = {}
        self._model_actions: dict[str, dict[str, str]] = {}
        self._model_action_purposes: dict[str, str] = {}
        # Single-use, owner-bound confirmations for destructive decisions.
        self._pending_confirmations: dict[str, dict[str, Any]] = {}
        self.offset_path = state_base() / "ai-team" / "telegram-controller" / "offset.json"
        self.offset = self._load_offset()
        self.queue_path = job_queue_path(root)
        self._queue_lock = threading.RLock()
        self._worker_thread: threading.Thread | None = None
        self._jobs = self._load_job_queue()
        # Queue recovery mutates persistent state and therefore runs only after
        # run() has acquired the process-wide Telegram polling lock.
        self._recovered_jobs: list[dict[str, Any]] = []

    def _remember_confirmation(self, action: str, task_id: str, chat_id: int,
                               item: dict[str, Any]) -> str:
        """Issue a single-use token bound to action, task, revision and owner chat."""
        self._prune_confirmations()
        token = secrets.token_hex(8)
        while token in self._pending_confirmations:
            token = secrets.token_hex(8)
        self._pending_confirmations[token] = {
            "action": action,
            "task_id": task_id,
            "chat_id": chat_id,
            "revision": item.get("revision"),
            "created_at": time.time(),
        }
        return token

    def _prune_confirmations(self) -> None:
        now = time.time()
        for token, record in list(self._pending_confirmations.items()):
            if now - record.get("created_at", 0) > 900:
                self._pending_confirmations.pop(token, None)

    def _consume_confirmation(self, token: str, action: str, task_id: str,
                              chat_id: int, item: dict[str, Any]) -> None:
        """Validate and burn a confirmation before the underlying action runs."""
        record = self._pending_confirmations.pop(token, None)
        if record is None:
            raise RuntimeError("Подтверждение уже использовано или устарело. Открой задачу заново.")
        if (record.get("action") != action or record.get("task_id") != task_id
                or record.get("chat_id") != chat_id):
            raise RuntimeError("Подтверждение не соответствует операции. Открой задачу заново.")
        if time.time() - record.get("created_at", 0) > 900:
            raise RuntimeError("Срок действия подтверждения истёк. Открой задачу заново.")
        if item.get("revision") != record.get("revision"):
            raise RuntimeError("Задача изменилась после подтверждения. Открой её заново.")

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
        allowed_kinds = {"cli", "plan", "routes", "router-diagnose"}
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
            elif kind in {"routes", "router-diagnose"} and payload:
                raise RuntimeError("Некорректная запись локальной проверки Router в очереди Telegram.")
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
                self._jobs.pop()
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
        if kind == "routes":
            return self._show_routes_sync(chat_id, message_id)
        if kind == "router-diagnose":
            return self._show_router_diagnostics_sync(chat_id, message_id)
        raise RuntimeError("Неизвестный тип операции в очереди.")

    def _show_queue(self, chat_id: int, message_id: int | None = None) -> None:
        with self._queue_lock:
            jobs = [dict(item) for item in self._jobs[-8:]]
        if not jobs:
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
            text = "\n".join(lines).strip()
        keyboard = {"inline_keyboard": [[{"text": "🔄 Обновить очередь", "callback_data": "home:queue"}],
                                         [{"text": "🏠 Главное меню", "callback_data": "home:menu"}]]}
        self._reply(chat_id, message_id, text, keyboard)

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

    def _load_offset(self) -> int:
        path = self.offset_path
        if path.is_symlink() or path.parent.is_symlink():
            raise RuntimeError("Файл или каталог offset Telegram не должен быть symlink.")
        if not path.exists():
            return 0
        if not path.is_file() or path.stat().st_size > 8_192:
            raise RuntimeError("Файл offset Telegram недоступен или слишком большой.")
        if os.name == "posix":
            if path.stat().st_mode & 0o077:
                raise RuntimeError("Небезопасные права offset Telegram; требуются права 600.")
            if path.parent.stat().st_mode & 0o077:
                raise RuntimeError("Небезопасные права каталога offset Telegram; требуются права 700.")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raise RuntimeError("Файл offset Telegram повреждён; автоматический сброс запрещён во избежание повторов.") from None
        value = data.get("next_offset") if isinstance(data, dict) else None
        if type(value) is not int or value < 0:
            raise RuntimeError("Файл offset Telegram содержит некорректное смещение; автоматический сброс запрещён.")
        return value

    def _save_offset(self, value: int) -> None:
        if type(value) is not int or value < 0:
            raise ValueError("Telegram update offset должен быть неотрицательным целым числом.")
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
                # Android filesystems may not support directory fsync.
                pass
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        self.offset = value

    def _acquire_instance_lock(self):
        path = self.offset_path.with_name("controller.lock")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.parent.is_symlink() or path.is_symlink():
            raise RuntimeError("Небезопасный путь блокировки Telegram controller.")
        os.chmod(path.parent, 0o700)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        stream = os.fdopen(descriptor, "a+", encoding="utf-8")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise RuntimeError("Telegram controller уже запущен в другом процессе.") from None
        except Exception:
            stream.close()
            raise
        return stream

    def authorized(self, update: dict[str, Any]) -> tuple[bool, int | None]:
        """Authorize an update strictly: one source, owner sender, owner private chat.

        A private Telegram chat always has chat.id == from.id.  Accepting any
        private chat id would let a forged update redirect replies (including
        plans and diffs) to a different chat.  Booleans are rejected explicitly
        because bool is a subclass of int in Python.
        """
        if not isinstance(update, dict):
            return False, None
        has_message = "message" in update
        has_callback = "callback_query" in update
        if has_message == has_callback:
            # Missing or ambiguous update source: fail closed.
            return False, None
        source = update.get("message") if has_message else update.get("callback_query")
        if not isinstance(source, dict):
            return False, None
        user = source.get("from")
        if not isinstance(user, dict):
            return False, None
        if has_message:
            chat = source.get("chat")
        else:
            nested = source.get("message")
            chat = nested.get("chat") if isinstance(nested, dict) else None
            if chat is None:
                chat = source.get("chat")
        if not isinstance(chat, dict):
            return False, None
        user_id = user.get("id")
        chat_id = chat.get("id")
        if type(user_id) is not int or type(chat_id) is not int:
            return False, None
        if chat_id <= 0 or chat.get("type") != "private":
            return False, None
        if user_id != self.owner_id or chat_id != self.owner_id:
            return False, None
        return True, chat_id

    def _require_agent(self, role: str) -> None:
        if role not in AGENT_ROLES:
            raise RuntimeError("Неизвестная роль агента.")
        if is_agent_paused(role):
            raise RuntimeError(f"Агент {AGENT_LABELS[role]} приостановлен. Возобнови его в разделе «🤖 Агенты».")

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

    def _remember_model_action(self, role: str, provider: str, model: str,
                               *, purpose: str | None = None) -> str:
        while len(self._model_actions) >= 200:
            stale = next(iter(self._model_actions))
            self._model_actions.pop(stale, None)
            self._model_action_purposes.pop(stale, None)
        token = secrets.token_hex(4)
        while (token in self._model_actions or token in self._model_choices
               or token in self._model_action_purposes):
            token = secrets.token_hex(4)
        self._model_actions[token] = {"role": role, "provider": provider, "model": model}
        if purpose is not None:
            self._model_action_purposes[token] = purpose
        return token

    def _check_model_action_purpose(self, token: str, expected: str) -> None:
        """Reject a callback token reused for a different model operation."""
        actual = self._model_action_purposes.pop(token, None)
        if actual is not None and actual != expected:
            raise RuntimeError("Кнопка устарела. Открой раздел «Модели» заново.")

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
        self._safe_reply(chat_id, message_id,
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
                if isinstance(item, dict)
            }
            if routes:
                first = routes[0]
                marker = "✅" if (first.get("provider"), first.get("model")) in approved else "⚠️ не в allow-list"
                lines.append(f"• {labels[role]}: {first['provider']}/{first['model']} — {marker}")
                if len(routes) > 1:
                    lines.append(f"  Fallback-маршрутов: {len(routes) - 1}")
            else:
                lines.append(f"• {labels[role]}: не настроена")
            rows.append([
                {"text": f"🎯 {labels[role]}", "callback_data": f"models:role:{role}"},
                {"text": f"🔁 Fallback {labels[role]}", "callback_data": f"models:fallbacks:{role}"},
            ])
        lines.extend(["", "Провайдеры с найденными ключами:"])
        available = [meta["label"] for meta in router.PROVIDERS.values() if keys.get(meta["key"])]
        lines.append(", ".join(available) if available else "Ключи не найдены в окружении процесса.")
        paid = policy.get("router_paid_routes", {})
        paid_lines = []
        for role in ("planner", "reviewer"):
            entries = paid.get(role, [])
            if entries:
                paid_lines.append(f"{labels[role]}: Tooken Club / {entries[0].get('model', 'неизвестная модель')} (только явный платный режим)")
            else:
                paid_lines.append(f"{labels[role]}: не разрешён")
        lines.extend(["", "Платный Tooken Club:", *[f"• {item}" for item in paid_lines]])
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
        entries = policy.get("router_free_routes", {}).get(role, [])
        current = config["roles"].get(role, [])
        current_primary = current[0] if current else None
        rows: list[list[dict[str, str]]] = []
        self._model_choices.clear()
        visible = 0
        skipped_no_key = 0
        lines = [f"🎛 Выбор основной модели · {labels[role]}", "",
                 "Доступны только пары provider/model из бесплатного allow-list."]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            provider, model = entry.get("provider"), entry.get("model")
            if provider in PAID_PROVIDERS or provider not in router.PROVIDERS or not isinstance(model, str):
                continue
            meta = router.PROVIDERS[provider]
            if not keys.get(meta["key"]):
                skipped_no_key += 1
                continue
            token = secrets.token_hex(4)
            self._model_choices[token] = {"role": role, "provider": provider, "model": model}
            selected = current_primary == {"provider": provider, "model": model}
            caption = f"{'✅ ' if selected else ''}{meta['label']} · {model}"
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
            f"🔁 Fallback-цепочка · {labels[role]}", "",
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
                move_token = self._remember_model_action(role, provider, model, purpose="move")
                remove_token = self._remember_model_action(role, provider, model, purpose="askremove")
                rows.append([
                    {"text": f"⬆️ {index}", "callback_data": f"models:move:{move_token}:up"},
                    {"text": f"⬇️ {index}", "callback_data": f"models:move:{move_token}:down"},
                    {"text": f"🗑 {index}", "callback_data": f"models:askremove:{remove_token}"},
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
                token = self._remember_model_action(role, entry["provider"], entry["model"], purpose="add")
                meta = router.PROVIDERS[entry["provider"]]
                caption = f"➕ {meta['label']} · {entry['model']}"[:60]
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
        self._check_model_action_purpose(token, "add")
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
        self._check_model_action_purpose(token, "move")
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
        self._check_model_action_purpose(token, "askremove")
        if action is None:
            self._stale_model_action(chat_id, message_id)
            return
        router, config, policy, keys = self._load_model_context()
        role, provider, model = self._validate_free_action(action, router, policy, keys)
        routes = config["roles"].get(role, [])
        if not any(item.get("provider") == provider and item.get("model") == model for item in routes):
            raise RuntimeError("Маршрут больше не настроен; открой раздел «Модели» заново.")
        confirm_token = self._remember_model_action(role, provider, model, purpose="yesremove")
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
        self._check_model_action_purpose(token, "yesremove")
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
            self._reply(chat_id, message_id,
                        "Эта кнопка устарела. Открой раздел «Модели» и выбери вариант заново.",
                        main_keyboard())
            return
        role, provider, model = choice["role"], choice["provider"], choice["model"]
        router, _config, policy, keys = self._load_model_context()
        # Re-validate against the live policy immediately before writing.  A
        # cached choice must never activate a paid or unknown route, even if
        # the policy loader is bypassed or the policy changed since rendering.
        if provider in PAID_PROVIDERS:
            raise RuntimeError("Платный провайдер нельзя активировать из Telegram. Маршрут не изменён.")
        roles = getattr(router, "ROLES", None)
        if provider not in router.PROVIDERS or (roles is not None and role not in roles):
            raise RuntimeError("Провайдер или роль неизвестны. Маршрут не изменён.")
        approved = self._free_policy_pairs(policy, role)
        if not any(item["provider"] == provider and item["model"] == model for item in approved):
            raise RuntimeError("Эта модель больше не разрешена в бесплатной policy. Маршрут не изменён.")
        meta = router.PROVIDERS.get(provider)
        if not meta or not keys.get(meta["key"]):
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
        self._safe_reply(chat_id, message_id,
                         "✅ Основная модель обновлена. Fallback-маршруты сохранены.\n\n" +
                         (output or f"{role}: {provider}/{model}"), main_keyboard())
        self._show_models(chat_id)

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
            lines.append(f"• {summary['label']}: {state}; успехи {summary['successes']}; ошибки {summary['failures']}")
        self._reply(chat_id, message_id, "\n".join(lines), main_keyboard())

    def _home(self, chat_id: int, message_id: int | None = None) -> None:
        text = (
            "🤖 AI TEAM · ПАНЕЛЬ УПРАВЛЕНИЯ\n\n"
            "Здесь можно смотреть задачи и квоты, проверять маршруты, создавать планы через бесплатный Router "
            "и отдельно подтверждать действия, которые меняют проект или расходуют Codex-квоту.\n\n"
            "Выбери раздел:"
        )
        if message_id is None:
            self.api.send(chat_id, text, main_keyboard())
        else:
            self.api.edit(chat_id, message_id, text, main_keyboard())

    def _show_status(self, chat_id: int, message_id: int | None = None) -> None:
        task_store = TaskStore(self.root)
        items = task_store.list()
        text = "📊 Состояние AI Team\n\n" + _task_counts(items)
        if task_store.last_list_errors:
            text += (
                f"\n\n⚠️ Повреждённые записи задач: "
                f"{len(task_store.last_list_errors)}. Они не изменены и требуют ручной проверки."
            )
        text += "\n\n" + "\n".join(_read_router_guards(self.root))
        text += "\n\nАгенты:\n" + "\n".join(
            f"• {item['label']}: {'пауза' if item['paused'] else 'активен'}"
            for item in list_agent_summaries()
        )
        text += "\n\nCodex не запускался при просмотре этой сводки."
        self._reply(chat_id, message_id, text, main_keyboard())

    def _show_tasks(self, chat_id: int, message_id: int | None = None) -> None:
        task_store = TaskStore(self.root)
        text, keyboard = _render_tasks(task_store.list())
        if task_store.last_list_errors:
            count = len(task_store.last_list_errors)
            text += (
                f"\n\n⚠️ Обнаружены повреждённые записи: {count}. "
                "Они скрыты из списка, не удалены и требуют ручной проверки."
            )
        self._reply(chat_id, message_id, text, keyboard)

    def _show_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        item = load_task(self.root, task_id)
        self._reply(chat_id, message_id, task_summary(item), task_keyboard(item))

    def _reply(self, chat_id: int, message_id: int | None, text: str,
               keyboard: dict[str, Any] | None) -> None:
        if message_id is None or len(chunks(text)) > 1:
            self.api.send(chat_id, text, keyboard)
        else:
            self.api.edit(chat_id, message_id, text, keyboard)

    def _safe_send(self, chat_id: int, text: str,
                   keyboard: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """A Telegram delivery failure must not abort an already queued local operation."""
        try:
            return self.api.send(chat_id, text, keyboard)
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось отправить уведомление Telegram: {type(exc).__name__}.")
            return None

    def _safe_reply(self, chat_id: int, message_id: int | None, text: str,
                    keyboard: dict[str, Any] | None) -> None:
        try:
            self._reply(chat_id, message_id, text, keyboard)
        except Exception as exc:  # noqa: BLE001
            print(f"Не удалось доставить результат операции в Telegram: {type(exc).__name__}.")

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
        self._safe_reply(chat_id, message_id, f"⏳ {label}. Оркестратор выполняет операцию на устройстве…", None)
        code, output = _run_cli(self.root, *args, timeout=timeout)
        if agent_role:
            record_agent_result(agent_role, code == 0, "" if code == 0 else output[:500])
        result = ("✅ Готово" if code == 0 else f"⚠️ Операция завершилась с кодом {code}") + "\n\n" + output[:1700]
        if task_id:
            try:
                item = load_task(self.root, task_id)
                combined = result + "\n\n" + task_summary(item)[:1700]
                self._safe_reply(chat_id, message_id, combined, task_keyboard(item))
                return code
            except Exception:
                pass
        self._safe_reply(chat_id, message_id, result, main_keyboard())
        return code

    def _new_task(self, chat_id: int) -> None:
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
            progress = self._safe_send(chat_id, "⏳ Создаю план через Router. Codex не используется, файлы проекта не изменяются…")
            progress_id = progress.get("message_id") if isinstance(progress, dict) else None
            code, output = _run_cli(
                self.root, "plan", "--title", title, "--task-file", str(task_file),
                "--planner", "router", "--reviewer", "router", timeout=1800,
            )
            record_agent_result("planner", code == 0, "" if code == 0 else output[:500])
            current = list_tasks(self.root)
            created = next((item for item in current if item["id"] not in before), None)
            result = ("✅ Планирование завершено" if code == 0 else f"⚠️ Планирование остановлено (код {code})")
            if created:
                final_text = result + "\n\n" + output[:1300] + "\n\n" + task_summary(created)[:1900]
                self._safe_reply(chat_id, progress_id, final_text, task_keyboard(created))
            else:
                self._safe_reply(chat_id, progress_id, result + "\n\n" + output[:3500], main_keyboard())
            return code
        finally:
            try:
                task_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _show_help(self, chat_id: int, message_id: int | None = None) -> None:
        text = (
            "ℹ️ СПРАВКА AI TEAM\n\n"
            "/start — открыть панель\n"
            "/status — состояние и активность\n"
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

    def handle_message(self, message: dict[str, Any], chat_id: int) -> None:
        text = str(message.get("text") or "").strip()
        if not text:
            return
        if text.startswith("/"):
            command = text.split()[0].split("@", 1)[0].lower()
            if command == "/cancel":
                self.pending_new_task = False
                self.api.send(chat_id, "Ввод задачи отменён.", main_keyboard())
            elif command in {"/start", "/menu"}:
                self.pending_new_task = False
                self._home(chat_id)
            elif command == "/status":
                self._show_status(chat_id)
            elif command in {"/tasks", "/list"}:
                self._show_tasks(chat_id)
            elif command == "/models":
                self._show_models(chat_id)
            elif command == "/help":
                self._show_help(chat_id)
            elif command == "/agents":
                self._show_agents(chat_id)
            elif command == "/stats":
                self._show_stats(chat_id)
            elif command == "/queue":
                self._show_queue(chat_id)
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
                self.api.send(chat_id, "Неизвестная команда. Отправь /help, чтобы посмотреть доступные команды.", main_keyboard())
            return
        if self.pending_new_task:
            self.pending_new_task = False
            try:
                self._create_plan(chat_id, text)
            except Exception as exc:  # noqa: BLE001
                detail = _redact_secrets(str(exc))[:300]
                self.api.send(chat_id, f"Не удалось создать задачу: {type(exc).__name__}: {detail}", main_keyboard())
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
            output = _redact_secrets("\n".join(x for x in (proc.stdout.strip(), proc.stderr.strip()) if x))
        except (OSError, subprocess.TimeoutExpired) as exc:
            code, output = 1, f"Не удалось прочитать маршруты: {type(exc).__name__}."
        self._safe_reply(chat_id, message_id, ("🧠 Маршруты Router\n\n" if code == 0 else "⚠️ Ошибка чтения маршрутов\n\n") + (output or "Нет вывода."), main_keyboard())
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
        self._safe_reply(chat_id, message_id, title + (output or "Нет вывода."), main_keyboard())
        return code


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
            elif data == "home:status":
                self._show_status(chat_id, message_id)
            elif data == "home:tasks":
                self._show_tasks(chat_id, message_id)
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
            elif len(parts) == 2 and parts[0] == "resume":
                self._resume_task(chat_id, message_id, parts[1])
            elif len(parts) == 2 and parts[0] == "retry":
                self._retry_task(chat_id, message_id, parts[1])
            elif len(parts) == 3 and parts[0] == "ask" and parts[1] == "delete":
                item = load_task(self.root, parts[2])
                if item.get("status") in {"created", "planning", "executing", "reviewing"}:
                    raise RuntimeError("Нельзя удалить задачу в активном состоянии.")
                token = self._remember_confirmation("delete", parts[2], chat_id, item)
                self.api.edit(chat_id, message_id,
                              f"⚠️ Удаление задачи {parts[2]}.\n\nФайл задачи будет удалён безвозвратно. Изменения в проекте не откатываются.",
                              confirm_keyboard("delete", parts[2], token))
            elif len(parts) == 4 and parts[0] == "yes" and parts[1] == "delete":
                item = load_task(self.root, parts[2])
                self._consume_confirmation(parts[3], "delete", parts[2], chat_id, item)
                if item.get("status") in {"created", "planning", "executing", "reviewing"}:
                    raise RuntimeError("Нельзя удалить задачу в активном состоянии.")
                self._delete_task(chat_id, parts[2])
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
                token = self._remember_confirmation(action, parts[2], chat_id, item)
                self.api.edit(chat_id, message_id, warning, confirm_keyboard(action, parts[2], token))
            elif len(parts) == 4 and parts[0] == "yes" and parts[1] in {"exec", "apply"}:
                self._require_agent("coder")
                item = load_task(self.root, parts[2])
                action = parts[1]
                self._consume_confirmation(parts[3], action, parts[2], chat_id, item)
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
        except Exception as exc:  # noqa: BLE001
            detail = _redact_secrets(str(exc))[:300]
            self.api.send(chat_id, f"⚠️ {type(exc).__name__}: {detail}", main_keyboard())

    def _resume_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        item = load_task(self.root, task_id)
        if item.get("status") not in {"interrupted", "quota_paused", "router_paused"}:
            raise RuntimeError("Продолжить можно только задачу со статусом interrupted, quota_paused или router_paused.")
        stage = item.get("pause_stage") or item.get("interrupted_stage")
        role = AGENT_STAGE_MAP.get(str(stage))
        if role is None:
            raise RuntimeError("Не удалось определить роль агента для продолжения этапа.")
        self._require_agent(role)
        self._perform(chat_id, message_id, f"Продолжаю этап {stage} через оркестратор",
                      "resume", task_id, timeout=3600, task_id=task_id, agent_role=role)

    def _retry_task(self, chat_id: int, message_id: int | None, task_id: str) -> None:
        # Check pause before touching the task record: a paused planner must not
        # cause a failed task to be relabelled as cancelled.
        self._require_agent("planner")
        item = load_task(self.root, task_id)
        if item.get("status") != "plan_failed":
            raise RuntimeError("Повторное планирование доступно только для задачи со статусом plan_failed.")
        request = str(item.get("request") or "").strip()
        job_id = self._create_plan(chat_id, request, from_user=False)
        if job_id:
            item["status"] = "cancelled"
            item["error"] = "Повторное планирование создано как новая задача из Telegram."
            save_task(self.root, item)
            self.api.send(chat_id, f"🔁 Повторное планирование добавлено в очередь (ID {job_id[:8]}). Исходная запись помечена cancelled.", main_keyboard())

    def _delete_task(self, chat_id: int, task_id: str) -> None:
        if not TASK_ID_RE.fullmatch(task_id):
            raise RuntimeError("Некорректный ID задачи.")
        directory = task_state_dir(self.root)
        lock_path = directory / f"task-{task_id}.lock"
        task_path = directory / f"{task_id}.json"
        lock_stream = None
        # Keep the in-process queue lock until deletion is complete so a new
        # operation for this task cannot be enqueued concurrently.
        with self._queue_lock:
            pending = any(
                job.get("status") in {"queued", "running"}
                and job.get("payload", {}).get("task_id") == task_id
                for job in self._jobs
            )
            if pending:
                raise RuntimeError("Для этой задачи ещё есть операция в очереди или в работе.")
            if lock_path.is_symlink() or task_path.is_symlink():
                raise RuntimeError("Файл задачи или блокировки не должен быть symlink.")
            try:
                flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                descriptor = os.open(lock_path, flags, 0o600)
                os.fchmod(descriptor, 0o600)
                lock_stream = os.fdopen(descriptor, "a+", encoding="utf-8")
                try:
                    fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise RuntimeError("Задача сейчас выполняется другим процессом; удаление запрещено.") from None
                # Re-read only after acquiring the same OS lock used by the orchestrator.
                item = load_task(self.root, task_id)
                if item.get("status") in {"created", "planning", "executing", "reviewing"}:
                    raise RuntimeError("Нельзя удалить задачу в активном состоянии.")
                if not task_path.is_file() or task_path.is_symlink():
                    raise RuntimeError("Файл задачи недоступен для удаления.")
                task_path.unlink()
                lock_path.unlink(missing_ok=True)
                self.api.send(chat_id, f"🗑 Задача {task_id} удалена. Изменения в файлах проекта не откатывались.", main_keyboard())
            except OSError as exc:
                raise RuntimeError(f"Не удалось безопасно удалить задачу ({type(exc).__name__}).") from None
            finally:
                if lock_stream is not None:
                    try:
                        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_stream.close()

    def process_update(self, update: dict[str, Any]) -> None:
        ok, _chat_id = self.authorized(update)
        if not ok:
            return
        # Always use the configured owner id as the delivery target, never a
        # chat id taken from the update itself.
        if "message" in update:
            self.handle_message(update["message"], self.owner_id)
        elif "callback_query" in update:
            self.handle_callback(update["callback_query"], self.owner_id)

    def run(self) -> None:
        instance_lock = self._acquire_instance_lock()
        try:
            self._run_locked()
        finally:
            try:
                fcntl.flock(instance_lock.fileno(), fcntl.LOCK_UN)
            finally:
                instance_lock.close()

    def _run_locked(self) -> None:
        self._recovered_jobs = self._recover_interrupted_jobs()
        self.api.call("setMyCommands", {"commands": [
            {"command": "start", "description": "Открыть панель управления"},
            {"command": "status", "description": "Сводка AI Team"},
            {"command": "tasks", "description": "Список задач"},
            {"command": "list", "description": "Список задач (алиас)"},
            {"command": "models", "description": "Просмотр и выбор моделей Router"},
            {"command": "help", "description": "Справка по командам"},
            {"command": "agents", "description": "Состояние и управление агентами"},
            {"command": "stats", "description": "Статистика AI Team"},
            {"command": "queue", "description": "Очередь операций"},
            {"command": "routes", "description": "Маршруты Router"},
            {"command": "routercheck", "description": "Локальная диагностика Router"},
            {"command": "quota", "description": "Квота Codex"},
            {"command": "doctor", "description": "Диагностика установки"},
            {"command": "new", "description": "Создать задачу через Router"},
            {"command": "cancel", "description": "Отменить ввод задачи"},
        ]})
        print("AI Team Telegram controller запущен. Разрешён только настроенный owner ID.")
        self._notify_recovered_jobs()
        failure_count = 0
        while True:
            try:
                updates = self.api.call("getUpdates", {
                    "offset": self.offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                }, timeout=40) or []
                failure_count = 0
                for update in updates:
                    next_offset = int(update.get("update_id", self.offset)) + 1
                    # Persist before processing: at-most-once delivery is safer than
                    # accidentally repeating a Codex execution after a restart.
                    self._save_offset(next_offset)
                    self.process_update(update)
            except KeyboardInterrupt:
                print("AI Team Telegram controller остановлен.")
                return
            except Exception as exc:  # noqa: BLE001
                failure_count += 1
                delay = polling_retry_delay(failure_count, exc)
                print(
                    f"Ошибка Telegram controller: {type(exc).__name__}: {_redact_secrets(str(exc))[:240]}. "
                    f"Повтор через {delay:g} с."
                )
                time.sleep(delay)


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
