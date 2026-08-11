#!/usr/bin/env bash
set -e

# Suppress GTK deprecation warnings for clean terminal output
export PYTHONWARNINGS="ignore::DeprecationWarning"

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
CDIR="$DIR"
cd "$DIR"

echo "=========================================================="
echo " BandwidthLimiter - NetLimiter for Ubuntu 24.04"
echo "=========================================================="

# 1. Require sudo privileges synchronously at script start
if [ "$EUID" -ne 0 ]; then
    echo ""
    echo ">>> BandwidthLimiter requires administrator privileges for kernel Traffic Control (tc)."
    echo ">>> Requesting access..."
    echo ""
    if command -v pkexec >/dev/null 2>&1; then
        exec pkexec env DISPLAY="$DISPLAY" WAYLAND_DISPLAY="$WAYLAND_DISPLAY" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" "$DIR/run.sh" "$@"
    else
        exec sudo "$0" "$@"
    fi
fi

# 2. Check venv
if [ ! -d "$DIR/.venv" ]; then
    echo "Creating Python virtual environment (.venv)..."
    python3 -m venv --system-site-packages .venv
    .venv/bin/pip install --upgrade pip setuptools >/dev/null 2>&1
    .venv/bin/pip install psutil pyroute2 >/dev/null 2>&1
fi

chmod +x bin/bandwidth-limiter-daemon bin/bandwidth-limiter-gui run.sh stop_daemon.sh 2>/dev/null || true

# 3. Check if daemon is already running
PID_FILE="/tmp/bandwidth-limiter-daemon.pid"
DAEMON_RUNNING=0

if [ -f "$PID_FILE" ]; then
    DAEMON_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$DAEMON_PID" ] && kill -0 "$DAEMON_PID" 2>/dev/null; then
        DAEMON_RUNNING=1
    fi
fi

if [ "$DAEMON_RUNNING" -eq 1 ]; then
    echo "Privileged BandwidthLimiter kernel daemon is already running (PID $DAEMON_PID)."
else
    echo "Starting privileged BandwidthLimiter kernel daemon..."
    pkill -9 -f "bin/bandwidth-limiter-daemon" >/dev/null 2>&1 || true
    rm -f /tmp/bandwidth-limiter.sock >/dev/null 2>&1 || true
    nohup "$DIR/bin/bandwidth-limiter-daemon" > /tmp/bandwidth-limiter-daemon-root.log 2>&1 &
    sleep 1.0
fi

# 4. Launch GTK4 Desktop GUI natively for desktop user
echo "Launching GTK4 / Libadwaita Desktop GUI..."

if [ -n "$SUDO_USER" ]; then
    REAL_USER="$SUDO_USER"
elif [ -n "$PKEXEC_UID" ]; then
    REAL_USER=$(id -un "$PKEXEC_UID")
fi

if [ -n "$REAL_USER" ]; then
    USER_UID=$(id -u "$REAL_USER")
    USER_DBUS="unix:path=/run/user/${USER_UID}/bus"

    exec sudo -u "$REAL_USER" \
        DISPLAY="${DISPLAY:-:1}" \
        WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}" \
        XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/${USER_UID}}" \
        DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-$USER_DBUS}" \
        PYTHONWARNINGS="ignore::DeprecationWarning" \
        "$DIR/bin/bandwidth-limiter-gui" "$@"
else
    exec "$DIR/bin/bandwidth-limiter-gui" "$@"
fi
