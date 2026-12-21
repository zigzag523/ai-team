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
    termux-wake-lock && echo "termux-wake-lock: held"
  else
    echo "termux-wake-lock: not available (continuing without it)"
  fi
  if [ -x "$AI_TEAM_ROOT/scripts/ai-team-service" ]; then
    "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$AI_TEAM_PROJECT_ROOT" start
  else
    echo "ERROR: $AI_TEAM_ROOT/scripts/ai-team-service not found or not executable"
    exit 1
  fi
} >>"$LOG_FILE" 2>&1 || true

exit 0
