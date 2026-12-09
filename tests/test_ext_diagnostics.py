"""P0 completeness features: per-source MCP probes (http tool inventory +
stdio spawn handshake), source descriptions, and the reachability item in
envcheck."""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import probe as probe_mod  # noqa: E402
from app.config_store import ConfigStore, validate  # noqa: E402
from app.generators import project_mcp_sources, stdio_command  # noqa: E402

FAKE_STDIO = Path(__file__).resolve().parent / "fake_stdio_mcp.py"


def _base_cfg(servers, project_refs=None):
    import app.config_store as cs
    cfg = cs._merge(cs.DEFAULTS, {})
    cfg["mcp_servers"] = servers
    cfg["projects"] = [{
        "name": "demo", "path": "/code/demo", "api_key": "k",
        "enabled": True, "mcp_servers": project_refs or [],
        "ports": {"serena": 9121, "mcpo_internal": 8200, "gw_mcp": 9201,
                  "gw_rest": 8123, "remote_mcp": 19201, "remote_rest": 18123},
    }]
    return cfg


class TestStdioCommand:
    def test_splits_with_windows_safe_quotes(self):
        cmd = stdio_command({"command": 'uvx "mcp server" --flag "a b"'})
        assert cmd == ["uvx", "mcp server", "--flag", "a b"]


class TestDescriptionValidation:
    def test_description_ok(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "description": "时间查询", "enabled": True}]))
        assert errs == []

    def test_description_must_be_text(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "description": 123, "enabled": True}]))
        assert any("用途描述必须是文本" in e for e in errs)

    def test_description_length_capped(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "description": "x" * 501, "enabled": True}]))
        assert any("用途描述太长" in e for e in errs)


class TestDescriptionFlowsToSources:
    def test_project_mcp_sources_carries_description(self):
        cfg = _base_cfg(
            [{"name": "time", "transport": "http", "url": "http://x/mcp",
              "description": "时间查询", "enabled": True}],
            project_refs=["time"])
        src = project_mcp_sources(cfg, cfg["projects"][0])[0]
        assert src["description"] == "时间查询"


class TestAuthValidation:
    def test_headers_ok(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "headers": {"Authorization": "Bearer xyz"},
                                    "enabled": True}]))
        assert errs == []

    def test_env_ok(self):
        errs = validate(_base_cfg([{"name": "py", "transport": "stdio",
                                    "command": "uvx mcp-server-time",
                                    "env": {"API_TOKEN": "xyz"}, "enabled": True}]))
        assert errs == []

    def test_headers_must_be_object(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "headers": "Authorization: Bearer xyz",
                                    "enabled": True}]))
        assert any("headers 必须是" in e for e in errs)

    def test_env_must_be_object(self):
        errs = validate(_base_cfg([{"name": "py", "transport": "stdio",
                                    "command": "uvx mcp-server-time",
                                    "env": ["API_TOKEN=xyz"], "enabled": True}]))
        assert any("env 必须是" in e for e in errs)

    def test_headers_values_must_be_strings(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "headers": {"X-Tier": 3}, "enabled": True}]))
        assert any("headers 必须是" in e for e in errs)


class TestInsecureTlsValidation:
    def test_bool_ok(self):
        errs = validate(_base_cfg([{"name": "selfsigned", "transport": "http",
                                    "url": "https://x/mcp", "insecure_tls": True,
                                    "enabled": True}]))
        assert errs == []

    def test_non_bool_rejected(self):
        errs = validate(_base_cfg([{"name": "selfsigned", "transport": "http",
                                    "url": "https://x/mcp", "insecure_tls": "yes",
                                    "enabled": True}]))
        assert any("insecure_tls" in e for e in errs)


class TestInsecureTlsFlowsToHub:
    def test_reaches_spec_and_script(self):
        from app.generators import render_hub_script
        cfg = _base_cfg(
            [{"name": "selfsigned", "transport": "http",
              "url": "https://intranet.local/mcp", "insecure_tls": True,
              "enabled": True}],
            project_refs=["selfsigned"])
        (src,) = [s for s in project_mcp_sources(cfg, cfg["projects"][0])
                  if s["name"] == "selfsigned"]
        assert src["insecure_tls"] is True
        script = render_hub_script(cfg, cfg["projects"][0])
        assert "StreamableHttpTransport" in script and "verify=False" in script

    def test_normal_source_avoids_transport_form(self):
        from app.generators import render_hub_script
        cfg = _base_cfg(
            [{"name": "plain", "transport": "http", "url": "http://x/mcp",
              "enabled": True}],
            project_refs=["plain"])
        script = render_hub_script(cfg, cfg["projects"][0])
        # the transport form appears only in template code guarded by the
        # insecure branch; a plain source must hit create_proxy(url) instead
        assert 'create_proxy(src["url"])' in script


