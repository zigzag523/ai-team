from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.project_memory import (
    ProjectMemoryCorruptError,
    ProjectMemoryError,
    ProjectMemoryStore,
    extract_memory_proposals,
)


class ProjectMemoryTests(unittest.TestCase):
    def _store(self, td: str, name: str = "project") -> ProjectMemoryStore:
        root = Path(td) / name
        root.mkdir()
        return ProjectMemoryStore(root)

    def test_owner_confirmed_note_is_persisted_privately_and_used_as_context(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            entry, created = memory.add(
                "architecture",
                "Заказы обрабатываются через bot/services/orders.py.",
                "bot/services/orders.py:OrderService",
            )
            self.assertTrue(created)
            self.assertEqual(entry["status"], "confirmed")
            self.assertIn("OrderService", memory.context())
            self.assertFalse(memory.path.is_relative_to(memory.root))
            self.assertEqual(memory.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(memory.directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual(ProjectMemoryStore(memory.root).list()[0]["id"], entry["id"])

    def test_reviewer_suggestion_stays_pending_until_owner_approves(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            pending = memory.add_pending_many(
                [{
                    "category": "api",
                    "text": "Playerok API calls are isolated in playerok/client.py.",
                    "evidence": "playerok/client.py:PlayerokClient",
                }],
                "0123456789",
            )
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["status"], "pending")
            self.assertNotIn("playerok/client.py", memory.context())
            approved = memory.approve(pending[0]["id"])
            self.assertEqual(approved["status"], "confirmed")
            self.assertIn("playerok/client.py", memory.context())

    def test_rejected_entries_are_excluded_and_can_be_removed(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            entry, _ = memory.add("issue", "Old workaround is no longer needed.", status="pending")
            memory.reject(entry["id"])
            self.assertNotIn("Old workaround", memory.context())
            self.assertEqual(memory.list(), [])
            self.assertEqual(memory.list(include_rejected=True)[0]["status"], "rejected")
            memory.remove(entry["id"])
            self.assertEqual(memory.list(include_rejected=True), [])

    def test_duplicate_notes_are_not_added_twice(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            first, first_created = memory.add("decision", "Use one shared repository layer.")
            second, second_created = memory.add("decision", "  Use one shared   repository layer.  ")
            self.assertTrue(first_created)
            self.assertFalse(second_created)
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(len(memory.list()), 1)

    def test_secret_like_notes_are_rejected(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            with self.assertRaises(ProjectMemoryError):
                memory.add("api", "OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz012345")
            self.assertEqual(memory.list(), [])

    def test_corrupt_memory_is_preserved_without_overwrite(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            memory.path.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ProjectMemoryCorruptError):
                memory.add("general", "Must not overwrite corrupt state.")
            self.assertEqual(memory.path.read_text(encoding="utf-8"), "{broken")

    def test_memory_isolated_between_projects(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            first = self._store(td, "one")
            second = self._store(td, "two")
            first.add("architecture", "Project one uses aiogram.")
            self.assertIn("aiogram", first.context())
            self.assertNotIn("aiogram", second.context())
            self.assertNotEqual(first.path, second.path)

    def test_proposal_parser_handles_json_and_filters_secret_like_items(self):
        report = (
            "Review passed.\nPROJECT_MEMORY_PROPOSALS_JSON:\n"
            '[{"category":"decision","text":"Keep API clients behind adapters.",'
            '"evidence":"core/ports.py"},{"category":"api",'
            '"text":"OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz012345"}]'
        )
        proposals = extract_memory_proposals(report)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["category"], "decision")
        fence = chr(96) * 3
        self.assertEqual(
            extract_memory_proposals("PROJECT_MEMORY_PROPOSALS_JSON:\n" + fence + "json\n[]\n" + fence),
            [],
        )
        self.assertEqual(extract_memory_proposals("No appendix."), [])

    def test_malformed_entry_shapes_fail_closed(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"XDG_STATE_HOME": str(Path(td) / "state")}
        ):
            memory = self._store(td)
            memory.path.write_text(
                '{"schema_version":1,"project_root":' + repr(str(memory.root)).replace("'", '"')
                + ',"revision":0,"entries":[{"id":[],"category":[],"status":[],"text":"x"}]}',
                encoding="utf-8",
            )
            with self.assertRaises(ProjectMemoryCorruptError):
                memory.list()


if __name__ == "__main__":
    unittest.main()
