"""AUTONOMOUS QUALITY ENGINE (Milestone 2.1, Parts A/B + E).

Covers: Tester finds errors; Reviewer sees the real diff; Tester cannot
modify the project; Reviewer cannot bypass the permission policy; results
reach Codex; two bounded repair cycles; snapshot invalidation; Tester
failure; restart between stages; Router pause recovery; missing tools
capability (honest text fallback); no regressions of the old text mode.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_quality", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)

from ai_team.provider_platform import ProviderRegistry  # noqa: E402
from ai_team.task_store import TaskStore  # noqa: E402

GOOD_PLAN = (
    "1. Задача\n2. Анализ\n3. Разрешённые к изменению файлы\n"
    "- `new_feature.py`\n4. Этапы\n5. Проверки"
)

TESTER_FAIL_REPORT = """\
Проверил diff и запустил доступные проверки.
CHECK: pytest -> FAIL
FINDING: file=new_feature.py | location=line 1 | error=значение константы неверное | check=pytest: assert VALUE == 2 | expected=VALUE должно быть 2
TESTER_VERDICT: FAIL
"""

TESTER_PASS_REPORT = """\
Повторная проверка после исправления.
CHECK: pytest -> PASS
TESTER_VERDICT: PASS
"""

REVIEW_APPROVE = "Проверено по фактическому коду.\nВердикт: APPROVE"
REVIEW_CHANGES = "Есть блокирующие замечания.\nВердикт: CHANGES_REQUIRED"


def _configure_tools_routes(config_home: Path, roles=("planner", "coder",
                                                       "reviewer", "tester")):
    registry = ProviderRegistry()
    registry.add_provider(
        "fakellm", "FakeLLM", base_url="https://example.invalid/v1",
        api_key_env="FAKELLM_API_KEY", billing_type="free")
    registry.add_model("fakellm", "fake-tools-1", capabilities=("chat", "tools"))
    registry.add_model("fakellm", "fake-chat-1", capabilities=("chat",))
    policy_dir = config_home / "ai-team"
    policy_dir.mkdir(parents=True, exist_ok=True)
    (policy_dir / "ai-team-policy.json").write_text(json.dumps({
        "schema_version": 1,
        "router_free_roles" if False else "router_free_routes": {
            role: [{"provider": "fakellm", "model": "fake-tools-1"}]
            for role in roles
        },
    }), encoding="utf-8")
    os.environ["FAKELLM_API_KEY"] = "sk-fake-test-key"


class QualityEngineTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.base / "config"),
            "XDG_STATE_HOME": str(self.base / "state"),
            "FAKELLM_API_KEY": "sk-fake-test-key",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / "AGENTS.md").write_text(
            "Local-only test rules.", encoding="utf-8")
        _configure_tools_routes(self.base / "config")
        self.store = TaskStore(self.root)
        self.ex_calls = {"n": 0}
        self.text_calls = {"n": 0}
        self.seen_tasks = []

    def tearDown(self):
        os.environ.pop("FAKELLM_API_KEY", None)

    # ── scripted router fakes ─────────────────────────────────────────
    def _fake_ex(self, *, tester_script, reviewer_script):
        """Tool-calling fake that distinguishes Tester and Reviewer tasks."""
        state = {"tester": 0, "reviewer": 0}

        def fake(root, role, prompt, system, max_output_tokens, task_id=None,
                 messages=None, tools=None):
            self.ex_calls["n"] += 1
            task_text = ""
            for message in messages or []:
                if message.get("role") == "user":
                    task_text = str(message.get("content") or "")
                    break
            self.seen_tasks.append(task_text)
            if "независимую проверку" in task_text:
                index = min(state["tester"], len(tester_script) - 1)
                state["tester"] += 1
                text, tool_calls = tester_script[index]
                return (text, "tester/fakellm/fake-tools-1",
                        tuple(tool_calls), 10, 5)
            if "независимое read-only ревью" in task_text:
                index = min(state["reviewer"], len(reviewer_script) - 1)
                state["reviewer"] += 1
                text, tool_calls = reviewer_script[index]
                return (text, "reviewer/fakellm/fake-tools-1",
                        tuple(tool_calls), 10, 5)
            raise AssertionError(f"unexpected router task: {task_text[:120]}")

        return fake, state

    def _fake_text_review(self, text):
        def fake(root, role, prompt, system, max_tokens, task_id=None):
            self.text_calls["n"] += 1
            self.seen_tasks.append(prompt)
            return text, "gemini/gemini-3.5-flash-lite"
        return fake

    def _planned_task(self, *, auto_pipeline=True, isolate=True):
        # Trusted baseline commit: isolated worktrees branch from it.
        # Ignore check artifacts (pytest cache) so Tester runs never look
        # like unexpected worktree changes (mirrors the real repo .gitignore).
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(
                ".pytest_cache/\n__pycache__/\n*.pyc\n",
                encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=AI Team Test",
                        "-c", "user.email=test@ai-team.local",
                        "commit", "-qm", "baseline"], cwd=self.root, check=True)
        baseline = team.git_status_paths(self.root)
        item = self.store.create(
            "Quality task", "Create a local module with VALUE = 2.",
            baseline, team.hash_dirty_paths(self.root, baseline),
            auto_pipeline=auto_pipeline, isolate=isolate,
            baseline_commit=team.git_head_commit(self.root),
        )
        item["status"] = "planned"
        item["plan"] = GOOD_PLAN
        self.store.save(item)
        return item

    def _codex_fake(self, content="VALUE = 2\n"):
        # A sequence gives each repair cycle a *different* worktree state,
        # exactly like a real fix; a single string is a stable implementation.
        queue = list(content) if isinstance(content, (list, tuple)) else [content]
        state = {"n": 0}

        def fake_codex(prompt, workspace, mode, binary, **kwargs):
            index = min(state["n"], len(queue) - 1)
            state["n"] += 1
            (Path(workspace) / "new_feature.py").write_text(
                queue[index], encoding="utf-8")
            return "Implemented and checked."
        return fake_codex

    def _safe_usage(self):
        usage = __import__("ai_team.codex_usage",
                           fromlist=["CodexUsage", "UsageWindow"])
        return usage.CodexUsage(
            True, (usage.UsageWindow("codex", "codex primary",
                                     10.0, None),), True, "", "chatgpt")

    def _execute_first(self, item_id, codex=None):
        """Run the real execute stage so review_task has an executed item."""
        with patch.object(team, "run_codex",
                          side_effect=codex or self._codex_fake()), \
             patch.object(team, "read_codex_usage",
                          return_value=self._safe_usage()), \
             patch.object(team, "_router_generate_ex",
                          side_effect=AssertionError("no router in execute")):
            self.assertEqual(team.execute_task(self._pipeline_args(item_id)), 0)

    def _pipeline_args(self, item_id):
        return SimpleNamespace(root=str(self.root), id=item_id,
                               codex_bin="codex", timeout=10,
                               reviewer="auto", isolate=False)


class TesterReviewerPipelineTests(QualityEngineTestCase):
    # ── E: Tester finds an error; APPROVE is blocked; repair is bounded ──
    def test_tester_failure_blocks_approve_and_feeds_structured_repair(self):
        item = self._planned_task()
        tester_script = [
            ("", [{"id": "c1", "name": "run_check",
                   "arguments": {"check": "pytest"}}]),
            (TESTER_FAIL_REPORT, []),
            (TESTER_PASS_REPORT, []),
        ]
        fake_ex, _ = self._fake_ex(
            tester_script=tester_script,
            reviewer_script=[(REVIEW_APPROVE, [])],
        )
        codex = self._codex_fake(["VALUE = 2\n", "VALUE = 2\n# fixed\n"])
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex), \
             patch.object(team, "run_codex", side_effect=codex), \
             patch.object(team, "read_codex_usage",
                          return_value=self._safe_usage()):
            rc = team.continue_auto_pipeline(self.root, item["id"],
                                             "codex", 10)
        self.assertEqual(rc, 0)
        final = self.store.load(item["id"])
        # two cycles ran; completion only after tester passed
        self.assertTrue(final.get("auto_pipeline_complete"))
        self.assertEqual(final["repair_cycles"], 1)
        self.assertEqual(final["tester_status"], "pass")
        self.assertIn("TESTER_VERDICT: PASS", final["tester_report"])
        # structured findings from cycle 1 reached Codex in the repair prompt
        self.assertIn("ОШИБКИ ТЕСТЕРА", final["review_feedback"])
        self.assertIn("new_feature.py", final["review_feedback"])
        self.assertIn("VALUE должно быть 2", final["review_feedback"])
        # reviewer saw the tester block (A2)
        reviewer_tasks = [t for t in self.seen_tasks
                          if "независимое read-only ревью" in t]
        self.assertTrue(reviewer_tasks)
        self.assertTrue(any("ТЕСТЕР: " in t for t in reviewer_tasks))

    # ── E2: same bounded repair cycle in a NON-isolated worktree ──────────
    # Regression: after the first execution the worktree legitimately differs
    # from the creation baseline; the repair cycle must not treat that as
    # external drift and get stuck in "planned" (validate_plan_baseline).
    def test_repair_cycle_non_isolated_worktree_not_blocked(self):
        item = self._planned_task(isolate=False)
        tester_script = [
            ("", [{"id": "c1", "name": "run_check",
                   "arguments": {"check": "pytest"}}]),
            (TESTER_FAIL_REPORT, []),
            (TESTER_PASS_REPORT, []),
        ]
        fake_ex, _ = self._fake_ex(
            tester_script=tester_script,
            reviewer_script=[(REVIEW_APPROVE, [])],
        )
        codex = self._codex_fake(["VALUE = 2\n", "VALUE = 2\n# fixed\n"])
        self._execute_first(item["id"], codex=codex)
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex), \
             patch.object(team, "run_codex", side_effect=codex), \
             patch.object(team, "read_codex_usage",
                          return_value=self._safe_usage()):
            rc = team.continue_auto_pipeline(self.root, item["id"], "codex", 10)
        self.assertEqual(rc, 0)
        final = self.store.load(item["id"])
        self.assertTrue(final.get("auto_pipeline_complete"))
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(final["tester_status"], "pass")
        self.assertEqual(final["repair_cycles"], 1)

    def test_non_isolated_external_edit_still_blocks_repair(self):
        # The repair baseline must still detect a genuine post-execution user
        # edit; otherwise switching the drift baseline to after_paths would
        # weaken the guard instead of just moving it forward.
        item = self._planned_task(isolate=False)
        codex = self._codex_fake(["VALUE = 2\n"])
        self._execute_first(item["id"], codex=codex)
        # External edit after the last execution (not the agent's own change).
        (self.root / "new_feature.py").write_text("VALUE = 999\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            team.validate_plan_baseline(self.store.load(item["id"]), self.root)
        self.assertIn("new_feature.py", str(ctx.exception))

    # ── E: Reviewer actually uses diff/read tools (real code, not report) ──
    def test_reviewer_tool_loop_reads_actual_diff(self):
        item = self._planned_task()
        fake_ex, _ = self._fake_ex(
            tester_script=[(TESTER_PASS_REPORT, [])],
            reviewer_script=[
                ("", [{"id": "r1", "name": "git_diff", "arguments": {}}]),
                (REVIEW_APPROVE, []),
            ],
        )
        self._execute_first(item["id"])
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            self.assertEqual(team.review_task(self._pipeline_args(item["id"])), 0)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "reviewed")
        self.assertIn("инструменты: git_diff", final["review_report"])
        # review snapshot recorded (A4/B3)
        self.assertIsInstance(final.get("review_snapshot"), dict)
        self.assertIn("paths", final["review_snapshot"])

    # ── E: Tester cannot modify the project (no stage D) ──────────────
    def test_tester_cannot_modify_project(self):
        item = self._planned_task()
        target = self.root / "evil.py"
        fake_ex, _ = self._fake_ex(
            tester_script=[
                ("", [{"id": "c1", "name": "write_file",
                       "arguments": {"path": "evil.py", "content": "BAD = 1"}}]),
                (TESTER_PASS_REPORT.replace(
                    "CHECK: pytest -> PASS",
                    "CHECK: pytest -> SKIP"), []),
            ],
            reviewer_script=[(REVIEW_APPROVE, [])],
        )
        self._execute_first(item["id"])
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            self.assertEqual(team.review_task(self._pipeline_args(item["id"])), 0)
        self.assertFalse(target.exists(), "tester must never write files")
        history = (self.store.directory / "runtime" / "tool-history.jsonl")
        entries = [json.loads(line) for line in
                   history.read_text(encoding="utf-8").splitlines() if line]
        tester_calls = [call for entry in entries
                        if entry.get("stage") == "test"
                        for call in entry.get("calls") or []]
        self.assertTrue(tester_calls)
        self.assertTrue(any(call["tool"] == "write_file"
                            and not call["ok"] for call in tester_calls))

    # ── E: Reviewer cannot bypass the permission policy ───────────────
    def test_reviewer_cannot_bypass_permission_policy(self):
        item = self._planned_task()
        target = self.root / "bypass.py"
        fake_ex, _ = self._fake_ex(
            tester_script=[(TESTER_PASS_REPORT, [])],
            reviewer_script=[
                ("", [{"id": "r1", "name": "write_file",
                       "arguments": {"path": "bypass.py",
                                     "content": "X = 1"}}]),
                (REVIEW_APPROVE, []),
            ],
        )
        self._execute_first(item["id"])
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            self.assertEqual(team.review_task(self._pipeline_args(item["id"])), 0)
        self.assertFalse(target.exists())
        history = (self.store.directory / "runtime" / "tool-history.jsonl")
        entries = [json.loads(line) for line in
                   history.read_text(encoding="utf-8").splitlines() if line]
        reviewer_calls = [call for entry in entries
                          if entry.get("stage") == "review"
                          for call in entry.get("calls") or []]
        self.assertTrue(any(call["tool"] == "write_file"
                            and not call["ok"] for call in reviewer_calls))

    # ── E: two repair cycles then honest manual status ────────────────
    def test_two_repair_cycles_exhaustion(self):
        item = self._planned_task()
        fake_ex, _ = self._fake_ex(
            tester_script=[(TESTER_FAIL_REPORT, [])],
            reviewer_script=[(REVIEW_CHANGES, [])],
        )
        codex = self._codex_fake(["VALUE = 3\n", "VALUE = 4\n", "VALUE = 5\n"])
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex), \
             patch.object(team, "run_codex", side_effect=codex), \
             patch.object(team, "read_codex_usage",
                          return_value=self._safe_usage()):
            rc = team.continue_auto_pipeline(self.root, item["id"],
                                             "codex", 10)
        self.assertEqual(rc, 1)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "changes_required")
        self.assertEqual(final["repair_cycles"], team.MAX_REPAIR_CYCLES)
        self.assertEqual(team.MAX_REPAIR_CYCLES, 2)
        self.assertIn("Тестер: fail", final["error"])
        self.assertFalse(final.get("auto_pipeline_complete"))

    # ── E: Router pause during quality stage → resume works ───────────
    def test_router_pause_during_tester_keeps_resume_path(self):
        item = self._planned_task()

        def paused(*_a, **_k):
            raise team.RouterPausedError("Router остановлен для теста")

        self._execute_first(item["id"])
        with patch.object(team, "_router_generate_ex", side_effect=paused):
            with self.assertRaises(team.RouterPausedError):
                team.review_task(self._pipeline_args(item["id"]))
        paused_item = self.store.load(item["id"])
        self.assertEqual(paused_item["status"], "router_paused")
        self.assertEqual(paused_item["pause_stage"], "review")
        self.assertEqual(paused_item["tester_status"], "error")

        # resume after the router is back: tester for the same snapshot is
        # re-run only when previous status was error (never fakes a pass)
        fake_ex, _ = self._fake_ex(
            tester_script=[(TESTER_PASS_REPORT, [])],
            reviewer_script=[(REVIEW_APPROVE, [])],
        )
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            self.assertEqual(team.resume_task(self._pipeline_args(item["id"])), 0)
        resumed = self.store.load(item["id"])
        self.assertEqual(resumed["status"], "reviewed")
        self.assertEqual(resumed["tester_status"], "pass")

    # ── E: missing tools capability → honest text reviewer (no fakes) ──
    def test_missing_tools_capability_keeps_text_reviewer_mode(self):
        # Remove the tools-capable route: capability readiness fails.
        policy_path = (self.base / "config" / "ai-team" /
                       "ai-team-policy.json")
        # A free chat-only route exists, but no route with `tools` capability:
        # the Tester is honestly unavailable and the safe text Reviewer runs.
        policy_path.write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {
                role: [{"provider": "fakellm", "model": "fake-chat-1"}]
                for role in ("planner", "coder", "reviewer", "tester")
            },
        }), encoding="utf-8")
        item = self._planned_task()
        with patch.object(team, "_router_generate_ex",
                          side_effect=AssertionError("no tools route")), \
             patch.object(team, "_router_generate",
                          side_effect=self._fake_text_review(REVIEW_APPROVE)), \
             patch.object(team, "run_codex", side_effect=self._codex_fake()), \
             patch.object(team, "read_codex_usage",
                          return_value=self._safe_usage()):
            rc = team.continue_auto_pipeline(self.root, item["id"],
                                             "codex", 10)
        self.assertEqual(rc, 0)
        final = self.store.load(item["id"])
        self.assertTrue(final.get("auto_pipeline_complete"))
        # tester honestly unavailable, never simulated
        self.assertEqual(final["tester_status"], "unavailable")
        self.assertEqual(self.ex_calls["n"], 0)
        self.assertGreaterEqual(self.text_calls["n"], 1)

    # ── E: Tester infra failure doesn't kill the review stage ─────────
    def test_tester_crash_does_not_break_review(self):
        item = self._planned_task()
        fake_ex, _ = self._fake_ex(
            tester_script=[(TESTER_PASS_REPORT, [])],
            reviewer_script=[(REVIEW_APPROVE, [])],
        )
        self._execute_first(item["id"])
        with patch.object(team, "run_tester_stage",
                          side_effect=RuntimeError("disk full")), \
             patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            self.assertEqual(team.review_task(self._pipeline_args(item["id"])), 0)
        final = self.store.load(item["id"])
        self.assertEqual(final["status"], "reviewed")
        self.assertEqual(final["tester_status"], "error")
        self.assertIn("disk full", final["tester_reason"])


class TesterSnapshotTests(QualityEngineTestCase):
    # ── E/B3: snapshot invalidation + restart reuse ───────────────────
    def test_snapshot_mismatch_reruns_and_match_reuses(self):
        baseline = team.git_status_paths(self.root)
        item = self.store.create("Snap", "Check snapshot rules.", baseline)
        item["status"] = "executed"
        item["after_paths"] = []
        item["after_hashes"] = {}
        self.store.save(item)
        workspace = self.root

        script = [(TESTER_FAIL_REPORT, [])]
        fake_ex, _ = self._fake_ex(tester_script=script,
                                   reviewer_script=[(REVIEW_APPROVE, [])])
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            first = team.run_tester_stage(self.root, item, workspace)
        self.assertEqual(first["status"], "fail")
        # persist as the review stage would, then simulate a restart
        team.attach_tester_results(item, first)
        self.store.save(item)
        item = self.store.load(item["id"])

        # identical snapshot (restart between stages) → reuse, no router call
        with patch.object(team, "_router_generate_ex",
                          side_effect=AssertionError("must reuse")):
            reused = team.run_tester_stage(self.root, item, workspace)
        self.assertTrue(reused.get("reused"))
        self.assertEqual(reused["status"], "fail")

        # changed worktree → old verdict invalid → full re-run (B3)
        (workspace / "new_file.py").write_text("X = 1\n", encoding="utf-8")
        script2 = [(TESTER_PASS_REPORT, [])]
        fake2, _ = self._fake_ex(tester_script=script2,
                                 reviewer_script=[(REVIEW_APPROVE, [])])
        with patch.object(team, "_router_generate_ex", side_effect=fake2):
            second = team.run_tester_stage(self.root, item, workspace)
        self.assertFalse(second.get("reused"))
        self.assertEqual(second["status"], "pass")

    # ── E: parse rules — PASS requires confirmed checks ───────────────
    def test_pass_without_checks_is_not_success(self):
        parsed = team.parse_tester_report("TESTER_VERDICT: PASS\n")
        self.assertEqual(parsed["verdict"], "PASS")
        self.assertEqual(parsed["checks"], [])
        # run_tester_stage maps PASS-without-checks to incomplete
        baseline = team.git_status_paths(self.root)
        item = self.store.create("Parse", "Check parsing.", baseline)
        workspace = self.root
        fake_ex, _ = self._fake_ex(
            tester_script=[("TESTER_VERDICT: PASS\n", [])],
            reviewer_script=[(REVIEW_APPROVE, [])],
        )
        with patch.object(team, "_router_generate_ex", side_effect=fake_ex):
            result = team.run_tester_stage(self.root, item, workspace)
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("CHECK", result["reason"])

    def test_parse_tester_report_extracts_findings(self):
        parsed = team.parse_tester_report(TESTER_FAIL_REPORT)
        self.assertEqual(parsed["verdict"], "FAIL")
        self.assertEqual(parsed["checks"][0]["name"], "pytest")
        self.assertEqual(parsed["findings"][0]["file"], "new_feature.py")
        self.assertIn("VALUE должно быть 2",
                      parsed["findings"][0]["expected"])
        # conflicting verdicts are not trusted
        bad = team.parse_tester_report(
            "TESTER_VERDICT: PASS\nTESTER_VERDICT: FAIL\n")
        self.assertIsNone(bad["verdict"])

    # ── E: prompt rendering for Codex repair ──────────────────────────
    def test_execution_prompt_contains_structured_fix_list(self):
        item = {
            "request": "req", "plan": GOOD_PLAN,
            "execution_report": "Implemented.",
            "baseline_paths": [], "tester_status": "fail",
            "tester_findings": [{
                "file": "a.py", "location": "line 3",
                "error": "off-by-one", "check": "pytest FAILED",
                "expected": "index < len",
            }],
            "tester_reason": "",
        }
        prompt = team.build_execution_prompt(item)
        self.assertIn("ОШИБКИ НЕЗАВИСИМОГО ТЕСТЕРА", prompt)
        self.assertIn("off-by-one", prompt)
        self.assertIn("index < len", prompt)
        # review prompt carries tester results too (A2)
        review_prompt = team.build_review_prompt(item, ["a.py"])
        self.assertIn("РЕЗУЛЬТАТЫ НЕЗАВИСИМОГО ТЕСТЕРА", review_prompt)
        self.assertIn("ТЕСТЕР: fail", review_prompt)


class TesterRedactionTests(QualityEngineTestCase):
    """#251b: Tester text is model output; secrets in it must not reach the task JSON."""

    def _attach(self, item, report, reason="", findings=None, checks=None):
        team.attach_tester_results(item, {
            "status": "pass", "report": report, "reason": reason,
            "checks": checks or [], "findings": findings or [],
            "files": [], "snapshot": {}, "iterations": 1, "tools_used": [],
        })
        self.store.save(item)
        return self.store.load(item["id"])

    def test_tester_report_secret_redacted_before_persist(self):
        baseline = team.git_status_paths(self.root)
        item = self.store.create("Secret tester", "Check redaction.", baseline)
        item["status"] = "executed"
        secret = "sk-live-" + "a" * 24
        report = (
            "Проверил изменения.\n"
            "TESTER_VERDICT: PASS\n"
            "CHECK: pytest -> PASS\n"
            f"NOTE: в конфиге был виден ключ {secret}\n"
        )
        stored = self._attach(item, report)
        self.assertEqual(stored["tester_status"], "pass")
        self.assertNotIn(secret, stored["tester_report"])
        self.assertIn("[redacted]", stored["tester_report"])
        self.assertIn("TESTER_VERDICT: PASS", stored["tester_report"])

    def test_tester_reason_and_findings_secrets_redacted(self):
        baseline = team.git_status_paths(self.root)
        item = self.store.create("Secret tester findings", "Check redaction.", baseline)
        item["status"] = "executed"
        secret = "ghp_" + "b" * 28
        stored = self._attach(
            item,
            "TESTER_VERDICT: FAIL\nCHECK: pytest -> FAIL\n",
            reason=f"router error with key {secret}",
            findings=[{"file": "a.txt", "error": f"token {secret}", "expected": "ok"}],
            checks=[{"name": f"pytest {secret}", "result": "FAIL"}],
        )
        blob = json.dumps(stored, ensure_ascii=False)
        self.assertNotIn(secret, blob)
        self.assertIn("[redacted]", stored["tester_reason"])
        self.assertIn("[redacted]", stored["tester_findings"][0]["error"])
        self.assertIn("[redacted]", stored["tester_checks"][0]["name"])

    def test_clean_tester_report_preserved_byte_for_byte(self):
        baseline = team.git_status_paths(self.root)
        item = self.store.create("Clean tester", "Check clean.", baseline)
        item["status"] = "executed"
        report = "TESTER_VERDICT: PASS\nCHECK: pytest -> PASS\nВсё ок.\n"
        stored = self._attach(item, report)
        self.assertEqual(stored["tester_report"], report)

    def test_tester_report_json_container_redacted(self):
        baseline = team.git_status_paths(self.root)
        item = self.store.create("JSON tester", "Check json redaction.", baseline)
        item["status"] = "executed"
        secret = "super " + "." * 3 + "alue"
        report = (
            "TESTER_VERDICT: PASS\n"
            f'CONFIG: {{"api_key": "{secret}"}}\n'
        )
        stored = self._attach(item, report)
        self.assertNotIn(secret, stored["tester_report"])
        self.assertRegex(stored["tester_report"], r"(?i)\[redact(?:ed|ED)\]")


