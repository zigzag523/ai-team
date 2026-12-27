"""Shared, conservative secret-like text detection for AI Team guardrails.

This module is the single canonical detector (#155, #164). Consumers call
``contains_secret_like_text`` / ``contains_secret_in_payload`` instead of
keeping local pattern copies (those diverged; #165).

Known conservative false positive (accepted, documented in #164): a bare
``token:`` key followed by a short unquoted phrase is treated as secret-like.
Fail-closed detection is preferred over leaking a real passphrase.
"""
from __future__ import annotations

import json
import re

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:[A-Z0-9]+[_-])?(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|"
        r"PLAYEROK[_-]?TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE[_-]?KEY|COOKIE|AUTH[_-]?TOKEN)"
        r"(?:[_-][A-Z0-9]+)*\s*[:=]\s*['\"]?[^\s'\"]{12,}"
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)

# Secret-bearing key names. The keyword must be delimited on the left by a
# separator-prefixed word, the start of the text or a non-alphanumeric char:
# "my_api_key" and "client_secret" match, "mytoken" does not (#164).
_KEY = (
    r"(?:[A-Za-z0-9]+[_-])?"
    r"(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|PLAYEROK[_-]?TOKEN"
    r"|SECRET|PASSWORD|PASSWD|PRIVATE[_-]?KEY|COOKIE|AUTH[_-]?TOKEN|TOKEN)"
    r"(?:[_-][A-Za-z0-9_-]*)*"
)

# A secret value: quoted (12+ chars inside) or 1-6 single-line tokens. The value
# never crosses a line break ([ \t] only), so "api_key: x\nnext line" is not
# absorbed. Length and token-count rules are enforced in _is_secret_value.
_VALUE = (
    r'"(?:[^"\n]{12,})"'
    "|'(?:[^'\\n]{12,})'"
    r"|[^\s#'\x22]{1,20}(?:[ \t]+[^\s#'\x22]{1,20}){0,4}"
)

_SECRET_KEY_RE = re.compile(rf"(?i)(?<![A-Za-z0-9]){_KEY}(?![A-Za-z0-9])")
_ASSIGN_DOUBLE_RE = re.compile(
    rf'(?i)(?<![A-Za-z0-9])"(?P<dkey>{_KEY})"\s*[:=]\s*(?P<dval>{_VALUE})'
)
_ASSIGN_SINGLE_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9])'(?P<skey>{_KEY})'\s*[:=]\s*(?P<sval>{_VALUE})"
)
_ASSIGN_PLAIN_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9])(?P<key>{_KEY})\s*[:=]\s*(?P<pval>{_VALUE})"
)


def _is_secret_value(value: str) -> bool:
    """Validate a captured value: 12+ single token, or a multi-token phrase.

    Long values are never rejected: a 257- or 300-char quoted secret (JWT/base64)
    is still a secret (#164).
    """
    candidate = value.strip()
    if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in "\"'":
        candidate = candidate[1:-1].strip()
    if not candidate:
        return False
    if any(ch.isspace() for ch in candidate):
        tokens = candidate.split()
        return len(tokens) >= 2 and len(candidate) >= 8
    return len(candidate) >= 12


def _contains_secret_assignment(text: str) -> bool:
    for pattern, value_group in (
        (_ASSIGN_DOUBLE_RE, "dval"),
        (_ASSIGN_SINGLE_RE, "sval"),
        (_ASSIGN_PLAIN_RE, "pval"),
    ):
        for match in pattern.finditer(text):
            if _is_secret_value(match.group(value_group)):
                return True
    return False


def contains_secret_like_text(value: str) -> bool:
    """Fail-closed check for obviously credential-shaped text."""
    if not isinstance(value, str):
        return False
    if any(pattern.search(value) for pattern in SECRET_PATTERNS):
        return True
    return _contains_secret_assignment(value)


def _container_has_secret_value(value: object) -> bool:
    """A container placed directly under a secret key carries the secret (#164)."""
    if isinstance(value, str):
        return _is_secret_value(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _is_secret_value(bytes(value).decode("utf-8", errors="replace"))
    if isinstance(value, dict):
        return any(_container_has_secret_value(item) for item in value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_container_has_secret_value(item) for item in value)
    return False


def contains_secret_in_payload(payload: object) -> bool:
    """Check the exact serializable payload, including nested structures."""
    if isinstance(payload, str):
        return contains_secret_like_text(payload)
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key)
            if _SECRET_KEY_RE.search(key_text):
                if isinstance(value, str):
                    # A secret key paired with a string value is the secret;
                    # checking key and value separately misses
                    # "api_key": "super secret value".
                    if _contains_secret_assignment(f"{key_text}: {value}"):
                        return True
                elif _container_has_secret_value(value):
                    return True
            if contains_secret_like_text(key_text) or contains_secret_in_payload(value):
                return True
        return False
    if isinstance(payload, (list, tuple)):
        return any(contains_secret_in_payload(value) for value in payload)
    if payload is None or isinstance(payload, (bool, int, float)):
        return False
    return contains_secret_like_text(str(payload))


def _mask_secrets_in_json(value: object) -> object:
    """Recursively mask secret strings/containers in a parsed JSON value."""
    if isinstance(value, dict):
        masked: dict[object, object] = {}
        for key, item in value.items():
            if _SECRET_KEY_RE.search(str(key)) and _container_has_secret_value(item):
                masked[key] = "[REDACTED]"
            else:
                masked[key] = _mask_secrets_in_json(item)
        return masked
    if isinstance(value, list):
        return [_mask_secrets_in_json(item) for item in value]
    if isinstance(value, str) and contains_secret_like_text(value):
        return "[REDACTED]"
    return value


def redact_json_text(text: str) -> str:
    """Mask secrets inside a JSON document, including containers.

    Text-only redactors miss JSON like ``{"api_key": ["super secret value"]}``:
    the assignment pattern only accepts a scalar value, while
    ``contains_secret_in_payload`` correctly detects the container. Parse
    first, mask recursively, and re-serialize only when a secret is present;
    non-JSON and benign JSON are returned unchanged (no formatting churn).
    """
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(parsed, (dict, list)):
        return text
    if not contains_secret_in_payload(parsed):
        return text
    return json.dumps(_mask_secrets_in_json(parsed), ensure_ascii=False)
