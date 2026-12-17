"""Read Codex account rate limits through the local Codex app-server.

This module never reads Codex auth files or prints credentials. The app-server
uses the already configured Codex login and returns only quota metadata.
"""
from __future__ import annotations

import json
import math
import os
import select
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any


CHATGPT_DEFAULT_BASE_URL = "https://chatgpt.com/backend-api/"


class CodexUsageError(RuntimeError):
    """Codex usage could not be established safely."""


@dataclass(frozen=True)
class UsageWindow:
    bucket: str
    name: str
    used_percent: float
    resets_at: int | None


@dataclass(frozen=True)
class CodexUsage:
    available: bool
    windows: tuple[UsageWindow, ...] = ()
    ordinary_usage_allowed: bool | None = None
    reason: str = ""
    auth_type: str | None = None


def _read_json_line(fd: int, buffer: bytearray, deadline: float) -> dict[str, Any]:
    while True:
        newline = buffer.find(b"\n")
        if newline >= 0:
            raw = bytes(buffer[:newline]).strip()
            del buffer[: newline + 1]
            if not raw:
                continue
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                return value
            continue

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CodexUsageError("Тайм-аут при чтении лимитов Codex.")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise CodexUsageError("Тайм-аут при чтении лимитов Codex.")
        chunk = os.read(fd, 65536)
        if not chunk:
            raise CodexUsageError("Codex app-server закрыл канал до ответа о лимитах.")
        buffer.extend(chunk)
        if len(buffer) > 1024 * 1024:
            raise CodexUsageError("Ответ Codex app-server слишком большой.")


