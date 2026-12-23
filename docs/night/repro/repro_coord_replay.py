"""Repro: EventPublisher.replay/events_for_task/verify_chain stop at the first 1000 journal records.

Run from the repository root AFTER merging PR #72:
    python docs/night/repro/repro_coord_replay.py

Observed on the integrated tree:
  published journal ids: 1 and 1202
  replay returned 1 record, max journal id 1
  events_for_task("task-0001-test") -> ['task.created']  (terminal task.completed at id 1202 is invisible)
Root cause: ai_team/coordination_events.py::replay calls
EventStore.read_events(after_id=0, limit=limit*3); EventStore.read_events caps limit at 1000.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ai_team.coordination_contracts import EventEnvelope  # noqa: E402
from ai_team.coordination_events import EventPublisher  # noqa: E402


def main() -> int:
    root = Path(tempfile.mkdtemp())
    publisher = EventPublisher(root, directory=root / "rt")
    first = publisher.publish(
        EventEnvelope.create("task.created", task_id="task-0001-test", status="queued", message="first")
    )
    for i in range(1200):
        publisher.journal.emit("worker.heartbeat", task_id="task-0000-worker", payload={"i": i})
    last = publisher.publish(
        EventEnvelope.create("task.completed", task_id="task-0001-test", status="completed", message="last")
    )
    print("published journal ids:", first["journal_id"], last["journal_id"])
    replayed = publisher.replay(limit=1000)
    print("replay returned:", len(replayed), "max journal id:", max((e.get("id") or 0) for e in replayed) if replayed else None)
    print("events_for_task:", [e["envelope"]["event_type"] for e in publisher.events_for_task("task-0001-test")])
    print("verify_chain:", publisher.verify_chain("task-0001-test"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
