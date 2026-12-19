#!/bin/sh
# Install the Linux udev rule and watcher script for card auto-launch (GSD-310).
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ "$(id -u)" -ne 0 ]; then
  echo "run with sudo: sudo $0 [path-to-photo]" >&2
  exit 1
fi

PHOTO_BIN="${1:-${PHOTO_BIN:-}}"
if [ -z "$PHOTO_BIN" ]; then
  PHOTO_BIN=$(command -v photo 2>/dev/null || true)
fi
if [ -z "$PHOTO_BIN" ] || [ ! -x "$PHOTO_BIN" ]; then
  echo "photo CLI not found; pass its full path: sudo $0 /path/to/photo" >&2
  exit 1
fi

LIB_DIR="/usr/local/lib/domestic-soul-sniper"
RULE_DIR="/etc/udev/rules.d"
SCRIPT="$LIB_DIR/watch-cards-udev"
RULE="$RULE_DIR/99-domestic-soul-sniper-cards.rules"

install -d "$LIB_DIR"
esc() {
  printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}
sed \
  -e "s|@PHOTO_BIN@|$(esc "$PHOTO_BIN")|g" \
  "$HERE/watch-cards-udev.sh" > "$SCRIPT"
chmod 755 "$SCRIPT"

install -m 644 "$HERE/99-domestic-soul-sniper-cards.rules" "$RULE"
if command -v udevadm >/dev/null 2>&1; then
  udevadm control --reload-rules || true
  udevadm trigger --subsystem-match=block || true
fi

echo "installed udev rule: $RULE"
echo "installed watcher script: $SCRIPT (photo: $PHOTO_BIN)"
echo "uninstall with: sudo $HERE/uninstall.sh"
