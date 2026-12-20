#!/usr/bin/env sh
# Install the AI Team Termux:Boot hook into ~/.termux/boot/.
# Requires the Termux:Boot app for execution at device startup; without it the
# hook file is harmless and the service can still be started manually.
set -eu
AI_TEAM_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
BOOT_DIR="${HOME}/.termux/boot"
SOURCE="$AI_TEAM_ROOT/scripts/termux/boot/50-ai-team.sh"

if [ ! -f "$SOURCE" ]; then
  echo "Не найден источник: $SOURCE" >&2
  exit 1
fi

mkdir -p "$BOOT_DIR"
chmod 700 "$BOOT_DIR"
cp "$SOURCE" "$BOOT_DIR/50-ai-team.sh"
chmod 700 "$BOOT_DIR/50-ai-team.sh"

echo "Установлено: $BOOT_DIR/50-ai-team.sh"
if command -v termux-wake-lock >/dev/null 2>&1; then
  echo "termux-wake-lock: доступен"
else
  echo "ВНИМАНИЕ: termux-wake-lock не найден (пакет termux-api)."
fi
if [ -d "${HOME}/.termux/boot" ] && command -v termux-boot >/dev/null 2>&1; then
  echo "Termux:Boot обнаружен; хук выполнится при следующей загрузке Android."
else
  echo "Установи приложение Termux:Boot (F-Droid), чтобы хук выполнялся при загрузке."
fi
echo "Проверка: AI_TEAM_ROOT=$AI_TEAM_ROOT scripts/ai-team-service doctor"
