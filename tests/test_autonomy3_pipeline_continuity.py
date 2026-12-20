"""Regression tests for AUTONOMY 3.0 pipeline continuity (Dispatcher <-> watch/resume).

Confirmed bugs on merged HEAD before fix:
1. Completed auto-pipeline tasks keep ``status="reviewed"`` with
   ``auto_pipeline_complete=True``. ``ai_team.dispatcher`` ignored
   ``auto_pipeline_complete``, dispatched ``watch <id>`` on EVERY tick with
   ``wait=0.0`` (tight subprocess loop) and counted unchanged status as failure,
   sending false ``reviewed:repeat-failure`` intervention alerts.
2. ``watch_task`` listed ``"reviewed"`` in ``terminal`` before checking
   ``auto_pipeline``, so a ``status="reviewed"`` auto task (whether approved and
   never marked complete, or CHANGES_REQUIRED needing repair) exited 0 without
   calling ``continue_auto_pipeline`` at all.
3. ``_resume_task_unlocked`` preferred stale ``pause_stage`` over
   ``interrupted_stage`` for ``status="interrupted"`` and did not clear
   ``pause_stage`` when recording an interruption, risking resuming the wrong
   stage (while carrying a previous ``review_report`` in the task record).
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from ai_team import dispatcher as disp_mod
from ai_team import task_store as ts_mod

ORCHESTRATOR_PATH = Path(__file__).resolve().parents[1] / ".codex" / "tools" / "ai_team_orchestrator.py"
pytestmark = pytest.mark.integration


def load_orchestrator():
    name = "_test_pipeline_continuity_orchestrator"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ORCHESTRATOR_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class PipelineContinuityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_CONFIG_HOME": str(self.base / "config"),
            "HOME": str(self.base / "home"),
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "t"], check=True)
        (self.root / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.root), "commit", "-q", "-m", "init"], check=True)
        self.orch = load_orchestrator()
        self.store = ts_mod.TaskStore(self.root)

    def _watch_args(self, task_id: str, max_wait_hours: int = 1) -> SimpleNamespace:
        return SimpleNamespace(
            root=str(self.root), id=task_id, poll_seconds=1,
            max_wait_hours=max_wait_hours, codex_bin="codex", timeout=30,
        )

    def test_dispatcher_never_redispatches_completed_auto_pipeline_tasks(self):
        item = self.store.create("Done task", "Already finished", [], auto_pipeline=True, isolate=False)
        item["status"] = "reviewed"
        item["auto_pipeline_complete"] = True
        item["review_report"] = "Вердикт: APPROVE"
        self.store.save(item)

        calls = []
        d = disp_mod.Dispatcher(self.root, runner=lambda args, timeout: (calls.append(args) or 0))
        decision = d.decide(item, now=1000.0)
        self.assertFalse(decision.run)

        for _ in range(10):
            result = d.step(now=1000.0)
            self.assertNotEqual(result.get("action"), "ran")
        self.assertEqual(calls, [], "completed task must not spawn watch subprocesses")

    def test_dispatcher_counts_completed_reviewed_status_as_progress_not_failure(self):
        item = self.store.create("Reviewed then complete", "Finish", [], auto_pipeline=True, isolate=False)
        item["status"] = "reviewed"
        self.store.save(item)
        # Simulate watch doing bounded repair and finishing at status="reviewed"
        # with auto_pipeline_complete=True (same status string as status_before):
        def fake_runner(args, timeout):
            fresh = self.store.load(item["id"])
            fresh["auto_pipeline_complete"] = True
            self.store.save(fresh)
            return 0

        d = disp_mod.Dispatcher(self.root, runner=fake_runner)
        first = d.step(now=1000.0)
        self.assertEqual(first["action"], "ran")
        # Second step must not run it again and state must have no task_failures:
        second = d.step(now=1010.0)
        self.assertNotEqual(second.get("action"), "ran")
        self.assertEqual(calls_count(d, self.store, item["id"]), 0)

    def test_watch_on_reviewed_auto_task_completes_approved_plan(self):
        item = self.store.create("Approved waiting", "Approve me", [], auto_pipeline=True, isolate=False)
        item["status"] = "reviewed"
        item["review_report"] = "Тесты зелёные.\nVerdict: APPROVE"
        item["tester_status"] = "pass"
        self.store.save(item)

        with mock.patch.object(self.orch, "execute_task",
                               side_effect=AssertionError("approved task must not re-execute")), \
             mock.patch.object(self.orch, "review_task",
                               side_effect=AssertionError("approved review must not re-review")):
            rc = self.orch.watch_task(self._watch_args(item["id"]))
        self.assertEqual(rc, 0)
        saved = self.store.load(item["id"])
        self.assertTrue(saved["auto_pipeline_complete"])
        self.assertEqual(saved["status"], "reviewed")

    def test_watch_on_reviewed_auto_task_runs_bounded_repair_for_changes_required(self):
        item = self.store.create("Needs repair", "Fix review", [], auto_pipeline=True, isolate=False)
        item["status"] = "reviewed"
        item["review_report"] = "Нужно исправить баг.\nВердикт: CHANGES_REQUIRED"
        item["tester_status"] = "pass"
        item["plan"] = (
            "1. Исправление\n2. Контекст\n"
            "3. Разрешённые к изменению файлы\n- README.md\n4. Шаги\n"
        )
        self.store.save(item)

        exec_calls, rev_calls = [], []

        def fake_execute(args):
            exec_calls.append(args.id)
            cur = self.store.load(args.id)
            cur["status"] = "executed"
            self.store.save(cur)
            return 0

        def fake_review(args):
            rev_calls.append(args.id)
            cur = self.store.load(args.id)
            cur["status"] = "reviewed"
            cur["review_report"] = "Всё исправлено.\nVerdict: APPROVE"
            cur["tester_status"] = "pass"
            self.store.save(cur)
            return 0

        with mock.patch.object(self.orch, "execute_task", side_effect=fake_execute), \
             mock.patch.object(self.orch, "review_task", side_effect=fake_review):
            rc = self.orch.watch_task(self._watch_args(item["id"]))

        self.assertEqual(rc, 0)
        self.assertEqual(len(exec_calls), 1)
        self.assertEqual(len(rev_calls), 1)
        saved = self.store.load(item["id"])
        self.assertTrue(saved["auto_pipeline_complete"])
        self.assertEqual(saved.get("repair_cycles"), 1)

    def test_resume_interrupted_reviewing_uses_interrupted_stage_not_stale_pause_stage_or_old_approve(self):
        item = self.store.create("Review interrupted", "Review carefully", [], auto_pipeline=True, isolate=False)
        # Simulate: prior plan pause left pause_stage="plan", old review left APPROVE in review_report,
        # then actual interruption happened on stage="review" and pause_stage was not cleared:
        item["status"] = "interrupted"
        item["interrupted_stage"] = "review"
        item["pause_stage"] = "plan"  # stale leftover from earlier pause!
        item["review_report"] = "Раннее ревью: APPROVE"
        item["tester_status"] = "pass"
        item["after_paths"] = self.orch.git_status_paths(self.root)
        item["after_hashes"] = self.orch.hash_dirty_paths(self.root, item["after_paths"])
        self.store.save(item)

        fresh_review_called = []

        def fake_review_resume_stage(*a, **kw):
            fresh_review_called.append(True)
            return ("Найден дефект после повторной проверки.\nVerdict: CHANGES_REQUIRED", "router", a[-1])

        args = SimpleNamespace(root=str(self.root), id=item["id"], codex_bin="codex", timeout=30, research="auto")
        with mock.patch.object(self.orch, "generate_plan_for_item",
                               side_effect=AssertionError("must NOT run plan for review interruption")), \
             mock.patch.object(self.orch, "perform_review_with_tester", side_effect=fake_review_resume_stage), \
             mock.patch.object(self.orch, "run_codex",
                               side_effect=AssertionError("Coder must not run on CHANGES_REQUIRED when repair limit reached")):
            # pre-set repair_cycles at max so CHANGES_REQUIRED goes straight to changes_required without executing:
            cur = self.store.load(item["id"])
            cur["repair_cycles"] = self.orch.MAX_REPAIR_CYCLES
            self.store.save(cur)
            self.orch.resume_task(args)

        self.assertEqual(len(fresh_review_called), 1, "must perform a FRESH review on review stage, never trust old APPROVE")
        saved = self.store.load(item["id"])
        self.assertFalse(saved["auto_pipeline_complete"])
        self.assertEqual(saved["status"], "changes_required")

    def test_resume_failure_on_review_clears_stale_pause_stage(self):
        item = self.store.create("Review fail", "Review", [], auto_pipeline=False, isolate=False)
        item["status"] = "interrupted"
        item["interrupted_stage"] = "review"
        item["pause_stage"] = "execute"  # stale from older interruption
        item["after_paths"] = self.orch.git_status_paths(self.root)
        item["after_hashes"] = self.orch.hash_dirty_paths(self.root, item["after_paths"])
        self.store.save(item)

        args = SimpleNamespace(root=str(self.root), id=item["id"], codex_bin="codex", timeout=30)
        with mock.patch.object(self.orch, "perform_review_with_tester",
                               side_effect=RuntimeError("network reset mid-review")), \
             self.assertRaises(RuntimeError):
            self.orch.resume_task(args)
        saved = self.store.load(item["id"])
        self.assertEqual(saved["status"], "interrupted")
        self.assertEqual(saved["interrupted_stage"], "review")
        self.assertEqual(saved.get("pause_stage"), "", "stale pause_stage must be cleared on interruption")


def calls_count(d, store, task_id: str) -> int:
    # Failure entries recorded in dispatcher-state.json (we can't see runner calls here);
    # read internal state helper from dispatcher module via its loader function:
    from ai_team.dispatcher import _load_dispatcher_state
    failures = _load_dispatcher_state(Path(d.root)).get("task_failures", {})
    return int((failures.get(task_id) or {}).get("count", 0))


if __name__ == "__main__":
    unittest.main()
