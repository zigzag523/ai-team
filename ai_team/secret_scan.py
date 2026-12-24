"""Shared, conservative secret-like detection and redaction for AI Team guardrails.

The patterns here are the canonical source used by the runtime redactor,
Project Memory, the audit log and the diagnostics ZIP.  They deliberately fail
closed: an unrecognized but credential-shaped value is hidden rather than
printed.  Multi-line PEM blocks, URL userinfo and common assignment forms are
covered because single-line-only patterns leaked the key body or the password.
"""
from __future__ import annotations

import re
from typing import Any

# A complete PEM private-key block, including the base64 body.  The old
# pattern only matched the BEGIN header, so the key material stayed in logs.
PEM_PRIVATE_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    r"[\s\S]{0,200000}?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)

# user:password@ in any URL/scheme.  The scheme and host are preserved so the
# diagnostic remains useful without exposing credentials.
URL_CREDENTIALS = re.compile(
    r"(?i)(?P<user>[^/\s:@]{1,128}):(?P<password>[^/\s@]{1,128})@"
)

# Key assignments whose name is a known secret marker, including prefixed
# names such as MY_CUSTOM_TOKEN / AZURE_STORAGE_ACCOUNT_KEY.  Measurement
# keys such as TOKEN_COUNT are intentionally not matched.
_SECRET_ASSIGN_KEY = (
    r"(?:[A-Z0-9_-]*_)?(?:TOKEN|SECRET|PASSWORD|PASSWD|APIKEY|API_KEY|"
    r"ACCESS_KEY|PRIVATE_KEY|AUTH_TOKEN|CLIENT_SECRET|SESSION_COOKIE|"
    r"ACCOUNT_KEY|STORAGE_KEY)"
)
GENERIC_ASSIGNMENT = re.compile(
    rf"(?i)\b{_SECRET_ASSIGN_KEY}\b\s*[:=]\s*['\"]?[^\s'\"]{{4,}}"
)

BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}")
BASIC_AUTH = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{20,}")
AUTHORIZATION = re.compile(
    r"(?i)\b(?:Proxy-)?Authorization\s*:\s*"
    r"(?:Bearer|Basic|Token)?\s*[A-Za-z0-9._~+/=-]{20,}"
)
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    PEM_PRIVATE_KEY_BLOCK,
    URL_CREDENTIALS,
    GENERIC_ASSIGNMENT,
    AUTHORIZATION,
    BEARER,
    BASIC_AUTH,
    JWT,
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(?:[A-Z0-9_-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|"
        r"REFRESH[_-]?TOKEN|PLAYEROK[_-]?TOKEN|SECRET|PASSWORD|"
        r"PRIVATE[_-]?KEY|COOKIE)[A-Z0-9_-]*)\s*[:=]\s*['\"]?[^\s'\"]{4,}"
    ),
)

SAFE_MEASUREMENT_KEYS = frozenset({
    "pid_start_token", "total_tokens", "tokens", "token_count", "token_usage",
})


def _decode_escapes(value: str) -> tuple[str, list[tuple[int, int]]]:
    """Decode \\uXXXX/\\UXXXXXXXX/%XX while mapping each decoded char back."""
    decoded: list[str] = []
    spans: list[tuple[int, int]] = []
    index = 0
    escape = re.compile(r"(?:\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})|%([0-9A-Fa-f]{2}))")
    while index < len(value):
        match = escape.match(value, index)
        if match is None:
            decoded.append(value[index])
            spans.append((index, index + 1))
            index += 1
            continue
        if match.group(1) is not None:
            char = chr(int(match.group(1), 16))
        elif match.group(2) is not None:
            char = chr(int(match.group(2), 16))
        else:
            char = chr(int(match.group(3), 16))
        decoded.append(char)
        spans.append((index, match.end()))
        index = match.end()
    return "".join(decoded), spans


