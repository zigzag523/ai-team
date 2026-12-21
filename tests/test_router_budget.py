import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ai_team.router_budget import (
    MAX_DAILY_REQUESTS, MAX_DAILY_TOKENS, MAX_FINALIZED_IDS_PER_DAY,
    RouterBudgetError, release_router_budget, reserve_router_budget,
    router_budget_status, settle_router_budget,
)

TEAM_ROOT = Path(__file__).resolve().parents[1]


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

    def test_release_on_missing_day_record_creates_tombstone_and_frees_lock(self):
        _write_budget({"schema_version": 1, "days": {}})
        ticket = self._ticket(day="2000-01-01")
        # Must not raise, must persist a zero-counter tombstone carrying the
        # finalized id (not silently forget the release), and must not
        # leave the lock held.
        release_router_budget(ticket)
        self.assertEqual(_read_budget(), {"schema_version": 1, "days": {
            "2000-01-01": {"requests": 0, "tokens": 0,
                           "finalized_ids": ["42-123456789"]}}})
        self.assertTrue(ticket.get("adjusted"))
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_release_on_non_dict_day_record_raises_and_preserves_file_bytes(self):
        original = {"schema_version": 1, "days": {self.day: "corrupt-not-a-dict"}}
        _write_budget(original)
        before = self.data_path.read_bytes()
        ticket = self._ticket()
        # Fail closed: no successful release, no silent repair/overwrite.
        with self.assertRaises(RouterBudgetError):
            release_router_budget(ticket)
        self.assertIsNot(ticket.get("adjusted"), True)
        self.assertEqual(self.data_path.read_bytes(), before)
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
        # First release persists the tombstone; repeats are no-ops.
        self.assertEqual(_read_budget(), {"schema_version": 1, "days": {
            self.day: {"requests": 0, "tokens": 0,
                       "finalized_ids": ["42-123456789"]}}})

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


