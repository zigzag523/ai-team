from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from ai_team import attachments as attachment_store
from ai_team.task_store import TaskStore


SOURCE = Path(__file__).resolve().parents[1] / "ai_team" / "telegram_controller.py"
SPEC = importlib.util.spec_from_file_location("ai_team_telegram_controller_vision", SOURCE)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)

PNG_BYTES = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 64


class FakeAPI:
    def __init__(self, download_bytes: bytes | None = None):
        self.messages = []
        self.download_calls = []
        self._download_bytes = download_bytes
        self.lock = threading.Lock()

    def send(self, chat_id, text, keyboard=None):
        with self.lock:
            self.messages.append((chat_id, text, keyboard))
            return {"message_id": len(self.messages)}

    def edit(self, chat_id, message_id, text, keyboard=None):
        with self.lock:
            self.messages.append((chat_id, text, keyboard))

    def answer_callback(self, callback_id, text=""):
        pass

    def download(self, file_id, max_bytes):
        self.download_calls.append((file_id, max_bytes))
        if self._download_bytes is None:
            raise RuntimeError("download disabled in test")
        return self._download_bytes


def photo_message(*sizes, caption=None, file_ids=None):
    photo = []
    for index, (width, height) in enumerate(sizes):
        file_id = file_ids[index] if file_ids else f"photo-{width}x{height}"
        photo.append({"file_id": file_id, "width": width, "height": height,
                      "file_unique_id": f"u{index}"})
    message = {"message_id": 1, "photo": photo, "date": 0}
    if caption:
        message["caption"] = caption
    return message


