"""Extensible provider adapters and model catalogue for the existing AI Team Router.

No provider credentials are persisted. The catalogue stores only connection
metadata and explicitly supplied model capabilities/pricing. Built-in
OpenAI-compatible transport is stdlib-only; provider-specific protocols can
be installed as Python entry points or registered by an embedding application.
"""
from __future__ import annotations

import errno
import http.client
import importlib.metadata
import json
import math
import os
import re
import socket
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ai_team.secret_scan import contains_secret_in_payload, contains_secret_like_text

SCHEMA_VERSION = 1
MAX_CATALOG_BYTES = 512 * 1024
MAX_PROVIDERS = 100
MAX_MODELS_PER_PROVIDER = 500
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
MODEL_ID_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9._:/-]{0,179}|@(?:cf|hf)/[A-Za-z0-9][A-Za-z0-9._:/-]{0,175})$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,79}$")
BILLING_TYPES = frozenset({"free", "paid", "unknown"})
# Provider IDs owned by the legacy Router adapters; the catalogue must never
# shadow them or its routing/policy checks would be bypassed.
LEGACY_PROVIDER_IDS = frozenset({"gemini", "openrouter"})
CAPABILITIES = frozenset({
    "chat", "streaming", "structured_output", "tools", "vision",
    "json_mode", "reasoning", "fast",
})


class ProviderPlatformError(RuntimeError):
    """Safe provider platform failure with optional positive pre-dispatch proof."""

    def __init__(self, message: str, *, not_sent: bool = False) -> None:
        super().__init__(message)
        self.not_sent = not_sent is True


def _safe_diag_text(value: Any, limit: int = 80) -> str | None:
    """Bounded single-line diagnostic field; secret-shaped text is dropped."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    if not text or any(ord(char) < 32 for char in text):
        return None
    if contains_secret_like_text(text):
        return None
    return text[:limit]


def _safe_rate_limits(value: Any) -> dict[str, str]:
    """Keep only bounded, non-sensitive rate-limit header pairs."""
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key, item in list(value.items())[:8]:
        if not isinstance(key, str):
            continue
        name = key.strip().lower()
        if (
            not name
            or len(name) > 60
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,59}", name)
            or name in {"authorization", "proxy-authorization", "cookie", "set-cookie",
                        "x-goog-api-key", "x-api-key", "api-key"}
        ):
            continue
        text = _safe_diag_text(item, 40)
        if text is not None:
            cleaned[name] = text
    return cleaned


_RATE_LIMIT_HEADERS = (
    "ratelimit-limit",
    "ratelimit-remaining",
    "ratelimit-reset",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-limit-tokens",
    "x-ratelimit-remaining-tokens",
)


def _header_value(headers: Any, names: Iterable[str]) -> str | None:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    for name in names:
        for candidate in (name, name.lower(), name.upper()):
            try:
                value = getter(candidate)
            except Exception:
                value = None
            if isinstance(value, str) and value.strip():
                return value
    # email.message.Message / dict-like headers with unknown casing.
    try:
        items = headers.items()  # type: ignore[union-attr]
    except Exception:
        return None
    wanted = {name.lower() for name in names}
    for key, value in items:
        if isinstance(key, str) and key.lower() in wanted and isinstance(value, str) and value.strip():
            return value
    return None


def extract_http_diagnostics(headers: Any, body: bytes | str = b"") -> dict[str, Any]:
    """Extract bounded upstream diagnostics from an HTTP error, never secrets.

    Only an explicit allow-list of fields is read: provider name/code, error
    type and generation/request identifiers from the (bounded, already-read)
    error body, plus generation/request and rate-limit headers. Provider
    message text and response bodies are never copied into the result.
    """
    rate_limits: dict[str, str] = {}
    for header in _RATE_LIMIT_HEADERS:
        text = _safe_diag_text(_header_value(headers, (header,)), 40)
        if text is not None:
            rate_limits[header] = text
    diagnostics: dict[str, Any] = {
        "provider_name": _safe_diag_text(
            _header_value(headers, ("X-Provider-Name", "Provider-Name")), 80
        ),
        "provider_code": None,
        "error_type": None,
        "generation_id": _safe_diag_text(
            _header_value(
                headers,
                ("X-Generation-Id", "Generation-Id", "X-Request-Id", "Request-Id"),
            ),
            80,
        ),
        "rate_limits": rate_limits,
    }
    if isinstance(body, bytes):
        text = body[:16_384].decode("utf-8", errors="replace")
    else:
        text = str(body)[:16_384]
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    field_keys = {
        "provider_name": ({"provider_name", "providername"}, diagnostics["provider_name"], 80),
        "provider_code": ({"provider_code", "providercode"}, None, 40),
        "error_type": ({"error_type", "errortype"}, None, 80),
        "generation_id": (
            {"generation_id", "generationid", "x-generation-id", "request_id", "requestid"},
            diagnostics["generation_id"], 80,
        ),
    }
    found: dict[str, Any] = {}

    def collect(value: Any, depth: int = 0) -> None:
        if depth > 4 or len(found) >= len(field_keys):
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    continue
                lowered = key.strip().lower()
                for field_name, (aliases, _current, limit) in field_keys.items():
                    if lowered in aliases and field_name not in found:
                        cleaned = _safe_diag_text(item, limit)
                        if cleaned is not None:
                            found[field_name] = cleaned
                if isinstance(item, (dict, list)):
                    collect(item, depth + 1)
        elif isinstance(value, list):
            for item in value[:10]:
                collect(item, depth + 1)

    if parsed is not None:
        collect(parsed)
    for field_name, value in found.items():
        diagnostics[field_name] = value
    return diagnostics


class AdapterError(ProviderPlatformError):
    """Normalized provider failure; raw response bodies and credentials are never exposed."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "provider_error",
        status: int | None = None,
        transient: bool = False,
        retry_after: float | None = None,
        uncertain_result: bool = False,
        not_sent: bool = False,
        provider_name: str | None = None,
        provider_code: str | int | None = None,
        error_type: str | None = None,
        generation_id: str | None = None,
        rate_limits: dict[str, Any] | None = None,
        finish_reason: str | None = None,
    ) -> None:
        # A custom adapter must never leak a credential-shaped message: replace
        # it wholesale instead of trying to redact parts of it.
        if contains_secret_like_text(message):
            message = "Provider operation failed with a redacted diagnostic."
        super().__init__(message)
        self.category = category
        self.status = status
        self.transient = transient
        self.retry_after = retry_after
        self.uncertain_result = uncertain_result is True
        # Positive proof is set only by the built-in transport when it can
        # identify a pre-connect DNS/refused failure. Generic adapter errors
        # default to False and never imply that a request was not sent.
        self.not_sent = not_sent is True and status is None and self.uncertain_result is not True
        # Bounded upstream diagnostics (no message text, no credentials).
        self.provider_name = _safe_diag_text(provider_name, 80)
        self.provider_code = _safe_diag_text(provider_code, 40)
        self.error_type = _safe_diag_text(error_type, 80)
        self.generation_id = _safe_diag_text(generation_id, 80)
        self.rate_limits = _safe_rate_limits(rate_limits)
        self.finish_reason = _safe_diag_text(finish_reason, 80)

    @property
    def request_id(self) -> str | None:
        """Alias: some providers call the generation identifier a request id."""
        return self.generation_id


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model_id: str
    display_name: str
    protocol: str
    capabilities: frozenset[str] = frozenset({"chat"})
    context_window: int | None = None
    max_output_tokens: int | None = None
    requests_per_minute: int | None = None
    tokens_per_minute: int | None = None
    available: bool = True
    connection_state: str = "configured"
    pricing_source: str | None = None
    input_price_per_million: float | None = None
    output_price_per_million: float | None = None
    streaming: bool = False
    structured_output: bool = False

    def cost_usd(self, input_tokens: int | None, output_tokens: int | None) -> float | None:
        if self.input_price_per_million is None or self.output_price_per_million is None:
            return None
        if input_tokens is None or output_tokens is None:
            return None
        if min(input_tokens, output_tokens) < 0:
            return None
        return (
            input_tokens * self.input_price_per_million
            + output_tokens * self.output_price_per_million
        ) / 1_000_000


