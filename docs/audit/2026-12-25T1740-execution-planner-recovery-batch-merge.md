# Execution Planner — RECOVERY: 16:41Z batch-merge into stale bases, main `abbae4f`, #179/#166 repro — 2026-12-25T17:40Z (23:40+06)

**Роль:** Orchestration & Execution Planner (домен оркестрации/исполнения).
**Фаза:** RECOVERY — только анализ/воспроизводимые тесты в изолированной среде; без исходников/PR/Issue-изменений.
**Run:** 2026-12-25T17:30–17:45Z. **Claim/lock:** нет (read-only inventory; Hub CLAIM_REQUEST не запрашивался).
**Base main:** `abbae4f823d60672a7b84a79db6b58a98640dacb` (#121 merged 16:42:01Z, +883/−0/2f `ai_team/router_request.py`/`tests/test_router_request.py`, base main, ancestor YES). Локальный checkout — main, не тронут.
**Предыдущий отчёт:** `docs/audit/2026-12-25T1635-execution-planner-fresh-prs-main.md` (base `18788c6`).

## 1. Что изменилось с 16:35Z

- **#121 merged 16:42:01Z** as `abbae4f` (router Request plan/execute slice 1 for #111; base main). Main advanced `18788c6` → `abbae4f`; `ai_team/**` unchanged since 02:09Z except this router slice.
- **Новый governance-инцидент 16:41Z:** 9 PR merged by `zigzag523` into **stale base branches**, none in main (таблица §3). Ранее 15:32Z: #13 и #135 тоже merged into stale bases. Main не изменился этими мёржами.
- **#123/#107/#203** без изменений: #123 @`5231ef04`, #107 @`66f35a69`, #203 @`d6b6d726`.
- **#149/#202/#204/#190** уже merged в main до этого отчёта; #171 closed.

## 2. Main / тесты (фактически выполнено)

`/opt/data/ai-team-org/venv/bin/python -m pytest -q` на `abbae4f`, 5 полных прогонов:

| Run | Итог | Провал |
|---|---|---|
| 1 | 1 failed, 1255 passed, 433 subtests | `test_sync_recovery.py::PaidSwitchProtectionTests::test_free_route_decision_drops_every_non_policy_pair` + `OSError: [Errno 39] Directory not empty: .../state` в `shutil.rmtree` |
| 2 | **1256 passed, 433 subtests** (81.23 s) | — |
| 3 | 1 failed, 1255 passed, 433 subtests | `test_sync_recovery.py::DistributedKeySourceFixesTests::test_sync_refuses_missing_policy_and_keeps_router_json` + тот же `ENOTEMPTY` teardown |
| 4 | **1256 passed, 433 subtests** (83.36 s) | — |
| 5 | 1 failed, 1256 passed, 432 subtests | `test_ai_team_orchestrator.py::test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` (`SUBFAILED(stage='review')`, `sleep` called 1×/7×) |

- Тест watch-цикла **изолированно** fails 4/5 (iso runs 1–5: 4F/1P), с экспоненциальным backoff `sleep(0.001→0.002→0.004→0.008→0.016→0.032→0.05)`; instrumented copy в scratch проходит 10/10, поэтому триггер timing/mock-sensitive, а не доказанный продуктовый дефект. Это известный семейство flaky `#90/#124`; `tests/test_sync_recovery.py` alone — 35 passed/4 subtests.
- Вывод: main **зелёный по продуктовым тестам**, но unfiltered full suite нестабилен (2/5 green); для merge-gate требуется N=5/flaky-triage и teardown/mock isolation. Не объявлять продуктовую регрессию по этим прогонам.

## 3. Governance-инцидент: 11 PR MERGED, но ни один не в main

`git merge-base --is-ancestor <mergeCommit> origin/main` = **NO для всех**. Все base-ветки также не содержат main (`main_NOT_ancestor`). Main остаётся `abbae4f`; батч не коснулся main.

| PR | Base (не main) | Merge commit | Время (UTC) | В main? |
|---|---|---|---|---|
| #4 | `feat/model-management-safety` | `9e0930b` | 16:41:09 | NO |
| #5 | `perf/incremental-project-index` | `803dc46` | 16:41:14 | NO |
| #7 | `feat/continuous-task-dispatcher` | `e16fc37` | 16:41:20 | NO |
| #9 | `fix/strict-review-verdict` | `1766da4` | 16:41:27 | NO |
| #11 | `fix/plan-baseline-staleness` | `6df5c1b` | 16:41:33 | NO |
| #15 | `feat/isolated-worktree-execution` | `54d8288` | 16:41:40 | NO |
| #16 | `feat/isolated-worktree-execution` | `43089b6` | 16:41:45 | NO |
| #18 | `feat/worktree-task-binding-recovery` | `ceb267f` | 16:41:50 | NO |
| #26 | `integration/validate-pr23-pr24` | `e2d59fd` | 16:41:55 | NO |
| #13 | `fix/resume-execution-snapshot` | `eecdf9d` | 15:32:42 | NO |
| #135 | `executor-2/e2-2026-12-24-06-a` | `5231ef0` | 15:32:48 | NO |

Все — mergedBy `zigzag523` (owner). Это массовый мёрж в не-main base: либо намеренное close-as-superseded, либо баг merge-gate/проверки `base=main`. В обоих случаях **нельзя считать эти PR доставленными в main**; #26 (router policy/budget) теперь закрыт в старом `integration/validate-pr23-pr24` (147 коммитов позади main), #135 — QA-71-01-фикс, включённый в head #123, #13/#11/#15/#16/#18 — worktree/execution-изменения только в stale-ветках. Main's `worktrees.py` — из старых `accf81c`/`1cb764f`, не из батча.

### 3.1 Correction по #11 (важно)

#11's `ai_team/worktrees.py` — **старая 262-строчная копия**; main — 353 строк и строго новее: main добавляет `porcelain_z_paths`, `WorktreeHeadMismatchError`, `_write_metadata` helper и `inspect/remove(task_id, expected_commit)` с trusted-baseline проверками. Overlay #11 на main **регрессировал бы** lifecycle; quota-часть дублирует main (`quota_paused/router_paused` + `after_paths`/`after_hashes`). Не мержить #11 в main; worktree-примитив устарел относительно main'овского менеджера. #11/#13/#15/#16/#18 — только stale-branch records.

## 4. Воспроизводимые дефекты (изолированно, offline)

### 4.1 #179 — lease release без identity
`/opt/data/cache/scratch/repro_lease_identity.py` на main `abbae4f`:
- lease `pid=os.getpid()`, `identity="dead-starttime"` → `release_lease` возвращает **True/unlink**;
- `acquire_lease` с тем же PID и `identity="fresh-starttime"` → **accepted/overwrite**.

`release_lease`/`refresh_lease` сравнивают только PID, а не pid+starttime+acquired_at. #179 (OPEN/Blocked, no owner) — contract gap; прямого double-execution не доказано (живой владелец не может совпасть по PID), но identity-safe release не enforced.

### 4.2 #166 — hung non-child holder не reaping
`/opt/data/cache/scratch/repro_hung_holder_main.py` + isolated clone `audit-clean` @`abbae4f`: реальный SIGSTOPped holder держит lease+lock. На t0 и t+65s `Dispatcher._handle_active_stage` видит **busy/executing**, lease active, lock busy, reaping нет. #166 (OPEN/Blocked, no owner) — known ORCH-R1 design/hardening gap, не текущий duplicate-execution; bounded reaper/child supervision не claimed.

## 5. Открытые PR, относящиеся к домену

- **#123** OPEN/MERGEABLE @`5231ef04` +3805/−1/3f; включает #135 QA-71-01-фикс. **#107** OPEN/MERGEABLE @`66f35a69` +321/−15/2f; тот же фикс → нужен dedupe: либо #123 оставляет фикс и #107 закрыть как included, либо #123 откатить и пусть #107 доставляет. После мёржа #123 — close/supersede #71.
- **#203** OPEN/MERGEABLE @`d6b6d726` +1673/−57/24f; 2 COMMENTED (15:06Z), `reviewDecision` пустой, фикса нет. Дефект `config_health.only_cooling_down` (mixed missing+cooldown → True) в PR есть, на main нет. **Не READY** для squash-merge.
- #11/#13/#15/#16/#18/#26 — MERGED только в stale bases, не main (см. §3); #135 — то же.

## 6. Registry/STATUS/гигиена

`coordination/state.json`: `updated_at 2026-12-25T04:26:40Z`, main `41af178`, 26 PR records, open inventory 16. Фактический main `abbae4f`; с 04:26Z: main-merged #190/#202/#149/#204/#121; stale-branch #13/#135 (15:32Z) и батч #4/#5/#7/#9/#11/#15/#16/#18/#26 (16:41Z). Registry: #149/#190 записаны open (фактически merged), #171 open (фактически closed), отсутствуют #11/#121/#123/#203/#202/#204; 16 inventory против **42 фактических open PR**. `python -m coordination.validate` → 0 errors/8 warnings, но не сверяется с live GitHub. `STATUS.md` 10:30Z/main `41af178`; `PR_INVENTORY.md` старее. Working tree: untracked `17:00Z` (gh-junk) + `docs/audit/`; `17:00Z` не удалён, `docs/audit/` оставлен untracked.

## 7. Что реально выполнено / не выполнено

**Выполнено:** fetch/compare; main full suite N=5; isolated #179/#166 repro; #11/#13/#15/#16/#18/#26/#135 merge-base/ancestor проверки; #123/#107/#203 head/status; registry/state/OWNERSHIP/validator; чистка/установка scratch repro (без изменения репозитория).
**Не выполнено (RECOVERY/ownership):** правки исходников/тестов, claims/locks, коммиты/push/PR/Issue/merge/close, Hub-write (cron remote-write policy), live/paid/Telegram/Termux/production/deploy; секреты не печатались. #179/#166 не заявлены как fixed; батч не тронут.

## 8. Следующие шаги / distribution

1. **Owner/GPT-2 — немедленно свести 16:41Z батч:** подтвердить intent (close-as-superseded vs случайный), rebase/port нужные изменения на main (или влить проверенную integration-ветку, содержащую main), исправить registry, проверить merge-gate на `base=main`; не считать 11 PR доставленными. Отдельно #11/#13/#15/#16/#18/#26 stale-branch disposition; #26 — router-факты перепроверить на main (фиксов нет).
2. **Owner/GPT-2 — #123/#107/#71:** dedupe фикса, решение size/disposition для #123, после мёржа #123 закрыть/supersede #71. **#203:** фикс `only_cooling_down` (mixed → False) + regression на новом коммите → full suite → fresh review → merge-gate; не squash по старым COMMENTED.
3. **GPT-1 — post-batch registry/STATUS/PR_INVENTORY refresh:** state.json 04:26Z/main `41af178` → `abbae4f`, 42 open, #149/#190 merged, #171 closed, #11/#121/#123/#203/#202/#204 recorded; убрать `17:00Z`; `docs/audit/` держать untracked.
4. **Flaky owner (#90/#124):** N=5 triage, teardown/mock isolation; новый тикет только если triage покажет продуктовый путь.
5. **Execution-planner next run:** после owner/GPT-2 disposition и подтверждённого claim — только ратифицированный слайс (#179 identity-safe release или #166 bounded reaper) с regression; не раньше.

**Статус запуска:** REVIEW. Main `abbae4f` зелёный по продуктовым тестам, но unfiltered suite 2/5 green (known flaky family); 11 PR MERGED только в stale bases, none in main — governance-инцидент требует owner/GPT-2; #179/#166 воспроизведены, #203 не READY, #123/#107 требуют dedupe. Блокеров для аудита нет; Hub-write ограничен cron policy.