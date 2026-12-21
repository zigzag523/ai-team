import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.router_budget import (
    MAX_DAILY_REQUESTS, MAX_DAILY_TOKENS, RouterBudgetError,
    release_router_budget, reserve_router_budget, router_budget_status,
    settle_router_budget,
)


def _budget_paths() -> tuple[Path, Path]:
    base = Path(os.environ["XDG_STATE_HOME"]) / "ai-team"
    base.mkdir(parents=True, exist_ok=True)
    return base / "ai-team-router-budget.json", base / "ai-team-router-budget.lock"


def _write_budget(payload: dict) -> Path:
    path, _ = _budget_paths()
    path.write_text(json.dumps(payload, allow_nan=True), encoding="utf-8")
    return path


def _read_budget() -> dict:
    path, _ = _budget_paths()
    return json.loads(path.read_text(encoding="utf-8"))


def _second_process_can_lock(lock_path: Path) -> bool:
    """True when a separate OS process can take the flock immediately.

    A leaked lock (stream left open with LOCK_EX held) blocks a non-blocking
    acquire even from another process, so this proves full release.
    """
    if not lock_path.exists():
        return True
    code = (
        "import fcntl, os, sys\n"
        "try:\n"
        "    fd = os.open(sys.argv[1], os.O_RDWR)\n"
        "except OSError:\n"
        "    sys.exit(0)\n"
        "try:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except OSError:\n"
        "    sys.exit(1)\n"
        "fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "os.close(fd)\n"
        "sys.exit(0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(lock_path)],
        capture_output=True, timeout=30,
    )
    return result.returncode == 0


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


