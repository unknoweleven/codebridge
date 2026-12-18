"""External MCP aggregation hub: config validation, hub generation, mcpo
upstream switching, and lifecycle wiring."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import generators  # noqa: E402
from app.config_store import ConfigStore, validate  # noqa: E402


def make_project(name="demo"):
    return {
        "name": name, "path": f"/code/{name}", "api_key": "k", "enabled": True,
        "mcp_servers": [], "serena_context": "claude-code",
        "ports": {"serena": 9121, "mcpo_internal": 8200, "gw_mcp": 9201,
                  "gw_rest": 8123, "remote_mcp": 19201, "remote_rest": 18123},
    }


def make_cfg(mcp_servers=None, project_mcp=None):
    import app.config_store as cs

    cfg = cs._merge(cs.DEFAULTS, {})
    if mcp_servers is not None:
        cfg["mcp_servers"] = mcp_servers
    cfg["projects"] = [make_project()]
    cfg["projects"][0]["mcp_servers"] = project_mcp or []
    return cfg


def ext_http(name="fetch", url="http://127.0.0.1:9000/mcp", enabled=True):
    return {"name": name, "transport": "http", "url": url, "enabled": enabled}


def ext_stdio(name="time", command="uvx mcp-server-time --local-timezone Asia/Shanghai"):
    return {"name": name, "transport": "stdio", "command": command, "enabled": True}


class TestMcpServerValidation:
    def test_defaults_present(self):
        cfg = make_cfg()
        assert cfg["mcp_servers"] == []
        assert cfg["projects"][0]["mcp_servers"] == []

    def test_valid_http_and_stdio_pass(self):
        cfg = make_cfg([ext_http(), ext_stdio()])
        assert validate(cfg) == []

    def test_duplicate_names_rejected(self):
        cfg = make_cfg([ext_http("dup"), ext_stdio("dup")])
        assert any("名称重复: dup" in e for e in validate(cfg))

    def test_bad_name_rejected(self):
        cfg = make_cfg([ext_http("Bad-Name")])
        assert any("不合法" in e for e in validate(cfg))

    def test_chinese_name_rejected_with_hint(self):
        cfg = make_cfg([ext_http("时间工具")])
        errs = validate(cfg)
        assert any("不合法" in e and "工具前缀" in e for e in errs)
        assert any("用途描述" in e for e in errs)  # tells users where Chinese goes

    def test_http_requires_url(self):
        cfg = make_cfg([{"name": "x", "transport": "http", "url": "", "enabled": True}])
        assert any("需要填 URL" in e for e in validate(cfg))

    def test_stdio_requires_command(self):
        cfg = make_cfg([{"name": "x", "transport": "stdio", "command": "", "enabled": True}])
        assert any("需要填启动命令" in e for e in validate(cfg))

    def test_project_reference_unknown_rejected(self):
        cfg = make_cfg([ext_http()], project_mcp=["ghost"])
        assert any("不存在的外部 MCP 'ghost'" in e for e in validate(cfg))

    def test_project_reference_disabled_rejected(self):
        cfg = make_cfg([ext_http(enabled=False)], project_mcp=["fetch"])
        assert any("已停用" in e and "fetch" in e for e in validate(cfg))


class TestHubGeneration:
    def test_hub_disabled_without_selection(self):
        cfg = make_cfg([ext_http()], project_mcp=[])
        assert generators.hub_enabled(cfg, cfg["projects"][0]) is False

    def test_disabled_registry_entry_is_not_a_source(self):
        cfg = make_cfg([ext_http(enabled=False)], project_mcp=["fetch"])
        assert generators.hub_enabled(cfg, cfg["projects"][0]) is False

    def test_serena_first_unprefixed_then_externals_namespaced(self):
        cfg = make_cfg([ext_http(), ext_stdio()], project_mcp=["fetch", "time"])
        spec = generators.hub_spec(cfg, cfg["projects"][0])
        assert spec["sources"][0]["namespace"] == ""  # serena: original names
        assert spec["sources"][0]["url"].endswith("/mcp")
        assert spec["sources"][1]["namespace"] == "fetch"
        assert spec["sources"][1]["url"] == "http://127.0.0.1:9000/mcp"
        assert spec["sources"][2]["namespace"] == "time"
        # shell-style split keeps flags intact; quotes stripped
        assert spec["sources"][2]["stdio"]["command"] == "uvx"
        assert "mcp-server-time" in spec["sources"][2]["stdio"]["args"]

    def test_hub_port_derives_from_mcpo(self):
        cfg = make_cfg([ext_http()], project_mcp=["fetch"])
        p = cfg["projects"][0]
        assert generators.hub_port(p) == p["ports"]["mcpo_internal"] + 200

    def test_script_embeds_spec_and_runs_http(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(generators, "CONFIG_FILE", tmp_path / "config.yaml")
        cfg = make_cfg([ext_http()], project_mcp=["fetch"])
        project = cfg["projects"][0]
        script = generators.render_hub_script(cfg, project)
        assert "codebridge-hub" in script
        assert 'transport="http"' in script
        assert 'namespace=src["namespace"] or None' in script
        # written file matches render (sig-diff basis)
        content = generators.write_hub_files(cfg, project)
        assert (tmp_path / f"mcp_hub--{project['name']}.py").read_text() == content

    def test_hub_command_portable_uses_pythonpath(self, tmp_path, monkeypatch):
        import app.config_store as cs
        import app.paths as paths
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(generators, "CONFIG_FILE", tmp_path / "config.yaml")
        fake_py = tmp_path / "python"
        fake_py.write_text("")
        monkeypatch.setattr(generators, "runtime_python", lambda: str(fake_py))
        monkeypatch.setattr(paths, "bundled", lambda *p: tmp_path / Path(*p))
        (tmp_path / "hub_pkg").mkdir()
        cfg = make_cfg([ext_http()], project_mcp=["fetch"])
        cmd, env = generators.hub_command(cfg, cfg["projects"][0])
        assert cmd[0] == str(fake_py)
        assert cmd[-1].endswith(".py")
        assert env["PYTHONPATH"].endswith("hub_pkg")

    def test_hub_command_fallback_uses_uv_with_fastmcp(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(generators, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(generators, "runtime_python", lambda: None)
        cfg = make_cfg([ext_http()], project_mcp=["fetch"])
        cmd, env = generators.hub_command(cfg, cfg["projects"][0])
        assert "--with" in cmd and "fastmcp" in cmd
        assert cmd[-1].endswith(".py")


class TestMcpoUpstream:
    def test_default_upstream_is_serena(self):
        project = make_cfg()["projects"][0]
        cmd = generators.mcpo_command(project)
        assert cmd[-1] == f"http://127.0.0.1:{project['ports']['serena']}/mcp"

    def test_upstream_switches_to_hub(self):
        project = make_cfg()["projects"][0]
        hub = generators.hub_port(project)
        cmd = generators.mcpo_command(project, upstream_port=hub)
        assert cmd[-1] == f"http://127.0.0.1:{hub}/mcp"


class TestGatewayTarget:
    """Gateway targets are resolved per REQUEST by _backend_state now (the
    hot-pairing resolver), not frozen at gateway start."""

    def _mgr_with_view(self, project, hub):
        from app import process_manager as pm

        mgr = pm.ProcessManager.__new__(pm.ProcessManager)
        mgr._entry_view = {"e1": {
            "project": project["name"], "ports": project["ports"],
            "hub": hub, "api_key": project.get("api_key", "")}}
        mgr._procs = {}
        mgr._ready = {}
        return mgr

    def test_mcp_resolves_to_hub_when_enabled(self):
        project = make_cfg(ext_http(), project_mcp=["fetch"])["projects"][0]
        mgr = self._mgr_with_view(project, hub=True)
        st = mgr._backend_state("e1", "mcp")
        assert st["state"] == "stopped"  # nothing running yet, but the port is decided
        assert st["port"] == 0 or st["port"] == generators.hub_port(project)
        # bring the hub up virtually and the resolved port is the hub
        class P:
            def is_running(self): return True
        mgr._procs = {f"{project['name']}:serena": P(),
                      f"{project['name']}:mcpo": P(),
                      f"{project['name']}:hub": P()}
        mgr._ready = {project["name"]: {"serena": True, "mcpo": True, "hub": True}}
        st = mgr._backend_state("e1", "mcp")
        assert st["state"] == "ok"
        assert st["port"] == generators.hub_port(project)
        # REST always resolves to mcpo
        st = mgr._backend_state("e1", "rest")
        assert st["state"] == "ok"
        assert st["port"] == project["ports"]["mcpo_internal"]

    def test_mcp_resolves_to_serena_without_hub(self):
        project = make_cfg()["projects"][0]
        mgr = self._mgr_with_view(project, hub=False)

        class P:
            def is_running(self): return True
        mgr._procs = {f"{project['name']}:serena": P()}
        mgr._ready = {project["name"]: {"serena": True}}
        st = mgr._backend_state("e1", "mcp")
        assert st["state"] == "ok"
        assert st["port"] == project["ports"]["serena"]

    def test_unpaired_and_missing_states(self):
        from app import process_manager as pm
        mgr = pm.ProcessManager.__new__(pm.ProcessManager)
        mgr._entry_view = {"e1": {"project": "", "ports": {}, "hub": False,
                                  "api_key": ""}}
        st = mgr._backend_state("e1", "mcp")
        assert st["state"] == "unpaired" and st["http_status"] == 503
        mgr._entry_view = {}
        st = mgr._backend_state("e1", "rest")
        assert st["state"] == "missing" and st["http_status"] == 503


class TestHubLifecycle:
    def test_stop_project_stops_hub(self):
        from app.process_manager import ProcessManager

        class FakeProc:
            def __init__(self): self.stopped = False
            def is_running(self): return not self.stopped
            def stop(self): self.stopped = True

        manager = ProcessManager()
        hub = FakeProc()
        manager._procs["p1:hub"] = hub
        manager._hub_sig["p1"] = "script"
        manager.stop_project("p1")
        assert hub.stopped
        assert "p1:hub" not in manager._procs
        assert "p1" not in manager._hub_sig

    def test_registry_change_restarts_running_project(self):
        """Editing the GLOBAL mcp_servers registry must restart a running
        project even when the project dict itself is unchanged (the hub spec
        embeds the registry)."""
        from app.process_manager import ProcessManager

        cfg1 = make_cfg([ext_http(url="http://127.0.0.1:9000/mcp")], project_mcp=["fetch"])
        cfg2 = make_cfg([ext_http(url="http://127.0.0.1:9999/mcp")], project_mcp=["fetch"])

        class FakeProc:
            def __init__(self): self.stopped = False
            def is_running(self): return not self.stopped
            def stop(self): self.stopped = True

        manager = ProcessManager()
        manager._procs["demo:serena"] = FakeProc()
        started = []
        manager.start_project_async = lambda cfg, p: started.append(p["name"])

        manager.reconcile(cfg1, cfg2)
        assert started == ["demo"], "registry change must restart the running hub"
