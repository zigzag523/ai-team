# NIGHT QA Matrix — offline regression harness for PR #69–#73

Task: **NIGHT-GPT4-QA-001** (Issue #78, `[NIGHT/GPT-4] Offline QA Harness`)
Model: `upstage/solar-mini-4-5:free` (no paid fallback)
Date: 2026-12-23 (UTC)
Repo: `zigzag523/ai-team` (local clone `/workspace/opt/data/AI_TEAM/gpt4/night-qa`, branch `gpt4/night-qa-001`)
Harness commit: `078feb3` (plus follow-up commits on the branch)

> **No CI claim.** GitHub Actions is unavailable (billing/spending limit). Nothing
> here is GitHub CI, a live provider call, a Telegram/production call, a merge,
> a deploy, or a main update. All results are local, offline, read-only against
> pinned refs.

---

## 1. What was built

| Artifact | Path | Purpose |
|---|---|---|
| Offline acceptance runner | `scripts/night/offline_acceptance.py` | Read-only runner: verifies a ref/SHA, source cleanliness, creates an isolated detached worktree, runs `compileall`, a health check, the offline canary, pytest suites and per-PR contract tests, writes JSON/MD reports with stdout/stderr, exit codes, durations and versions, then removes only its own worktree/reports and re-verifies the source HEAD/branch/index/worktree list. |
| Offline guard | `scripts/night/network_guard.py`, `scripts/night/offline_canary.py` | Process-wide socket guard via `PYTHONPATH=sitecustomize`; the canary proves external egress is blocked and loopback still works. A guard failure is `FAIL_LOCAL`, not `NOT_VERIFIED`. |
| Profile pins | `scripts/night/profiles.py` | Pins the five PR SHAs, the merge commit, suites, compile targets, health, contracts and optional stages. |
| Matrix aggregator | `scripts/night/run_matrix.py` | Runs profiles, builds the stack merge, aggregates per-PR statuses; refuses an overall PASS unless every required profile is `PASS_LOCAL`. Missing ref → `BLOCKED_MISSING_REF`; never a fake PASS. |
| Per-PR contract tests | `tests/night/contracts/test_pr69_tools.py`, `test_pr70_intelligence.py`, `test_pr71_progress.py`, `test_pr72_dag.py`, `test_pr73_models.py` | Cross-PR contract tests injected into each audited worktree so they test production code at the pinned SHA. |
| Cross-PR integration contracts | `tests/night/contracts/test_cross_pr_contracts.py` | Event schema, TaskStore handoff, progress ordering/missing task id, model cost evidence, fail-closed routing — run against the merge of all five PRs. |
| Runner contract tests | `tests/night/test_offline_acceptance.py` | Black-box tests of the runner itself: missing ref, dirty source, failure, timeout, crash, cleanup, HEAD/worktree preservation, report accuracy, path safety, `--keep-worktree`, offline canary. |

### Statuses

`PASS_LOCAL`, `FAIL_LOCAL`, `BLOCKED_MISSING_REF`, `NOT_RUN`, `NOT_VERIFIED_EXTERNAL`.

- `PASS_LOCAL` requires every required stage (including the offline canary and all
  required contracts) to pass in an offline isolated run.
- A missing/unavailable ref is `BLOCKED_MISSING_REF` (never a fake PASS).
- A required profile that did not run keeps the aggregate non-PASS.
- `NOT_VERIFIED_EXTERNAL` is used only for things this harness cannot verify
  (CI, live providers, production, merge/deploy) — never as a substitute for a
  local result.

### Explicit prohibitions observed

No new API keys/tokens/OAuth/credits/external data; no live provider or
Telegram/production calls; no merge/deploy/main update/force-push; no changes to
production Router, Dashboard, Coordinator, Model Manager, Termux scripts, or
other people's test files. The only changed paths are `scripts/night/**`,
`tests/night/**`, `.gitignore` (report folder) and this document.

---

## 2. Environment and commands

- Python: `/workspace/opt/data/AI_TEAM/optimize/venv-3.13/bin/python` (3.13.18),
  pytest 9.2.0. `pytest-timeout` is **not** installed, so timeouts are enforced
  by the runner's own `subprocess` timeout (process group kill), not a pytest
  plugin. Full-suite runs are serial; parallel runs can produce empty output.
- Offline: the runner sets dead proxy env vars and installs the socket guard;
  the canary must report `external_blocked: true` and `loopback_ok: true`.
- Common commands:

```bash
cd /workspace/opt/data/AI_TEAM/gpt4/night-qa
PY=/workspace/opt/data/AI_TEAM/optimize/venv-3.13/bin/python

# One PR (isolated worktree, reports under /tmp or reports/)
$PY scripts/night/offline_acceptance.py --profile pr69 --out /tmp/pr69-final --timeout 300

# Full matrix (all five PRs + the merge of all five)
$PY scripts/night/run_matrix.py --repo . --out reports/matrix-20261223e \
    --timeout 900 --profiles pr69,pr70,pr71,pr72,pr73,stack

# Runner self-tests and cross-PR contracts
$PY -m pytest tests/night/test_offline_acceptance.py -q
$PY -m pytest tests/night/contracts/test_cross_pr_contracts.py -q
```

Reports (JSON+MD, logs, per-stage exit codes/durations) are written under the
chosen `--out` and are not committed (`reports/` in `.gitignore`).

---

## 3. Pinned refs

| PR | SHA (full) | Focus |
|---|---|---|
| #69 | `6546ff5aaf2680968b70c2756e62e88644e63e05` | Tool runtime, checkpoint, worktree result, admission, Skills v2, Project Memory, Termux health |
| #70 | `14f8391a47a9278a1ebfd20d54084badbd8d5d61` | Project Intelligence v2, critical warning budget |
| #71 | `ceed9bd644c87066a8c844f43ea492d64967b5ff` | Progress Dashboard, event ordering, unknown metrics, task_id |
| #72 | `214f4ac13475d30483c1886dbb8c6a66517c255b` | DAG, claims, leases, optional failure, supervisor recovery |
| #73 | `ab6bb28f18c80a6c8767c9c471054dd74c1dc171` | Catalog, cost evidence, quota ledger, manager, adapter, uncertainty |
| Stack merge | `9e61e4097c67d0400b4d8bef29fcb3f26815989c` | Merge of the five PR heads (integration point) |

All SHAs resolve in the local clone. The stack is rebuilt by `run_matrix.py`
(`build_stack`) and cleaned up afterwards.

---

## 4. Matrix results (local, offline)

Final evidence runs:
- PR #69 clean: `/tmp/pr69-final/...json` (the `matrix-20261223e` pr69 row was
  interrupted by a SIGINT/KeyboardInterrupt after 67 passed and is not used).
