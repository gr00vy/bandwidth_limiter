"""IPC Socket Client for BandwidthLimiter GUI.

Handles communication with the background daemon over Unix domain socket.
"""

import json
import logging
import os
import socket

logger = logging.getLogger("bandwidth_limiter.ipc_client")

SOCKET_PATHS = [
    "/tmp/bandwidth-limiter.sock",
    "/run/bandwidth-limiter.sock"
]

class IPCClient:
    def __init__(self):
        self.socket_path = self._find_active_socket()

    def _find_active_socket(self) -> str:
        for p in SOCKET_PATHS:
            if os.path.exists(p):
                return p
        return "/tmp/bandwidth-limiter.sock"

    def send_request(self, action: str, **kwargs) -> dict:
        """Send JSON-RPC request to daemon and return response."""
        self.socket_path = self._find_active_socket()
        if not os.path.exists(self.socket_path):
            return {"status": "error", "message": f"Daemon socket '{self.socket_path}' not found."}

        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5.0)
            sock.connect(self.socket_path)

            req = {"action": action, **kwargs}
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))

            buf = ""
            while True:
                chunk = sock.recv(4096).decode("utf-8")
                if not chunk:
                    break
                buf += chunk
                if "\n" in buf:
                    break

            sock.close()
            if buf.strip():
                return json.loads(buf.strip())
        except Exception as e:
            logger.warning(f"IPC request error ({action}): {e}")
            return {"status": "error", "message": str(e)}
        return {"status": "error", "message": "Empty response"}

    def get_snapshot(self) -> dict:
        return self.send_request("get_snapshot")

    def set_rule(self, target_type: str, target_value: str, dl_limit: str, ul_limit: str, dl_enabled: bool = True, ul_enabled: bool = True, priority: str = "Normal", enabled: bool = True, rule_id: str = None, name: str = "") -> dict:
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
            name=name
        )

    def delete_rule(self, rule_id: str) -> dict:
        return self.send_request("delete_rule", id=rule_id)

    def toggle_rule(self, rule_id: str, enabled: bool = None) -> dict:
        return self.send_request("toggle_rule", id=rule_id, enabled=enabled)

    def stop_daemon(self) -> dict:
        return self.send_request("stop_daemon")
