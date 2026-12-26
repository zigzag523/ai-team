"""Regression tests for BH-21 residual delta (#145).

Covers whitespace/quoted passphrases, JSON-quoted keys and nested dict/list
key/value pairs that the generic assignment patterns missed. Fixtures are
synthetic; no real credentials are used.
"""
from __future__ import annotations

import unittest

from ai_team.secret_scan import (
    contains_secret_in_payload,
    contains_secret_like_text,
)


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


if __name__ == "__main__":
    unittest.main()
