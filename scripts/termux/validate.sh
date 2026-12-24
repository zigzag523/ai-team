#!/usr/bin/env sh
# Offline validation for AI TEAM on Termux/Android.
set -eu

TEAM_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
PYTHON_BIN="${PYTHON:-python}"
cd "$TEAM_ROOT"

"$PYTHON_BIN" -c 'import sys; print("Python", sys.version.split()[0]); sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11+ is required")'
"$PYTHON_BIN" -m pytest --version >/dev/null 2>&1 || {
  echo "pytest is missing. Install dependencies first: python -m pip install -r requirements-dev.txt" >&2
  exit 2
}

echo "== Offline health check =="
"$PYTHON_BIN" scripts/health_check.py
"$PYTHON_BIN" -m py_compile scripts/termux/health.py
"$PYTHON_BIN" scripts/termux/health.py --root "$TEAM_ROOT" --disk-limit 100 --json >/dev/null

if [ -f "$TEAM_ROOT/scripts/termux/health.py" ]; then
  echo "== Termux fault-injection-aware health check =="
  "$PYTHON_BIN" "$TEAM_ROOT/scripts/termux/health.py" \
    --root "$TEAM_ROOT" --disk-limit 90 --json >/dev/null
fi

echo "== Full test suite =="
PYTHONPATH="$TEAM_ROOT${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m pytest -q

echo "== Shell syntax checks =="
sh -n scripts/ai-team-service scripts/termux/boot/50-ai-team.sh \
  scripts/termux/install-boot.sh scripts/termux/setup.sh scripts/termux/validate.sh

echo "== CLI smoke checks =="
"$PYTHON_BIN" -m ai_team --help >/dev/null
"$PYTHON_BIN" llm_router.py --help >/dev/null
sh scripts/ai-team-service help >/dev/null

echo "[OK] Health check, full pytest suite and CLI smoke checks passed."