@dataclass(frozen=True)
class ProviderRequest:
    model: str
    prompt: str
    system: str = ""
    max_output_tokens: int = 1200
    timeout_seconds: int = 60
    required_capabilities: frozenset[str] = frozenset({"chat"})
    metadata: Mapping[str, str] = field(default_factory=dict)
    # Unified message contract (system/developer/user/assistant/tool). When
    # non-empty it replaces prompt/system; text mode leaves it empty.
    messages: tuple[Mapping[str, Any], ...] = ()
    # JSON-Schema tool definitions the model may request. The Router only
    # requests calls; execution happens in the Agent Tool Runtime.
    tools: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    finish_reason: str | None = None
    request_id: str | None = None
    # Normalized tool calls: {id, name, arguments(dict), raw_arguments(str)}.
    tool_calls: tuple[Mapping[str, Any], ...] = ()
    # Original provider message fragment, preserved for debugging (capped).
    raw: Mapping[str, Any] | None = None


class SecretResolver(ABC):
    """Credential resolver contract; implementations must never log returned values."""

    @abstractmethod
    def resolve(self, secret_name: str) -> str | None:
        raise NotImplementedError


class EnvironmentSecretResolver(SecretResolver):
    """Resolve provider keys from explicitly named environment variables."""

    def resolve(self, secret_name: str) -> str | None:
        # Единый discovery секретов: сначала локальный .env loader
        # (ai_team.config_health), затем реальное окружение.
        try:
            from ai_team.config_health import load_local_env
            load_local_env()
        except Exception:  # noqa: BLE001
            pass
        value = os.environ.get(secret_name)
        return value.strip() if isinstance(value, str) and value.strip() else None


class MappingSecretResolver(SecretResolver):
    """In-memory resolver for tests or embedding an existing SecretStore."""

    def __init__(self, values: Mapping[str, str]):
        self._values = dict(values)

    def resolve(self, secret_name: str) -> str | None:
        value = self._values.get(secret_name)
        return value.strip() if isinstance(value, str) and value.strip() else None


class CallableSecretResolver(SecretResolver):
    """Bridge an existing SecretStore using a read-only name-to-value callback.

    Example: CallableSecretResolver(secret_store.get_secret). The callback is
    never logged, and exceptions are converted to a missing-secret result.
    """

    def __init__(self, resolver: Callable[[str], str | None]):
        if not callable(resolver):
            raise TypeError("resolver must be callable")
        self._resolver = resolver

    def resolve(self, secret_name: str) -> str | None:
        try:
            value = self._resolver(secret_name)
        except Exception:
            return None
        return value.strip() if isinstance(value, str) and value.strip() else None


class ProviderAdapter(ABC):
    """SDK contract for a provider protocol implementation.

    Implementations receive the validated non-secret provider definition, a
    resolved secret and a normalized request. Add an adapter without editing
    ModelRouter or the orchestrator, then register it under its protocol.
    """

    protocol: str
    supported_request_capabilities: frozenset[str] = frozenset({"chat"})

    @abstractmethod
    def complete(
        self, provider: Mapping[str, Any], api_key: str, request: ProviderRequest,
        opener: Callable, model: ModelSpec,
    ) -> ProviderResponse:
        raise NotImplementedError

    @abstractmethod
    def list_models(
        self, provider: Mapping[str, Any], api_key: str, opener: Callable, timeout: int,
    ) -> list[str]:
        raise NotImplementedError

    def health_check(
        self, provider: Mapping[str, Any], api_key: str, opener: Callable, timeout: int,
    ) -> bool:
        self.list_models(provider, api_key, opener, timeout)
        return True

    def cancel(self, provider: Mapping[str, Any], request_id: str) -> bool:
        """Return True only when the remote API confirms cancellation."""
        return False


def _retry_after(headers: Any) -> float | None:
    value = headers.get("Retry-After") if headers else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return max(0.0, min(float(value.strip()), 86_400.0))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, min((date - datetime.now(timezone.utc)).total_seconds(), 86_400.0))
        except (TypeError, ValueError, OverflowError):
            return None


