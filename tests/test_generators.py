import os
import sys

import pytest

from app import generators
from app.config_store import auto_ports, slugify


def make_cfg(projects=2, frp=None, enabled=True, zrok=None):
    frp_cfg = {"enabled": False, "server_addr": "", "server_port": 7000,
               "token": "", "proxy_protocol": True,
               "remote_base_mcp": 19201, "remote_base_rest": 18123}
    if frp:
        frp_cfg.update(frp)
    zrok_cfg = {"enabled": False, "api_token": "", "api_endpoint": "", "unique_names": False}
    if zrok:
        zrok_cfg.update(zrok)
    projs = []
    entries = []
    for i in range(projects):
        ports = auto_ports(i)
        projs.append({
            "name": f"proj{i}",
            "path": f"/code/proj{i}",
            "enabled": enabled,
            "api_key": f"key{i}" if i == 0 else "",
            "ports": ports,
        })
        # mirrors the v0.6.37 adoption migration: a same-named entry per
        # project, carrying the project's old gateway/remote ports
        entries.append({
            "name": f"proj{i}",
            "enabled": True,
            "api_key": "",
            "project": f"proj{i}",
            "ports": {"front_mcp": ports["gw_mcp"],
                      "front_rest": ports["gw_rest"],
                      "remote_mcp": ports["remote_mcp"],
                      "remote_rest": ports["remote_rest"]},
            "oauth": {"pairing_code": "", "clients": []},
        })
    return {"projects": projs, "entries": entries, "ports": {"app": 8300},
            "frp": frp_cfg, "zrok": zrok_cfg,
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
        cfg["entries"][1]["enabled"] = False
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


class TestTunnelProvider:
    def test_none_when_both_disabled(self):
        assert generators.tunnel_provider(make_cfg()) is None

    def test_frp_wins_when_enabled(self):
        cfg = make_cfg(frp={"enabled": True}, zrok={"enabled": True})
        assert generators.tunnel_provider(cfg) == "frp"

    def test_zrok_when_only_zrok(self):
        cfg = make_cfg(zrok={"enabled": True})
        assert generators.tunnel_provider(cfg) == "zrok"


class TestZrokShareCommand:
    def test_ephemeral_share_command(self):
        cfg = make_cfg(projects=1, zrok={"enabled": True})
        cmd = generators.zrok_share_command(cfg, cfg["entries"][0], "mcp")
        assert cmd[1:4] == ["share", "public", "--headless"]
        assert cmd[4] == "http://127.0.0.1:9201"
        assert "-n" not in cmd

    def test_named_share_command(self):
        cfg = make_cfg(projects=1, zrok={"enabled": True, "unique_names": True})
        cmd = generators.zrok_share_command(cfg, cfg["entries"][0], "rest")
        assert cmd[4] == "http://127.0.0.1:8123"
        assert cmd[-2:] == ["-n", "public:cb-proj0-rest"]

    def test_signature_changes_with_gw_port(self):
        cfg = make_cfg(projects=1, zrok={"enabled": True})
        before = generators.zrok_signature(cfg)
        cfg["entries"][0]["ports"]["front_mcp"] = 9301
        assert generators.zrok_signature(cfg) != before
        # per-entry diffing: touching one entry keeps the shared prefix stable
        sig0 = generators.zrok_signature(make_cfg(projects=1, zrok={"enabled": True}))
        two = make_cfg(projects=2, zrok={"enabled": True})
        sig1 = generators.zrok_signature(two)
        assert sig1.startswith(sig0 + "|")


class TestZrokEndpoints:
    def test_endpoints_from_share_urls(self):
        cfg = make_cfg(projects=1, zrok={"enabled": True})
        urls = {"proj0": {"mcp": "https://abc.share.zrok.io", "rest": "https://abc.share.zrok.io"}}
        ep = generators.project_endpoints(cfg, cfg["projects"][0], zrok_urls=urls)
        assert ep["mcp"] == "https://abc.share.zrok.io/mcp"
        assert ep["rest"] == "https://abc.share.zrok.io"
        assert ep["docs"] == "https://abc.share.zrok.io/docs"
        assert ep["via_tunnel"] is True

    def test_local_fallback_before_url_known(self):
        cfg = make_cfg(projects=1, zrok={"enabled": True})
        ep = generators.project_endpoints(cfg, cfg["projects"][0], zrok_urls={})
        # blank fields are useless: fall back to the local gateway entries
        assert ep["mcp"].startswith("http://127.0.0.1:")
        assert "/mcp" in ep["mcp"]
        assert ep["rest"].startswith("http://127.0.0.1:")
        assert ep["docs"].endswith("/docs")
        assert ep["via_tunnel"] is True
        assert ep["tunnel_pending"] is True

    def test_zrok_ready_has_no_pending_flag(self):
        cfg = make_cfg(projects=1, zrok={"enabled": True})
        urls = {"proj0": {"mcp": "https://abc.share.zrok.io",
                          "rest": "https://abc.share.zrok.io"}}
        ep = generators.project_endpoints(cfg, cfg["projects"][0], zrok_urls=urls)
        assert ep["tunnel_pending"] is False


class TestUvEnv:
    def test_mirror_configured(self):
        env = generators.uv_env({"pypi_mirror": "https://mirrors.aliyun.com/pypi/simple/"})
        assert env == {"UV_DEFAULT_INDEX": "https://mirrors.aliyun.com/pypi/simple/"}

    def test_mirror_default_present(self):
        from app.config_store import DEFAULTS
        assert DEFAULTS["pypi_mirror"]

    def test_mirror_empty_means_official(self):
        assert generators.uv_env({"pypi_mirror": ""}) == {}
        assert generators.uv_env({}) == {}


class TestPortableRuntime:
    """bundled/runtime + <tool>_pkg + entry_runner.py is the relocatable
    replacement for venvs (a venv's pyvenv.cfg embeds the build machine's
    absolute paths, so serena.exe died instantly on other machines)."""

    @pytest.fixture
    def bundled(self, monkeypatch, tmp_path):
        def fake_bundled(name: str) -> str:
            return str(tmp_path / "bundled" / name)

        monkeypatch.setattr(generators.paths, "bundled", fake_bundled)
        return tmp_path / "bundled"

    def make_layout(self, bundled, tools=("serena", "mcpo")):
        (bundled / "runtime").mkdir(parents=True, exist_ok=True)
        exe = "python.exe" if sys.platform == "win32" else "bin/python"
        py = bundled / "runtime" / exe
        py.parent.mkdir(exist_ok=True)
        py.write_text("", encoding="utf-8")
        (bundled / "entry_runner.py").write_text("# runner", encoding="utf-8")
        for t in tools:
            pkg = bundled / f"{t}_pkg"
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / t).mkdir()
        return py

    def test_serena_uses_portable_prefix(self, bundled):
        py = self.make_layout(bundled, tools=("serena",))
        project = make_cfg(projects=1)["projects"][0]
        cmd = generators.serena_command(project)
        assert cmd[:3] == [str(py), generators.paths.bundled("entry_runner.py"), "serena"]
        assert "start-mcp-server" in cmd and "--port" in cmd
        assert "tool" not in cmd and "git+https" not in cmd  # no uv involved

    def test_mcpo_uses_portable_prefix(self, bundled):
        py = self.make_layout(bundled, tools=("mcpo",))
        project = make_cfg(projects=1)["projects"][0]
        cmd = generators.mcpo_command(project)
        assert cmd[:3] == [str(py), generators.paths.bundled("entry_runner.py"), "mcpo"]
        assert "--server-type" in cmd and "streamable_http" in cmd

    def test_falls_back_to_uv_without_runtime(self):
        project = make_cfg(projects=1)["projects"][0]
        assert "tool" in generators.serena_command(project)
        assert "tool" in generators.mcpo_command(project)

    def test_partial_layout_falls_back(self, bundled):
        # runner present but the runtime python is missing -> must not use uv-less path
        (bundled / "entry_runner.py").parent.mkdir(parents=True, exist_ok=True)
        (bundled / "entry_runner.py").write_text("# runner", encoding="utf-8")
        (bundled / "serena_pkg").mkdir(parents=True)
        (bundled / "serena_pkg" / "serena").mkdir()
        project = make_cfg(projects=1)["projects"][0]
        assert "tool" in generators.serena_command(project)


