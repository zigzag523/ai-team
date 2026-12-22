#!/usr/bin/env sh
# One-command AI TEAM install, check, autostart setup and launch for Termux.
#
# Usage (inside checkout):
#   sh scripts/termux/setup.sh [--project-root DIR] [--branch NAME]
#                              [--with-tests] [--no-pkg] [--no-autostart] [--no-start]
#
# Safety guarantees:
# - Never overwrites existing .env files or prints secret values.
# - Never enables paid providers or runs LLM/network probes.
# - Creates config/state directories with owner-only permissions (0700/0600).
# - Safe to re-run (idempotent).
set -eu

REPO_URL="${AI_TEAM_REPO_URL:-https://github.com/zigzag523/ai-team.git}"
AI_TEAM_ROOT="${AI_TEAM_ROOT:-}"
PROJECT_ROOT="${AI_TEAM_PROJECT_ROOT:-}"
BRANCH=""
WITH_TESTS=0
DO_PKG=1
DO_AUTOSTART=1
DO_START=1

usage() {
  cat <<'EOF'
Usage: sh scripts/termux/setup.sh [options]

Options:
  --project-root DIR   Target project directory managed by AI TEAM (default: AI_TEAM_ROOT)
  --root DIR           Install/checkout directory for AI TEAM (default: script repo or $HOME/ai-team)
  --branch NAME        Git branch to clone when bootstrapping a fresh checkout
  --with-tests         Install requirements-dev.txt (pytest) for offline validation
  --no-pkg             Skip Termux `pkg install` step
  --no-autostart       Skip Termux:Boot autostart installation
  --no-start           Prepare and verify only; do not start the Supervisor
  -h, --help           Show this help and exit
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --project-root)
      [ "$#" -gt 1 ] || { echo "Missing value for --project-root" >&2; exit 2; }
      PROJECT_ROOT="$2"; shift 2 ;;
    --project-root=*)
      PROJECT_ROOT="${1#--project-root=}"; shift ;;
    --root)
      [ "$#" -gt 1 ] || { echo "Missing value for --root" >&2; exit 2; }
      AI_TEAM_ROOT="$2"; shift 2 ;;
    --root=*)
      AI_TEAM_ROOT="${1#--root=}"; shift ;;
    --branch)
      [ "$#" -gt 1 ] || { echo "Missing value for --branch" >&2; exit 2; }
      BRANCH="$2"; shift 2 ;;
    --branch=*)
      BRANCH="${1#--branch=}"; shift ;;
    --with-tests)
      WITH_TESTS=1; shift ;;
    --no-pkg)
      DO_PKG=0; shift ;;
    --no-autostart)
      DO_AUTOSTART=0; shift ;;
    --no-start)
      DO_START=0; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

IS_TERMUX=0
case "${PREFIX:-}" in
  *com.termux*) IS_TERMUX=1 ;;
esac

# Detect existing checkout when invoked as scripts/termux/setup.sh.
if [ -z "$AI_TEAM_ROOT" ]; then
  SCRIPT_PATH="$0"
  if [ -f "$SCRIPT_PATH" ]; then
    CANDIDATE="$(CDPATH= cd -- "$(dirname -- "$SCRIPT_PATH")/../.." 2>/dev/null && pwd || true)"
    if [ -n "$CANDIDATE" ] && [ -f "$CANDIDATE/scripts/ai-team-service" ] && [ -f "$CANDIDATE/llm_router.py" ]; then
      AI_TEAM_ROOT="$CANDIDATE"
    fi
  fi
fi
if [ -z "$AI_TEAM_ROOT" ]; then
  AI_TEAM_ROOT="$HOME/ai-team"
fi

if [ "$IS_TERMUX" -eq 1 ] && [ "$DO_PKG" -eq 1 ] && command -v pkg >/dev/null 2>&1; then
  echo "== Termux packages =="
  pkg update -y
  pkg install python git gh -y
fi

PYTHON_BIN="${PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Python 3.11+ is required but not found." >&2
  exit 1
fi
"$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11+ is required")'

