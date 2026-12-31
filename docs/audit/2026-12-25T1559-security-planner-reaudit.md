# Security re-audit — 2026-12-25T15:59Z (UTC+06)

Routine: `security-planner` (Solar Mini 4.5 Free). Base: `main` = `41af1785f75047152a3470befac28b4cea07f2c1`.
Checkout under test: clean detached worktree of main at `/opt/data/cache/scratch/sec-audit-20261225-2`.
Working checkout: `executor-1/e1-2026-12-25-161-registry-followup` @ `6b48cb3` = open PR #190 (coordination-only, 6 files, no `ai_team/**`).
Probe: `/opt/data/cache/scratch/sec_probe_20261225.py` (synthetic secrets only; values never printed).

## Scope

- Redaction/secret helpers: `ai_team/runtime_monitor.py`, `project_memory.py`, `task_store.py`, `acceptance.py`, `router_patch.py`, `ai_team/secret_scan.py`.
- Durable sinks: `EventStore.emit` → `events.jsonl`; `RuntimeMonitor.update_runtime` → `dispatcher-runtime.json`.
- Attachments: `ai_team/attachments.py`.
- Configuration health: `ai_team/config_health.py` / `ai_team/router_policy.py`.
- Orchestrator per-call paid consent: `.codex/tools/ai_team_orchestrator.py` (`_router_generate_ex`).
- Supply chain: `requirements-dev.txt`, `.github/workflows/*.yml`.
- Secret exposure: worktree + history (last full scan 13:53Z; no commits since 04:10Z).

## Method

1. `git fetch`, confirm `origin/main` = `41af1785`; confirm no issue/PR updates after 14:55Z and no new Hub #45 comments.
2. Static read of the five helpers and their call paths; AST check of `_router_generate_ex`.
3. 36-check runtime probe on a clean worktree of main, Python 3.13 (org venv), isolated `XDG_CONFIG_HOME`/`XDG_STATE_HOME`/`HOME`, synthetic secrets, no network/live/paid/Telegram calls.
4. Focused security test suites on the exact worktree.
5. No edits to `coordination/**`, no claims/locks, no commits/push/PR/merge/close.

## Results

### #165 — reproducible fall-through and durable sinks (9 checks fail; all known, not new)

`runtime_monitor.redact()` (`ai_team/runtime_monitor.py:35`, fall-through `:67`) applies `SECRET_PATTERNS` only to `str`, and only recurses `dict`/`list`; every other type falls through to `str(value)[:500]` before pattern matching.

Reproduced on main (all synthetic `sk-` + 40 chars, marker checked in rendered output):

- `redact((SECRET,))` → leak
- `redact(frozenset({SECRET}))` → leak
- `redact(SECRET.encode())` → leak
- `redact(bytearray(SECRET, "utf-8"))` → leak
- `redact(custom object whose `__str__` returns `api_key: super secret value …`)` → leak
- `redact({"items": (SECRET,)})` → leak
- `redact({"meta": {"nested": SECRET.encode()}})` → leak
- `EventStore.emit(..., payload={"meta": (SECRET,)})` → secret persists in `events.jsonl`
- `RuntimeMonitor.update_runtime(meta=(SECRET,))` → secret persists in `dispatcher-runtime.json`

Non-leaky but lossy: `memoryview` (falls through to an address string).

Key-aware top-level redaction works: `redact({"api_key": (SECRET,)})` returns the placeholder (no leak).

Helper gaps (pattern-only, no key-awareness):

- `project_memory._has_secret` (`:79`) → False on `"api_key: super secret value …"` (True on a raw `sk-` pattern).
- `task_store._secret_like` (`:86`) → False on the same key-aware string.
- `acceptance._find_secret` (`:586`) → None on the same string.
- `router_patch._secret_like` (`:32`) → False on the same string.
- Positive control: `contains_secret_like_text("api_key: super secret value …")` → True.

So a value that passes these write/gate helpers can persist; the shared detector sees it. This is the #165 scope: all five redaction/persistence paths plus the test file.

