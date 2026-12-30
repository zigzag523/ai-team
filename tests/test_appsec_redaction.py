"""Regression tests for BH-21 residual delta (#145).

Covers whitespace/quoted passphrases, JSON-quoted keys and nested dict/list
key/value pairs that the generic assignment patterns missed. Fixtures are
synthetic; no real credentials are used.
"""
from __future__ import annotations

import json
import unittest

from ai_team.project_intelligence import _redact_secrets as pi_redact
from ai_team.runtime_monitor import _redact_string as runtime_redact
from ai_team.secret_scan import (
    contains_secret_in_payload,
    contains_secret_like_text,
    redact_json_text,
)
from ai_team.telegram_controller import _redact_secrets as telegram_redact


class SecretScanResidualDeltaTests(unittest.TestCase):
    def test_whitespace_and_quoted_passphrases(self):
        cases = {
            "password: my pass phrase",
            "PASSWORD: correct horse battery staple",
            'api_key: "super secret value"',
            "client_secret: correct horse battery staple",
        }
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(contains_secret_like_text(text))

    def test_bare_token_key_with_separated_value(self):
        self.assertTrue(contains_secret_like_text("token: a b c d e f"))

    def test_quoted_token_value(self):
        self.assertTrue(
            contains_secret_like_text('access_token="abcdefghijklmnopqrstuvwxyz"')
        )

    def test_raw_json_quoted_key(self):
        self.assertTrue(
            contains_secret_like_text('{"api_key": "super secret value"}')
        )

    def test_dict_key_value_pair(self):
        self.assertTrue(
            contains_secret_in_payload({"api_key": "super secret value"})
        )

    def test_dict_plain_value_under_secret_key(self):
        self.assertTrue(
            contains_secret_in_payload({"api_key": "supersecretvalue123"})
        )

    def test_nested_list(self):
        self.assertTrue(
            contains_secret_in_payload({"value": ["password: my pass phrase"]})
        )

    def test_nested_dict(self):
        self.assertTrue(
            contains_secret_in_payload({"outer": {"api_key": "super secret value"}})
        )

    def test_benign_prose_and_code(self):
        for text in (
            "password reset instructions for the token expires soon",
            "tokenizer: 12345678901234567890",
            "def add(a, b):\n    return a + b",
        ):
            with self.subTest(text=text):
                self.assertFalse(contains_secret_like_text(text))

    def test_benign_payloads(self):
        self.assertFalse(contains_secret_in_payload(None))
        self.assertFalse(contains_secret_in_payload({"count": 42}))
        self.assertFalse(contains_secret_in_payload({"api_key": "***"}))
        self.assertFalse(
            contains_secret_in_payload(
                {"note": "password reset instructions for the token expires soon"}
            )
        )
        self.assertFalse(
            contains_secret_in_payload({"tokenizer": "12345678901234567890"})
        )


class SecretScanEdgeGapTests(unittest.TestCase):
    """#164 residuals after #155: long values, containers, false positives."""

    def test_long_quoted_and_unquoted_secrets_are_not_rejected(self):
        long_secret = "a" * 257
        self.assertTrue(contains_secret_like_text('api_key: "' + long_secret + '"'))
        self.assertTrue(contains_secret_in_payload({"api_key": long_secret}))
        longer = "b" * 300
        self.assertTrue(contains_secret_like_text('{"api_key": "' + longer + '"}'))

    def test_containers_under_secret_key_keep_key_context(self):
        for value in (["super secret value"], {"x": "super secret value"},
                      ("super secret value",), b"super secret value",
                      bytearray(b"super secret value")):
            with self.subTest(kind=type(value).__name__):
                self.assertTrue(contains_secret_in_payload({"api_key": value}))

    def test_empty_container_under_secret_key_is_not_secret(self):
        self.assertFalse(contains_secret_in_payload({"api_key": []}))

    def test_value_never_crosses_line_break(self):
        self.assertFalse(contains_secret_like_text("api_key: x\nsee the docs"))

    def test_left_boundary_requires_separator(self):
        self.assertFalse(contains_secret_like_text("mytoken: super secret value"))

    def test_known_conservative_bare_token_fp_is_documented(self):
        # Accepted in #164: bare "token:" key + unquoted phrase stays fail-closed.
        self.assertTrue(contains_secret_like_text("token: the quick brown fox jumps"))

    def test_prefixed_key_names_still_match(self):
        self.assertTrue(contains_secret_like_text("openai_api_key: super secret value"))
        self.assertTrue(contains_secret_like_text("client_secret: correct horse battery staple"))


