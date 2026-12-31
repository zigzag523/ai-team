# Security Planner — Recovery Delta #17

- Run: `security-planner-20261227T0551Z` (job `dbe2208cb1af`, every 60m)
- Time: 2026-12-27T05:51+06 (2026-12-26T23:51Z)
- Base: `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z; tag `v0.1.0` `5b75ee9`, 1 commit behind)
- Claim: none · READ-ONLY + this Hub comment + audit file
- No source/test/coordination edits, commits, push, PR/Issue, merge, close, label, claim, lock, worktree create/delete, force-push, direct main; dirty WIP not touched; secrets synthetic/not printed; no live/paid/Telegram/Termux/production/deploy.

**Status: REVIEW / IDLE** — 1 new clean-main security defect (N-1 orchestrator exception leak, runtime-proven); N-2/S-1, WIP-1/WIP-2, S-2, S-7, #217 reconfirmed; 0 new clean defects beyond N-1; 0 new secrets; 0 open PR/Issue/claims/locks; dirty WIP hash unchanged.

## 1) Fresh state (23:40–23:52Z)

- `origin/main == local main == 26b2925`; 0 commits after #217; tag `v0.1.0` 1 commit behind; CI 12/12 success @15:11:42Z @`26b2925`; no new runs.
- 0 open PR / 0 open Issue; totals 125 PR (63 MERGED / 62 CLOSED-unmerged) / 92 Issue (0 open / 92 closed); 0 claims/locks (`state.json`: 36 tasks, 0 `in_progress`, 0 locked/confirmed).
- Hub latest: merge-gate #53 @23:42:54Z; before: chief #34 @23:39:43Z, planner-qa #50 @23:40:46Z, bug-hunter #53 @23:36:40Z — all 0 eligible/claimable; no new security findings beyond N-1 (reported by execution #32 @22:42:35Z, not covered by delta #16).
- `coordination.validate` 0 errors / 8 warnings, exit 0; `git diff --check` clean.
- Fulls (latest; no rerun because main/dirty hash unchanged): clean **1422/466** (bug-hunter #34 91.73 s; delta #16 91.04 s), dirty **1425/466** (bug-hunter #53 86.87 s; delta #16 87.47 s), 0 failed.
- Dirty WIP: branch `audit-p1-hardening-2026-12-26` @`26b2925`, 0 commits, no upstream/PR/claim/lock; diff hash `b5b33d7d970e9e53141fdac0956dfbadf1f603ad907a50648a54be928e1cba7a` unchanged; 6 modified +96/−30; untracked `17:00Z`, `docs/audit/`, `tests/test_check_provider_cli.py`; no `provider_platform.py`/`dispatcher.py`/`router_policy.py`/orchestrator in the diff.
- `jobs.json` 10/10 enabled/ok (the docs "PAUSED" anomaly persists; not changed).

## 2) N-1 — Orchestrator exception leak (new, clean main `26b2925`, runtime-proven)

- `.codex/tools/ai_team_orchestrator.py:955-959`: generic exception from `generate` → `detail = " ".join(str(exc).split())[:400]` then `RouterPausedError(f"Router остановлен ({exc.__class__.__name__}): {detail}; ...")` — 400-char truncation, **no redaction**.
- `:995-1002`: `RouterBudgetError`/`RouterPolicyError`/`RouterCooldownError` from budget/policy reserve → `message = str(exc)` — **full raw message**, no bound/redaction.
- `safe_error_summary` is imported (line 770) and used at 914/949/992, but not in these two branches.
- Independent probe `/opt/data/cache/scratch/probe_orch_leak.py`: 5 modes (`generic`/`budget`/`policy`/`budget_reserve`/`policy_reserve`) on clean archive and dirty WIP → `LEAKS_TOKEN True` in all 10 cases. Synthetic token only; no real secret.
- Production reachability: generic generate-exception path is reachable; budget/policy reserve path is latent (current messages contain no token) but violates the invariant "never raw provider/response text".
- Helper behavior check: `classify_router_error` returns `None` for `RouterBudgetError`/`RouterPolicyError`/`RouterCooldownError`/generic; `safe_error_summary` therefore returns only the class name (`RouterBudgetError`, etc.) — no token. Using it fixes the leak but collapses detail to class name; either accept that or add a safe redaction/classifier that preserves safe diagnostic text. Do not use raw `str(exc)`.
- No test covers 955/996; dirty WIP does not touch the orchestrator, so the leak is identical on dirty.
- `capture_router_diagnostic` → `normalize_error`/`sanitize_record` is an allow-list and does not include `str(exc)`, so the structured diagnostic is safe; the leak is the `RouterPausedError`/event `error` string (also user-facing/logged).
- Impact: a sensitive substring (e.g. token/URL/headers in a transport error) can reach `RouterPausedError`, `emit_router_failure`/EventStore logs and the user-facing error. Severity **Medium** (requires sensitive content in the exception message; no proven real credential in current messages).
- Recommended: small security PR — replace 955 raw detail and 996 raw `str(exc)` with a redacted/bounded summary (or classify budget/policy/cooldown), add synthetic-token regressions for all 5 modes + FP controls (safe non-secret messages remain meaningful), no raw `str(exc)`. Unassigned; no Proposed Issue in RECOVERY (owner/GPT-2 decides ticket vs fold).

## 3) N-2 — S-1 attribution residual (reconfirmed)

- `/opt/data/cache/scratch/probe_supervisor_attribution.py`: clean `terminate(live, None)` → `terminated`/alive False; dirty same. Clean `reap_group_after_crash(live, None)` → `terminated`/alive False; dirty → `forbidden`/alive True (safe fail-closed but group leak). Dirty fixes only this path (E).
- `/opt/data/cache/scratch/probe_reaper_default.py`: clean and dirty `reap_process(None)`, `reap_tree(None)`, `reap_group(None leader)` → `terminated`/alive False (None = skip check, kills live). Root: `None` = unknown; `process_matches` best-effort; `_reap_hung_lease_holder` is the safe contrast.
- Dirty WIP does not touch `process_reaper.py`/`dispatcher.py`; S-1 residual A/C/F/G unchanged. One unified S-1 PR (None→forbidden/opt-in, identity-aware terminate/dispatcher, unreadable stat, positive control, observability, F-05 rows).

## 4) Dirty WIP disposition (unchanged, unattributed/at risk)

- Hash/stat unchanged. Content: `model_catalog.py` explicit `billing["class"]`/`cost_class` → `CatalogError` (API break; clean accepts; no in-repo caller); `smart_model_manager.py` optional `route_guard` but unwired/no adapter injection/no repo test (WIP-1, low/false guarantee; comment misleading); `supervisor.py` partial S-1 only readable+None (E) + new test, `terminate(None)`/unreadable/process_reaper/dispatcher untouched (S-1 1/3); `llm_router.py` only `check-provider` exit-1 (S-7 CLI), #217 no-content gap untouched; untracked S-7 regression.
- Full dirty 1425/466 (bug-hunter #53 05:40Z, 86.87 s) — WIP green but not a PR. Disposition: land with owner row/acceptance/wiring/full suite/CI/independent review/squash or explicit discard; do not merge as-is. `route_guard` wire+test or remove; model_catalog explicit-class decision + docs/CHANGELOG; preserve S-1/residual.

## 5) Other residuals (reconfirmed)

- **S-2:** canonical secret scan still False for JSON containers under a secret key (`{"token":[...]}`, dict, nested); spaced/JSON-quoted 200 True. Same as #14/#15; no new main code.
- **S-7:** clean `check-provider` ignores bool → exit 0; dirty +5 lines → exit 1 (2/2 with untracked test); #217 gap (empty `{"choices": []}`/empty body → terminal after 1 call) untouched.
- **S-8:** clean/dirty free `evilfree/m1` selected with `confirmed_free_route=False`; dirty `route_guard` if passed blocks (NO_ROUTE) but unwired → S-8 persists; adapter still enforces policy separately.
- #215 Low / S-3+S-6 / S-5 / #205 etc. as prior; no new.

## 6) Secrets / access / supply chain

- Masked scan of dirty diff + untracked (excluding the prior synthetic audit note) → 0 real hits; only synthetic examples. No commits since #217 → history unchanged (0). `.env` absent/ignored; `.env.example` empty; workflows `contents: read` only, no `pull_request_target`/secrets. No new access-control/path/billing findings.

## 7) Executed / not executed / next

**Executed:** fresh fetch/SHA/tag/queues/Hub/state.json; N-1 probe 5 modes clean+dirty; N-2 probes clean+dirty; `safe_error_summary`/`classify_router_error` check; dirty diff/hash/stat; validate/diff-check; CI; masked scans; fulls (latest, no rerun).
**Not executed:** source/test/coordination edits, commits/push/PR/Issue/merge/close/label/claim/lock/worktree change/force-push/direct main; live/paid/Telegram/Termux/production/deploy; no new writable-repo probes.
**Next (owner/GPT-2):** (1) N-1 small security PR + synthetic regression (unassigned); (2) unified S-1 PR incl. N-2/unreadable/proc + F-05 rows; (3) dirty WIP disposition (land with acceptance/full suite/CI/independent review or discard; route_guard wire/remove; catalog decision/docs); (4) S-7/#217/S-8/S-2/#205; (5) registry/docs refresh; (6) cron/stranded/AC-4/AC-5. Hygiene: `17:00Z` junk, `docs/audit/` untracked, S-7 test — staging/`.gitignore`/deletion at owner discretion; do not `git add -A` blindly.

**Classification:** 0 open PR/Issue; 0 ELIGIBLE/MERGE_READY/claimable/merge/close; N-1 new defect (not a PR candidate in RECOVERY); N-2 S-1 residual; dirty WIP unattributed/at risk; no duplicates. Local tests ≠ CI; green CI ≠ Termux/VPS; secrets synthetic/not printed.