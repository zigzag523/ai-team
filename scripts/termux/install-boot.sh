#!/usr/bin/env sh
# Install the AI Team Termux:Boot hook into ~/.termux/boot/.
# Requires the Termux:Boot app for execution at device startup; without it the
# hook file is harmless and the service can still be started manually.
#
# The install is atomic (temp file + mv) and verifies the copied hook with
# `sh -n` before replacing the previous hook.  Exit codes: 0 ok, 1 stage
# failure, 2 usage/invalid source.
set -u

die() {
  echo "[FAIL] stage=$1 rc=$2: $3" >&2
  exit "$2"
}

AI_TEAM_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)" \
  || die "preflight" 1 "Cannot resolve AI TEAM root"
BOOT_DIR="${HOME}/.termux/boot"
SOURCE="$AI_TEAM_ROOT/scripts/termux/boot/50-ai-team.sh"
TARGET="$BOOT_DIR/50-ai-team.sh"
TMP=""

cleanup() {
  if [ -n "$TMP" ]; then rm -f "$TMP"; fi
}
trap cleanup EXIT HUP INT TERM

if [ ! -e "$SOURCE" ]; then
  die "preflight" 1 "Не найден источник: $SOURCE"
fi
if [ -L "$SOURCE" ]; then
  die "preflight" 1 "Источник не должен быть символьной ссылкой: $SOURCE"
fi
if [ ! -f "$SOURCE" ]; then
  die "preflight" 1 "Источник не является обычным файлом: $SOURCE"
fi

if ! mkdir -p "$BOOT_DIR"; then
  die "install" 1 "Cannot create $BOOT_DIR"
fi
if ! chmod 700 "$BOOT_DIR"; then
  die "install" 1 "Cannot restrict $BOOT_DIR to 0700"
fi

TMP="$BOOT_DIR/.50-ai-team.sh.$$"
if ! cp "$SOURCE" "$TMP"; then
  die "install" 1 "Cannot copy hook to $TMP"
fi
if ! chmod 700 "$TMP"; then
  die "install" 1 "Cannot set 0700 on $TMP"
fi
if ! sh -n "$TMP"; then
  die "verify" 1 "Copied hook has a shell syntax error"
fi
if ! mv -f "$TMP" "$TARGET"; then
  die "install" 1 "Cannot replace $TARGET"
fi
TMP=""

echo "[OK] Hook installed: $TARGET"
echo "[OK] Source: $SOURCE"
if command -v termux-wake-lock >/dev/null 2>&1; then
  echo "[OK] termux-wake-lock: available"
else
  echo "[WARN] termux-wake-lock not found (install termux-api); boot will continue without it."
fi
echo "[INFO] Open the Termux:Boot app once after installation, otherwise Android"
echo "[INFO] will not run the hook at boot. The service can still be started manually:"
echo "       sh \"$AI_TEAM_ROOT/scripts/ai-team-service\" --project-root \"$HOME\" start"
echo "[INFO] Check: AI_TEAM_ROOT=$AI_TEAM_ROOT scripts/ai-team-service doctor"
echo "[INFO] 24/7 is not guaranteed by Termux:Boot alone; battery optimisation may"
echo "[INFO] stop background processes. Use doctor/status after reboot for the truth."