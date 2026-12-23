#!/usr/bin/env sh
# One-command AI TEAM install, check, autostart setup and launch for Termux.
#
# Usage (inside checkout):
#   sh scripts/termux/setup.sh [--project-root DIR] [--root DIR]
#                              [--branch NAME] [--with-tests] [--no-pkg]
#                              [--no-autostart] [--no-start]
#                              [--ready-timeout SECONDS]
#
# Safety guarantees:
# - Never overwrites existing .env files or prints secret values.
# - Never enables paid providers or runs LLM/network probes.
# - Creates config/state directories with owner-only permissions (0700/0600).
# - Safe to re-run (idempotent).
# - Every failure prints the stage and preserves the command's exit code.
#   Our own validation failures use 1 (usage errors use 2).
set -u

REPO_URL="${AI_TEAM_REPO_URL:-https://github.com/zigzag523/ai-team.git}"
AI_TEAM_ROOT="${AI_TEAM_ROOT:-}"
PROJECT_ROOT="${AI_TEAM_PROJECT_ROOT:-}"
BRANCH=""
WITH_TESTS=0
DO_PKG=1
DO_AUTOSTART=1
DO_START=1
READY_TIMEOUT=20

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
  --ready-timeout N    Seconds to wait for the first healthy status (default: 20)
  -h, --help           Show this help and exit
EOF
}

die() {
  # die STAGE RC MESSAGE
  echo "[FAIL] stage=$1 rc=$2: $3" >&2
  exit "$2"
}

run_stage() {
  # run_stage STAGE COMMAND [ARGS...]
  stage_name="$1"
  shift
  echo "== [$stage_name] $*"
  rc=0
  "$@" || rc=$?
  if [ "$rc" -ne 0 ]; then
    die "$stage_name" "$rc" "command failed (exit $rc)"
  fi
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --project-root)
      [ "$#" -gt 1 ] || die "parse" 2 "Missing value for --project-root"
      PROJECT_ROOT="$2"; shift 2 ;;
    --project-root=*)
      PROJECT_ROOT="${1#--project-root=}"; shift ;;
    --root)
      [ "$#" -gt 1 ] || die "parse" 2 "Missing value for --root"
      AI_TEAM_ROOT="$2"; shift 2 ;;
    --root=*)
      AI_TEAM_ROOT="${1#--root=}"; shift ;;
    --branch)
      [ "$#" -gt 1 ] || die "parse" 2 "Missing value for --branch"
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
    --ready-timeout)
      [ "$#" -gt 1 ] || die "parse" 2 "Missing value for --ready-timeout"
      case "$2" in
        ''|*[!0-9]*) die "parse" 2 "--ready-timeout must be a positive integer" ;;
      esac
      READY_TIMEOUT="$2"; shift 2 ;;
    --ready-timeout=*)
      VALUE="${1#--ready-timeout=}"
      case "$VALUE" in
        ''|*[!0-9]*) die "parse" 2 "--ready-timeout must be a positive integer" ;;
      esac
      READY_TIMEOUT="$VALUE"; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

if [ "$READY_TIMEOUT" -lt 1 ]; then
  die "parse" 2 "--ready-timeout must be a positive integer (>= 1)"
fi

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

# ---------------------------------------------------------------------------
# Stage 1: preflight (tooling, checkout, project root)
# ---------------------------------------------------------------------------
PYTHON_BIN="${PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  die "preflight" 1 "Python 3.11+ is required but not found"
fi
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 3)'; then
  die "preflight" 1 "Python 3.11+ is required ($("$PYTHON_BIN" --version 2>&1))"
fi

if [ ! -f "$AI_TEAM_ROOT/scripts/ai-team-service" ]; then
  if [ -e "$AI_TEAM_ROOT" ] && [ ! -d "$AI_TEAM_ROOT/.git" ]; then
    die "preflight" 1 "Target path exists and is not an AI TEAM checkout: $AI_TEAM_ROOT"
  fi
  echo "== [clone] Cloning AI TEAM into $AI_TEAM_ROOT =="
  if [ -n "$BRANCH" ]; then
    git clone --branch "$BRANCH" "$REPO_URL" "$AI_TEAM_ROOT" \
      || die "clone" $? "git clone failed"
  else
    git clone "$REPO_URL" "$AI_TEAM_ROOT" \
      || die "clone" $? "git clone failed"
  fi
fi

if [ -z "$PROJECT_ROOT" ]; then
  PROJECT_ROOT="$AI_TEAM_ROOT"
fi
if [ ! -d "$PROJECT_ROOT" ]; then
  die "project" 2 "Target project directory does not exist: $PROJECT_ROOT"
fi

# ---------------------------------------------------------------------------
# Stage 2: packages and dev dependencies (optional)
# ---------------------------------------------------------------------------
if [ "$IS_TERMUX" -eq 1 ] && [ "$DO_PKG" -eq 1 ] && command -v pkg >/dev/null 2>&1; then
  echo "== [packages] Termux packages =="
  run_stage packages pkg update -y
  run_stage packages pkg install python git gh -y
fi

if [ "$WITH_TESTS" -eq 1 ]; then
  if [ ! -f "$AI_TEAM_ROOT/requirements-dev.txt" ]; then
    die "deps" 1 "requirements-dev.txt not found in $AI_TEAM_ROOT"
  fi
  run_stage deps "$PYTHON_BIN" -m pip install -r "$AI_TEAM_ROOT/requirements-dev.txt"
fi

