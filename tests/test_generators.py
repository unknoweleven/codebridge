import sys

from app import generators
from app.config_store import auto_ports, slugify


def make_cfg(projects=2, frp=None, enabled=True):
    frp_cfg = {"enabled": False, "server_addr": "", "server_port": 7000,
               "token": "", "proxy_protocol": True,
               "remote_base_mcp": 19201, "remote_base_rest": 18123}
    if frp:
        frp_cfg.update(frp)
    projs = []
    for i in range(projects):
        projs.append({
            "name": f"proj{i}",
            "path": f"/code/proj{i}",
            "enabled": enabled,
            "api_key": f"key{i}" if i == 0 else "",
            "ports": auto_ports(i),
        })
    return {"projects": projs, "ports": {"app": 8300}, "frp": frp_cfg,
            "security": {"ui_password": "", "blocked_ips": []}}


class TestFrpcToml:
    def test_two_projects_four_proxies(self):
        cfg = make_cfg(projects=2)
        cfg["frp"]["enabled"] = True
        cfg["frp"]["server_addr"] = "frps.example.com"
        toml = generators.render_frpc_toml(cfg)
        assert toml.count("[[proxies]]") == 4
        assert 'name = "cb-proj0-mcp"' in toml
        assert 'name = "cb-proj0-rest"' in toml
        assert 'name = "cb-proj1-mcp"' in toml
        assert 'name = "cb-proj1-rest"' in toml
        assert "localPort = 9201" in toml and "remotePort = 19201" in toml
        assert "localPort = 8123" in toml and "remotePort = 18123" in toml
        assert "localPort = 9202" in toml and "remotePort = 19202" in toml
        assert "localPort = 8124" in toml and "remotePort = 18124" in toml
        assert 'proxyProtocolVersion = "v2"' in toml

    def test_proxy_protocol_is_per_proxy_not_global(self):
        cfg = make_cfg(projects=1)
        cfg["frp"].update({"enabled": True, "server_addr": "x"})
        toml = generators.render_frpc_toml(cfg)
        global_part, proxy_part = toml.split("[[proxies]]", 1)
        assert "proxyProtocolVersion" not in global_part
        assert proxy_part.count('transport.proxyProtocolVersion = "v2"') == 2

    def test_disabled_project_excluded(self):
        cfg = make_cfg(projects=2)
        cfg["frp"]["enabled"] = True
        cfg["frp"]["server_addr"] = "frps.example.com"
        cfg["projects"][1]["enabled"] = False
        toml = generators.render_frpc_toml(cfg)
        assert toml.count("[[proxies]]") == 2
        assert "proj1" not in toml

    def test_no_token_no_auth_line(self):
        cfg = make_cfg(projects=1)
        cfg["frp"].update({"enabled": True, "server_addr": "x"})
        toml = generators.render_frpc_toml(cfg)
        assert "auth.token" not in toml
        cfg["frp"]["token"] = "abc"
        assert 'auth.token = "abc"' in generators.render_frpc_toml(cfg)


class TestCommands:
    def test_serena_command(self):
        project = make_cfg(projects=1)["projects"][0]
        cmd = generators.serena_command(project)
        assert "start-mcp-server" in cmd
        assert "--transport" in cmd and "streamable-http" in cmd
        assert "--agent-interface" in cmd and "tools" in cmd
        assert "--port" in cmd and "9121" in cmd
        assert "--project" in cmd and "/code/proj0" in cmd

    def test_mcpo_command_streamable_http(self):
        project = make_cfg(projects=1)["projects"][0]
        cmd = generators.mcpo_command(project)
        assert "--server-type" in cmd and "streamable_http" in cmd
        assert "--api-key" in cmd and "key0" in cmd
        assert cmd[-1] == "http://127.0.0.1:9121/mcp"

    def test_mcpo_no_key(self):
        project = make_cfg(projects=1)["projects"][0]
        project["api_key"] = ""
        assert "--api-key" not in generators.mcpo_command(project)

    def test_frpc_command_uses_bundled(self):
        cfg = make_cfg(projects=1)
        cmd = generators.frpc_command(cfg)
        if sys.platform == "win32":
            assert cmd[0].endswith("frpc.exe")
        assert cmd[-2:] == ["-c", str(generators.CONFIG_FILE.parent / "frpc.toml")]


class TestEndpoints:
    def test_local_when_tunnel_off(self):
        cfg = make_cfg(projects=1)
        ep = generators.project_endpoints(cfg, cfg["projects"][0])
        assert ep["mcp"] == "http://127.0.0.1:9201/mcp"
        assert ep["rest"] == "http://127.0.0.1:8123"
        assert ep["docs"] == "http://127.0.0.1:8123/docs"
        assert ep["via_tunnel"] is False

    def test_remote_when_tunnel_on(self):
        cfg = make_cfg(projects=2, frp={"enabled": True, "server_addr": "vps.example.com"})
        ep = generators.project_endpoints(cfg, cfg["projects"][1])
        assert ep["mcp"] == "http://vps.example.com:19202/mcp"
        assert ep["rest"] == "http://vps.example.com:18124"
        assert ep["via_tunnel"] is True
