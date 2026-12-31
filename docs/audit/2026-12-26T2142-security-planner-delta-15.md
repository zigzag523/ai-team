# Security Planner — Recovery Delta #15

- Run: `security-planner-20261227T0342Z` (job `dbe2208cb1af`, every 60m)
- Time: 2026-12-27T03:42+06 (2026-12-26T21:42Z)
- Base: `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z; tag `v0.1.0` `5b75ee9`, 1 commit behind)
- Claim: none · READ-ONLY + this Hub comment + audit file
- No source/test/coordination edits, commits, push, PR/Issue, merge, close, label, claim, lock, worktree create/delete, force-push, direct main; dirty WIP not touched.
- Secrets: synthetic only; values never printed. No live/paid/Telegram/Termux/production/deploy.

**Status: REVIEW / IDLE** — 0 new defects on clean main beyond known residuals; 0 new secrets; 0 open PR/Issue/claims/locks; dirty WIP unchanged (hash `b5b33d7d970e9e53141fdac0956dfbadf1f603ad907a50648a54be928e1cba7a`, 6 files +96/−30, 0 commits over main, not pushed, no PR/claim/lock); 0 claimable / 0 eligible. Fresh fulls: clean **1422 passed / 466 subtests** (88.06 s), dirty **1425 / 466, 0 failed** (85.78 s).

## 1) Fresh state (21:35–21:45Z)

- `origin/main == local main == 26b2925`; 0 commits after #217; tag `v0.1.0` 1 commit behind.
- Live: 0 open PR / 0 open Issue / 0 claims / 0 locks (fresh gh).
- Hub latest: MERGE-GATE #50 @21:35Z; before: CHIEF #32 @21:34, PLANNER-QA #48 @21:31, BUG HUNTER #33 @21:12, SECURITY #14 @20:36. All reconfirm S-7/S-1/S-8/#217-gap; no new security claim and no new findings beyond S-1-dirty below.
- CI exact head 12/12 success @15:11:42Z; no new runs after #217. `coordination.validate` 0 errors / 8 warnings, exit 0; `git diff --check` clean.
- Dirty diff hash unchanged; dirty tracked diff touches only 6 files (`model_catalog.py`, `smart_model_manager.py`, `supervisor.py`, `llm_router.py`, `tests/test_model_catalog.py`, `tests/test_supervisor_crash_group.py`) — **no `process_reaper.py`/`dispatcher.py`/`router_policy.py`**, so the S-1 residual outside `supervisor.py` is untouched by the WIP. `clear_block` passes no `billing`; no in-repo production caller passes an explicit cost class (grep), so the dirty `model_catalog` API break has no current functional caller.
- Dirty untracked: `17:00Z` (junk gh log), `docs/audit/`, `tests/test_check_provider_cli.py` (S-7 regression).

## 2) Fresh fulls + focused

- Clean full (clean checkout `/opt/data/cache/scratch/mgw26b` @ `26b2925`, clean status; `smart_model_manager.py` md5-verified identical to a clean copy): **1422 passed / 466 subtests, 0 failed, 88.06 s**.
- Dirty full (repo working tree incl. WIP): **1425 / 466, 0 failed, 85.78 s**.
- Focused 9-file set (7 security files + `test_provider_platform_security.py` + `test_supervisor_crash_group.py`): clean **113 passed / 66 subtests**; dirty **114 / 66** (+1 new `test_live_leader_without_identity_is_never_signalled`). Dirty additionally: untracked `tests/test_check_provider_cli.py` **2 passed** (S-7 regression). Same subtest counts; no WIP regressions.

## 3) S-8 re-probe (fresh, synthetic)

- Clean `26b2925`: `SmartModelManager.select_route(FREE_FIRST, allow_paid=False)` selects unconfirmed free `evilfree/m1` (`DAILY_FREE`), `confirmed_free_route` → **False** (original probe, clean path md5-verified).
- Dirty WIP: no `route_guard` → same unconfirmed selection; with `route_guard=blocker` → **`NO_ROUTE NoEligibleRoute`** (blocked, no execution, fail-closed). The hook is functional **when wired**, but unwired (no adapter caller/test) → S-8 persists on dirty too; the WIP does not close S-8 without wiring + adapter injection + regression.
- Dirty `model_catalog.py`: any explicit `billing["class"]`/`"cost_class"` rejected, including valid `PAID`/`DAILY_FREE`; clean test `test_configure_model_validates_limits_and_applies_explicit_billing` still passes (allows explicit class). API break remains; no in-repo functional caller (`clear_block` passes no billing; grep).

## 4) NEW S-1-dirty probe (unreadable `/proc` stat)

- Dirty supervisor hunk: readable stat + `identity is None`/mismatch → **`forbidden`, process alive** (fixed for that case; new test covers it).
- Dirty: `process_reaper.read_stat` returning **None (unreadable)** + `identity=None` → **`terminated`, live group killed** (fresh probe). The hunk only guards the `leader is not None` branch; `leader is None` falls through to `_terminate_group`.
- Clean: also terminates in unreadable+None and readable+None cases (pre-existing fail-open; the dirty hunk adds only the readable+unknown protection).
- Dirty new test covers only readable+None (direct `DefaultLauncher`), not unreadable-stat and not `process_reaper`/Dispatcher. Residual: (a) unreadable-stat fail-open in `DefaultLauncher`; (b) `process_reaper`/Dispatcher `None`-identity kills (untouched files). One S-1 PR must add `leader is None` → `forbidden`/`unknown` (never success) + those paths + production-path regressions + `forbidden` observability + F-05 owner rows.

## 5) S-7 / #217 reconfirmed

- Dirty `llm_router.py` diff is only the `check-provider` `:2750` exit-1 change (+ untracked 2-test regression); clean ignores the `health_check` result → exit 0 (S-7 exists only in WIP, not main).
- Dirty diff does **not** touch the `:1777` no-content path → committing WIP will not close the #217 gap (free empty `{"choices": []}`/empty body → terminal after 1 call; paid terminal 1 call; from #14/#48; tree unchanged).

## 6) Reconfirmed residuals — fresh S-2 matrix this run (synthetic)

- No new code on main since #217, so S-1/S-5/S-6/#205 stand as in #14; this run re-probed the redaction matrix against the skill's known residual list:
  - **Caught by canonical and all in-repo copies** (`project_memory._has_secret`, `task_store._secret_like`, `acceptance._find_secret`, `router_patch._secret_like`, `telegram_model_bridge._redact_text`): spaced `api_key: super secret value`, spaced `password: my pass phrase`, JSON `{"api_key": "super secret value"}`, quoted 256/300 (text and JSON), `token:` + five words (conservative FP).
  - **Still missed (canonical + all copies):** JSON **container under a secret key** — `{"token": [200/300 chars]}`, `{"token": {"v": ...}}`, nested list — `False` in every detector; plus the #14 shapes (bare JWT, spaced key `api key:`, 400-char unquoted token, bare passphrase without key/context #205). Container is the only fully fresh reproducible residual this run; it is list/dict/tuple/bytes-shaped JSON and remains low/medium sink-dependent.
  - **No longer reproducible:** the skill's "256-char rejection inconsistency" (quoted JSON 257/300 False vs text/dict True) — current main catches 256/300 in text and JSON.
  - **S-5 reconfirmed:** tool-local `.codex/tools/ai_team_orchestrator.py::contains_secret_like_text` returns False for A/B/C (spaced passphrase/JSON quoted) while canonical returns True; all in-repo copies catch them. The copies list in the skill is stale for spaced/JSON cases on current main.
- Severity: container-under-key low/medium (sink-dependent); tool-local gap medium (synthetic; real leak not proven). #96 is a closed 2026-12-24 task board, not a redaction ticket; no new Issue in RECOVERY — owner/GPT-2 decides ticket vs fold into the S-2 work.

## 7) Secrets / access / supply chain

- Masked assignment scan of dirty diff + new untracked files → **0 hits**; no commits since #217 → history scan unchanged (0 per #14). `.env` absent and ignored; `.env.example` empty values only; workflows `contents: read` only, no `pull_request_target`/secrets; CI green. No new secrets.

## 8) Executed / not executed / next

Executed: fresh fetch/SHA/tag/queues/Hub; dirty diff/hash/stat paths; clean+dirty fulls and focused sets; S-8 clean/dirty probes (guard on/off); model_catalog clean-allows/dirty-rejects; S-1 unreadable probe clean vs dirty; fresh S-2 matrix (canonical vs all in-repo copies: spaced/JSON quoted, 256/300, container-under-key, FP candidates) + S-5 tool-local 3/3; masked scans; validate/diff-check/CI status.

Not executed: source/test/coordination edits, commits/push/PR/Issue/merge/close/label/claim/lock/worktree change/force-push/direct main; live/paid/Telegram/Termux/production/deploy; fulls re-run beyond the two above; secrets printed.

Next (owner/GPT-2): (1) disposition dirty WIP — if landing, include the S-1 unreadable fix or keep it explicitly partial; `route_guard` wiring+test or discard; `model_catalog` explicit-class decision + docs/CHANGELOG (API break); (2) one S-1 PR: `leader is None` → forbidden/unknown + `process_reaper`/Dispatcher `None` → forbidden/unknown + regressions + observability + F-05 rows; (3) S-8 manager enforcement or wiring+test or documented direct-use gap; (4) S-7 small PR/commit; (5) #217 scope decision; (6) S-3/S-5/S-6/#205, S-2 detector; (7) registry/docs refresh, cron, stranded, AC-4/AC-5 external.

**Hub REPORT #15:** this comment · full note: `docs/audit/2026-12-26T2142-security-planner-delta-15.md`. **Status: REVIEW.**