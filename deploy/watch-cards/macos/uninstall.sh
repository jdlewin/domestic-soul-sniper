#!/bin/sh
# Remove the macOS LaunchAgent for the card watcher (GSD-310).
set -eu

LABEL="com.domestic-soul-sniper.watch-cards"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
rm -f "$PLIST"
echo "removed $LABEL (state stays in ~/.local/share/domestic-soul-sniper/cards)"
