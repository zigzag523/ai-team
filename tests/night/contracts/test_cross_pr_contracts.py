"""Cross-PR integration contracts (Issue #78, item 5).

The five PRs are audited at their own SHAs; this file checks the *interfaces*
when they are combined.  It builds a throw-away work tree at the merge commit
of all five PR heads (9e61e40) inside the repository and exercises the shared
contracts: event schema, TaskStore handoff, progress event attribution, model
cost/telemetry, and fail-closed routing.

If an interface is incompatible the test fails with the concrete mismatch; it
does not substitute fixtures or skip to manufacture a PASS.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# Optional historical merge; resolved dynamically below when the clone does not
# contain that local-only SHA.
STACK_MERGE = "9e61e4097c67d0400b4d8bef29fcb3f26815989c"
STACK_MARKERS = (
    "ai_team/skills_v2.py",
    "ai_team/project_intelligence.py",
    "ai_team/progress_dashboard.py",
    "ai_team/team_coordinator.py",
    "ai_team/model_catalog.py",
)
PYTHON = sys.executable


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _resolve_stack_ref(repo: Path) -> str | None:
    candidates = [STACK_MERGE, "HEAD"]
    for ref in candidates:
        if _git(repo, "cat-file", "-t", ref).returncode != 0:
            continue
        if ref != STACK_MERGE:
            if not all(
                _git(repo, "cat-file", "-e", f"{ref}:{marker}").returncode == 0
                for marker in STACK_MARKERS
            ):
                continue
        return ref
    return None


@pytest.fixture(scope="module")
def stack_worktree(tmp_path_factory) -> Path:
    stack_ref = _resolve_stack_ref(REPO)
    if stack_ref is None:
        pytest.fail(
            "no integrated stack commit available (neither the pinned merge nor "
            "a HEAD containing all five PR modules)"
        )
    root = tmp_path_factory.mktemp("cross-pr")
    worktree = root / "stack"
    added = _git(REPO, "worktree", "add", "--detach", str(worktree), stack_ref)
    if added.returncode != 0:
        pytest.fail(f"could not create stack work tree: {added.stderr}")
    try:
        yield worktree
    finally:
        _git(REPO, "worktree", "remove", "--force", str(worktree))


def _run(worktree: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([PYTHON, *args], cwd=worktree, capture_output=True, text=True, timeout=120)


# ---------------------------------------------------------------------------
# Event schema and consumption
# ---------------------------------------------------------------------------


def test_event_schema_and_cross_pr_consumption(stack_worktree: Path):
    code = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, ".")
from ai_team.coordination_contracts import ContractError, EventEnvelope
from ai_team.coordination_events import EventPublisher
from ai_team.runtime_monitor import EventStore
from ai_team.task_store import TaskStore
from ai_team.progress_dashboard import collect_task_progress, render_task_card

root = Path.cwd()
store = TaskStore(root)
task = store.create("cross-pr", "cross-pr handoff", [], auto_pipeline=False)
task["status"] = "executing"; task["active_stage"] = "execute"; store.save(task)
tid = task["id"]
events = EventStore(root)
publisher = EventPublisher(root)
publisher.publish_safe("task.created", task_id=tid, status="executing", message="")
publisher.publish_safe("agent.progress", task_id=tid, status="running", message="")
# A missing task_id must be rejected by the schema, not silently attributed.
try:
    EventEnvelope.create("task.completed", task_id="", status="executing")
except ContractError:
    pass
else:
    raise AssertionError("event with empty task_id was accepted")
task = store.load(tid)
progress = collect_task_progress(task, events.tail(200), now=1766501200)
card = render_task_card(progress, section="card", now=1766501200)
print("CARD_OK" if (tid in card or "cross-pr" in card) else "CARD_MISSING")
print("FOREIGN_LEAK" if "foreign" in card.lower() else "NO_FOREIGN_LEAK")
"""
    result = _run(stack_worktree, "-c", code)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "CARD_OK" in result.stdout, result.stdout
    assert "NO_FOREIGN_LEAK" in result.stdout, result.stdout


# ---------------------------------------------------------------------------
# TaskStore handoff: PR72 coordination uses the same store as PR69 result records
# ---------------------------------------------------------------------------


def test_taskstore_handoff_and_worktree_result_fails_closed(stack_worktree: Path):
    code = r"""
import sys
from pathlib import Path
sys.path.insert(0, ".")
from ai_team.task_store import TaskStore
from ai_team.worktree_result import WorktreeResultError, record_task_result, result_status

root = Path.cwd()
store = TaskStore(root)
task = store.create("handoff", "handoff contract", [], auto_pipeline=False)
task["status"] = "executing"
store.save(task)
tid = task["id"]
# An incomplete item must fail closed instead of producing a patch.
try:
    record_task_result(root, {"id": tid, "status": "executing"}, root, source="test")
except WorktreeResultError:
    pass
else:
    raise AssertionError("incomplete worktree result was accepted")
# The task survives the failed handoff and remains addressable.
loaded = store.load(tid)
assert loaded["id"] == tid and loaded["status"] == "executing"
status = result_status(root, tid)
assert status["task_id"] == tid
print("HANDOFF_OK", status.get("state"))
"""
    result = _run(stack_worktree, "-c", code)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "HANDOFF_OK" in result.stdout, result.stdout


