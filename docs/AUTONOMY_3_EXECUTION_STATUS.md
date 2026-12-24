# AUTONOMY 3.0 — Execution Status

## 2026-12-23 — текущий снимок внедрения (правка к истории)

Этот документ исторически ведётся от 3.0; ниже — краткий снимок на `main = 7c800d5`
(2026-12-23), чтобы не путать старые этапы с фактическим статусом.

- P0-A context governor, P0-B чекпоинты, P0-C тестовый гейт/ремонт/английский вердикт,
  P0-D durable worktree result lifecycle/promotion dry-run/cleanup — реализованы в открытых
  PR (`#57`, `#58`, `#63`); автоматический merge в `main` не выполнялся.
- P1-C FTS5 memory (#59), P1-D Skills v2 (#62), P1-F per-task metrics (#60), P1-G routing
  observability — реализованы/добавлены (не всё уже влито в `main`).
- Последняя UX-правка: `status`/`show` показывают конкретный следующий шаг (#64, открыт).
- Осталось по аудиту: P1-A research brief (PR открыт), P1-E dispatcher/admission control
  (PR открыт), P2-A documentation/security audit (эта PR), P2-B Termux reliability.
- `main` не тронут; изменения на ветках; CI не ждали; тестовое окружение офлайн.

## Branch history / старый статус

Branch: `arena/f4ae39c6-ai-team` (Arena session branch; PR targets `main`).
Note: the task text named `feat/autonomy-3-supervisor`, but the session branch is fixed by the
platform to `arena/f4ae39c6-ai-team`; all work is done on the session branch instead
(branch-name deviation, documented here and in the PR).

Base commit (branch note): `06fd51fa045fe947f45f2276b6bcd9659abea9a4` (HEAD `06fd51f` at start).
At Stage H the branch was **merged with the current `origin/main` = `f11c237`** (PR #32, AUTONOMY 2
/ Quality Engine era: `ai_team/service.py`, `runtime_monitor`, `worktrees`, `provider_platform`,
policy rewrite) — merge commit `2167a11`, all conflicts resolved, full suite green afterwards.

## Status legend
- [ ] not started
- [~] in progress
- [x] done and tested
- [!] blocked / NOT TESTED (requires external resource)

## Progress

### Этап A — Изучение существующего кода [x]
- HEAD/main checked; baseline test suite green: **206 passed, 13 subtests passed**.
- Studied: `.codex/tools/ai_team_orchestrator.py` (CLI, TaskStore pipeline, `MAX_REPAIR_CYCLES=2`,
  `resume`/`recover`/`watch`, quota/router pause statuses), `ai_team/task_store.py`,
  `ai_team/telegram_controller.py` (polling loop + job queue), `ai_team/router_policy.py`
  (free allow-list, Tooken Club paid-only), `router_budget.py`, `router_cooldowns.py`,
  `codex_usage.py`, scripts, tests.
- No existing Supervisor/heartbeat/lease code on the base — these are new AUTONOMY 3.0 components.
- (Stage H correction: the base snapshot was stale; `origin/main` had advanced with AUTONOMY 2
  components named in the task — `service.py`, `RuntimeMonitor`, worktrees, worker recovery.
  They were merged in and integrated, see Stage H.)

### Этап B — Supervisor [x]
- `ai_team/supervision.py` — primitives: PID identity + PID-reuse detection (zombie-aware
  liveness), BackoffPolicy (exp + jitter, capped), RestartBudget (rolling window),
  SupervisorStateStore (atomic JSON, flock, corrupt-file quarantine), heartbeats,
  single-instance locks, notification dedup, `collect_autonomy_status`.
- `ai_team/supervisor.py` — independent Supervisor: manages `dispatcher` + `telegram`
  components, crash/hang/PID-reuse detection, backoff+jitter restarts, restart budget with
  `waiting_budget` state + notifications, graceful stop vs crash distinction, adoption of
  still-alive components after supervisor restart, CLI `run/start/stop/restart/status/doctor/logs`.
- Fixed during development: zombie PIDs counted as alive (stalled terminate loops),
  sub-second timestamp truncation bypassing backoff, stop path erasing crash diagnostics,
  notification dedup lives in the production `Notifier` path (Stage C).
- Tests: `tests/test_autonomy3_supervision.py` (24) + `tests/test_autonomy3_supervisor.py` (19)
  → scenarios 1–11 covered; **43 tests green**.

### Этап C — Recovery [x]
- `ai_team/leases.py` — per-task lease files (TTL, owner-PID liveness, stale reclaim,
  `hold_task_lock` mirroring the orchestrator's `task-<id>.lock` flock).
- `ai_team/notify.py` — `Notifier` with `should_notify` dedup (crash 300s, budget 1800s),
  fail-open, never raises; lazy default sender via telegram_controller (offline-safe → None).
- `ai_team/dispatcher.py` — autonomous advancement: orphaned active stages → interrupted under
  the task lock, resume of interrupted/quota_paused/router_paused, single-instance flock,
  heartbeats, failure backoff (60s→3600s, ≥3 → intervention), `dispatcher-state.json` bookkeeping.
- `recover` command in orchestrator/supervisor surfaces `recover_tasks` for orphans.

### Этап D — Router и квоты [x]
- Free-route-only `_router_decision`: `approved_routes` (confirmed free allow-list only),
  config-error → intervention, day-limit → UTC-day wait, no free routes → `no_free_routes`
  pause + 900s re-check (no busy loop, no model calls), cooldown → earliest `retry_at`.
- Quota probe with 60s cache; unknown quota defers (never retries models to find out).
- Paid safety: Router is free-only (AUTONOMY 2: `llm_router.PROVIDERS` = gemini/openrouter,
  policy schema rejects any paid/legacy key, `PAID_PROVIDERS={tookenclub}`); dispatcher resumes
  only on a confirmed free route; legacy `paid-router` task mode rejected by TaskStore —
  dispatcher guard removed as dead code (verified by rewritten scenario 17 tests).

### Этап E — Termux [x]
- `scripts/ai-team-service` (+x): `start|stop|restart|status|doctor|logs|run`,
  `check-supervisor`, `check-dispatcher`, `recover`, `dispatcher …`, `install-autostart`
  passthrough to `ai_team.service`; accepts `--project-root X` (leading and trailing) for
  Termux:Boot scripts and the Telegram repo switcher; `help` exits 0, unknown exits 2.
- `scripts/termux/boot/50-ai-team.sh` (+x): Termux:Boot hook, `termux-wake-lock` when available,
  never fails hard (`exit 0`), honest battery/24-7 caveat in output.
- `scripts/termux/install-boot.sh` (+x): installs the hook into `~/.termux/boot/`.

### Этап F — Telegram [x]
- Telegram imports (`collect_autonomy_status`, `format_autonomy_report`, `write_heartbeat`),
  `🛰 Автономия` button in `main_keyboard` → `home:supervisor`, `_show_supervisor()`,
  `/supervisor` command + BOT_COMMANDS entry, autonomy block in the dashboard (`_show_status`),
  help line, `task_keyboard` resume for `changes_required` (+ `_resume_task` accepts it with
  stage fallback `execute`), `_start_heartbeat()` (write immediately + 15s daemon thread)
  called at the start of `run()`.
- Notifications deduped in `Notifier` (single dedup point); telegram panel renders without state.

### Этап G — Тестирование [x]
- Full suite after merge: **709 passed, 106 subtests passed in ~22s** (Python 3.11, pytest 9.x).
- `python3 scripts/health_check.py` → `[OK] Required project files: 21`,
  `[OK] Python syntax: 88 files`, no network.
- Live smoke test (Stage G, pre-merge): `ai-team-service start` → supervisor+dispatcher running
  with heartbeat, Telegram crash-looped on missing config with visible backoff (restart_count 2),
  `stop` → graceful shutdown of both components, status healthy.
- Scenario coverage: 1–11 Supervisor (crash/dedup, stale heartbeat, hang, restore, duplicates,
  PID reuse, graceful stop, backoff, budget, state restore); 12–20+ dispatcher (recovery, worktree,
  leases, quota/router pause, paid safety, repair limit, graceful shutdown, no duplicate workers);
  resume(changes_required) fresh manual round; integration (CLI/scripts/termux/health);
  telegram autonomy panel/heartbeat; plus all AUTONOMY 2 tests from `main` remain green.

### Этап H — Документация и PR [x]
- README: «Автономная работа (AUTONOMY 3.0)» section (service commands, architecture,
  Termux:Boot, honest Android 24/7 caveats) + release-limits bullet.
- `docs/ARCHITECTURE.md`: «Автономность и надёжность процессов (AUTONOMY 3.0)» section
  (coexists with main's Quality Engine section).
- This status file updated; full suite + health_check green; commit(s) pushed; PR opened
  against `main`: **https://github.com/zigzag523/ai-team/pull/33** (state OPEN, mergeable,
  CI `test (3.11/3.12/3.13)` all pass).

## Changed files
New: `ai_team/supervision.py`, `ai_team/supervisor.py`, `ai_team/leases.py`,
`ai_team/notify.py`, `ai_team/dispatcher.py`, `scripts/ai-team-service`,
`scripts/termux/boot/50-ai-team.sh`, `scripts/termux/install-boot.sh`,
`tests/test_autonomy3_{supervision,supervisor,dispatcher,integration,telegram}.py`,
`docs/AUTONOMY_3_EXECUTION_STATUS.md`.
Modified: `.codex/tools/ai_team_orchestrator.py` (resume `changes_required`, supervisor CLI),
`ai_team/telegram_controller.py` (panel/heartbeat), `scripts/health_check.py` (REQUIRED list),
`README.md`, `docs/ARCHITECTURE.md`.
Merge: `origin/main` (`f11c237`) merged into the branch (commit `2167a11`); conflicts resolved in
orchestrator / telegram_controller / ARCHITECTURE / `scripts/ai-team-service` (add/add).

## Tests
- Baseline before changes: 206 passed / 13 subtests.
- After AUTONOMY 3.0 (pre-merge): 298 passed / 13 subtests (101 new tests).
- After merging current `main` (final): **709 passed / 106 subtests / 0 failed**.

## NOT TESTED (honest markers)
- [!] Real Android/Termux device: Termux:Boot hook, `termux-wake-lock`, manufacturer battery
  optimization — NOT TESTED on a real device (no device in this environment). Code paths are
  covered by content/behavior tests only.
- [!] Real Telegram API: panel and notifications were tested with fakes only; no real network
  calls were made (AGENTS.md offline rule).
- [!] Real Codex/LLM/paid API calls: NOT TESTED (no credentials, no network permission).
- [!] Long-run 5–10h operation: bounded by backoff/budget tests and the live smoke test;
  a continuous multi-hour run was NOT performed in this session.

## Remaining work / next task
None — all spec stages complete; see PR.

## Continuation commands
```bash
cd /home/user/ai-team
.venv/bin/python -m pytest -q          # full suite (на 2026-12-20: 832 passed + 118
                                         # subtests; истинный эталон — зелёный CI PR #33)
python3 scripts/health_check.py
git status && git log --oneline -3
```
