"""Process & Network Traffic Monitor for BandwidthLimiter.

Builds recursive process trees for root desktop applications (Firefox, Chrome, GNOME Software, etc.)
and calculates real-time download and upload bandwidth across all child worker processes.
"""

import time
import logging
import os
import pwd
import psutil

logger = logging.getLogger("bandwidth_limiter.process_monitor")

SYSTEM_PARENTS = (
    'systemd', 'init', 'gnome-shell', 'systemd-exec', 'snapd',
    'gdm', 'gdm-session-worker', 'lightdm', 'sddm'
)

class ProcessMonitor:
    def __init__(self):
        self.last_tree_io = {}
        self.last_time = time.time()
        self.last_system_net = psutil.net_io_counters()
        self.user_cache = {}   # uid -> username

    def get_username(self, uid: int) -> str:
        if uid in self.user_cache:
            return self.user_cache[uid]
        try:
            name = pwd.getpwuid(uid).pw_name
            self.user_cache[uid] = name
            return name
        except Exception:
            return str(uid)

    def get_app_root(self, proc: psutil.Process) -> psutil.Process:
        """
        Traverse up parent process chain to locate the root desktop application process.
        """
        curr = proc
        while True:
            try:
                parent = curr.parent()
                if not parent or parent.pid <= 1 or parent.name().lower() in SYSTEM_PARENTS:
                    return curr
                curr = parent
            except Exception:
                return curr

    def get_system_bandwidth(self) -> dict:
        """Calculate system-wide real-time upload/download speeds across physical network interfaces."""
        now = time.time()
        dt = max(now - self.last_time, 0.001)

        EXCLUDE_IFACES = ('ifb', 'lo', 'veth', 'docker', 'br-', 'virbr')
        net_pernic = psutil.net_io_counters(pernic=True)

        tot_recv = 0
        tot_sent = 0
        for iface, counter in net_pernic.items():
            if any(iface.startswith(prefix) for prefix in EXCLUDE_IFACES):
                continue
            tot_recv += counter.bytes_recv
            tot_sent += counter.bytes_sent

        if not hasattr(self, 'last_system_recv'):
            self.last_system_recv = tot_recv
            self.last_system_sent = tot_sent

        dl_bytes = max(0, tot_recv - self.last_system_recv)
        ul_bytes = max(0, tot_sent - self.last_system_sent)

        self.last_system_recv = tot_recv
        self.last_system_sent = tot_sent
        self.last_time = now

        dl_rate = dl_bytes / dt
        ul_rate = ul_bytes / dt

        return {
            "dl_rate_bps": dl_rate * 8,       # bits per second
            "ul_rate_bps": ul_rate * 8,
            "dl_rate_bytes": dl_rate,         # bytes per second
            "ul_rate_bytes": ul_rate,
            "total_dl_bytes": tot_recv,
            "total_ul_bytes": tot_sent,
        }

    def get_active_processes_and_connections(self) -> list:
        """
        Inspect all running network processes on system.
        Builds recursive process trees for root applications and aggregates traffic.
        """
        now = time.time()
        
        # 1. Fetch system connections once for fast PID lookup
        pid_conns = {}
        try:
            for conn in psutil.net_connections(kind="inet"):
                if conn.pid:
                    pid_conns.setdefault(conn.pid, []).append(conn)
        except Exception:
            pass

        # 2. Map all running processes to root app families
        app_families = {}  # root_pid -> dict(root_proc, name, user, uid, pids, connections)

        for proc in psutil.process_iter(['pid', 'name', 'exe', 'username', 'uids']):
            try:
                pid = proc.info['pid']
                if pid <= 1 or pid == os.getpid():
                    continue

                root = self.get_app_root(proc)
                root_pid = root.pid

                if root_pid not in app_families:
                    root_name = root.name()
                    try:
                        cmd = root.cmdline()
                        if cmd:
                            root_name = os.path.basename(cmd[0])
                    except Exception:
                        pass

                    username = root.info.get('username') or self.get_username(root.info['uids'].real if root.info.get('uids') else 1000)
                    uid = root.info['uids'].real if root.info.get('uids') else 1000
                    
                    app_families[root_pid] = {
                        "pid": root_pid,
                        "name": root_name,
                        "exe": proc.info.get('exe') or "",
                        "user": username,
                        "uid": uid,
                        "pids": set(),
                        "connections": []
                    }

                app_families[root_pid]["pids"].add(pid)

                # Collect open connections from fast pid_conns map
                for conn in pid_conns.get(pid, []):
                    laddr = f"{conn.laddr.ip}:{conn.laddr.port}" if conn.laddr else ""
                    raddr = f"{conn.raddr.ip}:{conn.raddr.port}" if conn.raddr else ""
                    app_families[root_pid]["connections"].append({
                        "local_address": laddr,
                        "remote_address": raddr,
                        "status": conn.status,
                        "type": "tcp" if conn.type == 1 else "udp"
                    })

            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        # 2. Measure combined network IO bytes for each app tree family
        now = time.time()
        proc_list = []
        new_tree_io = {}

        for root_pid, fam in app_families.items():
            r_tot = 0
            w_tot = 0
            for pid in fam["pids"]:
                try:
                    p = psutil.Process(pid)
                    io = p.io_counters()
                    r_tot += getattr(io, 'read_chars', getattr(io, 'read_bytes', 0))
                    w_tot += getattr(io, 'write_chars', getattr(io, 'write_bytes', 0))
                except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
                    pass
            
            dl_bps = 0.0
            ul_bps = 0.0
            smoothed_dl = 0.0
            smoothed_ul = 0.0
            
            if root_pid in self.last_tree_io:
                l_r, l_w, l_t, l_sdl, l_sul = self.last_tree_io[root_pid]
                dt = max(now - l_t, 0.001)
                if dt > 0 and r_tot >= l_r and w_tot >= l_w:
                    r_delta = (r_tot - l_r) / dt * 8
                    w_delta = (w_tot - l_w) / dt * 8
                    
                    raw_dl = max(r_delta, w_delta)
                    raw_ul = min(r_delta, w_delta)
                    
                    # Apply Exponential Moving Average (EMA) to smooth out userspace read bursts
                    # Userspace apps read kernel buffers in chunks, causing massive spikes.
                    # The network card (global bandwidth) receives smoothly. EMA bridges this gap.
                    alpha = 0.15 # 15% new data, 85% historical
                    smoothed_dl = (raw_dl * alpha) + (l_sdl * (1.0 - alpha))
                    smoothed_ul = (raw_ul * alpha) + (l_sul * (1.0 - alpha))
                    
                    dl_bps = smoothed_dl
                    ul_bps = smoothed_ul
                    
            new_tree_io[root_pid] = (r_tot, w_tot, now, smoothed_dl, smoothed_ul)
                    
            fam["dl_rate_bps"] = dl_bps
            fam["ul_rate_bps"] = ul_bps
            fam["dl_rate_bytes"] = dl_bps / 8
            fam["ul_rate_bytes"] = ul_bps / 8
            fam["child_pids"] = list(fam["pids"])
            del fam["pids"]
            
            proc_list.append(fam)
            
        self.last_tree_io = new_tree_io

        proc_list.sort(key=lambda x: x["dl_rate_bps"] + x["ul_rate_bps"], reverse=True)
        return proc_list

    def get_full_snapshot(self) -> dict:
        """Return combined global and per-process snapshot."""
        global_stats = self.get_system_bandwidth()
        processes = self.get_active_processes_and_connections()

        return {
            "timestamp": time.time(),
            "global": global_stats,
            "processes": processes
        }
