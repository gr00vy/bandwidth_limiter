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
        return "/tmp/bandwidth-limiter.sock"

    def initialize_tc(self):
        """Initialize TC HTB qdiscs and apply existing persistent rules."""
        if os.geteuid() == 0:
            logger.info("Running as root. Initializing kernel TC HTB engine...")
            self.tc_engine.initialize()
        else:
            logger.warning("Daemon is NOT running as root (euid != 0). Kernel TC rules will be simulated or require sudo.")

    def sync_rules(self):
        """Synchronize active process rules with TC engine and update cached snapshot."""
        # 1. Update cached snapshot asynchronously
        try:
            self.cached_snapshot = self.process_monitor.get_full_snapshot()
        except Exception as e:
            logger.error(f"Error computing process snapshot: {e}")

        if os.geteuid() != 0:
            return

        enabled_rules = self.rule_store.get_enabled_rules()
        running_procs = self.cached_snapshot.get("processes", [])

        # Track PIDs running right now
        current_pids_by_name = {}
        for proc in running_procs:
            p_name = proc["name"].lower()
            p_exe = os.path.basename(proc["exe"]).lower() if proc["exe"] else ""
            if p_name not in current_pids_by_name:
                current_pids_by_name[p_name] = []
            current_pids_by_name[p_name].append(proc["pid"])
            if p_exe and p_exe != p_name:
                if p_exe not in current_pids_by_name:
                    current_pids_by_name[p_exe] = []
                current_pids_by_name[p_exe].append(proc["pid"])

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
                    active_data.get("priority") == rule.get("priority", "Normal")):
                    continue

            self.tc_engine.set_rule(
                rule_id=rule_id,
                target_type=t_type,
                target_value=t_val,
                dl_rate_str=rule.get("dl_limit", "0"),
                ul_rate_str=rule.get("ul_limit", "0"),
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
            priority = request.get("priority", "Normal")
            enabled = request.get("enabled", True)
            name = request.get("name", "")

            rule = self.rule_store.add_or_update_rule(
                rule_id=r_id,
                target_type=t_type,
                target_value=t_val,
                dl_limit=dl_limit,
                ul_limit=ul_limit,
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
                    priority=priority
                )

            if not tc_success:
                return {"status": "error", "error": f"Failed to apply kernel TC rule for {t_type}:{t_val}"}

            return {"status": "ok", "rule": rule}

        elif action == "delete_rule":
            r_id = request.get("id")
            if r_id:
                self.rule_store.delete_rule(r_id)
                if os.geteuid() == 0:
                    try:
                        loop = asyncio.get_running_loop()
                        loop.run_in_executor(None, self.sync_rules)
                    except Exception:
                        self.sync_rules()
                return {"status": "ok"}
            return {"status": "error", "message": "Missing rule id"}

        elif action == "toggle_rule":
            r_id = request.get("id")
            enabled = request.get("enabled")
            if r_id:
                self.rule_store.toggle_rule(r_id, enabled)
                if os.geteuid() == 0:
                    try:
                        loop = asyncio.get_running_loop()
                        loop.run_in_executor(None, self.sync_rules)
                    except Exception:
                        self.sync_rules()
                return {"status": "ok"}
            return {"status": "error", "message": "Missing rule id"}

        elif action == "get_rules":
            return {"status": "ok", "rules": self.rule_store.get_all_rules()}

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
        os.chmod(self.socket_path, 0o777)  # Allow non-root GUI client access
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