class TestProbeSelfSignedTls:
    """probe_mcp_url against a REAL https server with a self-signed cert
    (tests/selfsigned_cert.pem, CN=localhost, test-only material)."""

    def _server(self):
        from tests.test_probe import KEY, MCPHandler
        from http.server import ThreadingHTTPServer
        import ssl
        srv = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        srv.require_key, srv.sse = True, False
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        base = Path(__file__).resolve().parent
        ctx.load_cert_chain(base / "selfsigned_cert.pem",
                            base / "selfsigned_key.pem")
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, KEY

    def test_default_verification_fails(self):
        srv, _ = self._server()
        try:
            r = probe_mod.probe_mcp_url(
                f"https://localhost:{srv.server_address[1]}/mcp", "", timeout=10,
                extra_headers={"Authorization": f"Bearer selfsigned-key"})
            assert r["ok"] is False and "SSL" in (r.get("error") or "") or not r["ok"]
        finally:
            srv.shutdown()

    def test_verify_tls_false_shows_inventory(self):
        srv, key = self._server()
        try:
            r = probe_mod.probe_mcp_url(
                f"https://localhost:{srv.server_address[1]}/mcp", "", timeout=10,
                extra_headers={"Authorization": f"Bearer {key}"},
                verify_tls=False)
            assert r["ok"] is True
            assert r["tools"] == 17
        finally:
            srv.shutdown()


class TestAuthFlowsToSources:
    def test_http_headers_reach_spec(self):
        cfg = _base_cfg(
            [{"name": "secure", "transport": "http", "url": "http://x/mcp",
              "headers": {"Authorization": "Bearer t"}, "enabled": True}],
            project_refs=["secure"])
        (src,) = [s for s in project_mcp_sources(cfg, cfg["projects"][0])
                  if s["name"] == "secure"]
        assert src["headers"] == {"Authorization": "Bearer t"}

    def test_stdio_env_reaches_spec(self):
        cfg = _base_cfg(
            [{"name": "py", "transport": "stdio", "command": "uvx mcp-server-time",
              "env": {"API_TOKEN": "t"}, "enabled": True}],
            project_refs=["py"])
        (src,) = [s for s in project_mcp_sources(cfg, cfg["projects"][0])
                  if s["name"] == "py"]
        assert src["stdio"]["env"] == {"API_TOKEN": "t"}


class TestProbeCarriesHeadersOnEveryRequest:
    """A server that enforces auth on tools/list too must still reveal its
    inventory: extra_headers must ride along on ALL probe requests, not just
    the initial handshake."""

    def _server(self, require_key=True):
        from tests.test_probe import KEY, MCPHandler
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), MCPHandler)
        srv.require_key = require_key
        srv.sse = False
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, KEY

    def test_tool_inventory_with_per_request_auth(self):
        srv, key = self._server()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
            result = probe_mod.probe_mcp_url(
                url, "", timeout=10,
                extra_headers={"Authorization": f"Bearer {key}"})
            assert result["ok"] is True
            assert result["tools"] == 17
            assert result["tool_list"][0]["name"] == "tool0"
        finally:
            srv.shutdown()

    def test_missing_headers_reported_401(self):
        srv, _ = self._server()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
            result = probe_mod.probe_mcp_url(url, "", timeout=10)
            assert result["ok"] is False and result["status"] == 401
        finally:
            srv.shutdown()


class TestHubScriptAuth:
    def _project(self, cfg):
        return cfg["projects"][0]

    def test_http_source_with_headers_uses_mcpconfig_form(self):
        from app.generators import render_hub_script
        cfg = _base_cfg(
            [{"name": "secure", "transport": "http", "url": "http://x/mcp",
              "headers": {"Authorization": "Bearer t"}, "enabled": True}],
            project_refs=["secure"])
        script = render_hub_script(cfg, self._project(cfg))
        assert '"headers": src["headers"]' in script
        assert '"mcpServers": {"default": {' in script

    def test_http_source_without_headers_keeps_plain_form(self):
        import base64
        import json as jsonlib
        import re as relib
        from app.generators import render_hub_script
        cfg = _base_cfg(
            [{"name": "plain", "transport": "http", "url": "http://x/mcp",
              "enabled": True}],
            project_refs=["plain"])
        script = render_hub_script(cfg, self._project(cfg))
        assert 'create_proxy(src["url"])' in script
        # the embedded spec itself must carry no headers for this source
        b64 = relib.search(r'([A-Za-z0-9+/=]{40,})', script).group(1)
        spec = jsonlib.loads(base64.b64decode(b64))
        (src,) = [s for s in spec["sources"] if s.get("name") == "plain"]
        assert "headers" not in src


class TestBriefingDescription:
    def test_briefing_includes_description(self):
        from app.briefing import build_briefing
        cfg = _base_cfg(
            [{"name": "time", "transport": "http", "url": "http://x/mcp",
              "description": "时间与时区查询服务", "enabled": True}],
            project_refs=["time"])
        endpoints = {"mcp": "http://127.0.0.1:9201/mcp",
                     "rest": "http://127.0.0.1:8123",
                     "docs": "http://127.0.0.1:8123/docs", "via_tunnel": False}
        md = build_briefing(cfg, cfg["projects"][0], endpoints)
        assert "时间与时区查询服务" in md
        assert "time_" in md


