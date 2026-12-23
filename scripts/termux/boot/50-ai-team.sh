#!/data/data/com.termux/files/usr/bin/sh
# AI Team Termux:Boot hook — starts the independent Supervisor on Android boot.
#
# Honest limitations (AUTONOMY 3.0 §7): this script can start the service and
# hold a wake lock, but Android vendor battery optimisation, forced app stops
# and background-execution limits may still kill processes. Nothing here can
# guarantee 24/7 operation; run `scripts/ai-team-service doctor` after boot to
# verify the actual state on the device.
#
# Configuration:
#   AI_TEAM_ROOT          checkout path (default: $HOME/ai-team)
#   AI_TEAM_PROJECT_ROOT  target project (default: $HOME)
#
# Exit codes: the service's real exit code is preserved (127 when the service
# entry point is missing/not executable).  The boot log records the stage and
# the final status; failures are not swallowed.
set -eu

CONFIG_FILE="${HOME}/.config/ai-team/service.env"
if [ -f "$CONFIG_FILE" ] && [ ! -L "$CONFIG_FILE" ]; then
  . "$CONFIG_FILE"
fi
AI_TEAM_ROOT="${AI_TEAM_ROOT:-$HOME/ai-team}"
AI_TEAM_PROJECT_ROOT="${AI_TEAM_PROJECT_ROOT:-$HOME}"
LOG_FILE="${HOME}/.ai-team-boot.log"
MAX_LOG_BYTES=1048576

umask 077

# Rotate the boot log once, before appending, to prevent unbounded growth.
if [ -f "$LOG_FILE" ] && [ "$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)" -gt "$MAX_LOG_BYTES" ]; then
  mv -f "$LOG_FILE" "$LOG_FILE.1" 2>/dev/null || true
fi

{
  printf '[%s] AI Team Termux:Boot: starting supervisor (root=%s project=%s)\n' \
    "$(date '+%F %T')" "$AI_TEAM_ROOT" "$AI_TEAM_PROJECT_ROOT"

  if command -v termux-wake-lock >/dev/null 2>&1; then
    if termux-wake-lock; then
      printf '[%s] termux-wake-lock: held\n' "$(date '+%F %T')"
    else
      printf '[%s] WARNING: termux-wake-lock failed; continuing without optional wake lock\n' \
        "$(date '+%F %T')"
    fi
  else
    printf '[%s] WARNING: termux-wake-lock not available (continuing without it)\n' \
      "$(date '+%F %T')"
  fi

  if [ ! -x "$AI_TEAM_ROOT/scripts/ai-team-service" ]; then
    printf '[%s] ERROR: %s/scripts/ai-team-service not found or not executable\n' \
      "$(date '+%F %T')" "$AI_TEAM_ROOT"
    exit 127
  fi

  if "$AI_TEAM_ROOT/scripts/ai-team-service" \
      --project-root "$AI_TEAM_PROJECT_ROOT" start; then
    printf '[%s] AI Team Supervisor start command completed\n' "$(date '+%F %T')"
    exit 0
  else
    rc=$?
    printf '[%s] ERROR: AI Team Supervisor start failed (exit %s)\n' \
      "$(date '+%F %T')" "$rc"
    exit "$rc"
  fi
} >>"$LOG_FILE" 2>&1