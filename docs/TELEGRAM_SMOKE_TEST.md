# Opt-in Telegram smoke test (dedicated test bot only)

This is a **manual, owner-run integration checklist**. It is not run by CI and must not use a production bot, production XDG state, or production project checkout. No Telegram API calls have been made by the development sandbox.

## Sandbox verification snapshot (2026-12-21, offline only)

- `python scripts/telegram_smoke_test.py --preflight` in the sandbox: offline mode, **zero network calls**, the live gates correctly refuse to start (missing `AI_TEAM_TELEGRAM_SMOKE` acknowledgement, isolated `XDG_*`, disposable `--project-root`, bot config) and the 9-point owner checklist is printed; the live `--run` mode was **not** executed.
- Offline persistence soak: `python scripts/telegram_controller_soak.py --run --iterations 2000` → `OFFLINE SOAK PASSED: 2000 unique updates; ... no network calls.` (re-run locally green at code commit `2d3287c246280dec9e8fb6c979dd4c0704f526c0` on session branch `arena/4d0c94d6-ai-team`, fast-forwarded from `arena/6075cad1-ai-team` at `a93366b`; the remote authorized branch `arena/26417c08-ai-team` remains at `663ead0` pending an owner fast-forward to the session branch's final HEAD, a linear descendant of `663ead0`; CI runs `50708314116` for `fa60484`, `50708874632` for `663ead0`, `50713641278` for `374b078` and `50715793351` for `2d3287c` exist on their exact SHAs but all jobs (`static-checks`, `test (3.11)`, `test (3.12)`, `test (3.13)`) have `steps=0` due to the GitHub Actions billing block — no green CI is claimed for them; the last green CI run is `50697365650` on `419ecce`).
- Local suite around the controller (`tests/test_ai_team_telegram_controller.py`, `tests/test_ai_team_service.py`, `tests/test_telegram_smoke_script.py`) is green inside the full run of **1038 passed, 309 subtests** at `2d3287c` (Python 3.11.2, pytest 9.2.0, ruff 0.17.8; `pytest -m soak -q` 1 passed, `pytest -m integration -q` 38 passed); `Retry-After` handling in the controller is overflow-safe as of `3c2c8ff` (huge/negative/non-numeric hints fall back to the bounded 180s poll delay).
- The live 9-point checklist below remains **owner-run only**; until it is performed and recorded, no live integration is claimed: **LIVE TELEGRAM VERIFIED=нет** and **LIVE FREE ROUTER VERIFIED=нет** (no Telegram or LLM network calls have been made from the sandbox).

## Default: offline regression tests

Use the normal isolated test suite first; it uses fixtures and fake Telegram APIs and never contacts Telegram:

```bash
python -m pytest -q tests/test_ai_team_telegram_controller.py tests/test_ai_team_service.py tests/test_telegram_smoke_script.py
python scripts/telegram_controller_soak.py --run --iterations 2000
```

The second command is a bounded, temporary-state **offline persistence soak**. It refuses to run without `--run`, accepts at most 2,000 fake updates, and its API double raises if any API method is called. It exercises inbox/offset persistence, record cap, same-process/restart deduplication, and stale redelivery after the oldest inbox record is evicted; it is not a Telegram or production soak.

## Ready-made opt-in runner script

Script: `python scripts/telegram_smoke_test.py` (`scripts/telegram_smoke_test.py`).

- **Default (no `--run`, or `--preflight`) is strictly offline:** it prints the 9-point owner checklist and evaluates the local preflight gates (acknowledgement variable, isolated non-symlink `XDG_CONFIG_HOME`/`XDG_STATE_HOME` that are not real `~/.config` or `~/.local/state`, disposable Git root distinct from the AI TEAM checkout, bot config via `load_config()` with `0600`/private mode and no symlink, free-only policy via `load_policy()`). It never opens sockets and never starts a controller, so CI and sandbox runs cannot contact Telegram.
- **`--run` refuses (exit code 2) unless every gate above is met**, including the exact `AI_TEAM_TELEGRAM_SMOKE=I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT` acknowledgement. A missing free-route policy is allowed and intentionally tests the fail-closed `/new` behaviour (step 5). Policy with `router_paid_routes`, `tookenclub` or non-allow-listed models is rejected.
- When all gates pass, `--run --project-root /path/to/disposable-project --duration 600` starts the controller **from the AI TEAM installation code** (`ai_team/telegram_controller.py` from `TEAM_ROOT` with `PYTHONPATH` pointing at the installation and `cwd`/`--root` set to the disposable project), shows the 9-point checklist to the owner and stops its own child with `SIGINT` when `--duration` elapses or you press `Ctrl+C`. `--duration` is restricted to `10..1800` seconds (no `inf`/`nan`). Bot token values are never printed and are redacted from child diagnostics; `main()` startup errors are also redacted.
- The script **never** assigns `INTEGRATION TESTED` or `DEVICE VERIFIED` on its own: those come only from the owner's verified manual record below.

Commands for the owner on their own machine (NOT run by CI, NOT run in the sandbox):

```bash
export AI_TEAM_TELEGRAM_SMOKE=I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT
export XDG_CONFIG_HOME="$HOME/.cache/ai-team-telegram-smoke/config"
export XDG_STATE_HOME="$HOME/.cache/ai-team-telegram-smoke/state"
python /path/to/ai-team/scripts/telegram_smoke_test.py --preflight --project-root "$HOME/.cache/ai-team-telegram-smoke/project"
python /path/to/ai-team/scripts/telegram_smoke_test.py --run --project-root "$HOME/.cache/ai-team-telegram-smoke/project" --duration 600
```

## Live-test safety gate

Proceed only if all of the following are true:

- You created a **separate test bot** with BotFather and a private chat for the owner test account. Do not reuse the production bot or add the test bot to a group.
- The target is a disposable Git repository, not a real project. Keep its path and the test bot config/state in separate temporary directories.
- `XDG_CONFIG_HOME` and `XDG_STATE_HOME` point to new test-only directories, not the normal user directories.
- The smoke bot configuration contains only the test bot token and test owner's numeric ID. Do not copy production config or credentials.
- The test checkout has no production API keys. A live `/new` plan test is optional and may run only through an explicitly approved, confirmed **free** route with a dedicated test key; otherwise verify the safe refusal.
- Do not click task actions that execute Codex, apply patches, or resume code-changing work. `/new` only tests planning; it must not be followed by execution. Do not enable paid routes or paid fallbacks.

Set an explicit acknowledgement before starting:

```bash
export AI_TEAM_TELEGRAM_SMOKE=I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT
export XDG_CONFIG_HOME="$HOME/.cache/ai-team-telegram-smoke/config"
export XDG_STATE_HOME="$HOME/.cache/ai-team-telegram-smoke/state"
mkdir -p "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$HOME/.cache/ai-team-telegram-smoke/project"
chmod 700 "$XDG_CONFIG_HOME" "$XDG_STATE_HOME"
cd "$HOME/.cache/ai-team-telegram-smoke/project"
git init
```

Create the test bot config in the isolated config directory (the token is entered through the hidden prompt):

```bash
python /path/to/ai-team/scripts/configure_telegram.py
chmod 600 "$XDG_CONFIG_HOME/ai-team/telegram-controller.json"
```

If the exact acknowledgement variable is absent, **do not run the live checklist**. Start the controller from the disposable repository and the AI TEAM installation:

```bash
test "$AI_TEAM_TELEGRAM_SMOKE" = I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT
/path/to/ai-team/scripts/ai-team-telegram
```

Stop with Ctrl+C. The polling lock prevents another controller using the same test state from starting a competing poller. Never point `XDG_*` at production locations to get around a missing test configuration.

## Owner-run command checklist

Send each command from the private owner chat and record the response and approximate time. The controller must be running with the test bot above.

1. `/start` — menu and command list.
2. `/status`, `/dashboard`, `/supervisor` — current runtime status; stopped/unknown states must not be shown as running.
3. `/tasks`, `/models`, `/routes`, `/quota`, `/doctor` — read-only diagnostics; no keys or secret values in replies.
4. Tap refresh/navigation callbacks, then reuse an old confirmation callback. Stale or replayed `exec/apply/delete/cancel` confirmations must be rejected.
5. Send `/new`, then a harmless request such as “Create a plan to add a one-line README note.” If no confirmed free route is configured, the bot must fail closed without a provider request. If a test-only free route is configured, verify only the plan is created; **do not execute it**.
6. Check `/queue` while the plan is queued/running and after completion/failure. The queue and owner notification should be consistent.
7. Temporarily interrupt connectivity, restore it, and verify bounded reconnect behavior without duplicate processing or command execution.
8. Stop and restart the controller using the service commands. Verify saved offset/inbox recovery, no automatic replay of uncertain queued actions, and a single active poller. Repeat a received-but-unprocessed update only if the fixture permits a safe, observable test.
9. Check owner authorization with a second non-owner account: it must not receive replies or trigger actions. Do not place the bot in a group.

## Evidence and cleanup

Record the test date, AI TEAM revision, Python version, test-bot identity (not token), disposable project path, commands attempted, and outcomes. Redact the bot token and all keys. Clearly distinguish successful offline tests from live Telegram verification.

After stopping the controller, inspect the dedicated test state and logs, then remove only the temporary smoke-test directories you created. Never delete production state or user tasks. If a step fails, retain the diagnostic evidence in the temporary test area and do not report device or production readiness.
