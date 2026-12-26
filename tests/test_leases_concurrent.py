from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_WORKER = """
import sys
import time

sys.path.insert(0, {repo!r})
from pathlib import Path

from ai_team import leases

root = Path(sys.argv[1])
out = Path(sys.argv[2])
mode = sys.argv[3]
hold = 3.0

if mode == "slowwrite":
    # Hold the read-check-write window open after the (empty) read, so a
    # second executor is guaranteed to observe "no lease" before the first
    # one writes it.
    original = leases.write_json_file

    def slow_write(path, data):
        time.sleep(1.0)
        original(path, data)

    leases.write_json_file = slow_write

try:
    lease = leases.acquire_lease(root, "0123456789", stage="dispatch")
    out.write_text("OK " + str(lease["pid"]) + "\\n")
    time.sleep(hold)
except BaseException as exc:  # noqa: BLE001 - report any failure verbatim
    out.write_text("ERR " + type(exc).__name__ + "\\n")
"""


@pytest.mark.skipif(os.name != "posix", reason="lease exclusivity uses flock (POSIX)")
def test_concurrent_acquire_lease_has_exactly_one_owner(tmp_path: Path) -> None:
    """Two simultaneous executors must not both acquire the same task lease.

    Regression test for the read-check-write race in leases.acquire_lease:
    without an exclusive mutation lock both processes observe "no lease" and
    write their own lease, so several executors can run the same task
    concurrently.  The slow write widens the window deterministically.
    """
    root = tmp_path / "root"
    root.mkdir()
    outputs = [tmp_path / f"holder-{index}" for index in range(2)]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    code = _WORKER.format(repo=str(REPO_ROOT))

    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(root), str(outputs[index]), "slowwrite"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for index in range(2)
    ]
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and sum(
            1 for output in outputs if output.exists()
        ) < 2:
            time.sleep(0.02)
        time.sleep(1.0)
        results = [
            output.read_text().strip() if output.exists() else "<no result>"
            for output in outputs
        ]
        winners = [line for line in results if line.startswith("OK")]
        assert len(winners) == 1, (
            "expected exactly one lease owner, got "
            f"{len(winners)}: {results}"
        )
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=10)