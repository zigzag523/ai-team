"""Overflow/parse regression tests for Router, Dispatcher and BudgetLedger.

Confirms the numeric-overflow defect class stays fixed:

- ``float(10**1000)`` raises OverflowError (ints beyond ~1.8e308 have no float
  representation) while huge numeric strings silently become ``inf``;
- ``json.loads`` raises a plain ``ValueError`` (NOT JSONDecodeError) for
  integers longer than CPython's 4300-digit string limit;
- neither may escape raw from cooldown/status/Router/Dispatcher/watch paths
  (raw exceptions were read as "no cooldown" — a bypass — or crashed status
  surfaces), leak an flock, or produce infinite cooldowns;
- BudgetLedger financial fields must fail closed (RuntimeError/ValueError)
  and keep the previous JSON on transaction errors.
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import llm_router
from ai_team import dispatcher as disp_mod
from ai_team import router_budget as rb
from ai_team import router_cooldowns as rc
from ai_team import router_errors as rerr

ORCHESTRATOR_PATH = Path(__file__).resolve().parents[1] / ".codex" / "tools" / "ai_team_orchestrator.py"


def load_orchestrator():
    name = "_test_orchestrator_overflow"
    if name in sys.modules:
        return sys.modules[name]
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, ORCHESTRATOR_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _cooldown_path() -> Path:
    base = Path(os.environ["XDG_STATE_HOME"]) / "ai-team"
    base.mkdir(parents=True, exist_ok=True)
    return base / "router-cooldowns.json"


def _write_cooldown(obj=None, raw: str | None = None) -> Path:
    path = _cooldown_path()
    path.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
    return path


def _flock_is_free(path: Path) -> bool:
    """True when an exclusive flock can be taken: no descriptor leaked a lock."""
    if not path.exists():
        return True
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


class IsolatedStateCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(base / "state"),
            "XDG_CONFIG_HOME": str(base / "config"),
            "HOME": str(base / "home"),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.root = base / "project"
        self.root.mkdir()


class CooldownOverflowTests(IsolatedStateCase):
    def test_huge_int_retry_at_is_inactive_and_status_never_crashes(self) -> None:
        now = time.time()
        for bad in (10**1000, 10**400, float("inf"), float("nan"), 1e20,
                    True, "60", -5, 10**40):
            with self.subTest(retry_at=bad):
                # json.dumps writes NaN/Infinity as non-standard literals
                # (default allow_nan=True), which is exactly the raw corruption
                # this suite must survive reading.
                _write_cooldown({
                    "schema_version": 1,
                    "routes": {"a/b": {"failures": 1, "status": 429,
                                       "retry_at": bad}},
                })
                self.assertIsNone(rc.route_retry_at("a", "b"))
                self.assertNotIn("a/b", rc.cooldown_status())
        # An active, legitimate cooldown still wins alongside corrupt siblings.
        _write_cooldown({
            "schema_version": 1,
            "routes": {
                "a/b": {"failures": 1, "status": 429, "retry_at": 10**1000},
                "c/d": {"failures": 1, "status": 429, "retry_at": now + 30},
            },
        })
        self.assertIsNone(rc.route_retry_at("a", "b"))
        self.assertIsNotNone(rc.route_retry_at("c", "d"))
        status = rc.cooldown_status()
        self.assertIn("c/d", status)
        self.assertNotIn("a/b", status)

    def test_overlong_json_integer_is_router_cooldown_error_and_releases_lock(self) -> None:
        # 5001 digits: json.loads raises plain ValueError (int-string limit).
        _write_cooldown(raw='{"schema_version":1,"routes":{"a/b":{"retry_at":'
                        + "9" * 5001 + "}}}")
        with self.assertRaises(rc.RouterCooldownError):
            rc.route_retry_at("a", "b")
        with self.assertRaises(rc.RouterCooldownError):
            rc.cooldown_status()
        with self.assertRaises(rc.RouterCooldownError):
            rc.mark_route_failed("a", "b", 503)
        lock_path = _cooldown_path().with_suffix(".lock")
        self.assertTrue(_flock_is_free(lock_path), "flock должен быть снят после ValueError")
        # The registry recovers once the file is valid again.
        _write_cooldown({"schema_version": 1, "routes": {}})
        self.assertIsNone(rc.route_retry_at("a", "b"))
        self.assertGreater(rc.mark_route_failed("a", "b", 503), time.time())

    def test_corrupt_routes_object_rejected_without_raw_value_error(self) -> None:
        for raw in (
            '{"schema_version":1,"routes":[1,2]}',
            '{"schema_version":1,"routes":null}',
            '{"schema_version":1}',
            '{"schema_version":1,"routes":',
            'not json at all',
            '["schema_version",1]',
        ):
            with self.subTest(raw=raw[:40]):
                _write_cooldown(raw=raw)
                with self.assertRaises(rc.RouterCooldownError):
                    rc.cooldown_status()
        lock_path = _cooldown_path().with_suffix(".lock")
        self.assertTrue(_flock_is_free(lock_path))

    def test_retry_after_overflow_clamps_and_invalid_inputs_raise_value_error(self) -> None:
        now = time.time()
        for huge in (10**1000, 10**400, 10**12, 10**9):
            with self.subTest(retry_after=huge):
                retry_at = rc.mark_route_failed("a", "b", 429, retry_after=huge)
                self.assertGreaterEqual(retry_at, now)
                self.assertLessEqual(retry_at - now, rc.MAX_BACKOFF_SECONDS + 5)
        for bad in (-10**1000, -1, True, False, "60", "inf", float("nan"),
                    float("inf"), [60], {"s": 60}):
            with self.subTest(retry_after=bad):
                with self.assertRaises(ValueError):
                    rc.mark_route_failed("a", "b", 429, retry_after=bad)

    def test_corrupt_sibling_entry_does_not_block_recording_cooldown(self) -> None:
        # A sibling with Infinity/NaN would make json.dump(allow_nan=False)
        # fail and silently swallow the new cooldown (a marking bypass).
        _write_cooldown(raw=json.dumps({
            "schema_version": 1,
            "routes": {
                "x/y": {"failures": 1, "retry_at": float("inf"), "status": float("nan")},
                "z/w": {"failures": float("nan"), "retry_at": 0},
            },
        }, allow_nan=True))
        retry_at = rc.mark_route_failed("p", "q", 503)
        self.assertGreater(retry_at, time.time())
        stored = json.loads(_cooldown_path().read_text(encoding="utf-8"))
        self.assertIn("p/q", stored["routes"])
        # Non-finite fields were scrubbed so the rewritten JSON is standard.
        for entry in stored["routes"].values():
            for value in entry.values():
                if isinstance(value, float):
                    self.assertTrue(value == value and abs(value) != float("inf"))
        rc.mark_route_success("p", "q")

    def test_weird_now_values_never_raise_from_route_retry_at(self) -> None:
        _write_cooldown({
            "schema_version": 1,
            "routes": {"a/b": {"failures": 1, "status": 429,
                               "retry_at": time.time() + 100}},
        })
        for now in (10**1000, float("nan"), float("inf"), True, "x", [1]):
            with self.subTest(now=now):
                self.assertIsNone(rc.route_retry_at("a", "b", now=now))
        self.assertIsNotNone(rc.route_retry_at("a", "b", now=time.time()))
        self.assertEqual(rc.format_retry_time(10**1000), "некорректное время")


class RouterErrorsOverflowTests(unittest.TestCase):
    def test_to_record_and_str_survive_huge_retry_after(self) -> None:
        errors = (
            rerr.RouterRateLimitError("p", 10**1000),
            rerr.RouterTransientError("p", 503, 10**1000),
        )
        for err in errors:
            with self.subTest(cls=type(err).__name__):
                record = err.to_record()
                self.assertEqual(record["retry_after"], 24 * 60 * 60)
                # str() formats retry_after with :g, which overflows on 10**1000.
                self.assertIsInstance(str(err), str)
                json.dumps(record)  # must stay JSON-serialisable
        # Negative huge ints clamp to 0, NaN/inf stay invalid (None).
        self.assertEqual(
            rerr.RouterRateLimitError("p", -10**1000).to_record()["retry_after"], 0.0)
        self.assertIsNone(
            rerr.RouterRateLimitError("p", float("nan")).to_record()["retry_after"])

    def test_retry_after_of_is_overflow_safe(self) -> None:
        class E:
            pass
        for value, expected in (
            (10**1000, 24 * 60 * 60),
            (10**12, 24 * 60 * 60),
            (-10**1000, None),
            (-1, None),
            (float("inf"), None),
            (float("nan"), None),
            (True, None),
            ("120", None),
        ):
            with self.subTest(value=value):
                exc = E()
                exc.retry_after = value
                self.assertEqual(rerr.retry_after_of(exc), expected)


class BudgetLedgerOverflowTests(IsolatedStateCase):
    def _ledger(self) -> llm_router.BudgetLedger:
        return llm_router.BudgetLedger(Path(self._tmp.name) / "usage.json")

    def _limits(self) -> dict:
        return {"daily_request_limit": 100, "daily_token_limit": 100_000}

    def test_reserve_rejects_overflowing_cost_inputs(self) -> None:
        ledger = self._ledger()
        for kwargs in (
            {"cost_estimate_usd": 10**1000},
            {"cost_estimate_usd": 10**400},
            {"cost_estimate_usd": float("inf")},
            {"cost_estimate_usd": float("nan")},
            {"daily_budget_usd": 10**1000},
            {"daily_budget_usd": float("inf")},
        ):
            with self.subTest(**kwargs):
                with self.assertRaises(ValueError):
                    ledger.reserve(10, self._limits(), provider="gemini",
                                   model="m", **kwargs)
        self.assertFalse((Path(self._tmp.name) / "usage.json").exists(),
                         "невалидный ввод не должен создавать ledger")

    def test_reserve_fails_closed_on_overflowing_file_money_fields(self) -> None:
        ledger_path = Path(self._tmp.name) / "usage.json"
        day = llm_router.today_key()
        for bad in (10**1000, 10**400, float("nan"), float("inf"), -5.0, "lots"):
            ledger_path.write_text(json.dumps({
                day: {"requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                      "used_cost_usd": bad, "reserved_cost_usd": 0.0, "events": []},
            }, allow_nan=True), encoding="utf-8")
            ledger = llm_router.BudgetLedger(path=ledger_path)
            with self.subTest(bad=bad):
                with self.assertRaises(RuntimeError):
                    ledger.reserve(
                        100, self._limits(), provider="gemini", model="m",
                        cost_estimate_usd=1.0, daily_budget_usd=100.0,
                    )
            after = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(after[day]["requests"], 0,
                             "прежний JSON должен сохраняться при ошибке транзакции")

    def test_reserve_fails_closed_on_overflowing_counters(self) -> None:
        ledger_path = Path(self._tmp.name) / "usage.json"
        day = llm_router.today_key()
        for field in ("requests", "used_tokens", "reserved_tokens"):
            for bad in (10**1000, 10**16, float("inf"), "corrupt", True, -1):
                ledger_path.write_text(json.dumps({
                    day: {"requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                          "used_cost_usd": 0.0, "reserved_cost_usd": 0.0,
                          "events": [], field: bad},
                }, allow_nan=True), encoding="utf-8")
                with self.subTest(field=field, bad=bad):
                    with self.assertRaises(RuntimeError):
                        llm_router.BudgetLedger(path=ledger_path).reserve(
                            10, self._limits(), provider="gemini", model="m")

    def test_settle_release_inputs_fail_closed_on_overflow(self) -> None:
        ledger = self._ledger()
        reservation = ledger.reserve(100, self._limits(), provider="gemini", model="m")
        for bad_cost in (10**1000, 10**400, float("inf"), float("nan"), "lots", True):
            with self.subTest(actual_cost_usd=bad_cost):
                with self.assertRaises(ValueError):
                    ledger.settle(reservation, 10, "success", actual_cost_usd=bad_cost)
        for bad_tokens in (float("inf"), float("nan"), 1e308, "lots", True, [5]):
            with self.subTest(actual_tokens=bad_tokens):
                with self.assertRaises(ValueError):
                    ledger.settle(reservation, bad_tokens, "success")
        # Corrupt event fields fail closed before any mutation.
        ledger_path = Path(self._tmp.name) / "usage.json"
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
        day = llm_router.today_key()
        raw[day]["events"][0]["reserved_cost_usd"] = 10**1000
        ledger_path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            ledger.release(reservation, "not_sent")
        with self.assertRaises(RuntimeError):
            ledger.settle(reservation, 10, "success")
        after = json.loads(ledger_path.read_text(encoding="utf-8"))
        self.assertEqual(after[day]["events"][0]["status"], "reserved",
                         "при ошибке транзакции прежний JSON должен остаться нетронутым")
        self.assertTrue(_flock_is_free(ledger_path.with_suffix(".lock")))

    def test_settle_and_release_overflowing_event_fields_fail_closed(self) -> None:
        ledger_path = Path(self._tmp.name) / "usage.json"
        day = llm_router.today_key()
        for field, bad in (
            ("reserved_tokens", 10**1000),
            ("reserved_tokens", "corrupt"),
            ("reserved_cost_usd", 10**1000),
            ("reserved_cost_usd", float("nan")),
        ):
            ledger_path.write_text(json.dumps({
                day: {"requests": 1, "used_tokens": 0, "reserved_tokens": 50,
                      "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": [
                          {"id": "r1", "status": "reserved", "reserved_tokens": 50,
                           "day": day, field: bad},
                      ]},
            }, allow_nan=True), encoding="utf-8")
            ledger = llm_router.BudgetLedger(path=ledger_path)
            with self.subTest(field=field, bad=bad):
                with self.assertRaises(RuntimeError):
                    ledger.settle("r1", 10, "success", actual_cost_usd=1.0)
                with self.assertRaises(RuntimeError):
                    ledger.release("r1")
            after = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(after[day]["events"][0]["status"], "reserved")

    def test_ledger_lock_released_after_overlong_json_integer(self) -> None:
        ledger_path = Path(self._tmp.name) / "usage.json"
        day = llm_router.today_key()
        ledger_path.write_text('{"' + day + '":{"requests":' + "9" * 5001 + "}}",
                               encoding="utf-8")
        ledger = llm_router.BudgetLedger(path=ledger_path)
        with self.assertRaises(RuntimeError) as caught:
            ledger.reserve(10, self._limits(), provider="gemini", model="m")
        self.assertIn("статистику", str(caught.exception))
        lock_path = ledger_path.with_suffix(".lock")
        self.assertTrue(_flock_is_free(lock_path),
                        "flock должен сниматься при ValueError из json.loads")
        # Recovery: a valid file must be usable immediately (no deadlock).
        ledger_path.write_text(json.dumps({
            day: {"requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                  "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": []},
        }), encoding="utf-8")
        reservation = ledger.reserve(10, self._limits(), provider="gemini", model="m")
        ledger.settle(reservation, 5, "success")

    def test_summary_survives_corrupt_cost_and_events_fields(self) -> None:
        ledger_path = Path(self._tmp.name) / "usage.json"
        day = llm_router.today_key()
        ledger_path.write_text(json.dumps({
            day: {"requests": 1, "used_tokens": 10, "reserved_tokens": 0,
                  "used_cost_usd": 10**1000, "reserved_cost_usd": "x",
                  "events": [
                      {"id": "e1", "status": "success", "provider": "gemini",
                       "model": "m", "tokens": 10, "cost_usd": 10**1000},
                      {"id": "e2", "status": "failed", "provider": "gemini",
                       "model": "m", "tokens": 1, "cost_usd": float("nan")},
                      "not-a-dict",
                  ]},
        }, allow_nan=True), encoding="utf-8")
        summary = llm_router.BudgetLedger(path=ledger_path).summary()
        self.assertEqual(summary["by_route"]["gemini/m"]["requests"], 2)
        # Non-finite costs are skipped instead of raising OverflowError.
        self.assertEqual(summary["by_route"]["gemini/m"]["cost_usd"], 0.0)
        # Non-list events must not crash the aggregation either.
        ledger_path.write_text(json.dumps({
            day: {"requests": 0, "used_tokens": 0, "reserved_tokens": 0,
                  "used_cost_usd": 0.0, "reserved_cost_usd": 0.0, "events": None},
        }), encoding="utf-8")
        summary = llm_router.BudgetLedger(path=ledger_path).summary()
        self.assertEqual(summary["requests"], 0)


class RouterBudgetOverflowTests(IsolatedStateCase):
    def test_corrupt_counts_raise_router_budget_error_not_raw_exceptions(self) -> None:
        base = Path(os.environ["XDG_STATE_HOME"]) / "ai-team"
        base.mkdir(parents=True, exist_ok=True)
        budget_path = base / "ai-team-router-budget.json"
        day = rb.datetime.now(rb.timezone.utc).date().isoformat()
        for bad in ("corrupt", float("inf"), float("nan"), 10**1000, True, None):
            budget_path.write_text(json.dumps({
                "schema_version": 1,
                "days": {day: {"requests": bad, "tokens": bad}},
            }, allow_nan=True), encoding="utf-8")
            with self.subTest(bad=bad):
                with self.assertRaises(rb.RouterBudgetError):
                    rb.reserve_router_budget(10, 10, 1)
                with self.assertRaises(rb.RouterBudgetError):
                    rb.router_budget_status()
        lock_path = base / "ai-team-router-budget.lock"
        self.assertTrue(_flock_is_free(lock_path))

    def test_overlong_json_integer_budget_file_is_router_budget_error(self) -> None:
        base = Path(os.environ["XDG_STATE_HOME"]) / "ai-team"
        base.mkdir(parents=True, exist_ok=True)
        budget_path = base / "ai-team-router-budget.json"
        budget_path.write_text(
            '{"schema_version":1,"days":{"2026-01-01":{"requests":'
            + "9" * 5001 + ',"tokens":0}}}', encoding="utf-8")
        with self.assertRaises(rb.RouterBudgetError):
            rb.reserve_router_budget(10, 10, 1)
        self.assertTrue(_flock_is_free(base / "ai-team-router-budget.lock"))
        budget_path.write_text(json.dumps({
            "schema_version": 1, "days": {},
        }), encoding="utf-8")
        ticket = rb.reserve_router_budget(10, 10, 1)
        rb.settle_router_budget(ticket, 5, 1)

    def test_settle_overflow_inputs_fail_closed(self) -> None:
        ticket = rb.reserve_router_budget(10, 10, 1)
        for bad in (float("inf"), float("nan"), "lots", True, [5], 10**400):
            with self.subTest(actual_tokens=bad):
                with self.assertRaises(rb.RouterBudgetError):
                    rb.settle_router_budget(ticket, bad, 1)
        # Forged ticket with corrupt counters also fails closed.
        for bad in ("corrupt", float("inf"), 10**1000):
            with self.subTest(ticket_field=bad):
                with self.assertRaises(rb.RouterBudgetError):
                    rb.settle_router_budget(
                        {"day": "2026-01-01", "reserved_tokens": bad,
                         "reserved_attempts": 1, "per_attempt_tokens": 1},
                        10, 1)


class DispatcherWatchFailClosedTests(IsolatedStateCase):
    """Unreadable cooldown state must not resume cooled routes or crash."""

    def _policy(self, role: str = "planner") -> None:
        pol_path = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team" / "ai-team-policy.json"
        pol_path.parent.mkdir(parents=True, exist_ok=True)
        pol_path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {
                role: [{"provider": "openrouter", "model": "openrouter/free"}],
            },
        }), encoding="utf-8")

    def test_router_decision_fails_closed_on_corrupt_cooldown_file(self) -> None:
        self._policy()
        _write_cooldown(raw='{"schema_version":1,"routes":')
        d = disp_mod.Dispatcher(self.root)
        decision = d._router_decision(
            {"id": "a" * 10, "status": "router_paused", "pause_stage": "plan"},
            time.time(), "a" * 10, "plan",
        )
        self.assertFalse(decision.run,
                         "повреждённый cooldown-файл не должен давать resume (обход)")
        self.assertIsNotNone(decision.wait)
        self.assertLessEqual(decision.wait, disp_mod.NO_ROUTES_WAIT_SECONDS)
        self.assertIn("повреждён", decision.reason)
        # Recovery once the file is readable again: a normal cooldown resumes.
        now = time.time()
        _write_cooldown({"schema_version": 1, "routes": {
            "openrouter/openrouter/free": {"failures": 1, "status": 429,
                                           "retry_at": now + 60},
        }})
        cooled = d._router_decision(
            {"id": "a" * 10, "status": "router_paused", "pause_stage": "plan"},
            now, "a" * 10, "plan",
        )
        self.assertFalse(cooled.run)
        self.assertIsNotNone(cooled.wait)
        self.assertLessEqual(cooled.wait, 3600.0)
        _write_cooldown({"schema_version": 1, "routes": {}})
        ready = d._router_decision(
            {"id": "a" * 10, "status": "router_paused", "pause_stage": "plan"},
            time.time(), "a" * 10, "plan",
        )
        self.assertTrue(ready.run)

    def test_watch_delay_returns_bounded_wait_on_corrupt_cooldown_file(self) -> None:
        self._policy()
        _write_cooldown(raw='{"schema_version":1,"routes":')
        orch = load_orchestrator()
        item = {"status": "router_paused", "pause_stage": "plan",
                "error": "Router paused: no route"}
        delay, reason = orch._watch_delay(Path(self._tmp.name), item, 30, "codex", 5)
        self.assertIsNotNone(delay, "нечитаемый cooldown-файл не должен ронять watch")
        self.assertTrue(0 < delay <= 3600.0, delay)
        self.assertIn("cooldown", reason.lower())
        # Valid file: all routes cooled -> bounded wait; free route -> resume.
        now = time.time()
        _write_cooldown({"schema_version": 1, "routes": {
            "openrouter/openrouter/free": {"failures": 1, "status": 429,
                                           "retry_at": now + 120},
        }})
        delay2, _ = orch._watch_delay(Path(self._tmp.name), item, 30, "codex", 5)
        self.assertTrue(0 < delay2 <= 3600.0, delay2)
        _write_cooldown({"schema_version": 1, "routes": {}})
        delay3, _ = orch._watch_delay(Path(self._tmp.name), item, 30, "codex", 5)
        self.assertEqual(delay3, 0.0)

    def test_router_generate_fails_closed_without_http_call(self) -> None:
        """llm_router.generate must not treat an unreadable cooldown file as
        'no cooldowns' (that would hammer cooled routes)."""
        from ai_team.provider_platform import MappingSecretResolver, ProviderRegistry

        class MockResponse:
            def __init__(self, body: bytes):
                self.body = body
                self.headers: dict = {}

            def read(self, _limit=-1):
                return self.body

            def close(self):
                pass

        _write_cooldown(raw='{"schema_version":1,"routes":')
        calls: list[str] = []

        def opener(request, timeout):
            calls.append(request.full_url)
            return MockResponse(
                b'{"choices":[{"message":{"content":"plan"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}')

        config_home = Path(os.environ["XDG_CONFIG_HOME"]) / "ai-team"
        config_home.mkdir(parents=True, exist_ok=True)
        registry = ProviderRegistry(
            catalog_path=config_home / "providers.json",
            secret_resolver=MappingSecretResolver({"CUSTOM_API_KEY": "k"}),
            opener=opener, load_entry_points=False,
        )
        registry.add_provider("custom-api", "Custom", protocol="openai-compatible",
                              base_url="https://mock.example/v1",
                              api_key_env="CUSTOM_API_KEY", billing_type="free")
        registry.add_model("custom-api", "model-a", display_name="m",
                           capabilities=("chat",), context_window=8192,
                           max_output_tokens=1024)
        config = llm_router.default_config()
        config["roles"]["planner"] = [{"provider": "custom-api", "model": "model-a"}]
        config["limits"].update({"max_output_tokens": 128, "timeout_seconds": 2,
                                 "retry_attempts": 1, "max_fallbacks": 0,
                                 "daily_request_limit": 0, "daily_token_limit": 0})
        router = llm_router.ModelRouter(
            config=config, keys={}, provider_registry=registry,
            ledger=llm_router.BudgetLedger(Path(self._tmp.name) / "usage.json"),
        )
        with self.assertRaises(rc.RouterCooldownError):
            router.generate("planner", "Write a plan")
        self.assertEqual(calls, [], "HTTP-запрос при нечитаемом cooldown-файле запрещён")


class TelegramAndHeaderOverflowTests(unittest.TestCase):
    def test_poll_retry_delay_caps_overflowing_hint(self) -> None:
        from ai_team.telegram_controller import Controller
        class E(Exception):
            pass
        for hint in (10**1000, 10**400, float("inf"), 5000, 30, -5, "x"):
            exc = E()
            exc.retry_after = hint
            with self.subTest(hint=hint):
                delay = Controller._poll_retry_delay(exc, 1)
                self.assertLessEqual(delay, 180.0)
                self.assertGreaterEqual(delay, 0.0)

    def test_retry_after_from_body_is_overflow_safe(self) -> None:
        from ai_team.telegram_controller import TelegramAPI
        import io
        import urllib.error
        import urllib.request
        for raw in ('{"parameters":{"retry_after":' + "9" * 400 + "}}",
                    '{"parameters":{"retry_after":1e400}}',
                    '{"parameters":{"retry_after":-5}}',
                    '{"parameters":{"retry_after":"soon"}}',
                    '{"parameters":null}'):
            request = urllib.request.Request("https://api.telegram.org/botT/x")
            body = raw.encode()
            exc = urllib.error.HTTPError(request.full_url, 429, "Too Many Requests",
                                         {}, io.BytesIO(body))
            with self.subTest(raw=raw[:50]):
                value = TelegramAPI._retry_after_from_body(exc)
                if value is not None:
                    self.assertTrue(0.0 <= value <= 86_400.0)

    def test_provider_retry_after_header_overflow_falls_back_to_local_backoff(self) -> None:
        import io
        import urllib.error

        router = llm_router.ModelRouter(opener=lambda _r, timeout=None: (_ for _ in ()).throw(
            urllib.error.HTTPError(
                "https://p.invalid/x", 429, "Too Many Requests",
                {"Retry-After": "9" * 400}, io.BytesIO(b"{}"),
            )
        ))
        with self.assertRaises(llm_router.ProviderError) as caught:
            router._post_json("https://p.invalid/x", {}, {}, 5, "gemini")
        # Non-finite hint is discarded so mark_route_failed can record the
        # local backoff instead of rejecting the hint (cooldown bypass).
        self.assertIsNone(caught.exception.retry_after)
        from ai_team.router_errors import classify_router_error
        classified = classify_router_error(caught.exception)
        self.assertIsInstance(classified, rerr.RouterRateLimitError)


if __name__ == "__main__":
    unittest.main()
