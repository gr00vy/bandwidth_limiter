"""Privileged Background Daemon Service for BandwidthLimiter.

Exposes a local Unix Domain Socket IPC interface for the GTK4 GUI and CLI.
Manages kernel Traffic Control (TC) rules, process monitors, and persistent configuration.
"""

import asyncio
import json
import logging
import os
import signal
import sys
import threading
import time

# Ensure project root is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.core.tc_engine import TCEngine
from src.core.process_monitor import ProcessMonitor
from src.core.rule_store import RuleStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("bandwidth_limiter.daemon")

SOCKET_PATHS = [
    "/run/bandwidth-limiter.sock",
    "/tmp/bandwidth-limiter.sock"
]

PID_FILE = "/tmp/bandwidth-limiter-daemon.pid"

class DaemonService:
    def __init__(self):
        self.tc_engine = TCEngine()
        self.process_monitor = ProcessMonitor()
        self.rule_store = RuleStore()
        self.socket_path = self._resolve_socket_path()
        self.running = False
        self.server = None
        self._write_pid_file()
        self.active_pid_rules = {}  # rule_id -> set of applied PIDs
        self.cached_snapshot = {"global": {}, "processes": []}

    def _write_pid_file(self):
        try:
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            logger.info(f"Wrote daemon PID {os.getpid()} to '{PID_FILE}'")
        except Exception as e:
            logger.warning(f"Could not write daemon PID file: {e}")

    def _resolve_socket_path(self) -> str:
        for p in SOCKET_PATHS:
            try:
                parent_dir = os.path.dirname(p)
                if os.access(parent_dir, os.W_OK):
                    return p
            except Exception:
                pass
        return "/tmp/bandwidth-limiter.sock"

    def initialize_tc(self):
        """Initialize TC HTB qdiscs and apply existing persistent rules."""
        if os.geteuid() == 0:
            logger.info("Running as root. Initializing kernel TC HTB engine...")
            self.tc_engine.initialize()
        else:
            logger.warning("Daemon is NOT running as root (euid != 0). Kernel TC rules will be simulated or require sudo.")

    def sync_rules(self):
        """Synchronize active process rules with TC engine."""

        if os.geteuid() != 0:
            return

        enabled_rules = self.rule_store.get_enabled_rules()
        current_active_rule_ids = set()

        for rule_id, rule in list(enabled_rules.items()):
            t_type = rule.get("target_type", "process").lower()
            t_val = rule.get("target_value", "")
            
            if not t_val and t_type != "global":
                continue

            current_active_rule_ids.add(rule_id)

            # Skip set_rule if already active with identical parameters to avoid perpetual teardown loops
            active_data = self.tc_engine.active_classes.get(rule_id)
            if active_data:
                if (active_data.get("target_type") == t_type and
                    active_data.get("target_value") == t_val and
                    active_data.get("dl_rate_str") == rule.get("dl_limit", "0") and
                    active_data.get("ul_rate_str") == rule.get("ul_limit", "0") and
                    active_data.get("dl_enabled", True) == rule.get("dl_enabled", True) and
                    active_data.get("ul_enabled", True) == rule.get("ul_enabled", True) and
                    active_data.get("priority") == rule.get("priority", "Normal")):
                    
                    import time
                    now = time.time()
                    if now - active_data.get("last_pid_refresh", 0) >= 10.0:
                        self.tc_engine.refresh_rule_pids(rule_id)
                        active_data["last_pid_refresh"] = now
                        
                    continue

            self.tc_engine.set_rule(
                rule_id=rule_id,
                target_type=t_type,
                target_value=t_val,
                dl_rate_str=rule.get("dl_limit", "0"),
                ul_rate_str=rule.get("ul_limit", "0"),
                dl_enabled=rule.get("dl_enabled", True),
                ul_enabled=rule.get("ul_enabled", True),
                priority=rule.get("priority", "Normal")
            )

        # Remove rules that are no longer enabled
        for active_id in list(self.tc_engine.active_classes.keys()):
            if active_id not in current_active_rule_ids:
                self.tc_engine.remove_rule(active_id)

    def handle_request(self, request: dict) -> dict:
        """Handle incoming JSON-RPC requests from GUI client instantly using cached snapshot."""
        action = request.get("action", "").lower()

        if action == "get_snapshot":
            rules = self.rule_store.get_all_rules()
            return {"status": "ok", "snapshot": self.cached_snapshot, "rules": rules}

        elif action == "set_rule":
            r_id = request.get("id") or f"rule_{int(time.time()*1000)}"
            t_type = request.get("target_type", "process")
            t_val = request.get("target_value", "")
            dl_limit = request.get("dl_limit", "0")
            ul_limit = request.get("ul_limit", "0")
            dl_enabled = request.get("dl_enabled", True)
            ul_enabled = request.get("ul_enabled", True)
            priority = request.get("priority", "Normal")
            enabled = request.get("enabled", True)
            name = request.get("name", "")

            rule = self.rule_store.add_or_update_rule(
                rule_id=r_id,
                target_type=t_type,
                target_value=t_val,
                dl_limit=dl_limit,
                ul_limit=ul_limit,
                dl_enabled=dl_enabled,
                ul_enabled=ul_enabled,
                priority=priority,
                enabled=enabled,
                name=name
            )

            tc_success = True
            if os.geteuid() == 0 and enabled:
                tc_success = self.tc_engine.set_rule(
                    rule_id=r_id,
                    target_type=t_type,
                    target_value=t_val,
                    dl_rate_str=dl_limit,
                    ul_rate_str=ul_limit,
                    dl_enabled=dl_enabled,
                    ul_enabled=ul_enabled,
                    priority=priority
                )

            if not tc_success:
                return {"status": "error", "error": f"Failed to apply kernel TC rule for {t_type}:{t_val}"}

            return {"status": "ok", "rule": rule}

        elif action == "delete_rule":
            r_id = request.get("id")
            if r_id:
                self.rule_store.delete_rule(r_id)
                return {"status": "ok"}
            return {"status": "error", "message": "Missing rule id"}

        elif action == "toggle_rule":
            r_id = request.get("id")
            enabled = request.get("enabled")
            if r_id:
                self.rule_store.toggle_rule(r_id, enabled)
                return {"status": "ok"}
            return {"status": "error", "message": "Missing rule id"}

        elif action == "get_rules":
            return {"status": "ok", "rules": self.rule_store.get_all_rules()}

        elif action == "stop_daemon":
            logger.info("Received stop_daemon command via IPC. Shutting down...")
            loop = asyncio.get_running_loop()
            def do_stop():
                self.stop()
                os._exit(0)
            loop.call_later(0.1, do_stop)
            return {"status": "ok"}

        else:
            return {"status": "error", "message": f"Unknown action '{action}'"}

    async def _client_connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while self.running:
                line = await reader.readline()
                if not line:
                    break
                try:
                    req = json.loads(line.decode("utf-8"))
                    res = self.handle_request(req)
                    writer.write((json.dumps(res) + "\n").encode("utf-8"))
                    await writer.drain()
                except Exception as e:
                    logger.error(f"Error processing client request: {e}")
                    err_res = {"status": "error", "message": str(e)}
                    writer.write((json.dumps(err_res) + "\n").encode("utf-8"))
                    await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    async def _sync_loop(self):
        """Background loop to periodically update snapshot in worker thread without blocking socket IPC."""
        loop = asyncio.get_running_loop()
        while self.running:
            try:
                # Run CPU/IO heavy proc scan in thread executor so socket server responds in 0.1ms
                snap = await loop.run_in_executor(None, self.process_monitor.get_full_snapshot)
                self.cached_snapshot = snap
                
                if os.geteuid() == 0:
                    await loop.run_in_executor(None, self.sync_rules)
                    
                    # Fetch hardware accurate TC stats for managed processes
                    tc_rates = await loop.run_in_executor(None, self.tc_engine.get_live_rates)
                    if tc_rates:
                        for rule_id, rates in tc_rates.items():
                            active_data = self.tc_engine.active_classes.get(rule_id)
                            if not active_data: continue
                            
                            t_val = active_data.get("target_value", "").lower()
                            t_type = active_data.get("target_type", "")
                            
                            for proc in self.cached_snapshot.get("processes", []):
                                p_name = proc["name"].lower()
                                p_pid = str(proc["pid"])
                                p_simple = p_name.split(" ")[0].strip()
                                
                                is_match = False
                                if t_type == "process":
                                    if t_val == p_simple or t_val in p_simple or p_simple in t_val:
                                        is_match = True
                                    elif t_val == p_pid:
                                        is_match = True
                                
                                if is_match:
                                    proc["dl_rate_bps"] = rates["dl_bps"]
                                    proc["ul_rate_bps"] = rates["ul_bps"]
                                    proc["dl_rate_bytes"] = rates["dl_bps"] / 8
                                    proc["ul_rate_bytes"] = rates["ul_bps"] / 8
                                    
            except Exception as e:
                logger.error(f"Error in sync loop: {e}")
            await asyncio.sleep(1.0)

    async def start(self):
        self.running = True
        self.initialize_tc()

        # Remove stale socket file if exists
        if os.path.exists(self.socket_path):
            try:
                os.remove(self.socket_path)
            except Exception:
                pass

        server = await asyncio.start_unix_server(self._client_connected, path=self.socket_path)
        
        try:
            sudo_uid_str = os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID") or "-1"
            sudo_uid = int(sudo_uid_str)
            
            if sudo_uid != -1:
                sudo_gid_str = os.environ.get("SUDO_GID") or "-1"
                sudo_gid = int(sudo_gid_str)
                if sudo_gid == -1:
                    import pwd
                    try:
                        sudo_gid = pwd.getpwuid(sudo_uid).pw_gid
                    except Exception:
                        sudo_gid = sudo_uid
                        
                os.chown(self.socket_path, sudo_uid, sudo_gid)
                os.chmod(self.socket_path, 0o600)  # Owner rw only
            else:
                os.chmod(self.socket_path, 0o660)  # Fallback to rw for group
        except Exception as e:
            logger.warning(f"Failed to secure socket permissions: {e}")
            
        logger.info(f"BandwidthLimiter Daemon listening on Unix socket: {self.socket_path}")

        asyncio.create_task(self._sync_loop())

        async with server:
            await server.serve_forever()

    def stop(self):
        logger.info("Stopping BandwidthLimiter Daemon...")
        self.running = False
        if os.geteuid() == 0:
            self.tc_engine.reset_all()
        if os.path.exists(self.socket_path):
            try:
                os.remove(self.socket_path)
            except Exception:
                pass

def main():
    daemon = DaemonService()

    def _sig_handler(sig, frame):
        daemon.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        asyncio.run(daemon.start())
    except (KeyboardInterrupt, SystemExit):
        daemon.stop()

if __name__ == "__main__":
    main()
