#!/bin/sh
# Install the macOS LaunchAgent that watches /Volumes for camera cards (GSD-310).
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO=$(CDPATH= cd -- "$HERE/../../.." && pwd)
LABEL="com.domestic-soul-sniper.watch-cards"
PORT="${PHOTO_PORT:-8000}"

PHOTO_BIN="${PHOTO_BIN:-$REPO/.venv/bin/photo}"
if [ ! -x "$PHOTO_BIN" ]; then
  PHOTO_BIN=$(command -v photo 2>/dev/null || true)
fi
if [ -z "$PHOTO_BIN" ] || [ ! -x "$PHOTO_BIN" ]; then
  echo "photo CLI not found; run this from the repo with .venv installed or set PHOTO_BIN" >&2
  exit 1
fi

esc() {
  printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST="$AGENT_DIR/$LABEL.plist"
STATE_DIR="$HOME/.local/share/domestic-soul-sniper/cards"
mkdir -p "$AGENT_DIR" "$STATE_DIR"

sed \
  -e "s|__PHOTO_BIN__|$(esc "$PHOTO_BIN")|g" \
  -e "s|__PORT__|$(esc "$PORT")|g" \
  -e "s|__HOME__|$(esc "$HOME")|g" \
  "$HERE/$LABEL.plist.template" > "$PLIST"

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo "installed $LABEL"
echo "  plist: $PLIST"
echo "  logs:  $STATE_DIR/watch.log and watch.err.log"
echo "uninstall with: $HERE/uninstall.sh"
