"""Privileged Daemon Service for BandwidthLimiter.

Launched on demand by run.sh through pkexec/sudo; this is not a permanent
system service. The daemon owns all kernel state (tc/nftables/cgroups) and
exposes a local Unix domain socket for the unprivileged GTK GUI.

Security model:
  * Must run as root (launched only via the privileged helper).
  * Runtime files live in the root-owned /run/bandwidth-limiter directory.
  * The socket is owned by the invoking user (mode 0600) and every connection
    is additionally verified with SO_PEERCRED; there is no group-access
    fallback.
"""

import argparse
import asyncio
import json
import logging
import os
import pwd
import signal
import socket
import struct
import sys
import threading
import time

# Ensure project root is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.core.paths import LOG_FILE, PID_FILE, RUNTIME_DIR, SOCKET_PATH
from src.core.process_monitor import ProcessMonitor
from src.core.rule_store import RuleStore
from src.core.targets import match_process
from src.core.tc_engine import TCEngine, TCEngineError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("bandwidth_limiter.daemon")

MUTATION_ACTIONS = {"set_rule", "delete_rule", "toggle_rule", "stop_daemon"}
MAX_REQUEST_BYTES = 65536
RETRY_BACKOFF_CAP = 30.0


def _invoking_uid():
    """UID of the user that escalated via pkexec/sudo, if any."""
    for var in ("PKEXEC_UID", "SUDO_UID"):
        val = os.environ.get(var)
        if val:
            try:
                return int(val)
            except ValueError:
                pass
    return None


def _existing_daemon_pid():
    """Return the PID of a live daemon (verified via /proc), else None."""
    try:
        with open(PID_FILE) as f:
            pid = int(f.read().strip())
    except Exception:
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmdline = f.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    if "daemon/main.py" in cmdline or "bandwidth-limiter-daemon" in cmdline:
        return pid
    return None


def prepare_runtime(authorized_uid):
    """Create the root-owned runtime directory, log file, and clear stale files."""
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    os.chmod(RUNTIME_DIR, 0o755)
    os.chown(RUNTIME_DIR, 0, 0)

    with open(LOG_FILE, "a"):
        pass
    os.chmod(LOG_FILE, 0o640)
    if authorized_uid is not None:
        try:
            pw = pwd.getpwuid(authorized_uid)
            os.chown(LOG_FILE, authorized_uid, pw.pw_gid)
        except Exception as e:
            logger.warning("Could not chown log file %s: %s", LOG_FILE, e)

    for path in (SOCKET_PATH, PID_FILE):
        try:
            if os.path.exists(path) or os.path.islink(path):
                os.unlink(path)
        except Exception:
            pass


def daemonize():
    """Classic double-fork daemonization; stdio is redirected to the log."""
    sys.stdout.flush()
    sys.stderr.flush()
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    os.umask(0o022)
    fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    if devnull > 2:
        os.close(devnull)
    if fd > 2:
        os.close(fd)


