"""Единый источник secret-паттернов: secret_scan — канон для guardrails.

Регрессия на реальный дефект: в репозитории жили три копии списка
паттернов и разошлись — runtime_monitor.redact не прятал PEM/AKIA,
router_patch не ловил xox-токены. Все guardrails теперь используют
ai_team.secret_scan.SECRET_PATTERNS.
"""
from __future__ import annotations

import unittest

from ai_team.router_patch import _secret_like
from ai_team.runtime_monitor import redact, _SECRET_PATTERNS as runtime_patterns
from ai_team.secret_scan import (
    SECRET_PATTERNS,
    contains_secret_like_text,
    contains_secret_in_payload,
)
import ai_team.router_patch as router_patch_module


class UnifiedSecretPatternsTests(unittest.TestCase):
    def test_consumers_use_canonical_patterns(self):
        self.assertIs(runtime_patterns, SECRET_PATTERNS)
        self.assertIs(router_patch_module._SECRET_PATTERNS, SECRET_PATTERNS)

    def test_canonical_covers_previously_missing_shapes(self):
        # Недостающие раньше формы из локальных копий:
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
        self.assertTrue(contains_secret_like_text(pem))          # было только в router_patch
        self.assertTrue(contains_secret_like_text("AKIA1234567890ABCDEF"))  # не было в runtime_monitor
        self.assertTrue(contains_secret_like_text("xoxb-1234567890-abcdef1234567890-abcdef"))  # не было в router_patch
        self.assertTrue(contains_secret_like_text("PLAYEROK_TOKEN=abcdefghijklmnop"))  # сохранено из router_patch

    def test_redact_hides_value_secrets_in_event_payloads(self):
        hidden = redact({"error": "key=AKIA1234567890ABCDEF and Bearer abcdefghijklmnopqrstuv"})
        self.assertNotIn("AKIA1234567890ABCDEF", hidden["error"])
        self.assertNotIn("abcdefghijklmnopqrstuv", hidden["error"])
        self.assertIn("[секрет скрыт]", hidden["error"])

    def test_router_patch_gate_rejects_xox_and_keeps_plain_text(self):
        self.assertTrue(_secret_like("slack xoxb-1234567890-abcdef1234567890-abcdef token"))
        self.assertFalse(_secret_like("def add(a, b):\n    return a + b"))

    def test_boolean_and_payload_helpers_still_fail_closed(self):
        self.assertTrue(contains_secret_in_payload({"nested": {"token": "sk-abcdefghijklmnop"}}))
        self.assertFalse(contains_secret_in_payload(None))
        self.assertFalse(contains_secret_in_payload({"count": 42}))


def test_spaced_and_quoted_values_are_detected():
    # Regression BH-2026-12-24-21: the old pattern required a single
    # whitespace-free, unquoted value, so passphrases/quoted values leaked.
    cases = (
        "password: my pass phrase",
        "api_key = 'super secret value'",
        'access_token="abcdefghijklmnopqrstuvwxyz"',
        "token: a b c d e f",
        "client_secret = top secret value",
    )
    for text in cases:
        assert contains_secret_like_text(text), text


def test_normal_text_is_not_flagged():
    cases = (
        "Fix user-facing copy",
        "password reset instructions",
        "the token expires soon",
        "tokenizer: 123456789012",
    )
    for text in cases:
        assert not contains_secret_like_text(text), text


if __name__ == "__main__":
    unittest.main()
