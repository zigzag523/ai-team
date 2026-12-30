import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.router_cooldowns import (
    clear_route_cooldown, cooldown_status, mark_route_failed, mark_route_success,
    route_retry_at,
)


class RouterCooldownTests(unittest.TestCase):
    def test_backoff_persists_and_increases_after_repeated_failures(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
             patch("ai_team.router_cooldowns.time.time", return_value=1000):
            first = mark_route_failed("gemini", "flash-free", 429)
            self.assertEqual(first, 1060)
            self.assertEqual(route_retry_at("gemini", "flash-free", now=1059), 1060)
            self.assertIsNone(route_retry_at("gemini", "flash-free", now=1060))
            second = mark_route_failed("gemini", "flash-free", 503)
            self.assertEqual(second, 1120)

    def test_retry_after_extends_cooldown_and_is_bounded_to_one_day(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
             patch("ai_team.router_cooldowns.time.time", return_value=1000):
            retry_at = mark_route_failed("gemini", "flash", 429, retry_after=900)
            self.assertEqual(retry_at, 1900)
            long_retry_at = mark_route_failed(
                "openrouter", "model-a", 503, retry_after=10**9
            )
            self.assertEqual(long_retry_at, 1000 + 24 * 60 * 60)

    def test_retry_after_rejects_invalid_values(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            for value in (-1, float("nan"), float("inf"), True):
                with self.subTest(retry_after=value), self.assertRaises(ValueError):
                    mark_route_failed("gemini", "flash", 429, retry_after=value)

    def test_success_clears_cooldown(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
             patch("ai_team.router_cooldowns.time.time", return_value=1000):
            mark_route_failed("openrouter", "model-a", 429)
            mark_route_success("openrouter", "model-a")
            self.assertIsNone(route_retry_at("openrouter", "model-a", now=1000))

    def test_clear_route_cooldown_removes_entry(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
             patch("ai_team.router_cooldowns.time.time", return_value=1000):
            mark_route_failed("gemini", "flash", 429)
            clear_route_cooldown("gemini", "flash")
            self.assertIsNone(route_retry_at("gemini", "flash", now=1000))

    def test_state_files_use_private_permissions(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
             patch("ai_team.router_cooldowns.time.time", return_value=1000):
            mark_route_failed("gemini", "flash", 429)
            base = Path(td) / "ai-team"
            self.assertEqual(base.stat().st_mode & 0o777, 0o700)
            self.assertEqual((base / "router-cooldowns.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual((base / "router-cooldowns.lock").stat().st_mode & 0o777, 0o600)

    def test_status_shows_only_active_cooldowns(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}), \
             patch("ai_team.router_cooldowns.time.time", return_value=1000):
            mark_route_failed("gemini", "flash", 429)
            rendered = cooldown_status()
            self.assertIn("gemini/flash", rendered)
            self.assertIn("HTTP 429", rendered)

    def test_non_transient_status_is_rejected(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            with self.assertRaises(ValueError):
                mark_route_failed("gemini", "flash", 401)


if __name__ == "__main__":
    unittest.main()
