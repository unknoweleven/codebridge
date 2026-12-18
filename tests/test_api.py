import pytest
from fastapi.testclient import TestClient

from app.api import build_router
from app.config_store import ConfigStore, auto_ports
from app.main import create_app
from app.process_manager import ProcessManager


class FakeManager:
    def __init__(self):
        self.calls = []
        self.blocked_ips = set()
        self.running = set()

    def _log(self, event, **kw):
        self.calls.append((event, kw))

    def status(self):
        projects = {
            name: {"serena": True, "mcpo": True, "gateway": True,
                   "ready": {"serena": True, "mcpo": True}}
            for name in self.running
        }
        return {"projects": projects, "frpc": False, "entries": {}}

    def set_blocked(self, ips):
        self._log("set_blocked", ips=list(ips))
        self.blocked_ips = set(ips)

    def reconcile(self, old, new):
        self._log("reconcile", old=[p["name"] for p in old["projects"]],
                  new=[p["name"] for p in new["projects"]])
        self.running = {p["name"] for p in new["projects"]
                        if p.get("enabled", True)} & self.running

    def start_project(self, cfg, project):
        self._log("start_project", name=project["name"])
        # mirror the real manager: starting a project must bring the tunnel up
        self._sync_tunnel(cfg)
        self.running.add(project["name"])

    def stop_project(self, name):
        self._log("stop_project", name=name)
        self.running.discard(name)

    def _sync_frpc(self, cfg):
        self._log("sync_frpc", n=len(cfg["projects"]))

    def _sync_tunnel(self, cfg):
        self._log("sync_tunnel", n=len(cfg["projects"]))

    def zrok_public_urls(self):
        return {"projA": {"mcp": "https://abc.share.zrok.io", "rest": "https://abc.share.zrok.io"}}

    def tunnel_running(self):
        return False

    def start_project_async(self, cfg, project):
        self.start_project(cfg, project)

    def start_all_async(self, cfg):
        self.start_all(cfg)

    def start_all(self, cfg):
        self._log("start_all")
        for p in cfg["projects"]:
            self.running.add(p["name"])

    def stop_all(self):
        self._log("stop_all")
        self.running.clear()

    def shutdown(self):
        self.stop_all()

    def logs(self, name, comp):
        return [f"log {name} {comp}"]

    def sync_entries(self, cfg):
        self._log("sync_entries", n=len(cfg.get("entries") or []))

    def apply_entry_pairing(self, cfg, entry_name):
        self._log("apply_entry_pairing", name=entry_name)

    def sync_entry_oauth(self, entry_name):
        self._log("sync_entry_oauth", name=entry_name)

    def entry_names(self):
        return []


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.config_store as cs
    import app.gateway as gw
    monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
    monkeypatch.setattr(gw, "DB_PATH", tmp_path / "access.db")
    store = ConfigStore()
    manager = FakeManager()
    app = create_app(store, manager)
    client = TestClient(app)
    client.manager = manager
    yield client


def sample_body(name="projA", start=False, ports=None):
    return {
        "name": name,
        "path": f"/code/{name}",
        "api_key": "k1",
        "start": start,
        "ports": ports,
    }


