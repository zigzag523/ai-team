# NIGHT-GPT6-TERMUX-001 — Termux Runtime Readiness

Task: Issue #80, task ID `NIGHT-GPT6-TERMUX-001`
Executor: GPT-6
Model: Solar Mini 4.5 — FREE (`upstage/solar-mini-4-5:free`)
Scope: `scripts/termux/**`, `scripts/health_check.py`, `tests/test_termux_health.py`,
new `docs/NIGHT_TERMUX_READINESS.md`.
Frozen, not merged and not edited: PR #68 and PR #50 / `origin/gpt6/termux-readiness-hardening`.

Status: implementation complete and locally verified for the offline fault-injection matrix.
Android reboot, Termux:Boot execution on a real device, 24/7 uptime and production
configurations are **NOT VERIFIED** (no device/reboot/live calls allowed by the task).

## What was implemented

- `scripts/termux/setup.sh`
  - Explicit stages (`preflight`, `clone`, `deps`, `config`, `health`, `autostart`,
    `start`, `readiness`, `status`) and preserved exit codes.
  - `--root`, `--project-root`, `--branch`, `--with-tests`, `--no-pkg`,
    `--no-autostart`, `--no-start`, `--ready-timeout`.
  - Fail-closed required Router/policy preflight; `startup refused` on errors.
  - Bounded readiness loop with real logs on timeout; no unbounded wait.
  - Private config/state directories (0700), `.env` template 0600, never overwrites an
    existing `.env` or follows a symlinked `.env`.
  - `--no-start` is informational for `doctor` and prints the manual start command.

- `scripts/termux/boot/50-ai-team.sh`
  - `set -eu`, real service exit code propagation (127 for a missing/non-executable
    entry point), optional `termux-wake-lock` failure does not block startup,
    stage-tagged boot log, one-time log rotation at 1 MiB.

- `scripts/termux/install-boot.sh`
  - Atomic temp-file install, `sh -n` verification before replacing the hook,
    0700 boot directory, cleanup on failure, source symlink/missing-file rejection.

- `scripts/termux/health.py` (fault-injection checker)
  - Read-only: no state writes, no deletes, no network, no secret output.
  - Layout: regular files only, executable bits, no symlinked executables/config/state.
  - Config: policy/router schema, optional keys (`daily_budget_usd`, missing
    `max_output_tokens`/`timeout_seconds`), symlink/secret handling.
  - Disk: `--disk-limit` and `--min-free-bytes`, including `statvfs` errors.
  - Clock: backward jumps blocked; stale heartbeat blocked; dead PID/PID-reuse
    start-token mismatch blocked; `desired=stopped` does not block on dead PIDs.
  - Runtime fallback: missing/corrupt/stale runtime states, dispatcher runtime liveness.
  - Tasks: corrupt/partial JSON, unknown status, oversized files, symlinks, live vs
    stale `.task-*.write.lock` (live lock is not stale).
  - Recovery evidence: health only reports; it never resumes, requeues or duplicates a
    task. Checkpoint/history are preserved by the orchestrator path covered by tests.

- `scripts/health_check.py`
  - Adds Termux executable/mode, `sh -n` syntax, and an integration run of
    `scripts/termux/health.py --json` (exit 0/1/2) to the existing read-only checks.
  - Still offline, still no project execution beyond the health checker itself.

- `scripts/termux/validate.sh`
  - Runs `health_check.py`, the Termux health checker, the full suite, shell syntax and
    CLI smoke checks; uses `PYTHON` so a project venv can be selected.

- `tests/test_termux_health.py`
  - 77 fault-injection/regression tests (see matrix), all passing locally.

## Verification commands and exact results

From the worktree `/workspace/opt/data/AI_TEAM/gpt6-night/termux-reliability`
(Python 3.13.18 venv `/workspace/opt/data/AI_TEAM/optimize/venv-3.13`):