class DaemonService:
    def __init__(self, authorized_uid):
        self.authorized_uid = authorized_uid
        self.tc_engine = TCEngine()
        self.process_monitor = ProcessMonitor()
        self.rule_store = RuleStore()
        self.running = False
        self._shutdown_done = False
        self._loop = None
        self._server = None
        self._sync_task = None
        self._clients = set()
        self._mutation_lock = threading.Lock()
        # rule_id -> {"state": "applied"|"failed", "error": str|None,
        #             "failures": int, "next_retry": float}
        self._rule_status = {}
        self.cached_snapshot = {
            "global": {},
            "processes": [],
            "interface": self.tc_engine.interface,
        }

    def write_pid_file(self):
        try:
            with open(PID_FILE, "w") as f:
                f.write(str(os.getpid()))
            os.chmod(PID_FILE, 0o644)
            os.chown(PID_FILE, 0, 0)
            logger.info("Wrote daemon PID %d to %s", os.getpid(), PID_FILE)
        except Exception as e:
            logger.warning("Could not write daemon PID file: %s", e)

    # ------------------------------------------------------------------
    # Kernel state
    # ------------------------------------------------------------------

    def initialize_tc(self):
        """Initialize the kernel TC engine. Raises TCEngineError on failure."""
        logger.info("Initializing kernel TC engine on interface %s", self.tc_engine.interface)
        self.tc_engine.initialize()

    @staticmethod
    def _rule_matches(active: dict, rule: dict) -> bool:
        return (
            active.get("target_type") == rule.get("target_type")
            and active.get("target_value") == rule.get("target_value")
            and active.get("dl_rate_str") == rule.get("dl_limit", "0")
            and active.get("ul_rate_str") == rule.get("ul_limit", "0")
            and active.get("dl_enabled", True) == rule.get("dl_enabled", True)
            and active.get("ul_enabled", True) == rule.get("ul_enabled", True)
            and active.get("priority") == rule.get("priority", "Normal")
        )

    @staticmethod
    def _global_matches(active: dict, rule: dict) -> bool:
        return (
            active.get("dl_rate_str") == rule.get("dl_limit", "0")
            and active.get("ul_rate_str") == rule.get("ul_limit", "0")
            and active.get("dl_enabled", True) == rule.get("dl_enabled", True)
            and active.get("ul_enabled", True) == rule.get("ul_enabled", True)
            and active.get("priority") == rule.get("priority", "Normal")
        )

    def _mark_failed(self, rule_id: str, error: str, now: float):
        prev = self._rule_status.get(rule_id, {})
        failures = prev.get("failures", 0) + 1 if prev.get("state") == "failed" else 1
        delay = min(RETRY_BACKOFF_CAP, 2.0 ** min(failures, 5))
        self._rule_status[rule_id] = {
            "state": "failed",
            "error": str(error),
            "failures": failures,
            "next_retry": now + delay,
        }
        logger.error("Rule %s failed (%s); retrying in %.0fs", rule_id, error, delay)

    def sync_rules(self):
        """Reconcile desired rules (store) with applied kernel state."""
        with self._mutation_lock:
            now = time.time()
            enabled_rules = self.rule_store.get_enabled_rules()
            current_ids = set(enabled_rules.keys())

            for rule_id, rule in enabled_rules.items():
                t_type = str(rule.get("target_type", "process")).lower()
                t_val = rule.get("target_value", "")
                if not t_val and t_type != "global":
                    continue

                status = self._rule_status.get(rule_id, {})
                if status.get("state") == "failed" and now < status.get("next_retry", 0):
                    continue  # backing off after a recent failure

                active = self.tc_engine.active_classes.get(rule_id)
                if active:
                    if active.get("is_global"):
                        if self._global_matches(active, rule):
                            self._rule_status[rule_id] = {"state": "applied", "error": None}
                            continue
                    elif self._rule_matches(active, rule):
                        if now - active.get("last_pid_refresh", 0) >= 10.0:
                            try:
                                self.tc_engine.refresh_rule_pids(rule_id)
                                active["last_pid_refresh"] = now
                            except Exception as e:
                                logger.warning("PID refresh failed for %s: %s", rule_id, e)
                        self._rule_status[rule_id] = {"state": "applied", "error": None}
                        continue

                try:
                    self.tc_engine.set_rule(
                        rule_id=rule_id,
                        target_type=t_type,
                        target_value=t_val,
                        dl_rate_str=rule.get("dl_limit", "0"),
                        ul_rate_str=rule.get("ul_limit", "0"),
                        dl_enabled=rule.get("dl_enabled", True),
                        ul_enabled=rule.get("ul_enabled", True),
                        priority=rule.get("priority", "Normal"),
                    )
                    self._rule_status[rule_id] = {"state": "applied", "error": None}
                except TCEngineError as e:
                    self._mark_failed(rule_id, e, now)

            for active_id in list(self.tc_engine.active_classes.keys()):
                if active_id in current_ids:
                    continue
                status = self._rule_status.get(active_id, {})
                if status.get("state") == "failed" and now < status.get("next_retry", 0):
                    continue
                try:
                    self.tc_engine.remove_rule(active_id)
                    self._rule_status.pop(active_id, None)
                except TCEngineError as e:
                    self._mark_failed(active_id, e, now)

    def _overlay_tc_rates(self, snapshot: dict, tc_rates: dict):
        for rule_id, rates in tc_rates.items():
            data = self.tc_engine.active_classes.get(rule_id)
            if not data or data.get("is_global") or data.get("target_type") != "process":
                continue
            t_val = data.get("target_value", "")
            for proc in snapshot.get("processes", []):
                if match_process(t_val, proc.get("name", ""), proc.get("exe", ""), proc.get("pid")):
                    proc["dl_rate_bps"] = rates["dl_bps"]
                    proc["ul_rate_bps"] = rates["ul_bps"]
                    proc["dl_rate_bytes"] = rates["dl_bps"] / 8
                    proc["ul_rate_bytes"] = rates["ul_bps"] / 8

    # ------------------------------------------------------------------
    # IPC request handling (mutations run in executor threads)
    # ------------------------------------------------------------------

    def _handle_get_snapshot(self) -> dict:
        return {
            "status": "ok",
            "snapshot": self.cached_snapshot,
            "rules": self.rule_store.get_all_rules(),
            "rule_status": {rid: {"state": s.get("state"), "error": s.get("error")}
                            for rid, s in self._rule_status.items()},
            "interface": self.tc_engine.interface,
        }

    def _handle_mutation(self, req: dict) -> dict:
        with self._mutation_lock:
            action = str(req.get("action", "")).lower()
            if action == "set_rule":
                return self._handle_set_rule(req)
            if action == "delete_rule":
                return self._handle_delete_rule(req)
            if action == "toggle_rule":
                return self._handle_toggle_rule(req)
            if action == "stop_daemon":
                return self._handle_stop_daemon(req)
            return {"status": "error", "message": f"Unknown action '{action}'"}

    def _handle_set_rule(self, req: dict) -> dict:
        r_id = req.get("id") or f"rule_{int(time.time() * 1000)}"
        try:
            rule = self.rule_store.add_or_update_rule(
                rule_id=r_id,
                target_type=str(req.get("target_type", "process")),
                target_value=str(req.get("target_value", "")),
                dl_limit=req.get("dl_limit", "0"),
                ul_limit=req.get("ul_limit", "0"),
                dl_enabled=req.get("dl_enabled", True),
                ul_enabled=req.get("ul_enabled", True),
                priority=req.get("priority", "Normal"),
                enabled=bool(req.get("enabled", True)),
                name=req.get("name", ""),
            )
        except ValueError as e:
            return {"status": "error", "error": str(e)}

        # Use the canonical (possibly deduplicated) rule id for kernel state.
        real_id = rule["id"]
        if not rule.get("enabled", True):
            try:
                self.tc_engine.remove_rule(real_id)
            except TCEngineError as e:
                self._mark_failed(real_id, e, time.time())
                return {"status": "error", "error": str(e), "rule": rule, "applied": False}
            self._rule_status.pop(real_id, None)
            return {"status": "ok", "rule": rule, "applied": False}

        try:
            self.tc_engine.set_rule(
                rule_id=real_id,
                target_type=rule["target_type"],
                target_value=rule["target_value"],
                dl_rate_str=rule["dl_limit"],
                ul_rate_str=rule["ul_limit"],
                dl_enabled=rule["dl_enabled"],
                ul_enabled=rule["ul_enabled"],
                priority=rule["priority"],
            )
        except TCEngineError as e:
            self._mark_failed(real_id, e, time.time())
            return {"status": "error", "error": str(e), "rule": rule, "applied": False}

        self._rule_status[real_id] = {"state": "applied", "error": None}
        return {"status": "ok", "rule": rule, "applied": True}

    def _handle_delete_rule(self, req: dict) -> dict:
        r_id = req.get("id")
        if not r_id:
            return {"status": "error", "message": "Missing rule id"}
        existed = self.rule_store.delete_rule(r_id)
        cleanup_pending = False
        try:
            self.tc_engine.remove_rule(r_id)
            self._rule_status.pop(r_id, None)
        except TCEngineError as e:
            # Desired state is gone; the sync loop retries kernel cleanup.
            self._mark_failed(r_id, e, time.time())
            cleanup_pending = True
        return {"status": "ok", "rule_removed": existed, "kernel_cleanup_pending": cleanup_pending}

    def _handle_toggle_rule(self, req: dict) -> dict:
        r_id = req.get("id")
        if not r_id:
            return {"status": "error", "message": "Missing rule id"}
        if not self.rule_store.toggle_rule(r_id, req.get("enabled")):
            return {"status": "error", "message": f"Rule '{r_id}' not found"}
        # The sync loop applies/removes the change within one tick.
        return {"status": "ok", "applied": False}

    def _handle_stop_daemon(self, req: dict) -> dict:
        logger.info("Received stop_daemon command via IPC. Shutting down...")
        self._request_shutdown()
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # IPC server
    # ------------------------------------------------------------------

    @staticmethod
    def _peer_uid(writer) -> int | None:
        try:
            sock = writer.transport.get_extra_info("socket")
            if sock is None:
                return None
            ucred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", ucred)[1]
        except Exception:
            return None

    def _authorized(self, uid) -> bool:
        if uid is None:
            return False
        if uid == 0:
            return True  # root owns the daemon
        return self.authorized_uid is not None and uid == self.authorized_uid

    async def _client_connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer_uid = self._peer_uid(writer)
        if not self._authorized(peer_uid):
            logger.warning("Rejecting IPC connection from unauthorized uid %s", peer_uid)
            writer.close()
            return
        self._clients.add(writer)
        try:
            while self.running:
                line = await reader.readline()
                if not line:
                    break
                if len(line) > MAX_REQUEST_BYTES:
                    res = {"status": "error", "message": "request too large"}
                else:
                    try:
                        req = json.loads(line.decode("utf-8"))
                        action = str(req.get("action", "")).lower()
                        if action == "get_snapshot":
                            res = self._handle_get_snapshot()
                        elif action in MUTATION_ACTIONS:
                            loop = asyncio.get_running_loop()
                            res = await loop.run_in_executor(None, self._handle_mutation, req)
                        else:
                            res = {"status": "error", "message": f"Unknown action '{action}'"}
                    except Exception as e:
                        logger.exception("Error processing client request")
                        res = {"status": "error", "message": str(e)}
                writer.write((json.dumps(res) + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            logger.exception("IPC client error")
        finally:
            self._clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    def _secure_socket(self):
        try:
            if self.authorized_uid is not None:
                pw = pwd.getpwuid(self.authorized_uid)
                os.chown(SOCKET_PATH, self.authorized_uid, pw.pw_gid)
            os.chmod(SOCKET_PATH, 0o600)
        except Exception as e:
            logger.warning("Failed to secure socket permissions: %s", e)

    # ------------------------------------------------------------------
    # Background sync loop
    # ------------------------------------------------------------------

    async def _sync_loop(self):
        while self.running:
            try:
                loop = asyncio.get_running_loop()
                snap = await loop.run_in_executor(None, self.process_monitor.get_full_snapshot)
                snap["interface"] = self.tc_engine.interface
                await loop.run_in_executor(None, self.sync_rules)
                tc_rates = await loop.run_in_executor(None, self.tc_engine.get_live_rates)
                if tc_rates:
                    self._overlay_tc_rates(snap, tc_rates)
                self.cached_snapshot = snap
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Error in sync loop: %s", e)
            await asyncio.sleep(1.0)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _request_shutdown(self):
        self.running = False
        loop, server = self._loop, self._server
        if loop is None:
            return
        try:
            # Close idle client connections (with a short delay so in-flight
            # responses like stop_daemon's can flush) and stop accepting.
            for writer in list(self._clients):
                loop.call_soon_threadsafe(lambda w=writer: loop.call_later(0.25, w.close))
            if server is not None:
                loop.call_soon_threadsafe(server.close)
        except Exception:
            pass

    def cleanup_runtime_files(self):
        for path in (SOCKET_PATH, PID_FILE):
            try:
                if os.path.exists(path) or os.path.islink(path):
                    os.unlink(path)
            except Exception:
                pass

    def shutdown(self):
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.running = False
        logger.info("Stopping BandwidthLimiter daemon...")
        if self._sync_task:
            self._sync_task.cancel()
        try:
            self.tc_engine.reset_all()
        except Exception as e:
            logger.error("TC reset during shutdown failed: %s", e)
        self.cleanup_runtime_files()

    async def start(self):
        self._loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            self._loop.add_signal_handler(sig, self._request_shutdown)
        self.running = True

        try:
            self.initialize_tc()
        except TCEngineError:
            self.cleanup_runtime_files()
            raise

        server = await asyncio.start_unix_server(self._client_connected, path=SOCKET_PATH)
        self._server = server
        self._secure_socket()
        self._sync_task = asyncio.create_task(self._sync_loop())
        logger.info("BandwidthLimiter daemon listening on %s (interface %s)",
                    SOCKET_PATH, self.tc_engine.interface)

        try:
            async with server:
                await server.serve_forever()
        except asyncio.CancelledError:
            # Normal shutdown: server.close() cancels serve_forever's future.
            pass
        finally:
            self.shutdown()


def main():
    parser = argparse.ArgumentParser(description="Bandwidth Limiter privileged daemon")
    parser.add_argument("--daemonize", action="store_true",
                        help="detach from the terminal (used by run.sh via pkexec)")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("Bandwidth Limiter daemon must run as root; launch it via run.sh (pkexec/sudo).",
              file=sys.stderr)
        sys.exit(1)

    existing = _existing_daemon_pid()
    if existing:
        print(f"Bandwidth Limiter daemon is already running (PID {existing}).", file=sys.stderr)
        sys.exit(1)

    authorized_uid = _invoking_uid()
    if authorized_uid is None:
        logger.warning("PKEXEC_UID/SUDO_UID not set; only root will be able to connect "
                       "to the daemon socket")

    prepare_runtime(authorized_uid)

    if args.daemonize:
        daemonize()

    daemon = DaemonService(authorized_uid)
    daemon.write_pid_file()

    try:
        asyncio.run(daemon.start())
    except TCEngineError as e:
        logger.error("Kernel TC initialization failed: %s", e)
        daemon.shutdown()
        sys.exit(1)
    except (KeyboardInterrupt, SystemExit):
        daemon.shutdown()
    except Exception as e:
        logger.exception("Daemon terminated with an unexpected error: %s", e)
        daemon.shutdown()
        sys.exit(1)


if __name__ == "__main__":
    main()
