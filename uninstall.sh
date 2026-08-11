#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_FILE="$HOME/.local/share/applications/bandwidth-limiter.desktop"

echo "Running Bandwidth Limiter uninstallation..."

# 1. Stop background daemon and reset kernel network state
"$SCRIPT_DIR/stop_daemon.sh"

# 2. Remove desktop shortcut if installed
if [ -f "$DESKTOP_FILE" ]; then
    rm -f "$DESKTOP_FILE"
    echo "Removed desktop shortcut: $DESKTOP_FILE"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$HOME/.local/share/applications" || true
fi

echo "Uninstall complete."
