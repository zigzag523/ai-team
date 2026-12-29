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