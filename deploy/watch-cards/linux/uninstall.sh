#!/bin/sh
# Remove the Linux udev rule and watcher script for card auto-launch (GSD-310).
set -eu

if [ "$(id -u)" -ne 0 ]; then
  echo "run with sudo: sudo $0" >&2
  exit 1
fi

rm -f /etc/udev/rules.d/99-domestic-soul-sniper-cards.rules
rm -f /usr/local/lib/domestic-soul-sniper/watch-cards-udev
rmdir /usr/local/lib/domestic-soul-sniper 2>/dev/null || true

if command -v udevadm >/dev/null 2>&1; then
  udevadm control --reload-rules || true
fi
echo "removed Linux udev rule and watcher script"