class JsonContainerRedactionTests(unittest.TestCase):
    """S-2: JSON strings with secrets inside containers (list/dict/nested)."""

    REDACTORS = {
        "runtime_monitor": runtime_redact,
        "telegram_controller": telegram_redact,
        "project_intelligence": pi_redact,
    }

    def _assert_masked(self, text: str, redactor_name: str) -> None:
        redact = self.REDACTORS[redactor_name]
        out = redact(text)
        self.assertNotIn("super secret value here", out, redactor_name)
        self.assertNotEqual(out, text, redactor_name)
        # Fail-closed redactors may hide the entire diagnostic instead of
        # re-serializing JSON; a hidden marker is acceptable, valid JSON is better.
        try:
            json.loads(out)
        except json.JSONDecodeError:
            self.assertIn("скрыт", out, redactor_name)

    def test_container_secrets_masked_in_all_redactors(self):
        cases = [
            '{"api_key": ["super secret value here"]}',
            '{"api_key": {"v": "super secret value here"}}',
            '{"meta": {"api_key": ["super secret value here"]}}',
            '{"api_key": ["super secret value here"], "count": 42}',
        ]
        for text in cases:
            for redactor_name in self.REDACTORS:
                with self.subTest(redactor=redactor_name, case=text[:24]):
                    self._assert_masked(text, redactor_name)

    def test_plain_json_masked_in_project_intelligence(self):
        text = '{"api_key": "super secret value here"}'
        out = pi_redact(text)
        self.assertNotIn("super secret value here", out)
        self.assertNotEqual(out, text)

    def test_non_json_secret_still_masked(self):
        text = 'api_key: super secret value here'
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                self.assertNotIn("super secret value here", self.REDACTORS[redactor_name](text))

    def test_benign_json_unchanged(self):
        text = '{"count": 42, "note": "hello world", "tokenizer": "12345678901234567890"}'
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                self.assertEqual(self.REDACTORS[redactor_name](text), text)

    def test_empty_container_under_secret_key_not_masked(self):
        text = '{"api_key": []}'
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                self.assertEqual(self.REDACTORS[redactor_name](text), text)

    def test_embedded_json_masked_in_all_redactors(self):
        cases = [
            'task done: {"api_key": ["super secret value here"]} ok',
            '\ufeff{"api_key": {"v": "super secret value here"}} trailing',
            '{"count": 1} {"api_key": ["super secret value here"]} tail',
            'prefix {"meta": {"api_key": ["super secret value here"]}} suffix',
            'log {"note": "sk-abcdefghijklmnopqrstuvwxyz"} end',
            'log {"note": "password: my secret pass phrase"} end',
        ]
        for text in cases:
            for redactor_name in self.REDACTORS:
                with self.subTest(redactor=redactor_name, case=text[:32]):
                    out = self.REDACTORS[redactor_name](text)
                    self.assertNotIn("super secret value here", out, redactor_name)
                    self.assertNotEqual(out, text, redactor_name)

    def test_embedded_json_keeps_surrounding_text(self):
        text = 'task done: {"api_key": ["super secret value here"]} ok'
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                out = self.REDACTORS[redactor_name](text)
                self.assertIn("task done:", out)
                self.assertIn(" ok", out)

    def test_embedded_benign_json_unchanged(self):
        text = 'note: {"count": 42, "note": "hello world"} ok'
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                self.assertEqual(self.REDACTORS[redactor_name](text), text)

    def test_short_value_under_secret_key_masked(self):
        # #251 note: any non-empty value under a secret key is masked,
        # including short placeholders such as "***" (previously leaked).
        text = '{"api_key": "***"}'
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                out = self.REDACTORS[redactor_name](text)
                self.assertNotEqual(out, text, redactor_name)
                self.assertNotIn("***", out, redactor_name)
                try:
                    json.loads(out)
                except json.JSONDecodeError:
                    self.assertIn("скрыт", out, redactor_name)

    def test_deep_nesting_fails_closed_without_crash(self):
        secret = "super secret value here"
        deep = '{"k": ' + "[" * 600 + json.dumps(secret) + "]" * 600 + "}"
        for redactor_name in self.REDACTORS:
            with self.subTest(redactor=redactor_name):
                out = self.REDACTORS[redactor_name](deep)
                self.assertNotIn(secret, out, redactor_name)
                self.assertNotEqual(out, deep, redactor_name)

    def test_secret_in_json_key_masked(self):
        # #251 S-2 follow-up: a secret-shaped key leaks when kept verbatim.
        secret = "sk-live-abcdefghijklmnopqrstuvwxyz123456"
        cases = [
            '{"' + secret + '": "benign value", "ok": 1}',
            '{"meta": {"' + secret + '": "benign"}}',
            '{"items": [{"' + secret + '": "x"}, {"ok": 1}]}',
            'task done: {"' + secret + '": "x"} ok',
        ]
        for text in cases:
            for redactor_name in self.REDACTORS:
                with self.subTest(redactor=redactor_name, case=text[:24]):
                    out = self.REDACTORS[redactor_name](text)
                    self.assertNotIn(secret, out, redactor_name)
                    self.assertNotEqual(out, text, redactor_name)
                    if text.startswith("task done:"):
                        self.assertIn("task done:", out, redactor_name)
                        self.assertIn(" ok", out, redactor_name)
                    else:
                        try:
                            json.loads(out)
                        except json.JSONDecodeError:
                            self.assertIn("скрыт", out, redactor_name)

    def test_redact_json_text_masks_secret_key(self):
        secret = "sk-live-abcdefghijklmnopqrstuvwxyz123456"
        out = redact_json_text('{"' + secret + '": "x"}')
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED]", out)

    def test_redact_json_text_embedded_and_deep(self):
        self.assertEqual(
            redact_json_text('x {"api_key": ["super secret value here"]} y'),
            'x {"api_key": "[REDACTED]"} y',
        )
        deep = '{"api_key": ' + "[" * 600 + '"x"' + "]" * 600 + "}"
        # Fail-closed: the whole deep value under the secret key is masked.
        self.assertEqual(redact_json_text(deep), '{"api_key": "[REDACTED]"}')


if __name__ == "__main__":
    unittest.main()