class ProjectMemoryPromptTests(unittest.TestCase):
    """Project Memory должна доходить до промптов исполнителя и ревьюера
    (ранее переменная загружалась, но не вставлялась в промпт)."""

    def test_execution_prompt_carries_project_memory(self):
        import importlib.util as _ilu
        from pathlib import Path as _P
        root = _P(__file__).resolve().parents[1]
        spec = _ilu.spec_from_file_location(
            "_t_mem_team", root / ".codex" / "tools" / "ai_team_orchestrator.py")
        team = _ilu.module_from_spec(spec)
        spec.loader.exec_module(team)
        item = {
            "request": "x", "plan": "p", "baseline_paths": [],
            "execution_report": "r",
            "project_memory_context": "MEMORY-CANARY-42",
        }
        self.assertIn("MEMORY-CANARY-42", team.build_execution_prompt(item))
        self.assertIn("MEMORY-CANARY-42",
                      team.build_review_prompt(item, ["a.py"]))
        # Без контекста — явный дефолт, а не KeyError/пустота.
        bare = {"request": "x", "plan": "p", "baseline_paths": [],
                "execution_report": "r"}
        self.assertIn("пока пуста", team.build_execution_prompt(bare))

    def test_with_project_memory_does_not_mutate_stored_item(self):
        import importlib.util as _ilu
        from pathlib import Path as _P
        import tempfile as _tf
        root = _P(__file__).resolve().parents[1]
        spec = _ilu.spec_from_file_location(
            "_t_mem_team2", root / ".codex" / "tools" / "ai_team_orchestrator.py")
        team = _ilu.module_from_spec(spec)
        spec.loader.exec_module(team)
        item = {"request": "q", "baseline_paths": []}
        with _tf.TemporaryDirectory() as td:
            enriched = team._with_project_memory(item, _P(td))
        self.assertIn("project_memory_context", enriched)
        self.assertNotIn("project_memory_context", item,
                         "поле не должно попадать в сохраняемый item")