class TelegramVisionIntakeTests(unittest.TestCase):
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
        self.api = FakeAPI(download_bytes=PNG_BYTES)
        self.controller = MODULE.Controller(self.root, self.api, owner_id=777)
        # Jobs are executed synchronously in these tests: the production
        # queue worker thread must never race the assertions or write into
        # the temp state directory while it is being cleaned up.
        self.controller._execute_job = lambda job: 0

    def tearDown(self) -> None:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.controller._queue_lock:
                thread = self.controller._worker_thread
            if thread is None:
                break
            time.sleep(0.01)

    def make_png(self) -> str:
        path = self.base / f"img-{self.id().split('.')[-1]}.png"
        path.write_bytes(PNG_BYTES)
        return str(path)

    # ── Extraction rules ───────────────────────────────────────────────

    def test_extract_image_picks_largest_photo_and_image_documents(self):
        message = photo_message((90, 60), (800, 600), (320, 240))
        file_id, mime, kind = MODULE.Controller._extract_image(message)
        self.assertEqual(file_id, "photo-800x600")
        self.assertIsNone(mime)
        self.assertEqual(kind, "photo")
        document = {"document": {"file_id": "doc-1", "mime_type": "image/png",
                                 "file_unique_id": "du"}}
        self.assertEqual(MODULE.Controller._extract_image(document)[2], "document")
        svg = {"document": {"file_id": "doc-2", "mime_type": "image/svg+xml"}}
        self.assertIsNone(MODULE.Controller._extract_image(svg))
        self.assertIsNone(MODULE.Controller._extract_image({"text": "hi"}))
        malformed = {"photo": [{"width": 10, "height": 10}]}  # no file_id
        self.assertIsNone(MODULE.Controller._extract_image(malformed))

    # ── Caption flow ───────────────────────────────────────────────────

    def test_photo_with_caption_is_stored_and_chained_to_vision_job(self):
        message = photo_message((640, 480), caption="Найди ошибку на кнопке")
        self.controller.handle_message(message, 42)
        self.assertEqual(len(self.controller.pending_images), 1)
        record = self.controller.pending_images[0]
        self.assertEqual(record["mime"], "image/png")
        path = attachment_store.pending_file(self.root, record)
        self.assertTrue(path.is_file())
        # Receipt confirmation with processing status.
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("принято" in text.lower() for text in texts))
        self.assertTrue(any("Анализирую" in text for text in texts))
        # A vision job is queued with the caption as instruction.
        self.assertEqual(len(self.controller._jobs), 1)
        job = self.controller._jobs[0]
        self.assertEqual(job["kind"], "vision")
        self.assertEqual(job["payload"]["instruction"], "Найди ошибку на кнопке")
        self.assertEqual(len(job["payload"]["paths"]), 1)
        self.assertTrue(Path(job["payload"]["paths"][0]).is_file())

    def test_multiple_images_reach_the_vision_call_together(self):
        self.controller.handle_message(photo_message((100, 100), caption="сравни"), 42)
        self.controller.handle_message(photo_message((200, 200)), 42)
        self.assertEqual(len(self.controller.pending_images), 2)
        self.assertEqual(len(self.controller._jobs), 1)
        captured = []

        def fake_run_cli(root, *args, timeout=1800):
            captured.append(args)
            return 0, "ок"

        self.controller._create_plan = lambda *a, **k: 0
        with patch.object(MODULE, "_run_cli", fake_run_cli):
            code = self.controller._vision_sync(42, self.controller._jobs[0]["payload"])
        self.assertEqual(code, 0)
        image_args = list(captured[0])
        self.assertEqual(image_args.count("--image"), 2)

    # ── Image-then-text flow ───────────────────────────────────────────

    def test_uncaptioned_image_waits_for_text_instruction(self):
        self.controller.handle_message(photo_message((640, 480)), 42)
        self.assertEqual(len(self.controller._jobs), 0)
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("Пришли текстом" in text for text in texts))
        # The following plain text instruction starts the vision chain.
        self.controller.handle_message({"text": "Найди ошибку"}, 42)
        self.assertEqual(len(self.controller._jobs), 1)
        job = self.controller._jobs[0]
        self.assertEqual(job["kind"], "vision")
        self.assertEqual(job["payload"]["instruction"], "Найди ошибку")
        self.assertEqual(len(self.controller._jobs[0]["payload"]["paths"]), 1)

    def test_instruction_after_new_task_button_also_routes_to_vision(self):
        self.controller.handle_message(photo_message((640, 480)), 42)
        self.controller.pending_new_task = True
        self.controller.handle_message({"text": "оцени скриншот"}, 42)
        self.assertEqual(len(self.controller._jobs), 1)
        self.assertEqual(self.controller._jobs[0]["kind"], "vision")

    # ── Rejections ─────────────────────────────────────────────────────

    def test_corrupt_and_oversize_images_are_rejected_with_message(self):
        self.api._download_bytes = b"definitely not an image"
        self.controller.handle_message(photo_message((10, 10)), 42)
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("не распознан" in text for text in texts))
        self.assertEqual(self.controller.pending_images, [])

        self.api._download_bytes = PNG_BYTES + b"\x00" * (
            attachment_store.MAX_IMAGE_BYTES + 1 - len(PNG_BYTES))
        self.controller.handle_message(photo_message((10, 10)), 42)
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("слишком большое" in text for text in texts))
        self.assertEqual(self.controller.pending_images, [])
        self.assertEqual(len(self.controller._jobs), 0)

    def test_per_task_image_limit_is_enforced(self):
        for _ in range(attachment_store.MAX_ATTACHMENTS_PER_TASK):
            self.controller.handle_message(photo_message((10, 10)), 42)
        self.assertEqual(len(self.controller.pending_images),
                         attachment_store.MAX_ATTACHMENTS_PER_TASK)
        self.controller.handle_message(photo_message((10, 10)), 42)
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("лимит" in text.lower() for text in texts))
        self.assertEqual(len(self.controller.pending_images),
                         attachment_store.MAX_ATTACHMENTS_PER_TASK)

    def test_image_mime_document_accepted_and_svg_rejected(self):
        self.controller.handle_message(
            {"document": {"file_id": "d1", "mime_type": "image/png",
                          "file_unique_id": "u"}}, 42)
        self.assertEqual(len(self.controller.pending_images), 1)
        before = len(self.api.messages)
        self.controller.handle_message(
            {"document": {"file_id": "d2", "mime_type": "image/svg+xml",
                          "file_unique_id": "v"}}, 42)
        self.assertEqual(len(self.controller.pending_images), 1)
        texts = [text for _chat, text, _kb in self.api.messages[before:]]
        self.assertTrue(any("SVG" in text for text in texts))

    # ── Cancel and restart ─────────────────────────────────────────────

    def test_cancel_discards_pending_images_and_files(self):
        self.controller.handle_message(photo_message((10, 10)), 42)
        record = self.controller.pending_images[0]
        path = attachment_store.pending_file(self.root, record)
        self.controller.handle_message({"text": "/cancel"}, 42)
        self.assertEqual(self.controller.pending_images, [])
        self.assertFalse(path.exists())
        self.assertEqual(attachment_store.load_pending(self.root), [])

    def test_pending_images_survive_controller_restart(self):
        self.controller.handle_message(photo_message((10, 10)), 42)
        fresh = MODULE.Controller(self.root, FakeAPI(download_bytes=PNG_BYTES),
                                  owner_id=777)
        self.assertEqual(len(fresh.pending_images), 1)
        record = fresh.pending_images[0]
        self.assertTrue(attachment_store.pending_file(self.root, record).is_file())

    # ── Attachment binding to a task ───────────────────────────────────

    def test_pending_images_are_attached_to_created_task_record(self):
        self.controller.handle_message(photo_message((10, 10)), 42)
        self.controller.handle_message(photo_message((20, 20)), 42)
        store = TaskStore(self.root)
        task = store.create("Тест", "запрос", [])
        attached = self.controller._attach_pending_images(42, task["id"])
        self.assertEqual(attached, 2)
        self.assertEqual(self.controller.pending_images, [])
        # Persisted record survives a "restart" of the store.
        reloaded = TaskStore(self.root).load(task["id"])
        self.assertEqual(len(reloaded["attachments"]), 2)
        for record in reloaded["attachments"]:
            data = attachment_store.load_image(self.root, task["id"],
                                               record["id"])
            self.assertEqual(data, PNG_BYTES)
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("прикреплено" in text.lower() for text in texts))

    # ── Vision job execution ───────────────────────────────────────────

    def test_vision_sync_success_embeds_analysis_and_creates_plan(self):
        calls = []

        def fake_run_cli(root, *args, timeout=1800):
            calls.append(args)
            return 0, "На скриншоте кнопка перекрыта текстом."

        created = []
        self.controller._create_plan = lambda chat_id, request: (
            created.append((chat_id, request)) or 0)
        with patch.object(MODULE, "_run_cli", fake_run_cli):
            code = self.controller._vision_sync(42, {
                "instruction": "Найди ошибку",
                "paths": [self.make_png()],
            })
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][0], "vision")
        self.assertEqual(created[0][0], 42)
        self.assertIn("АНАЛИЗ ИЗОБРАЖЕНИЙ", created[0][1])
        self.assertIn("Найди ошибку", created[0][1])

    def test_vision_sync_unavailable_is_honest_without_fallback(self):
        def fake_run_cli(root, *args, timeout=1800):
            return 2, "VISION_UNAVAILABLE: подтверждённая бесплатная vision-модель не настроена."

        created = []
        self.controller._create_plan = lambda *a, **k: created.append(a)
        with patch.object(MODULE, "_run_cli", fake_run_cli):
            code = self.controller._vision_sync(42, {
                "instruction": "x", "paths": [self.make_png()]})
        self.assertEqual(code, 2)
        self.assertEqual(created, [])
        texts = [text for _chat, text, _kb in self.api.messages]
        honest = next(text for text in texts if "Vision недоступен" in text)
        self.assertIn("не настроена", honest)
        self.assertIn("платную", honest)  # explicit no-paid-fallback statement

    def test_vision_sync_error_keeps_images_and_reports_failure(self):
        def fake_run_cli(root, *args, timeout=1800):
            return 1, "boom"

        created = []
        self.controller._create_plan = lambda *a, **k: created.append(a)
        with patch.object(MODULE, "_run_cli", fake_run_cli):
            code = self.controller._vision_sync(42, {
                "instruction": "x", "paths": [self.make_png()]})
        self.assertEqual(code, 1)
        self.assertEqual(created, [])
        texts = [text for _chat, text, _kb in self.api.messages]
        self.assertTrue(any("остановлен" in text for text in texts))

    def test_vision_job_payload_validation_rejects_bad_records(self):
        def write_queue(payload):
            path = self.controller.queue_path
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            record = {"id": "0123456789abcdef", "kind": "vision", "status": "queued",
                      "chat_id": 1, "message_id": None, "label": "L",
                      "payload": payload}
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"schema_version": MODULE.JOB_SCHEMA_VERSION,
                           "jobs": [record]}, stream)
            return path

        valid = {"instruction": "x", "paths": ["/tmp/a.png"]}
        write_queue(valid)
        self.assertEqual(self.controller._load_job_queue()[0]["payload"], valid)
        for bad in (
            {"instruction": "", "paths": ["/tmp/a.png"]},
            {"instruction": "x", "paths": []},
            {"instruction": "x", "paths": ["/tmp/a.png"], "extra": 1},
            {"instruction": "x" * 4001, "paths": ["/tmp/a.png"]},
            {"instruction": "x", "paths": [1]},
        ):
            with self.subTest(bad=bad):
                write_queue(bad)
                with self.assertRaises(RuntimeError):
                    self.controller._load_job_queue()


class TelegramDownloadSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)

    def test_download_never_leaks_bot_token_in_errors(self):
        api = MODULE.TelegramAPI("SECRETTOKEN123456")

        def failing_urlopen(request, timeout=0):
            raise urllib.error.URLError(
                "refused https://api.telegram.org/file/botSECRETTOKEN123456/x")

        with patch.object(MODULE.urllib.request, "urlopen", failing_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                api.download("file-id", 100)
        self.assertNotIn("SECRETTOKEN123456", str(ctx.exception))

    def test_download_enforces_byte_cap(self):
        api = MODULE.TelegramAPI("SECRETTOKEN123456")

        class FakeHTTPResponse:
            def __init__(self, payload: bytes):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size=-1):
                if size is None or size < 0:
                    chunk, self._payload = self._payload, b""
                    return chunk
                chunk, self._payload = self._payload[:size], self._payload[size:]
                return chunk

        responses = iter([
            FakeHTTPResponse(json.dumps(
                {"ok": True, "result": {"file_path": "photos/x.jpg"}}).encode()),
            FakeHTTPResponse(b"A" * 5000),
        ])
        with patch.object(MODULE.urllib.request, "urlopen",
                          lambda *a, **k: next(responses)):
            with self.assertRaises(RuntimeError) as ctx:
                api.download("file-id", max_bytes=1000)
        self.assertIn("лимит", str(ctx.exception).lower())
        self.assertNotIn("SECRETTOKEN", str(ctx.exception))

    def test_download_rejects_traversal_file_paths(self):
        api = MODULE.TelegramAPI("SECRETTOKEN123456")

        class FakeHTTPResponse:
            def __init__(self, payload: bytes):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size=-1):
                chunk, self._payload = self._payload, b""
                return chunk

        response = FakeHTTPResponse(json.dumps(
            {"ok": True, "result": {"file_path": "../../etc/passwd"}}).encode())
        with patch.object(MODULE.urllib.request, "urlopen",
                          lambda *a, **k: response):
            with self.assertRaises(RuntimeError) as ctx:
                api.download("file-id", 1000)
        self.assertNotIn("SECRETTOKEN", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
