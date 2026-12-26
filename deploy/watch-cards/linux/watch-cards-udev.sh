#!/bin/sh
# Called by udev as root: watch-cards-udev <kernel device name> (for example sdb1).
# Waits briefly for the mount, finds the desktop user, then runs the same
# `photo watch-cards <mount>` command as the macOS watcher (GSD-310).
set -u

DEV="${1:-}"
[ -n "$DEV" ] || exit 0

PHOTO_BIN="@PHOTO_BIN@"
if [ ! -x "$PHOTO_BIN" ]; then
  PHOTO_BIN=$(command -v photo 2>/dev/null || true)
fi
[ -n "$PHOTO_BIN" ] || exit 0

MOUNT=""
i=0
while [ "$i" -lt 20 ]; do
  MOUNT=$(findmnt -n -o TARGET --source "/dev/$DEV" 2>/dev/null | head -n 1 || true)
  [ -n "$MOUNT" ] && break
  i=$((i + 1))
  sleep 0.25
done
[ -n "$MOUNT" ] || exit 0

case "$MOUNT" in
  /|/boot|/boot/*|/usr|/usr/*|/var|/var/*|/home|/home/*|/System|/System/*)
    exit 0
    ;;
esac

USER_NAME=""
case "$MOUNT" in
  /run/media/*/*)
    USER_NAME=$(printf '%s' "$MOUNT" | cut -d/ -f4)
    ;;
  /media/*)
    USER_NAME=$(printf '%s' "$MOUNT" | cut -d/ -f3)
    ;;
esac
if [ -z "$USER_NAME" ] || ! id "$USER_NAME" >/dev/null 2>&1; then
  USER_NAME=$(stat -c %U "$MOUNT" 2>/dev/null || true)
fi
if [ -z "$USER_NAME" ] || [ "$USER_NAME" = "root" ]; then
  USER_NAME=$(loginctl list-sessions --no-legend 2>/dev/null | awk 'NR==1 {print $3}' || true)
fi
if [ -z "$USER_NAME" ] || [ "$USER_NAME" = "root" ] || ! id "$USER_NAME" >/dev/null 2>&1; then
  exit 0
fi

USER_HOME=$(getent passwd "$USER_NAME" 2>/dev/null | cut -d: -f6 || true)
[ -n "$USER_HOME" ] || USER_HOME="/home/$USER_NAME"
LOG="$USER_HOME/.local/share/domestic-soul-sniper/cards/watch.log"
mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
chown "$USER_NAME" "$(dirname "$LOG")" 2>/dev/null || true

# Prefer a transient systemd unit as the desktop user; fall back to a detached
# command if systemd-run is unavailable or refuses.
if command -v systemd-run >/dev/null 2>&1; then
  if systemd-run --quiet --collect --no-block --uid="$USER_NAME" \
      --unit="domestic-soul-sniper-watch-$DEV" \
      "$PHOTO_BIN" watch-cards "$MOUNT" >>"$LOG" 2>&1; then
    exit 0
  fi
fi

nohup su -s /bin/sh "$USER_NAME" -c "exec \"$PHOTO_BIN\" watch-cards \"$MOUNT\"" \
  >>"$LOG" 2>&1 </dev/null >/dev/null 2>&1 &
exit 0
