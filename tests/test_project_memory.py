from __future__ import annotations

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ai_team.project_memory import (
    MAX_CONTENT_CHARS,
    ProjectMemoryConflictError,
    ProjectMemoryCorruptError,
    ProjectMemoryError,
    ProjectMemoryStore,
    extract_memory_proposals,
    main,
)


class ProjectMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.root = self.base / "project"
        self.root.mkdir()
        self.store = ProjectMemoryStore(self.root)

    def test_add_always_creates_pending_and_records_required_fields(self):
        entry, created = self.store.add(
            "architecture", "The API layer lives in app/api.",
            source="ai:reviewer", confidence=0.9,
        )
        self.assertTrue(created)
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["project_id"], self.store.project_id)
        self.assertEqual(entry["category"], "architecture")
        self.assertEqual(entry["source"], "ai:reviewer")
        self.assertEqual(entry["confidence"], 0.9)
        self.assertRegex(entry["id"], r"^[a-f0-9]{16}$")
        self.assertRegex(entry["fingerprint"], r"^[a-f0-9]{64}$")
        self.assertIn("created_at", entry)
        self.assertIn("updated_at", entry)
        self.assertFalse(self.store.path.is_relative_to(self.root))
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.directory.stat().st_mode & 0o777, 0o700)

    def test_approval_rejection_and_archive_lifecycle(self):
        accepted, _ = self.store.add("decisions", "Use SQLite only after measuring file-store limits.")
        rejected, _ = self.store.add("constraints", "Do not run production actions.")
        self.assertEqual(self.store.approve(accepted["id"])["status"], "approved")
        self.assertEqual(self.store.reject(rejected["id"])["status"], "rejected")
        self.assertEqual(self.store.archive(accepted["id"])["status"], "archived")
        self.assertEqual(self.store.archive(rejected["id"])["status"], "archived")
        with self.assertRaises(ProjectMemoryConflictError):
            self.store.approve(rejected["id"])
        with self.assertRaises(ProjectMemoryConflictError):
            self.store.archive(accepted["id"])

    def test_pending_and_rejected_entries_never_enter_context(self):
        pending, _ = self.store.add("architecture", "Unverified architecture claim about payments.")
        rejected, _ = self.store.add("known_issues", "The worker has a confirmed outage.")
        self.store.reject(rejected["id"])
        self.assertNotIn("Unverified architecture", self.store.get_context("architecture"))
        self.assertNotIn("confirmed outage", self.store.get_context("worker"))
        self.assertEqual([x["id"] for x in self.store.list_pending()], [pending["id"]])
        approved, _ = self.store.add("architecture", "Payment processing uses app/payments/service.py.")
        self.store.approve(approved["id"])
        self.assertIn("app/payments/service.py", self.store.get_context("payment processing"))

    def test_project_isolation(self):
        other_root = self.base / "other"
        other_root.mkdir()
        other = ProjectMemoryStore(other_root)
        first, _ = self.store.add("conventions", "Project A uses ruff.")
        other_entry, _ = other.add("conventions", "Project B uses black.")
        self.store.approve(first["id"])
        other.approve(other_entry["id"])
        self.assertNotEqual(self.store.project_id, other.project_id)
        self.assertNotEqual(self.store.path, other.path)
        self.assertIn("ruff", self.store.get_context("ruff"))
        self.assertNotIn("black", self.store.get_context("ruff"))

    def test_duplicate_fingerprint_ignores_case_whitespace_and_punctuation(self):
        first, created = self.store.add("decisions", "Use one shared repository layer.")
        second, duplicate_created = self.store.add("decisions", "  USE one shared,   repository layer! ")
        self.assertTrue(created)
        self.assertFalse(duplicate_created)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertEqual(len(self.store.list_entries(statuses=("pending",))), 1)

    def test_same_content_in_different_categories_is_not_a_duplicate(self):
        first, _ = self.store.add("decisions", "Keep API boundaries explicit.")
        second, created = self.store.add("conventions", "Keep API boundaries explicit.")
        self.assertTrue(created)
        self.assertNotEqual(first["fingerprint"], second["fingerprint"])

    def test_secret_filter_rejects_common_credentials_and_tokens(self):
        secrets = [
            "OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz012345",
            "password=hunter2-very-secret",
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "-----BEGIN PRIVATE KEY-----",
            "client_secret=0123456789abcdef",
        ]
        for value in secrets:
            with self.subTest(value=value[:24]):
                with self.assertRaises(ProjectMemoryError):
                    self.store.add("verified_facts", value)
        self.assertEqual(self.store.list_entries(statuses=tuple(["pending", "approved"])), [])

    def test_limits_per_record_and_total_project_memory(self):
        with self.assertRaises(ProjectMemoryError):
            self.store.add("architecture", "x" * (MAX_CONTENT_CHARS + 1))
        small_store = ProjectMemoryStore(self.root)
        import ai_team.project_memory as memory_module
        with patch.object(memory_module, "MAX_ENTRIES", 2):
            small_store.add("architecture", "First independent record.")
            small_store.add("decisions", "Second independent record.")
            with self.assertRaises(ProjectMemoryError):
                small_store.add("constraints", "Third independent record.")

    def test_search_ranks_phrase_and_token_relevance(self):
        items = [
            ("architecture", "The billing service owns invoice calculation and payment state."),
            ("known_issues", "The dashboard occasionally renders stale analytics."),
            ("decisions", "Billing service owns deployments and alerts."),
        ]
        for category, content in items:
            entry, _ = self.store.add(category, content, confidence=0.8)
            self.store.approve(entry["id"])
        results = self.store.search("billing service invoice calculation", limit=10)
        self.assertGreaterEqual(len(results), 2)
        self.assertIn("billing service", results[0]["content"].lower())
        self.assertGreater(results[0]["relevance"], results[-1]["relevance"])
        category_results = self.store.search("billing", category="decisions")
        self.assertEqual(len(category_results), 1)
        self.assertEqual(category_results[0]["category"], "decisions")

    def test_search_uses_fts_candidate_ids(self):
        first, _ = self.store.add("architecture", "The billing service owns invoice calculation.")
        second, _ = self.store.add("known_issues", "The dashboard has an unrelated analytics issue.")
        self.store.approve(first["id"])
        self.store.approve(second["id"])
        with patch.object(self.store, "_fts_ids", return_value={first["id"]}) as fts:
            results = self.store.search("billing unrelated analytics", limit=10)
        self.assertEqual([first["id"]], [item["id"] for item in results])
        fts.assert_called_once()

    def test_search_defaults_to_approved_status_only(self):
        self.store.add("architecture", "A pending memory note about scheduling.")
        self.assertEqual(self.store.search("scheduling"), [])
        self.assertEqual(self.store.search("scheduling", statuses=("pending",))[0]["status"], "pending")

    def test_stale_records_are_excluded_and_cleanup_archives_without_deleting(self):
        entry, _ = self.store.add("verified_facts", "Old but useful project fact.")
        self.store.approve(entry["id"])
        with self.store._lock():
            data = self.store._read_unlocked()
            data["entries"][0]["updated_at"] = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
            self.store._write_unlocked(data)
        self.assertEqual(self.store.search("useful project fact"), [])
        self.assertEqual(self.store.search("useful project fact", include_stale=True)[0]["stale"], True)
        archived = self.store.cleanup_stale(older_than_days=180)
        self.assertEqual(archived, [entry["id"]])
        self.assertEqual(self.store.list_entries(statuses=("archived",))[0]["id"], entry["id"])

    def test_corrupt_store_is_preserved(self):
        self.store.path.write_text("{broken", encoding="utf-8")
        os.chmod(self.store.path, 0o600)
        with self.assertRaises(ProjectMemoryCorruptError):
            self.store.add("architecture", "Should not overwrite a corrupt store.")
        self.assertEqual(self.store.path.read_text(encoding="utf-8"), "{broken")

    def test_parallel_writes_do_not_lose_records(self):
        def add(index: int):
            return self.store.add("verified_facts", f"Independent verified fact number {index}.")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(add, range(32)))
        self.assertTrue(all(created for _, created in results))
        self.assertEqual(len(self.store.list_entries(statuses=("pending",))), 32)
        data = json.loads(self.store.path.read_text(encoding="utf-8"))
        self.assertEqual(data["revision"], 32)

    def test_interrupted_atomic_replace_keeps_previous_store_recoverable(self):
        first, _ = self.store.add("architecture", "Known good state before interrupted write.")
        original = self.store.path.read_bytes()
        import ai_team.project_memory as memory_module
        with patch.object(memory_module.os, "replace", side_effect=OSError("simulated crash before replace")):
            with self.assertRaises(OSError):
                self.store.add("decisions", "This write never became visible.")
        self.assertEqual(self.store.path.read_bytes(), original)
        self.assertEqual(self.store.list_entries(statuses=("pending",))[0]["id"], first["id"])
        recovered, created = self.store.add("constraints", "A later write succeeds after recovery.")
        self.assertTrue(created)
        self.assertEqual(len(self.store.list_entries(statuses=("pending",))), 2)
        self.assertEqual(recovered["status"], "pending")

    def test_symlink_store_file_fails_closed(self):
        target = self.base / "elsewhere.json"
        target.write_text("{}", encoding="utf-8")
        self.store.path.symlink_to(target)
        with self.assertRaises(ProjectMemoryError):
            self.store.list_pending()
        self.assertEqual(target.read_text(encoding="utf-8"), "{}")

    def test_memory_proposal_parser_only_accepts_supported_categories_and_valid_json(self):
        report = (
            "Review complete.\nPROJECT_MEMORY_PROPOSALS_JSON:\n"
            '[{"category":"architecture","content":"The API adapter lives in app/api.py.","confidence":0.92},'
            '{"category":"api","content":"Unsupported category"},'
            '{"category":"decisions","content":"OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz012345"}]\n'
            "Вердикт: APPROVE"
        )
        proposals = extract_memory_proposals(report)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["category"], "architecture")
        self.assertEqual(proposals[0]["confidence"], 0.92)
        self.assertEqual(extract_memory_proposals("No proposals"), [])
        self.assertEqual(extract_memory_proposals("PROJECT_MEMORY_PROPOSALS_JSON: not json"), [])

    def test_fts_index_preserves_entries_and_recovers(self):
        first, _ = self.store.add("architecture", "The API adapter lives in app/api.py.")
        second, _ = self.store.add("decisions", "Use SQLite only after measuring file-store limits.")
        pending, _ = self.store.add("known_issues", "The worker has a private pending outage signal.")
        self.store.approve(first["id"])
        self.store.approve(second["id"])
        self.assertTrue(self.store.index_path.is_file())

        results = self.store.search("adapter", limit=10)
        ids = {item["id"] for item in results}
        self.assertIn(first["id"], ids)
        self.assertNotIn(pending["id"], ids)
        limits = self.store.search("SQLite limits", limit=10)
        self.assertIn(second["id"], {item["id"] for item in limits})

        # A missing/corrupt index must degrade to the lexical path, not lose memory.
        self.store.index_path.unlink()
        recovered = self.store.search("adapter HTTP", limit=10)
        self.assertIn(first["id"], {item["id"] for item in recovered})
        self.assertIn(second["id"], {item["id"] for item in self.store.search("SQLite limits", limit=10)})

        # Any write rebuilds the index and keeps all entries searchable.
        third, _ = self.store.add("verified_facts", "A new verified fact about backups.")
        self.store.approve(third["id"])
        rebuilt = self.store.search("backups", limit=10)
        self.assertIn(third["id"], {item["id"] for item in rebuilt})
        self.assertIn(first["id"], {item["id"] for item in self.store.search("adapter", limit=10)})

    def test_migration_preserves_approved_entries_and_pending_exclusion(self):
        approved, _ = self.store.add("architecture", "Legacy approved architecture fact.")
        pending, _ = self.store.add("constraints", "Legacy pending constraint.")
        self.store.approve(approved["id"])
        # Simulate a pre-FTS install: index absent, memory.json intact.
        self.store.index_path.unlink(missing_ok=True)
        self.assertIn("Legacy approved architecture fact", self.store.get_context("legacy architecture"))
        self.assertNotIn("Legacy pending constraint", self.store.get_context("legacy constraint"))
        # Next write rebuilds the index without dropping the approved entry.
        new, _ = self.store.add("verified_facts", "Post-migration verified fact.")
        self.store.approve(new["id"])
        self.assertIn("Legacy approved architecture fact", self.store.get_context("legacy architecture"))
        self.assertNotIn("Legacy pending constraint", self.store.get_context("legacy constraint"))
        self.assertIn("Post-migration verified fact", self.store.get_context("post-migration verified"))

    def test_cli_commands_add_pending_approve_search_and_archive(self):
        self.assertEqual(main(["--root", str(self.root), "add", "decisions", "Use an adapter for HTTP clients."]), 0)
        pending = self.store.list_pending()
        self.assertEqual(len(pending), 1)
        entry_id = pending[0]["id"]
        self.assertEqual(main(["--root", str(self.root), "approve", entry_id]), 0)
        self.assertEqual(main(["--root", str(self.root), "search", "HTTP clients"]), 0)
        self.assertEqual(main(["--root", str(self.root), "archive", entry_id]), 0)
        self.assertEqual(self.store.list_entries(statuses=("archived",))[0]["id"], entry_id)


if __name__ == "__main__":
    unittest.main()