```sh
python -m pytest tests/test_termux_health.py -q
# 77 passed in ~12s

python scripts/health_check.py
# exit 0; Python 3.13; 23 required files; 112 Python files parsed;
# Termux executables/shell syntax/health integration OK

sh -n scripts/termux/setup.sh scripts/termux/boot/50-ai-team.sh \
      scripts/termux/install-boot.sh scripts/termux/validate.sh
# exit 0

python -m py_compile scripts/health_check.py scripts/termux/health.py \
      tests/test_termux_health.py
# exit 0

python -m pytest -q -k "not watch"
# 1105 passed, 20 deselected, 227 subtests passed (exit 0)
```

The 20 deselected tests are pre-existing `test_watch*` timing/cooldown tests in
`tests/test_ai_team_orchestrator.py`; they are unrelated to Termux, can fail alone
(e.g. `test_watch_empty_routes_never_resumes_and_can_restart_when_route_appears` and
`test_watch_waits_for_cooldown_before_resuming`), and were not modified (other owner's
domain). The full suite without deselection has shown these same flaky watch subtests
in addition to 1100+ passes.

`scripts/termux/validate.sh` runs the full suite including the flaky watch tests; with
the project venv selected via `PYTHON=.../venv-3.13/bin/python`, it reaches the full
suite and may report the pre-existing watch flakiness. The Termux-specific acceptance
(`tests/test_termux_health.py`) is deterministic and passes repeatedly (3/3 local runs).

## Fault-injection matrix

| Scenario | Expected | Test |
|---|---|---|
| Missing config/state directories | not READY (CONFIGURED/BLOCKED/UNAVAILABLE), no state writes | `test_missing_config_or_state_is_not_ready` |
| Symlinked task store parent directory | BLOCKED | `test_task_store_parent_symlink_is_blocked` |
| Setup `--with-tests` missing `requirements-dev.txt` | exit 1, `stage=deps` | `test_setup_with_tests_missing_requirements_exits_1` |
| Missing `install-boot.sh` in a full checkout | BLOCKED | `test_install_boot_missing_is_blocked` |
| Missing required file / non-executable / group-writable script (incl. install-boot) | BLOCKED | `test_missing_required_file_is_blocked`, `test_non_executable_script_is_blocked`, `test_group_writable_script_is_blocked`, `test_install_boot_must_be_executable` |
| Symlinked executable (`setup.sh`), router, `.env`, supervisor state, task, lock, config/state directories | BLOCKED | symlink tests incl. `test_symlink_executable_is_blocked`, `test_router_symlink_is_blocked`, `test_env_symlink_is_blocked`, `test_supervisor_state_symlink_is_blocked`, `test_task_lock_symlink_is_blocked`, `test_config_and_state_directory_symlinks_are_blocked` |
| Invalid JSON / partial task / corrupt supervisor state | BLOCKED | `test_corrupt_policy_is_blocked`, `test_corrupt_supervisor_state_is_blocked`, `test_corrupt_task_json_is_blocked`, `test_partial_task_is_blocked` |
| Unknown task status | BLOCKED | `test_unknown_task_status_is_blocked` |
| Oversized task (>2 MiB) | BLOCKED | `test_oversized_task_is_blocked` |
| Disk full via mocked `statvfs` (10 MB, 2 MB free, 10 MiB min) | BLOCKED | `test_disk_full_via_statvfs_mock`, `test_disk_full_via_mock_statvfs_is_blocked` |
| `statvfs` OSError | BLOCKED | `test_disk_statvfs_error_is_reported` |
| Stale heartbeat / dead supervisor / dead component | BLOCKED | `test_stale_heartbeat_is_blocked`, `test_dead_supervisor_pid_is_blocked`, `test_dead_component_pid_is_blocked` |
| PID reuse / start-token mismatch | BLOCKED | `test_pid_reuse_start_token_mismatch_is_blocked` |
| Future heartbeat (clock skew) / backward jump / mixed skew | BLOCKED | `test_future_heartbeat_is_clock_skew`, `test_backwards_clock_jump_is_blocked`, `test_mixed_clock_skew_is_blocked` |
| Missing/corrupt/stale runtime fallback, dead runtime PID | BLOCKED / reported | `test_fallback_runtime_dead_pid_is_blocked` |
| Live task lock held by a live worker | not stale, `ok` | `test_lock_held_by_live_worker_is_not_stale` |
| Stale task lock (strict mode) | BLOCKED / warning | `test_stale_lock_is_detected_and_strict_blocks` |
| Recovery: dead owner -> `interrupted`, checkpoint/history preserved | recovered once, no duplicate | `test_dead_owner_marks_interrupted_and_preserves_checkpoint` |
| Live lock owner -> no recovery | `recovered == 0` | `test_live_lock_owner_is_not_reclaimed` |
| Health read-only/no resume/no duplicate | state unchanged | `test_health_only_reports_and_never_resumes_or_duplicates` |
| CLI missing root / missing executable / JSON contract | exit 2/1/0, stable keys | `test_cli_exit_codes`, `test_cli_json_is_readonly_and_has_stable_contract` |
| Setup autostart failure preserves 17 | exit 17, `stage=autostart` | `test_setup_reports_stage_and_preserves_autostart_failure` |
| Setup invalid config | exit 1, `startup refused`, `stage=config` | `test_setup_fails_closed_on_invalid_required_config` |
| Setup health failure preserves 23 | exit 23, `stage=health` | `test_setup_health_stage_failure_preserves_exit_code` |
| Setup readiness timeout bounded | exit 1, message with timeout | `test_setup_readiness_timeout_is_bounded_and_fails` |
| Setup success / `--no-start` idempotence / `--root` / missing project root / bad option / help | 0 / 0 / 0 / 2 / 2 / 0 | setup option tests |
| Boot service exit 23 propagated; missing service 127 | 23 / 127 + log | `test_boot_hook_propagates_service_exit_code`, `test_boot_hook_missing_service_exits_127` |
| Boot optional wake-lock failure continues; log rotation | 0, warning, `.1` log | `test_boot_hook_optional_wake_lock_failure_continues`, `test_boot_hook_rotates_large_log` |
| install-boot atomic on syntax error (old hook preserved, no temp left) | exit 1 | `test_install_boot_is_atomic_on_syntax_error` |
| install-boot symlink/missing source rejected | exit 1, no install | `test_install_boot_rejects_symlink_source`, `test_install_boot_missing_source_is_blocked` |
| `health_check.py` accepts repo / rejects non-executable script | 0 / 1 | `test_health_check_script_passes_on_repo`, `test_health_check_rejects_non_executable_terminal_script` |

