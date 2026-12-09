"""Tests for the live MCP/REST probes against real local HTTP servers."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.probe import probe_mcp, probe_rest

KEY = "secret-key-123456"


class MCPHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        if self.server.require_key and \
                self.headers.get("Authorization") != f"Bearer {KEY}":
            self._send(401, b'{"detail":"unauthorized"}')
            return
        if body.get("method") == "initialize":
            payload = {"jsonrpc": "2.0", "id": 1, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "serverInfo": {"name": "serena", "version": "0.1.0"}}}
            hdrs = {"mcp-session-id": "sess-1"}
            if self.server.sse:
                self._send_sse(payload, hdrs)
            else:
                self._send(200, json.dumps(payload).encode(), hdrs)
        elif body.get("method") == "tools/list":
            payload = {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                {"name": f"tool{i}",
                 "description": f"desc {i}" if i < 3 else None}
                for i in range(17)]}}
            if self.server.sse:
                self._send_sse(payload)
            else:
                self._send(200, json.dumps(payload).encode())
        else:
            self._send(202, b"")

    def _send_sse(self, payload, extra=None):
        data = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
        self._send(200, data, extra, ctype="text/event-stream")

    def _send(self, code, data, extra=None, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class RESTHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.server.require_key and \
                self.headers.get("Authorization") != f"Bearer {KEY}":
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/openapi.json":
            doc = {"openapi": "3.1", "paths": {f"/p{i}": {} for i in range(21)}}
            data = json.dumps(doc).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/docs":
            body = b"<html>swagger</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def mcp_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
    srv.require_key = True
    srv.sse = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest.fixture
def rest_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), RESTHandler)
    srv.require_key = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


class TestProbeMcp:
    def test_full_handshake_counts_tools(self, mcp_server):
        r = probe_mcp("127.0.0.1", mcp_server.server_address[1], KEY)
        assert r["ok"] is True
        assert r["server"]["name"] == "serena"
        assert r["tools"] == 17
        assert "17 个工具" in r["summary"]
        assert r["latency_ms"] >= 0

    def test_tool_list_captured_with_descriptions(self, mcp_server):
        r = probe_mcp("127.0.0.1", mcp_server.server_address[1], KEY)
        tl = r["tool_list"]
        assert len(tl) == 17
        assert tl[0] == {"name": "tool0", "description": "desc 0"}
        assert tl[16]["description"] == ""  # missing descriptions normalized

    def test_sse_response_parsed(self, mcp_server):
        mcp_server.sse = True
        r = probe_mcp("127.0.0.1", mcp_server.server_address[1], KEY)
        assert r["ok"] is True and r["tools"] == 17

    def test_bad_key_reports_auth_failure(self, mcp_server):
        r = probe_mcp("127.0.0.1", mcp_server.server_address[1], "wrong")
        assert r["ok"] is False
        assert "401" in r["error"]

    def test_dead_port_reports_connection_error(self):
        r = probe_mcp("127.0.0.1", 1, "")  # port 1: nothing listens
        assert r["ok"] is False
        assert "连不上" in r["error"]

    def test_no_key_still_probes(self, mcp_server):
        mcp_server.require_key = False
        r = probe_mcp("127.0.0.1", mcp_server.server_address[1], "")
        assert r["ok"] is True


class TestProbeRest:
    def test_openapi_and_docs_ok(self, rest_server):
        r = probe_rest("127.0.0.1", rest_server.server_address[1], KEY)
        assert r["ok"] is True
        assert r["paths"] == 21
        assert r["docs_ok"] is True
        assert "21 个 REST 路径" in r["summary"]

    def test_bad_key_reports_auth_failure(self, rest_server):
        r = probe_rest("127.0.0.1", rest_server.server_address[1], "wrong")
        assert r["ok"] is False and "401" in r["error"]

    def test_dead_port_reports_connection_error(self):
        r = probe_rest("127.0.0.1", 1, "")
        assert r["ok"] is False and "连不上" in r["error"]


class TestZrokInterstitialHeader:
    def test_zrok_public_urls_get_bypass_header(self):
        from app.probe import _auth_headers, is_zrok_public
        assert is_zrok_public("https://abc.shares.zrok.io/mcp") is True
        assert is_zrok_public("http://127.0.0.1:9201/mcp") is False
        h = _auth_headers("k", url="https://abc.shares.zrok.io/mcp")
        assert h["skip_zrok_interstitial"] == "1"
        assert h["Authorization"] == "Bearer k"
        # local entries must not carry it
        h2 = _auth_headers("k", url="http://127.0.0.1:9201/mcp")
        assert "skip_zrok_interstitial" not in h2