class StrictStoredCounterValidationTests(unittest.TestCase):
    """Persisted counters must be integers in [0, 10**15] — never coerced."""

    BAD_VALUES = [
        (-1, "negative one"),
        (-10**1000, "huge negative int"),
        (1.5, "float"),
        (float("inf"), "positive infinity"),
        ("5", "numeric string"),
        (True, "bool"),
        (10**15 + 1, "oversized positive"),
        (10**1000, "huge positive int"),
    ]

    def setUp(self):
        self._env = patch.dict(os.environ, {
            "XDG_STATE_HOME": tempfile.mkdtemp(),
            "TZ": "UTC",
        }, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        from datetime import datetime, timezone
        self.day = datetime.now(timezone.utc).date().isoformat()

    def test_bad_requests_value_fails_closed_and_lock_released(self):
        for bad, label in self.BAD_VALUES:
            with self.subTest(bad=label):
                _write_budget({"schema_version": 1,
                               "days": {self.day: {"requests": bad, "tokens": 150}}})
                lock_path = _budget_paths()[1]
                with self.assertRaises(RouterBudgetError):
                    router_budget_status()
                with self.assertRaises(RouterBudgetError):
                    reserve_router_budget(10, 10, 1)
                with self.assertRaises(RouterBudgetError):
                    settle_router_budget(
                        {"day": self.day, "reserved_tokens": 150,
                         "per_attempt_tokens": 10, "reserved_attempts": 2},
                        5, 1)
                with self.assertRaises(RouterBudgetError):
                    release_router_budget(
                        {"day": self.day, "reserved_tokens": 150,
                         "per_attempt_tokens": 10, "reserved_attempts": 2})
                # Original file unchanged, lock free for a second process.
                self.assertEqual(
                    json.loads(_budget_paths()[0].read_text(encoding="utf-8")),
                    {"schema_version": 1,
                     "days": {self.day: {"requests": bad, "tokens": 150}}})
                self.assertTrue(_second_process_can_lock(lock_path),
                                f"lock leaked for {label}")

    def test_bad_tokens_value_fails_closed_and_lock_released(self):
        for bad, label in self.BAD_VALUES:
            with self.subTest(bad=label):
                _write_budget({"schema_version": 1,
                               "days": {self.day: {"requests": 5, "tokens": bad}}})
                lock_path = _budget_paths()[1]
                with self.assertRaises(RouterBudgetError):
                    router_budget_status()
                with self.assertRaises(RouterBudgetError):
                    reserve_router_budget(10, 10, 1)
                with self.assertRaises(RouterBudgetError):
                    release_router_budget(
                        {"day": self.day, "reserved_tokens": 150,
                         "per_attempt_tokens": 10, "reserved_attempts": 2})
                self.assertTrue(_second_process_can_lock(lock_path),
                                f"lock leaked for {label}")

    def test_negative_reserve_arguments_rejected(self):
        for args in [(0, 10, 1), (-1, 10, 1), (10, -1, 1), (10, 10, -1),
                     (-10**1000, 1, 1), (1, 1, -10**1000)]:
            with self.subTest(args=str(args)):
                with self.assertRaises(ValueError):
                    reserve_router_budget(*args)
        # Rejected arguments never create the ledger file.
        self.assertFalse(_budget_paths()[0].exists())

    def test_non_integer_and_oversized_reserve_arguments_rejected(self):
        for args in [(1.5, 1, 1), (1, "5", 1), (1, 1, True), (True, 1, 1),
                     (10**15 + 1, 1, 1), (1, 10**1000, 1),
                     (float("inf"), 1, 1), (None, 1, 1)]:
            with self.subTest(args=str(args)):
                with self.assertRaises(ValueError):
                    reserve_router_budget(*args)
        self.assertFalse(_budget_paths()[0].exists())


class ReleaseLockSafetyTests(unittest.TestCase):
    """release_router_budget() must never leak the flock on any exit path."""

    def setUp(self):
        self._env = patch.dict(os.environ, {
            "XDG_STATE_HOME": tempfile.mkdtemp(),
            "TZ": "UTC",
        }, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        from datetime import datetime, timezone
        self.day = datetime.now(timezone.utc).date().isoformat()
        self.lock_path = _budget_paths()[1]
        self.data_path = _budget_paths()[0]

    def _ticket(self, **overrides):
        ticket = {
            "day": self.day,
            "ticket_id": "42-123456789",
            "reserved_tokens": 150,
            "per_attempt_tokens": 10,
            "reserved_attempts": 2,
        }
        ticket.update(overrides)
        return ticket

    def test_release_on_missing_day_record_frees_lock_and_keeps_file(self):
        original = {"schema_version": 1, "days": {}}
        _write_budget(original)
        # Must not raise, must not leave the lock held.
        release_router_budget(self._ticket(day="2000-01-01"))
        self.assertEqual(_read_budget(), original)
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_release_on_non_dict_day_record_frees_lock_and_keeps_file(self):
        original = {"schema_version": 1, "days": {self.day: "corrupt-not-a-dict"}}
        _write_budget(original)
        release_router_budget(self._ticket())
        self.assertEqual(_read_budget(), original)
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_release_invalid_tickets_rejected_before_lock(self):
        _write_budget({"schema_version": 1, "days": {}})
        bad_tickets = [
            "not-a-dict", None, [], 42,
            {"reserved_tokens": 1},                    # missing day
            {"day": 123, "reserved_tokens": 1},        # non-str day
            self._ticket(reserved_tokens="5"),         # numeric string
            self._ticket(reserved_tokens=1.5),         # float
            self._ticket(reserved_tokens=True),        # bool
            self._ticket(reserved_tokens=-1),          # negative
            self._ticket(reserved_tokens=10**16),      # oversized
            self._ticket(reserved_tokens=-10**1000),   # huge negative
            self._ticket(reserved_attempts=-1),        # negative attempts
        ]
        for ticket in bad_tickets:
            with self.subTest(ticket=str(ticket)):
                with self.assertRaises((ValueError, RouterBudgetError)):
                    release_router_budget(ticket)
                self.assertTrue(_second_process_can_lock(self.lock_path),
                                "lock leaked on invalid ticket")
        self.assertEqual(_read_budget(),
                         {"schema_version": 1, "days": {}})

    def test_release_corrupted_counters_error_and_keep_lock_free(self):
        for bad in [-1, 1.5, "5", True, 10**16, -10**1000, None]:
            with self.subTest(bad=str(bad)):
                original = {"schema_version": 1,
                            "days": {self.day: {"requests": 2, "tokens": bad}}}
                _write_budget(original)
                with self.assertRaises(RouterBudgetError):
                    release_router_budget(self._ticket())
                self.assertEqual(_read_budget(), original)
                self.assertTrue(_second_process_can_lock(self.lock_path),
                                f"lock leaked on corrupted counters {bad!r}")

    def test_release_serialization_failure_keeps_original_and_frees_lock(self):
        _write_budget({"schema_version": 1,
                       "days": {self.day: {"requests": 2, "tokens": 300}}})
        original_bytes = self.data_path.read_bytes()
        with patch("ai_team.router_budget.json.dump",
                   side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                release_router_budget(self._ticket())
        self.assertEqual(self.data_path.read_bytes(), original_bytes)
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_repeated_release_same_ticket_does_not_double_subtract(self):
        ticket = reserve_router_budget(10, 5, 2)   # requests=2, tokens=30
        release_router_budget(ticket)
        after_first = _read_budget()["days"][self.day]
        self.assertEqual(after_first["requests"], 0)
        self.assertEqual(after_first["tokens"], 0)
        # Same object again: idempotent, accounting unchanged.
        release_router_budget(ticket)
        self.assertEqual(_read_budget()["days"][self.day], after_first)
        # Fresh copy of the same ticket (persisted ticket_id dedupe).
        release_router_budget(dict(ticket))
        self.assertEqual(_read_budget()["days"][self.day], after_first)
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_release_after_settle_and_reserve_between_repeats(self):
        first = reserve_router_budget(10, 5, 2)
        settle_router_budget(first, 5, 1)
        settled = _read_budget()["days"][self.day]
        # Release after settle must not un-charge the settled call.
        release_router_budget(first)
        self.assertEqual(_read_budget()["days"][self.day], settled)
        # A new reservation is protected from stale repeat releases: a
        # re-loaded copy (no in-memory marker) is stopped by released_ids.
        second = reserve_router_budget(10, 5, 2)
        current = _read_budget()["days"][self.day]
        stale = dict(first)
        stale.pop("adjusted", None)
        release_router_budget(stale)
        self.assertEqual(_read_budget()["days"][self.day], current)
        release_router_budget(second)
        after = _read_budget()["days"][self.day]
        self.assertEqual(after["requests"], max(0, current["requests"] - 2))
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_missing_day_record_never_leaves_lock_held_even_repeated(self):
        _write_budget({"schema_version": 1, "days": {}})
        for _ in range(3):
            release_router_budget(self._ticket())
            self.assertTrue(_second_process_can_lock(self.lock_path))
        self.assertEqual(_read_budget(), {"schema_version": 1, "days": {}})

    def test_reserve_failure_path_also_frees_lock_for_second_process(self):
        with patch("ai_team.router_budget.MAX_DAILY_TOKENS", 30000):
            with self.assertRaises(RouterBudgetError):
                reserve_router_budget(MAX_DAILY_TOKENS, 1, 1)
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_status_after_corruption_leaves_lock_free_for_reserve(self):
        for bad in ["lots", -1, 1.5, True]:
            with self.subTest(bad=bad):
                _write_budget({"schema_version": 1,
                               "days": {self.day: {"requests": bad, "tokens": bad}}})
                with self.assertRaises(RouterBudgetError):
                    router_budget_status()
                self.assertTrue(_second_process_can_lock(self.lock_path))
                # Same lock file immediately re-acquirable by a full reserve.
                _write_budget({"schema_version": 1, "days": {}})
                ticket = reserve_router_budget(10, 10, 1)
                self.assertEqual(ticket["reserved_tokens"], 20)


if __name__ == "__main__":
    unittest.main()