class TestProbeStdio:
    def test_handshake_and_tool_inventory(self):
        r = probe_mod.probe_mcp_stdio(
            [sys.executable, str(FAKE_STDIO)], timeout=15)
        assert r["ok"] is True, r
        assert r["server"]["name"] == "fake-stdio"
        assert r["tools"] == 2
        assert r["tool_list"][0] == {"name": "fake_echo", "description": "echo back"}

    def test_unresponsive_server_reports_timeout(self):
        r = probe_mod.probe_mcp_stdio(
            [sys.executable, "-c", "import time; time.sleep(60)"], timeout=3)
        assert r["ok"] is False
        assert "超时" in r["error"] or "退出" in r["error"]

    def test_unspawnable_command_reports_clearly(self):
        r = probe_mod.probe_mcp_stdio(["definitely-not-a-real-cmd-xyz"], timeout=5)
        assert r["ok"] is False and "启动不了" in r["error"]


class TestServerTestEndpoint:
    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import app.config_store as cs
        import app.gateway as gw
        from app.main import create_app
        from tests.test_api import FakeManager
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(gw, "DB_PATH", tmp_path / "access.db")
        store = ConfigStore()
        app = create_app(store, FakeManager())
        c = TestClient(app)
        c.store = store
        return c

    def _put_server(self, client, srv):
        r = client.put("/api/config", json={"mcp_servers": [srv]})
        assert r.status_code == 200, r.text

    def test_http_source_test_returns_inventory(self, client, monkeypatch):
        self._put_server(client, {"name": "fetch", "transport": "http",
                                  "url": "http://127.0.0.1:9000/mcp",
                                  "enabled": True})
        monkeypatch.setattr(probe_mod, "probe_mcp_url", lambda *a, **k: {
            "ok": True, "kind": "mcp", "status": 200,
            "server": {"name": "fetch-srv"}, "tools": 2,
            "tool_list": [{"name": "a", "description": "x"}],
            "latency_ms": 3, "summary": "握手 OK"})
        r = client.post("/api/mcp_servers/test", json={"name": "fetch"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["tools"] == 2
        assert body["tool_list"][0]["name"] == "a"

    def test_stdio_source_test_spawns_real_probe(self, client, monkeypatch):
        self._put_server(client, {"name": "fake", "transport": "stdio",
                                  "command": f"{sys.executable} {FAKE_STDIO}",
                                  "enabled": True})
        r = client.post("/api/mcp_servers/test", json={"name": "fake"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["tools"] == 2

    def test_unknown_server_404(self, client):
        r = client.post("/api/mcp_servers/test", json={"name": "ghost"})
        assert r.status_code == 404


class TestEnvcheckReachability:
    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        import app.config_store as cs
        import app.gateway as gw
        from app.main import create_app
        from tests.test_api import FakeManager
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(gw, "DB_PATH", tmp_path / "access.db")
        app = create_app(ConfigStore(), FakeManager())
        return TestClient(app)

    def setup_method(self):
        from app.api import _reach_cache
        _reach_cache.clear()

    def _put(self, client, servers):
        r = client.put("/api/config", json={"mcp_servers": servers})
        assert r.status_code == 200, r.text

    def _reach_item(self, client):
        items = client.get("/api/envcheck").json()["items"]
        return next((i for i in items if i["name"] == "外部源可达"), None)

    def test_http_probe_ok_and_dead(self, client, monkeypatch):
        self._put(client, [{"name": "fetch", "transport": "http",
                            "url": "http://x/mcp", "enabled": True}])
        monkeypatch.setattr(probe_mod, "probe_mcp_url",
                            lambda *a, **k: {"ok": True})
        item = self._reach_item(client)
        assert item and item["ok"] is True and "1/1 可达" in item["detail"]

        # a dead source must be visible, not silent
        from app.api import _reach_cache
        _reach_cache.clear()
        monkeypatch.setattr(probe_mod, "probe_mcp_url",
                            lambda *a, **k: {"ok": False, "error": "boom"})
        item = self._reach_item(client)
        assert item and item["ok"] is False and "fetch" in item["detail"]

    def test_stdio_source_checked_by_command_existence(self, client, monkeypatch):
        self._put(client, [{"name": "py", "transport": "stdio",
                            "command": f"{sys.executable} -c x", "enabled": True}])
        item = self._reach_item(client)
        assert item and item["ok"] is True

        from app.api import _reach_cache
        _reach_cache.clear()
        self._put(client, [{"name": "py", "transport": "stdio",
                            "command": "not-a-real-bin-xyz -c x", "enabled": True}])
        item = self._reach_item(client)
        assert item and item["ok"] is False

    def test_results_cached_within_ttl(self, client, monkeypatch):
        self._put(client, [{"name": "fetch", "transport": "http",
                            "url": "http://x/mcp", "enabled": True}])
        calls = []

        def fake_probe(*a, **k):
            calls.append(1)
            return {"ok": True}

        monkeypatch.setattr(probe_mod, "probe_mcp_url", fake_probe)
        self._reach_item(client)
        self._reach_item(client)
        assert len(calls) == 1  # second read within TTL must not re-probe
