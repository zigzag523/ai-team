"""Shared, conservative secret-like text detection for AI Team guardrails."""
from __future__ import annotations

import re

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{15,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(
        r"(?i)\b(?:[A-Z0-9_-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|PLAYEROK[_-]?TOKEN|"
        r"SECRET|PASSWORD|PRIVATE[_-]?KEY|COOKIE)[A-Z0-9_-]*)\s*[:=]\s*['\"]?[^\s'\"]{12,}"
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)

# Secret-bearing key names. The keyword is delimited by start/end or a separator
# (_/-), so a word such as "tokenizer" is not treated as the TOKEN key.
_KEY = (
    r"[A-Za-z0-9_-]*"
    r"(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|PLAYEROK[_-]?TOKEN"
    r"|SECRET|PASSWORD|PRIVATE[_-]?KEY|COOKIE|TOKEN)"
    r"(?:[_-][A-Za-z0-9_-]*)*"
)

# A secret value: quoted (12+ chars inside) or 1-5 unquoted tokens. Length and
# token-count rules are enforced in _is_secret_value so the regex cannot swallow
# prose that merely follows a key.
_VALUE = (
    r'"(?:[^"\n]{12,})"'
    "|'(?:[^'\n]{12,})'"
    r"|[^\s#'\x22]{1,20}(?:\s+[^\s#'\x22]{1,20}){0,4}"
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
    """Validate a captured value: 12+ single token, or a multi-token phrase."""
    candidate = value.strip()
    if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in "\"'":
        candidate = candidate[1:-1].strip()
    if len(candidate) > 256:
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
        match = pattern.search(text)
        if match and _is_secret_value(match.group(value_group)):
            return True
    return False


def contains_secret_like_text(value: str) -> bool:
    """Fail-closed check for obviously credential-shaped text."""
    if not isinstance(value, str):
        return False
    if any(pattern.search(value) for pattern in SECRET_PATTERNS):
        return True
    return _contains_secret_assignment(value)


def contains_secret_in_payload(payload: object) -> bool:
    """Check the exact serializable payload, including nested structures."""
    if isinstance(payload, str):
        return contains_secret_like_text(payload)
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key)
            # A secret key paired with a string value is the secret; checking the
            # key and value separately misses "api_key": "super secret value".
            if (
                isinstance(value, str)
                and _SECRET_KEY_RE.search(key_text)
                and _contains_secret_assignment(f"{key_text}: {value}")
            ):
                return True
            if contains_secret_like_text(key_text) or contains_secret_in_payload(value):
                return True
        return False
    if isinstance(payload, (list, tuple)):
        return any(contains_secret_in_payload(value) for value in payload)
    if payload is None or isinstance(payload, (bool, int, float)):
        return False
    return contains_secret_like_text(str(payload))