class TestHubEnvPywin32:
    """Regression: hub_pkg is a pip --target tree where pywin32's .pth never
    runs; newer `mcp` imports pywintypes/win32api at import time on Windows,
    so the hub env PYTHONPATH must include hub_pkg/win32 and hub_pkg/win32/lib
    (the DLL is found via the pywin32_system32 namespace package)."""

    def test_hub_env_includes_pywin32_dirs_when_present(self, tmp_path, monkeypatch):
        (tmp_path / "bundled" / "hub_pkg" / "win32" / "lib").mkdir(parents=True)
        (tmp_path / "bundled" / "runtime").mkdir(parents=True)
        exe = "python.exe" if sys.platform == "win32" else "bin/python"
        (tmp_path / "bundled" / "runtime" / exe).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "bundled" / "runtime" / exe).write_text("", encoding="utf-8")
        monkeypatch.setattr(generators.paths, "bundled",
                            lambda name: str(tmp_path / "bundled" / name))
        cfg = make_cfg(projects=1)
        project = cfg["projects"][0]
        _, env = generators.hub_command(cfg, project)
        parts = env["PYTHONPATH"].split(os.pathsep)
        assert str(tmp_path / "bundled" / "hub_pkg") in parts
        assert str(tmp_path / "bundled" / "hub_pkg" / "win32") in parts
        assert str(tmp_path / "bundled" / "hub_pkg" / "win32" / "lib") in parts

    def test_hub_env_without_pywin32_dirs_still_works(self, tmp_path, monkeypatch):
        (tmp_path / "bundled" / "hub_pkg").mkdir(parents=True)
        exe = "python.exe" if sys.platform == "win32" else "bin/python"
        (tmp_path / "bundled" / "runtime" / exe).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "bundled" / "runtime" / exe).write_text("", encoding="utf-8")
        monkeypatch.setattr(generators.paths, "bundled",
                            lambda name: str(tmp_path / "bundled" / name))
        cfg = make_cfg(projects=1)
        _, env = generators.hub_command(cfg, cfg["projects"][0])
        assert env["PYTHONPATH"] == str(tmp_path / "bundled" / "hub_pkg")


