"""Regressions for #165: every redaction path uses the shared secret detector.

Synthetic fixtures only; no real credentials. The shared detector catches
key/value shapes with spaced or quoted passphrases that the old local pattern
tuples missed.
"""
from __future__ import annotations

import unittest

from ai_team.acceptance import _find_secret
from ai_team.project_memory import _has_secret
from ai_team.router_patch import _secret_like as router_patch_secret_like
from ai_team.runtime_monitor import redact
from ai_team.secret_scan import contains_secret_like_text
from ai_team.task_store import _secret_like as task_store_secret_like


class SharedDetectorWiringTests(unittest.TestCase):
    FIXTURES = (
        "password: my pass phrase",
        "api_key: super secret value",
        '{"api_key": "super secret value"}',
        "client_secret: correct horse battery staple",
    )

    def test_shared_detector_flags_fixtures(self):
        for text in self.FIXTURES:
            with self.subTest(text=text):
                self.assertTrue(contains_secret_like_text(text))

    def test_project_memory_has_secret_uses_shared_detector(self):
        for text in self.FIXTURES:
            with self.subTest(text=text):
                self.assertTrue(_has_secret(text))

    def test_task_store_secret_like_uses_shared_detector(self):
        for text in self.FIXTURES:
            with self.subTest(text=text):
                self.assertTrue(task_store_secret_like(text))

    def test_router_patch_secret_like_uses_shared_detector(self):
        for text in self.FIXTURES:
            with self.subTest(text=text):
                self.assertTrue(router_patch_secret_like(text))

    def test_acceptance_find_secret_uses_shared_detector(self):
        for text in self.FIXTURES:
            with self.subTest(text=text):
                self.assertIsNotNone(_find_secret(text))

    def test_benign_controls_stay_clean(self):
        benign = (
            "def add(a, b):\n    return a + b",
            "tokenizer: 12345678901234567890",
            "password reset instructions for the token expires soon",
        )
        for text in benign:
            with self.subTest(text=text):
                self.assertFalse(contains_secret_like_text(text))
                self.assertFalse(_has_secret(text))
                self.assertFalse(task_store_secret_like(text))
                self.assertFalse(router_patch_secret_like(text))
                self.assertIsNone(_find_secret(text))


class RuntimeMonitorRedactTests(unittest.TestCase):
    def test_spaced_passphrases_are_redacted_in_strings_and_containers(self):
        secret = "api_key: super secret value"
        self.assertNotIn("super secret value", redact(secret))
        hidden = redact({"note": secret})
        self.assertNotIn("super secret value", hidden["note"])
        nested = redact({"outer": [secret]})
        self.assertNotIn("super secret value", nested["outer"][0])

    def test_tuple_set_and_binary_values_do_not_leak(self):
        cases = (
            ("api_key: super secret value",),
            frozenset({"api_key: super secret value"}),
            b"api_key: super secret value",
            bytearray(b"api_key: super secret value"),
            memoryview(b"api_key: super secret value"),
        )
        for value in cases:
            with self.subTest(kind=type(value).__name__):
                hidden = redact(value)
                self.assertNotIn("super secret value", repr(hidden))

    def test_custom_object_str_is_redacted(self):
        class Leaky:
            def __str__(self):
                return "api_key: super secret value"

            def __repr__(self):
                return "api_key: super secret value"

        self.assertNotIn("super secret value", str(redact(Leaky())))

    def test_benign_log_text_is_preserved(self):
        self.assertEqual(redact("worker heartbeat ok; tokens=12"), "worker heartbeat ok; tokens=12")


if __name__ == "__main__":
    unittest.main()
