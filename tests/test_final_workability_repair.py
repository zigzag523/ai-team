"""Regression tests for the FINAL WORKABILITY REPAIR defects (main 4ff3657).

Each test pins one confirmed end-to-end failure:
- tool-loop assistant history lacked `tool_calls[].type="function"` (HTTP 400);
- adapter rejected tool-call turns that omit the optional `content` key;
- adapter silently dropped a separate `system` prompt when `messages` were sent;
- status-free empty/no-content free-route responses never fell through to the
  next approved route (only transport/5xx uncertainty is terminal);
- mid-loop HTTP 403 on the Planner tools route never reached the text fallback;
- the literal read-only plan sentinel (with a period, exactly as the prompt
  prints it) failed plan validation; bold unnumbered headings leaked paths;
- `_router_generate` strips the trailing newline → `git apply` rejects every
  Router patch; `apply-router-patch` never persisted `allowed_paths`;
- `run` left status `interrupted` + stale `active_stage="plan"` and lost
  `planner_research` when planning failed;
- Tester Router pause became `tester_status="error"`/repair cycles instead of
  pausing as `router_paused` with an honest error record;
- Dispatcher re-dispatched completed auto-pipeline tasks and `watch` spun
  forever on `auto_pipeline_complete` / `pause_requested`.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_team():
    spec = importlib.util.spec_from_file_location(
        "_t_final_workability_team", ROOT / ".codex" / "tools" / "ai_team_orchestrator.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


team = load_team()


def git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Tests"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "tests@example.invalid"], check=True)


VALID_PATCH = "".join((
    "diff --git a/app.py b/app.py\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,2 +1,6 @@\n"
    " def add(a: int, b: int) -> int:\n"
    "     return a + b\n"
    "+\n"
    "+\n"
    "+def multiply(a: int, b: int) -> int:\n"
    "+    return a * b\n"
    "diff --git a/tests/test_app.py b/tests/test_app.py\n"
    "--- a/tests/test_app.py\n"
    "+++ b/tests/test_app.py\n"
    "@@ -2,3 +2,8 @@ from app import add\n"
    " \n"
    " def test_add():\n"
    "     assert add(1, 2) == 3\n"
    "+\n"
    "+\n"
    "+def test_multiply():\n"
    "+    from app import multiply\n"
    "+    assert multiply(3, 4) == 12\n"
))


PLAN_WITH_FILES = (
    "1. Критерии готовности.\n"
    "Добавить multiply и тест.\n"
    "3. Разрешённые к изменению файлы\n"
    "- `app.py`\n"
    "- `tests/test_app.py`\n"
    "4. Этапы реализации.\n"
    "Добавить функцию и тест.\n"
)


# ── Tool Runtime / provider adapter ────────────────────────────────────────

class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self, _limit: int) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class AdapterToolTurnTests(unittest.TestCase):
    def _complete(self, payload, *, messages=(), system="SYS"):
        from ai_team.provider_platform import (
            ModelSpec, OpenAICompatibleAdapter, ProviderRequest,
        )
        adapter = OpenAICompatibleAdapter()
        seen = []

        def opener(request, timeout=None):
            seen.append(request)
            return _FakeResponse(payload)

        provider = {"id": "p", "base_url": "https://example.invalid/v1",
                    "protocol": "openai-compatible"}
        spec = ModelSpec(provider="p", model_id="m", display_name="m",
                         protocol="openai-compatible",
                         capabilities=frozenset({"chat", "tools"}))
        request = ProviderRequest(
            model="m", prompt="hi", system=system, max_output_tokens=64,
            timeout_seconds=15, required_capabilities=frozenset({"chat"}),
            messages=tuple(messages),
        )
        return adapter.complete(provider, "key", request, opener, spec), seen

    @staticmethod
    def _body(request):
        return json.loads(request.data.decode("utf-8"))

    def test_tool_call_message_without_content_key_is_accepted(self):
        payload = {"choices": [{
            "finish_reason": "tool_calls",
            "message": {"role": "assistant", "tool_calls": [{
                "id": "tc1", "type": "function",
                "function": {"name": "repo_status", "arguments": "{}"},
            }]},
        }]}
        response, _ = self._complete(payload)
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0]["name"], "repo_status")
        self.assertEqual(response.text, "")

    def test_message_without_content_or_tool_calls_still_rejected(self):
        from ai_team.provider_platform import AdapterError
        payload = {"choices": [{"message": {"role": "assistant"}}]}
        with self.assertRaises(AdapterError) as ctx:
            self._complete(payload)
        self.assertEqual(ctx.exception.category, "unsupported_format")

    def test_separate_system_prompt_is_prepended_to_messages(self):
        payload = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        _, seen = self._complete(
            payload,
            messages=({"role": "user", "content": "do it"},),
            system="STRICT SYSTEM",
        )
        messages = self._body(seen[0])["messages"]
        self.assertEqual(messages[0], {"role": "system", "content": "STRICT SYSTEM"})
        self.assertEqual(messages[1]["role"], "user")

    def test_system_prompt_not_duplicated_when_already_in_messages(self):
        payload = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        _, seen = self._complete(
            payload,
            messages=({"role": "system", "content": "STRICT SYSTEM"},
                      {"role": "user", "content": "do it"}),
            system="STRICT SYSTEM",
        )
        messages = self._body(seen[0])["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])


class ToolLoopHistoryTests(unittest.TestCase):
    def test_assistant_tool_call_history_has_type_function(self):
        from ai_team.tool_runtime import ToolContext, Turn, run_tool_loop
        from ai_team.tool_sets import build_default_registry, policy_for_role
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "hello.txt").write_text("hi\n", encoding="utf-8")
            seen: list[list[dict]] = []
            turns = [
                Turn(tool_calls=({"id": "c1", "name": "repo_read_file",
                                  "arguments": {"path": "hello.txt"}},)),
                Turn(text="done"),
            ]

            def provider(messages, _tools):
                seen.append([dict(item) for item in messages])
                return turns.pop(0)

            outcome = run_tool_loop(
                provider, system="s", task="t",
                registry=build_default_registry(),
                policy=policy_for_role("tester", root),
                context=ToolContext(root=root, role="tester"),
                max_iterations=4, max_tool_calls=4, deadline_seconds=30,
            )
        self.assertEqual(outcome.status, "final")
        assistant = [m for m in seen[1] if m["role"] == "assistant"][0]
        self.assertEqual(assistant["tool_calls"][0]["type"], "function")
        self.assertEqual(assistant["tool_calls"][0]["id"], "c1")


# ── Orchestrator: router fallback + plan parsing ───────────────────────────

class RouterNoContentFallbackTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.config_home = self.root / "config"
        self.state_home = self.root / "state"
        self.policy_dir = self.config_home / "ai-team"
        self.policy_dir.mkdir(parents=True)
        self.routes = [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "openrouter/free"},
        ]
        (self.policy_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": self.routes},
        }), encoding="utf-8")
        import llm_router as router
        self.router = router
        self.cfg = router.default_config()
        self.cfg["roles"]["planner"] = list(self.routes)
        self.cfg["limits"].update(
            max_fallbacks=2, max_output_tokens=4000, timeout_seconds=180, retry_attempts=0)
        env = patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
            "GEMINI_API_KEY": "test-key",
            "OPENROUTER_API_KEY": "test-key",
            "FAKELLM_API_KEY": "test-key",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_empty_response_falls_through_to_next_approved_free_route(self):
        error = self.router.ProviderError(
            "gemini", "пустой ответ модели", category="empty_response",
            uncertain_result=True,
        )
        with patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "_call",
                             side_effect=[error, ("plan", 1, 1, 2, ())]) as call:
            text, identity = team._router_generate(
                self.root, "planner", "Plan it", "Sys", 4000)
        self.assertEqual(text, "plan")
        self.assertEqual(identity.split(";")[0], "openrouter/openrouter/free")
        self.assertEqual(
            [c.args[:2] for c in call.call_args_list],
            [("gemini", "gemini-3.5-flash-lite"), ("openrouter", "openrouter/free")],
        )

    def test_transport_503_uncertainty_still_never_falls_back(self):
        error = self.router.ProviderError(
            "gemini", "private detail", True, 503, None, "provider_unavailable",
            uncertain_result=True,
        )
        with patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "_call",
                             side_effect=[error, ("plan", 1, 1, 2, ())]) as call:
            with self.assertRaises(team.RouterPausedError) as ctx:
                team._router_generate(self.root, "planner", "Plan it", "Sys", 4000)
        self.assertIn("uncertain_result", str(ctx.exception))
        self.assertEqual(call.call_count, 1)

    def test_mid_loop_403_on_tools_route_raises_tools_denied(self):
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
        registry.add_provider("fakellm", "FakeLLM", base_url="https://example.invalid/v1",
                              api_key_env="FAKELLM_API_KEY", billing_type="free")
        registry.add_model("fakellm", "tools-1", capabilities=("chat", "tools"))
        self.cfg["roles"]["planner"] = [
            {"provider": "fakellm", "model": "tools-1"},
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
        ]
        (self.policy_dir / "ai-team-policy.json").write_text(json.dumps({
            "schema_version": 1,
            "router_free_routes": {"planner": self.cfg["roles"]["planner"]},
        }), encoding="utf-8")
        messages = [
            {"role": "system", "content": "Sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "repo_list_dir", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        ]
        tools = [{"type": "function", "function": {
            "name": "repo_list_dir", "parameters": {"type": "object", "properties": {}}}}]
        readiness = {"models": [{"provider": "fakellm", "model": "tools-1", "ready": True}]}
        failure = self.router.ProviderError("fakellm", "private", status=403)
        with patch("ai_team.route_readiness.capability_readiness", return_value=readiness), \
                patch.object(self.router, "load_config", return_value=self.cfg), \
                patch.object(self.router.ModelRouter, "generate", side_effect=failure):
            with self.assertRaises(team.ToolsDenied):
                team._router_generate_ex(
                    self.root, "planner", "", "Sys", 4000,
                    messages=messages, tools=tools,
                )


class PlanFormatRobustnessTests(unittest.TestCase):
    def test_read_only_sentinel_with_trailing_period_is_accepted(self):
        plan = (
            "1. Критерии готовности.\n"
            "3. Разрешённые к изменению файлы\n"
            "- Нет файлов для изменения (read-only исследование).\n"
            "4. Этапы реализации.\n"
            "- изменить `app.py`\n"
        )
        self.assertEqual(team.allowed_plan_paths(plan), [])

    def test_bold_unnumbered_heading_ends_allowed_section(self):
        plan = (
            "3. Разрешённые к изменению файлы\n"
            "- `app.py`\n"
            "\n"
            "**Этапы реализации:**\n"
            "- Не трогать `.env` и `secret_store/keys.json`\n"
            "- `other.py`\n"
        )
        self.assertEqual(team.allowed_plan_paths(plan), ["app.py"])


# ── Router patch apply ─────────────────────────────────────────────────────

class RouterPatchApplyTests(unittest.TestCase):
    def test_stripped_patch_without_trailing_newline_is_applied_and_scope_persisted(self):
        from ai_team.router_patch import target_hashes
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            git_repo(root)
            (root / "app.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_app.py").write_text(
                "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n",
                encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)

            store = team.TaskStore(root)
            plan = PLAN_WITH_FILES
            allowed = team.allowed_plan_paths(plan)
            item = store.create("Add multiply", "Add multiply and test", [], baseline_hashes={})
            item["plan"] = plan
            item["status"] = "patch_ready"
            # `_router_generate` returns `.strip()`ed text: the diff has NO final newline.
            item["router_patch"] = VALID_PATCH.strip()
            item["router_patch_paths"] = allowed
            item["router_patch_allowed_paths"] = allowed
            item["router_patch_base_hashes"] = target_hashes(root, allowed)
            item["router_patch_source"] = "test"
            store.save(item)

            rc = team.apply_saved_router_patch(SimpleNamespace(root=str(root), id=item["id"]))
            self.assertEqual(rc, 0)
            after = store.load(item["id"])
            self.assertEqual(after["status"], "executed")
            self.assertEqual(after["allowed_paths"], allowed)
            self.assertIn("def multiply", (root / "app.py").read_text(encoding="utf-8"))
            self.assertEqual(after["new_or_changed_paths"], sorted(allowed))


# ── run_full_task status truthfulness ──────────────────────────────────────

class RunFullTaskFailureTests(unittest.TestCase):
    def test_plan_failure_marks_plan_failed_clears_active_stage_keeps_research(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ,
            {"XDG_STATE_HOME": str(Path(td) / "state"),
             "XDG_CONFIG_HOME": str(Path(td) / "config")},
        ):
            root = Path(td) / "repo"
            git_repo(root)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
            args = SimpleNamespace(
                root=str(root), request="Add multiply", title="t",
                planner="router", reviewer="router", codex_bin="codex", timeout=10,
                research="off", isolate=False, analysis_only=False,
            )
            with patch.object(
                team, "generate_plan_for_item",
                side_effect=RuntimeError("План не содержит точного списка файлов для реализации"),
            ), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    team.run_full_task(args)
            items = team.TaskStore(root).list()
            self.assertEqual(len(items), 1)
            item = items[0]
            self.assertEqual(item["status"], "plan_failed")
            self.assertEqual(item["active_stage"], "")
            self.assertEqual(item["planner_research"], "off")


# ── Stage failure state truthfulness ───────────────────────────────────────

class StageFailureStateTests(unittest.TestCase):
    def _planned_item(self, td: str):
        root = Path(td) / "repo"
        git_repo(root)
        (root / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
        store = team.TaskStore(root)
        item = store.create("t", "Add multiply", [], baseline_hashes={})
        item["plan"] = (
            "1. Критерии готовности.\n"
            "3. Разрешённые к изменению файлы\n"
            "- `app.py`\n"
            "4. Этапы реализации.\n"
        )
        item["status"] = "planned"
        store.save(item)
        return root, store, item

    def test_execute_failure_clears_active_stage(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root, store, item = self._planned_item(td)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex",
                                   timeout=10, isolate=False)
            with patch.object(team, "_execution_preflight_research", return_value={"status": "skipped"}), \
                    patch.object(team, "run_codex", side_effect=RuntimeError("executor crash")):
                with self.assertRaises(RuntimeError):
                    team.execute_task(args)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "execution_failed")
            self.assertEqual(saved["active_stage"], "")

    def test_review_failure_clears_active_stage(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root, store, item = self._planned_item(td)
            (root / "app.py").write_text("def add(a, b):\n    return a + b\n\nX = 1\n",
                                         encoding="utf-8")
            current = team.git_status_paths(root)
            item.update(
                status="executed",
                after_paths=current,
                after_hashes=team.hash_dirty_paths(root, current),
                new_or_changed_paths=["app.py"],
            )
            store.save(item)
            args = SimpleNamespace(root=str(root), id=item["id"], codex_bin="codex",
                                   timeout=10, isolate=False, reviewer="router")
            with patch.object(team, "run_tester_stage", return_value={
                    "status": "unavailable", "reason": "no tools", "report": "",
                    "checks": [], "findings": [], "files": ["app.py"],
                    "snapshot": team._snapshot_fingerprint(root),
                    "iterations": 0, "tools_used": []}), \
                    patch.object(team, "generate_review_for_item",
                                 side_effect=RuntimeError("review crash")):
                with self.assertRaises(RuntimeError):
                    team.review_task(args)
            saved = store.load(item["id"])
            self.assertEqual(saved["status"], "review_failed")
            self.assertEqual(saved["active_stage"], "")


# ── Tester Router pause propagates ─────────────────────────────────────────

class TesterRouterPauseTests(unittest.TestCase):
    def test_tester_router_pause_propagates_and_records_honest_error_status(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            git_repo(root)
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
            store = team.TaskStore(root)
            item = store.create("t", "x", [], auto_pipeline=True)
            item["allowed_paths"] = ["app.py"]
            store.save(item)
            # Tester stage outcome: Router paused (429 cooldown).
            with patch.object(team, "run_stage_tool_loop", return_value={
                "status": "error", "reason": "x",
                "error": team.RouterPausedError("HTTP 429 rate limit для mockone"),
            }):
                with self.assertRaises(team.RouterPausedError):
                    team.run_tester_stage(root, item, root)

            stage_checkpoint = store.load(item["id"])
            with patch.object(
                team, "run_tester_stage",
                side_effect=team.RouterPausedError("HTTP 429 rate limit для mockone"),
            ), patch.object(team, "generate_review_for_item") as review:
                with self.assertRaises(team.RouterPausedError):
                    team.perform_review_with_tester(
                        root, store, item, root, ["app.py"], "auto", "codex", 10,
                        stage_checkpoint,
                    )
            review.assert_not_called()
            saved = store.load(item["id"])
            self.assertEqual(saved["tester_status"], "error")
            self.assertIn("429", saved["tester_reason"])


# ── Dispatcher / watch termination ─────────────────────────────────────────

class DispatcherCompletedTaskTests(unittest.TestCase):
    def test_completed_and_pause_requested_auto_pipeline_are_not_redispatched(self):
        from ai_team.dispatcher import Dispatcher
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            git_repo(root)
            calls: list[list[str]] = []
            dispatcher = Dispatcher(
                root,
                runner=lambda args, timeout: calls.append(list(args)) or 0,
                quota_probe=lambda now: (True, "ok", 0.0),
            )
            store = dispatcher.store

            completed = store.create("done", "x", [], auto_pipeline=True)
            completed.update(status="reviewed", auto_pipeline_complete=True)
            store.save(completed)
            self.assertFalse(dispatcher.decide(store.load(completed["id"]), 1_000_000.0).run)

            paused = store.create("paused", "x", [], auto_pipeline=True)
            paused.update(status="planned", pause_requested=True)
            store.save(paused)
            self.assertFalse(dispatcher.decide(store.load(paused["id"]), 1_000_000.0).run)

            active = store.create("active", "x", [], auto_pipeline=True)
            active.update(status="planned")
            store.save(active)
            decision = dispatcher.decide(store.load(active["id"]), 1_000_000.0)
            self.assertTrue(decision.run)
            self.assertEqual(decision.args[0], "watch")


class WatchTaskTerminationTests(unittest.TestCase):
    def _args(self, root: Path, task_id: str):
        return SimpleNamespace(root=str(root), id=task_id, poll_seconds=15,
                               max_wait_hours=1, codex_bin="unused", timeout=10)

    def _run(self, root: Path, **fields):
        store = team.TaskStore(root)
        item = store.create("t", "x", [], auto_pipeline=True)
        item.update(**fields)
        store.save(item)
        with patch.object(team, "continue_auto_pipeline") as cont, \
                patch.object(team, "_sleep") as sleep, \
                contextlib.redirect_stdout(io.StringIO()):
            rc = team.watch_task(self._args(root, item["id"]))
        cont.assert_not_called()
        sleep.assert_not_called()
        return rc

    def test_watch_stops_on_auto_pipeline_complete(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            git_repo(root)
            self.assertEqual(
                self._run(root, status="planned", auto_pipeline_complete=True), 0)

    def test_watch_stops_on_pause_requested(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            root = Path(td) / "repo"
            git_repo(root)
            self.assertEqual(
                self._run(root, status="planned", pause_requested=True), 0)


if __name__ == "__main__":
    unittest.main()