## Read-only and safety guarantees demonstrated

- Snapshot of root/config/state before/after `health.py --json` is unchanged; no
  `__pycache__` created; no secrets printed (API key value absent from output).
- No network calls: the checker only reads files, runs local `sh -n`/Python parsing and
  local `health.py`; `setup.sh` does not run LLM/provider probes or enable paid providers.
- `setup.sh` never overwrites an existing `.env`; it creates a private template only when
  missing and non-symlink.

## NOT VERIFIED / physical limits

- Android reboot and real Termux:Boot execution: not run (no device/reboot allowed).
- 24/7 uptime, vendor battery optimisation, forced app stops, background-execution
  limits: not verified; Termux:Boot can start the service but cannot guarantee uptime.
- Real Termux `pkg` operations, real device disk full, real production Router/Telegram
  credentials/calls: not run; all checks are offline on temporary trees.
- GitHub Actions: unavailable (billing/spending limit) per Issue #80; no CI result.
- The pre-existing flaky `test_watch*` orchestrator tests are not Termux and were not
  changed; they are excluded only for the clean full-suite count above.

## Next candidates (continuation, not blockers)

1. Add a read-only mode/lock test for the checker when the state directory is not
   writable by the current user (skip when running as root).
2. Add a test for `health.py` with a symlinked state *directory* (currently checked as
   an error) and for a task store symlink at the parent level.
3. Add a boot-hook test with `service.env` containing a non-executable service path and
   with a missing `date`/`wc` (PATH degradation), if the target environment allows.
4. Re-run the Termux suite after any upstream change to `ai_team/task_store.py` or
   `ai_team/supervision.py` (other owners) and update this matrix if limits change.