- PR #70–#73: `reports/matrix-20261223e/`.
- Stack merge: `reports/matrix-stack-final2/` (corrected cross-PR contract path).

| Profile | Status | Duration | Failing evidence |
|---|---|---|---|
| pr69 (`6546ff5a…`) | **FAIL_LOCAL** | ~42 s (clean run) | `tests/test_ai_team_orchestrator.py`: **2 failed, 82 passed** — `SUBFAILED(stage='plan')` and `SUBFAILED(stage='review')` for `test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` (mock expects `call(62.0)`, sees repeated `call(0.05)`). Contract suite: **23 passed**. |
| pr70 (`14f8391a…`) | **FAIL_LOCAL** | ~4 s | Contract `test_pr70_intelligence.py`: **1 failed, 11 passed** — `test_nan_priority_crashes_ranking_repro_qa70_01` (`ValueError: cannot convert float NaN to integer`). |
| pr71 (`ceed9bd64…`) | **FAIL_LOCAL** | ~4.3 s | Contract `test_pr71_progress.py`: **1 failed, 9 passed** — `test_string_event_id_does_not_crash_repro_qa71_01` (`ValueError: invalid literal for int() with base 10: 'not-an-int'`). |
| pr72 (`214f4ac1…`) | **FAIL_LOCAL** | ~7.3 s | Contract `test_pr72_dag.py`: **1 failed, 13 passed** — `test_reconcile_duplicate_observations_repro_qa72_01` (2 plans for identical observations). |
| pr73 (`ab6bb28f…`) | **FAIL_LOCAL** | ~13 s | Contract `test_pr73_models.py`: **2 failed, 9 passed** — QA-73-01 request idempotency and QA-73-02 uncertain_results. |
| stack (`9e61e409…`) | **FAIL_LOCAL** | ~85 s | `tests/test_project_intelligence.py`: **1 failed, 6 passed** — `test_symbol_ranking_and_limit_warnings_are_preserved` expects the legacy `Кандидаты по тексту задачи` section, which PR #70 replaced with the v2 header (known issue #87, P1-01). Contract repros for QA-70-01/71-01/72-01/73-01/02 fail as above. Passed: pr69 contract (23), cross-PR contracts (4). The orchestrator suite passed on the merge (82 passed) — the watch test is order/state-dependent (see #90). |

