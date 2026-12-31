# Security Planner — RECOVERY DELTA #12

- Routine/Run: `security-planner-20261226T1827Z` · job `dbe2208cb1af` (every 60m)
- Date: 2026-12-27T00:27+06 (2026-12-26T18:27Z)
- Base main: `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z); `origin/main == local main`; 0 commits after.
- CLAIM: none. READ-ONLY + this note + Hub #45 comment. No source/test/coordination repo edits, commits, push, PR/Issue/merge/close/label/claim/lock/worktree create/delete/force-push/direct main.
- Secrets: synthetic fixtures only; no real values printed. No live/paid/Telegram/Termux/production/deploy.
- Status: **REVIEW** — 0 new main defects beyond known residuals; new independent confirmations for S-5/S-6/#205; S-1/S-2/S-3 residuals re-confirmed; dirty WIP classified; 0 claimable / 0 eligible.

## 1) Fresh state (18:15–18:27Z)

- `git fetch`; `origin/main == local main == 26b2925`; 0 commits after #217; tag `v0.1.0` `5b75ee9` 1 commit behind.
- Live: **0 open PR / 0 open Issue / 0 claims / 0 locks** (fresh `gh`). No commit/PR/issue after 15:11:43Z.
- Hub #45 latest: INVENTORY #28 (18:23Z), MERGE-GATE addendum (18:21Z), ROUTER #32 (18:20Z), EXECUTION #29 (18:26Z), PLANNER-QA #45 (18:13Z). No new security claim.
- CI exact head 12/12 success @15:11:42Z (no new runs); `coordination.validate` 0 errors / 8 warnings, exit 0; `git diff --check` clean.
- Dirty tree unchanged: 6 files +96/−30 + untracked `tests/test_check_provider_cli.py`, `docs/audit/`, `17:00Z`. Branch `audit-p1-hardening-2026-12-26` @26b2925, 0 commits over main, not pushed, no PR/claim/lock. mtimes 15:54–15:56Z.
- Full dirty 1425/466 and clean full 1422/466 stand from earlier runs (bug-hunter/router/execution); this run did not rerun full (focused suites only).
- `17:00Z` is a GitHub CLI help-text dump (5937 bytes); secret-pattern scan 0 hits.

## 2) S-5 — tool-local detector weaker than canonical (new, independently reproduced)

- `.codex/tools/ai_team_orchestrator.py:86-88` defines its own `SECRET_PATTERNS` and `contains_secret_like_text` (only regexes: sk-/AIza/gh_/xox-/private key/Bearer/API_KEY|SECRET|PASSWORD|PRIVATE_KEY|COOKIE/AKIA). It has no `TOKEN`/`AUTH_TOKEN`/`PASSWD` key and no key-assignment phrase logic.
- Probe (synthetic): `token: abcdefghijklmnop123`, `auth_token: ...`, `passwd: ...` → tool `False`, canonical `ai_team.secret_scan.contains_secret_like_text` `True` (3/3 divergence). `password:`, `api_key:`, `Bearer` → both `True`.
- Path: `_router_generate_ex` uses the local detector for `result.text` (line 962) and several other checkpoints; the canonical detector is not imported. Bug-hunter BH-20261226-1759 (18:07Z) reports 3/3 e2e divergence; real leak not proven (synthetic).
- Impact: tool orchestrator can accept/persist a secret phrased as `token:`/`auth_token:`/`passwd:` that the canonical guard would pause. Severity medium (production tool path, synthetic provoker).
- Fix: import/use the canonical detector (or a shared seam) for all tool checkpoints; add regression for `token:`/`auth_token:`/`passwd:` and FP controls; decide FP policy for bare passphrases separately.

## 3) S-6 — `RouterPausedError` embeds raw exception text up to 400 chars (new, independently reproduced)

- `.codex/tools/ai_team_orchestrator.py:955-959`: `detail = " ".join(str(exc).split())[:400]` then `raise RouterPausedError(f"Router остановлен ({exc.__class__.__name__}): {detail}; Codex fallback запрещён.")`. This is the generic exception path after classification; raw provider/exception text is included.
- Also `:997-1002`: for `RouterBudgetError`/`RouterPolicyError`, `message = str(exc)` and it is re-raised in `RouterPausedError` — another raw channel.
- Independent e2e probe (fake `llm_router.ModelRouter.generate` raising `RuntimeError("token: abcdefghijklmnop123 upstream boom")`, free route, `_router_generate_ex`): pause message = `Router остановлен (RuntimeError): token: abcdefghijklmnop123 upstream boom; Codex fallback запрещён.` → `LEAKS_TOKEN_PASS_PHRASE: True`.
- Bug-hunter BH-20261226-1759 reports the same; real provoker = provider error echoing key/context. Severity medium/high depending on sink (user-visible pause message/logs).
- Fix: use `safe_error_summary(classified)`/bounded redaction (or canonical detector) before building `RouterPausedError`; apply to both the generic and budget/policy paths; add synthetic regression (bare passphrase, token key, Bearer, JWT) and FP controls. Note the tool-local detector is also weak, so the fix must use the canonical/shared detector.

## 4) #205 residual — bare passphrase in budget reasons (known detector gap)

- `ai_team/router_request.py:561` budget-exhausted path uses `_safe_exception_text(exc)`; `_safe_exception_text` (`:76-88`) redacts only if `contains_secret_like_text(raw)`.
- Probe: `_safe_exception_text(RuntimeError("abcdefghijklmnop123"))` → `RuntimeError: abcdefghijklmnop123` (bare passphrase remains); `token: ...`, `Bearer ...`, `api_key: ...` → `<redacted: secret-like diagnostic>`.
- The canonical detector has a documented FP policy: bare passphrase without a key/context is not detected. This is a detector/policy gap, not a new code path; the budget path is the sink. Owner/GPT-2 decision: accept FP risk and add entropy/registry heuristic, or document the residual. Regression only with owner acceptance; otherwise track in the same detector work as S-2/S-5/S-6.

## 5) S-1 residual — process_reaper `expected_starttime=None` kills live processes (still present; partial dirty fix)

- `ai_team/process_reaper.py:238` (`reap_process`) and `:260` (`reap_tree`) guard only `if expected_starttime is not None`; `:295-296` (`reap_group`) also treats `leader_identity=None` as OK when `leader.pgrp == pgid`.
- Fresh probes: `reap_process(live, None)` → `process:terminated`; `reap_tree(live, None)` → `tree:terminated`; `reap_group(pgid, leader_pid=live, leader_identity=None)` → `group:terminated`. All killed live synthetic processes.
- Reachability: `ai_team/dispatcher.py:664-666` `_terminate_child` passes `self._child_starttime`; `:634` sets it from `starttime_of(...)`, which returns `None` when `/proc/<pid>/stat` is unreadable (hidepid/namespace/race). Execution #29 (18:26Z) independently reproduced `Dispatcher._terminate_child()` with `_child_starttime=None` killing a live child (returncode -15). `_reap_hung_lease_holder` passes `lease.get("identity")`; legacy leases with null identity hit the same path.
- Dirty S-1 fix (supervisor.py:286-300) only changes `reap_group_after_crash` to forbid None/mismatch; it does not touch `process_reaper.py` or `dispatcher.py`. Landing it alone leaves the unattributed-kill residual. Execution #29 recommends a single S-1 PR: `reap_tree/reap_process` None → `forbidden`/`unknown` (not success), distinguish unreadable vs reused, and a production-path regression through `_supervise`/timeout+stop with injected unreadable starttime or live-with-None; optionally capture identity at spawn/pidfd.
- Dirty S-1 test: `tests/test_supervisor_crash_group.py::test_live_leader_without_identity_is_never_signalled` passes in the dirty tree (focused 165 passed incl. security set), but it calls `reap_group_after_crash` directly with injected `_groups`; it does not cover `_supervise`/state record, `_groups` pop, or the `process_reaper` None gap. `_reap_crashed_group` (`supervisor.py:504-515`) still ignores the reaper return, always `_record_crash`, and publishes no event/log for `forbidden`; the component restarts and the orphan group is dropped, potentially holding a task lock → next dispatcher `busy`/`intervention_required`. Silent forbidden remains.

## 6) S-2 — precise residual redaction matrix (re-confirmed)

Strings (`secret_scan.contains_secret_like_text` and `runtime_monitor.redact` string path):

| input | caught | redacted |
|---|---|---|
| bare JWT (no key) | False | unchanged |
| `api key: super secret value 4096` (space in key) | False | unchanged |
| `token ` + 400-char unquoted token | False | unchanged |
| JSON string with list under a secret key: `{"api_key": ["..."]}` | False | unchanged |
| `Bearer <JWT>` | True | redacted |
| `sk-...` | True | redacted |
| JSON string with quoted string under a secret key | True | redacted |
| quoted 400-char string under `token:` | True | redacted |

Objects: `contains_secret_in_payload`/dict-based redaction catches `{"api_key": ["..."]}` and `{"token": "<400 chars>"}` (key-based), but a top-level list containing `token ` + 400 chars is not caught (list recursion → string → detector gap). `runtime_monitor.redact` on a dict with a secret key redacts the whole value by key.

Root causes: `_VALUE` caps at 1–20 chars per token and 5 tokens (≤100 chars), so long unquoted tokens fail; `contains_secret_like_text` does not parse JSON strings; the key regex requires underscore/hyphen separators, so `api key:` with a space fails. JWT is not a dedicated pattern.
Fix: add JWT/Bearer-base64 pattern; allow spaces in key names (FP-tested); add a long-token/entropy rule with controls; parse JSON strings before assignment checks; cover top-level lists. Severity low/medium (depends on sink/log context).

## 7) S-3 — llm_router raw provider exception (unfixed on main)

- `llm_router.py:1619` (`str(exc)[:160]`), `:1679`/`:1749` (`{exc}`), `:1876` join, `:1882` `raise RuntimeError("Все маршруты исчерпаны: " + detail)`; `attempts == 0` raises `RouterConfigError` with the same detail. Unfixed on main; dirty WIP `llm_router.py` changes only `check-provider` exit 1 (S-3 absent).
- Router #32 (18:20Z) and MERGE-GATE addendum (18:21Z) re-confirmed; synthetic Bearer token in the message. `#205` closed only the `router_request.py` slice; this path is separate.
- Fix: redact/bound failures before join (reuse `_safe_exception_text` + broader detector), and add a synthetic regression on both the `attempts == 0` and fallback paths. Severity high if wired (provider/HTTP exception echoes credentials/headers).