def _secret_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pattern in SECRET_PATTERNS:
        spans.extend((match.start(), match.end()) for match in pattern.finditer(text))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _redact_spans(
    original: str,
    original_spans: list[tuple[int, int]],
    decoded_spans: list[tuple[int, int]],
) -> str:
    if not decoded_spans:
        return original
    pieces: list[str] = []
    last = 0
    for start, end in decoded_spans:
        original_start = original_spans[start][0]
        original_end = original_spans[end - 1][1]
        pieces.append(original[last:original_start])
        pieces.append("[секрет скрыт]")
        last = original_end
    pieces.append(original[last:])
    return "".join(pieces)


def _decoded_variants(value: str, max_passes: int = 3):
    current = value
    for _ in range(max_passes):
        decoded, _ = _decode_escapes(current)
        if decoded == current:
            break
        yield decoded
        current = decoded


def _has_secret_pattern(text: str) -> bool:
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


def _redact_string(value: str) -> str:
    # Detect secrets hidden in Unicode/percent escapes without rewriting the
    # rest of the diagnostic; only the matched spans are replaced.  Repeated
    # encoding is handled fail-closed: if a later decoding pass still matches,
    # the whole string is hidden rather than partially leaked.
    variants = list(_decoded_variants(value))
    if any(_has_secret_pattern(variant) for variant in variants):
        decoded, spans = _decode_escapes(value)
        if decoded != value and _has_secret_pattern(decoded):
            return _redact_spans(value, spans, _secret_spans(decoded))
        return "[секрет скрыт]"
    for pattern in SECRET_PATTERNS:
        value = pattern.sub("[секрет скрыт]", value)
    return value


def redact(
    value: Any,
    key: str = "",
    *,
    max_chars: int | None = 4000,
) -> Any:
    """Recursively redact secrets and bound diagnostic strings.

    Keys whose names identify credentials are replaced even when the value is
    not pattern-shaped (for example an opaque token).  Measurement keys are
    preserved because they are not credentials.  ``max_chars=None`` disables
    the per-string bound for whole-log redaction.
    """
    normalized_key = key.casefold().replace("-", "_")
    secret_key = (
        normalized_key not in SAFE_MEASUREMENT_KEYS
        and (
            normalized_key == "token"
            or normalized_key.endswith("_token")
            or any(
                marker in normalized_key
                for marker in (
                    "api_key", "secret", "password", "authorization",
                    "private_key", "cookie", "bot_token",
                )
            )
        )
    )
    if secret_key:
        return "[секрет скрыт]"
    if isinstance(value, dict):
        return {str(k): redact(v, str(k), max_chars=max_chars) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key, max_chars=max_chars) for v in value[:100]]
    if isinstance(value, str):
        return _redact_string(value if max_chars is None else value[:max_chars])
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


def redact_exception(exc: BaseException, *, max_depth: int = 20) -> str:
    """Redact an exception chain, not only the outermost message."""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    depth = 0
    while current is not None and depth < max_depth and id(current) not in seen:
        seen.add(id(current))
        parts.append(f"{type(current).__name__}: {redact(str(current))}")
        current = current.__cause__ or current.__context__
        depth += 1
    return " -> ".join(parts)


def contains_secret_like_text(value: str) -> bool:
    """Fail-closed check for obviously credential-shaped text.

    Also checks Unicode/percent-encoded variants so a guard cannot be bypassed
    by escaping the literal prefix.
    """
    if not isinstance(value, str):
        return False
    if _has_secret_pattern(value):
        return True
    return any(_has_secret_pattern(variant) for variant in _decoded_variants(value))


def contains_secret_in_payload(payload: object) -> bool:
    """Check the exact serializable payload, including nested structures."""
    if isinstance(payload, str):
        return contains_secret_like_text(payload)
    if isinstance(payload, dict):
        return any(
            contains_secret_like_text(str(key)) or contains_secret_in_payload(value)
            for key, value in payload.items()
        )
    if isinstance(payload, (list, tuple)):
        return any(contains_secret_in_payload(value) for value in payload)
    if payload is None or isinstance(payload, (bool, int, float)):
        return False
    return contains_secret_like_text(str(payload))