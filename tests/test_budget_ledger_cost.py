import tempfile
import unittest
from pathlib import Path

from llm_router import BudgetLedger


LIMITS = {"daily_request_limit": 1000, "daily_token_limit": 1_000_000}


class BudgetLedgerCostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = BudgetLedger(Path(self.tmp.name) / "usage.json")

    def test_known_cost_with_unknown_tokens_is_booked_and_tokens_stay_reserved(self):
        reservation = self.ledger.reserve(
            500, LIMITS, provider="openrouter", model="openai/gpt-4o-mini",
            cost_estimate_usd=0.02,
        )
        self.ledger.settle(
            reservation, None, "error",
            error_category="timeout", actual_cost_usd=0.01,
        )
        summary = self.ledger.summary()
        self.assertAlmostEqual(summary["used_cost_usd"], 0.01)
        # Token usage is unknown, so the reservation stays charged.
        self.assertEqual(summary["reserved_tokens"], 500)
        self.assertEqual(summary["used_tokens"], 0)

    def test_unknown_token_usage_still_blocks_the_token_limit(self):
        limited = {"daily_request_limit": 1000, "daily_token_limit": 500}
        reservation = self.ledger.reserve(500, limited, cost_estimate_usd=0.02)
        self.ledger.settle(reservation, None, "error", actual_cost_usd=0.01)
        with self.assertRaises(RuntimeError):
            self.ledger.reserve(1, limited)

    def test_duplicate_settle_does_not_double_count(self):
        reservation = self.ledger.reserve(500, LIMITS, cost_estimate_usd=0.02)
        self.ledger.settle(reservation, 700, "success", actual_cost_usd=0.01)
        self.ledger.settle(reservation, 999999, "success", actual_cost_usd=5.0)
        summary = self.ledger.summary()
        self.assertEqual(summary["used_tokens"], 700)
        self.assertAlmostEqual(summary["used_cost_usd"], 0.01)
        self.assertEqual(summary["reserved_tokens"], 0)

    def test_release_after_settle_is_noop(self):
        reservation = self.ledger.reserve(500, LIMITS, cost_estimate_usd=0.02)
        self.ledger.settle(reservation, 700, "success", actual_cost_usd=0.01)
        self.ledger.release(reservation, "not_sent")
        summary = self.ledger.summary()
        self.assertEqual(summary["used_tokens"], 700)
        self.assertEqual(summary["reserved_tokens"], 0)
        self.assertAlmostEqual(summary["used_cost_usd"], 0.01)


if __name__ == "__main__":
    unittest.main()