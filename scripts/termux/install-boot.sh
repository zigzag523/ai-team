#!/usr/bin/env sh
# Install the AI Team Termux:Boot hook into ~/.termux/boot/.
# Requires the Termux:Boot app for execution at device startup; without it the
# hook file is harmless and the service can still be started manually.
#
# Usage:
#   scripts/termux/install-boot.sh [--project-root /path/to/git/project]
#
# If --project-root (or AI_TEAM_PROJECT_ROOT) is given, it is saved to
# ${XDG_CONFIG_HOME:-$HOME/.config}/ai-team/service.env (mode 0600, no secrets),
# which scripts/termux/boot/50-ai-team.sh reads on non-interactive Android boot.
set -eu
AI_TEAM_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
PROJECT_ARG="${AI_TEAM_PROJECT_ROOT:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --project-root)
      if [ "$#" -lt 2 ]; then
        echo "Нужен путь после --project-root" >&2
        exit 2
      fi
      PROJECT_ARG="$2"
      shift 2
      ;;
    --project-root=*)
      PROJECT_ARG="${1#--project-root=}"
      shift
      ;;
    -h|--help)
      echo "Usage: scripts/termux/install-boot.sh [--project-root PATH]"
      exit 0
      ;;
    *)
      echo "Неизвестный аргумент: $1" >&2
      exit 2
      ;;
  esac
done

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

if [ -n "$PROJECT_ARG" ]; then
  if [ ! -d "$PROJECT_ARG" ]; then
    echo "Проект не существует или не каталог: $PROJECT_ARG" >&2
    exit 1
  fi
  RESOLVED_PROJECT="$(CDPATH= cd -- "$PROJECT_ARG" && pwd -P)"
  ENV_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/ai-team"
  ENV_FILE="$ENV_DIR/service.env"
  mkdir -p "$ENV_DIR"
  chmod 700 "$ENV_DIR"
  TMP_ENV="$ENV_DIR/.service.env.tmp.$$"
  {
    printf 'AI_TEAM_ROOT="%s"\n' "$AI_TEAM_ROOT"
    printf 'AI_TEAM_PROJECT_ROOT="%s"\n' "$RESOLVED_PROJECT"
  } >"$TMP_ENV"
  chmod 600 "$TMP_ENV"
  mv -f "$TMP_ENV" "$ENV_FILE"
  echo "Сохранён project root ($RESOLVED_PROJECT) в $ENV_FILE (0600)"
fi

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
echo "Проверка: AI_TEAM_ROOT=$AI_TEAM_ROOT $AI_TEAM_ROOT/scripts/ai-team-service doctor"