**Aggregate: FAIL_LOCAL.** This is the truthful result: required profiles did
not all pass. It is caused by (a) the pre-existing watch/empty-routes test on
the PR #69 head and (b) the injected failing repros for the five defects, plus
(c) the legacy `format_profile` assertion on the merge. The harness itself is
working: the runner self-tests and cross-PR contracts pass, and the matrix does
not print an overall PASS.

### Why the aggregate is not PASS

`run_matrix.py` only emits an overall PASS when every required profile is
`PASS_LOCAL`. Here the orchestrator test, the five defect repros, and the
legacy `format_profile` assertion fail, so the aggregate is `FAIL_LOCAL`. A
missing ref or a not-run required profile would instead produce
`BLOCKED_MISSING_REF`/`NOT_RUN`, never a fake PASS.

---

## 5. Defects found (failing repros, no production changes)

All repros are committed as failing contract tests (`..._repro_...`) so the gap
stays visible. They are not skipped and no fixture is substituted to force PASS.

| ID | Defect | Expected | Actual | Evidence test | SHA |
|---|---|---|---|---|---|
| QA-70-01 | `rank_critical_warnings` crashes on NaN priority (`ValueError: cannot convert float NaN to integer`) | rank last / treat as unknown | crash | `test_pr70_intelligence.py::test_nan_priority_crashes_ranking_repro_qa70_01` | #70 |
| QA-71-01 | `collect_task_progress` crashes on a non-integer journal event id (`ValueError: invalid literal for int()…`) | defensive sort + render | crash | `test_pr71_progress.py::test_string_event_id_does_not_crash_repro_qa71_01` | #71 |
| QA-72-01 | `TaskSupervisor.reconcile` returns duplicate `RecoveryPlan`s for identical observations (double recovery execution risk) | one plan per task | 2 plans | `test_pr72_dag.py::test_reconcile_duplicate_observations_repro_qa72_01` | #72 |
| QA-73-01 | `QuotaLedger.reserve(request_id=...)` does not deduplicate; retries create new reservations / hit `ConcurrencyExceeded` | same reservation for the same request id | new reservation or error | `test_pr73_models.py::test_duplicate_request_id_is_idempotent_repro_qa73_01` | #73 |
| QA-73-02 | `ModelCatalog.record_execution(uncertain=True)` leaves `uncertain_results` at 0 (uncertainty lost) | counter increments and stays visible | 0 | `test_pr73_models.py::test_uncertain_execution_is_persisted_repro_qa73_02` | #73 |
| QA-90-01 (observation) | `test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` fails in the full file on PR #69 (SUBFAILED plan/review; expected `call(62.0)`, sees repeated `call(0.05)`), passes in isolation and on `origin/main`; passes on the merge — order/state-dependent, not a clear regression | deterministic pass/fail with a clear cause | order-dependent | clean PR #69 run + `reports/matrix-20261223e` | #69 |
| QA-87-01 (observation) | Legacy `tests/test_project_intelligence.py::test_symbol_ranking_and_limit_warnings_are_preserved` fails on the merge because PR #70 replaced `format_profile`'s legacy section with the v2 header (known issue #87, P1-01) | legacy contract preserved or intentionally updated with the test | assertion error | stack merge report | #70/merge |

