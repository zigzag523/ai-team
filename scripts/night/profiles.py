"""Profile registry for NIGHT-GPT4-QA-001.

Each profile pins one exact commit (the live PR head) and lists the test
suites that belong to it.  Contract suites are injected from the runner
checkout into the audited work tree, so they always exercise the production
code at the pinned SHA rather than the runner's own copy.

The stack profile is a merge of all five PR heads.  ``scripts/night/run_matrix.py
--stack`` builds that merge in a temporary work tree and passes its commit here;
STACK_REF is the last built merge and is only used when the matrix cannot build
a fresh one.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from offline_acceptance import Profile  # noqa: E402  (local module)

PR69 = "6546ff5aaf2680968b70c2756e62e88644e63e05"
PR70 = "14f8391a47a9278a1ebfd20d54084badbd8d5d61"
PR71 = "ceed9bd644c87066a8c844f43ea492d64967b5ff"
PR72 = "214f4ac13475d30483c1886dbb8c6a66517c255b"
PR73 = "2ae2f4cb017010a6bc933ee77c4cfd3c2ddd2307"

# No hard-coded local-only merge commit: run_matrix resolves the stack from an
# existing merge (or the current integrated commit) and otherwise builds it.
STACK_REF = ""

CONTRACTS = Path("tests") / "night" / "contracts"


def _c(name: str) -> str:
    return str(CONTRACTS / name)


PROFILES: dict[str, Profile] = {
    "pr69": Profile(
        id="pr69",
        title="PR #69 — audit fixes, durable results, gate hardening",
        ref=PR69,
        suites=(
            "tests/test_admission.py",
            "tests/test_ai_team_orchestrator.py",
            "tests/test_autonomy3_dispatcher.py",
            "tests/test_config_health.py",
            "tests/test_project_intelligence.py",
            "tests/test_project_memory.py",
            "tests/test_quality_engine.py",
            "tests/test_research_brief.py",
            "tests/test_runtime_monitor.py",
            "tests/test_skills_v2.py",
            "tests/test_sync_recovery.py",
            "tests/test_termux_health.py",
            "tests/test_tool_checkpoint.py",
            "tests/test_tool_runtime.py",
            "tests/test_worktree_result.py",
        ),
        contracts=(_c("test_pr69_tools.py"),),
        notes="Tool Runtime, checkpoint, worktree result, admission, Skills v2, Project Memory, Termux health.",
    ),
    "pr70": Profile(
        id="pr70",
        title="PR #70 — Project Intelligence v2 and critical warning budget",
        ref=PR70,
        suites=("tests/test_project_intelligence_v2.py",),
        contracts=(_c("test_pr70_intelligence.py"),),
        notes="Deterministic v2 ranking, protected critical warnings, warning budget.",
    ),
    "pr71": Profile(
        id="pr71",
        title="PR #71 — live task progress dashboard",
        ref=PR71,
        suites=("tests/test_progress_dashboard.py",),
        contracts=(_c("test_pr71_progress.py"),),
        notes="Progress Dashboard, event ordering, unknown metrics, task_id.",
    ),
    "pr72": Profile(
        id="pr72",
        title="PR #72 — autonomous task DAG delegation layer",
        ref=PR72,
        suites=("tests/test_coordination_layer.py",),
        contracts=(_c("test_pr72_dag.py"),),
        notes="DAG, claims, leases, optional failure, supervisor recovery.",
    ),
    "pr73": Profile(
        id="pr73",
        title="PR #73 — smart provider catalog, quota ledger and FREE-first routing",
        ref=PR73,
        suites=(
            "tests/test_discovery_registry.py",
            "tests/test_model_catalog.py",
            "tests/test_model_cli.py",
            "tests/test_quota_ledger.py",
            "tests/test_router_adapter.py",
            "tests/test_smart_model_manager.py",
        ),
        contracts=(_c("test_pr73_models.py"),),
        notes="Catalog, cost evidence, quota ledger, manager, adapter, uncertainty.",
    ),
    "stack": Profile(
        id="stack",
        title="Stack — all five PR heads merged (cross-PR integration)",
        ref=STACK_REF,
        suites=(
            "tests/test_admission.py",
            "tests/test_ai_team_orchestrator.py",
            "tests/test_autonomy3_dispatcher.py",
            "tests/test_config_health.py",
            "tests/test_project_intelligence.py",
            "tests/test_project_intelligence_v2.py",
            "tests/test_project_memory.py",
            "tests/test_quality_engine.py",
            "tests/test_research_brief.py",
            "tests/test_runtime_monitor.py",
            "tests/test_skills_v2.py",
            "tests/test_sync_recovery.py",
            "tests/test_termux_health.py",
            "tests/test_tool_checkpoint.py",
            "tests/test_tool_runtime.py",
            "tests/test_worktree_result.py",
            "tests/test_progress_dashboard.py",
            "tests/test_coordination_layer.py",
            "tests/test_discovery_registry.py",
            "tests/test_model_catalog.py",
            "tests/test_model_cli.py",
            "tests/test_quota_ledger.py",
            "tests/test_router_adapter.py",
            "tests/test_smart_model_manager.py",
        ),
        contracts=(
            _c("test_pr69_tools.py"),
            _c("test_pr70_intelligence.py"),
            _c("test_pr71_progress.py"),
            _c("test_pr72_dag.py"),
            _c("test_pr73_models.py"),
            _c("test_cross_pr_contracts.py"),
        ),
        notes="Clean merge of all five PR heads; runs every PR suite plus cross-PR contracts.",
    ),
}


def get_profile(profile_id: str) -> Profile:
    try:
        return PROFILES[profile_id]
    except KeyError as exc:
        raise KeyError(profile_id) from exc


def all_profile_ids() -> Iterable[str]:
    return [pid for pid in PROFILES if pid != "stack"]