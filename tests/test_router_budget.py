import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.router_budget import (
    RouterBudgetError, reserve_router_budget, router_budget_status, settle_router_budget,
)


class RouterBudgetTests(unittest.TestCase):
    def test_large_reservation_is_allowed_by_default(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            ticket = reserve_router_budget(30_000, 1_400, 2)
            self.assertEqual(ticket["reserved_tokens"], 62_800)
            status = router_budget_status()
            self.assertIn("Попытки: 2/без лимита", status)
            self.assertIn("токенов: 62800/без лимита", status)

    def test_reserve_and_settle_actual_usage(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            ticket = reserve_router_budget(100, 50, 2)
            self.assertEqual(ticket["reserved_tokens"], 300)
            status = router_budget_status()
            self.assertIn("Попытки: 2/без лимита", status)
            self.assertIn("токенов: 300/без лимита", status)
            settle_router_budget(ticket, 120, 1)
            status = router_budget_status()
            self.assertIn("Попытки: 1/без лимита", status)
            self.assertIn("токенов: 120/без лимита", status)

    def test_failed_request_keeps_conservative_reservation(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            reserve_router_budget(100, 50, 1)
            # No settle means a failed/interrupted provider request remains charged.
            status = router_budget_status()
            self.assertIn("Попытки: 1/без лимита", status)
            self.assertIn("токенов: 150/без лимита", status)

    def test_configured_request_limit_blocks_before_external_call(self):
        env = {
            "XDG_STATE_HOME": "",
            "AI_TEAM_ROUTER_MAX_DAILY_REQUESTS": "2",
            "AI_TEAM_ROUTER_MAX_DAILY_TOKENS": "0",
        }
        with tempfile.TemporaryDirectory() as td:
            env["XDG_STATE_HOME"] = td
            with patch.dict(os.environ, env):
                reserve_router_budget(1, 1, 2)
                with self.assertRaisesRegex(RouterBudgetError, "2 попыток"):
                    reserve_router_budget(1, 1, 1)
                self.assertIn("Попытки: 2/2", router_budget_status())

    def test_configured_token_limit_blocks_before_external_call(self):
        env = {
            "XDG_STATE_HOME": "",
            "AI_TEAM_ROUTER_MAX_DAILY_REQUESTS": "0",
            "AI_TEAM_ROUTER_MAX_DAILY_TOKENS": "100",
        }
        with tempfile.TemporaryDirectory() as td:
            env["XDG_STATE_HOME"] = td
            with patch.dict(os.environ, env):
                reserve_router_budget(50, 50, 1)
                with self.assertRaisesRegex(RouterBudgetError, "100 токенов"):
                    reserve_router_budget(1, 1, 1)
                self.assertIn("токенов: 100/100", router_budget_status())

    def test_invalid_limit_fails_closed(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "XDG_STATE_HOME": td,
            "AI_TEAM_ROUTER_MAX_DAILY_TOKENS": "-1",
        }):
            with self.assertRaisesRegex(RouterBudgetError, "целым числом"):
                reserve_router_budget(1, 1, 1)

    def test_permissions_are_private(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            reserve_router_budget(1, 1, 1)
            base = Path(td) / "ai-team"
            self.assertEqual(base.stat().st_mode & 0o777, 0o700)
            self.assertEqual((base / "ai-team-router-budget.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual((base / "ai-team-router-budget.lock").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
