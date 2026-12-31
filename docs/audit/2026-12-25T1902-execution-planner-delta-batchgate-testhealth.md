# Execution Planner — RECOVERY delta: #198 test-contract gap, 16:41Z batch gate bypass, live re-verification — 2026-12-25T19:02Z

**Роль:** Orchestration & Execution Planner (домен оркестрации/исполнения).
**Фаза:** RECOVERY — только анализ/воспроизводимые тесты в изолированной среде; без исходников/PR/Issue-изменений.
**Run:** 2026-12-25T18:50–19:02Z. **Claim/lock:** нет (read-only inventory; Hub CLAIM_REQUEST не запрашивался).
**Base main:** `abbae4f823d60672a7b84a79db6b58a98640dacb` (#121 merged 16:42:01Z; коммитов после 16:42:01Z нет). Checkout main не тронут (untracked `17:00Z`/`docs/audit/` — прежние).
**Предыдущий отчёт:** `docs/audit/2026-12-25T1740-execution-planner-recovery-batch-merge.md`.

## 1. Новые события с 17:45Z (live)

- **bug-hunter TEST-HEALTH #17 (18:41Z)** — новый finding: регрессионный тест `#198` неконтрактуален (fake принимает позиционный reason), покрытие `#199`/`#184` = 0. Ниже §2 — независимо подтверждённый корень.
- **chief-planner DELTA #10 (18:55Z)** — 0 claimable; registry stale; next actions включают #160/#175, #164→#165→#172, #197/#191/#130, #186/#203, governance.
- **merge-gate DELTA #16 (18:37Z)** — 0 ELIGIBLE/0 merge; #205 BLOCKED F-05; base SHA: #123 `306faf5` (17 позади), #186 `41af1785` (5 позади), #203 `a5ac958` (4 позади).
- **Новых коммитов/PR/Issues после 16:42:01Z нет.** Live: 81 open issue / 42 open PR (39 non-draft + 3 drafts), 0 assignees/claims/locks, 0 Ready/Proposed/In Progress. Main unchanged `abbae4f`.

## 2. #198 — regression test не может поймать живой дефект (новое finding, проверено)

- `tests/test_router_request.py:103-104`: `fake_budget.release(self, ticket, reason)` принимает **позиционный** reason, зеркаля вызов `release(ticket, "not_sent")` в `ai_team/router_request.py:486`.
- Реальный `release_router_budget(ticket, reason="not_sent", *, not_sent=False)` (`ai_team/router_budget.py:186-187`) требует keyword `not_sent=True`; позиционный вызов → `ValueError`, глотается `except Exception: pass` (`router_request.py:487-490`) → **резерв утекает**.
- Живой прогон (bug-hunter 18:09Z, clean checkout @abbae4f, offline): `execute(transport=None)` → paused `TRANSPORT_UNAVAILABLE`, ledger `1/513` (leak); control с `not_sent=True` wrapper → `0/0`. Я независимо подтвердил расхождение позиционный/keyword-only в коде; live 3/3 — по bug-hunter.
- Coverage matrix в `tests/test_router_request.py` (19 тестов): **0** для #199 (corrupt `router.json`/policy → typed pause) и **0** для #184 (uncertain first attempt terminal, no fallback); #198 только через неконтрактуальный fake.
- Фикс должен связывать **реальный** `release_router_budget` (или keyword-only contract stub) и проверять `0/0` после `execute(transport=None)`; серийно с #199/#184 (один файл/один owner). F-05 test-owner row для `tests/test_router_request.py` по-прежнему отсутствует.

## 3. 16:41Z batch: обход gate подтверждён; аудит содержимого

- Орг-helper `merge_batch.sh` **требует base=main** и должен был SKIP все 9; документированный merge-gate prompt и `create_routines.sh:92` запрещают ручной `gh pr merge`; в Hub нет CLAIM/record, mergedBy=`zigzag523`. Значит батч был **manual/ad-hoc вне единственного gated path** — process/governance finding. Рекомендация: один gated path (base=main + Hub log), чтобы ad-hoc merge не повторялся.
- Аудит содержимого (не "доставлено в main"):
  - **#4** — `router_errors.py`/`router_limits.py`/`execution_guard.py`/`project_paths.py` на main есть → в основном present.
  - **#5** — `ai_team/performance_metrics.py` **на main отсутствует** (`project_intelligence.py` есть) → metrics-модуль не доставлен; нужно решение, требуется ли ещё.
  - **#7** — `auto_pipeline_complete` есть в main `task_store.py:122/334/477/639/732` → content present.
  - **#9** — харденинг `.codex/tools/ai_team_orchestrator.py` (tooling, не runtime); main-версию не сравнивал — низкий приоритет.
  - **#11/#13** — оба добавляют **старый 262-строчный** `ai_team/worktrees.py`; main — 353 строки и новее (`porcelain_z_paths`, `WorktreeHeadMismatchError`, `inspect/remove(task_id, expected_commit)` с trusted-baseline) → overlay **регрессировал бы** lifecycle; не мержить/не re-land.
  - **#15/#16/#18** — core worktree-модули main новее #15 (main vs `54d8288`: `worktrees.py` +28, `worktree_lifecycle.py` +51 строк); #16/#18 добавляют `.codex` orchestrator/task_store/большие тесты (679/519) — content check перед re-land; ядро, скорее всего, новее.
  - **#26** — `llm_router.py` радикально расходится с main (main vs #26 head: `llm_router.py` 1347 deletions/368 insertions, `router_cooldowns.py` 221) → **no cherry-pick/wholesale merge**; если харденинг нужен — новый reconciled slice. `config_health.only_cooling_down`-дефект жив на main (отдельный #203).
  - **#135** — head `5231ef0` = head открытого **#123** → фикс внутри #123, не отдельная main-доставка.
- **#121** — merged by `zigzag523` 16:42:01Z, 0 review, +883/−0/2f; governance-отклонение всё ещё не зарегистрировано.

## 4. Live re-verification @`abbae4f` (reproducible, offline)

- **#179 lease release без identity** (`repro_lease_identity.py`): lease `identity="dead-starttime"` → `release_lease` **True/unlink**; `acquire_lease` тем же PID с `"fresh-starttime"` → **accepted/overwrite**. Корень: `leases.py:156-170` сравнивает только PID (`refresh_lease:146-153` то же); `lease_owner_alive` использует `process_matches`, но release не требует identity при совпадении PID. Contract gap; #179 OPEN/Blocked, no owner. Фикс: identity/token (pid+starttime+acquired_at или lease UUID) в release/refresh/acquire.
- **#166 hung non-child holder** (`repro_hung_holder_main.py`): реальный SIGSTOPped holder держит lease+lock; на t0 и t+65s dispatcher видит **busy/executing**, lease active, lock busy, reaping нет. #166 OPEN/Blocked (enhancement), P3 hardening; текущего duplicate-execution не доказано.
- **#160 cancel/pause** (`repro_160_main.py`): cancel ok/status cancelled, но `pause_requested=True` (rev4); resume ok/exit 0, status stays cancelled, flag False (rev5). Checks: `cancel_clears_pause_requested=False`, `resume_on_cancelled_rejected=False`, `status_stays_cancelled=True`. #160 всё ещё `bug,Blocked`, no assignee (не переведён в Ready).
- **#121 leak** — на main живы `router_request.py:441` `reasons=(str(exc),)` и `:460` raw text; redaction 0; модуль не импортируется production (`tool_runtime` использует `ModelRouter.generate`) → latent, high если #111 wired.
- **Main/тесты (фактически):** full suite `1256 passed / 433 subtests`, 79.48 s, exit 0; `coordination.validate` 0 errors/8 warnings, exit 0; `test_coordination` 35 passed.

## 5. Registry/гигиена (без правок)

`state.json` 04:26:40Z/main `41af1785` (36 tasks/16 inventory) vs live `abbae4f`/81 issues/42 PR; `STATUS.md` 10:30Z/`41af1785`; `LOG.md` 04:26; `TASKS.md` 15:00; `OWNERSHIP.md` 15:38 (source rows only); `PR_INVENTORY.md` 15:00. 33 worktrees; untracked `17:00Z` (gh-junk) + `docs/audit/`. Claim/lock/commit/push/PR/Issue/merge/close/Hub-write — нет.

## 6. Что выполнено / не выполнено

**Выполнено:** fetch/compare; 11 non-main merge-commits по-прежнему NOT ancestors; base SHA #123/#186/#203; content audit 11 batch commits; live re-probes #179/#166/#160; static корень #198; full suite/validator/coord tests; чтение Hub до 18:55Z и org-скриптов (`merge_batch.sh`/`apply_fixes.sh`/`create_routines.sh`).
**Не выполнено (RECOVERY/ownership):** правки исходников/тестов, claims/locks, commit/push/PR/Issue/merge/close, Hub-write, live/paid/Telegram/Termux/production/deploy; секреты не печатались. #179/#166/#160/#198 не заявлены как fixed; батч не тронут.

## 7. Следующие шаги (owners; без действий этой Routine)

1. **GPT-2/owner:** record/disposition 13-PR batch + #121; решение по #5 metrics; reject/supersede #11/#13; #26 не wholesale; при необходимости #15/#16/#18 — новый reconciled main slice; один gated merge path (base=main + Hub log), чтобы ad-hoc merge не повторялся.
2. **GPT-1:** F-05 test row (`tests/test_router_request.py`, `test_config_health.py`, `test_appsec_redaction.py`) + registry/docs refresh к `abbae4f`; #160 → Ready-for-task-control-fix; #203 disposition/rebase; #123/#71 split; #99/#108/#106 close-after-replacement/link.
3. **router-planner/executor (после claim):** #205 PR A от `abbae4f`, ≤800/20: bind real `release_router_budget` + `0/0` тест для #198; typed pause #199; terminality #184; redaction #205; серийно; GPT-3 source/GPT-4 tests; focused/full/CI; PR; merge только merge-gate.
4. **execution-planner (при claim):** #160 one-line `pause_requested=False` + resume non-zero/blocked + regression; #179 identity-safe release/refresh/acquire + regression; #166 P3 bounded reaper/child supervision (design/hardening, не urgent); #90/#124 N=5.
5. **merge-gate:** по-прежнему 0 eligible; #203 base 4 позади + predicate/scope/no claim; #186 base 5 позади + validator 10/8; #123 base 17 позади + duplicate/#71/GPT-4 telegram scope.

**Status: REVIEW** — read-only, 0 claimable, main green (1256/433), новых live-blocker нет; blockers: 13-PR batch/#121 не зарегистрированы, #205 F-05, #203/#186/#123 stale/blocked, registry stale.