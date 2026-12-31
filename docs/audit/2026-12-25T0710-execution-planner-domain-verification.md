# Execution Planner — доменный аудит 2026-12-25T07:10+06 (01:10Z)

**Роль:** Orchestration & Execution Planner (домен оркестрации/исполнения).
**Режим:** read-only. Нет claim/merge/commit/push/PR/Hub-post; tracked-файлы не правлены.
**Артефакт:** этот файл (untracked `docs/audit/`, не в PR). Пробы — в scratch worktree'ах, вне репозитория.

## Состояние

- `main` = `306faf54b41a181bf878b5e6d23962b2292fa5c1` (`306faf5`, #101), unchanged после `git fetch`.
- Checkout: `executor-2/e2-2026-12-25-168-router-policy` @ `84982b3` (PR #170 head), working tree clean, кроме pre-existing untracked `docs/audit/`.
- Нет нового intake с 07:10Z: open issues #45/#161/#167/#168/#169; #161 имеет vehicle PR #171; #170 OPEN; #158/#166 Blocked.
- #171 (executor-1, #161) head `89357bc7`, +3284/−746, 11 files, MERGEABLE, но `mergeState=UNSTABLE` из-за старых red-прогонов push (см. ниже); latest `pull_request` 3.11–3.13 green.

## 1. PR #171 (#161, COORD-REGISTRY-REFRESH) — проверка на точном head

Проверено в worktree `@ 89357bc7114a42adc4acc609f32794a145eb4113`:

- `python coordination/validate.py` → **0 errors, 10 warnings** (8 legacy/handoff, 1 self-claim, 1 GPT-4 exception для #170).
- `pytest tests/test_coordination.py -q` → **35 passed**.
- `coordination/state.json`: ownership **98** entries; `pull_requests` 39; `open_pr_inventory` 28; tasks 58.
- Owner rows присутствуют: `supervisor.py`, `task_control.py`, `task_status.py`, `execution_guard.py`, `task_store.py`, `project_registry.py` → `EXECUTION-PLANNER` (+ их тестовые файлы); `route_readiness.py` + `test_router_policy_free_failclosed.py` → `GPT-3`; `test_task_control.py`/`test_task_status.py`/`test_supervisor_hung_orphan.py` → `EXECUTION-PLANNER`. #149/#170/#108/#99 имеют записи в `pull_requests`; собственной записи #171 нет (ожидаемо — PR сам себя не регистрирует).
- CI: latest `pull_request` run `51698628498` (01:03:27Z → 01:04:33Z) **SUCCESS** на 3.11/3.12/3.13. Более ранний push run `51698558032` (01:02:54Z, предыдущий head) **FAIL**: 3.11 — `test_heartbeat_is_written_for_supervisor_monitoring` (`ENOTEMPTY`, #124/#90), 3.13 — `test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` (`sleep` called, #90). Это известные флейки, не #171. `mergeState=UNSTABLE` из-за старого red-run в rollup. Для merge-gate: re-run push на текущем head или документировать #90/#124; latest green.
- Размер: +3284/−746, 11 файлов — cumulative с неmerged #108; >800 → нужен явный ADR-0002 size-disposition GPT-2. Рекомендация: close #108/#99/#148 как superseded, затем merge #171 (либо #108 → incremental follow-up, но #108 stale/неполный).
- #171 **не включает** `docs/audit/2026-12-25-orchestration-recovery.md` (его 11 файлов — только `coordination/**` + `tests/test_coordination.py`); доказательство остаётся untracked/вне PR.

**Следствие:** после #171 F-05 scope-check для #170 работает (owner rows + validator exception для `tests/test_universal_router.py`); #170 можно смотреть/мержить после #171 (порядок #171 → #170).

## 2. PR #170 (#168, FREE_FIRST fail-closed) — состояние

- Exact head `84982b30abecc8460c30cdf632c3b538859695b6`, 3 files, +226/−10, CI 3.11–3.13 SUCCESS, MERGEABLE/CLEAN.
- Новый тест-файл на текущем checkout: **10/10 passed**.
- #169 остаётся Blocked by #168 merge; после мержа #170 — test-only срез (новый файл + ownership row), claim router-planner.

## 3. PR #149 (#131 S1, canonical task_control) — проверка и аудит гонок

Exact head `67cd0991c74a0980256a65c0ddd84a034ca2189c` (worktree `wt149`).

- `tests/test_task_control.py -q` → **60 passed**.
- Focused (`test_task_control` + `test_task_store` + `test_ai_team_telegram_controller`) → **172 passed, 22 subtests**.
- Full: **1149 passed / 234 subtests, 1 failed** — `test_ai_team_orchestrator.py::test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` (SUBFAILED stage=review), exit 1. Это известный флейк #90: тот же тест изолированно проходит **3/3** (0.4 s). PR-клейм «1149/235 exit 0» верно **modulo #90** (дельта 235→234 — недописанный subtest у упавшего watch-теста), не дефект #149.

### Конкурентность модуля (TOCTOU/гонки)

- Module CLI берёт per-task `fcntl.flock` на `<state>/task-{id}.lock` — **тот же путь**, что оркестратор `task_lock()` (`state_dir` = `XDG_STATE_HOME/ai-team/orchestrator/<digest(root)>`), с symlink/O_NOFOLLOW/non-blocking guard. Значит, pause/cancel/delete сериализованы с исполнением оркестратора.
- `TaskStore.save` — `_write_lock` + CAS по revision + atomic write + bump; `set_pause_requested`/`delete` — CAS по expected_revision. В `#149` cancel: проверка статуса → mutation → `save` (CAS по ревизии, прочитанной под локом) → revision bump. Pause — CAS; delete — CAS. TOCTOU между проверкой и записью не найден: любой конкурентный writer либо держит тот же лок, либо меняет revision → `TaskConflictError`.
- `cancel` **не** чистит `pause_requested` (lines 785–798) — это не гонка, а бизнес-логика/пропуск (#160). `resume` делегирует оркестратору; модуль не проверяет статус.

### Воспроизведение #160/F-04 на каноническом #149 (probes)

Probe 1 (cancel):
- после `cancel` у paused-задачи: `status=cancelled`, `pause_requested=True`, revision 3→4. `ok=True`.

Probe 2 (resume; temp project + `git init/commit --allow-empty`, XDG_STATE_HOME изолирован):
- после cancel: `cancelled / True`.
- `TaskControl.resume(id, timeout=20)` → **ok=True, exit_code=0**, статус остаётся `cancelled`, `pause_requested=False`. То есть **silent no-op**: флаг снимается, статус не меняется, следующий этап не запускается; авто-гейт печатает «пауза сохранена» (по #160-доказательству на main).

Код:
- `ai_team/task_control.py` `_module_main` cancel (785–798): `pause_requested` не сбрасывается.
- `.codex/tools/ai_team_orchestrator.py` `resume_task` (3147–3168): при `pause_requested` и статусе не active сбрасывает флаг и возвращает 0 для `cancelled` (не в наборе interrupted/quota/router/planned/executed/reviewed) — silent no-op.
- `ai_team/telegram_controller.py`: `_cancel_task` (3603–3649) тот же пропуск; `_resume_task` (3551–3585) делегирует оркестратору → тот же silent no-op.

**Вывод:** #149 — не дефект, а каноническая реализация с известным residual #160 (PR #149 это документирует). #160 acceptance (cancel → `pause_requested=False`; resume on cancelled → non-zero/диагностика) на #149 head **не выполнен**.

**Планирование #160 (для GPT-2/owner):**
- Минимальный фикс cancel: в `#149` (канонический, unmerged) — сброс `pause_requested=False` в том же revision-checked обновлении перед `save` (2–3 строки). Также `resume` в модуле: отклонять cancelled (structured exit 2/диагностика) до делегирования — это закрывает CLI-путь без правки оркестратора.
- Telegram-путь: `_cancel_task`/`_resume_task` в `ai_team/telegram_controller.py` — **GPT-4-owned**, TRACK-PR-071 frozen → нужен явный handoff/подтверждение; без него #160 закрывает только task-control CLI.
- Прямой `python -m ai_team resume` (оркестраторный gate) остаётся silent no-op, пока не изменён `resume_task` (.codex orchestrator, ARENA-2/frozen). Если acceptance требует и этого — ARENA-2 handoff; иначе задокументировать, что supported-пути (module/controller) отклоняют cancelled.
- Не дублировать в #148 (duplicate/UNSTABLE); #149 — canonical. Порядок: сначала решение canonical/size для #149 (GPT-2), затем фикс в #149 до мержа (или follow-up PR после мержа) + #160 regression (обе пути, fail on main/pass with fix).

## 4. PR #150 (#147, supervisor hung teardown) — проверка

Exact head `b36da0c4...` (worktree `wt150`).

- Новый тест-файл: **2/2 passed**.
- Full: **1091 passed / 234 subtests, 1 failed** — тот же #90 watch-тест (stage=execute), exit 1; изолированно 3/3 pass. PR-body «1091/0» завышен на 1 известный #90, не #150.
- Diff: только hang-path `DefaultLauncher` — групповой tracking (`_groups`), `_group_alive` по `/proc` (zombie ≠ alive), `_terminate_group` TERM→grace→KILL, `stuck`; guard `owned_group` (live handle или `process_matches` с starttime) — не сигналит чужой PGID после reuse. **Crash-path не тронут** → #158 (SIGKILL/orphan/lock) остаётся валидным и должен добавлять reap в `_supervise` после reap лидера; #150 mergeable при явном accept residual #158 (или после #158).

## 5. PR #142 (#128 S1, task_status dictionary) — проверка

Exact head `f735c821...` (worktree `wt142`).

- `tests/test_task_status.py -q` → **26 passed, 191 subtests**.
- `ai_team/task_status.py` (176 lines): `canonicalize`/`is_terminal`/`is_paused`/`is_active`/`can_transition`/`allowed_transitions`; fail-closed на unknown; `cancelled` — sink (исходящих переходов нет). Это словарь статусов, **не** recovery/lease-логика; не импортируется оркестратором/контроллером/task_control пока. #128 S1 — предпосылка для #114/#129, не реализация recovery; дефекта нет.

## 6. Сводка выводов

- Новых рантайм-дефектов сверх F-01…F-05 и известных #90/#124 **не найдено**.
- #160/F-04 residual **воспроизведён на каноническом #149 head** (cancel не сбрасывает флаг; resume — silent exit 0). Это ключевое для планирования #160.
- #158 не изменён: #150 — hang-only, crash-path нет; #158 spec/блокеры (ownership `supervisor.py` теперь есть в #171 + решение #150) остаются.
- #161 имеет vehicle #171 (coordination, 0 errors/35 passed, но >800 → GPT-2 size); #170 готов после #171; #169 — после #170.
- #149/#150 full-suite «red» — только известный #90 watch-flake (order-dependent; isolated 3/3 green), не регрессии.

## 7. Следующие шаги (роли)

1. **merge-gate/GPT-2:** #171 — size-disposition (>800 cumulative) + close #108/#99/#148 как superseded → merge #171; затем #170 (F-05 cleared); re-run push 3.11/3.13 для #171 или документировать #90. #149/#150/#142 — review по точным heads; #150 — только с accept #158 residual или после #158.
2. **GPT-1:** записать claim/#171 на issue #161 (assignee пуст), проверить, что validator-rollout не блокирует #170; #158 — после #150/ownership-решения; #166 — B1/B2 по-прежнему.
3. **execution-planner:** #160 — решение fold-в-#149 vs follow-up + GPT-4 handoff для controller; #158 — claim после #150/#150-branch ownership (строка `supervisor.py` есть в #171); #166 — ждать B1/B2/#159.
4. **router-planner:** после #170 merge — claim #169 (test-only, новый файл + ownership row); #167 parent/spec.

## 8. Ограничения

- Нет live/paid/Telegram/Termux/production/deploy; Linux-only; GitHub/Hub write в cron запрещён без approver → Hub/issue-постов нет, durable record — этот файл.
- Full suite на #171 не запускался (coordination-only; проверили validate + 35 tests); #149/#150 full — с известным #90 flake (isolated green).
- Нет claim/commit/push/PR/merge; tracked-файлы не правлены; только untracked `docs/audit/` + scratch worktree'ы/`/opt/data/cache/scratch`.

## Воспроизводимость

- Worktrees: `/opt/data/cache/scratch/wt171` @ `89357bc7`, `wt149` @ `67cd0991` (+ probe-тесты `test_probe_cancel_149.py`, `test_probe_resume_149.py`), `wt150` @ `b36da0c4`, `wt142` @ `f735c821`.
- Пробы: `pytest test_probe_cancel_149.py -q -s`, `pytest test_probe_resume_149.py -q -s` (второй требует git init в temp project; без него — early error «not a Git repository», не дефект).
- Логи: `/opt/data/cache/scratch/wt150_full.log` (1091/234, 1 fail #90), `probe_resume3.log` (cancelled/True → resume ok/exit0 → cancelled/False).