if [ ! -f "$AI_TEAM_ROOT/scripts/ai-team-service" ]; then
  if [ -e "$AI_TEAM_ROOT" ] && [ ! -d "$AI_TEAM_ROOT/.git" ]; then
    echo "Target path exists and is not an AI TEAM checkout: $AI_TEAM_ROOT" >&2
    exit 1
  fi
  echo "== Cloning AI TEAM into $AI_TEAM_ROOT =="
  if [ -n "$BRANCH" ]; then
    git clone --branch "$BRANCH" "$REPO_URL" "$AI_TEAM_ROOT"
  else
    git clone "$REPO_URL" "$AI_TEAM_ROOT"
  fi
fi

if [ -z "$PROJECT_ROOT" ]; then
  PROJECT_ROOT="$AI_TEAM_ROOT"
fi
if [ ! -d "$PROJECT_ROOT" ]; then
  echo "Target project directory does not exist: $PROJECT_ROOT" >&2
  echo "Create it first or pass an existing path with --project-root." >&2
  exit 2
fi

if [ "$WITH_TESTS" -eq 1 ]; then
  echo "== Installing dev dependencies (pytest) =="
  "$PYTHON_BIN" -m pip install -r "$AI_TEAM_ROOT/requirements-dev.txt"
fi

# Ensure private XDG config/state directories and initial empty .env template.
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/ai-team"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/ai-team"
mkdir -p "$CONFIG_DIR" "$STATE_DIR"
chmod 700 "$CONFIG_DIR" "$STATE_DIR"

ENV_FILE="$CONFIG_DIR/.env"
if [ ! -e "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ] && [ -f "$AI_TEAM_ROOT/.env.example" ]; then
  umask 077
  cp "$AI_TEAM_ROOT/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  echo "[OK] Created template env file: $ENV_FILE (fill free API keys only)"
fi

echo "== Offline health check =="
PYTHON="$PYTHON_BIN" "$PYTHON_BIN" "$AI_TEAM_ROOT/scripts/health_check.py"

if [ "$IS_TERMUX" -eq 1 ] && [ "$DO_AUTOSTART" -eq 1 ]; then
  echo "== Installing Termux:Boot autostart =="
  PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$PROJECT_ROOT" install-autostart
fi

if [ "$DO_START" -eq 1 ]; then
  echo "== Validating required AI Team configuration =="
  PYTHONPATH="$AI_TEAM_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -c '
import sys
from ai_team.config_health import format_preflight, preflight_report
report = preflight_report()
for line in format_preflight(report):
    print(line)
if (report.get("verdict") == "errors"
        or not report.get("policy_ok") or not report.get("router_ok")):
    print("[FAIL] Required configuration is missing or invalid; startup refused.", file=sys.stderr)
    raise SystemExit(1)
'
  echo "== Starting AI TEAM Supervisor =="
  PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$PROJECT_ROOT" start

  echo "== Waiting up to 20 seconds for Supervisor and components =="
  READY=0
  ATTEMPT=0
  while [ "$ATTEMPT" -lt 20 ]; do
    if STATUS_OUTPUT=$(PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$PROJECT_ROOT" status 2>&1); then
      printf '%s\\n' "$STATUS_OUTPUT"
      case "$STATUS_OUTPUT" in
        *"Диспетчер:"*"Telegram:"*"Статус: здоров."*)
          READY=1
          break
          ;;
      esac
    else
      printf '%s\\n' "$STATUS_OUTPUT"
    fi
    ATTEMPT=$((ATTEMPT + 1))
    if [ "$ATTEMPT" -lt 20 ]; then sleep 1; fi
  done
  if [ "$READY" -ne 1 ]; then
    echo "[FAIL] AI TEAM did not become healthy within 20 seconds." >&2
    PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" --project-root "$PROJECT_ROOT" logs || true
    exit 1
  fi
else
  echo "[OK] Setup completed (--no-start). Start later with:"
  echo "  sh \"$AI_TEAM_ROOT/scripts/ai-team-service\" --project-root \"$PROJECT_ROOT\" start"
fi
