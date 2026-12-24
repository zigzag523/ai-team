from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.tool_runtime import (
    ExecutionBudget,
    PermissionPolicy,
    ToolAudit,
    ToolCallingUnsupported,
    ToolContext,
    ToolRegistry,
    ToolSpec,
    Turn,
    ContextPolicy,
    compact_history,
    ensure_tool_supporting_route,
    estimate_tokens,
    execute_call,
    router_turn_from_result,
    run_tool_loop,
    validate_arguments,
)
from ai_team.tool_sets import build_default_registry, policy_for_role


def _registry_with(*specs: ToolSpec) -> ToolRegistry:
    registry = ToolRegistry()
    for spec in specs:
        registry.register(spec)
    return registry


class ValidateArgumentsTests(unittest.TestCase):
    def test_object_required_and_unknown(self):
        schema = {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "additionalProperties": False,
        }
        self.assertEqual(validate_arguments(schema, {"a": "x"}), [])
        errors = validate_arguments(schema, {"b": 1})
        self.assertTrue(any("обязательный" in e for e in errors))
        self.assertTrue(any("неизвестный" in e for e in errors))

    def test_types_arrays_enums_limits(self):
        self.assertTrue(validate_arguments({"type": "integer"}, True))
        self.assertEqual(validate_arguments({"type": "array",
                                            "items": {"type": "string"},
                                            "maxItems": 2}, ["a"]), [])
        self.assertTrue(validate_arguments({"type": "string", "minLength": 3}, "ab"))
        self.assertTrue(validate_arguments({"type": "string", "enum": ["x"]}, "y"))
        self.assertTrue(validate_arguments({"type": "number", "minimum": 0}, -1))


class PermissionPolicyTests(unittest.TestCase):
    def test_tier_ordering_and_stage_filter(self):
        policy = PermissionPolicy(role="analyst", allowed_tiers=("READ_ONLY",),
                                  allowed_stages=("A", "B"))
        spec_ro = ToolSpec("t_ro", "d", {"type": "object"}, "READ_ONLY", False, "A",
                           lambda a, c: None)
        spec_write = ToolSpec("t_wr", "d", {"type": "object"}, "SAFE_LOCAL_WRITE",
                              True, "D", lambda a, c: None)
        self.assertTrue(policy.allows(spec_ro))
        self.assertFalse(policy.allows(spec_write))  # stage + tier both block
        with self.assertRaises(Exception) as caught:
            policy.authorize(spec_write, Path("/tmp"))
        self.assertIn("SAFE_LOCAL_WRITE", str(caught.exception))

    def test_role_stage_matrix(self):
        root = Path(tempfile.mkdtemp())
        bug = policy_for_role("bug_analyst", root)
        registry = build_default_registry()
        schemas = registry.schemas_for(bug)
        names = {item["function"]["name"] for item in schemas}
        self.assertIn("repo_search", names)
        self.assertNotIn("write_file", names)
        self.assertNotIn("git_push", names)
        tester = policy_for_role("tester", root)
        names_t = {item["function"]["name"] for item in registry.schemas_for(tester)}
        # AUTONOMOUS QUALITY ENGINE: the independent Tester never writes files.
        self.assertNotIn("write_file", names_t)
        self.assertIn("run_check", names_t)
        self.assertIn("git_diff", names_t)
        self.assertNotIn("git_push", names_t)

    def test_controlled_git_requires_root_grant(self):
        root = Path(tempfile.mkdtemp())
        registry = build_default_registry()
        coder_nogrant = policy_for_role("coder", root, controlled_git_roots=())
        call = {"id": "1", "name": "git_push", "arguments": {"branch": "x"}}
        result = execute_call(registry, coder_nogrant, call,
                              ToolContext(root=root, role="coder"),
                              ExecutionBudget())
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "forbidden")
        self.assertIn("grant", result.error)
        coder_grant = policy_for_role("coder", root,
                                      controlled_git_roots=(str(root),))
        self.assertTrue(coder_grant.allows(registry.get("git_push")))


class ExecuteCallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "hello.txt").write_text("hi\n", encoding="utf-8")
        self.registry = build_default_registry()
        self.policy = policy_for_role("tester", self.root)
        self.ctx = ToolContext(root=self.root, role="tester")

    def test_success_and_audit_is_written_and_redacted(self):
        audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"
        audit = ToolAudit(audit_path)
        result = execute_call(
            self.registry, self.policy,
            {"id": "c1", "name": "repo_read_file", "arguments": {"path": "hello.txt"}},
            self.ctx, ExecutionBudget(), audit)
        self.assertTrue(result.ok)
        self.assertEqual(result.output["content"], "hi")
        line = audit_path.read_text(encoding="utf-8").splitlines()[0]
        entry = json.loads(line)
        self.assertEqual(entry["tool"], "repo_read_file")
        self.assertTrue(entry["ok"])
        self.assertIn("arguments", entry)

    def test_unknown_invalid_forbidden_budget(self):
        unknown = execute_call(self.registry, self.policy,
                               {"id": "1", "name": "nope", "arguments": {}},
                               self.ctx, ExecutionBudget())
        self.assertEqual(unknown.error_kind, "unknown_tool")
        bad = execute_call(self.registry, self.policy,
                           {"id": "2", "name": "repo_read_file",
                            "arguments": {"path": 5}},
                           self.ctx, ExecutionBudget())
        self.assertEqual(bad.error_kind, "invalid_args")
        # Budget charges every attempt (including failed lookups).
        budget = ExecutionBudget(max_calls=1)
        execute_call(self.registry, self.policy,
                     {"id": "3", "name": "repo_status_x", "arguments": {}},
                     self.ctx, budget)
        over = execute_call(self.registry, self.policy,
                            {"id": "4", "name": "repo_status_x", "arguments": {}},
                            self.ctx, budget)
        self.assertEqual(over.error_kind, "budget")

    def test_forbidden_write_for_readonly_role(self):
        ro = policy_for_role("bug_analyst", self.root)
        result = execute_call(
            self.registry, ro,
            {"id": "1", "name": "write_file",
             "arguments": {"path": "x.py", "content": "1"}},
            ToolContext(root=self.root, role="bug_analyst"), ExecutionBudget())
        self.assertEqual(result.error_kind, "forbidden")

    def test_handler_exception_is_contained(self):
        spec = ToolSpec("boom", "d", {"type": "object", "properties": {}},
                        "READ_ONLY", False, "A",
                        lambda a, c: (_ for _ in ()).throw(RuntimeError("kaboom")))
        registry = _registry_with(spec)
        result = execute_call(registry, self.policy, {"id": "1", "name": "boom",
                                                      "arguments": {}},
                              self.ctx, ExecutionBudget())
        self.assertEqual(result.error_kind, "handler_error")
        self.assertIn("kaboom", result.error)

    def test_timeout(self):
        def slow(args, ctx):
            time.sleep(0.6)
            return "late"
        spec = ToolSpec("slow", "d", {"type": "object", "properties": {}},
                        "READ_ONLY", False, "A", slow, timeout_seconds=0.1)
        registry = _registry_with(spec)
        started = time.monotonic()
        result = execute_call(registry, self.policy, {"id": "1", "name": "slow",
                                                      "arguments": {}},
                              self.ctx, ExecutionBudget())
        self.assertEqual(result.error_kind, "timeout")
        self.assertLess(time.monotonic() - started, 2.0)

    def test_cancelled_before_start(self):
        ctx = ToolContext(root=self.root, role="tester", cancel=lambda: True)
        result = execute_call(self.registry, self.policy,
                              {"id": "1", "name": "git_status", "arguments": {}},
                              ctx, ExecutionBudget())
        self.assertEqual(result.error_kind, "cancelled")


