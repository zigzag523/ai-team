# Security planner — RECOVERY DELTA #11 — 2026-12-26T17:22Z (UTC+06 23:22)

Run `security-planner-20261226T1722Z` · job `dbe2208cb1af` (every 60m) · base main `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z) · CLAIM: none · READ-ONLY + this Hub comment + `docs/audit/` note; no source/test/coordination repo edits, no commits/push/PR/Issue/merge/close/label/claim/lock/worktree create/delete/force-push/direct main; no live/paid/Telegram/Termux/production/deploy; secrets synthetic/not printed.

**Status: REVIEW** — S-1 main fail-open (fix only in dirty branch, uncommitted/unpushed; independent review shows partial coverage), S-2 current residual reproduced, S-3 still unfixed, S-4 governance/ops, S-5 not reproducible (cooldown expired); 0 new secrets in main since #217; 0 new tickets/PRs/merges/closes.

## 1) Fresh state (17:15–17:25Z)

- `origin/main == local main == 26b2925` (#217, 15:11:40Z); 0 commits after; tag `v0.1.0` = `5b75ee9` is 1 commit behind.
- 0 open PR / 0 open Issue / 0 claims / 0 locks / 0 Proposed-Ready (fresh `gh`). Hub #45 is CLOSED (10:59:27Z) but accepts comments. Latest Hub: Chief-Planner Delta #27, 17:10Z (`8098820538`); no security update after Delta #10 (16:07Z).
- CI exact head 12/12 success; `coordination.validate` 0 errors / 8 warnings, exit 0; dirty focused 26 passed; clean full suite 1422/466 stands (#27/#10). `git diff --check` clean.
- Dirty branch `audit-p1-hardening-2026-12-26` @26b2925: 0 commits beyond main, not pushed, no PR/claim. 6 tracked files +96/−30 + untracked `tests/test_check_provider_cli.py`, `docs/audit/`, stray `17:00Z`. S-1 fix present; S-3/S-2 **not** addressed; other changes (`model_catalog.py` cost-class override, `smart_model_manager.py` optional `route_guard`, `llm_router.py` check-provider exit 1) are outside this security scope. Branch risk of loss — owner/branch-owner decision.
- Ops: `jobs.json` 10/10 enabled/scheduled/ok vs docs/Hub “paused” since 11:08:38Z (Execution-Planner #43) — operational anomaly, not a code defect. Docs/registry drift: `FINAL_STATUS` still `e4fb4c3`/1415/466 vs actual `26b2925`/1422/466; `STATUS.md`/`PR_INVENTORY.md` 25th 10:30Z; `state.json` 2026-12-25T04:26:40Z.

## 2) S-1 — supervisor crash reaping fail-open with unknown/mismatched leader identity (main)

**Main (still vulnerable):** `ai_team/supervisor.py:268–300` only forbids when `identity is not None and leader.starttime != identity`; with `identity=None` and a live leader it calls `_terminate_group(group)` and signals the recorded pgid. `_reap_crashed_group` (`:504–514`) passes `record.get("identity")` and discards the return value. Repro on clean main (from #10, SHA unchanged): live `sleep` child in a new session, `launcher._groups[child.pid]=os.getpgid(child.pid)`, `_reap_crashed_group({"pid": child.pid, "identity": None})` → child killed (`alive=False`). If the recorded PID was reused by a foreign process, that foreign group is signalled.

**Worktree fix:** `audit-p1-hardening-2026-12-26` adds `if identity is None or leader.starttime != identity: self._groups.pop(pid, None); return "forbidden"` and a regression test. Focused `tests/test_supervisor_crash_group.py`: 2 passed. The new test fails on clean main (mutation check) and passes 5/5 on HEAD; 38 related tests pass (`test_supervisor_crash_group`, `test_autonomy3_supervisor`, `test_supervisor_hung_orphan`, `test_process_reaper`, `test_hung_holder_reaper_182`). Full dirty suite (all uncommitted WIP) **1425 passed / 466 subtests** (standards subagent). The fix is real but **not proven on the production path** (see Spec below).

### Code review — two independent sub-agents (fixed point `origin/main` 26b2925; diff `git diff origin/main -- ai_team/supervisor.py tests/test_supervisor_crash_group.py`; uncommitted WIP; unrelated dirty files excluded)

**## Standards** (only `AGENTS.md` exists; no `CODING_STANDARDS.md`/`CONTRIBUTING.md`; AGENTS.md is governance, not style)

- Documented-standard breaches: **0**. The diff adds a discriminating test, changes no CLI/state schema, contains no secrets, and performs no commit/push/PR (AGENTS.md:16–28).
- Baseline smells (all judgement calls): Duplicated Code (low) — the “drop mapping and bail” pair repeats the pre-existing block at `:283–285`, though return values differ; Mysterious Name (low) — `identity` is a starttime token, not an identity object, and the name hides the comparison domain; Primitive Obsession (low) — `None` is used as a security-relevant “unknown” sentinel alongside a raw string; same three in the test (Duplicated Code in `finally` cleanup, Feature Envy (low/medium) — test reaches into private `_groups` with no public seam, Primitive Obsession (very low) — ad-hoc `None` sentinel). No instances of Shotgun Surgery, Divergent Change, Speculative Generality, Repeated Switches, Message Chains, Middle Man, Refused Bequest, Data Clumps.
- Non-smell risks (judgement): **silent forbidden** — `_reap_crashed_group` discards the return and always `forget` + `_record_crash`; a `forbidden` reap leaves the group dropped and the component restarted, with no event/notification or `intervention_required`; the orphan can keep the task lock (next dispatcher → `busy`/`intervention_required`). **Contract/compat risk** — `pid_identity`’s docstring says `None` means the platform cannot provide an identity and liveness falls back to `kill(pid,0)`; the new rule turns that into permanent “never reap”, so a platform/record without starttime leaks its group; legacy records lacking `identity` hit the same path. **Docstring drift** — the method docstring does not document the new unknown-identity fail-closed. **Divergence** — `process_reaper.reap_group(..., leader_identity=None)` still permits signalling (guard is `is not None and mismatch`), so the supervisor’s rule is stricter than the reaper primitive it mirrors.
- Test gaps: immediate `child.poll() is None` can miss a signal-only regression; does not assert `_groups` was popped; no integration through `_reap_crashed_group`; unused `tmp_path`; redundant local import.
- Tooling: full pytest, `health_check.py`, ad-hoc ruff pass; CI has no lint gate, so nothing was skipped as tooling-enforced except style.
- **One-line summary:** 0 documented-standard breaches; 6 judgement-call smells; 2 non-smell risks (silent forbidden; `pid_identity` None-contract conflict). Worst issue within Standards: the silent/discarded `forbidden` and the `None`-contract conflict — no hard rule breach.

**## Spec** (S-1: fail closed when the live leader’s recorded identity is `None` or starttime mismatches; signal only with positive match; do not regress legitimate reaping; cover the same class in `process_reaper.reap_tree` or report the residual gap; regression test must exercise the production path and be deterministic)

1. **Residual gap, not covered/reported (major):** `process_reaper.reap_tree` (`:246–275`) and `reap_process` (`:223–243`) skip the root reuse check when `expected_starttime is None`; `Dispatcher._terminate_child` (`:664–666`) passes `self._child_starttime`, which is set to `None` at `:659`/`:686` and can be `None` if `/proc/<pid>/stat` is unreadable (`starttime_of` at `:634`). Demonstrated: `reap_tree(live_pid, expected_starttime=None)` → `ReapOutcome("tree","terminated")` and kills the process; `Dispatcher._terminate_child()` with `_child_starttime=None` kills the live tree unattributed. The diff edits neither `process_reaper.py` nor `dispatcher.py` and reports no residual gap. This is the exact S-1 class, one level down.
2. **Test is method-in-isolation, not production (partial):** `tests/test_supervisor_crash_group.py:165–167` hand-injects `launcher._groups[child.pid]` and calls `reap_group_after_crash(child.pid, identity=None)` directly, bypassing `Supervisor._supervise` → `_reap_crashed_group` (`supervisor.py:504–515`) and the state record. Worse, the normal production loop treats `identity=None` as healthy via best-effort `process_matches` (`supervision.py:245–247`) in `_supervise` branch 2 (`:408–421`); probe: live leader + `identity=None` → `events=[]`, status stays `running`, child alive, guard never called. The reachable production case (record identity mismatching a live PID) was already `forbidden` before the fix. The new test targets a branch the normal loop may not reach; it is deterministic (5/5) but not production-path proof.
3. **“Drop the recorded group” not asserted (partial):** the test asserts `outcome == "forbidden"` and child alive, not `child.pid not in launcher._groups`. Implementation does pop (`:296`), so behavior is correct; coverage is partial.
4. **Mismatch branch untested/unchanged:** the old guard already returned `forbidden` on starttime mismatch; the diff adds no regression for it, though the spec says “None or mismatch”.
5. **Fail-closed outcome is discarded (design/observability):** `_reap_crashed_group` calls `reaper(pid, record.get("identity"))` and ignores the return (`:513`), then always `forget` + `_record_crash`. A `forbidden` reap is silent: no log/event/notification, group dropped, component restarts, orphan keeps the task lock (next dispatcher → `busy`/`intervention_required`). Fail-closed but unobservable; no public-path test can distinguish reaped from forbidden.
6. **Incomplete guard (design):** the code validates the leader but not its membership in the recorded group (`leader.pgrp != group` → forbidden), unlike `process_reaper.reap_group` (`:295–296`). Unreachable today (`DefaultLauncher.start` sets `_groups[pid] = os.getpgid(pid) = pid`; the test assumes equality), but a future `_groups` entry with a pgid ≠ leader pid could signal a group the live leader is not in.
7. **Known limitation (pre-existing):** `/proc/<pid>/stat` starttime is USER_HZ ticks (~10 ms); same-tick PID reuse could yield an equal starttime. “Positively matches” is not a strict uniqueness proof. Same limitation exists in `process_reaper`.
- Scope creep: none material (one guard hunk, no dispatcher/`process_reaper`/config edits, no unrelated behavior). Nits: unused `tmp_path`; redundant local import; docstring drift.
- **One-line summary:** 5 findings (1 major residual gap, 2 partial coverage, 1 design/observability, 1 incomplete guard) + 2 nits. Worst issue within Spec: the unreported `reap_tree(expected_starttime=None)` gap — same PID-reuse class, demonstrably reachable from `Dispatcher._terminate_child`, kills a live tree with no attribution.

### Research note (primary sources + isolated experiment)

`docs/audit/2026-12-26T1710-security-planner-pid-reuse.md` — cites `proc_pid_stat(5)`, `proc(5)` (`hidepid`), `pid_namespaces(7)`, `proc_sys_kernel(5)` (`pid_max`), `setpgid(2)`, `credentials(7)`, Linux v6.12 `include/linux/pid.h`, `kernel/pid.c`, `fs/proc/array.c`, `include/linux/sched.h`, `pidfd_open(2)`, plus a local experiment in an isolated user+PID namespace (40k PID churn, own children, cleaned up). Bottom line: `(pid, starttime)` is a strong practical identity within one boot/namespace but not strict (tick quantization, boot reset, namespace scope, `execve` preserves the task, unreadable `/proc`); with `expected_starttime=None`, `reap_tree`/`reap_process` treat any live PID as the target. Forced reuse experiment: old starttime → `forbidden`, target alive; `None` → `terminated`, target dead; unreadable stat → `already-dead | process is gone` (false dead; `already-dead` is in `SUCCESS_OUTCOMES`, so it can drive a wrong lease/lock release). Recommendation: `None` must be non-success/intervention_required, unreadable must be a distinct `unknown`, identity should be captured at spawn, pidfd preferred for the signal, and dead-leader group reaping needs member/freshness corroboration. This supports the Spec finding and the residual gap; it does not prove the real supervisor crash path (limitation stated in the note).

## 3) S-2 — residual redaction false negatives (current, reproduced 17:20Z)

`ai_team/secret_scan.contains_secret_like_text` / `ai_team/runtime_monitor.redact` with synthetic strings:

| input | detected | redacted |
|---|---|---|
| bare JWT `eyJ...` | **False** | JWT truncated (`eyJhbG...uvwx`) |
| `"api key: super secret value 4096"` (space in key) | **False** | unchanged |
| `"token " + 400 chars` | **False** | unchanged (truncated) |
| `"Bearer <JWT>"` | True | `[секрет скрыт]` |
| `sk-...` | True | `[секрет скрыт]` |

Same as #10; no fix commit. `SECRET_PATTERNS` (`secret_scan.py:14–31`) and `_ASSIGN_*` (`:55–70`) lack a JWT form, space-containing key names, and a bare token-after-keyword form. Recommend targeted patterns/tests with FP review; do not broaden blindly. Severity: low/medium (depends on sink/log context).

## 4) S-3 — llm_router final error leaks raw provider exception text (main and worktree, unfixed)

`llm_router.py:1749` `failures.append(f"{provider}: {exc}")` (also `:1619` `str(exc)[:160]`, `:1679` `{exc}`); `detail = "; ".join(failures[-6:])` at `:1876`; `raise RuntimeError("Все маршруты исчерпаны: " + detail)` at `:1887`. #205 fixed `router_request.py` only; this path remains. Main/worktree lines unchanged since #10 (`git diff 26b2925 -- llm_router.py` shows only the unrelated check-provider exit-1 hunk). Previous repro (ProviderError with `"api_key: super secret value"` → `RuntimeError` containing it) stands by SHA/line stability; not re-run this hour to avoid duplicating a confirmed reproduction. Severity: high, conditional on a provider/HTTP exception echoing a credential/header. Recommend redacting `failures` (or `_safe_exception_text`) before the join and adding a regression test; small, high-value fix.

## 5) S-4 — governance/operational (no code change)

- `ai_team/supervisor.py` / `ai_team/process_reaper.py` have **no owner row** in `OWNERSHIP.md`/`state.json` (only `ai_team/team_supervisor.py` → GPT-5). The S-1 fix is dirty/unpushed/at risk; the dirty diff is not one coherent fix (S-1 + model_catalog compat risk + smart_model_manager additive no-test + llm_router CLI). No PR/claim/lock; branch decision needed (land with owner row + full suite + PR vs discard).
- Docs/registry/cron drift (above); Hub closed while 10 jobs run; 14 worktrees/210 branches/stranded commits per #27. Operational risk, not a code defect. Recommend GPT-1/F-05 owner row when S-1 lands; reconcile cron pause/enabled; refresh registry/docs.

## 6) S-5 — suite hygiene (not currently reproducible)

`~/.local/state/ai-team/router-cooldowns.json` still has `openrouter/openrouter/free` (`failures:1`, `status:network`, `updated_at:16:06:23Z`, `retry_at:16:07:23Z`). The retry time expired at 17:21Z. The two previously order-dependent tests — `TestPlanning::test_max_attempts_cannot_exceed_candidates` and `TestExecution::test_transport_failure_falls_back_and_settles_with_attempts` — pass in 0.28s both with default/shared XDG and clean XDG. So the failure is **not reproducible now**; the stale entry expired. Root cause (the suite writes a cooldown into the shared XDG) remains; add to `FLAKE_LEDGER`/isolate XDG if it recurs. No full shared-XDG rerun (time); clean full 1422/466 stands.

## 7) Executed / not executed

Executed: fetch/SHA/ancestry; open PR/Issue/claim/lock inventory; Hub latest; S-2 probes; S-3 code path; S-1 focused test (2 passed), related 38, full dirty 1425/466 (standards subagent), clean-main mutation (new test fails), 38 related (spec subagent); independent code-review Standards/Spec sub-agents; research note + isolated PID experiment; cooldown/expiry check; two router tests shared/clean; `git diff --check` clean; status.

Not executed: source/test/coordination edits, commits/push/PR/Issue/merge/close/label/claim/lock/worktree create/delete/force-push/direct main; full shared-XDG suite; live/paid/Telegram/Termux/production/deploy; secrets not printed. 0 merge/commit/push/close/claim/lock/worktree/force-push/direct main.

## 8) Next / blockers

- Owner/GPT-2: decide S-1 branch (land with owner row + production-path test + `process_reaper` fix vs discard); S-3 small PR/claim; S-2 pattern decision; registry/docs refresh; cron pause/enabled; dirty branch disposition; F-05 owner row when S-1 lands.
- Recommended code changes (not made, RECOVERY): (a) `reap_tree`/`reap_process` require `expected_starttime` or map `None` to `intervention_required`/`forbidden`; distinguish unreadable/unknown from already-dead; (b) `_reap_crashed_group` surface `forbidden` instead of dropping silently; document `identity=None`; (c) align `process_reaper.reap_group` `None` semantics; (d) add a production-path test through `_supervise`/`_reap_crashed_group` and assert group drop; (e) redact `llm_router` failures; (f) add JWT/spaced-key/400-char-token patterns with FP tests; (g) owner rows for `supervisor.py`/`process_reaper.py`.
- Blockers: S-1 fix uncommitted/unpushed/at risk; no owner rows; production-path coverage gap; S-3/S-2 unfixed; docs/registry/cron drift.

**Status: REVIEW.**