# ---------------------------------------------------------------------------
# Progress events: ordering, missing task id, unknown metrics
# ---------------------------------------------------------------------------


def test_progress_events_ordering_and_missing_task_id(stack_worktree: Path):
    code = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, ".")
from ai_team.runtime_monitor import EventStore
from ai_team.task_store import TaskStore
from ai_team.progress_dashboard import collect_task_progress, render_task_card

root = Path.cwd()
store = TaskStore(root)
task = store.create("progress", "ordering contract", [], auto_pipeline=False)
task["status"] = "executing"; task["active_stage"] = "execute"; store.save(task)
tid = task["id"]
events = EventStore(root)
events.emit("task.started", task_id=tid, payload={})
# Out-of-order timestamps and an untagged event must not corrupt the task.
for offset, etype in ((10, "task.stage_completed"), (2, "task.stage_completed")):
    events.emit(etype, task_id=tid, payload={"stage": "execute"})
    lines = Path(events.path).read_text().splitlines()
    rec = json.loads(lines[-1]); rec["at"] = (datetime_now(offset)); lines[-1] = json.dumps(rec)
    Path(events.path).write_text("\n".join(lines) + "\n")
events.emit("task.completed", task_id=None, payload={"note": "foreign"})
task = store.load(tid)
progress = collect_task_progress(task, events.tail(200), now=1766501200)
card = render_task_card(progress, section="card", now=1766501200)
assert "foreign" not in card.lower()
assert tid in card or "progress" in card.lower()
print("PROGRESS_OK", progress.activity)
"""
    # The snippet above intentionally avoids datetime import; patch it in.
    code = code.replace("datetime_now(offset)", "_iso(offset)")
    code = code.replace("import json, sys", "import json, sys\nfrom datetime import datetime, timedelta, timezone\ndef _iso(offset):\n    return (datetime(2026,12,23,12,0,tzinfo=timezone.utc)+timedelta(seconds=offset)).isoformat()")
    result = _run(stack_worktree, "-c", code)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "PROGRESS_OK" in result.stdout, result.stdout


# ---------------------------------------------------------------------------
# Model cost evidence and fail-closed unknown routing
# ---------------------------------------------------------------------------


def test_model_cost_evidence_and_unknown_model_fail_closed(stack_worktree: Path):
    code = r"""
import sys
from pathlib import Path
sys.path.insert(0, ".")
from ai_team.model_catalog import ModelCatalog, classify_cost
from ai_team.quota_ledger import QuotaLedger, QuotaBucket

root = Path.cwd()
class Source:
    def discover_models(self, provider_id, timeout=15):
        return ["priced-model", "unpriced-model"]

catalog = ModelCatalog(state_home=root / "catalog", source=Source())
catalog.upsert_provider("p", label="P", billing_type="per_token", api_key_env="K",
                      protocol="openai", base_url="http://127.0.0.1:1/v1")
catalog.discover_provider("p")
catalog.configure_model("p", "priced-model", input_price_per_million=1.0,
                      output_price_per_million=2.0, verified=True, pricing_source="test")
catalog.configure_model("p", "unpriced-model", input_price_per_million=None,
                      output_price_per_million=None, verified=False, pricing_source="unknown")
unknown_class, unknown_evidence = classify_cost("per_token", input_price_per_million=None,
                                              output_price_per_million=None,
                                              pricing_source="unknown")
assert unknown_class == "UNKNOWN"
assert unknown_evidence["price_per_million"]["input"] is None
ledger = QuotaLedger(state_home=root / "ledger")
q = [QuotaBucket(period="day", unit="token", limit=1000, remaining=1000, reset_at=None, source="test")]
reservation = ledger.reserve(agent_id="a1", provider_id="p", model_id="priced-model",
                          api_key_env="K", planned_tokens=100, quotas=q)
ledger.finish(reservation.id, success=True, actual_tokens=100, cost_usd=0.001)
# An unpriced model must stay UNKNOWN rather than acquire a fabricated price.
unpriced = catalog.model("p", "unpriced-model")
assert unpriced["cost_class"] == "UNKNOWN", unpriced.get("cost_class")
print("COST_OK", unknown_class, ledger.current_quotas("p", "priced-model", "K")[0].remaining)
"""
    result = _run(stack_worktree, "-c", code)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "COST_OK" in result.stdout, result.stdout