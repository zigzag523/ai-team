# AUTONOMY 3.0 — Execution Status

Branch: `arena/f4ae39c6-ai-team` (Arena session branch; PR will target `main`).
Note: the task text named `feat/autonomy-3-supervisor`, but the session branch is fixed by the
platform to `arena/f4ae39c6-ai-team`; all work is done on the session branch instead.

Base commit: `06fd51fa045fe947f45f2276b6bcd9659abea9a4` (branch note) / HEAD `06fd51f`.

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
- No existing Supervisor/Dispatcher/heartbeat/lease code — these are new AUTONOMY 3.0 components.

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
  notification dedup now lives in the production `Notifier` path (Stage C).
- Tests: `tests/test_autonomy3_supervision.py` (24) + `tests/test_autonomy3_supervisor.py` (19)
  → scenarios 1–11 covered; **43 new tests green**.

### Этап C — Recovery [~]
- [ ] `ai_team/leases.py` (orphan detection, stale-lease reclaim)
- [ ] `ai_team/notify.py` (Telegram notifier with dedup)
- [ ] `ai_team/dispatcher.py` (autonomous task advancement, single-instance, heartbeats)

### Этап C — Recovery [ ]
### Этап D — Router и квоты [ ]
### Этап E — Termux [ ]
### Этап F — Telegram [ ]
### Этап G — Тестирование [ ]
### Этап H — Документация и PR [ ]

## Changed files
(none yet)

## Tests
- Baseline before changes: 206 passed / 0 failed (pytest 9.x, Python 3.11.2).

## Remaining work / next task
Next: implement `ai_team/supervision.py` primitives (Stage B).

## Continuation commands
```bash
cd /home/user/ai-team
.venv/bin/python -m pytest -q          # full suite
.venv/bin/python scripts/health_check.py
git status && git log --oneline -3
```