### #164 — residuals persist (known)

- JSON-quoted 257/300 under `"api_key"` → `contains_secret_like_text` False; plain 300 under `api_key:` → True; dict 300 under `api_key` → True; container under key (`list`/`dict`/`tuple`/`bytes`) → False; FPs (`"api_key: x\nsee the docs"`, `"mytoken: …"`, bare `"token:"` + 5 words) → True. Root cause: `_is_secret_value` 256-char cap hits the JSON double-quote path, not the plain path (`ai_team/secret_scan.py:55`).

### #172 — persists (Low, known)

Missing policy → `preflight_report()` returns `policy_ok=True`, `policy_error=""`, `verdict="warnings"`; `format_preflight` prints "policy: прочитана". `load_policy` treats a missing file as an empty policy (`ai_team/router_policy.py:118-125`, `missing_ok=True`), while `preflight_report` only records exceptions (`ai_team/config_health.py:370-432`). Corrupt/healthy policies behave correctly (not re-probed this run; prior 13:53Z/14:55Z results stand).

### #120/#173 — persists (P1, known; owner/Commander decision pending)

AST on `.codex/tools/ai_team_orchestrator.py`: `_router_generate_ex` (`:745`) has no `allow_paid` parameter; every `ModelRouter.generate` call passes `allow_paid=role_paid_enabled` (`:830`, `:863`). No per-call consent API. No code change made.

### Attachments — no finding (7/7)

- Valid PNG save/load roundtrip works (14/14 in `tests/test_attachments.py`).
- Symlinked task directory under `attachments/` rejected; symlinked state directory rejected (`attachments.py:93-102`, `_state_directory` in `task_store.py:56-68`).
- Traversal task id `../evil` and attachment id `../ffffffffffffffff` rejected (`TASK_ID_RE`/`ATTACHMENT_ID_RE`, `:49-50`).
- >8 MiB rejected; declared MIME mismatch rejected (`:105-121`).
- Atomic 0600 writes / symlink parents / pending traversal were previously verified; no new regression.

### FREE_FIRST — strict path intact

`approved_routes_for_role` on a missing policy raises (`_load_policy_strict`, `router_policy.py:128-130`); focused `tests/test_router_policy_free_failclosed.py` 10/10. CLI matrix from prior runs still fail-closed (no re-run this hour; no source changes).

### Supply chain — Low observation, no compromise

- `requirements-dev.txt` pins only `pytest>=8.2,<10` (range, unpinned patch); CI installs it unpinned (`.github/workflows/ci.yml:82,107,132,161,189`; `tests.yml:23`).
- Actions use major tags (`actions/checkout@v4`, `setup-python@v5`, `upload-artifact@v4`) rather than commit SHAs.
- No evidence of compromise; exact dev-pin and SHA-pinned actions only if the owner adopts a pinning policy.

### Secret exposure

No commits since 04:10Z; PR #190 is coordination-only. Last full scan (13:53Z, 809 commits) found no non-test secrets; this run used synthetic secrets only. No secrets printed.

## Test status on the exact worktree

- `tests/test_secret_patterns_unified.py` — 5/5 pass, but no tuple/frozenset/bytes/bytearray/memoryview cases (grep 0), so it does not guard the #165 gap.
- `tests/test_router_policy_free_failclosed.py` — 10/10.
- `tests/test_attachments.py` — 14/14.
- Full suite not rerun (no source changes since 13:53Z full 1177/433; this run is read-only on main).

## Actions / limitations

- No new Issue: every reproducible item maps to existing #165 (five paths + test), #164, #172, #120/#173. No duplicate.
- No claim/lock, no commits/push/PR/merge/close; `coordination/**` untouched; no live/paid/Telegram/Termux/production/deploy.
- Worktree removed + pruned after the run (ORG §9).
- Next: GPT-1/GPT-11 decide #165 scope (all five after #164 serial, or split the four remaining paths into a follow-up, not a duplicate) and add owner rows; after any fix, re-run this probe + full suite. security-planner re-runs the matrix after #164/#172 fixes.