class TestParseShareUrl:
    def test_frontend_endpoint_format(self):
        from app.tunnel import parse_share_url
        text = 'token:"zje5x8p0k9pi"\nfrontendEndpoints:"https://zje5x8p0k9pi.share.zrok.io"\n'
        assert parse_share_url(text) == "https://zje5x8p0k9pi.share.zrok.io"

    def test_fallback_generic_url(self):
        # 0.6.45 field report: generic https URLs on keyword lines must be
        # REJECTED - a ziti error line's controller URL (truncated at the
        # port colon into a pathless 'bare' URL) used to be adopted as the
        # share URL and overwrote the real one. Only *.zrok.io hosts or the
        # official announcement line are trusted now.
        from app.tunnel import parse_share_url
        assert parse_share_url("share url: https://myname.example.com ready") == ""
        # the announcement line still accepts custom domains (self-hosted)
        assert parse_share_url(
            "access your zrok share at the following endpoints:\n"
            " https://myname.example.com") == "https://myname.example.com"

    def test_v2_json_log_without_scheme(self):
        from app.tunnel import parse_share_url
        text = (
            '{"time":"2026-12-03T05:55:15.801067005Z","level":"INFO",'
            '"source":{"function":"main.(*sharePublicCommand).serveBackend",'
            '"file":"/__w/zrok/zrok/cmd/zrok2/sharePublic.go","line":365},'
            '"msg":"access your zrok share at the following endpoints:\\n '
            'gtt6614hlooz.shares.zrok.io"}'
        )
        assert parse_share_url(text) == "https://gtt6614hlooz.shares.zrok.io"

    def test_no_url(self):
        from app.tunnel import parse_share_url
        assert parse_share_url("[ERROR] environment not enabled") == ""

    def test_access_log_with_oauth_redirect_never_poisons_share_url(self):
        """Regression: the OAuth /authorize round-trip goes through the
        tunnel and zrok access logs carry the client's redirect_uri
        (googleusercontent) with decoded params -- that URL used to be
        picked as the share URL and leaked into the UI and the briefing."""
        from app.tunnel import parse_share_url
        text = (
            'frontendEndpoints:"https://ng8lbojwqhit.shares.zrok.io"\n'
            '{"level":"INFO","msg":"access","url":"/authorize?response_type=code'
            '&client_id=codebridge-default'
            '&redirect_uri=https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-67fa'
            '&scope=mcp&resource=https://ng8lbojwqhit.shares.zrok.io&code_challenge=abc"}\n'
        )
        assert parse_share_url(text) == "https://ng8lbojwqhit.shares.zrok.io"

    def test_access_log_with_query_url_yields_bare_host(self):
        from app.tunnel import parse_share_url
        text = 'share request url https://ng8lbojwqhit.shares.zrok.io/mcp?sessionid=xyz ok'
        assert parse_share_url(text) == "https://ng8lbojwqhit.shares.zrok.io"

    def test_request_path_url_rejected(self):
        from app.tunnel import parse_share_url
        text = 'share url https://myname.example.com/r/user_bound_custom ready'
        assert parse_share_url(text) == ""


