"""AUTONOMY 2.0 / O3 (Part A): Tool Runtime inside PLAN and RUN.

Covers the A5 acceptance list:
- a real Tool Runtime call from plan and from run (via the shared stage loop),
- inter-iteration persistence (JSONL history + task-record metadata),
- restart recovery (metadata survives reload through TaskStore),
- forbidden-tool refusal inside the narrowed execute research policy,
- missing capability / missing free route → honest refusal or text fallback,
- limits (endless tool model stops the loop), cancellation,
- zero paid calls and no old-text-mode regression.
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / ".codex/tools/ai_team_orchestrator.py"
spec = importlib.util.spec_from_file_location("ai_team_orchestrator_stage_research", MODULE)
team = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(team)

from ai_team.provider_platform import ProviderRegistry  # noqa: E402
from ai_team.task_store import TaskStore  # noqa: E402

GOOD_PLAN = (
    "1. Задача\n2. Анализ\n3. Разрешённые к изменению файлы\n"
    "- `new_feature.py`\n4. Этапы\n5. Проверки"
)


def _configure_tools_route(config_home: Path, *, with_key: bool = True,
                           capability: str = "tools") -> None:
    """Owner-style setup: dynamic free provider + explicit allow-list pair."""
    registry = ProviderRegistry()
    registry.add_provider(
        "fakellm", "FakeLLM",
        base_url="https://example.invalid/v1",
        api_key_env="FAKELLM_API_KEY", billing_type="free",
    )
    registry.add_model("fakellm", "fake-tools-1",
                       capabilities=("chat", capability))
    policy_dir = config_home / "ai-team"
    policy_dir.mkdir(parents=True, exist_ok=True)
    routes = {role: [{"provider": "fakellm", "model": "fake-tools-1"}]
              for role in ("planner", "coder")}
    (policy_dir / "ai-team-policy.json").write_text(
        json.dumps({"schema_version": 1, "router_free_routes": routes}),
        encoding="utf-8")
    if with_key:
        os.environ["FAKELLM_API_KEY"] = "sk-fake-test-key"


def _fake_ex(script):
    """Patch target for _router_generate_ex: scripted tool-calling model.

    script: list of (text, tool_calls) — replayed, last entry repeats.
    Returns (fake, counter_dict).
    """
    state = {"calls": 0}

    def fake(root, role, prompt, system, max_output_tokens, task_id=None,
             messages=None, tools=None):
        index = min(state["calls"], len(script) - 1)
        state["calls"] += 1
        text, tool_calls = script[index]
        return (text, f"{role}/fakellm/fake-tools-1",
                tuple(tool_calls), 12, 6)

    return fake, state


class StageToolResearchTests(unittest.TestCase):
    def setUp(self):
        self._env_patcher = patch.dict(os.environ, {
            "FAKELLM_API_KEY": "sk-fake-test-key",
        })
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)
        self._old_key = os.environ.pop("FAKELLM_API_KEY", None)

    def tearDown(self):
        os.environ.pop("FAKELLM_API_KEY", None)
        if self._old_key is not None:
            os.environ["FAKELLM_API_KEY"] = self._old_key

    def _base_env(self, td: Path, *, with_key: bool = True,
                  capability: str = "tools"):
        config = Path(td) / "config"
        state = Path(td) / "state"
        env_patch = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(config),
            "XDG_STATE_HOME": str(state),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        if with_key or capability:
            _configure_tools_route(config, with_key=with_key,
                                   capability=capability)
        if not with_key:
            os.environ.pop("FAKELLM_API_KEY", None)
        root = Path(td) / "repo"
        root.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / "AGENTS.md").write_text(
            "Local-only test rules. Do not access secrets.", encoding="utf-8")
        return root, config

    def _create_plan(self, root: Path, *, research: str, planner: str = "auto"):
        task_file = Path(root) / "task.txt"
        task_file.write_text("Add a harmless local feature.", encoding="utf-8")
        args = SimpleNamespace(
            root=str(root), task_file=str(task_file), title="Stage research",
            planner=planner, reviewer="auto", allow_router=False,
            codex_bin="codex", timeout=10, research=research,
            isolate=True,
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = team.create_plan(args)
        return rc, stderr.getvalue()

    # ── A5: real Tool Runtime call from PLAN ──────────────────────────
    def test_plan_research_executes_tool_and_persists_everything(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)
            fake, state = _fake_ex([
                ( "", [{"id": "c1", "name": "repo_list_dir", "arguments": {}}]),
                (GOOD_PLAN, []),
            ])
            with patch.object(team, "_router_generate_ex", side_effect=fake), \
                 patch.object(team, "_router_generate",
                              side_effect=AssertionError(
                                  "text path must not run when tools work")):
                rc, _ = self._create_plan(root, research="auto")
            self.assertEqual(rc, 0)
            self.assertEqual(state["calls"], 2)  # tool turn + final turn

            item = TaskStore(root).list()[0]
            self.assertEqual(item["status"], "planned")
            meta = item["plan_research"]
            self.assertEqual(meta["status"], "final")
            self.assertEqual(meta["mode"], "auto")
            self.assertIn("repo_list_dir", meta["tools_used"])
            self.assertGreaterEqual(meta["iterations"], 2)

            history = (TaskStore(root).directory / "runtime" /
                       "tool-history.jsonl")
            entries = [json.loads(line) for line in
                       history.read_text(encoding="utf-8").splitlines() if line]
            self.assertTrue(entries)
            self.assertTrue(all(e.get("task_id") == item["id"] for e in entries))
            self.assertTrue(all(e.get("stage") == "plan" for e in entries))
            self.assertTrue(any(e.get("event") == "tool_calls" for e in entries))
            self.assertTrue(any(e.get("event") == "final" for e in entries))
            # restart recovery: everything readable from a fresh store load
            fresh = TaskStore(root).load(item["id"])
            self.assertEqual(fresh["plan_research"]["status"], "final")

    # ── A5: no old-text-mode regression (honest fallback) ─────────────
    def test_plan_research_falls_back_to_text_without_tools_route(self):
        with tempfile.TemporaryDirectory() as td:
            # Free route exists, but the model has no explicit 'tools'
            # capability → preflight refuses honestly and the legacy text
            # path (A5 non-regression) produces the plan.
            root, _ = self._base_env(td, capability="chat")
            text_calls = {"n": 0}

            def fake_text(root_, role, prompt, system, max_tokens, task_id=None):
                text_calls["n"] += 1
                return GOOD_PLAN, "fakellm/fake-tools-1"

            with patch.object(team, "_router_generate", side_effect=fake_text), \
                 patch.object(team, "_router_generate_ex",
                              side_effect=AssertionError(
                                  "tools must not be attempted without capability")):
                rc, err = self._create_plan(root, research="auto")
            self.assertEqual(rc, 0, err)
            self.assertIn("текстовый режим", err)
            self.assertEqual(text_calls["n"], 1)
            item = TaskStore(root).list()[0]
            self.assertEqual(item["plan_research"]["status"], "text_fallback")
            self.assertTrue(item["plan_research"]["reason"])

    # ── A5: strict tools mode refuses honestly ────────────────────────
    def test_plan_research_strict_refuses_when_tools_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td, capability="chat")
            with patch.object(team, "_router_generate",
                              side_effect=AssertionError("no text fallback")):
                with self.assertRaises(RuntimeError) as ctx:
                    self._create_plan(root, research="tools")
            self.assertIn("Инструментальный режим обязателен", str(ctx.exception))
            item = TaskStore(root).list()[0]
            self.assertEqual(item["status"], "plan_failed")
            self.assertIn("Инструментальный режим обязателен", item["error"])

    # ── A5: research=off keeps the legacy path only ───────────────────
    def test_plan_research_off_skips_tools_entirely(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)
            text_calls = {"n": 0}

            def fake_text(root_, role, prompt, system, max_tokens, task_id=None):
                text_calls["n"] += 1
                return GOOD_PLAN, "gemini/gemini-3.5-flash-lite"

            with patch.object(team, "_router_generate", side_effect=fake_text), \
                 patch.object(team, "_router_generate_ex",
                              side_effect=AssertionError("research=off")):
                rc, _ = self._create_plan(root, research="off")
            self.assertEqual(rc, 0)
            self.assertEqual(text_calls["n"], 1)
            item = TaskStore(root).list()[0]
            self.assertEqual(item["plan_research"]["status"], "off")

    # ── A5: provider_error propagates the ORIGINAL exception ──────────
    def test_plan_research_propagates_original_router_error(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)

            def broken(*_args, **_kwargs):
                raise RuntimeError("Router остановлен (RuntimeError): отказ")

            text_calls = {"n": 0}

            def fake_text(*_a, **_k):
                text_calls["n"] += 1
                return GOOD_PLAN, "x"

            with patch.object(team, "_router_generate_ex", side_effect=broken), \
                 patch.object(team, "_router_generate", side_effect=fake_text):
                with self.assertRaises(RuntimeError) as ctx:
                    self._create_plan(root, research="auto")
            self.assertIn("Router остановлен", str(ctx.exception))
            self.assertEqual(text_calls["n"], 0)  # never pretend with text
            item = TaskStore(root).list()[0]
            self.assertEqual(item["status"], "plan_failed")

    # ── A5: limits stop an endless tool model ─────────────────────────
    def test_plan_research_limits_stop_endless_tool_model(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)
            endless = [("", [{"id": "c1", "name": "repo_list_dir",
                              "arguments": {}}])]
            fake, state = _fake_ex(endless)
            with patch.object(team, "_router_generate_ex", side_effect=fake):
                with self.assertRaises(RuntimeError) as ctx:
                    self._create_plan(root, research="auto")
            self.assertIn("исследование не завершилось", str(ctx.exception))
            self.assertLessEqual(state["calls"], 8)
            item = TaskStore(root).list()[0]
            self.assertEqual(item["status"], "plan_failed")

    # ── A5: cancellation is correct and cheap ─────────────────────────
    def test_stage_loop_reports_cancellation_without_router_calls(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)
            fake, state = _fake_ex([("x", [])])
            with patch.object(team, "_router_generate_ex", side_effect=fake):
                outcome = team.run_stage_tool_loop(
                    root, {"id": "0123456789ab"}, stage="plan",
                    role="planner", system="s", task="t",
                    cancel=lambda: True)
            self.assertEqual(outcome["status"], "cancelled")
            self.assertEqual(state["calls"], 0)

    # ── A5: missing key → not ready, honest reason ────────────────────
    def test_missing_provider_key_blocks_tools_route(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td, with_key=False)
            from ai_team.route_readiness import capability_readiness
            report = capability_readiness(root, "tools", roles=("planner",))
            self.assertEqual(report["verdict"], "UNAVAILABLE")
            self.assertTrue(any("API-ключ" in r for r in report["reasons"]))
            self.assertNotIn("sk-fake", json.dumps(report, ensure_ascii=False))

    # ── A5: capability present but not for this role's free list ──────
    def test_capability_without_free_allowlist_is_not_ready(self):
        with tempfile.TemporaryDirectory() as td:
            root, config = self._base_env(td)
            (config / "ai-team" / "ai-team-policy.json").write_text(
                json.dumps({"schema_version": 1, "router_free_routes": {
                    "reviewer": [{"provider": "fakellm",
                                  "model": "fake-tools-1"}]}}),
                encoding="utf-8")
            from ai_team.route_readiness import capability_readiness
            report = capability_readiness(root, "tools", roles=("planner",))
            self.assertEqual(report["verdict"], "UNAVAILABLE")
            self.assertTrue(any("allow-list" in r for r in report["reasons"]))

    # ── A5: RUN — real Tool Runtime call before Codex ─────────────────
    def test_execution_research_runs_tools_and_reaches_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)
            store = TaskStore(root)
            baseline = team.git_status_paths(root)
            item = store.create("Exec research", "Create a local module.",
                                baseline, team.hash_dirty_paths(root, baseline))
            item["status"] = "planned"
            item["plan"] = GOOD_PLAN
            store.save(item)

            fake, state = _fake_ex([
                ("", [{"id": "c1", "name": "git_status", "arguments": {}}]),
                ("Исследование готово: git status собран.", []),
            ])
            captured = {}

            def fake_codex(prompt, workspace, mode, binary, **kwargs):
                captured["prompt"] = prompt
                (Path(workspace) / "new_feature.py").write_text(
                    "VALUE = 2\n", encoding="utf-8")
                return "Implemented."

            usage = __import__("ai_team.codex_usage",
                               fromlist=["CodexUsage", "UsageWindow"])
            safe_usage = usage.CodexUsage(
                True, (usage.UsageWindow("codex", "codex primary",
                                         10.0, None),), True, "", "chatgpt")
            with patch.object(team, "_router_generate_ex", side_effect=fake), \
                 patch.object(team, "run_codex", side_effect=fake_codex), \
                 patch.object(team, "read_codex_usage", return_value=safe_usage):
                rc = team.execute_task(SimpleNamespace(
                    root=str(root), id=item["id"], codex_bin="codex",
                    timeout=10, isolate=False))
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(state["calls"], 2)
            self.assertIn("ПРЕДВАРИТЕЛЬНОЕ ИССЛЕДОВАНИЕ", captured["prompt"])
            self.assertIn("git status собран", captured["prompt"])
            final = store.load(item["id"])
            self.assertEqual(final["status"], "executed")
            self.assertEqual(final["execution_research"]["status"], "final")
            self.assertIn("git_status", final["execution_research"]["tools_used"])

            history = (store.directory / "runtime" / "tool-history.jsonl")
            entries = [json.loads(line) for line in
                       history.read_text(encoding="utf-8").splitlines() if line]
            self.assertTrue(any(
                e.get("stage") == "execute_research"
                and e.get("task_id") == item["id"] for e in entries))

    # ── A5: forbidden tool inside narrowed execute policy ─────────────
    def test_execution_research_forbidden_tool_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td)
            store = TaskStore(root)
            baseline = team.git_status_paths(root)
            item = store.create("Exec forbidden", "Try to write a file.",
                                baseline, team.hash_dirty_paths(root, baseline))
            item["status"] = "planned"
            item["plan"] = GOOD_PLAN
            store.save(item)
            target = root / "evil_new.py"

            fake, _state = _fake_ex([
                ("", [{"id": "c1", "name": "write_file",
                       "arguments": {"path": "evil_new.py",
                                     "content": "BAD = 1"}}]),
                ("Попытка записи отклонена политикой.", []),
            ])
            captured = {}

            def fake_codex(prompt, workspace, mode, binary, **kwargs):
                captured["prompt"] = prompt
                return "Implemented."

            usage = __import__("ai_team.codex_usage",
                               fromlist=["CodexUsage", "UsageWindow"])
            safe_usage = usage.CodexUsage(
                True, (usage.UsageWindow("codex", "codex primary",
                                         10.0, None),), True, "", "chatgpt")
            with patch.object(team, "_router_generate_ex", side_effect=fake), \
                 patch.object(team, "run_codex", side_effect=fake_codex), \
                 patch.object(team, "read_codex_usage", return_value=safe_usage):
                rc = team.execute_task(SimpleNamespace(
                    root=str(root), id=item["id"], codex_bin="codex",
                    timeout=10, isolate=False))
            self.assertEqual(rc, 0)
            self.assertFalse(target.exists(),
                             "forbidden write_file must not create files")
            history = (store.directory / "runtime" / "tool-history.jsonl")
            entries = [json.loads(line) for line in
                       history.read_text(encoding="utf-8").splitlines() if line]
            tool_entries = [e for e in entries
                            if e.get("event") == "tool_calls"
                            and e.get("stage") == "execute_research"]
            self.assertTrue(tool_entries)
            self.assertFalse(tool_entries[0]["calls"][0]["ok"])

    # ── A5: execute research unavailable → Codex still runs ───────────
    def test_execution_research_unavailable_never_blocks_codex(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._base_env(td, capability="chat")
            store = TaskStore(root)
            baseline = team.git_status_paths(root)
            item = store.create("Exec no research", "Plain task.",
                                baseline, team.hash_dirty_paths(root, baseline))
            item["status"] = "planned"
            item["plan"] = GOOD_PLAN
            store.save(item)
            captured = {}

            def fake_codex(prompt, workspace, mode, binary, **kwargs):
                captured["prompt"] = prompt
                return "Implemented."

            usage = __import__("ai_team.codex_usage",
                               fromlist=["CodexUsage", "UsageWindow"])
            safe_usage = usage.CodexUsage(
                True, (usage.UsageWindow("codex", "codex primary",
                                         10.0, None),), True, "", "chatgpt")
            stderr = io.StringIO()
            with patch.object(team, "_router_generate_ex",
                              side_effect=AssertionError("not ready")), \
                 patch.object(team, "run_codex", side_effect=fake_codex), \
                 patch.object(team, "read_codex_usage", return_value=safe_usage), \
                 contextlib.redirect_stderr(stderr):
                rc = team.execute_task(SimpleNamespace(
                    root=str(root), id=item["id"], codex_bin="codex",
                    timeout=10, isolate=False))
            self.assertEqual(rc, 0)
            self.assertNotIn("ПРЕДВАРИТЕЛЬНОЕ ИССЛЕДОВАНИЕ", captured["prompt"])
            self.assertIn("недоступны", stderr.getvalue())
            final = store.load(item["id"])
            self.assertEqual(final["status"], "executed")
            self.assertEqual(final["execution_research"]["status"],
                             "unavailable")

    # ── A5: task-record metadata validation ───────────────────────────
    def test_task_store_rejects_corrupt_research_metadata(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict(os.environ, {"XDG_STATE_HOME": td}):
            root = Path(td) / "repo"
            root.mkdir()
            store = TaskStore(root)
            item = store.create("Meta", "Check metadata validation.", [])
            item["plan_research"] = "not-a-dict"
            with self.assertRaises(Exception) as ctx:
                store.save(item)
            self.assertIn("plan_research", str(ctx.exception))

            item2 = store.create("Meta2", "Check text bounds.", [])
            item2["execution_research"] = {"status": "final",
                                           "text": "x" * 20_001}
            with self.assertRaises(Exception) as ctx2:
                store.save(item2)
            self.assertIn("execution_research", str(ctx2.exception))


class PlannerTpmTests(unittest.TestCase):
    def setUp(self):
        import llm_router
        self.router = llm_router
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.root), "XDG_STATE_HOME": str(self.root),
        }))
        _configure_tools_route(self.root)
        ProviderRegistry().update_model("fakellm", "fake-tools-1", tokens_per_minute=8000)
        cfg = llm_router.default_config()
        cfg["roles"]["planner"] = [{"provider": "fakellm", "model": "fake-tools-1"}]
        cfg["limits"].update(max_output_tokens=4000, timeout_seconds=180)
        llm_router.save_config(cfg)
        self.item = {"id": "0123456789", "request": "Describe this project."}

    def test_index_fits_and_second_turn_survives_full_window(self):
        from ai_team.router_diagnostics import read_errors
        (self.root / "AGENTS.md").write_text("Keep these instructions.")
        self.item.update(project_intelligence="x" * 18000, _planner_profile={})
        def expire_window(seconds):
            self.assertEqual(seconds, 1)
            path = self.router.usage_path()
            data = json.loads(path.read_text())
            for day in data.values():
                for event in day["events"]:
                    event["at"] = "2000-01-01T00:00:00+00:00"
            path.write_text(json.dumps(data))

        with patch.object(team, "format_profile", side_effect=lambda profile, max_chars, query: "z"*max_chars), \
                patch.object(self.router.ModelRouter, "_call", side_effect=[
                    ("", 3400, 100, 3500, ({"id":"a","name":"repo_list_dir","arguments":{}},)),
                    (GOOD_PLAN, 3700, 100, 3800, ()),
                ]) as send, patch.object(team.time, "sleep", side_effect=expire_window) as wait:
            plan, meta = team.router_plan(self.root, self.item)
        self.assertIn(GOOD_PLAN, plan)
        self.assertEqual(meta["calls"], 1)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(wait.call_count, 61)
        self.assertEqual(read_errors(task_id=self.item["id"])[0]["error_type"], "LocalTPMBusy")
        for call in send.call_args_list:
            text = "\n".join(m["content"] or "" for m in call.kwargs["messages"])
            self.assertIn("Keep these instructions.", text)
            self.assertIn(self.item["request"], text)
            self.assertLessEqual((len(text)+len(call.args[3])+1)//2 + call.args[4], 8000)

    def test_impossible_input_does_not_wait_or_send(self):
        from ai_team.router_diagnostics import read_errors
        self.item["request"] = "a " * 9000
        with patch.object(self.router.ModelRouter, "_call") as send, patch.object(team.time, "sleep") as wait:
            with self.assertRaisesRegex(RuntimeError, "не помещается"):
                team.router_plan(self.root, self.item)
        send.assert_not_called()
        wait.assert_not_called()
        row = read_errors(task_id=self.item["id"])[0]
        self.assertEqual(row["phase"], "local_budget")
        self.assertEqual(row["error_type"], "LocalTPMTooLarge")
        self.assertEqual(row["error_category"], "rate_limit")
        self.assertIsNone(row["http_status"])
        from ai_team.router_diagnostics import format_error
        self.assertIn("запрос больше минутного лимита", format_error(row))

    def test_busy_first_route_falls_through_before_waiting(self):
        from ai_team.router_diagnostics import read_errors
        registry = ProviderRegistry()
        registry.add_model("fakellm", "second", capabilities=("chat", "tools"))
        cfg = self.router.load_config()
        cfg["roles"]["planner"].append({"provider": "fakellm", "model": "second"})
        self.router.save_config(cfg)
        policy = self.root / "ai-team" / "ai-team-policy.json"
        policy.write_text(json.dumps({"schema_version": 1, "router_free_routes": cfg["roles"]}))
        ledger = self.router.BudgetLedger()
        ticket = ledger.reserve(7900, cfg["limits"], provider="fakellm", model="fake-tools-1",
                                catalog_provider=True)
        ledger.settle(ticket, 7900, "success")
        with patch.object(self.router.ModelRouter, "_call",
                          return_value=(GOOD_PLAN, 10, 10, 20, ())) as send, \
                patch.object(team.time, "sleep") as wait:
            plan, _ = team.router_plan(self.root, self.item)
        self.assertIn(GOOD_PLAN, plan)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[1], "second")
        wait.assert_not_called()
        self.assertEqual(read_errors(task_id=self.item["id"])[0]["error_type"], "LocalTPMBusy")

    def test_response_cap_respects_remaining_space(self):
        with patch.object(self.router.ModelRouter, "_call",
                          return_value=(GOOD_PLAN, 6000, 10, 6010, ())) as send:
            self.router.ModelRouter().generate("planner", "a " * 6000, max_output_tokens=4000)
        self.assertEqual(send.call_args.args[4], 2000)


if __name__ == "__main__":
    unittest.main()
