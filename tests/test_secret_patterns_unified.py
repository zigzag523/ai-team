"""Единый источник secret-паттернов: secret_scan — канон для guardrails.

Регрессия на реальный дефект: в репозитории жили три копии списка
паттернов и разошлись — runtime_monitor.redact не прятал PEM/AKIA,
router_patch не ловил xox-токены. Все guardrails теперь используют
ai_team.secret_scan.SECRET_PATTERNS.
"""
from __future__ import annotations

import json
import unittest

from ai_team.router_patch import _secret_like
from ai_team.runtime_monitor import redact, _SECRET_PATTERNS as runtime_patterns
from ai_team.secret_scan import (
    SECRET_PATTERNS,
    contains_secret_like_text,
    contains_secret_in_payload,
    redact_json_text,
)
import ai_team.router_patch as router_patch_module


class UnifiedSecretPatternsTests(unittest.TestCase):
    def test_consumers_use_canonical_patterns(self):
        self.assertIs(runtime_patterns, SECRET_PATTERNS)
        self.assertIs(router_patch_module._SECRET_PATTERNS, SECRET_PATTERNS)

    def test_consumers_use_shared_detector(self):
        # #165: every redaction path must consult the shared key-aware detector,
        # not only the raw pattern tuple.
        self.assertIs(router_patch_module.contains_secret_like_text, contains_secret_like_text)
        import ai_team.project_memory as project_memory
        import ai_team.task_store as task_store
        import ai_team.acceptance as acceptance
        import ai_team.runtime_monitor as runtime_monitor

        for module in (project_memory, task_store, acceptance, runtime_monitor):
            self.assertIs(module.contains_secret_like_text, contains_secret_like_text)

    def test_canonical_covers_previously_missing_shapes(self):
        # Недостающие раньше формы из локальных копий:
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
        self.assertTrue(contains_secret_like_text(pem))          # было только в router_patch
        self.assertTrue(contains_secret_like_text("AKIA1234567890ABCDEF"))  # не было в runtime_monitor
        self.assertTrue(contains_secret_like_text("xoxb-1234567890-abcdef1234567890-abcdef"))  # не было в router_patch
        self.assertTrue(contains_secret_like_text("PLAYEROK_TOKEN=abcdefghijklmnop"))  # сохранено из router_patch

    def test_canonical_covers_bare_telegram_bot_token(self):
        # P0: a bare Telegram bot token (no key name) must be caught by the
        # canonical detector — runtime logs, supervisor scans and persistence
        # rely on it; the report had a local duplicate pattern only (#276).
        token = "123456789:AA" + "b" * 34  # synthetic, not a real token
        self.assertTrue(contains_secret_like_text(token))
        self.assertTrue(contains_secret_in_payload(token))
        self.assertTrue(
            contains_secret_in_payload({"note": "job state", "value": token})
        )
        self.assertTrue(contains_secret_in_payload([token]))
        self.assertTrue(
            contains_secret_in_payload({"meta": {"trace": token}})
        )

    def test_canonical_telegram_pattern_keeps_plain_numbers(self):
        # No false positives on timestamps/version strings with a colon.
        self.assertFalse(contains_secret_like_text("commit 1:20240101T000000Z"))
        self.assertFalse(contains_secret_like_text("version 2024:0101"))

    def test_canonical_covers_bare_gitlab_stripe_and_jwt(self):
        # Same rationale as the bare Telegram token (#276): provider credentials
        # with no key name must be caught by the canonical detector used by
        # runtime logs, supervisor scans and persistence (#251 follow-up).
        tokens = (
            "glpat-" + "a" * 20,  # GitLab personal access token
            "sk_live_" + "a" * 24,  # Stripe live secret key
            "eyJhbGciOiJIUzI1NiJ9." + "a" * 40 + "." + "b" * 40,  # JWT
        )
        for token in tokens:
            self.assertTrue(contains_secret_like_text(token), token)
            self.assertTrue(contains_secret_in_payload(token))
            hidden = redact({"note": "job state", "value": token})
            self.assertNotIn(token, json.dumps(hidden, ensure_ascii=False))
            self.assertNotIn(
                token, redact_json_text(json.dumps({"note": token}))
            )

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


if __name__ == "__main__":
    unittest.main()
