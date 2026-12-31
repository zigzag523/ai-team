# Security Planner — RECOVERY DELTA #13

- Routine/Run: `security-planner-20261226T1931Z` · job `dbe2208cb1af` (every 60m, enabled)
- Date: 2026-12-27T01:31+06 (2026-12-26T19:31Z)
- Base main: `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z); `origin/main == local main`; 0 commits after.
- CLAIM: none. READ-ONLY + this note + Hub #45 comment. No source/test/coordination repo edits, commits, push, PR/Issue/merge/close/label/claim/lock/worktree create/delete/force-push/direct main.
- Secrets: synthetic fixtures only; no real values printed. No live/paid/Telegram/Termux/production/deploy.
- Status: **REVIEW / IDLE** — 0 new main defects beyond documented residuals; new matrix evidence for S-2/S-5 and S-1; dirty WIP classified; 0 claimable / 0 eligible.

## 1) Fresh state (19:15–19:31Z)

- `git fetch`; `origin/main == local main == 26b2925`; 0 commits after #217; tag `v0.1.0` `5b75ee9` 1 commit behind.
- Live: **0 open PR / 0 open Issue / 0 claims / 0 locks** (fresh `gh`). No commit/PR/issue after 15:11:43Z (#217 closed).
- Hub #45 after #12: PLANNER-QA #46 (19:17Z), ROUTER #33 (19:25Z), CHIEF INVENTORY #29 (19:28Z), EXECUTION #30 (19:28:57Z). No new security claim; no Hub comments after 19:28:57Z.
- CI exact head 12/12 success @15:11:42Z (no new runs); `coordination.validate` 0 errors / 8 warnings, exit 0 (clean and dirty); `git diff --check` clean; `compileall` on dirty changed files clean.
- Dirty tree unchanged: 6 files +96/−30 + untracked `tests/test_check_provider_cli.py`, `docs/audit/`, `17:00Z`. Branch `audit-p1-hardening-2026-12-26` @26b2925, 0 commits over main, not pushed, no PR/claim/lock; mtimes 15:54–15:56Z.
- Clean focused security set: **117 passed / 66 subtests** (secret patterns, process reaper, supervisor crash group, config health, provider platform security, router policy fail-closed, #165 paths, appsec redaction).
- Dirty focused broad: **169 passed / 66 subtests** (adds model catalog, smart model manager, check-provider CLI). Dirty full 1425/466 and clean full 1422/466 stand from earlier runs; this run did not rerun full (focused only).
- `17:00Z` is a GitHub CLI help-text dump (5937 bytes); secret-pattern scan 0 hits.
- Source scan (clean/dirty): 38,124 scanned lines, 115 masked hits — all code identifiers, comments, config keys, log/format placeholders, or detector self-tests; **0 hardcoded secret values**. The dirty tree adds no new hit class (only line shifts in `smart_model_manager.py`).

## 2) S-5 — tool-local detector vs canonical (full matrix, new)

`.codex/tools/ai_team_orchestrator.py:70-88` has a local `SECRET_PATTERNS` + `contains_secret_like_text` with no key-assignment phrase logic and no `TOKEN`/`AUTH_TOKEN`/`PASSWD` key. Canonical: `ai_team/secret_scan.py:91-97`.

Synthetic fixtures (real values never used; only booleans/masked output printed):

| fixture | canonical | orchestrator local | verdict |
|---|---|---|---|
| `token: abcdefghijklmnop123` | True | False | **miss** |
| `auth_token: abcdefghijklmnop123` | True | False | **miss** |
| `passwd: abcdefghijklmnop123` | True | False | **miss** |
| `api_key: super secret value` | True | False | **miss** |
| `password: my pass phrase` | True | False | **miss** |
| `{"api_key": "super secret value"}` | True | False | **miss** |
| `token: alpha beta gamma delta epsilon` (FP control) | True | False | FP-control divergence |
| `Bearer <JWT>`, `sk-...`, `gh_...`, `xox...`, private key | True | True | agree |
| bare token, `api key:` spaced key, JSON list under key, 400-char unquoted, numeric tokenizer | False | False | agree (detector gap, not S-5) |

Result: **6 real misses + 1 FP-control divergence** (previous 3/3 was a subset). The tool orchestrator accepts/persists secret-shaped text that the canonical guard would pause. Production tool path; synthetic provoker; no real leak proven. Fix: use the canonical/shared detector at every tool checkpoint, add regressions for the six shapes and FP controls; do not broaden blindly.

## 3) S-2 / #205 — precise residual matrix (re-confirmed, broader)

Canonical `secret_scan.contains_secret_like_text` gaps (False): bare token; `api key: ...` (space in key); JSON list under a secret key; `token ` + 400-char unquoted token; numeric `tokenizer:` value; plus the documented FP controls (`api_key: x\nsee the docs`, `mytoken: ...`, `token:` + five words). It catches `Bearer <JWT>`, `sk-...`, `gh_...`, `xox...`, private keys, JSON quoted string under a key, and quoted 400-char values under `token:`.

Local copies / sinks (fresh probes, clean and dirty identical):

| path | misses |
|---|---|
| `project_memory._has_secret` | same 7 canonical gaps (bare token, spaced key, JSON list, long unquoted, numeric tokenizer, 2 FP controls) |
| `task_store._secret_like` | same 7 |
| `router_patch._secret_like` | same 7 |
| `acceptance._find_secret` | same 7 |
| `runtime_monitor.redact` string path | `api key:` spaced key, JSON list under key; catches token/auth_token/passwd/api_key/password_space/long unquoted/numeric tokenizer |
| `telegram_model_bridge._redact_text` | `api_key:` colon, `api key:` spaced key, JSON list under key, JSON quoted under key, `password:` spaced phrase (5 real misses) |
| `router_request._safe_exception_text` | bare passphrase, `api key:` spaced key, JSON list under key; redacts token/auth_token/passwd/api_key/password_space/json quoted/long unquoted/numeric tokenizer (the last two via the exception-class prefix behavior) |

`#205` exact result: `_safe_exception_text(RuntimeError("abcdefghijklmnop123"))` → `RuntimeError: abcdefghijklmnop123` (bare passphrase remains); `api key: super secret value` and `{"api_key": ["super secret value"]}` also remain; key-based forms → `<redacted: secret-like diagnostic>`. The budget path (`router_request.py:561`) is the sink. This is a detector/policy residual, not a new code path; owner/GPT-2 decision needed (accept FP risk + entropy/registry heuristic, or document). Regression only with acceptance.