class TestSerenaAdvanced:
    def test_defaults_add_no_extra_flags(self):
        project = make_cfg(projects=1)["projects"][0]
        cmd = generators.serena_command(project)
        assert "--mode" not in cmd
        assert "--tool-timeout" not in cmd
        assert "--log-level" not in cmd
        # headless service: dashboard off, browser never auto-opened
        assert cmd[cmd.index("--enable-web-dashboard") + 1] == "false"
        assert cmd[cmd.index("--open-web-dashboard") + 1] == "false"

    def test_mode_multiple(self):
        project = make_cfg(projects=1)["projects"][0]
        project["serena_mode"] = "one-shot, editing"
        cmd = generators.serena_command(project)
        assert cmd.count("--mode") == 2
        assert cmd[cmd.index("--mode") + 1] == "one-shot"
        assert cmd[cmd.index("--mode", cmd.index("--mode") + 1) + 1] == "editing"

    def test_tool_timeout_and_log_level(self):
        project = make_cfg(projects=1)["projects"][0]
        project["serena_tool_timeout"] = 300
        project["serena_log_level"] = "debug"
        cmd = generators.serena_command(project)
        assert cmd[cmd.index("--tool-timeout") + 1] == "300.0"
        assert cmd[cmd.index("--log-level") + 1] == "DEBUG"

    def test_dashboard_enabled(self):
        project = make_cfg(projects=1)["projects"][0]
        project["serena_dashboard"] = True
        cmd = generators.serena_command(project)
        assert cmd[cmd.index("--enable-web-dashboard") + 1] == "true"
        assert cmd[cmd.index("--open-web-dashboard") + 1] == "false"


class TestSerenaContext:
    def test_default_context_is_claude_code(self):
        cfg = make_cfg(projects=1)
        cmd = generators.serena_command(cfg["projects"][0])
        i = cmd.index("--context")
        assert cmd[i + 1] == "claude-code"

    def test_explicit_context_passthrough(self):
        cfg = make_cfg(projects=1)
        cfg["projects"][0]["serena_context"] = "agent"
        cmd = generators.serena_command(cfg["projects"][0])
        i = cmd.index("--context")
        assert cmd[i + 1] == "agent"