class TestProjectCrud:
    def test_add_assigns_ports_and_starts(self, client):
        r = client.post("/api/projects", json=sample_body(start=True))
        assert r.status_code == 200
        p = r.json()["projects"][0]
        assert p["ports"] == auto_ports(0)
        assert p["endpoints"]["mcp"] == "http://127.0.0.1:9201/mcp"
        assert p["status"]["serena"] is True
        assert ("start_project", {"name": "projA"}) in client.manager.calls
        assert ("sync_tunnel", {"n": 1}) in client.manager.calls

    def test_add_project_with_chinese_name_creates_legal_entry(self, client):
        # regression (v0.6.37 self-audit): the auto-created entry used to
        # inherit the raw project name, so a non-ASCII name failed entry
        # validation and the WHOLE project creation returned 400
        r = client.post("/api/projects", json=sample_body("中文工程"))
        assert r.status_code == 200, r.text
        entries = r.json()["entries"]
        assert len(entries) == 1
        from app.config_store import ENTRY_NAME_RE
        assert ENTRY_NAME_RE.match(entries[0]["name"])
        assert entries[0]["project"] == "中文工程"

    def test_add_duplicate_name_409(self, client):
        client.post("/api/projects", json=sample_body())
        assert client.post("/api/projects", json=sample_body()).status_code == 409

    def test_add_second_project_ports_offset(self, client):
        client.post("/api/projects", json=sample_body("a"))
        r = client.post("/api/projects", json=sample_body("b"))
        ports = r.json()["projects"][1]["ports"]
        assert ports["serena"] == 9122
        assert ports["gw_rest"] == 8124

    def test_update_ports_reconcile_only(self, client):
        client.post("/api/projects", json=sample_body("a", start=True))
        client.post("/api/projects", json=sample_body("b", start=True))
        client.manager.calls.clear()
        r = client.put("/api/projects", json={"name": "a", "ports": {"serena": 9500}})
        assert r.status_code == 200
        assert ("reconcile",) in [ (c[0],) for c in client.manager.calls ]
        assert ("start_project", {"name": "b"}) not in client.manager.calls

    def test_update_ports_persisted(self, client):
        client.post("/api/projects", json=sample_body("a"))
        client.put("/api/projects", json={"name": "a", "ports": {"gw_rest": 8999}})
        cfg = client.get("/api/config").json()["config"]
        proj = next(p for p in cfg["projects"] if p["name"] == "a")
        assert proj["ports"]["gw_rest"] == 8999

    def test_update_missing_404(self, client):
        assert client.put("/api/projects", json={"name": "nope"}).status_code == 404

    def test_delete_stops_and_syncs(self, client):
        client.post("/api/projects", json=sample_body("a", start=True))
        client.manager.calls.clear()
        # hard protection: the auto-created entry still binds this project
        r = client.request("DELETE", "/api/projects", json={"name": "a"})
        assert r.status_code == 409
        assert "入口" in r.json()["detail"]
        # unbind (delete the entry), then the project deletes cleanly
        assert client.request("DELETE", "/api/entries/a").status_code == 200
        r = client.request("DELETE", "/api/projects", json={"name": "a"})
        assert r.status_code == 200
        assert r.json()["projects"] == []
        assert ("stop_project", {"name": "a"}) in client.manager.calls
        assert ("sync_tunnel", {"n": 0}) in client.manager.calls

    def test_delete_missing_404(self, client):
        assert client.request("DELETE", "/api/projects",
                              json={"name": "nope"}).status_code == 404

    def test_start_stop_endpoints(self, client):
        client.post("/api/projects", json=sample_body("a", start=False))
        assert client.post("/api/projects/start", json={"name": "a"}).status_code == 200
        assert client.manager.running == {"a"}
        client.post("/api/projects/stop", json={"name": "a"})
        assert client.manager.running == set()

    def test_stop_missing_404(self, client):
        assert client.post("/api/projects/stop",
                           json={"name": "nope"}).status_code == 404

    def test_project_probe_endpoints(self, client, monkeypatch):
        client.post("/api/projects", json=sample_body("a"))
        seen = {}

        def fake_mcp(url, key, timeout=10.0):
            seen["mcp"] = (url, key)
            return {"ok": True, "kind": "mcp", "summary": "握手 OK",
                    "latency_ms": 5, "tools": 21}

        def fake_rest(url, key, timeout=10.0):
            seen["rest"] = (url, key)
            return {"ok": False, "kind": "rest", "error": "HTTP 401"}

        import app.probe as probe_mod
        monkeypatch.setattr(probe_mod, "probe_mcp_url", fake_mcp)
        monkeypatch.setattr(probe_mod, "probe_rest_url", fake_rest)
        ports = client.get("/api/config").json()["config"]["projects"][0]["ports"]

        r = client.post("/api/projects/test", json={"name": "a", "kind": "mcp"})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert seen["mcp"] == (f"http://127.0.0.1:{ports['gw_mcp']}/mcp", "k1")
        assert "本地:" in r.json()["summary"]

        r = client.post("/api/projects/test", json={"name": "a", "kind": "rest"})
        assert r.status_code == 200 and r.json()["ok"] is False
        assert seen["rest"] == (f"http://127.0.0.1:{ports['gw_rest']}", "k1")

        assert client.post("/api/projects/test",
                           json={"name": "nope", "kind": "mcp"}).status_code == 404
        assert client.post("/api/projects/test",
                           json={"name": "a", "kind": "bogus"}).status_code == 400

        assert client.post("/api/projects/test",
                           json={"name": "nope", "kind": "mcp"}).status_code == 404
        assert client.post("/api/projects/test",
                           json={"name": "a", "kind": "bogus"}).status_code == 400

    def test_stop_one_project_other_survives(self, client):
        client.post("/api/projects", json=sample_body("a", start=True))
        client.post("/api/projects", json=sample_body("b", start=True))
        client.post("/api/projects/stop", json={"name": "a"})
        assert "a" not in client.manager.running
        assert "b" in client.manager.running