class TerminalIdempotenceTests(unittest.TestCase):
    """One ticket -> exactly one terminal transition, in any process.

    Covers every reserve/settle/release combination with the same object,
    copies of it, concurrent processes/threads, a fresh process (restart),
    corrupted persisted state and the legacy ``released_ids`` format. Every
    test asserts the concrete persisted JSON, not just absence of errors.
    """

    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)
        self._env = patch.dict(os.environ, {
            "XDG_STATE_HOME": self.td,
            "TZ": "UTC",
        }, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        from datetime import datetime, timezone
        self.day = datetime.now(timezone.utc).date().isoformat()
        self.lock_path = _budget_paths()[1]

    def _record(self) -> dict:
        return _read_budget()["days"][self.day]

    def _assert_lock_free(self):
        self.assertTrue(_second_process_can_lock(self.lock_path),
                        "flock leaked (second process cannot lock)")

    def _finalizer_cmd(self, mode: str, ticket_path: Path, barrier: Path) -> list[str]:
        code = (
            "import json, os, sys, time\n"
            "barrier = sys.argv[3]\n"
            "if barrier != '-':\n"
            "    deadline = time.time() + 60\n"
            "    while not os.path.exists(barrier):\n"
            "        if time.time() > deadline: sys.exit(3)\n"
            "        time.sleep(0.01)\n"
            "from ai_team.router_budget import release_router_budget, settle_router_budget\n"
            "ticket = json.loads(open(sys.argv[2], encoding='utf-8').read())\n"
            "mode = sys.argv[1]\n"
            "if mode == 'settle':\n"
            "    settle_router_budget(ticket, 5, 1)\n"
            "elif mode == 'settle_none':\n"
            "    settle_router_budget(ticket, None, 1)\n"
            "elif mode == 'release':\n"
            "    release_router_budget(ticket)\n"
            "else:\n"
            "    sys.exit(4)\n"
        )
        return [sys.executable, "-c", code, mode, str(ticket_path), str(barrier)]

    def _finalizer_env(self) -> dict:
        env = dict(os.environ)
        env["XDG_STATE_HOME"] = self.td
        env["PYTHONPATH"] = str(TEAM_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        return env

    def _run_finalizer(self, mode: str, ticket: dict, barrier: str = "-") -> subprocess.CompletedProcess:
        ticket_path = Path(self.td) / "ticket.json"
        ticket_path.write_text(json.dumps(ticket), encoding="utf-8")
        return subprocess.run(
            self._finalizer_cmd(mode, ticket_path, Path(barrier)),
            cwd=str(TEAM_ROOT), env=self._finalizer_env(),
            capture_output=True, text=True, timeout=90,
        )

    # -- same object / copies, in-process ---------------------------------

    def test_double_settle_same_object_changes_counters_once(self):
        ticket = reserve_router_budget(100, 50, 2)  # requests=2, tokens=300
        settle_router_budget(ticket, 120, 1)
        after_first = self._record()
        self.assertEqual(after_first["requests"], 1)
        self.assertEqual(after_first["tokens"], 120)
        self.assertEqual(after_first["finalized_ids"], [ticket["ticket_id"]])
        settle_router_budget(ticket, 120, 1)
        settle_router_budget(ticket, 999, 2)
        self.assertEqual(self._record(), after_first)
        self._assert_lock_free()

    def test_double_settle_with_copies_changes_counters_once(self):
        ticket = reserve_router_budget(100, 50, 2)
        copy_before = dict(ticket)
        settle_router_budget(ticket, 120, 1)
        after_first = self._record()
        settle_router_budget(copy_before, 120, 1)
        self.assertEqual(self._record(), after_first)
        # A copy stripped of the in-memory marker (e.g. re-loaded from disk
        # by a restarted process) must still be stopped by finalized_ids.
        reloaded = dict(ticket)
        reloaded.pop("adjusted", None)
        settle_router_budget(reloaded, 1, 1)
        settle_router_budget(dict(copy_before), 300, 2)
        self.assertEqual(self._record(), after_first)
        self.assertEqual(len(self._record()["finalized_ids"]), 1)
        self._assert_lock_free()

    def test_settle_none_then_release_copies_keep_reservation(self):
        ticket = reserve_router_budget(100, 50, 1)  # requests=1, tokens=150
        copy_before = dict(ticket)
        settle_router_budget(ticket, None, 1)
        after_failure = self._record()
        self.assertEqual(after_failure["requests"], 1)
        self.assertEqual(after_failure["tokens"], 150)
        self.assertEqual(after_failure["finalized_ids"], [ticket["ticket_id"]])
        # Release with a pre-settle copy must NOT un-charge the failure.
        release_router_budget(copy_before)
        self.assertEqual(self._record(), after_failure)
        release_router_budget(ticket)
        settle_router_budget(copy_before, 10, 1)
        self.assertEqual(self._record(), after_failure)
        self._assert_lock_free()

    def test_release_then_settle_copies_do_not_reuse_reservation(self):
        ticket = reserve_router_budget(10, 5, 2)  # requests=2, tokens=30
        copy_before = dict(ticket)
        release_router_budget(ticket)
        after_release = self._record()
        self.assertEqual(after_release["requests"], 0)
        self.assertEqual(after_release["tokens"], 0)
        self.assertEqual(after_release["finalized_ids"], [ticket["ticket_id"]])
        settle_router_budget(copy_before, 5, 1)
        settle_router_budget(ticket, 5, 1)
        self.assertEqual(self._record(), after_release)
        self._assert_lock_free()

    def test_settle_then_release_copy_does_not_uncharge(self):
        ticket = reserve_router_budget(10, 5, 2)
        copy_before = dict(ticket)
        settle_router_budget(ticket, 5, 1)  # requests=1, tokens=5
        after_settle = self._record()
        self.assertEqual((after_settle["requests"], after_settle["tokens"]), (1, 5))
        release_router_budget(copy_before)
        release_router_budget(ticket)
        self.assertEqual(self._record(), after_settle)
        self._assert_lock_free()

    def test_repeated_release_with_copies_subtracts_once(self):
        ticket = reserve_router_budget(10, 5, 2)
        release_router_budget(ticket)
        after_first = self._record()
        for _ in range(3):
            release_router_budget(dict(ticket))
            release_router_budget(ticket)
        self.assertEqual(self._record(), after_first)
        self.assertEqual(len(self._record()["finalized_ids"]), 1)

    def test_negative_actual_tokens_finalizes_as_failure(self):
        ticket = reserve_router_budget(100, 50, 1)
        copy_before = dict(ticket)
        settle_router_budget(ticket, -5, 1)
        after = self._record()
        self.assertEqual((after["requests"], after["tokens"]), (1, 150))
        release_router_budget(copy_before)
        settle_router_budget(copy_before, 10, 1)
        self.assertEqual(self._record(), after)

    def test_bad_actual_tokens_raise_without_finalizing(self):
        ticket = reserve_router_budget(10, 10, 1)
        reserved_state = self._record()
        for bad in ["lots", True, float("inf"), float("nan"), 10**400, [5]]:
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(RouterBudgetError):
                    settle_router_budget(ticket, bad, 1)
                self.assertIsNot(ticket.get("adjusted"), True)
                self.assertEqual(self._record(), reserved_state)
        settle_router_budget(ticket, 5, 1)
        self.assertEqual((self._record()["requests"], self._record()["tokens"]), (1, 5))

    def test_ticket_without_id_same_object_idempotence_only(self):
        # Hand-made legacy ticket: no ticket_id -> same-object marker only.
        # Cross-copy dedupe without a persistent id is impossible and is
        # explicitly not promised (see module docstring); the production
        # reserve() always issues a ticket_id.
        reserve_router_budget(10, 5, 2)  # requests=2, tokens=30 for today
        forged = {"day": self.day, "reserved_tokens": 30,
                  "per_attempt_tokens": 15, "reserved_attempts": 2}
        settle_router_budget(forged, 5, 1)
        after_first = self._record()
        self.assertEqual((after_first["requests"], after_first["tokens"]), (1, 5))
        settle_router_budget(forged, 5, 1)
        release_router_budget(forged)
        self.assertEqual(self._record(), after_first)

    def test_settle_none_missing_day_record_creates_finalized_stub(self):
        _write_budget({"schema_version": 1, "days": {}})
        ticket = {"day": self.day, "ticket_id": "stub-1",
                  "reserved_tokens": 15, "per_attempt_tokens": 15,
                  "reserved_attempts": 1}
        settle_router_budget(ticket, None, 1)
        stub = self._record()
        self.assertEqual(stub["requests"], 0)
        self.assertEqual(stub["tokens"], 0)
        self.assertEqual(stub["finalized_ids"], ["stub-1"])
        # A new reservation under the same day must not be subtractable by
        # the stale finalized ticket.
        reserve_router_budget(10, 5, 1)
        release_router_budget(dict(ticket))
        settle_router_budget(dict(ticket), 1, 1)
        record = self._record()
        self.assertEqual((record["requests"], record["tokens"]), (1, 15))
        self._assert_lock_free()

    def test_release_missing_record_replay_cannot_subtract_later_reservation(self):
        # Regression: release with a vanished day record used to return
        # without persisting anything, so a copied stale ticket could later
        # subtract a NEW reservation created under the same UTC day.
        ticket_a = reserve_router_budget(10, 5, 2)  # requests=2, tokens=30
        stale_a = dict(ticket_a)  # copy taken before any finalization
        # Remove A's day record while preserving the JSON schema.
        payload = _read_budget()
        self.assertIn(self.day, payload["days"])
        del payload["days"][self.day]
        _write_budget(payload)
        # Release with a copy of A: a zero-counter tombstone carrying A's
        # finalized id must be persisted.
        first_copy = dict(ticket_a)
        release_router_budget(first_copy)
        tombstone = self._record()
        self.assertEqual(tombstone["requests"], 0)
        self.assertEqual(tombstone["tokens"], 0)
        self.assertEqual(tombstone["finalized_ids"], [ticket_a["ticket_id"]])
        self.assertTrue(first_copy.get("adjusted"))
        # Reserve B on the same day: the tombstone's finalized id survives.
        ticket_b = reserve_router_budget(100, 50, 2)  # requests=2, tokens=300
        after_b_reserve = self._record()
        self.assertEqual((after_b_reserve["requests"],
                          after_b_reserve["tokens"]), (2, 300))
        self.assertEqual(after_b_reserve["finalized_ids"],
                         [ticket_a["ticket_id"]])
        # Another stale copy of A must never alter B's accounting.
        release_router_budget(dict(stale_a))
        self.assertEqual(self._record(), after_b_reserve)
        settle_router_budget(dict(stale_a), 1, 1)
        self.assertEqual(self._record(), after_b_reserve)
        # Settle B: its accounting is exact and complete.
        settle_router_budget(ticket_b, 120, 1)
        record = self._record()
        self.assertEqual((record["requests"], record["tokens"]), (1, 120))
        self.assertEqual(record["finalized_ids"],
                         [ticket_a["ticket_id"], ticket_b["ticket_id"]])
        self.assertGreaterEqual(record["requests"], 0)
        self.assertGreaterEqual(record["tokens"], 0)
        # Stale A still cannot touch the settled B accounting.
        release_router_budget(dict(stale_a))
        self.assertEqual(self._record(), record)
        self._assert_lock_free()

    def test_release_non_dict_day_record_raises_preserves_bytes_and_frees_lock(self):
        # Fail closed: a present-but-non-dictionary day record (including an
        # explicit JSON null) raises, is never silently repaired or
        # overwritten, the ticket is not reported released, and a second
        # process can take the flock immediately afterwards.
        for bad in ["corrupt-not-a-dict", 42, ["not", "a", "dict"], None, True]:
            with self.subTest(bad=repr(bad)):
                _write_budget({"schema_version": 1, "days": {self.day: bad}})
                before = _budget_paths()[0].read_bytes()
                ticket = {"day": self.day, "ticket_id": "replay-x",
                          "reserved_tokens": 30, "per_attempt_tokens": 15,
                          "reserved_attempts": 2}
                with self.assertRaises(RouterBudgetError):
                    release_router_budget(ticket)
                self.assertIsNot(ticket.get("adjusted"), True)
                self.assertEqual(_budget_paths()[0].read_bytes(), before)
                self.assertTrue(_second_process_can_lock(self.lock_path),
                                f"lock leaked for non-dict record {bad!r}")

    def test_release_missing_record_save_failure_does_not_mark_and_is_retryable(self):
        ticket_a = reserve_router_budget(10, 5, 2)
        payload = _read_budget()
        del payload["days"][self.day]
        _write_budget(payload)
        before = _budget_paths()[0].read_bytes()
        copy_a = dict(ticket_a)
        with patch("ai_team.router_budget.json.dump",
                   side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                release_router_budget(copy_a)
        # Not marked before the persistent save succeeds; file untouched.
        self.assertIsNot(copy_a.get("adjusted"), True)
        self.assertEqual(_budget_paths()[0].read_bytes(), before)
        self._assert_lock_free()
        # Retry persists the tombstone exactly once.
        release_router_budget(copy_a)
        self.assertTrue(copy_a.get("adjusted"))
        tombstone = self._record()
        self.assertEqual((tombstone["requests"], tombstone["tokens"]), (0, 0))
        self.assertEqual(tombstone["finalized_ids"], [ticket_a["ticket_id"]])
        self._assert_lock_free()

    # -- persistence across processes -------------------------------------

    def test_finalize_after_process_restart_is_noop_in_both_directions(self):
        ticket = reserve_router_budget(10, 5, 2)
        fresh_copy = dict(ticket)
        # First finalization happens in a separate (short-lived) process.
        result = self._run_finalizer("settle", fresh_copy)
        self.assertEqual(result.returncode, 0, result.stderr)
        after_settle = self._record()
        self.assertEqual((after_settle["requests"], after_settle["tokens"]), (1, 5))
        self.assertEqual(after_settle["finalized_ids"], [ticket["ticket_id"]])
        # Parent process copy and another fresh process: both no-ops.
        settle_router_budget(fresh_copy, 5, 1)
        release_router_budget(fresh_copy)
        result = self._run_finalizer("settle", fresh_copy)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self._run_finalizer("release", fresh_copy)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._record(), after_settle)
        self._assert_lock_free()

    def test_concurrent_processes_settle_same_ticket_exactly_once(self):
        ticket = reserve_router_budget(10, 5, 2)
        ticket_path = Path(self.td) / "ticket.json"
        ticket_path.write_text(json.dumps(ticket), encoding="utf-8")
        barrier = Path(self.td) / "go"
        procs = [
            subprocess.Popen(
                self._finalizer_cmd("settle", ticket_path, barrier),
                cwd=str(TEAM_ROOT), env=self._finalizer_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(6)
        ]
        barrier.touch()  # release all finalizers at once
        for proc in procs:
            _, stderr = proc.communicate(timeout=90)
            self.assertEqual(proc.returncode, 0, stderr)
        record = self._record()
        self.assertEqual((record["requests"], record["tokens"]), (1, 5))
        self.assertEqual(record["finalized_ids"], [ticket["ticket_id"]])
        self._assert_lock_free()

    def test_concurrent_settle_and_release_exactly_one_terminal_wins(self):
        ticket = reserve_router_budget(10, 5, 2)
        ticket_path = Path(self.td) / "ticket.json"
        ticket_path.write_text(json.dumps(ticket), encoding="utf-8")
        barrier = Path(self.td) / "go"
        modes = ["settle", "release"] * 3
        procs = [
            subprocess.Popen(
                self._finalizer_cmd(mode, ticket_path, barrier),
                cwd=str(TEAM_ROOT), env=self._finalizer_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for mode in modes
        ]
        barrier.touch()
        for proc in procs:
            _, stderr = proc.communicate(timeout=90)
            self.assertEqual(proc.returncode, 0, stderr)
        record = self._record()
        # Exactly one terminal outcome: settled (1/5) XOR released (0/0),
        # never both applied and never neither.
        self.assertIn((record["requests"], record["tokens"]), [(1, 5), (0, 0)])
        self.assertEqual(record["finalized_ids"], [ticket["ticket_id"]])
        self.assertGreaterEqual(record["requests"], 0)
        self.assertGreaterEqual(record["tokens"], 0)
        # And the winner stays winner for later copies.
        settle_router_budget(dict(ticket), 5, 1)
        release_router_budget(dict(ticket))
        self.assertEqual(self._record(), record)
        self._assert_lock_free()

    def test_concurrent_threads_settle_copies_exactly_once(self):
        ticket = reserve_router_budget(10, 5, 2)
        copies = [dict(ticket) for _ in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda c: settle_router_budget(c, 5, 1), copies))
        record = self._record()
        self.assertEqual((record["requests"], record["tokens"]), (1, 5))
        self.assertEqual(record["finalized_ids"], [ticket["ticket_id"]])
        self._assert_lock_free()

    # -- corrupted persisted state / legacy format / caps ------------------

    def test_corrupt_finalized_state_fails_closed_and_frees_lock(self):
        corrupt_payloads = [
            {"requests": 1, "tokens": 15, "finalized_ids": "corrupt"},
            {"requests": 1, "tokens": 15, "finalized_ids": 123},
            {"requests": 1, "tokens": 15, "released_ids": {"x": 1}},
        ]
        ticket = {"day": self.day, "ticket_id": "cap-1",
                  "reserved_tokens": 15, "per_attempt_tokens": 15,
                  "reserved_attempts": 1}
        for record in corrupt_payloads:
            with self.subTest(record=str(record)):
                _write_budget({"schema_version": 1, "days": {self.day: record}})
                before = _budget_paths()[0].read_bytes()
                with self.assertRaises(RouterBudgetError):
                    settle_router_budget(dict(ticket), 5, 1)
                with self.assertRaises(RouterBudgetError):
                    settle_router_budget(dict(ticket), None, 1)
                with self.assertRaises(RouterBudgetError):
                    release_router_budget(dict(ticket))
                self.assertEqual(_budget_paths()[0].read_bytes(), before)
                self._assert_lock_free()

    def test_corrupt_budget_file_fails_closed_and_frees_lock(self):
        data_path, _ = _budget_paths()
        data_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.write_text("{not json", encoding="utf-8")
        before = data_path.read_bytes()
        ticket = {"day": self.day, "ticket_id": "cap-1",
                  "reserved_tokens": 15, "per_attempt_tokens": 15,
                  "reserved_attempts": 1}
        with self.assertRaises(RouterBudgetError):
            settle_router_budget(dict(ticket), None, 1)
        with self.assertRaises(RouterBudgetError):
            settle_router_budget(dict(ticket), 5, 1)
        with self.assertRaises(RouterBudgetError):
            release_router_budget(dict(ticket))
        self.assertEqual(data_path.read_bytes(), before)
        self._assert_lock_free()

    def test_legacy_released_ids_are_honoured(self):
        # Files written by the previous version carry released_ids; a ticket
        # finalized there must stay terminal after reload/migration checks.
        payload = {"schema_version": 1, "days": {self.day: {
            "requests": 1, "tokens": 5, "released_ids": ["legacy-1"]}}}
        _write_budget(payload)
        ticket = {"day": self.day, "ticket_id": "legacy-1",
                  "reserved_tokens": 30, "per_attempt_tokens": 15,
                  "reserved_attempts": 2}
        settle_router_budget(dict(ticket), 5, 1)
        release_router_budget(dict(ticket))
        settle_router_budget(dict(ticket), None, 1)
        self.assertEqual(_read_budget(), payload)
        self._assert_lock_free()

    def test_finalized_cap_fails_closed_without_truncation(self):
        ids = [f"id-{i}" for i in range(MAX_FINALIZED_IDS_PER_DAY)]
        payload = {"schema_version": 1, "days": {self.day: {
            "requests": 1, "tokens": 5, "finalized_ids": ids}}}
        _write_budget(payload)
        new_ticket = {"day": self.day, "ticket_id": "brand-new-id",
                      "reserved_tokens": 15, "per_attempt_tokens": 15,
                      "reserved_attempts": 1}
        with self.assertRaises(RouterBudgetError):
            settle_router_budget(dict(new_ticket), 5, 1)
        with self.assertRaises(RouterBudgetError):
            release_router_budget(dict(new_ticket))
        self.assertEqual(_read_budget(), payload)
        self._assert_lock_free()
        # An already-finalized id at cap is still a clean no-op.
        known = dict(new_ticket, ticket_id="id-0")
        settle_router_budget(known, 5, 1)
        self.assertEqual(_read_budget(), payload)

    def test_settle_serialization_failure_is_atomic_and_retryable(self):
        ticket = reserve_router_budget(10, 10, 1)  # requests=1, tokens=20
        reserved_state = self._record()
        with patch("ai_team.router_budget.json.dump",
                   side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                settle_router_budget(ticket, 5, 1)
        # Nothing persisted, ticket not marked, lock free: retry is safe.
        self.assertIsNot(ticket.get("adjusted"), True)
        self.assertEqual(self._record(), reserved_state)
        self._assert_lock_free()
        settle_router_budget(ticket, 5, 1)
        record = self._record()
        self.assertEqual((record["requests"], record["tokens"]), (1, 5))
        self.assertEqual(record["finalized_ids"], [ticket["ticket_id"]])

    def test_no_negative_counters_after_terminal_stale_operations(self):
        ticket = reserve_router_budget(10, 5, 2)
        release_router_budget(ticket)
        for _ in range(3):
            settle_router_budget(dict(ticket), 5, 1)
            release_router_budget(dict(ticket))
            settle_router_budget(dict(ticket), None, 1)
        record = self._record()
        self.assertEqual(record["requests"], 0)
        self.assertEqual(record["tokens"], 0)
        self.assertEqual(record["finalized_ids"], [ticket["ticket_id"]])
        # Give the lock-free check a moment-free second process probe.
        self.assertTrue(_second_process_can_lock(self.lock_path))

    def test_reserve_issued_ticket_ids_are_unique(self):
        _write_budget({"schema_version": 1, "days": {}})
        ids = {reserve_router_budget(1, 1, 1)["ticket_id"] for _ in range(20)}
        self.assertEqual(len(ids), 20)
        for ticket_id in ids:
            self.assertLessEqual(len(ticket_id), 64)


if __name__ == "__main__":
    unittest.main()
