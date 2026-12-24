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
    re.compile(
        r"(?i)(?<![A-Za-z0-9])(?:(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|PLAYEROK[_-]?TOKEN|"
        r"TOKEN|PASSWD|SECRET|PASSWORD|PRIVATE[_-]?KEY|COOKIE|CREDENTIALS?)(?![A-Za-z0-9]))"
        r"\s*[:=]\s*(?:'([^'\n]{8,})'|\"([^\"\n]{8,})\"|[^\s'\"]{12,}|(?:[^\s'\"]{1,}\s+){2,}[^\s'\"]{1,})"
    ),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


def contains_secret_like_text(value: str) -> bool:
    """Fail-closed check for obviously credential-shaped text."""
    if not isinstance(value, str):
        return False
    return any(pattern.search(value) for pattern in SECRET_PATTERNS)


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