class TestConfigEndpoint:
    def test_put_config_partial_preserves_projects(self, client):
        # regression: partial saves (tunnel/password forms) used to merge
        # into DEFAULTS, wiping projects and everything else not in the form
        client.post("/api/projects", json=sample_body("keepme"))
        r = client.put("/api/config", json={"pypi_mirror": "https://m.example/simple"})
        assert r.status_code == 200
        names = [p["name"] for p in r.json()["projects"]]
        assert "keepme" in names
        cfg = client.get("/api/config").json()["config"]
        assert cfg["pypi_mirror"] == "https://m.example/simple"

    def test_put_config_invalid_port_rolls_back(self, client):
        client.post("/api/projects", json=sample_body("a", ports={"serena": 8300}))
        before = client.get("/api/config").json()["config"]
        r = client.put("/api/config", json={
            "projects": [
                {"name": "a", "path": "/code/projA", "enabled": True, "api_key": "k1",
                 "ports": {**auto_ports(0), "serena": 8300}},
                {"name": "b", "path": "/code/b", "enabled": True, "api_key": "",
                 "ports": {**auto_ports(1), "serena": 8300}},
            ]
        })
        assert r.status_code == 400
        assert client.get("/api/config").json()["config"] == before

    def test_put_config_reconciles(self, client):
        client.post("/api/projects", json=sample_body("a", start=True))
        client.manager.calls.clear()
        cfg = client.get("/api/config").json()["config"]
        r = client.put("/api/config", json=cfg)
        assert r.status_code == 200
        assert any(c[0] == "reconcile" for c in client.manager.calls)

    def test_blocked_ips_flow_to_manager(self, client):
        client.post("/api/access/block", json={"name": "6.6.6.6"})
        assert "6.6.6.6" in client.manager.blocked_ips
        client.post("/api/access/unblock", json={"name": "6.6.6.6"})
        assert "6.6.6.6" not in client.manager.blocked_ips

    def test_security_password_saved(self, client):
        r = client.put("/api/config", json={"security": {"ui_password": "pw", "blocked_ips": []}})
        assert r.status_code == 200
        # write-only secret: responses must NEVER carry the password back
        # (the UI input starts empty; saving empty = clear, so the UI only
        # ever needs to WRITE this field)
        assert r.json()["config"]["security"]["ui_password"] == ""
        assert client.get("/api/config").status_code == 401
        import base64
        header = {"Authorization": "Basic " + base64.b64encode(b"user:pw").decode()}
        cfg = client.get("/api/config", headers=header).json()["config"]
        assert cfg["security"]["ui_password"] == ""
        # auth itself still reads the store: the real password gates the UI
        assert client.get("/api/config", headers=header).status_code == 200
        assert client.get("/api/config").status_code == 401
        # unrelated partial saves must not resurrect or clear the password
        client.put("/api/config", json={"pypi_mirror": "https://mirror.example"})
        assert client.get("/api/config", headers=header).status_code == 200


class TestAuth:
    def test_password_protects_ui_and_api(self, tmp_path, monkeypatch):
        import app.config_store as cs
        import app.gateway as gw
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        monkeypatch.setattr(gw, "DB_PATH", tmp_path / "access.db")
        store = ConfigStore()
        store.save({"security": {"ui_password": "secret", "blocked_ips": []}})
        app = create_app(store, FakeManager())
        client = TestClient(app)
        assert client.get("/api/status").status_code == 401
        assert client.get("/").status_code == 401
        import base64
        header = {"Authorization": "Basic " + base64.b64encode(b"user:secret").decode()}
        assert client.get("/api/status", headers=header).status_code == 200


class TestStartTriggersTunnelSync:
    def test_start_project_syncs_tunnel(self, client):
        # regression: the user's zrok shares never started after an app
        # restart because only config saves triggered the tunnel sync
        client.post("/api/projects", json=sample_body("a"))
        client.manager.calls.clear()
        r = client.post("/api/projects/start", json={"name": "a"})
        assert r.status_code == 200
        events = [e for e, _ in client.manager.calls]
        assert "sync_tunnel" in events


