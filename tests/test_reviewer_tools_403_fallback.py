"""Regression: reviewer tools-route refusal must degrade to the text reviewer.

Confirmed defect (E2E S33): when the reviewer's tools-capable route returned a
certain HTTP 403 at runtime and the policy also had an approved text-only free
route, the tool loop ended with RouterPausedError ("... HTTP 403; ... NoEligibleRouteError")
and ``router_review`` propagated it, pausing the task instead of using the
existing safe text-only reviewer.

Expected behaviour after the fix:
- a tools refusal (403/404/422) or NoEligibleRouteError with an available text
  route -> the text reviewer runs and the report is explicitly marked
  "(текстовый режим)";
- if the text route also fails -> the ORIGINAL router error is propagated
  (no fake success, no task marked reviewed without a real review);
- quota/auth pauses (no HTTP 403/404/422/NoEligibleRouteError) are not masked
  by a text fallback attempt.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "_t_reviewer_fallback", ROOT / ".codex" / "tools" / "ai_team_orchestrator.py")
team = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = team
_spec.loader.exec_module(team)


def _item():
    return {
        "id": "t1",
        "request": "Add multiply",
        "plan": "1. Критерии.\n2. Шаги.",
        "execution_report": "done",
        "allowed_paths": ["app.py"],
        "new_or_changed_paths": ["app.py"],
    }


def _outcome(error):
    return {"status": "error", "text": "", "identity": "", "reason": str(error),
            "iterations": 1, "calls": 0, "tools_used": [], "tokens": 0,
            "error": error, "available": False}


class ReviewerToolsFallbackTests(unittest.TestCase):
    def test_403_with_text_route_degrades_to_text_review(self):
        item = _item()
        error = team.RouterPausedError(
            "mockone/tools-model: HTTP 403; mockone/text-model: NoEligibleRouteError")
        with tempfile.TemporaryDirectory() as td:
            with patch.object(team, "collect_router_review_evidence", return_value="DIFF"), \
                    patch.object(team, "format_tester_block", return_value=""), \
                    patch.object(team, "run_stage_tool_loop", return_value=_outcome(error)), \
                    patch.object(team, "_router_generate",
                                 return_value=("Вердикт: APPROVE", "mockone/text-model")) as gen:
                report = team.router_review(Path(td), item, ["app.py"])
        self.assertIn("APPROVE", report)
        self.assertIn("текстовый режим", report)
        self.assertEqual(gen.call_args.args[1], "reviewer")

    def test_403_without_usable_text_route_propagates_original_error(self):
        item = _item()
        error = team.RouterPausedError("mockone/tools-model: HTTP 403")
        with tempfile.TemporaryDirectory() as td:
            with patch.object(team, "collect_router_review_evidence", return_value="DIFF"), \
                    patch.object(team, "format_tester_block", return_value=""), \
                    patch.object(team, "run_stage_tool_loop", return_value=_outcome(error)), \
                    patch.object(team, "_router_generate", side_effect=error):
                with self.assertRaises(team.RouterPausedError) as ctx:
                    team.router_review(Path(td), item, ["app.py"])
        self.assertIn("HTTP 403", str(ctx.exception))

    def test_quota_pause_is_not_masked_by_text_fallback(self):
        item = _item()
        error = team.RouterPausedError("quota_exhausted:daily budget")
        with tempfile.TemporaryDirectory() as td:
            with patch.object(team, "collect_router_review_evidence", return_value="DIFF"), \
                    patch.object(team, "format_tester_block", return_value=""), \
                    patch.object(team, "run_stage_tool_loop", return_value=_outcome(error)), \
                    patch.object(team, "_router_generate",
                                 side_effect=AssertionError("text fallback must not run")):
                with self.assertRaises(team.RouterPausedError):
                    team.router_review(Path(td), item, ["app.py"])


if __name__ == "__main__":
    unittest.main()