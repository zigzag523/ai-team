#!/usr/bin/env python3
"""Bounded offline persistence soak for the Telegram controller fake API.

This is intentionally opt-in and cannot construct TelegramAPI or make network
requests. It uses temporary XDG state and a disposable project directory.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SOURCE = ROOT / "ai_team" / "telegram_controller.py"
SPEC = importlib.util.spec_from_file_location("ai_team_telegram_controller_soak", SOURCE)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("Could not load the Telegram controller module")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeAPI:
    """In-memory API double. Never opens a socket or calls Telegram."""

    def __init__(self) -> None:
        self.messages: list[tuple[int, str, object]] = []
        self._lock = threading.Lock()

    def send(self, chat_id: int, text: str, keyboard=None) -> dict[str, int]:
        with self._lock:
            self.messages.append((chat_id, text, keyboard))
            return {"message_id": len(self.messages)}

    def edit(self, chat_id: int, message_id: int, text: str, keyboard=None) -> None:
        self.send(chat_id, text, keyboard)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        return None

    def call(self, method: str, payload=None, timeout: int = 30):
        raise AssertionError(f"offline soak must not call API method {method!r}")


def make_update(update_id: int) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "from": {"id": 7},
            "chat": {"id": 7, "type": "private"},
            "text": "/help",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="explicitly run the offline soak")
    parser.add_argument("--iterations", type=int, default=250, help="number of unique fake updates (1..2000)")
    args = parser.parse_args()
    if not args.run:
        parser.error("refusing to run without explicit --run; this harness uses only a fake API")
    if not 1 <= args.iterations <= 2000:
        parser.error("--iterations must be between 1 and 2000")

    with tempfile.TemporaryDirectory(prefix="ai-team-telegram-soak-") as temporary:
        base = Path(temporary)
        state = base / "state"
        config = base / "config"
        project = base / "disposable-project"
        for directory in (state, config, project):
            directory.mkdir(mode=0o700)
        old_state = os.environ.get("XDG_STATE_HOME")
        old_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_STATE_HOME"] = str(state)
        os.environ["XDG_CONFIG_HOME"] = str(config)
        try:
            api = FakeAPI()
            controller = MODULE.Controller(project, api, owner_id=7)
            for update_id in range(1, args.iterations + 1):
                controller._ingest_update(make_update(update_id))

            inbox = controller._inbox
            expected_offset = args.iterations + 1
            if controller.offset != expected_offset:
                raise AssertionError(f"offset={controller.offset}, expected {expected_offset}")
            if len(inbox) > MODULE.INBOX_MAX_RECORDS:
                raise AssertionError(f"inbox exceeded its cap: {len(inbox)}")
            if len(api.messages) != args.iterations:
                raise AssertionError(f"reply count={len(api.messages)}, expected {args.iterations}")

            # Redelivery in the same instance and after reconstructing from disk
            # must not execute the command or send another response.
            last_update = make_update(args.iterations)
            controller._ingest_update(last_update)
            # This oldest ID has fallen out of the bounded inbox. The monotonic
            # offset must still suppress its stale redelivery.
            controller._ingest_update(make_update(1))
            recovered_api = FakeAPI()
            recovered = MODULE.Controller(project, recovered_api, owner_id=7)
            recovered._ingest_update(last_update)
            recovered._ingest_update(make_update(1))
            if len(api.messages) != args.iterations or recovered_api.messages:
                raise AssertionError("duplicate/stale update produced an extra response")
            if recovered.offset != expected_offset:
                raise AssertionError(f"recovered offset={recovered.offset}, expected {expected_offset}")

            print(
                "OFFLINE SOAK PASSED: "
                f"{args.iterations} unique updates; inbox records={len(inbox)}; "
                "same-process and restart redelivery deduplicated; no network calls."
            )
        finally:
            if old_state is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_state
            if old_config is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_config
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
