#!/data/data/com.termux/files/usr/bin/sh
# AI Team Termux:Boot hook — starts the independent Supervisor on Android boot.
#
# Honest limitations (AUTONOMY 3.0 §7): this script can start the service and
# hold a wake lock, but Android vendor battery optimisation, forced app stops
# and background-execution limits may still kill processes. Nothing here can
# guarantee 24/7 operation; run `scripts/ai-team-service doctor` after boot to
# verify the actual state on the device.
#
set -eu

# Configuration:
#   AI_TEAM_ROOT          checkout path (default: $HOME/ai-team)
#   AI_TEAM_PROJECT_ROOT  target project (default: unchanged)
CONFIG_FILE="${HOME}/.config/ai-team/service.env"
if [ -f "$CONFIG_FILE" ] && [ ! -L "$CONFIG_FILE" ]; then
  . "$CONFIG_FILE"
fi
AI_TEAM_ROOT="${AI_TEAM_ROOT:-$HOME/ai-team}"
AI_TEAM_PROJECT_ROOT="${AI_TEAM_PROJECT_ROOT:-$HOME}"
LOG_FILE="${HOME}/.ai-team-boot.log"

{
  echo "[ $(date '+%F %T') ] AI Team Termux:Boot: starting supervisor"
  if command -v termux-wake-lock >/dev/null 2>&1; then
    if termux-wake-lock; then
      echo "termux-wake-lock: held"
    else
      echo "WARNING: termux-wake-lock failed; continuing without optional wake lock"
    fi
  else
    echo "WARNING: termux-wake-lock not available (continuing without optional wake lock)"
  fi
  if [ -x "$AI_TEAM_ROOT/scripts/ai-team-service" ]; then
    if "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$AI_TEAM_PROJECT_ROOT" start; then
      echo "AI Team Supervisor start command completed."
    else
      rc=$?
      echo "ERROR: AI Team Supervisor start failed (exit $rc)."
      exit "$rc"
    fi
  else
    echo "ERROR: $AI_TEAM_ROOT/scripts/ai-team-service not found or not executable"
    exit 1
  fi
} >>"$LOG_FILE" 2>&1
