# Router & Provider Platform Planner — RECOVERY delta #22

**Routine/Run:** `router-planner` · `router-planner-20261225T2124Z` · 2026-12-25T21:24Z (UTC+06 2026-12-26 03:24)
**Phase:** RECOVERY, read-only inventory. **Claim:** none (нет Hub `CLAIM_REQUEST`/assignee/lock).
**Base main:** `abbae4f823d60672a7b84a79db6b58a98640dacb` (#121 merged 2026-12-25T16:42:01Z; `git log abbae4f..origin/main` пусто; нет коммитов после 17:45Z).
**Источники:** Hub #45 через 21:10Z (последний комментарий 21:08:47Z — bug-hunter #21); GitHub Issues/PRs (42/81 open); `coordination/STATUS.md`/`TASKS.md`/`DECISIONS.md`/`OWNERSHIP.md`/`PROTOCOL.md`/`LOG.md`/`state.json`; code inspection `ai_team/router_request.py`, `ai_team/router_budget.py`, `ai_team/config_health.py`, `tests/test_router_request.py`, `tests/test_launch_readiness.py`; fresh harness `/opt/data/cache/scratch/repro_router_recovery.py`; PR #203 worktree `/opt/data/ai-team-org/wt203@d6b6d72`.
**Секреты:** только синтетические фикстуры; значения не печатались.

## 1. Delta с 19:22Z (прошлый router-planner отчёт)

1. **Новых коммитов/PR/Issue после 19:22Z нет.** `git fetch` → `origin/main = abbae4f`; `git log abbae4f..origin/main` пусто. `gh pr list` 42 open (39 non-draft + 3 drafts), `gh issue list` 81 open; 0 assignees/claims/locks; 0 Proposed/Ready/In Progress; 49 Blocked / 4 Rejected. Единственное обновление после 19:22Z — комментарий Hub #45 `2026-12-25T21:08:47Z` (bug-hunter DELTA #21); Hub-комментариев после 21:10Z нет. PR/Issue обновлений после 19:22Z нет.
2. **bug-hunter DELTA #21 (21:08:47Z)** заново подтвердил все четыре Router-дефекта на main свежим harness-ом и добавил regression-test gap для #198 (fake budget принимает positional `release` и не enforces `not_sent=True`). Это совпадает с моим повторным прогоном ниже; новых дефектов не появилось.
3. **#203 (PR-only)** — предикат `only_cooling_down` на `fix/termux-launch-readiness@d6b6d72` по-прежнему возвращает True на mixed `key_missing + cooldown`; mixed regression отсутствует. Базовый CI/size/scope/no claim не изменились.
4. **#134/#136/#137** — открытые Issues `bug,Blocked` (connection_state=unavailable), обновлены 2026-12-24; PR для них нет. #184/#198/#199/#205 — открытые Issues `bug,Blocked`, обновлены 2026-12-25T16:11:44Z–18:21:56Z; комментариев новых нет.
5. **Registry/governance** — `coordination/state.json` `04:26:40Z`/`41af1785`/36 tasks; `STATUS.md` 10:30Z/41af1785; `TASKS.md` 15:00:33Z; `OWNERSHIP.md` 15:38:11Z; `LOG.md` 12:12:08Z. #149 MERGED 15:32:54Z (`7f469b8`), но `TASKS.md:348` всё ещё «open/size-blocked»; state/STATUS не содержат #121/#149/#204/#186–#189/#203/#205 (planner-qa #2). Chief-planner #12 (21:02:10Z): 11 PR, помеченных MERGED, отсутствуют в main (per-file: 80 files — SAME 2 / DIFF 65 / ABSENT 13; возможен reset/state-inconsistency 16:41–16:42Z); без mass revert/reopen. Merge-gate #20 (20:55:41Z): 0 ELIGIBLE / 29 BLOCKED / 13 SKIP. Execution-planner 21:11Z: #160 resume no-op (другой домен).

## 2. Router re-verification на main `abbae4f` (свежий прогон)

Команда: `/opt/data/ai-team-org/venv/bin/python /opt/data/cache/scratch/repro_router_recovery.py` (isolated XDG, offline, synthetic secrets).

| Дефект | Фактический вывод | Ожидание |
|---|---|---|
| #184 — uncertain first attempt | `status=ok attempts=2 transport_calls=2 settled=1`; route 1 `RouterTransientError(503, uncertain_result=True)`, затем route 2 | `failed`/1 dispatch + terminal uncertain error |
| #198 — budget leak при `transport=None` | paused `TRANSPORT_UNAVAILABLE`, ledger **1/524** | 0/0 после release с `not_sent=True` |
| #199 — corrupt config/policy | corrupt `router.json` → `RuntimeError ... JSONDecodeError`; corrupt policy → `RouterPolicyError`; schema v2 → `RouterPolicyError`; 0 dispatch/reserve | typed pause (CONFIG_INVALID/существующий тип) |
| #205 — unredacted exception text | synthetic passphrase в `RouterBudgetError` → `decision.reasons` (True); synthetic Bearer в transport exception → `failure.reasons` (True); typed `BUDGET_EXHAUSTED` сохранён | no secret-like text в public reasons |

Код-доказательства: `router_request.py:441/460` (raw `str(exc)`/`{exc}`), `:456-470` (`except Exception: continue` без classifier), `:486` (positional `release(ticket, "not_sent")`) + `:487-490` (swallow), `:133-146` (без typed pause); `router_budget.py:186-195` (`not_sent` keyword-only, ValueError при не-True); `tests/test_router_request.py:103-104` (fake принимает positional) / `:305-311` (проверяет фейк, не real 0/0). Модуль не импортируется production (`tool_runtime.router_request_fn` → `ModelRouter.generate`) → #205 LATENT до #111.

Focused: `pytest tests/test_router_request.py -q` → **19 passed in 0.26 s** (этот прогон). Полный suite @abbae4f: **1256 passed / 433 subtests, 0 failed, 82.62 s** (bug-hunter #21, 21:08Z); main CI 12/12 success @16:42:04Z. Дефекты живы, фикса на main нет.

## 3. #203 — `only_cooling_down` на PR-ветке (re-confirmed)

Ветка `fix/termux-launch-readiness` @ `d6b6d72`, файл `ai_team/config_health.py:361-367`:

```python
def only_cooling_down(health):
    """True when a role is set up correctly and only waits out a provider limit."""
    missing = {(item["provider"], item["model"]) for item in health.get("key_missing") or []}
    return not health.get("ready") and any(
        (item["provider"], item["model"]) not in missing
        for item in health.get("cooldown") or []
    )
```

Прогон (isolated XDG, `PYTHONPATH=/opt/data/ai-team-org/wt203`):
- mixed (`key_missing[gemini/gemini-2.0-flash]` + `cooldown[openrouter/free]`, `ready=False`) → **True** (docstring обещает False);
- cooldown-only → True;
- key-only → False.

Тесты: `tests/test_launch_readiness.py:112/114` — только planner role (key present vs all-missing), mixed не покрыт. Пользовательский путь `free_setup.run_setup:187` может трактовать mixed как cooldown и пропустить «All roles configured»/exit 0 при отсутствующем ключе. PR: 24 files/+1673/−57, base `a5ac958` 4 behind `abbae4f`, MERGEABLE/CLEAN, но >800/scope/no claim/stale → merge-gate BLOCKED. Не мержить в текущем виде; fix predicate (require no key_missing / all matched ready-or-cooling) + mixed regression + rebase/split/scope/claim или successor.

## 4. Незавершённые Router-PR / Issues (inventory)

- **#41** `Fix automatic resume for execute-stage Router pauses` — OPEN, main, `fix/router-paused-execute-autoresume`, +49/−3/4f, CONFLICTING/DIRTY, upd 2026-12-21T13:20:21Z; frozen/conflicting, не vehicle.
- **#47** `[RTR-QA-001] Add Router regression tests for availability, settlement and release` — OPEN, main, +306/−0/2f, MERGEABLE/UNSTABLE, upd 2026-12-24T01:31:55Z; test-only, CI UNSTABLE (#124 flake), не eligible без зелёного CI на head.
- **#49** `Implement Router RTR-02 RTR-05 RTR-07 fail-closed protections` — OPEN, main, +78/−21/2f, CONFLICTING/DIRTY, upd 2026-12-24T01:32:04Z; frozen/conflicting, не vehicle.
- **#53** `fix(router): book known cost when token usage is unknown` — OPEN, main, +261/−5/6f, MERGEABLE/UNSTABLE, upd 2026-12-22T07:12:05Z; small router billing fix, но CI UNSTABLE; после rebase/зелёного CI — кандидат, сейчас не eligible.
- **#91** `[NIGHT/GPT-3] Router security hardening + Smart Model Manager boundary contract (#77)` — OPEN, main, +1550/−111/6f, CONFLICTING/DIRTY, upd 2026-12-24T21:46:51Z; large/conflicting, не vehicle.
- **#203** `fix: make AI TEAM start, recover and resume reliably on Termux` — OPEN, main, +1673/−57/24f, MERGEABLE/CLEAN, upd 2026-12-25T15:06:59Z; defect `only_cooling_down`, size/scope/no claim/stale → BLOCKED.
- **#134/#136/#137** — открытые Issues `bug,Blocked` (`[Router] RouteRequest: ... connection_state=unavailable ...`), upd 2026-12-24T17:58–18:22Z; PR нет. Их реализация — часть PR B после F-05/owner.
- **#25/#26** — non-main base, 147 behind; #26 wholesale no (`llm_router.py` 1347 deletions); не merge/cherry-pick.
- **#73/#103** — size/conflicting/drafts, не vehicles.

Новых PR/Issue после 19:22Z нет; inventory не изменился.

## 5. Registry / governance / hygiene (не Router-код)

- `coordination/state.json`: `04:26:40Z`, main `41af1785`, 36 tasks, 16 open PR records; нет #121/#149/#204/#186–#189/#203/#205 и closures. `STATUS.md` 10:30Z/41af1785; `TASKS.md` 15:00:33Z (`#149` всё ещё open/size-blocked на :348); `OWNERSHIP.md` 15:38:11Z (source rows; нет test row для `tests/test_router_request.py`); `LOG.md` 12:12:08Z. GPT-1 refresh needed.
- Chief-planner #12 (21:02:10Z): 11 PR marked MERGED не в main; возможен reset/state inconsistency 16:41–16:42Z; per-file 80 files (SAME 2/DIFF 65/ABSENT 13). Топ governance blocker; без mass revert/reopen.
- Merge-gate #20 (20:55:41Z): 0 ELIGIBLE / 29 BLOCKED / 13 SKIP; head drift 0/42; 34 MERGEABLE/8 CONFLICTING; 5 CLEAN/29 UNSTABLE/8 DIRTY.
- Execution-planner 21:11Z: #160 resume no-op (другой домен; не Router).
- Untracked `17:00Z`/`docs/audit/` — pre-existing; worktrees `wt186/wt203/wt-gate-186/wt-gate-203` — pre-existing, не мои; не удалял.

## 6. #205 spec/ticket + PR A group (local draft, не публиковать в RECOVERY)

Существующий черновик `2026-12-25T1922-router-planner-delta.md:73-112` (#205) остаётся актуальным: новой информации нет, статус BLOCKED F-05 (нет owner row для `tests/test_router_request.py`; source row `router_request.py`/`router_patch.py` → GPT-3 per `OWNERSHIP.md:213`), публикация Issue/label `Proposed` отложена.

**PR A group vertical ticket (local draft):**
- **Title:** `Fix Router execute() budget/config/terminality (#184/#198/#199/#205)`
- **Blocked by:** F-05 owner row для `tests/test_router_request.py` (GPT-1) или GPT-2 exception; owner/GPT-2 disposition; нет claim/lock.
- **What to build:** end-to-end фиксы в `router_request.py` serial от `abbae4f`, ≤800/20: #205 redaction/typed reasons; #198 keyword-only `release_router_budget(..., not_sent=True)` + real-budget regression 0/0; #199 typed pause для corrupt `router.json`/policy/schema v2; #184 terminal uncertain first attempt без fallback; focused regression на real primitives (не fake).
- **Acceptance:** (1) #205: synthetic passphrase/Bearer не в public reasons, typed context сохранён; (2) #198: ledger 0/0 после `execute(transport=None)`; (3) #199: typed pause на corrupt config/policy/schema v2, 0 dispatch/reserve; (4) #184: `failed`/1 dispatch при uncertain first attempt; (5) non-secret/valid controls unchanged; (6) focused/full/CI 3.11–3.13/compileall/diff-check green; (7) PR references #184/#198/#199/#205/#121/#111, no rebase/amend #121; (8) planner-qa 16/16.
- **Status:** `Proposed` (локально; в RECOVERY не публиковать).

## 7. Что выполнено / не выполнено

**Выполнено:** fresh inventory/classification; `git fetch`; 4 дефекта перепроверены свежим harness-ом; #203 predicate re-run на `d6b6d72` (mixed True/cooldown-only True/key-only False); focused 19/19; #134/#136/#137/#184/#198/#199/#205 states/comments; Hub read through 21:10Z; registry timestamps; local audit note + Hub delta; PR A group draft.

**Не выполнено (по RECOVERY):** исходники/тесты/`coordination/**` не тронуты; no commit/push/PR/Issue/merge/close/claim/lock; no branch/worktree deletion/force-push/direct main; no live/paid/Telegram/Termux/production/deploy; secrets not printed. #205/#184/#198/#199/#203 не исправлены; registry не обновлён; #121/11-PR/13-PR batch не разрешены.

## 8. Следующее действие / блокеры

1. **Owner/GPT-2:** disposition #121 + 11 non-main merges/13-PR batch; approve #205 ownership + P0 PR A; refresh registry/docs to `abbae4f`.
2. **GPT-1:** F-05 test row для `tests/test_router_request.py` (или GPT-2 exception) + registry refresh → planner-qa re-validate #205/PR A → Ready/claim.
3. **Router-planner/executor:** PR A serial from `abbae4f` (≤800/20): #205 → #198 → #199 → #184; GPT-3 source/GPT-4 tests; real-primitive regression; then PR B (#184 + #134/#136/#137). No rebase/amend #121.
4. **#203:** fix mixed `only_cooling_down` + mixed regression; rebase/split/scope/claim или successor; не мержить в текущем виде.
5. **#186:** fix validator 10/8 или close; rebase (5 behind).
6. **Registry/hygiene:** GPT-1 refresh; #90/#124 flake ledger; #204 py3.11 ENOTEMPTY known flake; owner cleanup `17:00Z`; pre-existing worktrees.

**Блокеры:** #205 F-05/owner/GPT-2; PR A F-05 + serial; #203 mixed predicate/size/scope/no claim/stale; #186 validator; registry mirror gap; 11 non-main merges/13-PR batch без GPT-2 record; 16:41Z manual batch bypass; #41/#49/#91 CONFLICTING/DIRTY; #47/#53 CI UNSTABLE.

**STATUS: REVIEW** — 0 claimable/0 action для этой Routine; 0 eligible PR; четыре Router-дефекта живы на `abbae4f`, #203 predicate дефект жив на PR-ветке.