class ExecuteRouterPauseContractTests(QualityEngineTestCase):
    """RouterPausedError на стадии execute даёт router_paused, не failed.

    Контракт классификации одинаков для plan/review/resume; execute обязан
    классифицировать так же, иначе задача выпадает из авто-очереди и
    получает ложный intervention вместо восстановимой паузы.
    """

    def test_router_pause_during_execute_marks_router_paused_not_failed(self):
        item = self._planned_task(auto_pipeline=False)
        with patch.object(team, "run_codex",
                          side_effect=team.RouterPausedError(
                              "ROUTER_STOP:no_free_routes:x")), \
             patch.object(team, "_router_generate_ex",
                          side_effect=AssertionError("no router in execute")):
            with self.assertRaises(team.RouterPausedError):
                team.execute_task(self._pipeline_args(item["id"]))
        saved = self.store.load(item["id"])
        self.assertEqual(saved["status"], "router_paused")
        self.assertEqual(saved.get("pause_stage"), "execute")

    def test_quota_blocked_during_execute_still_marks_quota_paused(self):
        """Существующий контракт квоты не регрессирует."""
        item = self._planned_task(auto_pipeline=False)
        with patch.object(team, "run_codex",
                          side_effect=team.CodexQuotaBlocked("quota")), \
             patch.object(team, "_router_generate_ex",
                          side_effect=AssertionError("no router in execute")):
            with self.assertRaises(team.CodexQuotaBlocked):
                team.execute_task(self._pipeline_args(item["id"]))
        saved = self.store.load(item["id"])
        self.assertEqual(saved["status"], "quota_paused")
        self.assertEqual(saved.get("pause_stage"), "execute")


if __name__ == "__main__":
    unittest.main()
