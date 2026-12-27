"""CLI UX regression tests for `scripts/ai-team-service` argument handling.

Historical defects (2026-12-27):

* `scripts/ai-team-service --project-root /nope/nope status` printed
  "Статус: НЕЗДОРОВЬЕ — часть системы не работает." (exit 1) instead of saying
  that the project directory does not exist.
* `scripts/ai-team-service logs telegram` (the form printed by crash hints)
  failed with an argparse usage error; only `logs --component telegram` worked.
* `status` never told the owner to run `scripts/ai-team-service start` when the
  Supervisor was simply not started yet.
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import supervisor as sup_mod


class TestServiceCliArguments(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        parser = sup_mod.build_parser()
        args = parser.parse_args(argv)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args)
        return code, out.getvalue(), err.getvalue()

    def test_status_on_missing_root_reports_path_not_unhealthy(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does-not-exist"
            with patch.dict(os.environ, {"XDG_STATE_HOME": td}):
                code, out, err = self._run(["--root", str(missing), "status"])
            self.assertEqual(code, 2)
            self.assertIn(str(missing), err)
            self.assertIn("--project-root", err)
            self.assertNotIn("НЕЗДОРОВЬЕ", out)

    def test_logs_and_doctor_on_missing_root_fail_clearly(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nope"
            with patch.dict(os.environ, {"XDG_STATE_HOME": td}):
                logs_code, _, logs_err = self._run(["--root", str(missing), "logs"])
                doctor_code, _, doctor_err = self._run(["--root", str(missing), "doctor"])
            self.assertEqual(logs_code, 2)
            self.assertEqual(doctor_code, 2)
            self.assertIn("не существует", logs_err)
            self.assertIn("не существует", doctor_err)

    def test_logs_accepts_positional_component_name(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            with patch.dict(os.environ, {"XDG_STATE_HOME": td}):
                parser = sup_mod.build_parser()
                args = parser.parse_args(["--root", str(root), "logs", "telegram"])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = args.func(args)
                self.assertEqual(code, 0)
                self.assertIn("telegram.log", out.getvalue())

                # The --component form keeps working.
                args2 = parser.parse_args(["--root", str(root), "logs", "--component", "dispatcher"])
                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2):
                    self.assertEqual(args2.func(args2), 0)
                self.assertIn("dispatcher.log", out2.getvalue())

    def test_unknown_positional_component_is_rejected_by_parser(self):
        parser = sup_mod.build_parser()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                parser.parse_args(["logs", "nosuchcomponent"])
        self.assertEqual(caught.exception.code, 2)

    def test_status_suggests_start_when_supervisor_not_started(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proj"
            root.mkdir()
            with patch.dict(os.environ, {"XDG_STATE_HOME": td, "XDG_CONFIG_HOME": td}):
                code, out, _err = self._run(["--root", str(root), "status"])
            self.assertEqual(code, 1)
            self.assertIn("Supervisor не запущен", out)
            self.assertIn("scripts/ai-team-service start", out)


if __name__ == "__main__":
    unittest.main()
