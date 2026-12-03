import asyncio
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app.gateway as gateway_mod
from app.gateway import Gateway, clear_access_log, query_access

PROXY_V2_SIG = b"\r\n\r\n\x00\r\nQUIT\n"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def access_db(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_mod, "DB_PATH", tmp_path / "access.db")
    clear_access_log()
    yield
    clear_access_log()


@pytest.fixture()
def upstream():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


def proxy_v2_header(src_ip="203.0.113.9", dst_ip="10.0.0.1", src_port=5555, dst_port=80):
    payload = struct.pack(
        "!4s4sHH", socket.inet_aton(src_ip), socket.inet_aton(dst_ip),
        src_port, dst_port,
    )
    return PROXY_V2_SIG + struct.pack("!BBH", 0x21, 0x11, len(payload)) + payload


def send_request(port: int, extra: bytes = b"") -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n" + extra)
        chunks = []
        while True:
            data = s.recv(4096)
            if not data:
                break
            chunks.append(data)
    return b"".join(chunks)


class TestProjectAttribution:
    def test_two_gateways_tag_projects(self, access_db, upstream):
        gw_a = Gateway(listen_port=free_port(), target_port=upstream, project="projA")
        gw_b = Gateway(listen_port=free_port(), target_port=upstream, project="projB")
        assert gw_a.start() and gw_b.start()
        try:
            send_request(gw_a.listen_port)
            send_request(gw_b.listen_port)
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 2:
                time.sleep(0.1)
            rows = query_access(limit=10)["rows"]
            projects = {r["project"] for r in rows if r["request_line"].startswith("GET")}
            assert projects == {"projA", "projB"}
        finally:
            gw_a.stop()
            gw_b.stop()

    def test_project_filter(self, access_db, upstream):
        gw = Gateway(listen_port=free_port(), target_port=upstream, project="only-me")
        assert gw.start()
        try:
            send_request(gw.listen_port)
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 1:
                time.sleep(0.1)
            assert query_access(project="only-me")["total"] == 1
            assert query_access(project="other")["total"] == 0
        finally:
            gw.stop()


class TestRealIpAndBlocking:
    def test_proxy_v2_real_ip_recorded(self, access_db, upstream):
        gw = Gateway(listen_port=free_port(), target_port=upstream, project="p")
        assert gw.start()
        try:
            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5) as s:
                s.sendall(proxy_v2_header() + b"GET / HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
                s.recv(4096)
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 1:
                time.sleep(0.1)
            rows = query_access()["rows"]
            assert any(r["ip"] == "203.0.113.9" for r in rows)
        finally:
            gw.stop()

    def test_shared_blocked_set_blocks_connection(self, access_db, upstream):
        shared: set = set()
        gw = Gateway(listen_port=free_port(), target_port=upstream,
                     blocked_ips=shared, project="p")
        assert gw.start()
        try:
            shared.add("198.51.100.7")
            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5) as s:
                s.sendall(proxy_v2_header(src_ip="198.51.100.7"))
                resp = s.recv(4096)
            assert resp == b""
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 1:
                time.sleep(0.1)
            rows = query_access()["rows"]
            blocked = [r for r in rows if r["blocked"]]
            assert blocked and blocked[0]["ip"] == "198.51.100.7"

            shared.discard("198.51.100.7")
            send_request(gw.listen_port)
            deadline = time.time() + 5
            rows = []
            while time.time() < deadline:
                rows = [r for r in query_access()["rows"] if not r["blocked"]]
                if rows:
                    break
                time.sleep(0.1)
            assert rows and rows[0]["request_line"].startswith("GET")
        finally:
            gw.stop()

    def test_blocked_set_is_reference_not_copy(self, access_db, upstream):
        shared: set = set()
        gw = Gateway(listen_port=free_port(), target_port=upstream,
                     blocked_ips=shared, project="p")
        assert gw.blocked is shared
        gw.stop()


class TestLifecycle:
    def test_stop_releases_port(self, access_db, upstream):
        port = free_port()
        gw = Gateway(listen_port=port, target_port=upstream, project="p")
        assert gw.start()
        gw.stop()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=1)
                s.close()
                time.sleep(0.2)
            except OSError:
                return
        pytest.fail("port still open after stop")

    def test_upstream_down_returns_502(self, access_db):
        dead = free_port()
        gw = Gateway(listen_port=free_port(), target_port=dead, project="p")
        assert gw.start()
        try:
            resp = send_request(gw.listen_port)
            assert b"502" in resp.split(b"\r\n")[0]
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 1:
                time.sleep(0.1)
            rows = query_access()["rows"]
            assert rows and rows[0]["status_line"] == "502"
        finally:
            gw.stop()