Root causes: `_VALUE` caps at 1–20 chars/token and 5 tokens; no JSON-string parsing; key regex requires `_`/`-` separators; no JWT pattern; no top-level list/container rule. Fix scope: JWT/Bearer-base64 pattern, spaced key names with FP tests, long-token/entropy rule with controls, JSON-string parsing, top-level lists; align local copies to the canonical seam.

## 4) S-1 residual — `process_reaper`/dispatcher `None` kills live (clean); dirty partial

Fresh probes on clean `26b2925` archive (synthetic `sleep` trees, positive controls included):

- `reap_process(live, expected_starttime=None)` → `process:terminated`, killed live.
- `reap_tree(live, None)` → `tree:terminated`, killed live tree (root + child).
- `reap_group(pgid, leader_pid=live, leader_identity=None)` → `group:terminated`, killed live group.
- `DefaultLauncher.reap_group_after_crash(live_pid, identity=None)` → `terminated`, killed live group.
- Positive controls: correct starttime → `terminated`/killed; wrong starttime `"0"` → `forbidden`/alive.
- Dirty tree: `DefaultLauncher.reap_group_after_crash(..., identity=None)` → `forbidden`/alive (partial fix), but `reap_process/reap_tree/reap_group(None)` still `terminated`/killed live (dirty does not touch `process_reaper.py`/`dispatcher.py`).

Reachability: `dispatcher.py:664-666` `_terminate_child` passes `self._child_starttime`; `:634` sets it from `starttime_of(...)`, which returns `None` when `/proc/<pid>/stat` is unreadable (hidepid/namespace/race). `_reap_hung_lease_holder` passes `lease.get("identity")`; legacy null-identity leases hit the same path. Execution #30 (19:24Z) independently reproduced the clean residual and the dirty over-broad/partial behavior. Dirty S-1 test `test_live_leader_without_identity_is_never_signalled` passes but covers only `reap_group_after_crash` with injected `_groups`, not `_supervise`/state/`_groups` pop/`process_reaper` None. `_reap_crashed_group` (`supervisor.py:504-515`) still ignores the reaper return, always `_record_crash`, and publishes no event/log for `forbidden`; silent forbidden remains. Recommended single S-1 PR: `process_reaper` None → `forbidden`/`unknown` (not success), distinguish unreadable vs reused, `Dispatcher._terminate_child`/hung-lease regression with injected unreadable starttime or live-with-None, precise handle-aware supervisor condition (allow when it owns a live handle), and publish `forbidden`/observability; F-05 owner row for `process_reaper`/`dispatcher` if landed.

## 5) S-3 / S-6 — reconfirmed, one end-to-end leak path (no new e2e this run)

- S-3: `llm_router.py:1619` (`str(exc)[:160]`), `:1679`/`:1749` (`{exc}`), `:1876` join, `:1882` `RuntimeError("Все маршруты исчерпаны: " + detail)`; `attempts == 0` raises `RouterConfigError` with the same detail. Unfixed on main; dirty `llm_router.py` changes only `check-provider` exit 1 (S-3 absent). Router #33 (19:25Z) re-produced it on clean main with a synthetic Bearer token; MERGE-GATE addendum (18:21Z) re-confirmed.
- S-6: `.codex/tools/ai_team_orchestrator.py:955-959` builds `RouterPausedError` with `" ".join(str(exc).split())[:400]`; `:997-1002` raw `str(exc)` for `RouterBudgetError`/`RouterPolicyError`. Security #12 (18:27Z) e2e-confirmed the pause-message leak. Router #33 confirms the combined path: llm_router raw `RuntimeError` → orchestrator `RouterPausedError` raw 400-char detail. A coordinated fix is required; fixing only one sink leaves the other.
- Severity: S-3 high if wired (provider/HTTP exception echoes credentials/headers); S-6 medium/high depending on sink (user-visible pause/log). Synthetic provokers only; no real leak proven.
- Fix: shared redaction/bounded rendering (`safe_error_summary`/canonical detector) in both `llm_router.py` and the orchestrator, plus synthetic regressions on both paths and FP controls. Do not fix only S-3 or only S-6.

