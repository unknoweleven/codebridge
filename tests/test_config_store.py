import pytest

from app.config_store import (
    DEFAULTS,
    PROJECT_PORT_KEYS,
    ConfigStore,
    _migrate,
    auto_ports,
    slugify,
    validate,
)


def base_cfg(projects=None, frp=None, zrok=None):
    cfg = {
        "projects": projects or [],
        "ports": {"app": 8300},
        "frp": {"enabled": False, "server_addr": "", "server_port": 7000,
                "token": "", "proxy_protocol": True,
                "remote_base_mcp": 19201, "remote_base_rest": 18123},
        "zrok": {"enabled": False, "api_token": "", "api_endpoint": "",
                 "unique_names": False},
        "security": {"ui_password": "", "blocked_ips": []},
    }
    if frp:
        cfg["frp"].update(frp)
    if zrok:
        cfg["zrok"].update(zrok)
    return cfg


class TestAutoPorts:
    def test_index_zero(self):
        ports = auto_ports(0, None, {})
        assert ports["serena"] == 9121
        assert ports["mcpo_internal"] == 8200
        assert ports["gw_mcp"] == 9201
        assert ports["gw_rest"] == 8123
        assert ports["remote_mcp"] == 19201
        assert ports["remote_rest"] == 18123
        assert tuple(ports) == PROJECT_PORT_KEYS

    def test_index_offset(self):
        ports = auto_ports(2, None, {})
        assert ports["serena"] == 9123
        assert ports["gw_rest"] == 8125
        assert ports["remote_mcp"] == 19203

    def test_overrides_and_frp_bases(self):
        ports = auto_ports(0, {"serena": 9999}, {"remote_base_mcp": 20001})
        assert ports["serena"] == 9999
        assert ports["remote_mcp"] == 20001
        assert ports["gw_rest"] == 8123

    def test_empty_override_ignored(self):
        ports = auto_ports(0, {"serena": None}, {})
        assert ports["serena"] == 9121


class TestValidate:
    def test_ok(self):
        cfg = base_cfg([
            {"name": "a", "path": "/x", "ports": auto_ports(0)},
            {"name": "b", "path": "/y", "ports": auto_ports(1)},
        ])
        assert validate(cfg) == []

    def test_local_port_conflict(self):
        ports = auto_ports(1)
        ports["serena"] = 8300
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": ports}])
        errors = validate(cfg)
        assert any("conflicts with app" in e for e in errors)

    def test_cross_project_conflict(self):
        ports_a = auto_ports(0)
        ports_b = auto_ports(1)
        ports_b["gw_rest"] = ports_a["gw_rest"]
        cfg = base_cfg([
            {"name": "a", "path": "/x", "ports": ports_a},
            {"name": "b", "path": "/y", "ports": ports_b},
        ])
        errors = validate(cfg)
        assert any("a.gw_rest" in e and "b.gw_rest" in e or "conflicts" in e for e in errors)

    def test_duplicate_and_empty(self):
        cfg = base_cfg([
            {"name": "a", "path": "", "ports": auto_ports(0)},
            {"name": "a", "path": "/y", "ports": auto_ports(1)},
        ])
        errors = validate(cfg)
        assert any("duplicate" in e for e in errors)
        assert any("path is empty" in e for e in errors)

    def test_remote_conflict_checked_only_when_enabled(self):
        ports_a = auto_ports(0)
        ports_b = auto_ports(1)
        ports_b["remote_mcp"] = ports_a["remote_mcp"]
        cfg = base_cfg([
            {"name": "a", "path": "/x", "ports": ports_a},
            {"name": "b", "path": "/y", "ports": ports_b},
        ], frp={"enabled": False})
        assert validate(cfg) == []
        cfg["frp"]["enabled"] = True
        errors = validate(cfg)
        assert any("remote_mcp" in e and "conflicts" in e for e in errors)


class TestMigrate:
    def test_legacy_string_projects(self):
        data = {
            "projects": ["/old/repo", "/old/other"],
            "ports": {"app": 8300, "serena": 9200, "mcpo_internal": 8100, "mcpo": 8000},
            "api_key": "secret",
            "ui_password": "pw",
            "blocked_ips": ["1.2.3.4"],
        }
        out = _migrate(data)
        assert len(out["projects"]) == 2
        first = out["projects"][0]
        assert first["name"] == "repo"
        assert first["api_key"] == "secret"
        assert first["ports"]["serena"] == 9200
        assert first["ports"]["mcpo_internal"] == 8100
        assert first["ports"]["gw_rest"] == 8000
        assert out["projects"][1]["api_key"] == ""
        assert out["security"]["ui_password"] == "pw"
        assert out["security"]["blocked_ips"] == ["1.2.3.4"]
        for legacy in ("api_key", "ui_password", "blocked_ips"):
            assert legacy not in out

    def test_object_projects_defaults_filled(self):
        data = {"projects": [{"name": "a", "path": "/x"}]}
        out = _migrate(data)
        p = out["projects"][0]
        assert set(p["ports"]) == set(PROJECT_PORT_KEYS)
        assert p["enabled"] is True
        assert p["api_key"] == ""

    def test_empty(self):
        out = _migrate({})
        assert out["projects"] == []
        for key, value in DEFAULTS.items():
            assert key in out


class TestStore:
    def test_save_load_roundtrip(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        store = ConfigStore()
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": auto_ports(0)}])
        saved = store.save(cfg)
        loaded = store.load()
        assert loaded == saved
        assert loaded["projects"][0]["name"] == "a"

    def test_slugify(self):
        assert slugify("My Repo!") == "My_Repo"
        assert slugify("中文 工程名") == "project"
        assert slugify("///") == "project"


class TestZrok:
    def test_zrok_defaults(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        out = ConfigStore().load()
        assert out["zrok"] == {"enabled": False, "api_token": "",
                               "api_endpoint": "", "unique_names": False}

    def test_frp_and_zrok_both_enabled_rejected(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": auto_ports(0)}])
        cfg["frp"]["enabled"] = True
        cfg["zrok"] = {"enabled": True, "api_token": "", "api_endpoint": "",
                       "unique_names": False}
        errors = validate(cfg)
        assert any("both enabled" in e for e in errors)

    def test_zrok_only_enabled_ok(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": auto_ports(0)}])
        cfg["zrok"] = {"enabled": True, "api_token": "t", "api_endpoint": "",
                       "unique_names": False}
        assert validate(cfg) == []


class TestSerenaContext:
    def test_migrate_sets_default_context(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        store = ConfigStore()
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": auto_ports(0)}])
        store.save(cfg)
        loaded = store.load()
        assert loaded["projects"][0]["serena_context"] == "claude-code"

    def test_existing_context_preserved(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        store = ConfigStore()
        cfg = base_cfg([{"name": "a", "path": "/x", "serena_context": "agent",
                         "ports": auto_ports(0)}])
        store.save(cfg)
        assert store.load()["projects"][0]["serena_context"] == "agent"

    def test_legacy_string_projects_get_context(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        store = ConfigStore()
        store.save({"projects": ["/x/y"]})
        loaded = store.load()
        assert loaded["projects"][0]["serena_context"] == "claude-code"