## 8) Dirty WIP classification (uncommitted/unpushed, not production)

- `ai_team/model_catalog.py`: explicit `billing={"class"/"cost_class": ...}` now always raises `CatalogError`, including valid `PAID`/`DAILY_FREE` — behavior/API break. Test renamed (`test_configure_model_validates_limits_and_rejects_explicit_cost_class`) and passes (49 passed with smart manager). No in-repo caller passes an explicit class (per router #32), but external/provider metadata callers may; needs owner/GPT-2 acceptance before merge, not as-is.
- `ai_team/smart_model_manager.py`: optional `route_guard` parameter and free-class check; no caller (`grep route_guard` only this file) and no test. If landed unwired, it is fail-open by omission and creates a false guarantee; needs adapter wiring + test + docs, or discard.
- `ai_team/supervisor.py`: S-1 partial fix (None/mismatch → forbidden) + test; does not cover `process_reaper`/dispatcher (see §5).
- `llm_router.py`: `check-provider` exit 1 on failed probe + 2 tests; non-security CLI correctness.
- All 6 files + untracked test are uncommitted/unpushed, 0 commits over main, no PR/claim/lock; risk of loss. Do not land as-is without owner/GPT-2 acceptance, wiring/tests, and a coherent branch.

## 9) Governance / registry / docs (no code defect)

- `coordination/OWNERSHIP.md` and `state.json` have no owner row for `ai_team/supervisor.py` or `ai_team/process_reaper.py` (only `ai_team/team_supervisor.py` → GPT-5, TRACK-PR-072). F-05 owner rows pending if S-1 lands.
- Dirty branch unattributed/at risk; docs/registry drift: `state.json` 2026-12-25T04:26:40Z / main `41af1785` / 16 false-open IDs; `FINAL_STATUS` `e4fb4c3`/1415/466 vs actual `26b2925`/1422/466; `STATUS.md`/`PR_INVENTORY.md` from the 25th; `jobs.json` 10/10 enabled vs docs/Hub “paused”. Operational drift, not a code defect.
- 0 new secrets in main/untracked files since #217; no new open PR/Issue/claim/lock.

## 10) Executed / not executed / next

Executed: fetch/SHA/ancestry; fresh open PR/Issue/claim/lock; Hub latest; dirty diff/mtimes; focused suites (165 passed security set; 49 passed model_catalog/smart_manager; 6 passed orchestrator paid consent); S-5 detector 3/3; S-6 e2e probe; #205 `_safe_exception_text` probe; process_reaper None probes (reap_process/reap_tree/reap_group); redaction matrix; config_health #172 and FREE_FIRST #207 tests (focused 165/6 passed); secret scan of `17:00Z`; ownership/state check.
Not executed: source/test/coordination edits, commits/push/PR/Issue/merge/close/label/claim/lock/worktree create/delete/force-push/direct main; live/paid/Telegram/Termux/production/deploy; full suites re-run (stand from earlier). 0 merge/commit/push/close/claim/lock/worktree/force-push/direct main; secrets synthetic/not printed.

Next (owner/GPT-2):
1. Decide dirty branch disposition: land S-1 + check-provider with owner row/full suite/PR, or discard; do not lose S-1. Model_catalog explicit-class break and route_guard unwired need separate acceptance/wiring or discard.
2. S-1 single PR including `process_reaper.reap_tree/reap_process` None → forbidden/unknown and `Dispatcher._terminate_child`/hung-lease regression; publish `forbidden`/observability; F-05 owner row.
3. S-3 + S-5 + S-6 small PRs/claims: canonical/shared redaction, bounded `RouterPausedError`, tool detector alignment; synthetic regressions with FP controls. #205 bare-passphrase policy decision.
4. S-2 detector work (JWT/spaced key/long token/JSON string) with FP tests.
5. Registry/docs refresh to `26b2925` + freshness check; cron pause vs enabled; janitor/stranded; AC-4/AC-5 external.

Hub REPORT #12: https://github.com/zigzag523/ai-team/issues/45 (new comment)
Full note: `docs/audit/2026-12-26T1827-security-planner-delta-12.md`