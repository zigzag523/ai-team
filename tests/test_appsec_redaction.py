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
            "api_key=*** secret value'",
            "client_secret=*** secret value",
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


if __name__ == "__main__":
    unittest.main()