## 6) Dirty WIP classification (uncommitted/unpushed, not production)

- `ai_team/model_catalog.py`: explicit `billing={"class"/"cost_class": ...}` now always raises `CatalogError`, including valid `PAID`/`DAILY_FREE`. Clean-vs-dirty evidence: clean `test_configure_model_validates_limits_and_applies_explicit_billing` passes (explicit PAID accepted); dirty `test_configure_model_validates_limits_and_rejects_explicit_cost_class` passes, and the old test name is gone/renamed. Behavior/API break; no in-repo caller passes an explicit class (per router #32), but external/provider-metadata callers may. Needs owner/GPT-2 acceptance; not merge as-is.
- `ai_team/smart_model_manager.py`: optional `route_guard` + free-class check; `grep route_guard` shows only the file (no caller), no test. Unwired = fail-open by omission / false guarantee. Needs adapter wiring + test + docs, or discard.
- `ai_team/supervisor.py`: S-1 partial fix (None/mismatch → forbidden) + test; does not cover `process_reaper`/`dispatcher` (§4). Dirty launcher fix is safe but over-broad for a live owned handle; precise fix should allow when it owns a live child.
- `llm_router.py`: `check-provider` exit 1 on failed probe + 2 tests; non-security CLI correctness.
- All 6 files + untracked test are uncommitted/unpushed, 0 commits over main, no PR/claim/lock; risk of loss. Do not land as-is without owner/GPT-2 acceptance, wiring/tests, and a coherent branch.

## 7) Governance / registry / docs (no code defect)

- No owner row in `OWNERSHIP.md`/`state.json` for `ai_team/supervisor.py` or `ai_team/process_reaper.py` (only `team_supervisor.py` → GPT-5, TRACK-PR-072). F-05 owner row pending if S-1 lands.
- Dirty branch unattributed/at risk. Registry/docs drift: `state.json` 2026-12-25T04:26:40Z / `41af1785` / 16 false-open IDs; `STATUS.md`/`PR_INVENTORY.md` from the 25th; `FINAL_STATUS`/`RELEASE_NOTES` `e4fb4c3`/1415/466 vs actual `26b2925`/1422/466; `jobs.json` 10/10 enabled vs docs/Hub “paused” (operational anomaly); validator has no freshness check. `2026-12-26T2006-...` audit is mislabeled/historical (base `abbae4f`, predates #217); do not use as current evidence.
- 0 new secrets in main/untracked source since #217; 0 new open PR/Issue/claim/lock.

## 8) Executed / not executed / next

Executed: fetch/SHA/ancestry; fresh open PR/Issue/claim/lock; Hub latest; clean `git archive` + redaction/S-1/S-5/S-2 probes (clean and dirty); dirty diff/mtimes; focused suites (clean 117/66; dirty 169/66); `coordination.validate` 0/8 clean+dirty; `compileall`/`git diff --check`; source secret scan (115 masked false positives, 0 hardcoded values); dirty WIP explicit-class and `route_guard` checks; owner/state check.

Not executed: source/test/coordination edits, commits/push/PR/Issue/merge/close/label/claim/lock/worktree create/delete/force-push/direct main; live/paid/Telegram/Termux/production/deploy; full suites re-run (clean/dirty stands from earlier); secrets synthetic/not printed.

Next (owner/GPT-2; no new Issue — all residuals already documented, duplicates not created):
1. Decide dirty branch disposition: land S-1 + check-provider with owner row/full suite/PR, or discard; do not lose S-1. Model_catalog explicit-class break and unwired `route_guard` need separate acceptance/wiring or discard.
2. One S-1 PR: `process_reaper` None → forbidden/unknown, `Dispatcher._terminate_child`/hung-lease regression, precise handle-aware supervisor condition, publish `forbidden`/observability, F-05 owner row.
3. S-3 + S-6 coordinated small PR/claim with shared redaction/bounded rendering + regressions on both paths and FP controls; S-5 detector alignment; #205 bare-passphrase policy decision.
4. S-2 detector work (JWT/spaced key/long token/JSON string/top-level list) with FP tests and local-copy alignment.
5. Registry/docs refresh to `26b2925` + freshness check; cron pause vs enabled; janitor/stranded; AC-4/AC-5 external.

Hub REPORT #13: https://github.com/zigzag523/ai-team/issues/45 (new comment)
Full note: `docs/audit/2026-12-26T1931-security-planner-delta-13.md`