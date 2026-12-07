"""Tests for the per-project agent onboarding briefing generator."""
from app.briefing import build_briefing


def _project(**over):
    p = {
        "name": "demo",
        "path": "/tmp/demo",
        "api_key": "secret-key-123456",
        "serena_context": "claude-code",
        "serena_read_only": False,
        "serena_excluded_tools": [],
        "serena_ignored_paths": [],
        "serena_mode": "",
        "serena_tool_timeout": None,
        "ports": {"serena": 9121, "mcpo_internal": 8200, "gw_mcp": 9201,
                  "gw_rest": 8123, "remote_mcp": 19201, "remote_rest": 18123},
        "status": {"serena": True},
    }
    p.update(over)
    return p


def _cfg():
    return {"frp": {"enabled": False, "server_addr": ""},
            "zrok": {"enabled": False}}


ENDPOINTS = {"mcp": "http://127.0.0.1:9201/mcp",
             "rest": "http://127.0.0.1:8123",
             "docs": "http://127.0.0.1:8123/docs",
             "via_tunnel": False}


class TestBriefing:
    def test_contains_entries_and_auth(self):
        md = build_briefing(_cfg(), _project(), ENDPOINTS)
        assert "http://127.0.0.1:9121/mcp" in md      # direct MCP
        assert "http://127.0.0.1:9201/mcp" in md      # gateway MCP
        assert "http://127.0.0.1:8123/docs" in md     # REST docs
        assert "Authorization: Bearer" in md
        assert "X-API-Key" in md

    def test_full_api_key_and_probe_exposed(self):
        md = build_briefing(_cfg(), _project(), ENDPOINTS)
        # the complete key must appear (a masked key is useless to an agent)
        assert "secret-key-123456" in md
        assert "Authorization: Bearer secret-key-123456" in md
        assert "X-API-Key: secret-key-123456" in md
        # ready-to-run MCP handshake probe containing the key
        assert "curl -X POST http://127.0.0.1:9201/mcp" in md
        assert "-H 'Authorization: Bearer secret-key-123456'" in md
        assert '"method":"initialize"' in md
        # plaintext-secret warning
        assert "明文密钥" in md
        # self-test section: expected outcomes + REST probe + UI buttons hint
        assert '含 `"result"`' in md
        assert "mcp-session-id" in md
        assert "openapi.json" in md
        assert '含 `"paths"`' in md
        assert "测 MCP / 测 REST" in md

    def test_no_tunnel_tells_how_to_get_public_url(self):
        md = build_briefing(_cfg(), _project(), ENDPOINTS)
        assert "目前没有公网入口" in md
        assert "zrok" in md and "account token" in md
        assert "重新获取本须知" in md

    def test_no_api_key_warns_unauthenticated(self):
        md = build_briefing(_cfg(), _project(api_key=""), ENDPOINTS)
        assert "未设置 api_key" in md
        assert "设置 api_key" in md
        assert "secret-key-123456" not in md

    def test_tunnel_entries_added(self):
        cfg = _cfg()
        cfg["zrok"] = {"enabled": True}
        ep = {"mcp": "https://abc.shares.zrok.io/mcp",
              "rest": "https://abc.shares.zrok.io",
              "docs": "https://abc.shares.zrok.io/docs",
              "via_tunnel": True}
        md = build_briefing(cfg, _project(), ep)
        assert "https://abc.shares.zrok.io/mcp" in md
        assert "公网" in md
        # public entries come first, local entries still present
        assert md.index("zrok 隧道") < md.index("MCP 直连")
        assert "127.0.0.1:9201/mcp" in md

    def test_zrok_public_entries_document_interstitial_header(self):
        # zrok's free-account anti-phishing page must be documented AND the
        # self-test curls must carry the bypass header, or an agent's first
        # programmatic request hits a confirmation page instead of the API
        cfg = _cfg()
        cfg["zrok"] = {"enabled": True}
        ep = {"mcp": "https://abc.shares.zrok.io/mcp",
              "rest": "https://abc.shares.zrok.io",
              "docs": "https://abc.shares.zrok.io/docs",
              "via_tunnel": True}
        md = build_briefing(cfg, _project(), ep)
        assert "skip_zrok_interstitial" in md
        assert md.count("-H 'skip_zrok_interstitial: 1'") == 2  # MCP + REST self-test
        # local-only briefing must NOT advertise the header
        assert "skip_zrok_interstitial" not in build_briefing(_cfg(), _project(), ENDPOINTS)

    def test_zrok_enabled_but_url_not_ready_is_explicit(self):
        cfg = _cfg()
        cfg["zrok"] = {"enabled": True}
        ep = {"mcp": "", "rest": "", "docs": "", "via_tunnel": False}
        md = build_briefing(cfg, _project(), ep)
        assert "地址未就绪" in md
        assert "重新获取本须知" in md
        # local entries must still be listed as fallback
        assert "http://127.0.0.1:9121/mcp" in md

    def test_context_expectations(self):
        md = build_briefing(_cfg(), _project(), ENDPOINTS)
        assert "claude-code" in md and "21" in md
        md2 = build_briefing(_cfg(), _project(serena_context="agent"), ENDPOINTS)
        assert "28" in md2

    def test_limitations_listed(self):
        p = _project(serena_read_only=True,
                     serena_excluded_tools=["find_symbol"],
                     serena_ignored_paths=["dist", "node_modules"],
                     serena_mode="one-shot", serena_tool_timeout=600)
        md = build_briefing(_cfg(), p, ENDPOINTS)
        assert "只读" in md and "find_symbol" in md
        assert "dist" in md and "one-shot" in md and "600" in md

    def test_sandbox_facts_and_workflow(self):
        md = build_briefing(_cfg(), _project(), ENDPOINTS)
        assert "uv run --with" in md
        assert "长驻进程" in md
        assert "replace_symbol_body" in md
        assert "get_diagnostics_for_file" in md
        assert "运行中" in md

    def test_agent_context_readonly_warns(self):
        p = _project(serena_context="agent", serena_read_only=True)
        md = build_briefing(_cfg(), p, ENDPOINTS)
        assert "设计上不应用" in md

    def test_api_endpoint(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient

        from tests.test_api import FakeManager
        import app.config_store as cs
        from app.config_store import ConfigStore, auto_ports
        from app.main import create_app

        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        store = ConfigStore()
        store.save({"security": {"ui_username": "", "ui_password": ""},
                    "projects": [{"name": "demo", "path": "/tmp/demo",
                                  "api_key": "k", "enabled": True,
                                  "ports": auto_ports(0)}]})
        client = TestClient(create_app(store, FakeManager()))
        r = client.get("/api/projects/demo/briefing")
        assert r.status_code == 200
        body = r.json()
        assert body["project"] == "demo"
        assert "# CodeBridge Agent 接入须知" in body["briefing"]
        assert client.get("/api/projects/nope/briefing").status_code == 404
