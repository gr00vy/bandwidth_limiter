import os
import socket
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.gui.ipc_client import IPCClient


class TestIPCClient:
    def test_missing_socket_reports_not_found(self, tmp_path):
        client = IPCClient(socket_path=str(tmp_path / "missing.sock"))
        res = client.get_snapshot()
        assert res["status"] == "error"
        assert "not found" in res["message"]

    def test_stale_socket_reports_stale(self, tmp_path):
        sock_path = str(tmp_path / "stale.sock")
        # Bind a socket file without listening: connects get ECONNREFUSED.
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(sock_path)
        try:
            client = IPCClient(socket_path=sock_path)
            res = client.get_snapshot()
            assert res["status"] == "error"
            assert "stale" in res["message"]
        finally:
            s.close()
            os.unlink(sock_path)

    def test_responding_socket_returns_parsed_response(self, tmp_path):
        sock_path = str(tmp_path / "live.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(sock_path)
        server.listen(1)

        import threading

        def serve():
            conn, _ = server.accept()
            data = conn.recv(65536)
            conn.sendall(b'{"status": "ok", "snapshot": {}}\n')
            conn.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            client = IPCClient(socket_path=sock_path)
            res = client.get_snapshot()
            assert res == {"status": "ok", "snapshot": {}}
        finally:
            t.join(timeout=5)
            server.close()
            os.unlink(sock_path)
