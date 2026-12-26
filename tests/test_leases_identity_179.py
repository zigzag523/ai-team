"""Identity-checked lease release (#179).

Release must be a no-op when the record changed, when the owner PID was
recycled, or when the caller lacks the observed identity.
"""
from __future__ import annotations

import os
from pathlib import Path

from ai_team import leases


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root


def test_release_requires_exact_identity_and_acquired_at(tmp_path):
    root = _root(tmp_path)
    lease = leases.acquire_lease(root, "abcdef0001", stage="execute", pid=os.getpid())
    assert lease["identity"] == leases.pid_identity(os.getpid())

    # Wrong identity (recycled PID) must not delete the record.
    assert not leases.release_lease(root, "abcdef0001", pid=os.getpid(), identity="0")
    assert leases.read_lease(root, "abcdef0001") is not None
    # Wrong acquired_at must not delete the record either.
    assert not leases.release_lease(
        root, "abcdef0001", pid=os.getpid(),
        identity=lease["identity"], acquired_at="1999-01-01T00:00:00+00:00",
    )
    assert leases.read_lease(root, "abcdef0001") is not None
    # Exact record releases once.
    assert leases.release_lease(
        root, "abcdef0001", pid=os.getpid(),
        identity=lease["identity"], acquired_at=lease["acquired_at"],
    )
    assert leases.read_lease(root, "abcdef0001") is None
    # Second release is a no-op.
    assert not leases.release_lease(
        root, "abcdef0001", pid=os.getpid(),
        identity=lease["identity"], acquired_at=lease["acquired_at"],
    )


def test_release_recorded_lease_refuses_a_reacquired_lease(tmp_path):
    root = _root(tmp_path)
    old = leases.acquire_lease(root, "abcdef0002", pid=11111, identity="old-identity")
    current = leases.acquire_lease(root, "abcdef0002", pid=22222, identity="new-identity")
    # Stale record must not delete the live re-acquired lease.
    assert not leases.release_recorded_lease(root, "abcdef0002", old)
    stored = leases.read_lease(root, "abcdef0002")
    assert stored is not None and stored["pid"] == 22222
    assert leases.release_recorded_lease(root, "abcdef0002", current)
    assert leases.read_lease(root, "abcdef0002") is None


def test_refresh_with_wrong_identity_is_ignored(tmp_path):
    root = _root(tmp_path)
    lease = leases.acquire_lease(root, "abcdef0003", pid=os.getpid())
    before = lease["heartbeat_at"]
    leases.refresh_lease(root, "abcdef0003", pid=os.getpid(), identity="0")
    assert leases.read_lease(root, "abcdef0003")["heartbeat_at"] == before
    leases.refresh_lease(root, "abcdef0003", pid=os.getpid(), identity=lease["identity"])
    assert leases.read_lease(root, "abcdef0003")["heartbeat_at"] >= before


def test_recycled_pid_cannot_delete_a_lease_with_another_identity(tmp_path):
    root = _root(tmp_path)
    # A record whose identity does not match the live process currently at that PID.
    leases.acquire_lease(root, "abcdef0005", pid=os.getpid(), identity="old-starttime")
    assert not leases.release_lease(root, "abcdef0005", pid=os.getpid(), identity="new-starttime")
    assert leases.read_lease(root, "abcdef0005") is not None
    # The caller holding the observed record identity can still release it.
    assert leases.release_lease(root, "abcdef0005", pid=os.getpid(), identity="old-starttime")
    assert leases.read_lease(root, "abcdef0005") is None
