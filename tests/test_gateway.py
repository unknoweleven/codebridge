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


class TestHostRewriteAndAuth:
    @pytest.fixture()
    def capturing_upstream(self):
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                captured["host"] = self.headers.get("Host")
                captured["auth"] = self.headers.get("Authorization")
                captured["body"] = body
                captured["method"] = self.command
                out = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = _handle

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_address[1], captured
        server.shutdown()

    def _request(self, port, method="GET", body=b"", headers=None):
        head = f"{method} /mcp HTTP/1.1\r\nHost: vps.example.com:19201\r\n"
        for key, value in (headers or {}).items():
            head += f"{key}: {value}\r\n"
        head += f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(head.encode() + body)
            chunks = []
            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks.append(data)
        return b"".join(chunks)

    def test_host_header_rewritten(self, access_db, capturing_upstream):
        target_port, captured = capturing_upstream
        gw = Gateway(listen_port=free_port(), target_port=target_port, project="p")
        assert gw.start()
        try:
            resp = self._request(gw.listen_port)
            assert b"200" in resp.split(b"\r\n")[0]
            assert captured["host"] == f"127.0.0.1:{target_port}"
        finally:
            gw.stop()

    def test_post_body_forwarded(self, access_db, capturing_upstream):
        target_port, captured = capturing_upstream
        gw = Gateway(listen_port=free_port(), target_port=target_port, project="p")
        assert gw.start()
        try:
            payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
            resp = self._request(gw.listen_port, method="POST", body=payload,
                                 headers={"Content-Type": "application/json"})
            assert b"200" in resp.split(b"\r\n")[0]
            assert captured["method"] == "POST"
            assert captured["body"] == payload
        finally:
            gw.stop()

    def test_api_key_enforced(self, access_db, capturing_upstream):
        target_port, captured = capturing_upstream
        gw = Gateway(listen_port=free_port(), target_port=target_port,
                     project="p", api_key="s3cret")
        assert gw.start()
        try:
            resp = self._request(gw.listen_port)
            assert b"401" in resp.split(b"\r\n")[0]
            assert b"WWW-Authenticate: Bearer" in resp

            resp = self._request(gw.listen_port, headers={"Authorization": "Bearer wrong"})
            assert b"401" in resp.split(b"\r\n")[0]

            resp = self._request(gw.listen_port, headers={"Authorization": "Bearer s3cret"})
            assert b"200" in resp.split(b"\r\n")[0]
            assert captured["auth"] == "Bearer s3cret"

            resp = self._request(gw.listen_port, headers={"X-API-Key": "s3cret"})
            assert b"200" in resp.split(b"\r\n")[0]

            resp = self._request(gw.listen_port, method="OPTIONS",
                                 headers={"Origin": "http://x", "Access-Control-Request-Method": "POST"})
            assert b"401" not in resp.split(b"\r\n")[0]
        finally:
            gw.stop()

    def test_no_auth_when_key_empty(self, access_db, capturing_upstream):
        target_port, _ = capturing_upstream
        gw = Gateway(listen_port=free_port(), target_port=target_port,
                     project="p", api_key="")
        assert gw.start()
        try:
            resp = self._request(gw.listen_port)
            assert b"200" in resp.split(b"\r\n")[0]
        finally:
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


class TestForwardedFor:
    def test_xff_from_loopback_peer_is_used(self, access_db, upstream):
        gw = Gateway(listen_port=free_port(), target_port=upstream, project="p")
        assert gw.start()
        try:
            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5) as s:
                s.sendall(b"GET / HTTP/1.1\r\nHost: t\r\nX-Forwarded-For: 198.51.100.7\r\n"
                          b"Connection: close\r\n\r\n")
                while s.recv(4096):
                    pass
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 1:
                time.sleep(0.1)
            rows = query_access()["rows"]
            assert rows and rows[0]["ip"] == "198.51.100.7"
        finally:
            gw.stop()

    def test_xff_from_non_loopback_peer_is_ignored(self, access_db, upstream):
        gw = Gateway(listen_port=free_port(), target_port=upstream, project="p")
        assert gw.start()
        try:
            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5,
                                          source_address=("127.0.0.5", 0)) as s:
                s.sendall(b"GET / HTTP/1.1\r\nHost: t\r\nX-Forwarded-For: 198.51.100.9\r\n"
                          b"Connection: close\r\n\r\n")
                while s.recv(4096):
                    pass
            deadline = time.time() + 5
            while time.time() < deadline and query_access()["total"] < 1:
                time.sleep(0.1)
            rows = query_access()["rows"]
            assert rows and rows[0]["ip"] == "127.0.0.5"
        finally:
            gw.stop()


DOCS_SHELL = (
    b'<!DOCTYPE html><html><head>'
    b'<link href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css" rel="stylesheet">'
    b'</head><body><script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js">'
    b'</script></body></html>'
)


@pytest.fixture()
def docs_upstream():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/docs":
                body = DOCS_SHELL
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
            else:
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


class TestOfflineDocs:
    def test_docs_rewrites_cdn_to_local(self, access_db, docs_upstream):
        gw = Gateway(listen_port=free_port(), target_port=docs_upstream, project="p")
        assert gw.start()
        try:
            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5) as s:
                s.sendall(b"GET /docs HTTP/1.1\r\nHost: t\r\nConnection: close\r\n\r\n")
                raw = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    raw += chunk
            assert b"cdn.jsdelivr.net" not in raw
            assert b"/-/swagger/swagger-ui.css" in raw
            assert b"/-/swagger/swagger-ui-bundle.js" in raw
            assert raw.startswith(b"HTTP/1.1 200 OK")
        finally:
            gw.stop()

    def test_swagger_assets_served_locally(self, access_db, docs_upstream):
        gw = Gateway(listen_port=free_port(), target_port=docs_upstream, project="p")
        assert gw.start()
        try:
            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5) as s:
                s.sendall(b"GET /-/swagger/swagger-ui.css HTTP/1.1\r\nHost: t\r\n"
                          b"Connection: close\r\n\r\n")
                raw = b""
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    raw += chunk
            assert raw.startswith(b"HTTP/1.1 200 OK")
            assert b"text/css" in raw
            assert len(raw) > 100000  # the real bundled asset, not a stub

            with socket.create_connection(("127.0.0.1", gw.listen_port), timeout=5) as s:
                s.sendall(b"GET /-/swagger/nope.js HTTP/1.1\r\nHost: t\r\n"
                          b"Connection: close\r\n\r\n")
                raw = s.recv(4096)
            assert raw.startswith(b"HTTP/1.1 404")
        finally:
            gw.stop()

    def test_other_paths_still_proxied(self, access_db, docs_upstream):
        gw = Gateway(listen_port=free_port(), target_port=docs_upstream, project="p")
        assert gw.start()
        try:
            raw = send_request(gw.listen_port)  # path / -> upstream JSON
            assert b"HTTP/1.0 200 OK" in raw or b"HTTP/1.1 200 OK" in raw
            assert b"application/json" in raw
        finally:
            gw.stop()