Handoffs (comments with exact repro commands, no production edits):
- #87 (GPT-3, PR #70): QA-70-01 added.
- #88 (GPT-4, PR #71): QA-71-01 added.
- #89 (GPT-5, PR #72): QA-72-01 added.
- #79 (GPT-5, PR #73): QA-73-01 and QA-73-02 added.
- #90 (GPT-1): the flaky watch/empty-routes observation and PR #69/#70 context added.

---

## 6. Cross-PR and harness self-tests

- **Cross-PR integration contracts** (`test_cross_pr_contracts.py`, run against
  the merge `9e61e409…`): **4 passed** — event schema + missing task_id rejection,
  TaskStore handoff fail-closed, progress ordering/missing task id, model cost
  evidence/unknown pricing.
- **Runner contract tests** (`test_offline_acceptance.py`): **11 passed** —
  missing ref, dirty source, failure/timeout/crash, cleanup and source
  immutability, report accuracy, `--keep-worktree`, offline canary, non-git
  repo, traversal ref.
- **Per-PR contracts**: pr69 23 passed; pr70 11 passed + 1 repro; pr71 9 + 1;
  pr72 13 + 1; pr73 9 + 2. The repros are the failing rows in §4.
- The runner also proves source immutability: after each run the source HEAD,
  branch, index/working tree and worktree list are unchanged (except the
  runner's own kept worktree with `--keep-worktree`, which is explicitly
  reported and outside the source), and only its own worktree/reports are
  removed.

### Report accuracy notes fixed during this task

- Contract injection now resolves from the repo root
  (`night_dir.parents[1]/tests/night/contracts`), not `scripts/night`.
- The stack profile points at `tests/night/contracts/test_cross_pr_contracts.py`.
- Interrupted/abnormal pytest exits now report the exit code / KeyboardInterrupt
  instead of a misleading “0 failed” detail; log paths in reports are portable
  (relative to the report directory).

---

## 7. Not verified / blocked

- **GitHub Actions / CI**: not run, not restarted, not waited for (billing limit).
  Nothing here is labeled CI.
- **Live providers, Telegram, production traffic**: forbidden and not called.
- **Merge/deploy/release/main update**: forbidden and not performed.
- **External data / new credentials**: none used.
- **External/CI-only signals** (runner OS, CI Python matrix, GPU/Termux hardware)
  are `NOT_VERIFIED_EXTERNAL`; the local matrix is the evidence available here.

---

## 8. Reproducing a single defect

Example (QA-71-01, PR #71), fully offline:

```bash
cd /workspace/opt/data/AI_TEAM/gpt4/night-qa
/workspace/opt/data/AI_TEAM/optimize/venv-3.13/bin/python \
  scripts/night/offline_acceptance.py \
  --profile pr71 --out /tmp/qa71 --timeout 120
# report: /tmp/qa71/<run>.json — contract stage FAIL_LOCAL, 1 failed / 9 passed
```

Or directly against the pinned worktree:

```bash
git -C /workspace/opt/data/AI_TEAM/gpt4/night-qa worktree add /tmp/pr71 \
  ceed9bd644c87066a8c844f43ea492d64967b5ff
cd /tmp/pr71 && python -m pytest tests/night/contracts/test_pr71_progress.py -q
```

The runner always leaves the source HEAD/branch/index/worktree list unchanged
and removes only its own worktree/reports (or keeps its own with
`--keep-worktree`, clearly marked).