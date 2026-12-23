from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ai_team.tool_checkpoint import CheckpointTooLarge, ToolCheckpointStore
from ai_team.tool_runtime import (
    ContextPolicy,
    ToolContext,
    Turn,
    run_tool_loop,
)
from ai_team.tool_sets import build_default_registry, policy_for_role


class CheckpointStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.runtime = self.tmp / "runtime"
        self.store = ToolCheckpointStore(
            self.runtime, task_id="t1", snapshot_id="snap1", role="tester", stage="review")

    def test_roundtrip_and_digest(self):
        self.store.save(
            iteration=2, status="in_flight",
            messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "task"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "name": "git_status", "arguments": {}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "git_status",
                 "content": json.dumps({"ok": True, "output": "clean"})},
            ],
            completed_calls=[{"id": "c1", "tool": "git_status", "ok": True}],
            input_tokens=10, output_tokens=5, tool_calls_made=1,
        )
        loaded = self.store.load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "in_flight")
        self.assertEqual(loaded["iteration"], 2)
        self.assertEqual(len(loaded["messages"]), 4)

    def test_tampered_digest_rejected(self):
        self.store.save(
            iteration=1, status="in_flight", messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "task"}],
            completed_calls=[], input_tokens=0, output_tokens=0,
            tool_calls_made=0)
        payload = json.loads(self.store.path.read_text(encoding="utf-8"))
        payload["messages"][0]["content"] = "tampered"
        self.store.path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertIsNone(self.store.load())

    def test_snapshot_mismatch_is_not_reused(self):
        self.store.save(
            iteration=1, status="in_flight", messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "task"}],
            completed_calls=[], input_tokens=0, output_tokens=0,
            tool_calls_made=0)
        other = ToolCheckpointStore(
            self.runtime, task_id="t1", snapshot_id="snap2",
            role="tester", stage="review")
        self.assertIsNone(other.load())

    def test_secrets_scrubbed(self):
        self.store.save(
            iteration=1, status="in_flight", messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "task"},
                {"role": "tool", "tool_call_id": "c1", "name": "read",
                 "content": json.dumps({"ok": True,
                                        "output": "token sk-abcdefghijklmnop12345"})},
            ],
            completed_calls=[], input_tokens=0, output_tokens=0,
            tool_calls_made=1)
        loaded = self.store.load()
        self.assertIsNotNone(loaded)
        raw = json.dumps(loaded, ensure_ascii=False)
        self.assertNotIn("sk-abcdefghijklmnop12345", raw)
        self.assertIn("[секрет скрыт]", raw)


    def test_checkpoint_too_large_is_rejected_and_not_saved(self):
        huge = [{"role": "tool", "tool_call_id": f"c{i}", "name": "read",
                 "content": "x" * 200_000} for i in range(12)]
        with self.assertRaises(CheckpointTooLarge):
            self.store.save(
                iteration=1, status="in_flight", messages=huge,
                completed_calls=[], input_tokens=0, output_tokens=0,
                tool_calls_made=0,
            )
        self.assertFalse(self.store.path.exists())
        self.assertIsNone(self.store.load())

    def test_truncated_checkpoint_is_not_loaded(self):
        self.store.save(
            iteration=1, status="in_flight", messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "task"},
            ],
            completed_calls=[], input_tokens=0, output_tokens=0,
            tool_calls_made=0,
        )
        raw = self.store.path.read_text(encoding="utf-8")
        self.store.path.write_text(raw[: len(raw) // 2], encoding="utf-8")
        self.assertIsNone(self.store.load())

    def test_oversized_existing_checkpoint_is_not_loaded(self):
        self.store.save(
            iteration=1, status="in_flight", messages=[
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "task"},
            ],
            completed_calls=[], input_tokens=0, output_tokens=0,
            tool_calls_made=0,
        )
        original = self.store.path.read_bytes()
        self.store.path.write_bytes(original + b" " * (1_600_000))
        self.assertIsNone(self.store.load())


class ToolLoopCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "hello.txt").write_text("hello world\n", encoding="utf-8")
        self.registry = build_default_registry()
        self.policy = policy_for_role("tester", self.root)
        self.ctx = ToolContext(root=self.root, role="tester")
        self.runtime = self.root / ".ai-team-runtime"
        self.store = ToolCheckpointStore(
            self.runtime, task_id="t1", snapshot_id="snap", role="tester", stage="test")

    def _provider(self, turns):
        it = iter(turns)
        seen = []

        def fn(messages, tools):
            seen.append([dict(m) for m in messages])
            return next(it)

        return fn, seen

    def test_resume_from_in_flight_checkpoint(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "read hello"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": "repo_read_file",
                 "arguments": {"path": "hello.txt"}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "repo_read_file",
             "content": json.dumps({"ok": True, "output": {"content": "hello world"}})},
        ]
        self.store.save(
            iteration=1, status="in_flight", messages=messages,
            completed_calls=[{"id": "c1", "tool": "repo_read_file", "ok": True}],
            input_tokens=100, output_tokens=20, tool_calls_made=1)
        provider, seen = self._provider([Turn(text="done")])
        outcome = run_tool_loop(
            provider, system="sys", task="read hello",
            registry=self.registry, policy=self.policy, context=self.ctx,
            checkpoint_store=self.store, resume_checkpoint=True,
            max_iterations=3, max_tool_calls=5, deadline_seconds=30,
            context_policy=ContextPolicy(context_window_tokens=0),
        )
        self.assertEqual(outcome.status, "final")
        self.assertEqual(outcome.text, "done")
        self.assertTrue(any(m.get("role") == "tool" for m in seen[0]))
        self.assertEqual(seen[0][-1]["role"], "tool")

    def test_executing_non_readonly_checkpoint_fails_closed(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "write"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": "write_file",
                 "arguments": {"path": "evil.txt", "content": "x"}}]},
        ]
        self.store.save(
            iteration=1, status="executing", messages=messages,
            completed_calls=[], input_tokens=10, output_tokens=5,
            tool_calls_made=0)
        policy = policy_for_role("coder", self.root)
        provider, seen = self._provider([Turn(text="should not run")])
        outcome = run_tool_loop(
            provider, system="sys", task="write",
            registry=self.registry, policy=policy,
            context=ToolContext(root=self.root, role="coder"),
            checkpoint_store=self.store, resume_checkpoint=True,
            max_iterations=3, max_tool_calls=5, deadline_seconds=30,
            context_policy=ContextPolicy(context_window_tokens=0),
        )
        self.assertEqual(outcome.status, "limit")
        self.assertEqual(outcome.stop_reason, "checkpoint_incomplete")
        self.assertIn("non_readonly", outcome.checkpoint_rejected or "")
        self.assertEqual(seen, [])
        self.assertFalse((self.root / "evil.txt").exists())