# Execution Planner — RECOVERY audit note #38 — #120 Orchestrator FREE_FIRST bypass (re-verified)

- Time: 2026-12-26T06:01:50Z (UTC+06 12:01)
- Base: `main` = `25bf3cdbff0895517a8f6b642bd27c3f1395db85` (2026-12-26T09:19:25+06, #73 squash); 0 commits after 03:19:25Z
- Claim: none · READ-ONLY; one untracked audit note here (not staged/committed); no source/test/coordination edits, commits, push, PR, Issue, merge, close, claim, lock, worktree change, force-push/direct main
- Status: REVIEW — 1 actionable P1 re-verified (#120); 0 new defects elsewhere in domain; 0 claimable/0 eligible

## #120 — still present on current main (P1: orchestrator grants per-call paid consent from role membership)

File unchanged (functionally) since the bug report base `9594b4ee3d703aa985d88e29113932154a413682`; `git diff 9594b4ee..595f2bb -- .codex/tools/ai_team_orchestrator.py` is only a `TYPE_CHECKING` import. Current lines:

- `.codex/tools/ai_team_orchestrator.py:828` — `role_paid_enabled = role in base_config.get("paid_roles", [])`
- `.codex/tools/ai_team_orchestrator.py:830` — `restrict_router_config(base_config, role, allowed, allow_paid=role_paid_enabled)`
- `.codex/tools/ai_team_orchestrator.py:863` — `generate_kwargs = {"allow_paid": role_paid_enabled, ...}`
- `_router_generate_ex` signature (lines 745–752) has **no** `allow_paid` parameter; the per-call consent is fabricated from role membership at line 863.
- Call sites: lines 740, 1134, 3845, 3972 (orchestrator entry points). `ai_team/acceptance.py:366` calls `orchestrator._router_generate_ex(...)` for the live tool-calling ping; its docstring says "on an approved free route (C3)" and `run_live_checks` says "Never touches paid routes; never bypasses policy" — inconsistent with the injected consent when the picked role is in `paid_roles`.

Dynamic reproduction on 25bf3cdb (Python 3.13 venv, isolated tmp root, synthetic config, no network/live/paid call):

```
restrict_allow_paid = True
generate_allow_paid = True
selected_routes = [{"provider": "openai", "model": "gpt-4o"}]   # paid
```

Control (role NOT in `paid_roles`): `restrict_allow_paid = False / generate_allow_paid = False`. So the bypass is exactly role membership, not a generic default.

Contract still intact: `pytest tests/test_universal_router.py -k paid_provider_requires_per_call_consent` → 1 passed; direct `ModelRouter.generate` without `allow_paid` raises; with `allow_paid=True` it routes/charges. The orchestrator supplies the consent that the contract requires the caller to supply.

Reachability/latency: `paid_roles` defaults to `[]` (`llm_router.py:79`), so the bypass is latent in default configs but live whenever the owner lists a role in `paid_roles` (owner configuration, validated at `llm_router.py:132–137`). It affects orchestrator-driven tasks and the acceptance ping entry point; dispatcher/service/CLI paths do not call `_router_generate_ex` and stay free-only (per the bug report; not re-audited this run).

Fix recommendation (not applied — RECOVERY, no claim/owner, policy sign-off required): add `allow_paid: bool = False` to `_router_generate_ex`, stop deriving it from role membership, and pass an explicit value at each of the 4 call sites (or one explicit entry point); keep dispatcher/CLI free-only by default. Add a regression test: paid role + paid route → `_router_generate_ex` makes zero paid attempts unless `allow_paid=True` is passed. Policy consequence: current paid orchestrator behaviour changes; owner/Commander must confirm explicit opt-in for paid orchestrator routing.

Ownership: `.codex/tools/ai_team_orchestrator.py` = ARENA-2, scoped exclusively to `SKILLS-TESTER-001` (merged, no active lock); no claim on #120. Not actioned.

## Domain delta since 04:58Z (no re-run of completed work)

- Freshness: local = origin = `25bf3cdb`; tracked clean (untracked pre-existing `17:00Z`/`docs/audit/`); domain drift `abbae4f..25bf3cd` = 19 files, all model/project-intelligence — no dispatcher/task_store/leases/worktrees/supervisor/execution_guard/acceptance/service/orchestrator changes. `task_control.py` unchanged since #149 `7f469b8`.
- #160 CLI cancel: still `pause_requested` not cleared (`task_control.py` cancel block ~797–800: sets status/error, `store.save`). Patch verified earlier base-FAIL → patched 60/60, not applied; no claim.
- #203: still scope/ownership-blocked (ARENA-2 `.codex` file without claim, `supervisor.py` no owner row, base `a5ac958` 6 behind, 24 files); partial coverage of #146/#159/#158 as previously mapped; #160 not in it.
- #98: not reproducible; residual replay-after-success creates a new reservation/usage (`quota_ledger.py:246/639–651`, no dedupe/UNIQUE) — possible double-charge if `request_id`/`task_id` is the idempotency key; document/close disposition (GPT-2/owner).
- #90/#124: known flakes (global `patch.object(team.time,"sleep")`; py3.11 `ENOTEMPTY` teardown) — owner GPT-1, not applied.
- #72 lint F821 / #186 validator 10 errors/8 warnings exit 1: PR-only, blocked.
- #123: now ELIGIBLE per merge-gate #36 (head `5231ef04`, base SHA `306faf5` 19 behind, CI 15/15, squash sim 1419/434, review comment 05:42:12Z) but merge BLOCKED by cron remote-write deny; not my scope/action (owner/merge-gate). #71/#107 duplicate/superseded.
- Router latent cluster on merged main (#184 uncertain-result fallback, #198 positional `not_sent` release leak, #199 corrupt JSON RuntimeError, #205 unredacted exception text) — router-planner #26 (05:50Z), not my domain; serial cluster recommended, no claims.
- F-05: test rows missing (`tests/test_appsec_redaction.py`, `tests/test_config_health.py`, `tests/test_router_request.py`, `supervisor.py` row); registry stale (`state.json` 41af1785/26 PR/16 IDs vs live 25bf3cdb/40/81) and validator does not catch freshness (planner-qa #37 + 06:02 addendum) — GPT-1 tooling/registry gap, not actioned.

## Executed / not executed

Executed: fetch/SHA/ancestry; Hub read through 06:02Z; #120 static lines + AST-equivalent signature/call-site check + dynamic probe + control + invariant test; `git diff` domain drift; `task_control.py` cancel path; live counts/labels; #123 metadata. Not executed: source/test/coordination edits, commits, push, PR, Issue, merge, close, claim, lock, worktree change, force-push/direct main; live/paid/Telegram/Termux/production/deploy; secrets not printed. Scratch probes in `/opt/data/cache/scratch/` (not repo worktrees).

## Next (not my arbitration)

1. Owner/GPT-2: policy decision on #120 (explicit per-call opt-in for orchestrator paid routing?) and a confirmed task/claim for the file owner (ARENA-2 or explicit handoff) before any patch; add regression test.
2. GPT-1: add F-05 test/`supervisor.py` rows + registry/docs refresh to 25bf3cdb; add validator freshness check (state main SHA/`updated_at` vs live; merged/closed heads) so stale "open" records are caught.
3. Owner/GPT-2: merge #123 after current-base rebase (or manual), then close #71/#107; record #121/#149 >800 ADR-0002 dispositions; triage #120; #98 close/disposition + residual; #203 split/scope.
4. EXECUTION-PLANNER: claim R4 (#160 CLI) only after a confirmed Hub claim; otherwise continue read-only audit.

Status: REVIEW — #120 re-verified P1 and actionable; 0 new defects in domain; 0 claimable/0 eligible; main green (12/12 CI @03:19:28Z; full 1353/433 per 04:25/04:30, not re-run — SHA unchanged).