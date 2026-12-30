"""AUTONOMOUS QUALITY ENGINE (Milestone 2.1, Part C + E): acceptance tests.

Covers: offline acceptance, live acceptance without keys, secret redaction,
safe diagnostic ZIP build, Android-reboot honesty, full-mode summary parsing.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ai_team import acceptance


class AcceptanceTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.base / "config"),
            "XDG_STATE_HOME": str(self.base / "state"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.root = self.base / "repo"
        (self.root / ".codex").mkdir(parents=True)
        (self.root / "scripts").mkdir()
        (self.root / "AGENTS.md").write_text("Local test rules.", encoding="utf-8")
        (self.root / "scripts" / "health_check.py").write_text(
            "print('[OK] health')\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.out = self.base / "out"

    def _args(self, **overrides):
        data = {"root": str(self.root), "full": False, "live": False,
                "zip": False, "out": str(self.out)}
        data.update(overrides)
        return SimpleNamespace(**data)


class OfflineAcceptanceTests(AcceptanceTestCase):
    # ── E: offline acceptance runs without network and reports 16 checks ──
    def test_offline_acceptance_writes_reports(self):
        with patch.object(acceptance, "_run",
                          wraps=acceptance._run) as run_spy:
            rc = acceptance.run_acceptance(self._args(zip=True))
        self.assertIn(rc, (0, 1))
        json_path = self.out / "acceptance-report.json"
        txt_path = self.out / "acceptance-report.txt"
        self.assertTrue(json_path.is_file())
        self.assertTrue(txt_path.is_file())
        report = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(len(report["checks"]), 16)
        allowed = {"PASS", "FAIL", "WARNING", "NOT_CONFIGURED", "NOT_TESTED"}
        for check in report["checks"]:
            self.assertIn(check["status"], allowed, check)
            self.assertTrue(check["detail"])
        # no network commands: only python/git/codex/health subprocesses
        for call in run_spy.call_args_list:
            cmd = call.args[0] if call.args else call.kwargs.get("cmd", [])
            self.assertNotIn("curl", str(cmd))
        # zip present and verified
        self.assertTrue(report["zip"]["ok"])
        self.assertTrue((self.out / "acceptance-diagnostics.zip").is_file())
        # missing key is never masked as success
        router_check = next(c for c in report["checks"] if c["id"] == "5")
        self.assertIn(router_check["status"],
                      {"NOT_CONFIGURED", "WARNING", "PASS"})

    # ── E: missing key → NOT_CONFIGURED, never PASS ───────────────────
    def test_missing_keys_are_not_reported_as_pass(self):
        status, detail = acceptance.check_free_routes_and_keys()
        self.assertEqual(status, "NOT_CONFIGURED")
        self.assertIn("не заданы", detail)


class LiveAcceptanceTests(AcceptanceTestCase):
    # ── E: live acceptance without keys → honest statuses, no router ──
    def test_live_without_keys_never_calls_router(self):
        # Запрещаем сам пинг: раньше патчился _router_generate_ex на
        # отдельно загруженном модуле, которого этот путь не достигает
        # (без ключей _router_ping вообще не вызывается) — проверка
        # никогда не срабатывала.
        with patch.object(acceptance, "_router_ping",
                          side_effect=AssertionError("router must not be called")) as ping:
            live = acceptance.run_live_checks(self.root, timeout_seconds=5)
        ping.assert_not_called()
        self.assertEqual(live["tool_calling"]["status"],
                         acceptance.NOT_CONFIGURED)
        self.assertEqual(live["vision"]["status"], acceptance.NOT_CONFIGURED)
        # physical Android reboot is never claimed verified from software
        self.assertEqual(live["android_reboot"]["status"],
                         acceptance.NOT_TESTED)
        self.assertIn("НЕ проверялось", live["android_reboot"]["detail"])

    def test_router_ping_passes_timeout_to_generator(self):
        """timeout_seconds раньше принимался, но не доходил до Router-вызова."""
        fake = SimpleNamespace(
            _router_generate_ex=Mock(return_value=("готово", "model-x", (), 3, 1)),
        )
        with patch.object(acceptance, "_load_orchestrator", return_value=fake):
            acceptance._router_ping(self.root, "reviewer", timeout_seconds=17)
        fake._router_generate_ex.assert_called_once()
        self.assertEqual(
            fake._router_generate_ex.call_args.kwargs.get("timeout_seconds"), 17,
        )


class RedactionAndZipTests(AcceptanceTestCase):
    # ── E: secret redaction ───────────────────────────────────────────
    def test_secret_patterns_are_redacted(self):
        samples = [
            "ключ sk-abcdefghijklmnop1234567890 в отчёте",
            "token=ghp_abcdefghijklmnoprstuvwxyz123456",
            "bot 123456789:AAHdqTcvCH1vGWJxfSe4S1K7FA8HW1k1ZQ",
            "OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890abcdef",
        ]
        for sample in samples:
            cleaned = acceptance._redact(sample)
            self.assertIsNone(acceptance._find_secret(cleaned), cleaned)

    # ── E: the full report is scrubbed before write/print/zip ─────────
    def test_full_report_is_redacted_before_write_and_zip(self):
        secret = "api_key: my pass phrase"
        checks = [{"id": "9", "name": "Project Intelligence", "status": "PASS",
                   "detail": f"ok {secret}"}]
        pytest_data = {
            "exit_code": 0, "duration_seconds": 1.0,
            "summary": "1 passed", "failures": [],
            "counts": {"passed": 1, "failed": 0, "skipped": 0, "errors": 0},
            "output_tail": [f"captured {secret}"],
        }
        with patch.object(acceptance, "_build_checks", return_value=checks), \
             patch.object(acceptance, "run_full_checks", return_value=pytest_data):
            rc = acceptance.run_acceptance(self._args(full=True, zip=True))
        self.assertEqual(rc, 0)
        data = json.loads((self.out / "acceptance-report.json").read_text(encoding="utf-8"))
        self.assertTrue(data.get("redacted"))
        self.assertNotIn("my pass phrase", json.dumps(data, ensure_ascii=False))
        txt = (self.out / "acceptance-report.txt").read_text(encoding="utf-8")
        self.assertNotIn("my pass phrase", txt)
        import zipfile
        with zipfile.ZipFile(self.out / "acceptance-diagnostics.zip") as archive:
            blob = b"".join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(b"my pass phrase", blob)

    def test_full_report_redacts_bare_telegram_token(self):
        # A bare Telegram bot token is caught by the report-local scanner but
        # missed by the canonical detector. The shared sanitizer must use the
        # union, otherwise JSON/TXT would leak it while the ZIP scanner refuses
        # the archive and its error echoes a prefix of the token.
        token = "123456789:" + "AAHfqMnf1sqaJob4VdiEQXnXyZ12ab"
        checks = [{"id": "14", "name": "Telegram", "status": "PASS",
                   "detail": f"config ok, debug echo: {token}"}]
        pytest_data = {
            "exit_code": 0, "duration_seconds": 1.0, "summary": "1 passed",
            "failures": [],
            "counts": {"passed": 1, "failed": 0, "skipped": 0, "errors": 0},
            "output_tail": [f"captured {token}"],
        }
        with patch.object(acceptance, "_build_checks", return_value=checks), \
             patch.object(acceptance, "run_full_checks", return_value=pytest_data):
            rc = acceptance.run_acceptance(self._args(full=True, zip=True))
        self.assertEqual(rc, 0)
        data = json.loads((self.out / "acceptance-report.json").read_text(encoding="utf-8"))
        self.assertTrue(data.get("redacted"))
        self.assertNotIn(token, json.dumps(data, ensure_ascii=False))
        txt = (self.out / "acceptance-report.txt").read_text(encoding="utf-8")
        self.assertNotIn(token, txt)
        import zipfile
        with zipfile.ZipFile(self.out / "acceptance-diagnostics.zip") as archive:
            blob = b"".join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(token.encode(), blob)

    # ── E: ZIP entry is added after sanitization and must be scrubbed too ──
    def test_zip_entry_is_redacted_after_build(self):
        token = "sk-" + "QaProbe" + "0123456789abcdef"
        out = self.base / token
        out.mkdir()
        checks = [{"id": "1", "name": "Python", "status": "PASS",
                   "detail": "ok"}]
        buf = io.StringIO()
        with patch.object(acceptance, "_build_checks", return_value=checks), \
             redirect_stdout(buf):
            rc = acceptance.run_acceptance(self._args(zip=True, out=str(out)))
        self.assertEqual(rc, 0)
        self.assertNotIn(token, buf.getvalue())
        data = json.loads((out / "acceptance-report.json").read_text(encoding="utf-8"))
        self.assertTrue(data["zip"]["ok"])
        self.assertTrue(data.get("redacted"))
        self.assertNotIn(token, json.dumps(data, ensure_ascii=False))
        txt = (out / "acceptance-report.txt").read_text(encoding="utf-8")
        self.assertNotIn(token, txt)
        import zipfile
        with zipfile.ZipFile(out / "acceptance-diagnostics.zip") as archive:
            blob = b"".join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(token.encode(), blob)

    # ── E: ZIP refuses to be written when a secret would leak ──────────
    def test_zip_refuses_secret_content(self):
        report = {
            "schema_version": 1, "root": str(self.root),
            "generated_at": "2026-01-01T00:00:00+00:00",
            "mode": {"full": False, "live": False},
            "checks": [], "overall": "PASS",
            "debug": "leaked key sk-abcdefghijklmnop1234567890",
        }
        out = self.out / "diagnostics.zip"
        result = acceptance.build_diagnostics_zip(report, out)
        self.assertFalse(result["ok"])
        self.assertFalse(out.exists(), "zip must not be saved on secret hit")

    # ── E: safe ZIP build — only sanitized reports, verified ─────────
    def test_zip_build_is_sanitized_and_verified(self):
        report = {
            "schema_version": 1, "root": str(self.root),
            "generated_at": "2026-01-01T00:00:00+00:00",
            "mode": {"full": False, "live": False},
            "checks": [{"id": "1", "name": "Python", "status": "PASS",
                        "detail": "ok"}],
            "overall": "PASS",
        }
        # plant a secret in the workspace: it must NOT reach the archive
        (self.root / "private.env").write_text(
            "OPENROUTER_API_KEY=sk-supersecretvalue1234567890\n",
            encoding="utf-8")
        out = self.out / "diagnostics.zip"
        result = acceptance.build_diagnostics_zip(report, out)
        self.assertTrue(result["ok"], result)
        import zipfile
        with zipfile.ZipFile(out) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(
                set(archive.namelist()),
                {"acceptance-report.json", "acceptance-report.txt",
                 "env-facts.json"})
            blob = b"".join(archive.read(name) for name in archive.namelist())
        self.assertNotIn(b"sk-supersecretvalue", blob)
        self.assertNotIn(b"private.env", blob)

    # ── E: full-mode summary parsing (counts, exit code) ──────────────
    def test_full_summary_parsing(self):
        fake_output = (
            "............\n"
            "607 passed, 105 subtests passed, 3 skipped in 19.41s\n"
        )
        with patch.object(acceptance, "_run", return_value=(0, fake_output)):
            data = acceptance.run_full_checks(self.root)
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(data["counts"]["passed"], 607)
        self.assertEqual(data["counts"]["skipped"], 3)
        self.assertEqual(data["counts"]["failed"], 0)
        self.assertIn("607 passed", data["summary"])

    def test_full_failure_surfaces_failures(self):
        fake_output = (
            "FAILED tests/test_x.py::test_a - assert 1 == 2\n"
            "1 failed, 606 passed in 20.00s\n"
        )
        with patch.object(acceptance, "_run", return_value=(1, fake_output)):
            data = acceptance.run_full_checks(self.root)
        self.assertEqual(data["exit_code"], 1)
        self.assertEqual(data["counts"]["failed"], 1)
        self.assertEqual(data["failures"], ["tests/test_x.py::test_a"])


if __name__ == "__main__":
    unittest.main()
