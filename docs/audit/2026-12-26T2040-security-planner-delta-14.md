# Security Planner — Recovery Delta #14

- Run: `security-planner-20261227T0240Z` (job `dbe2208cb1af`, every 60m)
- Time: 2026-12-27T02:40+06 (2026-12-26T20:40Z)
- Base: `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z; tag `v0.1.0` `5b75ee9`, 1 commit behind)
- Claim: none · READ-ONLY + this Hub comment + audit file
- No source/test/coordination edits, commits, push, PR/Issue, merge, close, label, claim, lock, worktree create/delete, force-push, direct main.
- Secrets: synthetic only; values never printed.

**Status: REVIEW / IDLE** — 0 new defects on clean main beyond known residuals; 0 new secrets; 0 open PR/Issue/claims/locks; dirty WIP unchanged (hash `b5b33d7d…`, 6 files +96/−30, mtimes 15:54–15:56Z, 0 commits over main, not pushed). 0 claimable / 0 eligible.

## 1) Fresh state (20:32–20:45Z)

- `origin/main == local main == 26b2925`; 0 commits after #217; tag `v0.1.0` 1 commit behind.
- Live: 0 open PR / 0 open Issue / 0 claims / 0 locks (fresh gh). No commit/PR/Issue after 15:11:43Z (#217).
- Hub latest: CHIEF-PLANNER #30 @20:32:36Z; before that ROUTER #34 @20:31:01Z, MERGE-GATE #48 @20:29:37Z, PLANNER-QA #47 @20:24:25Z, BH #31 @20:02:13Z, SECURITY #13 @19:32:38Z. No new security-claim.
- CI exact head 12/12 success @15:11:42Z; `coordination.validate` 0 errors / 8 warnings, exit 0; `git diff --check` clean.
- Dirty tree unchanged: hash `b5b33d7d970e9e53141fdac0956dfbadf1f603ad907a50648a54be928e1cba7a`; 6 tracked files +96/−30 + untracked `tests/test_check_provider_cli.py`, `docs/audit/`, `17:00Z`; branch `audit-p1-hardening-2026-12-26` @26b2925, 0 commits over main, not pushed, no PR/claim/lock. Risk of loss; unattributed.
- Full suites (previous runs, tree/hash unchanged since): clean **1422 passed / 466 subtests, 0 failed** (BH #31 @20:02:13Z); dirty **1425 / 466, 0 failed** (planner-qa #47 @20:24:25Z). This run re-ran focused sets only, as the tree is unchanged and fulls are current.
- Focused security set (7 files: secret patterns/appsec/config health/free guardrails/policy fail-closed/#165 paths/release regressions): clean **129 passed / 60 subtests**; dirty **129 / 60**. Dirty `tests/test_supervisor_crash_group.py`: 2 passed (including new `test_live_leader_without_identity_is_never_signalled`).

## 2) New finding S-8 — SmartModelManager does not enforce FREE_FIRST owner policy (defense-in-depth gap)

- Evidence (clean main, synthetic fixtures): catalog with free provider `evilfree/m1` (DAILY_FREE, not in Router Policy / not registry-confirmed) and paid `paidp/m1`; `SmartModelManager.select_route(mode="FREE_FIRST", allow_paid=False)` → **selected `evilfree/m1`**, and `confirmed_free_route("evilfree","m1")` → **False**.
- The manager enforces the cost class but not owner confirmation. The production adapter enforces it separately: `ai_team/router_adapter.py:140-158` (`_assert_route_approvable` → `confirmed_free_route`) and `:242-248` (every fallback re-checked before runner). So the production adapter path blocks before execution; the gap is direct/manager-only use (SmartModelManager is instantiated only in tests on main; `grep SmartModelManager` shows no production caller outside `router_adapter.py`).
- Dirty WIP adds an optional `route_guard` to `SmartModelManager` (`:395`, `:417`, `:1294-1304`) that blocks free-class candidates when set, but **no caller passes it** (`grep route_guard` only in `smart_model_manager.py`; `router_adapter.py` does not wire it). Merged alone → no behavioral change and the claimed protection is false unless wired + tested.
- Severity: **low** (no current production bypass; adapter is the gate) / **medium** if the manager is used directly by an integration or the adapter check is ever refactored. Fix: enforce `confirmed_free_route` inside the manager (or wire the adapter guard) + regression for unconfirmed free route under FREE_FIRST; document that direct manager use is not policy-enforced.
- Action: Proposed ticket (owner/GPT-2) or fold into the dirty WIP acceptance with wiring + test. No edit (recovery, no claim).

## 3) Dirty WIP security review — `model_catalog.py` explicit cost class (real residual closed, API break)

- Reproduced on clean main: paid provider/model (derived `PAID`) → `configure_model(..., billing={"class": "PERMANENT_FREE"})` **succeeds and sets `PERMANENT_FREE`**. On dirty tree the same call raises `CatalogError` (any `"class"`/`"cost_class"` key rejected; derived class unchanged).
- Risk: any caller able to pass `billing` can override the derived class and mark a priced model free → FREE_FIRST/cost-gating bypass. Reachability on main: `configure_model` callers are `clear_block` (passes no billing) and tests; no in-repo production caller passes a class. So the bypass requires an external/owner caller or a future caller — not a live remote path.
- Dirty behavior: fail-closed, but **API break** — valid explicit classes (`PAID`, `DAILY_FREE`, …) now raise, including the previously supported `billing={"class": "PAID"}`. Test renamed/rewritten to expect rejection. No in-repo caller uses explicit class, so no current test/prod breakage, but external callers/docs are affected.
- Severity: **medium** (bypass if any untrusted path reaches `billing`; low today) / the API break is **medium availability** for legitimate explicit-class updates.
- Recommendation: owner/GPT-2 acceptance; land with docs/CHANGELOG and a decision (reject all explicit classes vs separate owner-only `set_cost_class`), or discard. Do not merge as-is without that. File `ai_team/model_catalog.py` owner: GPT-5 (dirty branch unattributed).

## 4) Dirty WIP — `smart_model_manager.py` route_guard unwired (see S-8)

- Optional param + free-class check; no caller, no test, no adapter wiring. Not a regression; an unfulfilled hardening hook. Merge only with wiring (adapter injects policy check), test, and docs, or discard. Severity low.

## 5) Dirty WIP — `supervisor.py` partial S-1 fix (residual persists elsewhere)

- Dirty probe (live synthetic processes): `DefaultLauncher.reap_group_after_crash(live, None)` → **`forbidden`, process alive** (partial fix works for this path). `process_reaper.reap_process(live, expected_starttime=None)` → **`terminated`, process killed** (residual S-1 remains). Dispatcher/hung-lease paths with `None` identity still kill (known from #13; bug-hunter #31 vector 2).
- New dirty test covers only `DefaultLauncher.reap_group_after_crash` directly; it does not cover `process_reaper`/Dispatcher, does not assert `_groups` pop, and silent `forbidden` in `_reap_crashed_group` remains (known). Landing the dirty supervisor hunk alone leaves the residual.
- Severity: **medium** (residual S-1; not new). Recommended single S-1 PR: `process_reaper`/Dispatcher `None` → `forbidden`/`unknown` (never success), distinguish unreadable vs reused, production-path regression via `_supervise`/timeout+stop with injected unreadable starttime or live-with-None; publish `forbidden`/observability; F-05 owner row for `supervisor.py`/`process_reaper.py`.

## 6) Dirty WIP — `llm_router.py` `check-provider` exit 1 (CLI correctness/observability, not security)

- Dirty change returns 1 when `registry.health_check` is false (and prints a message). This improves failure signaling if any monitor uses the exit code; not a secret/redaction issue. 2 tests. Security impact: none identified; ensure no script treats 0 as the only healthy signal without checking stderr/exit semantics. Non-security CLI correctness.

## 7) Reconfirmed residuals (no new code on main)

- **S-2 redaction matrix** (clean main, re-run): not caught → bare JWT; `api key: …` (spaced key); `token ` + 400-char unquoted token; JSON string with list under secret key. Caught/redacted → quoted 256/300 under `token`, `Bearer <JWT>`, `sk-…`, spaced `password:`. Consistent with #13; causes: `_VALUE` token bound 1–20/≤5 tokens, no JSON-string parse, key regex requires `_`/`-`, no JWT pattern. Severity low/medium (sink-dependent).
- **S-5 tool-local detector** (clean main): local `contains_secret_like_text` in `.codex/tools/ai_team_orchestrator.py` returns False for `token: …`, `auth_token: …`, `passwd: …` (3/3) while canonical `secret_scan.contains_secret_like_text` returns True. `password:`/`api_key:`/`Bearer` both True. Path `_router_generate_ex` uses local detector on `result.text`; canonical not imported. Medium (synthetic; real leak not proven).
- **S-6 raw `str(exc)`** in orchestrator pause/budget paths: re-confirmed by #12/#13 and router #34; not re-proved here (e2e synthetic). Medium/high depending on sink.
- **#205 bare passphrase** in budget reasons: known detector-policy gap (bare token without key/context not matched); needs owner decision (accept FP risk + heuristic or document residual); no regression before acceptance.
- **S-1** residual as in §5 (process_reaper/Dispatcher `None` kills; dirty supervisor partial).

## 8) Secrets / access / supply chain (quick sweep)

- Masked assignment scan over tracked+untracked (excluding `.git`, venv, caches): 29 hits, **all code identifiers or synthetic fixtures** (`tests`, `docs/audit` synthetic `abcd…23`, `self._token`, `os.environ`); no real value printed. Generic `contains_secret_like_text` scan: 335 hits, same classification (identifiers/pattern definitions/tests).
- `git log --all -p` masked assignment scan: **0 hits** across history.
- No `.env` file present; `.env`/`.env.*` ignored, `.env.example` has empty values only (2 non-comment lines, both keys). Workflows: `contents: read` only; no `pull_request_target`; no secret usage in workflows. No new secrets in main/dirty/untracked.
- Dirty WIP: 0 commits over main, not pushed, no PR/claim/lock; unattributed/at risk (see #12/#13).

## 9) Executed / not executed / next

Executed: fresh gh/SHA/queues/Hub; dirty diff/hash/mtimes; clean focused 129/60; dirty focused 129/60 + supervisor 2; S-2 matrix; S-5 3/3; S-8 manager probe (clean); model_catalog override probe (clean allows / dirty blocks); S-1 split probe (dirty: launcher forbidden, process_reaper terminated); masked tree/history secret scans; workflow/.env/permissions check; `coordination.validate`/diff-check status from Hub (0/8, clean).

Not executed: source/test/coordination edits, commits/push/PR/Issue/merge/close/label/claim/lock/worktree/force-push/direct main; live/paid/Telegram/Termux/production/deploy; full suite re-run (current fulls cited; tree unchanged). No secrets printed.

Next (owner/GPT-2): (1) disposition dirty WIP — land S-1 + check-provider with owner row/full suite/PR or discard; model_catalog explicit-class decision + docs/API break; route_guard wiring+test or discard; (2) one S-1 PR covering `process_reaper`/Dispatcher `None` → forbidden/unknown + regressions + F-05 owner rows; (3) S-8 ticket or fold into dirty acceptance with manager-side policy enforcement + test; (4) S-3/S-5/S-6 small PRs with canonical/shared redaction + regressions; #205 decision; (5) S-2 detector work (JWT/spaced key/long token/JSON string) with FP controls; (6) registry/docs refresh + freshness check; cron pause vs enabled; janitor/stranded; AC-4/AC-5 external.

**Hub REPORT #14:** [comment](https://github.com/zigzag523/ai-team/issues/45) · full note: `docs/audit/2026-12-26T2040-security-planner-delta-14.md`. **Status: REVIEW.**