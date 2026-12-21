"""Cloudflare control-plane client: the settings page must show the API's
raw error text (never a bare status), DNS creation must be idempotent, and
the /ready probe is the honest tunnel lamp."""
import http.server
import json
import threading

import pytest

from app import cloudflare as cf


class _FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_request_returns_result_and_sends_bearer(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["auth"] = req.get_header("Authorization")
        seen["method"] = req.get_method()
        seen["url"] = req.full_url
        return _FakeResp({"success": True, "result": [{"id": "acc1"}]})

    monkeypatch.setattr(cf.urllib.request, "urlopen", fake_urlopen)
    out = cf.request("GET", "/accounts", "tok-123")
    assert out == [{"id": "acc1"}]
    assert seen["auth"] == "Bearer tok-123"
    assert seen["url"].startswith(cf.CF_API + "/accounts")


def test_request_surfaces_api_error_text(monkeypatch):
    def fake_urlopen(req, timeout=None):
        return _FakeResp({"success": False,
                          "errors": [{"code": 9109, "message": "Invalid API Token"}]})

    monkeypatch.setattr(cf.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(cf.CloudflareError) as ei:
        cf.request("GET", "/zones", "bad-token")
    assert "9109" in str(ei.value) and "Invalid API Token" in str(ei.value)
    assert ei.value.codes == {9109}


def test_ensure_dns_skips_existing(monkeypatch):
    calls = []

    def fake_request(method, path, token, body=None, timeout=30):
        calls.append(method)
        if method == "GET":
            return [{"id": "rec1"}]
        raise AssertionError("POST must not happen when the record exists")

    monkeypatch.setattr(cf, "request", fake_request)
    cf.ensure_dns("t", "z1", "p1-mcp.example.com", "tun")
    assert calls == ["GET"]


def test_ensure_dns_creates_and_treats_already_exists_as_ok(monkeypatch):
    calls = []

    def fake_request(method, path, token, body=None, timeout=30):
        calls.append((method, body))
        if method == "GET":
            return []
        if calls[-1][0] == "POST" and len([c for c in calls if c[0] == "POST"]) == 1:
            return {"id": "new"}
        raise cf.CloudflareError("81053: Record already exists",
                                 [{"code": 81053, "message": "Record already exists"}])

    monkeypatch.setattr(cf, "request", fake_request)
    cf.ensure_dns("t", "z1", "p1-mcp.example.com", "tun")
    body = [c[1] for c in calls if c[0] == "POST"][0]
    assert body["type"] == "CNAME" and body["proxied"] is True
    assert body["content"] == "tun.cfargotunnel.com"


def test_find_or_create_tunnel_reuses_existing(monkeypatch):
    monkeypatch.setattr(cf, "find_tunnel",
                        lambda token, account_id, name: {"id": "t-old"})
    monkeypatch.setattr(cf, "create_tunnel",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("leak")))
    assert cf.find_or_create_tunnel("t", "a")["id"] == "t-old"


def test_find_or_create_tunnel_creates_when_absent(monkeypatch):
    monkeypatch.setattr(cf, "find_tunnel",
                        lambda token, account_id, name: None)
    monkeypatch.setattr(cf, "create_tunnel",
                        lambda token, account_id, name: {"id": "t-new"})
    assert cf.find_or_create_tunnel("t", "a")["id"] == "t-new"


def test_cloudflared_ready_against_local_server():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        assert cf.cloudflared_ready(port) is True
        # a dead port is NOT ready - a live process without edge connections
        # must never light the green lamp
        assert cf.cloudflared_ready(port + 1) is False
    finally:
        srv.shutdown()


def test_verify_token_checks_active_status(monkeypatch):
    monkeypatch.setattr(cf, "request",
                        lambda *a, **k: {"status": "disabled"})
    with pytest.raises(cf.CloudflareError):
        cf.verify_token("t")