class TestEnvCheck:
    def test_envcheck_lists_whole_chain(self, client):
        client.post("/api/projects", json=sample_body("a"))
        r = client.get("/api/envcheck")
        assert r.status_code == 200
        body = r.json()
        names = [i["name"] for i in body["items"]]
        # every link of the chain must be present and explain itself
        assert any("便携运行时" in n for n in names)
        assert any("启动器" in n for n in names)
        assert any("Serena 预装包" in n for n in names)
        assert any("隧道" in n for n in names)
        assert any(n.startswith("工程 ") for n in names)
        for i in body["items"]:
            assert isinstance(i["ok"], bool) and i["detail"]
        # no tunnel configured -> the strip must say so, not stay silent
        assert body["all_ok"] is False
        tunnel = next(i for i in body["items"] if i["name"] == "隧道")
        assert "未启用" in tunnel["detail"]


class TestMisc:
    def test_envcheck_share_count_reads_shares_not_running(self, client):
        # regression: status()['zrok']['running'] is a BOOLEAN (True/2 was printed
        # in the health strip and the check always failed even with 2/2 alive);
        # the live count lives in 'shares'.
        real_status = client.manager.status

        def zrok_status():
            st = real_status()
            st["zrok"] = {"running": True, "shares": 2, "total": 2,
                          "error": "", "urls": {"projA": {"mcp": "https://x/mcp", "rest": "https://x"}}}
            return st

        client.manager.status = zrok_status
        cfg = client.get("/api/config").json()["config"]
        cfg["zrok"]["enabled"] = True
        cfg["zrok"]["api_token"] = "t"
        client.put("/api/config", json=cfg)
        client.post("/api/projects", json=sample_body())
        body = client.get("/api/envcheck").json()
        share = next(i for i in body["items"] if "share" in i["name"])
        assert share["ok"] is True
        assert share["detail"].startswith("2/2")

    def test_version(self, client):
        assert client.get("/api/version").json()["version"] == __import__("app").version.__version__

    def test_status_carries_endpoints(self, client):
        # cards refresh from the status poll; endpoints must ride along or a
        # zrok URL resolving after boot never reaches them
        client.post("/api/projects", json=sample_body("a"))
        st = client.get("/api/status").json()
        assert st["endpoints"]["a"]["mcp"].startswith("http://127.0.0.1:")
        assert st["endpoints"]["a"]["docs"].endswith("/docs")

    def test_preview_frpc(self, client):
        client.post("/api/projects", json=sample_body("a"))
        toml = client.get("/api/preview/frpc").json()["toml"]
        assert "cb-a-mcp" in toml

    def test_logs_endpoint(self, client):
        client.post("/api/projects", json=sample_body("a"))
        r = client.get("/api/logs", params={"project": "a", "comp": "serena"})
        assert r.status_code == 200

    def test_logs_gateway_tab(self, client):
        # the gateway has no subprocess; its tab shows per-request access lines
        client.post("/api/projects", json=sample_body("a"))
        r = client.get("/api/logs", params={"project": "a", "comp": "gateway"})
        assert r.status_code == 200
        assert isinstance(r.json()["lines"], list)
        assert r.json()["lines"]  # placeholder hint when no access yet

    def test_logs_gateway_tab_with_access_rows(self, client):
        # regression: query_access returns dict rows; the old tuple unpacking
        # crashed with a 500 as soon as the access DB had real rows
        import app.gateway as gw
        client.post("/api/projects", json=sample_body("a"))
        gw._record("a", "203.0.113.9", "POST /mcp HTTP/1.1", "200",
                   120, 456, 12, False)
        r = client.get("/api/logs", params={"project": "a", "comp": "gateway"})
        assert r.status_code == 200
        lines = r.json()["lines"]
        assert len(lines) == 1
        assert "203.0.113.9" in lines[0] and "POST /mcp" in lines[0]
        assert "[BLOCKED]" not in lines[0]
        gw._record("a", "203.0.113.9", "GET /docs HTTP/1.1", "403",
                   10, 20, 3, True)
        lines = client.get("/api/logs",
                           params={"project": "a", "comp": "gateway"}).json()["lines"]
        assert any("[BLOCKED]" in ln for ln in lines)

    def test_logs_bad_comp_404(self, client):
        assert client.get("/api/logs", params={"project": "a", "comp": "nope"}).status_code == 404

    def test_logs_entry_scoped_no_project(self, client):
        # regression: the entry logs panel sends ?entry=<name>&comp=gateway
        # with NO project param; a required `project` made that modal a 422
        client.post("/api/projects", json=sample_body("a"))
        client.post("/api/entries", json={"name": "a", "project": "a"})
        r = client.get("/api/logs", params={"entry": "a", "comp": "gateway"})
        assert r.status_code == 200
        assert isinstance(r.json()["lines"], list)
        r2 = client.get("/api/logs", params={"entry": "a", "comp": "access"})
        assert r2.status_code == 200

    def test_start_all_empty_400(self, client):
        assert client.post("/api/start").status_code == 400

    def test_diagnostics_endpoint(self, client):
        client.post("/api/projects", json=sample_body("a"))
        r = client.get("/api/diagnostics")
        assert r.status_code == 200
        body = r.json()
        assert "projects_health" in body and "config_warnings" in body


