from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import attachments as A
from ai_team.task_store import TaskStore


PNG_BYTES = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF_BYTES = b"GIF89a" + b"\x00" * 64
WEBP_BYTES = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 32


class AttachmentStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.base / "state"),
            "XDG_CONFIG_HOME": str(self.base / "config"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.root = self.base / "project"
        self.root.mkdir()

    # ── Content sniffing and validation ────────────────────────────────

    def test_sniff_accepts_real_images_and_rejects_everything_else(self):
        self.assertEqual(A.sniff_image(PNG_BYTES), "image/png")
        self.assertEqual(A.sniff_image(JPEG_BYTES), "image/jpeg")
        self.assertEqual(A.sniff_image(GIF_BYTES), "image/gif")
        self.assertEqual(A.sniff_image(WEBP_BYTES), "image/webp")
        self.assertIsNone(A.sniff_image(b"<svg xmlns='x'></svg>"))
        self.assertIsNone(A.sniff_image(b"BM" + b"\x00" * 64))
        self.assertIsNone(A.sniff_image(b"plain text not an image"))
        self.assertIsNone(A.sniff_image(b""))
        self.assertIsNone(A.sniff_image(PNG_BYTES[:6]))  # truncated magic

    def test_save_rejects_non_image_and_declared_mismatch(self):
        with self.assertRaises(A.AttachmentError):
            A.save_image(self.root, "staging", b"not an image at all",
                         declared_mime="image/png")
        with self.assertRaises(A.AttachmentError):
            A.save_image(self.root, "staging", JPEG_BYTES,
                         declared_mime="image/png")
        with self.assertRaises(A.AttachmentError):
            A.save_image(self.root, "staging", PNG_BYTES[:4])
        # Unknown declared MIME falls back to the sniffed truth.
        record = A.save_image(self.root, "staging", PNG_BYTES,
                              declared_mime="image/unknown-format")
        self.assertEqual(record["mime"], "image/png")

    def test_oversize_image_is_rejected(self):
        oversized = PNG_BYTES + b"\x00" * (A.MAX_IMAGE_BYTES + 1)
        with self.assertRaises(A.AttachmentError):
            A.save_image(self.root, "staging", oversized)

    # ── Storage layout, permissions, atomicity ─────────────────────────

    def test_saved_file_is_private_atomic_and_outside_the_worktree(self):
        record = A.save_image(self.root, "t-task1", PNG_BYTES,
                              declared_mime="image/png", note="kind=photo")
        path = A.attachment_file(self.root, "t-task1", record["id"])
        self.assertTrue(path.is_file())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        # Store lives in the XDG state dir, never inside the Git worktree.
        self.assertNotIn(str(self.root.resolve()), str(path.resolve()))
        # Records carry no absolute paths or binary content.
        self.assertNotIn(str(self.base), json.dumps(record, ensure_ascii=False))
        self.assertEqual(record["note"], "kind=photo")
        # Round-trip with integrity check.
        data = A.load_image(self.root, "t-task1", record["id"], expected=record)
        self.assertEqual(data, PNG_BYTES)
        with self.assertRaises(A.AttachmentError):
            A.load_image(self.root, "t-task1", record["id"],
                         expected={**record, "sha256": "0" * 64})

    def test_corrupt_file_on_disk_is_detected(self):
        record = A.save_image(self.root, "t-task1", PNG_BYTES)
        path = A.attachment_file(self.root, "t-task1", record["id"])
        path.write_bytes(b"garbage bytes")
        with self.assertRaises(A.AttachmentError):
            A.load_image(self.root, "t-task1", record["id"], expected=record)

    # ── Limits ─────────────────────────────────────────────────────────

    def test_per_task_count_limit(self):
        for _ in range(A.MAX_ATTACHMENTS_PER_TASK):
            A.save_image(self.root, "t-task1", PNG_BYTES)
        with self.assertRaises(A.AttachmentError):
            A.save_image(self.root, "t-task1", PNG_BYTES)

    # ── Path traversal / symlink protection ────────────────────────────

    def test_path_traversal_ids_are_rejected(self):
        for bad in ("../evil", "/abs", "t/../../x", "STAGING", "..", ""):
            with self.assertRaises(A.AttachmentError):
                A.save_image(self.root, bad, PNG_BYTES)
        record = A.save_image(self.root, "t-task1", PNG_BYTES)
        for bad_id in ("../" + record["id"], record["id"] + "/../../x",
                       "zzzzzzzzzzzzzzzz", ""):
            with self.assertRaises(A.AttachmentError):
                A.attachment_file(self.root, "t-task1", bad_id)

    def test_symlinked_task_directory_fails_closed(self):
        store = A.store_dir(self.root)
        target = self.base / "elsewhere"
        target.mkdir()
        (store / "t-link").symlink_to(target, target_is_directory=True)
        with self.assertRaises(A.AttachmentError):
            A.save_image(self.root, "t-link", PNG_BYTES)

    def test_symlinked_pending_file_fails_closed(self):
        record = A.save_image(self.root, "staging", PNG_BYTES)
        A.save_pending(self.root, [record])
        path = A.pending_path(self.root)
        path.unlink()
        path.symlink_to(A.attachment_file(self.root, "staging", record["id"]))
        with self.assertRaises(A.AttachmentError):
            A.load_pending(self.root)

    # ── Project isolation ──────────────────────────────────────────────

    def test_projects_never_share_attachment_files(self):
        other_root = self.base / "other-project"
        other_root.mkdir()
        record = A.save_image(self.root, "t-task1", PNG_BYTES)
        A.save_pending(self.root, [record])
        # Same task id, different project: nothing is visible there.
        with self.assertRaises(A.AttachmentError):
            A.attachment_file(other_root, "t-task1", record["id"])
        self.assertEqual(A.load_pending(other_root), [])
        self.assertNotEqual(TaskStore(self.root).directory,
                            TaskStore(other_root).directory)

    # ── Pending records survive a restart ──────────────────────────────

    def test_pending_records_roundtrip_and_reject_corruption(self):
        record = A.save_image(self.root, "staging", PNG_BYTES)
        A.save_pending(self.root, [record])
        loaded = A.load_pending(self.root)
        self.assertEqual([item["id"] for item in loaded], [record["id"]])
        self.assertTrue(A.pending_file(self.root, record).is_file())
        # Corrupt schema is rejected, never rewritten.
        A.pending_path(self.root).write_text('{"schema_version": 99}', encoding="utf-8")
        with self.assertRaises(A.AttachmentError):
            A.load_pending(self.root)
        # Path traversal inside pending.json is rejected.
        A.pending_path(self.root).write_text(json.dumps({
            "schema_version": A.PENDING_SCHEMA_VERSION,
            "items": [{"id": "a" * 16, "path": "../../etc/passwd",
                       "task_id": "staging"}],
        }), encoding="utf-8")
        with self.assertRaises(A.AttachmentError):
            A.load_pending(self.root)

    def test_rehome_moves_staging_file_into_task_and_discard_is_explicit(self):
        record = A.save_image(self.root, "staging", PNG_BYTES, note="kind=photo")
        A.save_pending(self.root, [record])
        store = TaskStore(self.root)
        task = store.create("title", "request", [])
        moved = A.rehome_record(self.root, record, task["id"])
        self.assertEqual(moved["task_id"], task["id"])
        self.assertTrue(moved["path"].startswith(f"attachments/{task['id']}/"))
        with self.assertRaises(A.AttachmentError):
            A.pending_file(self.root, record)  # staging file is gone
        # Task record keeps the image after "restart".
        task["attachments"] = [moved]
        store.save(task)
        reloaded = store.load(task["id"])
        self.assertEqual(reloaded["attachments"][0]["id"], record["id"])
        data = A.load_image(self.root, task["id"], record["id"])
        self.assertEqual(data, PNG_BYTES)
        # Explicit discard removes only staging files.
        second = A.save_image(self.root, "staging", JPEG_BYTES)
        A.save_pending(self.root, [second])
        self.assertEqual(A.discard_pending(self.root), 1)
        self.assertEqual(A.load_pending(self.root), [])
        with self.assertRaises(A.AttachmentError):
            A.pending_file(self.root, second)  # staging file deleted
        self.assertTrue(A.attachment_file(self.root, task["id"],
                                          record["id"]).is_file())

    # ── Router content part ────────────────────────────────────────────

    def test_image_part_is_a_bounded_data_uri(self):
        record = A.save_image(self.root, "t-task1", PNG_BYTES)
        part = A.image_part(self.root, "t-task1", record["id"])
        self.assertEqual(part["type"], "image_url")
        url = part["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        too_big = PNG_BYTES + b"\x00" * (A.DATA_URI_IMAGE_BYTES)
        if len(too_big) <= A.MAX_IMAGE_BYTES:
            big = A.save_image(self.root, "t-task2", too_big)
            with self.assertRaises(A.AttachmentError):
                A.image_part(self.root, "t-task2", big["id"])

    # ── Cleanup protects active work ───────────────────────────────────

    def test_cleanup_removes_only_stale_inactive_files(self):
        active = A.save_image(self.root, "t-active", PNG_BYTES)
        stale_dir_task = A.save_image(self.root, "t-stale", PNG_BYTES)
        staged = A.save_image(self.root, "staging", PNG_BYTES)
        stale_path = A.attachment_file(self.root, "t-stale",
                                       stale_dir_task["id"])
        old = stale_path.stat().st_mtime - 30 * 24 * 3600
        os.utime(stale_path, (old, old))
        removed = A.cleanup(self.root, keep_task_ids={"t-active"})
        self.assertEqual(removed, 1)
        self.assertFalse(stale_path.exists())
        self.assertTrue(A.attachment_file(self.root, "t-active",
                                          active["id"]).is_file())
        self.assertTrue(A.pending_file(self.root, staged).is_file())


if __name__ == "__main__":
    unittest.main()
