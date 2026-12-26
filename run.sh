#!/usr/bin/env bash
# Bandwidth Limiter launcher.
#
# Runs unprivileged: the virtualenv is created as the current user and the
# GUI runs as the current user. Only the kernel daemon is escalated, through
# a one-shot pkexec/sudo call to bin/bandwidth-limiter-daemon --daemonize.
# There is no nohup, no pkill, and no PID file in /tmp; the daemon owns its
# runtime files under /run/bandwidth-limiter.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

SOCKET="/run/bandwidth-limiter/daemon.sock"
LOG_FILE="/run/bandwidth-limiter/daemon.log"
VENV_PY="$DIR/.venv/bin/python3"

export PYTHONWARNINGS="ignore::DeprecationWarning"

echo "=========================================================="
echo " BandwidthLimiter - NetLimiter for Ubuntu"
echo "=========================================================="

# 1. Virtualenv as the current user (never as root).
if [ ! -x "$VENV_PY" ]; then
    echo "Creating Python virtual environment (.venv)..."
    python3 -m venv --system-site-packages "$DIR/.venv"
    "$DIR/.venv/bin/pip" install --upgrade pip setuptools >/dev/null
    if [ -f "$DIR/requirements.txt" ]; then
        "$DIR/.venv/bin/pip" install -r "$DIR/requirements.txt" >/dev/null
    else
        "$DIR/.venv/bin/pip" install psutil >/dev/null
    fi
fi

chmod +x "$DIR/bin/bandwidth-limiter-daemon" "$DIR/bin/bandwidth-limiter-gui" 2>/dev/null || true

# 2. Daemon liveness check (socket connect, not a PID file).
socket_alive() {
    python3 -c '
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(1.0)
try:
    s.connect(sys.argv[1])
except Exception:
    sys.exit(1)
finally:
    s.close()
' "$SOCKET" 2>/dev/null
}

if socket_alive; then
    echo "BandwidthLimiter daemon is already running."
else
    echo "Starting privileged bandwidth daemon (administrator authentication may be required)..."
    if command -v pkexec >/dev/null 2>&1; then
        pkexec "$DIR/bin/bandwidth-limiter-daemon" --daemonize || {
            echo "Failed to start the daemon." >&2
            exit 1
        }
    else
        sudo "$DIR/bin/bandwidth-limiter-daemon" --daemonize || {
            echo "Failed to start the daemon." >&2
            exit 1
        }
    fi

    # Wait for the socket to appear (the daemon initializes kernel state first).
    for _ in $(seq 1 40); do
        socket_alive && break
        sleep 0.25
    done

    if ! socket_alive; then
        echo "Daemon failed to start. Last log lines:" >&2
        tail -n 20 "$LOG_FILE" >&2 2>/dev/null || echo "(no log available)" >&2
        exit 1
    fi
fi

# 3. Launch the GUI as the current user.
echo "Launching GTK4 / Libadwaita Desktop GUI..."
exec "$DIR/bin/bandwidth-limiter-gui" "$@"