class ScriptedProvider:
    """Mock provider: returns scripted turns; records received messages."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.seen: list[list[dict]] = []

    def __call__(self, messages, tools):
        self.seen.append([dict(item) for item in messages])
        if not self.turns:
            raise AssertionError("Scripted provider exhausted")
        return self.turns.pop(0)


class RunToolLoopTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "hello.txt").write_text("hello world\n", encoding="utf-8")
        self.registry = build_default_registry()
        self.policy = policy_for_role("tester", self.root)
        self.ctx = ToolContext(root=self.root, role="tester")
        self.history: list[dict] = []

    def _loop(self, provider, **kwargs):
        defaults = dict(
            system="sys", task="read the file", registry=self.registry,
            policy=self.policy, context=self.ctx,
            history_sink=self.history.append,
            max_iterations=6, max_tool_calls=10, deadline_seconds=60,
        )
        defaults.update(kwargs)
        return run_tool_loop(provider, **defaults)

    def test_readiness_scenario_multistep_then_final(self):
        # turn1: request tool → turn2: second tool → turn3: final answer
        provider = ScriptedProvider([
            Turn(tool_calls=({"id": "a1", "name": "repo_read_file",
                              "arguments": {"path": "hello.txt"}},)),
            Turn(tool_calls=({"id": "a2", "name": "repo_search",
                              "arguments": {"query": "hello"}},)),
            Turn(text="Файл содержит hello world."),
        ])
        outcome = self._loop(provider)
        self.assertEqual(outcome.status, "final")
        self.assertEqual(outcome.text, "Файл содержит hello world.")
        self.assertEqual(outcome.iterations, 3)
        self.assertEqual(outcome.tool_calls_made, 2)
        # Every iteration was persisted for restart recovery.
        self.assertEqual([e["event"] for e in self.history],
                         ["tool_calls", "tool_calls", "final"])
        # The provider saw tool results as unified `tool` messages.
        second_messages = provider.seen[1]
        tool_msgs = [m for m in second_messages if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        payload = json.loads(tool_msgs[0]["content"])
        self.assertTrue(payload["ok"])
        self.assertIn("hello world", payload["output"]["content"])
        # Assistant turn carried normalized tool_calls for the provider.
        assistant = [m for m in second_messages if m["role"] == "assistant"][0]
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"],
                         "repo_read_file")

    def test_negative_invalid_args_reported_then_recovery(self):
        provider = ScriptedProvider([
            Turn(tool_calls=({"id": "a1", "name": "repo_read_file",
                              "arguments": {"path": 123}},)),
            Turn(text="Восстановился."),
        ])
        outcome = self._loop(provider)
        self.assertEqual(outcome.status, "final")
        call_entry = self.history[0]["calls"][0]
        self.assertEqual(call_entry["error_kind"], "invalid_args")
        # The tool message back to the model contains the structured error.
        tool_msg = [m for m in provider.seen[1] if m["role"] == "tool"][0]
        self.assertIn("invalid_args", tool_msg["content"])

    def test_negative_forbidden_tool_never_executes(self):
        policy = policy_for_role("bug_analyst", self.root)
        provider = ScriptedProvider([
            Turn(tool_calls=({"id": "a1", "name": "write_file",
                              "arguments": {"path": "evil.py", "content": "x"}},)),
            Turn(text="ok"),
        ])
        outcome = self._loop(provider, policy=policy)
        self.assertEqual(outcome.status, "final")
        self.assertEqual(self.history[0]["calls"][0]["error_kind"], "forbidden")
        self.assertFalse((self.root / "evil.py").exists())

    def test_negative_max_tool_calls_limit(self):
        provider = ScriptedProvider([
            Turn(tool_calls=(
                {"id": "a1", "name": "git_status", "arguments": {}},
                {"id": "a2", "name": "git_status", "arguments": {}},
            )),
        ])
        outcome = self._loop(provider, max_tool_calls=1)
        self.assertEqual(outcome.status, "limit")
        self.assertIn(outcome.stop_reason, {"max_tool_calls", "max_iterations"})
        # Second call in the oversized turn never charged.
        self.assertLessEqual(outcome.tool_calls_made, 1)

    def test_negative_max_iterations(self):
        provider = ScriptedProvider([
            Turn(tool_calls=({"id": "a1", "name": "git_status",
                              "arguments": {}},)),
        ])
        outcome = self._loop(provider, max_iterations=1)
        self.assertEqual(outcome.status, "limit")
        self.assertEqual(outcome.stop_reason, "max_iterations")

    def test_negative_provider_error(self):
        def broken(messages, tools):
            raise RuntimeError("provider exploded")
        outcome = self._loop(broken)
        self.assertEqual(outcome.status, "provider_error")
        self.assertEqual(self.history[-1]["event"], "provider_error")

    def test_negative_token_budget(self):
        provider = ScriptedProvider([
            Turn(text="costly", input_tokens=1000, output_tokens=1000),
        ])
        outcome = self._loop(provider, token_budget=100)
        self.assertEqual(outcome.status, "limit")
        self.assertEqual(outcome.stop_reason, "token_budget")

    def test_negative_cycle_detection(self):
        call = {"id": "x", "name": "git_status", "arguments": {}}
        provider = ScriptedProvider([
            Turn(tool_calls=(dict(call),)),
            Turn(tool_calls=(dict(call),)),
            Turn(tool_calls=(dict(call),)),
        ])
        outcome = self._loop(provider)
        self.assertEqual(outcome.status, "limit")
        self.assertEqual(outcome.stop_reason, "cycle_detected")

    def test_negative_cancel_mid_loop(self):
        flag = {"stop": False}

        def cancel():
            return flag["stop"]

        def provider(messages, tools):
            flag["stop"] = True  # owner pressed stop during the turn
            return Turn(tool_calls=({"id": "a1", "name": "git_status",
                                     "arguments": {}},))
        ctx = ToolContext(root=self.root, role="tester", cancel=cancel)
        outcome = self._loop(provider, context=ctx)
        # Cancellation is checked before executing the requested calls.
        self.assertEqual(outcome.status, "cancelled")
        self.assertEqual(outcome.tool_calls_made, 0)

    def test_parallel_tool_calls_execute_in_order(self):
        provider = ScriptedProvider([
            Turn(tool_calls=(
                {"id": "p1", "name": "repo_read_file",
                 "arguments": {"path": "hello.txt"}},
                {"id": "p2", "name": "repo_search",
                 "arguments": {"query": "hello"}},
            )),
            Turn(text="done"),
        ])
        outcome = self._loop(provider, parallel_tools=True)
        self.assertEqual(outcome.status, "final")
        self.assertEqual(outcome.tool_calls_made, 2)
        self.assertEqual(self.history[0]["calls"][0]["id"], "p1")
        self.assertEqual(self.history[0]["calls"][1]["id"], "p2")

    def test_deadline_stops_loop(self):
        provider = ScriptedProvider([])
        outcome = self._loop(provider, deadline_seconds=0)
        self.assertEqual(outcome.status, "limit")
        self.assertEqual(outcome.stop_reason, "deadline")

    def test_context_limit_does_not_send_oversized_request(self):
        provider = ScriptedProvider([Turn(text="should not happen")])
        outcome = self._loop(
            provider,
            context_policy=ContextPolicy(context_window_tokens=1_200,
                                        safety_margin_tokens=200),
            max_output_tokens=200,
        )
        self.assertEqual(outcome.status, "limit")
        self.assertEqual(outcome.stop_reason, "context_limit")
        self.assertEqual(provider.seen, [])
        self.assertIn(self.history[-1]["event"], {"limit"})

    def test_long_loop_compacts_old_tool_results_and_sends_bounded_requests(self):
        root = self.root
        for index in range(12):
            (root / f"big_{index:02d}.txt").write_text(
                f"unique-{index}-" + ("x" * 9_000), encoding="utf-8")
        calls = tuple(
            {"id": f"c{index}", "name": "repo_read_file",
             "arguments": {"path": f"big_{index:02d}.txt"}}
            for index in range(12)
        )
        turns = [Turn(tool_calls=(call,)) for call in calls]
        turns.append(Turn(text="done"))
        provider = ScriptedProvider(turns)
        outcome = self._loop(
            provider,
            max_iterations=14, max_tool_calls=20,
            context_policy=ContextPolicy(context_window_tokens=30_000,
                                        safety_margin_tokens=2_000,
                                        keep_recent_messages=6),
            max_output_tokens=800,
        )
        self.assertEqual(outcome.status, "final")
        self.assertEqual(outcome.tool_calls_made, 12)
        self.assertGreater(outcome.compactions, 0)
        self.assertGreater(outcome.compaction_saved_chars, 0)
        # System/task/instructions survive compaction.
        last = provider.seen[-1]
        self.assertEqual(last[0]["role"], "system")
        self.assertIn("sys", last[0]["content"])
        self.assertEqual(last[1]["role"], "user")
        self.assertIn("read the file", last[1]["content"])
        # Older tool results are compressed, but keep call identity/status.
        flat = "\n".join(str(m.get("content", "")) for m in last)
        self.assertIn("[tool result compressed", flat)
        # No request should exceed the configured context when measured with
        # the same conservative estimator used by the governor.
        for seen in provider.seen:
            self.assertLessEqual(
                estimate_tokens(seen) + 800,
                30_000 - 2_000,
            )

    def test_compact_history_preserves_system_task_and_recent_turns(self):
        messages = [
            {"role": "system", "content": "SECURITY: do not leak secrets"},
            {"role": "user", "content": "fix the parser in parser.py"},
            {"role": "assistant", "content": "let me inspect"},
            {"role": "tool", "content": json.dumps({"ok": True, "output": "old" * 5000}),
             "name": "repo_read_file", "tool_call_id": "a1"},
            {"role": "assistant", "content": "now I know"},
            {"role": "tool", "content": json.dumps({"ok": True, "output": "new"}),
             "name": "repo_read_file", "tool_call_id": "a2"},
        ]
        compacted, original, compacted_chars = compact_history(messages, keep_recent=2)
        self.assertIn("SECURITY: do not leak secrets", compacted[0]["content"])
        self.assertIn("fix the parser", compacted[1]["content"])
        self.assertTrue(any("[tool result compressed" in str(m.get("content", ""))
                           for m in compacted[2:-2]))
        # Recent tail stays intact.
        self.assertIn("now I know", compacted[-2]["content"])
        self.assertEqual(json.loads(compacted[-1]["content"])["output"], "new")
        self.assertLess(compacted_chars, original)


class CapabilitySupportTests(unittest.TestCase):
    def test_explicit_failure_without_tools_capability(self):
        with self.assertRaises(ToolCallingUnsupported) as caught:
            ensure_tool_supporting_route(["chat"], ["chat", "tools"],
                                         label="free/flash")
        self.assertIn("tools", str(caught.exception))
        with self.assertRaises(ToolCallingUnsupported):
            ensure_tool_supporting_route(["chat", "tools"], ["chat"],
                                         label="proto")
        # Supported route passes silently.
        ensure_tool_supporting_route(["chat", "tools"], ["chat", "tools"])

    def test_router_requires_tools_capability_routes(self):
        import llm_router
        config = llm_router.default_config()
        config["roles"]["general"] = [
            {"provider": "openrouter", "model": "openrouter/free"},
        ]
        router = llm_router.ModelRouter(
            config=config,
            keys={"OPENROUTER_API_KEY": "unit-test-key",
                  "GEMINI_API_KEY": "unit-test-key"},
            ledger=llm_router.BudgetLedger(
                Path(tempfile.mkdtemp()) / "usage.json"),
        )
        tools = [{"type": "function", "function": {
            "name": "git_status", "parameters": {"type": "object"}}}]
        # Legacy route cannot satisfy required capability "tools" → explicit
        # routing failure, never a hidden text-only fallback.
        with self.assertRaises(Exception) as caught:
            router.generate("general", "check status", messages=[
                {"role": "user", "content": "check status"}], tools=tools)
        self.assertIn("маршрут", str(caught.exception).lower())

    def test_generate_validates_message_contract(self):
        import llm_router
        config = llm_router.default_config()
        router = llm_router.ModelRouter(
            config=config,
            keys={"OPENROUTER_API_KEY": "unit-test-key"},
            ledger=llm_router.BudgetLedger(
                Path(tempfile.mkdtemp()) / "usage.json"),
        )
        with self.assertRaises(ValueError):
            router.generate("general", "", messages=[{"role": "hacker",
                                                      "content": "x"}])
        with self.assertRaises(ValueError):
            router.generate("general", "hi", tools=[{"type": "nope"}])


class AdapterToolCallTests(unittest.TestCase):
    """OpenAI-compatible adapter normalizes tool_calls, preserving originals."""

    def _complete(self, message_payload):
        from ai_team.provider_platform import (
            ModelSpec, OpenAICompatibleAdapter, ProviderRequest,
        )
        payload = {
            "id": "resp1",
            "choices": [{"message": message_payload,
                         "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15},
        }
        data = json.dumps(payload).encode("utf-8")

        class _Resp:
            def read(self, size):
                return data[:size]

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def opener(request, timeout=None):
            return _Resp()

        adapter = OpenAICompatibleAdapter()
        spec = ModelSpec(provider="p", model_id="m", display_name="m",
                         protocol="openai-compatible",
                         capabilities=frozenset({"chat", "tools"}))
        request = ProviderRequest(
            model="m", prompt="", system="",
            required_capabilities=frozenset({"chat", "tools"}),
            messages=({"role": "system", "content": "s"},
                      {"role": "user", "content": "q"},
                      {"role": "assistant", "content": "",
                       "tool_calls": []},
                      {"role": "tool", "tool_call_id": "x", "content": "{}"}),
            tools=({"type": "function", "function": {
                "name": "git_status", "parameters": {"type": "object"}}},),
        )
        response = adapter.complete(
            {"base_url": "https://example.invalid/v1"}, "k", request,
            opener, spec)
        return response

    def test_tool_call_normalized_and_raw_preserved(self):
        response = self._complete({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call_1",
                "function": {"name": "git_status",
                             "arguments": "{\"branch_hint\": \"main\"}"},
            }],
        })
        self.assertEqual(len(response.tool_calls), 1)
        call = response.tool_calls[0]
        self.assertEqual(call["name"], "git_status")
        self.assertEqual(call["arguments"], {"branch_hint": "main"})
        self.assertEqual(call["id"], "call_1")
        self.assertIsNotNone(response.raw)
        self.assertIn("tool_calls", response.raw)

    def test_malformed_arguments_preserved_for_validation(self):
        response = self._complete({
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c", "function": {
                "name": "git_status", "arguments": "{broken json"}}],
        })
        call = response.tool_calls[0]
        self.assertIn("__unparsed__", call["arguments"])

    def test_empty_content_without_tool_calls_still_rejected(self):
        from ai_team.provider_platform import AdapterError
        with self.assertRaises(AdapterError):
            self._complete({"role": "assistant", "content": ""})


class GitWriteToolTests(unittest.TestCase):
    """Stage F works only with explicit root grant, on a real local repo."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=self.root,
                       check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.root,
                       check=True)
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.root,
                       check=True)

    def test_commit_only_selected_paths_with_grant(self):
        registry = build_default_registry()
        policy = policy_for_role("coder", self.root,
                                 controlled_git_roots=(str(self.root),))
        ctx = ToolContext(root=self.root, role="coder")
        (self.root / "b.txt").write_text("two\n", encoding="utf-8")
        (self.root / "c.txt").write_text("three\n", encoding="utf-8")
        result = execute_call(
            registry, policy,
            {"id": "1", "name": "git_commit",
             "arguments": {"paths": ["b.txt"], "message": "add b"}},
            ctx, ExecutionBudget())
        self.assertTrue(result.ok, result.error)
        committed = subprocess.run(
            ["git", "show", "--stat", "--oneline", "HEAD"],
            cwd=self.root, capture_output=True, text=True, check=True).stdout
        self.assertIn("b.txt", committed)
        self.assertNotIn("c.txt", committed)
        # c.txt remains uncommitted (no add -A semantics).
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.root,
                                capture_output=True, text=True).stdout
        self.assertIn("c.txt", status)

    def test_git_push_without_grant_blocked_before_any_git(self):
        registry = build_default_registry()
        policy = policy_for_role("coder", self.root)  # no grant
        result = execute_call(
            registry, policy,
            {"id": "1", "name": "git_push", "arguments": {"branch": "main"}},
            ToolContext(root=self.root, role="coder"), ExecutionBudget())
        self.assertEqual(result.error_kind, "forbidden")

    def test_git_push_protected_default_branches_are_refused(self):
        """Даже с CONTROLLED_GIT-грантом main/master не пушится напрямую."""
        registry = build_default_registry()
        policy = policy_for_role("coder", self.root,
                                 controlled_git_roots=(str(self.root),))
        for branch in ("main", "MASTER", "refs/heads/main", "origin/main"):
            with self.subTest(branch=branch):
                with patch("ai_team.tool_sets._git") as git:
                    result = execute_call(
                        registry, policy,
                        {"id": "1", "name": "git_push",
                         "arguments": {"branch": branch}},
                        ToolContext(root=self.root, role="coder"),
                        ExecutionBudget())
                self.assertFalse(result.ok)
                self.assertIn("запрещён", result.error)
                git.assert_not_called()

    def test_git_push_task_branch_reaches_git(self):
        registry = build_default_registry()
        policy = policy_for_role("coder", self.root,
                                 controlled_git_roots=(str(self.root),))
        with patch("ai_team.tool_sets._git",
                   return_value=(0, "Everything up-to-date")) as git:
            result = execute_call(
                registry, policy,
                {"id": "1", "name": "git_push",
                 "arguments": {"branch": "ai-team/task-0123456789"}},
                ToolContext(root=self.root, role="coder"), ExecutionBudget())
        self.assertTrue(result.ok, result.error)
        git.assert_called_once()
        argv = git.call_args[0][1]
        self.assertEqual(argv, ["push", "origin", "ai-team/task-0123456789"])

    def test_branch_name_validation(self):
        registry = build_default_registry()
        policy = policy_for_role("coder", self.root,
                                 controlled_git_roots=(str(self.root),))
        result = execute_call(
            registry, policy,
            {"id": "1", "name": "git_create_branch",
             "arguments": {"name": "-evil;rm"}},
            ToolContext(root=self.root, role="coder"), ExecutionBudget())
        self.assertEqual(result.error_kind, "invalid_args")


class ToolSetsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "src").mkdir()
        (self.root / "src" / "mod.py").write_text("VALUE = 42\n", encoding="utf-8")
        self.registry = build_default_registry()
        # Write-capable tools belong to the coder role; the Tester role is
        # read-only + checks (asserted in test_role_stage_matrix).
        self.policy = policy_for_role("coder", self.root)
        self.ctx = ToolContext(root=self.root, role="coder")

    def _run(self, name, arguments):
        return execute_call(self.registry, self.policy,
                            {"id": "t", "name": name, "arguments": arguments},
                            self.ctx, ExecutionBudget())

    def test_read_search_write_and_task_tools(self):
        listing = self._run("repo_list_dir", {"path": "."})
        self.assertTrue(listing.ok)
        self.assertIn("src", [e["name"] for e in listing.output["entries"]])
        read = self._run("repo_read_file", {"path": "src/mod.py"})
        self.assertIn("VALUE = 42", read.output["content"])
        search = self._run("repo_search", {"query": "VALUE"})
        self.assertEqual(search.output["hits"][0]["path"], "src/mod.py")
        write = self._run("write_file",
                          {"path": "src/new.py", "content": "X = 1\n"})
        self.assertTrue(write.ok, write.error)
        # create_only protects existing files.
        again = self._run("write_file",
                          {"path": "src/new.py", "content": "X = 2\n"})
        self.assertEqual(again.error_kind, "handler_error")
        task = self._run("task_create", {"title": "Изучить модуль"})
        self.assertTrue(task.ok, task.error)
        status = self._run("task_status", {})
        self.assertEqual(status.output["count"], 1)

    def test_path_escape_and_git_dir_blocked(self):
        for bad_path in ("../outside.txt", "/etc/passwd", ".git/config"):
            result = self._run("repo_read_file", {"path": bad_path})
            self.assertFalse(result.ok, bad_path)

    def test_run_check_pytest_in_project(self):
        result = self._run("run_check", {"check": "pytest"})
        self.assertTrue(result.ok, result.error)
        # No tests in the temp project → pytest exit code 5 ("no tests ran").
        self.assertIn(result.output["exit_code"], (0, 5))


