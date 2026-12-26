from __future__ import annotations

import threading
from pathlib import Path

from ai_team import leases


def test_reclaim_does_not_delete_a_fresh_lease(tmp_path, monkeypatch):
    """reclaim_stale_leases must not unlink a lease acquired after its scan."""
    root = tmp_path / "root"
    root.mkdir()
    task_id = "0123456789"

    stale = {
        "schema_version": leases.LEASE_SCHEMA_VERSION,
        "task_id": task_id,
        "pid": 999999,
        "identity": None,
        "stage": "execute",
        "acquired_at": "2026-01-01T00:00:00+00:00",
        "heartbeat_at": "2026-01-01T00:00:00+00:00",
    }
    leases.write_json_file(leases.lease_path(root, task_id), stale)

    entered = threading.Event()
    release = threading.Event()
    original_scan = leases.scan_leases

    def gated_scan(root_arg):
        result = original_scan(root_arg)
        entered.set()
        release.wait(5)
        return result

    monkeypatch.setattr(leases, "scan_leases", gated_scan)

    reclaimer = threading.Thread(target=leases.reclaim_stale_leases, args=(root,))
    reclaimer.start()
    assert entered.wait(5), "reclaimer did not reach the scan"

    # A new executor acquires the task while the reclaimer is still between
    # its scan and its unlink.
    leases.acquire_lease(root, task_id, stage="test")
    assert leases.lease_active(root, task_id)

    release.set()
    reclaimer.join(5)
    assert not reclaimer.is_alive()
    assert leases.lease_active(root, task_id), (
        "reclaim_stale_leases deleted a lease that was acquired after its scan"
    )