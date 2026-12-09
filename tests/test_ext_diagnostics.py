"""P0 completeness features: per-source MCP probes (http tool inventory +
stdio spawn handshake), source descriptions, and the reachability item in
envcheck."""
import json
import subprocess
import sys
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
        assert any("description" in e for e in errs)

    def test_description_length_capped(self):
        errs = validate(_base_cfg([{"name": "time", "transport": "http",
                                    "url": "http://x/mcp",
                                    "description": "x" * 501, "enabled": True}]))
        assert any("too long" in e for e in errs)


class TestDescriptionFlowsToSources:
    def test_project_mcp_sources_carries_description(self):
        cfg = _base_cfg(
            [{"name": "time", "transport": "http", "url": "http://x/mcp",
              "description": "时间查询", "enabled": True}],
            project_refs=["time"])
        src = project_mcp_sources(cfg, cfg["projects"][0])[0]
        assert src["description"] == "时间查询"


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