class RouterGlueReadinessTests(unittest.TestCase):
    """Full readiness scenario through the real ModelRouter (mocked provider)."""

    def test_task_to_tool_call_to_result_to_final_via_router(self):
        import llm_router
        from ai_team.provider_platform import ProviderRegistry
        from ai_team.tool_runtime import router_request_fn
        root = Path(tempfile.mkdtemp())
        (root / "note.md").write_text("план: сделать X\n", encoding="utf-8")
        registry = build_default_registry()
        policy = policy_for_role("planner", root)
        ctx = ToolContext(root=root, role="planner")
        config = llm_router.default_config()
        catalog = Path(tempfile.mkdtemp()) / "providers.json"
        provider_registry = ProviderRegistry(catalog_path=catalog,
                                             load_entry_points=False)
        provider_registry.add_provider(
            "unit-free", "Unit Free", protocol="openai-compatible",
            base_url="https://unit.example/v1", api_key_env="UNIT_FREE_API_KEY",
            billing_type="free", allow_paid=False)
        provider_registry.add_model(
            "unit-free", "unit-chat",
            capabilities=("chat", "tools", "structured_output"))
        config["roles"]["planner"] = [
            {"provider": "unit-free", "model": "unit-chat"},
        ]
        router = llm_router.ModelRouter(
            config=config,
            keys={"UNIT_FREE_API_KEY": "unit-test-key"},
            provider_registry=provider_registry,
            ledger=llm_router.BudgetLedger(
                Path(tempfile.mkdtemp()) / "usage.json"),
        )
        scripted = [
            llm_router.Result(
                "", "unit-free", "unit-chat", 10, 5, 15, 1,
                tool_calls=({"id": "g1", "name": "repo_read_file",
                             "arguments": {"path": "note.md"}},)),
            llm_router.Result("Готово: план содержит сделать X.",
                             "unit-free", "unit-chat", 10, 5, 15, 2),
        ]
        seen: list[dict] = []

        def fake_call(provider, model, prompt, system, max_output, timeout,
                      required, **kwargs):
            seen.append({"required": tuple(required),
                         "messages": kwargs.get("messages"),
                         "tools": kwargs.get("tools")})
            item = scripted.pop(0)
            # _call contract: (text, in, out, total, tool_calls)
            return (item.text, item.input_tokens, item.output_tokens,
                    item.total_tokens, item.tool_calls)

        with patch.dict(os.environ, {"UNIT_FREE_API_KEY": "unit-test-key"}), \
                patch.object(router, "_call", side_effect=fake_call):
            outcome = run_tool_loop(
                router_request_fn(router, "planner"),
                system="Ты планировщик.", task="Прочитай note.md",
                registry=registry, policy=policy, context=ctx,
                max_iterations=4, max_tool_calls=4, deadline_seconds=60,
            )
        self.assertEqual(outcome.status, "final")
        self.assertIn("сделать X", outcome.text)
        self.assertEqual(outcome.tool_calls_made, 1)
        # The Router requested the tools capability and sent unified messages.
        self.assertIn("tools", seen[0]["required"])
        self.assertTrue(seen[0]["tools"])
        self.assertEqual(seen[1]["messages"][0]["role"], "user")
        tool_msg = [m for m in seen[1]["messages"] if m["role"] == "tool"][0]
        self.assertIn("сделать X", tool_msg["content"])


class RouterTurnAdapterTests(unittest.TestCase):
    def test_router_turn_from_result_maps_fields(self):
        import llm_router
        result = llm_router.Result("txt", "p", "m", 1, 2, 3, 1,
                                   tool_calls=({"id": "a", "name": "n"},))
        turn = router_turn_from_result(result)
        self.assertEqual(turn.text, "txt")
        self.assertEqual(len(turn.tool_calls), 1)
        self.assertEqual(turn.input_tokens, 1)


if __name__ == "__main__":
    unittest.main()
