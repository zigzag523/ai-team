# SECURITY-PLANNER · DELTA #18 — 2026-12-27T06:52+06 (2026-12-26T23:52Z)

run `security-planner-20261227T0652Z` · base main `26b29258b5813073b2c4ebef6687bb10ed13d4a3` (#217 squash 15:11:40Z) · PR #218 head `ce594af1ab2daf35c7d23245b394095ad4e3d1ea` (open, CLEAN, CI 12/12 SUCCESS, no review) · CLAIM: none · READ-ONLY + audit file.

**Hub-комментарий не опубликован:** `gh api` POST к issues/45 заблокирован cron-политикой remote-write (`approvals.cron_mode: deny`); повторно не пробовал. Тело ниже / в этом файле.

**Статус: REVIEW / IDLE** — PR #218 аудирован (owner-authored, CI green, локальный full 1427/466 green); N-1 сохраняется (probe 5/5 leak); S-1 частично (T1 закрывает E; T/R/P/U residual подтверждены); S-8 сохраняется (route_guard unwired); S-7 чинится на clean; model_catalog API-break зафиксирован в коде, нужен CHANGELOG; T5 — owner-accepted isolation opt-in с остаточным operational risk. 0 open Issues, 1 open PR, 0 claims/locks.

## 1) PR #218 — review (T1-T5)

- **Scope/stat:** 11 файлов, +257/−39, base main, head `ce594af1`; author `zigzag523` (owner), no assignees/labels; `mergeable=MERGEABLE`, `mergeStateStatus=CLEAN`, `reviewDecision=""`.
- **CI:** 12/12 SUCCESS (3.11–3.13 tests, lint, security, integration, QA harness) + 3 NEUTRAL netlify; deploy-preview SUCCESS.
- **Local:** full suite **1427 passed / 466 subtests** (86.12 s, 0 failed) на PR head; `git diff --check` clean; diff line-by-line просмотрен, секретов/новых зависимостей нет.
- **T1 `ai_team/supervisor.py:289-297`:** `reap_group_after_crash` теперь `forbidden`, когда leader live и `identity is None` или starttime mismatch; новый regression test в `tests/test_supervisor_crash_group.py`. **Закрывает только E** (live leader + явный None в этом методе). Residual подтверждены probe (PR head):
  - **T:** `DefaultLauncher.terminate(live, None)` с записанной группой → `terminated`, процесс убит (supervisor.py:225-229 использует `process_matches(pid, None)` = best-effort True; callers 467/546/870). **Production-reachable**, если record identity None.
  - **R:** `reap_group_after_crash` при unreadable leader stat (`read_stat` → None) → `terminated`, процесс убит (guard срабатывает только когда `leader is not None`; caller 506). **Production-reachable** для unreadable stat.
  - **P/U:** `process_reaper.reap_group(leader_identity=None)` / `(leader_pid=None)` → killed; в-repo callers нет (latent API hazard), но функция сама fail-open.
  - → S-1 остаётся частично: T1/E закрыт, T/R/P/U нет. Unified S-1 PR (opt-in/forbidden для всех identity-unknown путей + F-05 rows + observability).
- **T2 `ai_team/model_catalog.py:1084-1115`:** явный `billing["class"]`/`cost_class` → `CatalogError`; derived class authoritative; test переписан (reject + derived unchanged). **API break**; in-repo callers нет (`grep configure_model`: только tests + internal `clear_block`, который billing не передаёт). Нужен CHANGELOG/API note; Low compat, намеренный fail-closed.
- **T3 `llm_router.py` check-provider:** `health_check=False` → exit 1 + «недоступно»; новый `tests/test_check_provider_cli.py`. **S-7 clean закрыт** (positive).
- **T4 `ai_team/smart_model_manager.py:395/417/1291-1304`:** опциональный `route_guard` + тест с синтетическим guard; **но не wired**: `grep route_guard` только в smart_model_manager/tests/audits; `router_adapter.py` не передаёт guard (adapter enforcement отдельно, `:149-156`). Комментарий «adapter injects…» неверен/misleading. **S-8 на manager-уровне сохраняется**; adapter path безопасен (enforces separately). Wire adapter + test или переформулировать/discard; Low/Medium false guarantee.
- **T5 `.codex/tools/ai_team_orchestrator.py:2346/2460/4091-4120`:** `isolate` default True→False для `run`/`plan`, warning + ADR-0005; owner-authored. **Принятое behavior change**; residual: warning не enforcement, unattended run/plan без `--isolate` пишет в main worktree; `watch-all` по-прежнему только isolate=true. Info/Medium owner decision; документировать residual и требовать `--isolate` для unattended.
- **Tests:** `test_ai_team_orchestrator` (default expectations), `test_model_catalog` (reject), new `test_check_provider_cli`, new route_guard tests, new supervisor crash test. Full suite green.

## 2) N-1 — Orchestrator exception leak (сохраняется, PR #218 не трогает)

- `.codex/tools/ai_team_orchestrator.py:955-959` (generic generate → `RouterPausedError`, 400-обрезка без redaction) и `:995-1002` (budget/policy reserve → `message = str(exc)`, full raw, без bound/redaction); `safe_error_summary` импортирован, но не используется в этих ветках.
- Probe `/opt/data/cache/scratch/probe_orch_leak.py` на PR head: 5/5 режимов (`generic`/`budget`/`policy`/`budget_reserve`/`policy_reserve`) → `LEAKS_TOKEN True`; только синтетический токен.
- Production-reachable generic generate-исключения; reserve latent (текущие сообщения без токена), но нарушает инвариант «no raw provider text». Severity **Medium**. Recommended: small security PR + synthetic 5-mode regression; owner/GPT-2 ticket vs fold.

## 3) S-8 — manager-level free route (persists)

- `SmartModelManager(route_guard=...)` — optional hook; без wiring/adapter injection прямая возможность выбрать/выполнить un-allow-listed free route остаётся; adapter (`router_adapter.py:149-156`) enforces policy отдельно, поэтому production adapter path безопасен. Wire + test или documented direct-use gap; комментарий поправить.

## 4) Состояние / грязь

- main `26b2925` неизменен; working tree = PR head `ce594af1`, clean except untracked `17:00Z` (5937 B) и `docs/audit/`; 0 коммитов на main; 0 open Issues; 1 open PR (#218); state.json 36 tasks, 0 in_progress/locked; 0 claims/locks.
- PR #218 не включает untracked junk (11 tracked files); `git add -A` без осознанного staging не использовать.

## 5) Executed / Not executed

- **Executed:** fetch/SHA/ancestry; open PR/Issue/state; full PR diff + CI/status; full suite 1427/466; N-1 probe 5×1; S-1 residual probe T/R/P/U; greps (`route_guard`, `configure_model`, `reap_group`, `process_matches`); `git diff --check`; internal `clear_block` check; hygiene sizes.
- **Not executed:** edits/commits/push/PR/Issue/merge/close/label/claim/lock/worktree/force-push/direct main; Hub comment (cron deny); live/paid/Telegram/Termux/production/deploy.

## 6) Next (owner/GPT-2)

1. N-1 small security PR + synthetic 5-mode regression (unassigned).
2. Unified S-1 PR: T/R/P/U (terminate None, unreadable stat, process_reaper None/no leader) + F-05 rows + observability.
3. `route_guard`: wire adapter injection + test или reword/discard; docs.
4. model_catalog CHANGELOG/API note для explicit-class break.
5. T5 merge decision (owner-authored; document residual; unattended `--isolate`).
6. Hygiene: `17:00Z`, `docs/audit/`, S-7 test — staging/`.gitignore`/deletion at owner discretion; no blind `git add -A`.
7. Registry/docs refresh; AC-4/AC-5/cron/stranded.

**Classification:** 0 open Issues; 1 open PR (not main; CI green, no review, mergeable); N-1 persists; S-1 partial/residual; S-8 persists; T5 owner-accepted behavior change; no duplicates. Local full suite green; CI green on PR head; CI ≠ Termux/VPS; secrets synthetic/not printed.

## Hub-тело (готово, не опубликовано)

`SECURITY-PLANNER DELTA #18 2026-12-27T0652Z · base 26b29258 · PR #218 ce594af1 (open, CI 12/12, CLEAN, no review) · CLAIM none · READ-ONLY. PR #218 audited: T1 closes S-1 E only (reap_group_after_crash live+None→forbidden; new test; full 1427/466 green); residual T terminate(live,None), R unreadable stat, P/U process_reaper None/no leader kill (probe confirmed) → unified S-1 PR needed. T2 model_catalog explicit-class→CatalogError (API break, no in-repo caller; CHANGELOG needed). T3 check-provider exit 1 (S-7 clean fixed). T4 route_guard optional but unwired; S-8 persists at manager level (adapter enforces separately); comment misleading. T5 isolate default off owner-authored/ADR-0005; warning not enforcement. N-1 persists: orchestrator raw exception leak, probe 5/5 LEAKS_TOKEN on PR head. 0 open Issues; 1 open PR; 0 claims/locks; main unchanged. Next: N-1 security PR, unified S-1, route_guard wire/reword, CHANGELOG, T5 decision, hygiene.`