def _request(proc: Any, reader_buffer: bytearray, request: dict[str, Any], request_id: int,
             timeout: float) -> dict[str, Any]:
    if proc.stdin is None or proc.stdout is None:
        raise CodexUsageError("Не удалось открыть канал Codex app-server.")
    proc.stdin.write((json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8"))
    proc.stdin.flush()
    deadline = time.monotonic() + timeout
    while True:
        message = _read_json_line(proc.stdout.fileno(), reader_buffer, deadline)
        if message.get("id") == request_id:
            if "error" in message:
                error = message.get("error")
                reason = "usageUnavailable"
                if isinstance(error, dict):
                    data = error.get("data")
                    if isinstance(data, dict) and isinstance(data.get("reason"), str):
                        reason = data["reason"][:80]
                raise CodexUsageError(f"Codex не предоставил данные квоты ({reason}).")
            result = message.get("result")
            if not isinstance(result, dict):
                raise CodexUsageError("Codex вернул неожиданный формат данных квоты.")
            return result


def _as_percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 100.0:
        return None
    return number


def parse_usage_result(result: dict[str, Any]) -> CodexUsage:
    """Convert app-server rate-limit response to a safe, minimal snapshot."""
    allowed = result.get("ordinaryUsageAllowed")
    if not isinstance(allowed, bool):
        allowed = None

    buckets = result.get("rateLimitsByLimitId")
    entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(buckets, dict):
        entries.extend((str(key), value) for key, value in buckets.items() if isinstance(value, dict))
    if not entries:
        legacy = result.get("rateLimits")
        if isinstance(legacy, dict):
            entries.append((str(legacy.get("limitId") or "default"), legacy))

    windows: list[UsageWindow] = []
    for bucket, data in entries:
        name = data.get("limitName")
        if not isinstance(name, str) or not name.strip():
            name = bucket
        for key in ("primary", "secondary"):
            window = data.get(key)
            if not isinstance(window, dict):
                continue
            used = _as_percent(window.get("usedPercent"))
            if used is None:
                continue
            reset = window.get("resetsAt")
            if isinstance(reset, bool) or not isinstance(reset, (int, float)):
                reset = None
            else:
                reset = int(reset)
            windows.append(UsageWindow(bucket, f"{name} {key}", used, reset))

    if not windows:
        return CodexUsage(False, (), allowed, "В ответе нет достоверных окон квоты.")
    return CodexUsage(True, tuple(windows), allowed, "")


def read_codex_usage(binary: str = "codex", timeout: float = 15.0,
                     popen: Any = subprocess.Popen) -> CodexUsage:
    """Read ChatGPT-plan rate limits without starting a model inference request.

    API-key authentication is intentionally rejected to avoid unapproved usage billing.
    """
    resolved = shutil.which(binary) if os.path.sep not in binary else binary
    if not resolved or not os.path.isfile(resolved):
        raise CodexUsageError(f"Не найден Codex CLI: {binary}.")

    try:
        proc = popen(
            [resolved, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, bufsize=0,
        )
    except OSError as exc:
        raise CodexUsageError(f"Не удалось запустить Codex app-server ({exc.__class__.__name__}).") from None

    buffer = bytearray()
    try:
        _request(
            proc, buffer,
            {
                "method": "initialize", "id": 1,
                "params": {
                    "clientInfo": {"name": "ai-team-orchestrator", "version": "2.0"},
                    "capabilities": {
                        "experimentalApi": True,
                        "explicitGatewayOauth": True,
                    },
                },
            },
            1, timeout,
        )
        if proc.stdin is None:
            raise CodexUsageError("Канал Codex app-server недоступен.")
        proc.stdin.write(b'{"method":"initialized","params":{}}\n')
        proc.stdin.flush()
        account = _request(
            proc, buffer,
            {"method": "account/read", "id": 2, "params": {"refreshToken": False}},
            2, timeout,
        )
        account_data = account.get("account")
        auth_type = account_data.get("type") if isinstance(account_data, dict) else None
        if auth_type != "chatgpt":
            raise CodexUsageError(
                "Codex не подтверждён как ChatGPT-аутентификация; API-key/неизвестный режим заблокирован, чтобы исключить отдельную оплату API."
            )
        # Codex CLI 0.163.0 does not expose modelProvider/list. Read the
        # effective config and the selected provider through RPCs that this
        # app-server version advertises instead.
        config_result = _request(
            proc, buffer,
            {"method": "config/read", "id": 3, "params": {"includeLayers": False}},
            3, timeout,
        )
        config = config_result.get("config")
        if not isinstance(config, dict):
            raise CodexUsageError(
                "Codex не вернул эффективную конфигурацию; провайдер не подтверждён, вызов заблокирован."
            )

        configured_provider = config.get("model_provider")
        if configured_provider is not None and configured_provider != "openai":
            raise CodexUsageError(
                "В конфигурации выбран не встроенный провайдер openai; вызов заблокирован."
            )

        # config/read returns the effective merged config, including packaged
        # defaults. Codex's standard ChatGPT endpoint is therefore normally
        # non-empty and is not an override. Permit only that exact official
        # default; reject every non-empty OpenAI API endpoint override and any
        # non-default ChatGPT endpoint.
        for endpoint_key in ("openai_base_url", "chatgpt_base_url"):
            if endpoint_key not in config:
                raise CodexUsageError(
                    "Codex не раскрыл endpoint-настройки; безопасный провайдер не подтверждён. Вызов заблокирован."
                )

        openai_endpoint = config.get("openai_base_url")
        if openai_endpoint not in (None, ""):
            raise CodexUsageError(
                "Обнаружено переопределение openai_base_url; вызов Codex заблокирован."
            )

        chatgpt_endpoint = config.get("chatgpt_base_url")
        if chatgpt_endpoint != CHATGPT_DEFAULT_BASE_URL:
            raise CodexUsageError(
                "Обнаружен нестандартный chatgpt_base_url; вызов Codex заблокирован."
            )

        gateway_result = _request(
            proc, buffer,
            {"method": "account/gatewayOAuth/read", "id": 4, "params": {}},
            4, timeout,
        )
        selected_provider = gateway_result.get("providerId")
        if selected_provider != "openai":
            raise CodexUsageError(
                "Фактически выбранный провайдер Codex не подтверждён как встроенный openai; вызов заблокирован."
            )
        if gateway_result.get("required") is not False:
            raise CodexUsageError(
                "Codex не подтвердил отсутствие внешней gateway-аутентификации; вызов заблокирован."
            )
        if configured_provider not in (None, "openai"):
            raise CodexUsageError(
                "Конфигурация и выбранный провайдер Codex не совпадают; вызов заблокирован."
            )

        result = _request(
            proc, buffer, {"method": "account/rateLimits/read", "id": 5}, 5, timeout,
        )
        usage = parse_usage_result(result)
        return CodexUsage(usage.available, usage.windows, usage.ordinary_usage_allowed, usage.reason, auth_type)
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass


def quota_decision(usage: CodexUsage, minimum_remaining_percent: float = 20.0) -> tuple[bool, str]:
    """Fail closed unless quota data is known and every window has headroom."""
    if not 0 <= minimum_remaining_percent < 100:
        raise ValueError("minimum_remaining_percent должен быть от 0 до 100.")
    if not usage.available:
        return False, usage.reason or "Лимиты Codex неизвестны."
    if usage.auth_type != "chatgpt":
        return False, "Режим оплаты Codex не подтверждён как ChatGPT; для защиты от API-биллинга вызов заблокирован."
    if usage.ordinary_usage_allowed is False:
        return False, "Codex сообщил, что обычное использование сейчас запрещено."
    threshold = 100.0 - minimum_remaining_percent
    low = [window for window in usage.windows if window.used_percent >= threshold]
    if low:
        labels = ", ".join(f"{w.name}: использовано {w.used_percent:.0f}%" for w in low)
        resets = [w.resets_at for w in low if w.resets_at is not None]
        reset_text = f" Ближайший сброс: Unix {min(resets)}." if resets else " Время сброса неизвестно."
        return False, f"Недостаточный остаток квоты Codex ({labels}).{reset_text}"
    return True, "Квоты Codex доступны с заданным запасом."


def format_usage(usage: CodexUsage) -> str:
    if not usage.available:
        return f"Codex quota: UNKNOWN — {usage.reason}"
    lines = ["Codex quota:", "- auth: ChatGPT" if usage.auth_type == "chatgpt" else "- auth: UNKNOWN (model calls blocked)"]
    for item in usage.windows:
        remaining = max(0.0, 100.0 - item.used_percent)
        lines.append(f"- {item.name}: осталось {remaining:.0f}% (использовано {item.used_percent:.0f}%)")
    if usage.ordinary_usage_allowed is not None:
        lines.append(f"- ordinary usage allowed: {'yes' if usage.ordinary_usage_allowed else 'no'}")
    return "\n".join(lines)
