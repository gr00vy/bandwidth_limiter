#!/usr/bin/env bash
# Stop the Bandwidth Limiter daemon and remove all kernel bandwidth limits.
#
# Order matters: the daemon is asked to stop through its own IPC interface
# first (it resets kernel state and exits). Only if it does not stop are we
# escalate to signalling the exact, verified PID. A root-side kernel reset is
# used only when no live daemon exists, so it can never race a running daemon.
set -euo pipefail
set +m

trap 'stty sane 2>/dev/null || true' EXIT INT TERM

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="/run/bandwidth-limiter"
SOCKET="$RUNTIME_DIR/daemon.sock"
PID_FILE="$RUNTIME_DIR/daemon.pid"

echo "Stopping Bandwidth Limiter daemon and removing kernel rules..."

daemon_alive() {
    [ -f "$PID_FILE" ] || return 1
    local pid cmdline
    pid="$(cat "$PID_FILE" 2>/dev/null)" || return 1
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    # Verify the PID really belongs to our daemon before acting on it.
    cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null)" || return 1
    case "$cmdline" in
        *daemon/main.py*|*bandwidth-limiter-daemon*) return 0 ;;
        *) return 1 ;;
    esac
}

ipc_stop() {
    python3 -c '
import json, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(5)
try:
    s.connect(sys.argv[1])
    s.sendall((json.dumps({"action": "stop_daemon"}) + "\n").encode())
    print(s.recv(4096).decode(errors="replace").strip())
except Exception as e:
    print(f"IPC stop failed: {e}", file=sys.stderr)
    sys.exit(1)
finally:
    s.close()
' "$SOCKET" 2>/dev/null
}

# 1) Graceful stop through the daemon's IPC interface.
if ipc_stop >/dev/null; then
    for _ in $(seq 1 20); do
        daemon_alive || break
        sleep 0.25
    done
fi

# 2) Still alive? Signal the exact verified PID.
if daemon_alive; then
    PID="$(cat "$PID_FILE")"
    echo "Daemon did not stop via IPC; sending SIGTERM to PID $PID..."
    if [ "$EUID" -ne 0 ]; then
        sudo kill "$PID" 2>/dev/null || true
    else
        kill "$PID" 2>/dev/null || true
    fi
    for _ in $(seq 1 20); do
        daemon_alive || break
        sleep 0.25
    done
fi

if daemon_alive; then
    PID="$(cat "$PID_FILE")"
    echo "Daemon ignored SIGTERM; sending SIGKILL to PID $PID..."
    if [ "$EUID" -ne 0 ]; then
        sudo kill -9 "$PID" 2>/dev/null || true
    else
        kill -9 "$PID" 2>/dev/null || true
    fi
    sleep 0.5
fi

# 3) No live daemon: make sure no kernel state is left behind (crash recovery).
if ! daemon_alive; then
    PY="$SCRIPT_DIR/.venv/bin/python3"
    [ -x "$PY" ] || PY="python3"
    SUDO=""
    [ "$EUID" -ne 0 ] && SUDO="sudo"
    $SUDO "$PY" -c '
import sys
sys.path.insert(0, sys.argv[1])
try:
    from src.core.tc_engine import TCEngine
    TCEngine().reset_all()
    print("Kernel TC, IFB, nftables, and cgroups cleaned up.")
except Exception as e:
    print("Cleanup notice:", e)
' "$SCRIPT_DIR" 2>/dev/null || true
    $SUDO rm -f "$SOCKET" "$PID_FILE" 2>/dev/null || true
fi

stty sane 2>/dev/null || true
printf "\r"
echo "Bandwidth Limiter daemon stopped and all kernel network limits removed."
