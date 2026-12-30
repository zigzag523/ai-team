"""Regression: daily router budget exhaustion raises a dedicated error.

Before the fix, BudgetLedger.reserve raised a plain RuntimeError for exhausted
daily request/token limits; the orchestrator surfaced it as a generic
"Router остановлен (RuntimeError)" pause instead of a quota-specific stop.
"""

from __future__ import annotations

import pytest

import llm_router


def _ledger(tmp_path):
    return llm_router.BudgetLedger(tmp_path / "usage.json")


def test_daily_request_limit_raises_daily_budget_exceeded(tmp_path):
    ledger = _ledger(tmp_path)
    limits = {"daily_request_limit": 1, "daily_token_limit": 0}
    ledger.reserve(100, limits)
    with pytest.raises(llm_router.DailyBudgetExceeded, match="дневной лимит запросов"):
        ledger.reserve(100, limits)


def test_daily_token_limit_raises_daily_budget_exceeded(tmp_path):
    ledger = _ledger(tmp_path)
    limits = {"daily_request_limit": 0, "daily_token_limit": 1000}
    ledger.reserve(1000, limits)
    with pytest.raises(llm_router.DailyBudgetExceeded, match="лимит токенов"):
        ledger.reserve(1000, limits)