# ---------------------------------------------------------------------------
# Stage 3: private config/state and .env template
# ---------------------------------------------------------------------------
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/ai-team"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/ai-team"
if ! mkdir -p "$CONFIG_DIR" "$STATE_DIR"; then
  die "config" 1 "Cannot create config/state directories"
fi
if ! chmod 700 "$CONFIG_DIR" "$STATE_DIR"; then
  die "config" 1 "Cannot restrict config/state permissions to 0700"
fi

ENV_FILE="$CONFIG_DIR/.env"
if [ ! -e "$ENV_FILE" ] && [ ! -L "$ENV_FILE" ] && [ -f "$AI_TEAM_ROOT/.env.example" ]; then
  umask 077
  if ! cp "$AI_TEAM_ROOT/.env.example" "$ENV_FILE"; then
    die "config" 1 "Cannot create $ENV_FILE"
  fi
  chmod 600 "$ENV_FILE" || die "config" 1 "Cannot set 0600 on $ENV_FILE"
  echo "[OK] Created template env file: $ENV_FILE (fill free API keys only)"
fi

# ---------------------------------------------------------------------------
# Stage 4: offline structural/health check (read-only)
# ---------------------------------------------------------------------------
if [ ! -f "$AI_TEAM_ROOT/scripts/health_check.py" ]; then
  die "health" 1 "scripts/health_check.py not found in $AI_TEAM_ROOT"
fi
echo "== [health] Offline structural/health check =="
rc=0
PYTHON="$PYTHON_BIN" "$PYTHON_BIN" "$AI_TEAM_ROOT/scripts/health_check.py" || rc=$?
if [ "$rc" -ne 0 ]; then
  die "health" "$rc" "offline health check failed"
fi

# ---------------------------------------------------------------------------
# Stage 5: required Router/policy preflight (fail closed)
# ---------------------------------------------------------------------------
echo "== [config] Validating required AI Team configuration =="
if ! PYTHONPATH="$AI_TEAM_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -c '
from ai_team.config_health import format_preflight, preflight_report
report = preflight_report()
for line in format_preflight(report):
    print(line)
if (report.get("verdict") == "errors"
        or not report.get("policy_ok") or not report.get("router_ok")):
    import sys
    print("[FAIL] Required configuration is missing or invalid; startup refused.", file=sys.stderr)
    raise SystemExit(1)
'; then
  die "config" 1 "required configuration is missing or invalid; startup refused"
fi

# ---------------------------------------------------------------------------
# Stage 6: Termux:Boot autostart (mandatory unless disabled)
# ---------------------------------------------------------------------------
if [ "$IS_TERMUX" -eq 1 ] && [ "$DO_AUTOSTART" -eq 1 ]; then
  echo "== [autostart] Installing Termux:Boot autostart =="
  rc=0
  env PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" \
    --project-root "$PROJECT_ROOT" install-autostart || rc=$?
  if [ "$rc" -ne 0 ]; then
    die "autostart" "$rc" "install-autostart failed"
  fi
fi

# ---------------------------------------------------------------------------
# Stage 7: start and bounded readiness wait
# ---------------------------------------------------------------------------
if [ "$DO_START" -eq 0 ]; then
  echo "== [doctor] Informational doctor check =="
  env PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" \
    --project-root "$PROJECT_ROOT" doctor || true
  echo "[OK] Setup completed (--no-start). Start later with:"
  echo "  sh \"$AI_TEAM_ROOT/scripts/ai-team-service\" --project-root \"$PROJECT_ROOT\" start"
  exit 0
fi

echo "== [start] Starting AI TEAM Supervisor =="
rc=0
env PYTHON="$PYTHON_BIN" sh "$AI_TEAM_ROOT/scripts/ai-team-service" \
  --project-root "$PROJECT_ROOT" start || rc=$?
if [ "$rc" -ne 0 ]; then
  die "start" "$rc" "Supervisor start failed"
fi

echo "== [readiness] Waiting up to ${READY_TIMEOUT}s for Supervisor and components =="
READY=0
ATTEMPT=0
while [ "$ATTEMPT" -lt "$READY_TIMEOUT" ]; do
  STATUS_OUTPUT=$(env PYTHON="$PYTHON_BIN" \
    sh "$AI_TEAM_ROOT/scripts/ai-team-service" \
    --project-root "$PROJECT_ROOT" status 2>&1)
  STATUS_RC=$?
  printf '%s\n' "$STATUS_OUTPUT"
  if [ "$STATUS_RC" -eq 0 ]; then
    case "$STATUS_OUTPUT" in
      *"Диспетчер:"*"Telegram:"*"Статус: здоров."*)
        READY=1
        break
        ;;
    esac
  fi
  ATTEMPT=$((ATTEMPT + 1))
  if [ "$ATTEMPT" -lt "$READY_TIMEOUT" ]; then sleep 1; fi
done

if [ "$READY" -ne 1 ]; then
  echo "== [readiness] Recent logs ==" >&2
  env PYTHON="$PYTHON_BIN" \
    sh "$AI_TEAM_ROOT/scripts/ai-team-service" \
    --project-root "$PROJECT_ROOT" logs >&2 || true
  die "readiness" 1 "AI TEAM did not become healthy within ${READY_TIMEOUT} seconds"
fi

echo "== [status] Final status =="
rc=0
env PYTHON="$PYTHON_BIN" \
  sh "$AI_TEAM_ROOT/scripts/ai-team-service" \
  --project-root "$PROJECT_ROOT" status || rc=$?
if [ "$rc" -ne 0 ]; then
  die "status" "$rc" "final status check failed"
fi

echo "[OK] Setup completed: Supervisor is healthy (stages=start/readiness/status)."