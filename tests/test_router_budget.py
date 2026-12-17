import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.router_budget import (
    MAX_DAILY_REQUESTS, MAX_DAILY_TOKENS, RouterBudgetError,
    reserve_router_budget, router_budget_status, settle_router_budget,
)


class RouterBudgetTests(unittest.TestCase):
    def test_reserve_and_settle_actual_usage(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            ticket = reserve_router_budget(100, 50, 2)
            self.assertEqual(ticket["reserved_tokens"], 300)
            status = router_budget_status()
            self.assertIn("Попытки: 2/", status)
            self.assertIn("токенов: 300/", status)
            settle_router_budget(ticket, 120, 1)
            status = router_budget_status()
            self.assertIn("Попытки: 1/", status)
            self.assertIn("токенов: 120/", status)

    def test_failed_request_keeps_conservative_reservation(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            reserve_router_budget(100, 50, 1)
            # No settle means a failed/interrupted provider request remains charged.
            status = router_budget_status()
            self.assertIn("Попытки: 1/", status)
            self.assertIn("токенов: 150/", status)

    def test_daily_request_budget_blocks_before_external_call(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            for _ in range(MAX_DAILY_REQUESTS):
                reserve_router_budget(1, 1, 1)
            with self.assertRaises(RouterBudgetError):
                reserve_router_budget(1, 1, 1)

    def test_daily_token_budget_blocks_before_external_call(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            with self.assertRaises(RouterBudgetError):
                reserve_router_budget(MAX_DAILY_TOKENS, 1, 1)
            self.assertIn("0/", router_budget_status())

    def test_permissions_are_private(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            reserve_router_budget(1, 1, 1)
            base = Path(td) / "ai-team"
            self.assertEqual(base.stat().st_mode & 0o777, 0o700)
            self.assertEqual((base / "ai-team-router-budget.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual((base / "ai-team-router-budget.lock").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
