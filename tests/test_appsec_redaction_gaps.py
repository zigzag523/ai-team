"""Residual gaps in the JSON-container redaction fix (#251).

Pins leaks that the ec7f3c8/d2e7229 redaction does not cover:
1. ``telegram_model_bridge._redact_text`` only applies scalar SECRET_PATTERNS,
   so JSON containers and embedded JSON survive.
2. Deep JSON with a recognised secret key/token is not reliably masked
   (RecursionError or detector give-up returns the original text).
"""

from __future__ import annotations

import pytest

# Sentinel is deliberately NOT token-shaped: SECRET_PATTERNS cannot mask it,
# so only JSON-aware redaction (secret-key detection, fail-closed) can.
# A real credential looks like this; the point is that scalar patterns miss it.
SECRET = "super secret value here"
PLACEHOLDER = "***"

EMBEDDED_CASES = {
    "prefix/suffix": 'ok prefix {"api_key": ["%s"]} trailing' % SECRET,
    "BOM": '\ufeff{"api_key": "%s"}' % SECRET,
    "trailing": '{"api_key": "%s"} retry ok' % SECRET,
    "nested container": '{"ctx": {"headers": {"api_key": "%s"}}}' % SECRET,
    "short placeholder": '{"api_key": "%s"}' % PLACEHOLDER,
}


def _deep_json(depth: int) -> str:
    # Recognised secret key + recognised token inside deep containers: the
    # redactor must fail closed instead of returning the original text.
    return '{"api_key": ' + "[" * depth + '"%s"' % SECRET + "]" * depth + "}"


@pytest.mark.parametrize("label", sorted(EMBEDDED_CASES))
def test_telegram_model_bridge_redacts_embedded_json(label):
    from ai_team.telegram_model_bridge import _redact_text

    text = EMBEDDED_CASES[label]
    out = _redact_text(text)
    assert SECRET not in out, f"leak in telegram_model_bridge [{label}]"
    assert PLACEHOLDER not in out, f"placeholder leak in telegram_model_bridge [{label}]"
    assert out != text, f"no redaction applied in telegram_model_bridge [{label}]"


@pytest.mark.parametrize("depth", (200, 900))
def test_project_intelligence_deep_json_fails_closed(depth):
    from ai_team.project_intelligence import _redact_secrets

    out = _redact_secrets(_deep_json(depth))
    assert SECRET not in out, f"leak in project_intelligence at depth {depth}"


@pytest.mark.parametrize("depth", (200, 900))
def test_telegram_controller_deep_json_fails_closed(depth):
    from ai_team.telegram_controller import _redact_secrets

    out = _redact_secrets(_deep_json(depth))
    assert SECRET not in out, f"leak in telegram_controller at depth {depth}"


def test_benign_json_unchanged():
    """Over-redaction guard: benign JSON must come back byte-for-byte."""
    from ai_team.project_intelligence import _redact_secrets
    from ai_team.telegram_model_bridge import _redact_text

    benign = '{"count": 42, "items": ["a", "b"], "note": "plain text"}'
    assert _redact_text(benign) == benign
    assert _redact_secrets(benign) == benign


# Plural container keys: the singular keyword regexp does not match the
# plural forms, so a bare value under "tokens"/"secrets"/"keys" leaked
# through every redaction path (JSON-aware or scalar). The value here is
# deliberately not token-shaped, so only the key-based rule can catch it.
PLURAL_SECRET = "ZZQPLAINVALUEabcdefghij123456"

PLURAL_CASES = {
    "tokens list": '{"tokens": ["%s"]}' % PLURAL_SECRET,
    "secrets list": '{"secrets": ["%s"]}' % PLURAL_SECRET,
    "keys list": '{"keys": ["%s"]}' % PLURAL_SECRET,
    "credentials list": '{"credentials": ["%s"]}' % PLURAL_SECRET,
    "api_tokens list": '{"api_tokens": ["%s"]}' % PLURAL_SECRET,
    "scalar token": '{"tokens": "%s"}' % PLURAL_SECRET,
    "nested items": '{"data": {"items": [{"keys": ["%s"]}]}}' % PLURAL_SECRET,
}


@pytest.mark.parametrize("label", sorted(PLURAL_CASES))
def test_plural_secret_key_containers_redacted(label):
    """A secret under a plural key must be masked by redact_json_text and
    by every path that wraps it (telegram bridge)."""
    from ai_team.secret_scan import redact_json_text
    from ai_team.telegram_model_bridge import _redact_text

    text = PLURAL_CASES[label]
    out = redact_json_text(text)
    assert PLURAL_SECRET not in out, f"leak in redact_json_text [{label}]"
    assert "[REDACTED]" in out, f"no redaction marker in redact_json_text [{label}]"
    bridge_out = _redact_text(text)
    assert PLURAL_SECRET not in bridge_out, f"leak in telegram bridge [{label}]"


PLURAL_BENIGN = {
    "tokens count": '{"tokens": 123}',
    "total_tokens count": '{"usage": {"total_tokens": 123}}',
    "tokens bool": '{"tokens": true}',
    "empty list": '{"tokens": []}',
    "empty string": '{"tokens": ""}',
}


@pytest.mark.parametrize("label", sorted(PLURAL_BENIGN))
def test_plural_key_counts_and_empty_values_untouched(label):
    """No false positives: numbers/bools/empty containers under a plural key
    are counts/flags, not secrets, and must stay byte-for-byte."""
    from ai_team.secret_scan import redact_json_text

    text = PLURAL_BENIGN[label]
    assert redact_json_text(text) == text, f"over-redaction [{label}]"