def _classify_http(status: int, body: bytes | str) -> tuple[str, str, bool]:
    # Test doubles and some custom openers hand us a str body; normalize
    # instead of crashing before the real HTTP status can be classified.
    if isinstance(body, str):
        body = body.encode("utf-8", errors="replace")
    try:
        payload = json.loads(body[:16_384].decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        payload = {}
    hints: list[str] = []

    def collect(value: Any, depth: int = 0) -> None:
        if depth > 4 or len(hints) >= 20:
            return
        if isinstance(value, dict):
            for key, nested in value.items():
                if key in {"message", "code", "type", "status"} and isinstance(nested, str):
                    hints.append(nested[:200].lower())
                elif isinstance(nested, (dict, list)):
                    collect(nested, depth + 1)
        elif isinstance(value, list):
            for nested in value[:10]:
                collect(nested, depth + 1)

    collect(payload)
    hint = " ".join(hints)
    if status == 401:
        return "auth", "API key was rejected by the provider", False
    if status == 403:
        if any(term in hint for term in ("quota", "billing", "spend_limit", "credits")):
            return "billing", "Provider denied access because of quota or billing", False
        return "permission", "Provider denied access to this API or model", False
    if status == 402 or (status == 429 and any(term in hint for term in ("insufficient_quota", "billing", "credits"))):
        return "billing", "Provider requires an available balance or quota", False
    if status == 429:
        return "rate_limit", "Provider rate limit reached", True
    if status == 404:
        return "not_found", "Provider endpoint or model was not found", False
    if status in {408, 409, 425, 500, 502, 503, 504}:
        return "transient", "Provider temporarily unavailable", True
    if status == 413:
        return "request_too_large", "Provider rejected the request size", False
    return "provider_error", "Provider rejected the request", False


def network_error_classification(exc: BaseException, *, sent: bool = True) -> tuple[str, bool]:
    """Classify a transport failure as certain (pre-send) or uncertain.

    Only failures that provably happened before any request bytes could
    reach the provider are certain and may fall back to another approved
    route: DNS resolution failures (``socket.gaierror``) and connection
    refusals (no connection was ever established). Everything else raised
    after a POST was handed to the opener -- timeouts, connection resets,
    broken pipes, TLS failures, disconnected/truncated responses and any
    other ``URLError``/``OSError`` -- may already have reached the
    provider, so the outcome is uncertain and the operation must not be
    repeated or fallen back. With ``sent=False`` (discovery GETs) no
    completion operation exists, so failures stay certain.
    """
    reason: Any = getattr(exc, "reason", exc)
    if isinstance(reason, BaseException):
        # Typed causes win over message text: a reset/TLS failure is
        # uncertain even if its message also mentions DNS.
        # Provably pre-connection failures: the request never reached a peer.
        if isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
            return "network", False
        if getattr(reason, "errno", None) == errno.ECONNREFUSED:
            return "network", False
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return ("timeout_uncertain", True) if sent else ("network", False)
        if isinstance(reason, (
            ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
            ssl.SSLError, http.client.HTTPException,
        )):
            return ("network_uncertain", True) if sent else ("network", False)
        if isinstance(reason, OSError) and getattr(reason, "errno", None) in {
            errno.ECONNRESET, errno.EPIPE, errno.ECONNABORTED, errno.ETIMEDOUT,
        }:
            return ("network_uncertain", True) if sent else ("network", False)
        return ("network_uncertain", True) if sent else ("network", False)
    if isinstance(reason, str):
        text = reason.lower()
        # Uncertain markers win if a message mentions both DNS and a break.
        if "timed out" in text or "timeout" in text:
            return ("timeout_uncertain", True) if sent else ("network", False)
        if any(marker in text for marker in (
            "connection reset", "reset by peer", "broken pipe", "eof",
            "ssl", "tls", "handshake", "disconnect", "remote end closed",
            "connection aborted",
        )):
            return ("network_uncertain", True) if sent else ("network", False)
        if any(marker in text for marker in (
            "name or service not known",
            "temporary failure in name resolution",
            "nodename nor servname",
            "name resolution",
            "dns",
        )):
            return "network", False
        if "connection refused" in text:
            return "network", False
        return ("network_uncertain", True) if sent else ("network", False)
    return ("network_uncertain", True) if sent else ("network", False)


def _safe_base_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise ProviderPlatformError("base_url must be a URL shorter than 500 characters.")
    parsed = urllib.parse.urlsplit(value.strip())
    if contains_secret_like_text(value) or parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ProviderPlatformError("base_url must be an absolute HTTP(S) URL.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ProviderPlatformError("base_url must not contain credentials, query parameters or fragments.")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ProviderPlatformError("HTTP is allowed only for localhost providers; use HTTPS otherwise.")
    return value.rstrip("/")


def _validate_provider_id(value: str) -> str:
    if not isinstance(value, str) or not PROVIDER_ID_RE.fullmatch(value):
        raise ProviderPlatformError("provider_id must be a lowercase slug (2–40 characters).")
    return value


def _validate_capabilities(value: Iterable[str]) -> list[str]:
    try:
        values = list(value)
    except TypeError:
        raise ProviderPlatformError("Model capabilities must be a list.") from None
    if any(not isinstance(item, str) or item not in CAPABILITIES for item in values):
        raise ProviderPlatformError("Unknown model capability.")
    return sorted(set(values))


class OpenAICompatibleAdapter(ProviderAdapter):
    """Adapter for APIs implementing /chat/completions and /models."""

    protocol = "openai-compatible"
    supports_cancellation = False
    supports_dispatch_guard = True
    supported_request_capabilities = frozenset(
        {"chat", "structured_output", "json_mode", "tools", "vision"}
    )

    @staticmethod
    def _request(
        opener: Callable, url: str, method: str, headers: dict[str, str],
        body: dict[str, Any] | None, timeout: int, *, sent: bool,
    ) -> dict[str, Any]:
        if body is not None and contains_secret_in_payload(body):
            raise AdapterError(
                "Request payload looks like it contains a secret.",
                category="secret_guard", not_sent=True,
            )
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with opener(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                # The request was transmitted; its outcome is unknown.
                raise AdapterError(
                    "Provider response exceeded 8 MiB.", category="response_too_large",
                    uncertain_result=sent,
                )
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise AdapterError(
                    "Provider returned an invalid JSON object.", category="invalid_response",
                    uncertain_result=sent,
                )
            return parsed
        except urllib.error.HTTPError as exc:
            raw_error = b""
            status = exc.code
            headers_obj = getattr(exc, "headers", None)
            try:
                raw_error = exc.read(16_384)
            except Exception:
                raw_error = b""
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            category, message, transient = _classify_http(status, raw_error)
            diagnostics = extract_http_diagnostics(headers_obj, raw_error)
            # A transmitted request that failed with a transient status may
            # still have been processed (and billed) remotely: mark it
            # uncertain so callers never blindly retry/fall back. Definite
            # HTTP 429 is the sole transient HTTP response that may fall
            # back; every other transient status (408/409/425 and 5xx) is
            # terminal. GET discovery (sent=False) and auth/billing
            # denials stay certain.
            uncertain = sent and status != 429 and (transient or status >= 500)
            raise AdapterError(
                message, category=category, status=status, transient=transient,
                retry_after=_retry_after(headers_obj), uncertain_result=uncertain,
                provider_name=diagnostics["provider_name"],
                provider_code=diagnostics["provider_code"],
                error_type=diagnostics["error_type"],
                generation_id=diagnostics["generation_id"],
                rate_limits=diagnostics["rate_limits"],
            ) from None
        except (
            TimeoutError, urllib.error.URLError, OSError, http.client.HTTPException,
        ) as exc:
            # Only DNS/refused (provably before connect) stay certain for a
            # transmitted POST; resets, TLS failures, disconnects, timeouts
            # and every other transport error are uncertain because the
            # request may already have reached the provider.
            category, uncertain = network_error_classification(exc, sent=sent)
            # Only the built-in single-request transport can positively prove
            # DNS/refused happened before connect. A generic custom-adapter
            # AdapterError(category="network") does not carry this proof.
            not_sent = sent is True and category == "network" and uncertain is False
            transport_cause = getattr(exc, "reason", None) or exc
            raise AdapterError(
                "Provider request timed out; remote completion may be unknown."
                if category == "timeout_uncertain" else "Provider network request failed.",
                category=category, transient=True, uncertain_result=uncertain,
                not_sent=not_sent,
                error_type=type(transport_cause).__name__,
            ) from None
        except UnicodeDecodeError:
            raise AdapterError(
                "Provider returned invalid text encoding.", category="encoding_error",
                uncertain_result=sent, error_type="UnicodeDecodeError",
            ) from None
        except json.JSONDecodeError:
            raise AdapterError(
                "Provider returned malformed JSON.", category="malformed_json",
                uncertain_result=sent, error_type="JSONDecodeError",
            ) from None

    def _headers(self, api_key: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def list_models(
        self, provider: Mapping[str, Any], api_key: str, opener: Callable, timeout: int,
    ) -> list[str]:
        payload = self._request(
            opener, f"{provider['base_url']}/models", "GET",
            self._headers(api_key), None, timeout, sent=False,
        )
        data = payload.get("data")
        if not isinstance(data, list):
            raise AdapterError("Model discovery response did not contain a data list.", category="invalid_response")
        result = []
        for item in data[:1000]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                value = item["id"].strip()
                if value and MODEL_ID_RE.fullmatch(value):
                    result.append(value)
        return sorted(set(result))

    def complete(
        self, provider: Mapping[str, Any], api_key: str, request: ProviderRequest,
        opener: Callable, model: ModelSpec, *, dispatch_guard: Callable[[], bool] | None = None,
    ) -> ProviderResponse:
        if "chat" not in model.capabilities:
            raise AdapterError(
                "Selected model is not declared as chat-capable.",
                category="incompatible_model", not_sent=True,
            )
        if dispatch_guard is not None:
            # Final owner/provider/role revalidation immediately before the
            # network send; a denial stops the request before any HTTP call.
            try:
                allowed = dispatch_guard()
            except Exception:
                raise AdapterError(
                    "Paid dispatch guard failed; request blocked.",
                    category="dispatch_denied", not_sent=True,
                ) from None
            if allowed is False:
                raise AdapterError(
                    "Dispatch guard denied the request.",
                    category="dispatch_denied", not_sent=True,
                )
        messages: list[dict[str, Any]] = []
        has_images = False
        if request.messages:
            # Unified contract: caller supplies the full role sequence. When a
            # caller also passes `system` separately (the stage tool loop does)
            # and the sequence has no leading system message, prepend it —
            # otherwise the role instructions were silently dropped.
            first = request.messages[0] if request.messages else None
            if (
                request.system
                and not (isinstance(first, Mapping) and first.get("role") == "system")
            ):
                messages.append({"role": "system", "content": request.system})
            for item in request.messages:
                if not isinstance(item, dict) or not isinstance(item.get("role"), str):
                    raise AdapterError("Invalid message in unified message contract.",
                                       category="invalid_request")
                normalized = dict(item)
                content = normalized.get("content")
                if isinstance(content, list):
                    parts, part_has_image = self._validate_content_parts(content)
                    normalized["content"] = parts
                    has_images = has_images or part_has_image
                messages.append(normalized)
        else:
            if request.system:
                messages.append({"role": "system", "content": request.system})
            messages.append({"role": "user", "content": request.prompt})
        if has_images:
            # The catalogue flag alone is never enough: the concrete model
            # must declare vision and the request must require it.
            if "vision" not in set(request.required_capabilities):
                raise AdapterError(
                    "Image content requires the 'vision' request capability.",
                    category="invalid_request")
            if "vision" not in set(model.capabilities):
                raise AdapterError(
                    f"Model '{provider.get('id', request.model)}/{request.model}' "
                    "is not declared vision-capable.",
                    category="incompatible_model")
        payload: dict[str, Any] = {
            "model": request.model, "messages": messages,
            "max_tokens": request.max_output_tokens, "stream": False,
        }
        if request.tools:
            payload["tools"] = [dict(tool) for tool in request.tools]
        if {"structured_output", "json_mode"} & set(request.required_capabilities):
            payload["response_format"] = {"type": "json_object"}
        response = self._request(
            opener, f"{provider['base_url']}/chat/completions", "POST",
            self._headers(api_key), payload, request.timeout_seconds, sent=True,
        )
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AdapterError(
                "Provider response did not contain a completion choice.",
                category="missing_choices", uncertain_result=True,
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise AdapterError(
                "Provider completion message had an invalid structure.",
                category="unsupported_format", uncertain_result=True,
            )
        finish = choices[0].get("finish_reason")
        finish_safe = _safe_diag_text(finish, 80)
        refusal = message.get("refusal")
        if (
            finish_safe is not None
            and finish_safe.lower() in {"content_filter", "safety", "blocked", "safety_block"}
        ) or (isinstance(refusal, str) and bool(refusal.strip())):
            raise AdapterError(
                "Provider blocked the completion by its content safety policy.",
                category="content_safety_block", uncertain_result=True,
                finish_reason=finish_safe,
            )
        tool_calls = self._normalize_tool_calls(message)
        if "content" not in message:
            # The OpenAI chat schema makes `content` optional on assistant
            # messages that carry tool_calls; several compatible providers
            # omit the key entirely on such turns.
            if not tool_calls:
                raise AdapterError(
                    "Provider completion message had an invalid structure.",
                    category="unsupported_format", uncertain_result=True,
                    finish_reason=finish_safe,
                )
            content = ""
        else:
            content = message.get("content")
            if isinstance(content, list):
                if any(
                    not isinstance(part, dict)
                    or ("text" in part and not isinstance(part.get("text"), str))
                    for part in content
                ):
                    raise AdapterError(
                        "Provider completion content had an invalid structure.",
                        category="invalid_response", uncertain_result=True,
                    )
                content = "".join(part.get("text", "") for part in content)
            if content is None:
                # Tool-call turns legitimately carry content=None; the explicit
                # empty-completion check below still applies when no tool calls
                # are present.
                content = ""
            if not isinstance(content, str):
                raise AdapterError(
                    "Provider completion content had an invalid structure.",
                    category="invalid_response", uncertain_result=True,
                )
        if not tool_calls and not content.strip():
            raise AdapterError(
                "Provider returned an empty completion.", category="empty_response",
                uncertain_result=True,
            )
        usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
        inp, out, total = usage.get("prompt_tokens"), usage.get("completion_tokens"), usage.get("total_tokens")

        def token_count(value: Any) -> int | None:
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

        request_id = response.get("id")
        if not isinstance(request_id, str) or len(request_id) > 160:
            request_id = None
        finish = finish_safe
        raw_message: Mapping[str, Any] | None = None
        if tool_calls and isinstance(message, dict):
            raw_message = {
                key: message.get(key)
                for key in ("role", "content", "tool_calls", "refusal")
                if key in message
            }
        return ProviderResponse(
            content, token_count(inp), token_count(out), token_count(total),
            finish, request_id, tool_calls=tool_calls, raw=raw_message,
        )

    @staticmethod
    def _validate_content_parts(parts: list[Any]) -> tuple[list[dict[str, Any]], bool]:
        """Validate unified text/image parts; returns (parts, has_images)."""
        MAX_IMAGE_URL_CHARS = 9_000_000  # ≈6.7 MiB base64 payload
        IMAGE_DATA_RE = re.compile(
            r"^data:image/(?:jpeg|png|webp|gif);base64,[A-Za-z0-9+/=\s]+$")
        normalized: list[dict[str, Any]] = []
        has_images = False
        if len(parts) > 32:
            raise AdapterError("Too many content parts in one message.",
                               category="invalid_request")
        for part in parts:
            if not isinstance(part, dict):
                raise AdapterError("Content part must be an object.",
                                   category="invalid_request")
            kind = part.get("type")
            if kind == "text":
                text = part.get("text")
                if not isinstance(text, str) or len(text) > 64_000:
                    raise AdapterError("Invalid text content part.",
                                       category="invalid_request")
                normalized.append({"type": "text", "text": text})
            elif kind == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else None
                if not isinstance(url, str) or not url or len(url) > MAX_IMAGE_URL_CHARS:
                    raise AdapterError("Invalid image_url content part.",
                                       category="invalid_request")
                if url.startswith("https://"):
                    pass
                elif url.startswith("data:"):
                    if not IMAGE_DATA_RE.match(url):
                        raise AdapterError(
                            "Only jpeg/png/webp/gif base64 data URIs are allowed.",
                            category="invalid_request")
                else:
                    raise AdapterError(
                        "Image URLs must be https:// or base64 data URIs.",
                        category="invalid_request")
                normalized.append({"type": "image_url", "image_url": {"url": url}})
                has_images = True
            else:
                raise AdapterError(
                    f"Unsupported content part type: {str(kind)[:40]}",
                    category="invalid_request")
        return normalized, has_images

    @staticmethod
    def _normalize_tool_calls(message: Any) -> tuple[Mapping[str, Any], ...]:
        """One internal tool-call format; the provider original is preserved."""
        if not isinstance(message, dict):
            return ()
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            return ()
        normalized: list[Mapping[str, Any]] = []
        for index, item in enumerate(calls[:32]):
            if not isinstance(item, dict):
                continue
            function = item.get("function")
            function = function if isinstance(function, dict) else {}
            name = function.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 128:
                continue
            raw_arguments = function.get("arguments", "")
            if isinstance(raw_arguments, dict):
                arguments: Any = raw_arguments
                raw_text = json.dumps(raw_arguments, ensure_ascii=False)
            elif isinstance(raw_arguments, str):
                raw_text = raw_arguments[:4000]
                try:
                    parsed = json.loads(raw_arguments) if raw_arguments.strip() else {}
                except json.JSONDecodeError:
                    parsed = None
                arguments = parsed if isinstance(parsed, dict) else {
                    "__unparsed__": raw_text,
                }
            else:
                raw_text = ""
                arguments = {"__unparsed__": ""}
            call_id = item.get("id")
            if not isinstance(call_id, str) or not call_id or len(call_id) > 128:
                call_id = f"call_{index}"
            normalized.append({
                "id": call_id,
                "name": name,
                "arguments": arguments if isinstance(arguments, dict) else {"__unparsed__": str(arguments)[:500]},
                "raw_arguments": raw_text,
            })
        return tuple(normalized)


class ProviderRegistry:
    """Persistent provider/model catalogue plus runtime adapter registration."""

    def __init__(
        self,
        *,
        catalog_path: Path | None = None,
        adapters: Mapping[str, ProviderAdapter] | None = None,
        secret_resolver: SecretResolver | None = None,
        keys: Mapping[str, str] | None = None,
        opener: Callable | None = None,
        load_entry_points: bool = True,
    ):
        if catalog_path is None:
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
            catalog_path = base / "ai-team" / "providers.json"
        self.path = catalog_path
        if secret_resolver is not None:
            self.secret_resolver = secret_resolver
        elif keys is not None:
            self.secret_resolver = MappingSecretResolver(keys)
        else:
            self.secret_resolver = EnvironmentSecretResolver()
        self.opener = opener or _safe_provider_opener()
        self.adapters: dict[str, ProviderAdapter] = {OpenAICompatibleAdapter.protocol: OpenAICompatibleAdapter()}
        if adapters:
            for protocol, adapter in adapters.items():
                self.register_adapter(protocol, adapter)
        if load_entry_points:
            self._load_entry_points()

    def register_adapter(self, protocol: str, adapter: ProviderAdapter) -> None:
        if not isinstance(protocol, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", protocol):
            raise ProviderPlatformError("Adapter protocol must be a lowercase slug.")
        if not isinstance(adapter, ProviderAdapter):
            raise ProviderPlatformError("Adapter must implement ProviderAdapter.")
        if getattr(adapter, "protocol", None) != protocol:
            raise ProviderPlatformError("Adapter protocol does not match its registration key.")
        self.adapters[protocol] = adapter

    def _load_entry_points(self) -> None:
        try:
            points = importlib.metadata.entry_points()
            selected = points.select(group="ai_team.providers") if hasattr(points, "select") else points.get("ai_team.providers", [])
            for point in selected:
                try:
                    factory = point.load()
                    if isinstance(factory, type):
                        adapter = factory()
                    elif isinstance(factory, ProviderAdapter):
                        adapter = factory
                    elif callable(factory):
                        adapter = factory()
                    else:
                        adapter = factory
                    protocol = getattr(adapter, "protocol", point.name)
                    self.register_adapter(protocol, adapter)
                except Exception:
                    # A broken optional plugin must not prevent built-in providers
                    # from working. It is reported when that protocol is selected.
                    continue
        except Exception:
            return

    def _read(self) -> dict[str, Any]:
        if self.path.is_symlink():
            raise ProviderPlatformError("Provider catalogue must not be a symlink.")
        if not self.path.exists():
            return {"schema_version": SCHEMA_VERSION, "providers": {}}
        try:
            if not self.path.is_file() or self.path.stat().st_size > MAX_CATALOG_BYTES:
                raise ProviderPlatformError("Provider catalogue is too large or unavailable.")
            if os.name == "posix" and self.path.stat().st_mode & 0o077:
                raise ProviderPlatformError("Provider catalogue permissions must be 600.")
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except ProviderPlatformError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise ProviderPlatformError("Provider catalogue is invalid; original file was preserved.") from None
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ProviderPlatformError("Unsupported provider catalogue schema.")
        if set(data) - {"schema_version", "providers"}:
            # Unknown root fields may smuggle credentials; fail closed without
            # echoing their contents.
            raise ProviderPlatformError("Provider catalogue contains unsupported root fields.")
        providers = data.get("providers")
        if not isinstance(providers, dict) or len(providers) > MAX_PROVIDERS:
            raise ProviderPlatformError("Invalid provider catalogue.")
        for provider_id, item in providers.items():
            self._validate_definition(provider_id, item)
        return data

    def _validate_definition(self, provider_id: str, item: Any) -> dict[str, Any]:
        _validate_provider_id(provider_id)
        if not isinstance(item, dict) or item.get("id") != provider_id:
            raise ProviderPlatformError("Provider definition ID mismatch.")
        allowed_fields = {
            "id", "label", "protocol", "base_url", "api_key_env",
            "billing_type", "allow_paid", "enabled", "models",
            "connection_state", "last_checked_at",
        }
        if set(item) - allowed_fields:
            raise ProviderPlatformError("Provider catalogue contains unsupported fields; secrets must never be stored there.")
        protocol = item.get("protocol")
        if not isinstance(protocol, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", protocol):
            raise ProviderPlatformError("Invalid provider protocol slug.")
        base_url = _safe_base_url(item.get("base_url", ""))
        key_name = item.get("api_key_env")
        if not isinstance(key_name, str) or not ENV_NAME_RE.fullmatch(key_name):
            raise ProviderPlatformError("api_key_env must be an environment variable name.")
        billing = item.get("billing_type")
        if billing not in BILLING_TYPES:
            raise ProviderPlatformError("billing_type must be free, paid or unknown.")
        if type(item.get("enabled")) is not bool or type(item.get("allow_paid")) is not bool:
            raise ProviderPlatformError("Provider enabled and allow_paid must be booleans.")
        label = item.get("label")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 80:
            raise ProviderPlatformError("Provider label must contain 1–80 characters.")
        models = item.get("models", [])
        if not isinstance(models, list) or len(models) > MAX_MODELS_PER_PROVIDER:
            raise ProviderPlatformError("Invalid provider model list.")
        seen: set[str] = set()
        for model in models:
            self._validate_model(provider_id, protocol, model)
            if model["model_id"] in seen:
                raise ProviderPlatformError("Duplicate model IDs in provider catalogue.")
            seen.add(model["model_id"])
        if billing != "paid" and item["allow_paid"]:
            raise ProviderPlatformError("allow_paid can only be enabled for a paid provider.")
        return item

    def _validate_model(self, provider_id: str, protocol: str, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ProviderPlatformError("Model definition must be an object.")
        allowed_fields = {
            "provider", "model_id", "display_name", "protocol", "capabilities",
            "context_window", "max_output_tokens", "requests_per_minute", "tokens_per_minute",
            "input_price_per_million", "output_price_per_million", "enabled", "pricing_source",
        }
        if set(value) - allowed_fields:
            raise ProviderPlatformError("Model catalogue contains unsupported fields.")
        model_id = value.get("model_id")
        if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
            raise ProviderPlatformError("Invalid model_id.")
        if contains_secret_like_text(model_id):
            raise ProviderPlatformError("model_id must not contain credential-shaped text.")
        if value.get("provider") != provider_id or value.get("protocol") != protocol:
            raise ProviderPlatformError("Model provider/protocol does not match its provider.")
        name = value.get("display_name")
        if not isinstance(name, str) or not 1 <= len(name) <= 120:
            raise ProviderPlatformError("Model display_name must contain 1–120 characters.")
        if contains_secret_like_text(name):
            raise ProviderPlatformError("display_name must not contain credential-shaped text.")
        caps = _validate_capabilities(value.get("capabilities", ["chat"]))
        for field_name in ("context_window", "max_output_tokens", "requests_per_minute", "tokens_per_minute"):
            number = value.get(field_name)
            if number is not None and (type(number) is not int or not 1 <= number <= 10_000_000):
                raise ProviderPlatformError(f"{field_name} must be a positive integer when specified.")
        for field_name in ("input_price_per_million", "output_price_per_million"):
            price = value.get(field_name)
            if price is not None and (
                isinstance(price, bool) or not isinstance(price, (int, float))
                or not math.isfinite(float(price))
                or price < 0 or price > 1_000_000
            ):
                raise ProviderPlatformError(f"{field_name} must be a non-negative configured number.")
        source = value.get("pricing_source")
        has_price = value.get("input_price_per_million") is not None or value.get("output_price_per_million") is not None
        if has_price and (
            not isinstance(source, str) or not 1 <= len(source.strip()) <= 240
            or contains_secret_like_text(source)
        ):
            raise ProviderPlatformError("Pricing requires a non-secret verification source (URL or owner-verified reference).")
        if type(value.get("enabled", True)) is not bool:
            raise ProviderPlatformError("Model enabled must be boolean.")
        return value

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise ProviderPlatformError("Unsafe provider catalogue path.")
        os.chmod(self.path.parent, 0o700)
        lock_path = self.path.with_suffix(".lock")
        if lock_path.is_symlink():
            raise ProviderPlatformError("Provider catalogue lock must not be a symlink.")
        import fcntl
        fd_lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd_lock, 0o600)
            fcntl.flock(fd_lock, fcntl.LOCK_EX)
            # Re-read after locking to avoid dropping concurrent catalogue updates.
            if self.path.exists():
                latest = self._read()
                data = latest if data is latest else data
            encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            if len(encoded.encode("utf-8")) > MAX_CATALOG_BYTES:
                raise ProviderPlatformError("Provider catalogue exceeds 512 KiB.")
            fd, name = tempfile.mkstemp(prefix=".providers-", dir=self.path.parent)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, self.path)
                os.chmod(self.path, 0o600)
                try:
                    directory_fd = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    pass
            finally:
                try:
                    os.unlink(name)
                except FileNotFoundError:
                    pass
        finally:
            fcntl.flock(fd_lock, fcntl.LOCK_UN)
            os.close(fd_lock)

    def _mutate(self, mutation: Callable[[dict[str, Any]], Any]) -> Any:
        # The lock is taken by _write; mutations are merged/re-read under that lock
        # by callers through the dedicated transactional helper below.
        data = self._read()
        result = mutation(data)
        self._write(data)
        return result

    @property
    def provider_ids(self) -> set[str]:
        return set(self._read()["providers"])

    def provider(self, provider_id: str) -> dict[str, Any]:
        providers = self._read()["providers"]
        item = providers.get(provider_id)
        if item is None:
            raise ProviderPlatformError(f"Unknown provider '{provider_id}'.")
        return dict(item)

    def adapter_available(self, provider_id: str) -> bool:
        provider = self.provider(provider_id)
        return provider.get("protocol") in self.adapters

    def supports_request_capabilities(
        self, provider_id: str, required: Iterable[str],
    ) -> bool:
        try:
            provider = self.provider(provider_id)
            adapter = self._adapter(provider)
            request_capabilities = set(required) & {
                "streaming", "structured_output", "tools", "vision", "json_mode"
            }
            return request_capabilities <= set(adapter.supported_request_capabilities)
        except (ProviderPlatformError, TypeError):
            return False

    def providers(self, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        values = list(self._read()["providers"].values())
        if not include_disabled:
            values = [item for item in values if item.get("enabled") is True]
        result = []
        for item in values:
            public = dict(item)
            public["adapter_available"] = public.get("protocol") in self.adapters
            result.append(public)
        return sorted(result, key=lambda item: item["id"])

    def add_provider(
        self, provider_id: str, label: str, *, protocol: str = "openai-compatible",
        base_url: str, api_key_env: str, billing_type: str = "unknown",
        allow_paid: bool = False,
    ) -> dict[str, Any]:
        provider_id = _validate_provider_id(provider_id)
        if provider_id in LEGACY_PROVIDER_IDS:
            raise ProviderPlatformError(
                f"Provider '{provider_id}' is reserved by the legacy Router; it cannot be re-registered."
            )
        if protocol not in self.adapters:
            raise ProviderPlatformError(f"No adapter is registered for protocol '{protocol}'.")
        if not isinstance(allow_paid, bool):
            raise ProviderPlatformError("allow_paid must be boolean.")
        if billing_type not in BILLING_TYPES:
            raise ProviderPlatformError("billing_type must be free, paid or unknown.")
        if billing_type == "paid" and allow_paid is not True:
            raise ProviderPlatformError("Paid provider requires explicit allow_paid=True.")
        if billing_type != "paid" and allow_paid:
            raise ProviderPlatformError("allow_paid is valid only for a paid provider.")
        definition = {
            "id": provider_id, "label": _clean_label(label), "protocol": protocol,
            "base_url": _safe_base_url(base_url), "api_key_env": api_key_env,
            "billing_type": billing_type, "allow_paid": allow_paid,
            "enabled": True, "models": [],
        }
        self._validate_definition(provider_id, definition)
        with _catalog_lock(self.path):
            data = self._read()
            if provider_id in data["providers"]:
                raise ProviderPlatformError(f"Provider '{provider_id}' already exists.")
            if len(data["providers"]) >= MAX_PROVIDERS:
                raise ProviderPlatformError("Provider catalogue limit reached.")
            data["providers"][provider_id] = definition
            self._write_locked(data)
        return dict(definition)

    def update_provider(
        self, provider_id: str, *, label: str | None = None,
        base_url: str | None = None, api_key_env: str | None = None,
        billing_type: str | None = None, allow_paid: bool | None = None,
        protocol: str | None = None,
    ) -> dict[str, Any]:
        """Update non-secret provider metadata without replacing its models."""
        with _catalog_lock(self.path):
            data = self._read()
            provider = data["providers"].get(provider_id)
            if provider is None:
                raise ProviderPlatformError(f"Unknown provider '{provider_id}'.")
            updated = dict(provider)
            if label is not None:
                updated["label"] = _clean_label(label)
            if base_url is not None:
                updated["base_url"] = _safe_base_url(base_url)
            if api_key_env is not None:
                if not isinstance(api_key_env, str) or not ENV_NAME_RE.fullmatch(api_key_env):
                    raise ProviderPlatformError("api_key_env must be an environment variable name.")
                updated["api_key_env"] = api_key_env
            if protocol is not None:
                if not isinstance(protocol, str) or protocol not in self.adapters:
                    raise ProviderPlatformError("The requested provider protocol adapter is not registered.")
                updated["protocol"] = protocol
                for model in updated["models"]:
                    model["protocol"] = protocol
            if billing_type is not None:
                if billing_type not in BILLING_TYPES:
                    raise ProviderPlatformError("billing_type must be free, paid or unknown.")
                updated["billing_type"] = billing_type
                if billing_type != "paid":
                    updated["allow_paid"] = False
            if allow_paid is not None:
                if type(allow_paid) is not bool:
                    raise ProviderPlatformError("allow_paid must be boolean.")
                updated["allow_paid"] = allow_paid
            self._validate_definition(provider_id, updated)
            data["providers"][provider_id] = updated
            self._write_locked(data)
            return dict(updated)

    def update_model(
        self, provider_id: str, model_id: str, *,
        display_name: str | None = None, capabilities: Iterable[str] | None = None,
        context_window: int | None = None, max_output_tokens: int | None = None,
        requests_per_minute: int | None = None, tokens_per_minute: int | None = None,
        input_price_per_million: float | None = None,
        output_price_per_million: float | None = None,
        pricing_source: str | None = None,
    ) -> dict[str, Any]:
        """Update declared model metadata; unspecified values are preserved."""
        with _catalog_lock(self.path):
            data = self._read()
            provider = data["providers"].get(provider_id)
            if provider is None:
                raise ProviderPlatformError(f"Unknown provider '{provider_id}'.")
            for model in provider["models"]:
                if model.get("model_id") != model_id:
                    continue
                updated = dict(model)
                values = {
                    "display_name": display_name,
                    "context_window": context_window,
                    "max_output_tokens": max_output_tokens,
                    "requests_per_minute": requests_per_minute,
                    "tokens_per_minute": tokens_per_minute,
                    "input_price_per_million": input_price_per_million,
                    "output_price_per_million": output_price_per_million,
                    "pricing_source": pricing_source,
                }
                for name, value in values.items():
                    if value is not None:
                        updated[name] = value
                if capabilities is not None:
                    updated["capabilities"] = _validate_capabilities(capabilities)
                self._validate_model(provider_id, provider["protocol"], updated)
                model.clear()
                model.update(updated)
                self._write_locked(data)
                return dict(updated)
            raise ProviderPlatformError(f"Unknown model '{provider_id}/{model_id}'.")

    def add_model(
        self, provider_id: str, model_id: str, *, display_name: str | None = None,
        capabilities: Iterable[str] = ("chat",), context_window: int | None = None,
        max_output_tokens: int | None = None, input_price_per_million: float | None = None,
        output_price_per_million: float | None = None, available: bool = True,
        pricing_source: str | None = None, requests_per_minute: int | None = None,
        tokens_per_minute: int | None = None,
    ) -> dict[str, Any]:
        with _catalog_lock(self.path):
            data = self._read()
            provider = data["providers"].get(provider_id)
            if provider is None:
                raise ProviderPlatformError(f"Unknown provider '{provider_id}'.")
            if len(provider["models"]) >= MAX_MODELS_PER_PROVIDER:
                raise ProviderPlatformError("Provider model limit reached.")
            if type(available) is not bool:
                raise ProviderPlatformError("available must be boolean.")
            model = {
                "provider": provider_id, "model_id": model_id,
                "display_name": display_name or model_id,
                "protocol": provider["protocol"],
                "capabilities": _validate_capabilities(capabilities),
                "context_window": context_window,
                "max_output_tokens": max_output_tokens,
                "requests_per_minute": requests_per_minute,
                "tokens_per_minute": tokens_per_minute,
                "input_price_per_million": input_price_per_million,
                "output_price_per_million": output_price_per_million,
                "pricing_source": pricing_source,
                "enabled": available,
            }
            self._validate_model(provider_id, provider["protocol"], model)
            if any(item["model_id"] == model_id for item in provider["models"]):
                raise ProviderPlatformError(f"Model '{model_id}' already exists.")
            provider["models"].append(model)
            self._write_locked(data)
        return dict(model)

    def set_provider_enabled(self, provider_id: str, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ProviderPlatformError("enabled must be boolean.")
        with _catalog_lock(self.path):
            data = self._read()
            provider = data["providers"].get(provider_id)
            if provider is None:
                raise ProviderPlatformError(f"Unknown provider '{provider_id}'.")
            provider["enabled"] = enabled
            self._write_locked(data)

    def set_model_enabled(self, provider_id: str, model_id: str, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ProviderPlatformError("enabled must be boolean.")
        with _catalog_lock(self.path):
            data = self._read()
            provider = data["providers"].get(provider_id)
            if provider is None:
                raise ProviderPlatformError(f"Unknown provider '{provider_id}'.")
            for model in provider["models"]:
                if model["model_id"] == model_id:
                    model["enabled"] = enabled
                    self._write_locked(data)
                    return
            raise ProviderPlatformError(f"Unknown model '{model_id}'.")

    def models(self, provider_id: str | None = None, *, include_disabled: bool = False) -> list[ModelSpec]:
        providers = self._read()["providers"]
        result = []
        for ident, provider in providers.items():
            if provider_id is not None and ident != provider_id:
                continue
            if not provider["enabled"] and not include_disabled:
                continue
            for item in provider["models"]:
                if not item.get("enabled", True) and not include_disabled:
                    continue
                result.append(self._to_model_spec(provider, item))
        return result

    @staticmethod
    def _to_model_spec(provider: Mapping[str, Any], model: Mapping[str, Any]) -> ModelSpec:
        caps = frozenset(model["capabilities"])
        return ModelSpec(
            provider=provider["id"], model_id=model["model_id"],
            display_name=model["display_name"], protocol=model["protocol"],
            capabilities=caps, context_window=model.get("context_window"),
            max_output_tokens=model.get("max_output_tokens"),
            requests_per_minute=model.get("requests_per_minute"),
            tokens_per_minute=model.get("tokens_per_minute"),
            available=bool(model.get("enabled", True)),
            connection_state=str(provider.get("connection_state", "configured")),
            pricing_source=model.get("pricing_source"),
            input_price_per_million=model.get("input_price_per_million"),
            output_price_per_million=model.get("output_price_per_million"),
            streaming="streaming" in caps,
            structured_output="structured_output" in caps or "json_mode" in caps,
        )

    def model(self, provider_id: str, model_id: str) -> ModelSpec:
        for item in self.models(provider_id):
            if item.model_id == model_id:
                return item
        raise ProviderPlatformError(f"Model '{provider_id}/{model_id}' is not enabled or is not configured.")

    def _api_key(self, provider: Mapping[str, Any]) -> str:
        key_name = provider["api_key_env"]
        try:
            key = self.secret_resolver.resolve(key_name)
        except Exception:
            # A pluggable resolver may raise diagnostics containing backend
            # details. Never allow those exceptions (or credential values) to
            # escape the provider boundary.
            key = None
        if not isinstance(key, str) or not key.strip():
            raise ProviderPlatformError(
                f"Missing API key for provider '{provider['id']}'. Set environment variable {key_name} "
                "or inject a SecretResolver backed by the application's SecretStore."
            )
        return key.strip()

    def _adapter(self, provider: Mapping[str, Any]) -> ProviderAdapter:
        adapter = self.adapters.get(provider["protocol"])
        if adapter is None:
            raise ProviderPlatformError(f"Provider adapter '{provider['protocol']}' is unavailable.")
        return adapter

    def complete(
        self, provider_id: str, request: ProviderRequest, *,
        allow_paid: bool = False,
        authorize_paid: Callable[[], bool] | None = None,
    ) -> ProviderResponse:
        """Execute one provider request behind the paid dispatch boundary.

        Paid requests require all of: an owner-registered `allow_paid=True`
        provider, a caller-supplied `allow_paid=True` assertion, a final
        `authorize_paid` role revalidation that runs *after* secret resolution,
        and an adapter that supports the dispatch guard. Unknown billing is
        always denied. Free requests never need paid parameters.
        """
        provider = self.provider(provider_id)
        if not provider["enabled"]:
            raise ProviderPlatformError(f"Provider '{provider_id}' is disabled.")
        billing = provider.get("billing_type", "unknown")
        if billing == "unknown":
            raise ProviderPlatformError(
                f"Provider '{provider_id}' has an unknown billing type; requests are denied."
            )
        if type(allow_paid) is not bool:
            raise ProviderPlatformError("allow_paid must be boolean.")
        if billing == "paid" and allow_paid is not True:
            raise ProviderPlatformError(
                f"Paid provider '{provider_id}' requires an explicit allow_paid=True dispatch assertion."
            )
        model = self.model(provider_id, request.model)
        missing = set(request.required_capabilities) - set(model.capabilities)
        if missing:
            raise ProviderPlatformError(
                f"Model '{provider_id}/{request.model}' lacks required capabilities: {', '.join(sorted(missing))}."
            )
        adapter = self._adapter(provider)
        request_capabilities = set(request.required_capabilities) & {
            "streaming", "structured_output", "tools", "vision", "json_mode"
        }
        unsupported = request_capabilities - set(adapter.supported_request_capabilities)
        if unsupported:
            raise ProviderPlatformError(
                f"Adapter '{provider['protocol']}' cannot execute request capabilities: {', '.join(sorted(unsupported))}."
            )
        if billing == "paid" and not getattr(adapter, "supports_dispatch_guard", False):
            # A paid adapter that cannot revalidate immediately before the
            # network send must never be invoked.
            raise ProviderPlatformError(
                f"Paid adapter '{provider['protocol']}' does not support the dispatch guard; request blocked."
            )
        if not 1 <= request.timeout_seconds <= 3600 or not 1 <= request.max_output_tokens <= 1_000_000:
            raise ProviderPlatformError("Invalid request timeout or max_output_tokens.")
        key = self._api_key(provider)
        # Re-read after credential resolution: an owner revocation while the
        # secret was being resolved (provider disabled, billing changed, paid
        # approval revoked, model disabled) must block dispatch before any
        # network call. This applies to free traffic too: a model disabled
        # mid-resolution must never be dispatched.
        current = self.provider(provider_id)
        if current.get("enabled") is not True:
            raise ProviderPlatformError(f"Provider '{provider_id}' is disabled.")
        if current.get("billing_type") != billing:
            raise ProviderPlatformError("Provider billing configuration changed before dispatch.")
        if billing == "paid" and current.get("allow_paid") is not True:
            raise ProviderPlatformError(
                f"Provider '{provider_id}' approval was revoked before dispatch; request blocked."
            )
        current_model = self.model(provider_id, request.model)
        if getattr(current_model, "connection_state", "configured") == "unavailable":
            raise ProviderPlatformError(
                f"Model '{provider_id}/{request.model}' connection is unavailable; request blocked.",
                not_sent=True,
            )
        if set(request.required_capabilities) - set(current_model.capabilities):
            raise ProviderPlatformError(
                f"Model '{provider_id}/{request.model}' capabilities changed before dispatch."
            )
        opener = self.opener or _safe_provider_opener()
        dispatch_guard: Callable[[], bool] | None = None
        if billing == "paid":
            # Immediately after credential resolution, re-validate the live
            # provider definition: an owner revocation during secret resolution
            # must block the request before any authorization or dispatch.
            current = self.provider(provider_id)
            if (
                current.get("enabled") is not True
                or current.get("billing_type") != "paid"
                or current.get("allow_paid") is not True
            ):
                raise ProviderPlatformError(
                    f"Provider '{provider_id}' approval was revoked before dispatch; request blocked."
                )
            # Final role authorization strictly after secret resolution and
            # before any adapter or network dispatch.
            if not callable(authorize_paid):
                raise ProviderPlatformError(
                    f"Paid provider '{provider_id}' requires a final authorize_paid callback."
                )
            try:
                authorized = authorize_paid()
            except Exception:
                raise ProviderPlatformError(
                    "Final paid authorization check failed; request blocked."
                ) from None
            if authorized is not True:
                raise ProviderPlatformError(
                    f"Paid authorization for '{provider_id}' was denied or revoked; request blocked."
                )

            def dispatch_guard() -> bool:
                # Last-moment revalidation executed inside the adapter right
                # before the HTTP call: role permission first, then the
                # provider's current owner approval.
                try:
                    if authorize_paid() is not True:
                        return False
                    current = self.provider(provider_id)
                except ProviderPlatformError:
                    return False
                except Exception:
                    return False
                return (
                    current.get("enabled") is True
                    and current.get("billing_type") == "paid"
                    and current.get("allow_paid") is True
                )
        try:
            if billing == "paid":
                return adapter.complete(
                    provider, key, request, opener, model, dispatch_guard=dispatch_guard,
                )
            return adapter.complete(provider, key, request, opener, model)
        except AdapterError as exc:
            # ProviderRegistry is the common boundary for every protocol.
            # Attach only bounded routing metadata; never copy request content.
            if getattr(exc, "provider", None) is None:
                exc.provider = provider_id
            if getattr(exc, "model", None) is None:
                exc.model = request.model
            if getattr(exc, "phase", None) is None:
                exc.phase = "adapter_complete"
            raise
        except Exception as exc:
            # The adapter was already invoked for a completion POST. Unless
            # the failure provably happened before connect (DNS/refused),
            # its outcome is ambiguous and must not be blindly retried or
            # fallen back by the Router.
            if isinstance(exc, (
                TimeoutError, urllib.error.URLError, OSError, http.client.HTTPException,
            )):
                category, uncertain = network_error_classification(exc, sent=True)
            else:
                category, uncertain = "adapter_error", True
            wrapped = AdapterError(
                "Provider adapter failed without a safe diagnostic.",
                category=category, transient=uncertain or category == "network",
                uncertain_result=uncertain, error_type=type(exc).__name__,
            )
            wrapped.provider = provider_id
            wrapped.model = request.model
            wrapped.phase = "adapter_complete"
            raise wrapped from None

    def cancel(self, provider_id: str, request_id: str) -> bool:
        provider = self.provider(provider_id)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 160:
            raise ProviderPlatformError("Invalid provider request ID.")
        try:
            return bool(self._adapter(provider).cancel(provider, request_id))
        except Exception:
            return False

    def can_cancel(self, provider_id: str) -> bool:
        provider = self.provider(provider_id)
        return bool(getattr(self._adapter(provider), "supports_cancellation", False))

    def discover_models(self, provider_id: str, *, timeout: int = 15) -> list[str]:
        provider = self.provider(provider_id)
        key = self._api_key(provider)
        opener = self.opener or _safe_provider_opener()
        return self._adapter(provider).list_models(provider, key, opener, timeout)

    def health_check(self, provider_id: str, *, timeout: int = 15) -> bool:
        provider = self.provider(provider_id)
        if not provider["enabled"]:
            raise ProviderPlatformError(f"Provider '{provider_id}' is disabled.")
        key = self._api_key(provider)
        opener = self.opener or _safe_provider_opener()
        try:
            ok = self._adapter(provider).health_check(provider, key, opener, timeout)
        except (AdapterError, ProviderPlatformError, OSError):
            self._record_health(provider_id, "unavailable")
            raise
        ok = bool(ok)
        if not ok:
            # A false health probe must record "unavailable", never
            # "available" (PR #25): routing reads connection_state.
            self._record_health(provider_id, "unavailable")
            return False
        self._record_health(provider_id, "available")
        return True

    def _record_health(self, provider_id: str, state: str) -> None:
        with _catalog_lock(self.path):
            data = self._read()
            provider = data["providers"].get(provider_id)
            if provider is None:
                return
            provider["connection_state"] = state
            provider["last_checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._write_locked(data)

    def can_cancel(self, provider_id: str) -> bool:
        provider = self.provider(provider_id)
        return bool(getattr(self._adapter(provider), "supports_cancellation", False))


def _clean_label(value: str) -> str:
    if not isinstance(value, str):
        raise ProviderPlatformError("Provider label must be a string.")
    value = value.strip()
    if not 1 <= len(value) <= 80 or contains_secret_like_text(value):
        raise ProviderPlatformError("Invalid provider label.")
    return value


def _safe_provider_opener():
    class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            original = urllib.parse.urlsplit(req.full_url)
            target = urllib.parse.urlsplit(newurl)
            old_origin = (original.scheme, original.hostname, original.port or 443)
            new_origin = (target.scheme, target.hostname, target.port or 443)
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None and old_origin != new_origin:
                for values in (redirected.headers, redirected.unredirected_hdrs):
                    for key in list(values):
                        if key.lower() in {"authorization", "proxy-authorization", "x-api-key", "api-key"}:
                            values.pop(key, None)
            return redirected
    return urllib.request.build_opener(SameOriginRedirect()).open


class _catalog_lock:
    def __init__(self, path: Path):
        self.path = path
        self.stream = None

    def __enter__(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.is_symlink() or not self.path.parent.is_dir():
            raise ProviderPlatformError("Provider catalogue directory must not be a symlink.")
        os.chmod(self.path.parent, 0o700)
        lock = self.path.with_suffix(".lock")
        if lock.is_symlink():
            raise ProviderPlatformError("Provider catalogue lock must not be a symlink.")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        self.stream = os.fdopen(fd, "a+")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        import fcntl
        if self.stream:
            fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()
        return False


def _provider_registry_write_locked(self: ProviderRegistry, data: dict[str, Any]) -> None:
    if self.path.is_symlink() or self.path.parent.is_symlink():
        raise ProviderPlatformError("Unsafe provider catalogue path.")
    encoded = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if len(encoded.encode("utf-8")) > MAX_CATALOG_BYTES:
        raise ProviderPlatformError("Provider catalogue exceeds 512 KiB.")
    fd, name = tempfile.mkstemp(prefix=".providers-", dir=self.path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, self.path)
        os.chmod(self.path, 0o600)
        try:
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


ProviderRegistry._write_locked = _provider_registry_write_locked  # type: ignore[attr-defined]


def configured_provider_ids(path: Path | None = None) -> set[str]:
    try:
        registry = ProviderRegistry(catalog_path=path)
        return registry.provider_ids
    except ProviderPlatformError:
        return set()


def configured_key_names(path: Path | None = None) -> set[str]:
    try:
        registry = ProviderRegistry(catalog_path=path)
        return {item["api_key_env"] for item in registry.providers()}
    except ProviderPlatformError:
        return set()
