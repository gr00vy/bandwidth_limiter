#!/usr/bin/env bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$HOME/.local/share/applications"
DESKTOP_FILE="$DESKTOP_DIR/bandwidth-limiter.desktop"

mkdir -p "$DESKTOP_DIR"

cat <<EOF > "$DESKTOP_FILE"
[Desktop Entry]
Name=Bandwidth Limiter
Comment=Per-application network bandwidth and rate limiter for Linux
Exec=bash -c "cd '$SCRIPT_DIR' && ./run.sh"
Icon=network-transmit-receive-symbolic
Terminal=false
Type=Application
Categories=Network;Monitor;System;
StartupWMClass=org.bandwidthlimiter.app
EOF

chmod +x "$DESKTOP_FILE"
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" || true
fi

echo "Bandwidth Limiter desktop shortcut installed to $DESKTOP_FILE"