class TestSerenaContextEndpoint:
    def test_add_with_context_and_update(self, client):
        r = client.post("/api/projects", json=sample_body())
        assert r.json()["projects"][0]["serena_context"] == "claude-code"
        r = client.put("/api/projects", json={"name": "projA", "serena_context": "agent"})
        assert r.json()["projects"][0]["serena_context"] == "agent"
        cfg = client.get("/api/config").json()["config"]
        assert cfg["projects"][0]["serena_context"] == "agent"


class TestOauthDefaultClient:
    """OAuth lives on ENTRIES now; adding a project auto-creates the
    same-named entry, so projA's entry carries the OAuth block."""

    def _mk(self, client):
        r = client.post("/api/projects", json=sample_body())
        assert r.status_code in (200, 201), r.text

    def test_default_client_autocreated_and_visible(self, client):
        self._mk(client)
        r = client.get("/api/entries/projA/oauth")
        assert r.status_code == 200
        body = r.json()
        d = body["default"]
        assert d["client_id"].startswith("codebridge-default")
        assert len(d["client_secret"]) >= 20
        # default client must NOT appear in the regular clients table
        assert all(c["client_id"] != d["client_id"] for c in body["clients"])
        # second GET returns the identical pair (persisted, not re-minted)
        again = client.get("/api/entries/projA/oauth").json()["default"]
        assert again["client_id"] == d["client_id"]
        assert again["client_secret"] == d["client_secret"]
        # persisted to yaml with the default flag, on the ENTRY
        cfg = client.get("/api/config").json()["config"]
        clients = cfg["entries"][0]["oauth"]["clients"]
        assert any(c.get("default") and c["client_id"] == d["client_id"]
                   for c in clients)
        assert any(c["client_secret"] == d["client_secret"] for c in clients)

    def test_rotate_default_secret(self, client):
        self._mk(client)
        old = client.get("/api/entries/projA/oauth").json()["default"]
        r = client.post("/api/entries/projA/oauth/default/rotate")
        assert r.status_code == 200
        new = r.json()
        assert new["client_id"] == old["client_id"]
        assert new["client_secret"] != old["client_secret"]
        assert len(new["client_secret"]) >= 20
        persisted = client.get("/api/entries/projA/oauth").json()["default"]
        assert persisted["client_secret"] == new["client_secret"]

    def test_default_client_cannot_be_deleted(self, client):
        self._mk(client)
        d = client.get("/api/entries/projA/oauth").json()["default"]
        r = client.delete(f"/api/entries/projA/oauth/clients/{d['client_id']}")
        assert r.status_code == 400
        # still there afterwards
        assert client.get("/api/entries/projA/oauth").json()["default"][
            "client_id"] == d["client_id"]

    def test_manual_add_upsert_still_works(self, client):
        self._mk(client)
        r = client.post("/api/entries/projA/oauth/clients",
                        json={"client_id": "gemini-phone",
                              "client_secret": "s3cret", "name": "手机"})
        assert r.status_code == 200
        body = client.get("/api/entries/projA/oauth").json()
        assert [c["client_id"] for c in body["clients"]] == ["gemini-phone"]

    def test_pairing_code_rotate(self, client):
        self._mk(client)
        assert client.get("/api/entries/projA/oauth").json()["pairing_code"] == ""
        r = client.post("/api/entries/projA/oauth/pairing")
        assert r.status_code == 200
        code = r.json()["pairing_code"]
        assert len(code) >= 4
        assert client.get("/api/entries/projA/oauth").json()["pairing_code"] == code
