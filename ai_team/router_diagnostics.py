"""Provider-agnostic, secret-safe Router diagnostics and bounded local history.

This module is deliberately independent of Router and provider adapters. Adapters
supply typed metadata; the shared normalizer validates it and stores only a
small allow-listed record. It never serializes exception messages or payloads.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ai_team.secret_scan import contains_secret_like_text

SCHEMA_VERSION = 1
MAX_RECORDS = 300
MAX_FILE_BYTES = 1_000_000
MAX_RECORD_BYTES = 4_096
SAFE_CATEGORIES = frozenset({
    "invalid_api_key", "insufficient_permissions", "model_not_found",
    "model_unavailable", "billing_required", "rate_limit", "quota_exhausted",
    "provider_5xx", "network_error", "timeout", "tls_ssl_error",
    "malformed_json", "empty_response", "missing_choices", "encoding_error",
    "unsupported_format", "content_safety_block", "provider_configuration",
    "request_rejected", "unknown_error",
})

_DESCRIPTIONS = {
    "invalid_api_key": (
        "Провайдер отклонил API-ключ. Проверь переменную окружения и актуальность "
        "ключа; не отправляй значение ключа в чат или журналы."
    ),
    "insufficient_permissions": (
        "Ключ распознан, но не имеет нужных прав или доступа к API/модели. "
        "Проверь разрешения проекта и доступ к выбранной модели."
    ),
    "model_not_found": (
        "Провайдер не нашёл модель. Проверь точный model ID и наличие модели "
        "в каталоге этого провайдера."
    ),
    "model_unavailable": (
        "Модель сейчас недоступна. Проверь её состояние, региональные ограничения "
        "и доступность у провайдера."
    ),
    "billing_required": (
        "Провайдер сообщил о проблеме Billing/баланса (HTTP 402 или явный billing-код). "
        "Проверь состояние аккаунта; платный маршрут автоматически не включается."
    ),
    "rate_limit": (
        "Превышен rate limit (HTTP 429). Соблюдай retry_after и ограничения провайдера; "
        "Router Policy и лимиты бюджета не меняются."
    ),
    "quota_exhausted": (
        "Провайдер сообщил об исчерпанной квоте. Проверь квоту и период её сброса; "
        "не переключайся на платный маршрут автоматически."
    ),
    "provider_5xx": (
        "Провайдер вернул серверную ошибку HTTP 5xx. Проверь его статус; "
        "повтор запрещён, если результат исходного запроса неопределён."
    ),
    "network_error": (
        "Сетевая ошибка при обращении к провайдеру. Проверь соединение и DNS; "
        "повтор разрешён только при доказанном отсутствии отправки запроса."
    ),
    "timeout": (
        "Истёк тайм-аут ответа. Запрос мог быть обработан провайдером, поэтому "
        "при uncertain_result повтор запрещён."
    ),
    "tls_ssl_error": (
        "Ошибка TLS/SSL. Проверь сертификат, системное время и TLS-настройки; "
        "не отключай проверку сертификата."
    ),
    "malformed_json": (
        "Провайдер вернул некорректный JSON. Проверь совместимость API и формат ответа."
    ),
    "empty_response": (
        "Провайдер вернул пустой ответ. Проверь состояние модели и параметры запроса."
    ),
    "missing_choices": (
        "В ответе отсутствует массив choices или completion choice. Проверь endpoint "
        "и совместимость формата API."
    ),
    "encoding_error": (
        "Ответ провайдера содержит некорректную кодировку. Проверь кодировку ответа "
        "и совместимость протокола."
    ),
    "unsupported_format": (
        "Провайдер или адаптер не поддерживает запрошенный формат/возможность. "
        "Используй совместимую модель или protocol adapter."
    ),
    "content_safety_block": (
        "Провайдер заблокировал генерацию политикой безопасности/content filter. "
        "Проверь допустимость запроса; блокировка не обходится."
    ),
    "provider_configuration": (
        "Конфигурация провайдера неполная или недействительна. Проверь Provider Registry, "
        "protocol adapter и настройки модели."
    ),
    "request_rejected": (
        "Провайдер отклонил запрос. Проверь HTTP-код и provider_code; исходное тело "
        "ответа намеренно не сохраняется."
    ),
    "unknown_error": (
        "Причину не удалось однозначно классифицировать. Проверь тип ошибки и "
        "безопасные метаданные; запрос автоматически не повторяется."
    ),
}

_CATEGORY_ALIASES = {
    "invalid_key": "invalid_api_key",
    "invalid_api_key": "invalid_api_key",
    "authentication": "invalid_api_key",
    "auth": "invalid_api_key",
    "unauthorized": "invalid_api_key",
    "permission": "insufficient_permissions",
    "permission_denied": "insufficient_permissions",
    "paid_permission_denied": "insufficient_permissions",
    "forbidden": "insufficient_permissions",
    "billing": "billing_required",
    "billing_required": "billing_required",
    "billing_error": "billing_required",
    "quota_or_billing": "quota_exhausted",
    "quota": "quota_exhausted",
    "quota_exhausted": "quota_exhausted",
    "insufficient_quota": "quota_exhausted",
    "rate_limit": "rate_limit",
    "rate_limited": "rate_limit",
    "model_not_found": "model_not_found",
    "not_found": "model_not_found",
    "unknown_model": "model_not_found",
    "model_unavailable": "model_unavailable",
    "unavailable": "model_unavailable",
    "invalid_model": "model_not_found",
    "transient": "provider_5xx",
    "provider_5xx": "provider_5xx",
    "network": "network_error",
    "network_uncertain": "network_error",
    "network_error": "network_error",
    "timeout_uncertain": "timeout",
    "timeout": "timeout",
    "tls_error": "tls_ssl_error",
    "ssl_error": "tls_ssl_error",
    "tls_ssl_error": "tls_ssl_error",
    "invalid_json": "malformed_json",
    "malformed_json": "malformed_json",
    "invalid_response": "unsupported_format",
    "invalid_response_format": "unsupported_format",
    "incompatible_model": "unsupported_format",
    "unsupported_capability": "unsupported_format",
    "unsupported_format": "unsupported_format",
    "empty_response": "empty_response",
    "missing_choices": "missing_choices",
    "no_choices": "missing_choices",
    "encoding_error": "encoding_error",
    "content_safety": "content_safety_block",
    "content_filter": "content_safety_block",
    "safety": "content_safety_block",
    "content_safety_block": "content_safety_block",
    "provider_configuration": "provider_configuration",
    "provider_error": "request_rejected",
    "invalid_request": "request_rejected",
    "request_too_large": "request_rejected",
    "unknown_error": "unknown_error",
}

_SENSITIVE_KEYS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "x-api-key", "api-key", "x-goog-api-key", "token", "secret",
})


def _safe_text(value: Any, limit: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or any(ord(ch) < 32 for ch in text):
        return None
    if contains_secret_like_text(text):
        return None
    return text


def _safe_code(value: Any) -> str | int | float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    text = str(value).strip()
    if not text or len(text) > 80 or any(ord(ch) < 32 for ch in text):
        return None
    if contains_secret_like_text(text):
        return None
    if isinstance(value, str) and not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,80}", text):
        return None
    return value if isinstance(value, (int, float)) else text


def _safe_status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def _safe_retry_after(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return min(number, 86_400.0)


def _category(error: BaseException, status: int | None, finish_reason: str | None) -> str:
    raw = getattr(error, "category", None)
    if not isinstance(raw, str):
        raw = getattr(error, "error_category", None)
    key = re.sub(r"[^a-z0-9_]+", "_", raw.lower().strip())[:80] if isinstance(raw, str) else ""
    code = str(getattr(error, "provider_code", "") or "").lower()
    error_type = str(getattr(error, "error_type", "") or type(error).__name__).lower()
    finish = (finish_reason or "").lower()

    # Provider-specific facts beat broad categories.
    if status == 401 or any(word in code for word in ("invalid_api_key", "invalid_key", "unauthorized")):
        return "invalid_api_key"
    code_hint = " ".join(
        str(getattr(error, name, "") or "").lower()
        for name in ("provider_code", "error_type")
    )
    if any(token in code_hint for token in (
        "content_policy", "content_filter", "safety_block", "prohibited_content",
    )):
        return "content_safety_block"
    if any(token in code_hint for token in (
        "model_unavailable", "model_not_available", "temporarily_unavailable",
        "model_decommissioned", "model_disabled",
    )):
        return "model_unavailable"
    if status == 402 or any(word in code for word in (
        "billing_required", "billing_not_enabled", "payment_required",
        "no_payment_method", "billing_disabled",
    )):
        return "billing_required"
    if any(word in code for word in ("insufficient_quota", "quota_exceeded", "credits_exhausted")):
        return "quota_exhausted"
    if status == 403:
        if any(word in code for word in ("spend_limit", "credits")):
            return "quota_exhausted"
        if "billing" in code or "payment" in code:
            return "billing_required"
        return "insufficient_permissions"
    if status == 404:
        if any(word in code for word in (
            "endpoint_not_found", "invalid_endpoint", "unknown_endpoint",
        )):
            return "unsupported_format"
        return "model_not_found"
    if status == 429:
        if key in {"billing", "billing_error", "billing_required", "payment_required"}:
            return "billing_required"
        if (
            key in {"quota", "quota_exhausted", "quota_or_billing"}
            or any(token in code for token in ("quota", "credits", "spend_limit"))
        ):
            return "quota_exhausted"
        return "rate_limit"
    if status is not None and status >= 500:
        return "provider_5xx"

    if "safety" in finish or "content_filter" in finish or "blocked" in finish:
        return "content_safety_block"
    if "ssl" in error_type or "tls" in error_type:
        return "tls_ssl_error"
    if "timeout" in error_type or "timedout" in error_type:
        return "timeout"
    if "unicode" in error_type or "decode" in error_type:
        return "encoding_error"
    if "json" in error_type and ("decode" in error_type or "error" in error_type):
        return "malformed_json"

    normalized = _CATEGORY_ALIASES.get(key)
    if normalized:
        return normalized
    return "unknown_error"


def normalize_error(
    error: BaseException,
    *,
    provider: str | None = None,
    model: str | None = None,
    role: str | None = None,
    task_id: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    """Return a fixed-shape error record with absent fields represented by None."""
    status = _safe_status(getattr(error, "status", None))
    finish_reason = _safe_text(getattr(error, "finish_reason", None), 80)
    category = _category(error, status, finish_reason)
    uncertain = getattr(error, "uncertain_result", None) is True
    not_sent = getattr(error, "not_sent", None) is True
    # network_error_classification returns exactly "network" only for
    # provable pre-connect DNS/refusal failures; these are safe to fall back.
    raw_category = getattr(error, "category", None)
    proven_pre_send = not_sent or raw_category == "network"
    if category == "content_safety_block":
        # An explicit refusal/block is a known provider result, though the
        # existing Router safety barrier still forbids retry/fallback.
        certainty = "certain"
    elif uncertain:
        certainty = "uncertain"
    elif status is not None or proven_pre_send:
        certainty = "certain"
    else:
        certainty = "unknown"
    retry_allowed = certainty == "certain" and (
        (status == 429 and category == "rate_limit")
        or (proven_pre_send and getattr(error, "transient", False) is True)
    )

    generation_id = _safe_text(getattr(error, "generation_id", None), 100)
    request_id = _safe_text(getattr(error, "request_id", None), 100)
    record = {
        "schema_version": SCHEMA_VERSION,
        "occurred_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "provider": _safe_text(provider or getattr(error, "provider", None), 60),
        "model": _safe_text(model or getattr(error, "model", None), 180),
        "role": _safe_text(role, 30),
        "task_id": _safe_text(task_id, 80),
        "request_id": request_id,
        "generation_id": generation_id,
        "phase": _safe_text(phase or getattr(error, "phase", None), 60),
        "http_status": status,
        "provider_code": _safe_code(getattr(error, "provider_code", None)),
        "error_type": (
            _safe_code(getattr(error, "error_type", None))
            if isinstance(getattr(error, "error_type", None), str) else None
        ),
        "error_category": category,
        "description": _DESCRIPTIONS[category],
        "retry_after": _safe_retry_after(getattr(error, "retry_after", None)),
        "finish_reason": finish_reason,
        "certainty": certainty,
        "retry_allowed": retry_allowed,
    }
    return sanitize_record(record)


def sanitize_record(value: Any) -> dict[str, Any]:
    """Strict allow-list sanitizer for records loaded from disk or task state."""
    if not isinstance(value, Mapping):
        raise ValueError("diagnostic record must be an object")
    category = value.get("error_category")
    if not isinstance(category, str) or category not in SAFE_CATEGORIES:
        category = "unknown_error"
    status = _safe_status(value.get("http_status"))
    certainty = value.get("certainty")
    if certainty not in {"certain", "uncertain", "unknown"}:
        certainty = "unknown"
    retry_allowed = value.get("retry_allowed")
    if type(retry_allowed) is not bool or certainty == "uncertain":
        retry_allowed = False
    # Retry metadata may only authorize an explicit, certain 429 or proven pre-send.
    if retry_allowed and not (
        certainty == "certain"
        and (
            (status == 429 and category == "rate_limit")
            or (status is None and category == "network_error")
        )
    ):
        retry_allowed = False
    return {
        "schema_version": SCHEMA_VERSION,
        "occurred_at": _safe_text(value.get("occurred_at"), 40),
        "provider": _safe_text(value.get("provider"), 60),
        "model": _safe_text(value.get("model"), 180),
        "role": _safe_text(value.get("role"), 30),
        "task_id": _safe_text(value.get("task_id"), 80),
        "request_id": _safe_text(value.get("request_id"), 100),
        "generation_id": _safe_text(value.get("generation_id"), 100),
        "phase": _safe_text(value.get("phase"), 60),
        "http_status": status,
        "provider_code": _safe_code(value.get("provider_code")),
        "error_type": (
            _safe_code(value.get("error_type"))
            if isinstance(value.get("error_type"), str) else None
        ),
        "error_category": category,
        "description": _DESCRIPTIONS[category],
        "retry_after": _safe_retry_after(value.get("retry_after")),
        "finish_reason": _safe_code(value.get("finish_reason")) if isinstance(value.get("finish_reason"), str) else None,
        "certainty": certainty,
        "retry_allowed": retry_allowed,
    }


def diagnostics_path() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    return base / "ai-team" / "router-errors.json"


def _read_file(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink() or not path.exists():
        return []
    if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise OSError("router diagnostics history is unavailable or too large")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("router diagnostics history has an invalid schema")
    records = []
    for item in payload[-MAX_RECORDS:]:
        try:
            records.append(sanitize_record(item))
        except (TypeError, ValueError):
            continue
    return records


def read_errors(
    *, limit: int = 30, provider: str | None = None, model: str | None = None,
    role: str | None = None, task_id: str | None = None, strict: bool = False,
) -> list[dict[str, Any]]:
    path = diagnostics_path()
    try:
        if strict and path.is_symlink():
            raise OSError("unsafe router history")
        records = _read_file(path)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        if strict:
            raise
        return []
    raw_filters = {
        "provider": (provider, 60),
        "model": (model, 180),
        "role": (role, 30),
        "task_id": (task_id, 80),
    }
    filters = {}
    for field, (raw_value, max_length) in raw_filters.items():
        if raw_value is None:
            filters[field] = None
            continue
        safe_value = _safe_text(raw_value, max_length)
        if safe_value is None:
            return []
        filters[field] = safe_value
    for field, expected in filters.items():
        if expected is not None:
            records = [item for item in records if item.get(field) == expected]
    try:
        count = max(1, min(int(limit), MAX_RECORDS))
    except (TypeError, ValueError, OverflowError):
        count = 30
    return list(reversed(records[-count:]))


def record_error(record: Mapping[str, Any]) -> bool:
    """Append an already-normalized record; failures never alter Router behavior."""
    try:
        safe = sanitize_record(record)
        encoded_record = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        if len(encoded_record.encode("utf-8")) > MAX_RECORD_BYTES:
            return False
        path = diagnostics_path()
        # Reject symlinked state ancestors before mkdir/chmod can follow them.
        ancestors = (path.parent.parent.parent, path.parent.parent, path.parent)
        if any(item.exists() and item.is_symlink() for item in ancestors):
            return False
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(item.is_symlink() for item in ancestors) or path.is_symlink():
            return False
        os.chmod(path.parent, 0o700)
        lock_path = path.with_suffix(".lock")
        fd = os.open(
            lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600,
        )
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            existing = _read_file(path)
            existing.append(safe)
            existing = existing[-MAX_RECORDS:]
            # Never write a history that the next reader must reject.
            while len(json.dumps(existing, ensure_ascii=False, separators=(",", ":")).encode()) + 1 > MAX_FILE_BYTES:
                existing.pop(0)
            descriptor, temporary = tempfile.mkstemp(
                prefix=".router-errors.", dir=str(path.parent),
            )
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(existing, stream, ensure_ascii=False, separators=(",", ":"))
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                os.chmod(path, 0o600)
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
            return True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def record_router_error(
    error: BaseException,
    *,
    provider: str | None = None,
    model: str | None = None,
    role: str | None = None,
    task_id: str | None = None,
    phase: str | None = None,
) -> dict[str, Any]:
    record = normalize_error(
        error, provider=provider, model=model, role=role, task_id=task_id, phase=phase,
    )
    if not record_error(record):
        # The journal itself cannot report a failed write. Keep stderr secret-free.
        try:
            print("Router: не удалось записать ошибку в router-errors.json.", file=sys.stderr)
        except (OSError, ValueError):
            pass
    return record


def local_tpm_label(record: Mapping[str, Any]) -> str:
    if record.get("http_status") is not None:
        return ""
    return {
        "LocalTPMTooLarge": "Локальный TPM: запрос больше минутного лимита",
        "LocalTPMBusy": "Локальный TPM: минутное окно занято",
    }.get(record.get("error_type"), "")


def format_error(record: Mapping[str, Any]) -> str:
    item = sanitize_record(record)
    label = local_tpm_label(item)
    if label:
        return (f"{item['occurred_at']} {item['provider']}/{item['model']} "
                f"[{item['error_category']}] {label}. Запрос не отправлен. "
                f"task={item['task_id']} phase={item['phase']}")
    status = f"HTTP {item['http_status']}" if item["http_status"] is not None else "HTTP —"
    provider = item["provider"] or "unknown-provider"
    model = item["model"] or "unknown-model"
    scope = f"role={item['role'] or 'null'} task={item['task_id'] or 'null'}"
    request = f"request_id={item['request_id'] or 'null'} generation_id={item['generation_id'] or 'null'}"
    code = f"provider_code={item['provider_code']}" if item["provider_code"] is not None else "provider_code=null"
    retry = (
        f"retry_after={item['retry_after']:g}s" if item["retry_after"] is not None
        else "retry_after=null"
    )
    finish = f"finish_reason={item['finish_reason']}" if item["finish_reason"] else "finish_reason=null"
    return (
        f"{item['occurred_at'] or '?'} {provider}/{model} [{item['error_category']}] "
        f"{status}; {scope}; phase={item['phase'] or 'null'}; {code}; "
        f"error_type={item['error_type'] or 'null'}; {request}; {retry}; {finish}; "
        f"certainty={item['certainty']}; retry_allowed={str(item['retry_allowed']).lower()}\n"
        f"  {item['description']}"
    )


def provider_status_snapshot() -> list[dict[str, Any]]:
    """Read configuration and recent failures only; never claims live availability."""
    latest: dict[str, dict[str, Any]] = {}
    for item in read_errors(limit=MAX_RECORDS):
        provider = item.get("provider")
        if provider and provider not in latest:
            latest[provider] = item
    providers: dict[str, dict[str, Any]] = {}
    try:
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
        for item in registry.providers():
            connection_state = item.get("connection_state")
            if item.get("enabled") is not True:
                state = "disabled"
            elif item.get("adapter_available") is not True:
                state = "adapter_missing"
            elif connection_state == "available":
                state = "endpoint_probe_ok"
            elif connection_state == "unavailable":
                state = "endpoint_probe_failed"
            else:
                state = "not_probed"
            providers[item["id"]] = {
                "provider": item["id"],
                "state": state,
                "last_checked_at": item.get("last_checked_at"),
                "last_error": None,
            }
    except Exception:
        pass
    # Legacy providers are tracked even though they do not live in the dynamic registry.
    try:
        from llm_router import PROVIDERS
        for provider in PROVIDERS:
            providers.setdefault(provider, {
                "provider": provider, "state": "not_probed", "last_error": None,
            })
    except Exception:
        pass
    for provider, item in latest.items():
        state = providers.setdefault(provider, {
            "provider": provider, "state": "not_probed", "last_error": None,
        })
        state["last_error"] = item["error_category"]
        state["last_error_at"] = item["occurred_at"]
        state["last_error_model"] = item["model"]
        if state["state"] != "disabled":
            state["state"] = "failed_recently"
    return [providers[key] for key in sorted(providers)]
