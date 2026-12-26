"""IPC Socket Client for BandwidthLimiter GUI.

Handles communication with the on-demand privileged daemon over its Unix
domain socket in /run/bandwidth-limiter. There is a single canonical socket
path (root-owned runtime directory), and connection errors are reported
precisely so the GUI can surface them instead of failing silently.
"""

import json
import logging
import socket

from src.core.paths import SOCKET_PATH

logger = logging.getLogger("bandwidth_limiter.ipc_client")


class IPCClient:
    def __init__(self, socket_path: str = None):
        self.socket_path = socket_path or SOCKET_PATH

    def send_request(self, action: str, **kwargs) -> dict:
        """Send a JSON request to the daemon and return the response dict."""
        req = {"action": action, **kwargs}
        buf = b""
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            try:
                sock.connect(self.socket_path)
                sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
                while b"\n" not in buf:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            finally:
                sock.close()
        except FileNotFoundError:
            return {"status": "error",
                    "message": f"Daemon socket '{self.socket_path}' not found. "
                               "The daemon is not running."}
        except ConnectionRefusedError:
            return {"status": "error",
                    "message": f"Daemon socket '{self.socket_path}' is stale. "
                               "Restart the application to start a new daemon."}
        except socket.timeout:
            return {"status": "error", "message": "Daemon did not respond in time."}
        except PermissionError:
            return {"status": "error",
                    "message": f"Not authorized to connect to '{self.socket_path}'."}
        except Exception as e:
            logger.warning("IPC request error (%s): %s", action, e)
            return {"status": "error", "message": str(e)}

        if not buf.strip():
            return {"status": "error", "message": "Empty response from daemon"}
        try:
            return json.loads(buf.decode("utf-8"))
        except Exception as e:
            return {"status": "error", "message": f"Invalid response from daemon: {e}"}

    def get_snapshot(self) -> dict:
        return self.send_request("get_snapshot")

    def set_rule(self, target_type: str, target_value: str, dl_limit: str, ul_limit: str,
                 dl_enabled: bool = True, ul_enabled: bool = True,
                 priority: str = "Normal", enabled: bool = True,
                 rule_id: str = None, name: str = "") -> dict:
        return self.send_request(
            "set_rule",
            id=rule_id,
            target_type=target_type,
            target_value=target_value,
            dl_limit=dl_limit,
            ul_limit=ul_limit,
            dl_enabled=dl_enabled,
            ul_enabled=ul_enabled,
            priority=priority,
            enabled=enabled,
            name=name,
        )

    def delete_rule(self, rule_id: str) -> dict:
        return self.send_request("delete_rule", id=rule_id)

    def toggle_rule(self, rule_id: str, enabled: bool = None) -> dict:
        return self.send_request("toggle_rule", id=rule_id, enabled=enabled)

    def stop_daemon(self) -> dict:
        return self.send_request("stop_daemon")
