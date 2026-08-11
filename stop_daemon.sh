#!/usr/bin/env bash
set -e

# Disable job control messages in subshell
set +m

# Always restore terminal TTY state on exit or error
trap 'stty sane 2>/dev/null || true' EXIT INT TERM

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="/tmp/bandwidth-limiter-daemon.pid"

# Prompt for sudo escalation upfront if not running as root
if [ "$EUID" -ne 0 ]; then
    echo "[sudo] Root privileges required to stop daemon and reset kernel network limits:"
    sudo -v
fi

echo "Stopping Bandwidth Limiter background daemon and removing kernel rules..."

# 1. Execute TCEngine reset_all in python
sudo python3 -c "
import sys, os
sys.path.insert(0, '$SCRIPT_DIR')
try:
    from src.core.tc_engine import TCEngine
    eng = TCEngine()
    eng.reset_all()
    print('Kernel TC, IFB, nftables, and cgroups cleaned up successfully.')
except Exception as e:
    print('Cleanup notice:', e)
" || true

# 2. System-level kernel network reset fallback
IFACE=$(ip route show default 2>/dev/null | grep -oP 'dev \K\S+' | head -n 1 || echo "wlp5s0")
( sudo tc qdisc del dev "$IFACE" root >/dev/null 2>&1 ) || true
( sudo tc qdisc del dev "$IFACE" ingress >/dev/null 2>&1 ) || true
( sudo tc qdisc del dev ifb0 root >/dev/null 2>&1 ) || true
( sudo tc qdisc del dev ifb0 ingress >/dev/null 2>&1 ) || true
( sudo ip link set dev ifb0 down >/dev/null 2>&1 ) || true
( sudo nft delete table inet bandwidth_limiter >/dev/null 2>&1 ) || true

if [ -d "/sys/fs/cgroup/bandwidth_limiter" ]; then
    ( sudo rmdir /sys/fs/cgroup/bandwidth_limiter >/dev/null 2>&1 ) || true
fi

# 3. Terminate running background daemon processes silently in subshells
KILLED=0
if [ -f "$PID_FILE" ]; then
    TARGET_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$TARGET_PID" ] && kill -0 "$TARGET_PID" 2>/dev/null; then
        ( sudo kill "$TARGET_PID" >/dev/null 2>&1 ) || true
        sleep 0.2
        ( sudo kill -9 "$TARGET_PID" >/dev/null 2>&1 ) || true
        rm -f "$PID_FILE" 2>/dev/null || true
        KILLED=1
    fi
fi

# Fallback kill routine if PID file is missing or daemon is still running
if [ "$KILLED" -eq 0 ]; then
    ( sudo pkill -15 -f "$SCRIPT_DIR/bin/bandwidth-limiter-daemon" >/dev/null 2>&1 ) || true
    ( sudo pkill -15 -f "bandwidth_limiter.*daemon" >/dev/null 2>&1 ) || true
    sleep 0.2
    ( sudo pkill -9 -f "$SCRIPT_DIR/bin/bandwidth-limiter-daemon" >/dev/null 2>&1 ) || true
fi

( sudo rm -f /tmp/bandwidth-limiter.sock /run/bandwidth-limiter.sock "$PID_FILE" >/dev/null 2>&1 ) || true

# Reset terminal alignment and carriage return to column 0
stty sane 2>/dev/null || true
printf "\r"

echo "Bandwidth Limiter daemon stopped and all kernel network limits removed."
