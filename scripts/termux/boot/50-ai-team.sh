#!/data/data/com.termux/files/usr/bin/sh
# AI Team Termux:Boot hook — starts the independent Supervisor on Android boot.
#
# Honest limitations (AUTONOMY 3.0 §7): this script can start the service and
# hold a wake lock, but Android vendor battery optimisation, forced app stops
# and background-execution limits may still kill processes. Nothing here can
# guarantee 24/7 operation; run `scripts/ai-team-service doctor` after boot to
# verify the actual state on the device.
#
# Configuration (Termux:Boot runs non-interactively, so ~/.bashrc is NOT read):
#   service.env           ${XDG_CONFIG_HOME:-$HOME/.config}/ai-team/service.env
#                         (written by scripts/ai-team-service install-autostart
#                          or scripts/termux/install-boot.sh --project-root ...)
#   AI_TEAM_ROOT          checkout path of AI TEAM (default: $HOME/ai-team)
#   AI_TEAM_PROJECT_ROOT  target Git project (default: directory of AI_TEAM_ROOT
#                         via cd, i.e. $AI_TEAM_ROOT)
LOG_FILE="${HOME:-/data/data/com.termux/files/home}/.ai-team-boot.log"

{
  echo "[ $(date '+%F %T') ] AI Team Termux:Boot: starting supervisor"
  ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/ai-team/service.env"
  if [ -f "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ]; then
    . "$ENV_FILE"
    echo "service.env loaded: $ENV_FILE"
  else
    echo "service.env absent (or symlink skipped): using environment/defaults"
  fi

  AI_TEAM_ROOT="${AI_TEAM_ROOT:-$HOME/ai-team}"
  export AI_TEAM_ROOT

  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock && echo "termux-wake-lock: held"
  else
    echo "termux-wake-lock: not available (continuing without it)"
  fi

  if [ ! -x "$AI_TEAM_ROOT/scripts/ai-team-service" ]; then
    echo "ERROR: $AI_TEAM_ROOT/scripts/ai-team-service not found or not executable"
  elif [ -n "${AI_TEAM_PROJECT_ROOT:-}" ]; then
    if [ ! -d "$AI_TEAM_PROJECT_ROOT" ]; then
      echo "ERROR: AI_TEAM_PROJECT_ROOT is not an existing directory: $AI_TEAM_PROJECT_ROOT"
    else
      AI_TEAM_PROJECT_ROOT="$(CDPATH= cd -- "$AI_TEAM_PROJECT_ROOT" && pwd -P)" || AI_TEAM_PROJECT_ROOT=""
      if [ -n "$AI_TEAM_PROJECT_ROOT" ]; then
        export AI_TEAM_PROJECT_ROOT
        cd "$AI_TEAM_PROJECT_ROOT" || true
        echo "project root: $AI_TEAM_PROJECT_ROOT"
        "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$AI_TEAM_PROJECT_ROOT" start
        echo "service start finished rc=$?"
      fi
    fi
  else
    if [ -d "$AI_TEAM_ROOT" ]; then
      cd "$AI_TEAM_ROOT" || true
    fi
    echo "project root (from $PWD after cd): $(pwd)"
    "$AI_TEAM_ROOT/scripts/ai-team-service" start
    echo "service start finished rc=$?"
  fi
} >>"$LOG_FILE" 2>&1 || true

exit 0
