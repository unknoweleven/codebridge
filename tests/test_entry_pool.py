"""Entry pool (v0.6.37): adoption migration, hot pairing, per-entry OAuth
carried over from projects, and the gateway contract that goes with it.

The headline promise to users: UPGRADING CHANGES NOTHING. Every project gets
a same-named entry on the project's old gateway/tunnel ports, with the old
api_key and the old OAuth block, so existing agent configs, public URLs and
issued tokens keep working untouched."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import generators  # noqa: E402
from app.briefing import build_briefing, build_entry_briefing  # noqa: E402
from app.config_store import (  # noqa: E402
    ENTRY_NAME_RE,
    ENTRY_PORT_KEYS,
    ConfigStore,
    _migrate,
    alloc_entry_ports,
    auto_ports,
    derive_entry_name,
    slugify,
    validate,
)
from app.gateway import Gateway, query_access  # noqa: E402


def base_cfg(projects=None):
    return {
        "projects": projects or [],
        "ports": {"app": 8300},
        "frp": {"enabled": False, "server_addr": "", "server_port": 7000,
                "token": "", "proxy_protocol": True,
                "remote_base_mcp": 19201, "remote_base_rest": 18123},
        "zrok": {"enabled": False, "api_token": "", "api_endpoint": "",
                 "unique_names": False},
        "security": {"ui_password": "", "blocked_ips": []},
    }


# ---------------------------------------------------------------------------
# adoption migration (zero-change acceptance)
# ---------------------------------------------------------------------------

class TestAdoptionMigration:
    def test_every_project_gets_same_named_entry(self):
        ports = auto_ports(0)
        cfg = base_cfg([{"name": "gis", "path": "/x", "api_key": "k1",
                         "ports": ports,
                         "oauth": {"pairing_code": "AB-CD",
                                   "clients": [{"client_id": "c1"}]}}])
        out = _migrate(cfg)
        assert out["entry_pool"] is True
        assert len(out["entries"]) == 1
        e = out["entries"][0]
        assert e["name"] == "gis"
        assert e["project"] == "gis"
        assert e["enabled"] is True
        # the old front-door key and the old OAuth block move over verbatim
        assert e["api_key"] == "k1"
        assert e["oauth"]["pairing_code"] == "AB-CD"
        assert e["oauth"]["clients"][0]["client_id"] == "c1"
        # the entry occupies the project's OLD gateway/tunnel ports, so every
        # URL an agent already knows stays valid
        assert e["ports"]["front_mcp"] == ports["gw_mcp"]
        assert e["ports"]["front_rest"] == ports["gw_rest"]
        assert e["ports"]["remote_mcp"] == ports["remote_mcp"]
        assert e["ports"]["remote_rest"] == ports["remote_rest"]
        assert tuple(e["ports"]) == ENTRY_PORT_KEYS

    def test_share_names_unchanged(self):
        ports = auto_ports(0)
        cfg = base_cfg([{"name": "gis", "path": "/x", "ports": ports}])
        out = _migrate(cfg)
        # same name -> same share name -> same zrok domain
        assert generators.zrok_share_name(
            out, out["entries"][0], "mcp") == "cb-gis-mcp"
        assert generators.zrok_share_name(
            out, out["entries"][0], "rest") == "cb-gis-rest"

    def test_idempotent_and_survives_entry_deletion(self):
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": auto_ports(0)}])
        once = _migrate(cfg)
        assert len(once["entries"]) == 1
        again = _migrate(once)
        assert again["entries"] == once["entries"]
        # a user deleting ALL entries after upgrading must not resurrect them
        drained = dict(once, entries=[])
        assert _migrate(drained)["entries"] == []

    def test_entry_defaults_filled(self):
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": auto_ports(0)}])
        out = _migrate(cfg)
        out["entries"][0].pop("enabled", None)
        refilled = _migrate(dict(out, entry_pool=False))
        assert refilled["entries"][0]["enabled"] is True

    def test_validate_accepts_migrated(self):
        cfg = _migrate(base_cfg([
            {"name": "a", "path": "/x", "ports": auto_ports(0)},
            {"name": "b", "path": "/y", "ports": auto_ports(1)},
        ]))
        assert validate(cfg) == []
        # legacy project gateway keys must NOT be flagged as conflicts with
        # the entries that now own those very ports
        assert validate(dict(cfg, entry_pool=False)) == []


class TestValidateEntries:
    def test_bad_name_rejected(self):
        cfg = base_cfg()
        cfg["entries"] = [{"name": "中文名", "project": "", "ports": {}, "oauth": {}}]
        assert any("入口" in e for e in validate(cfg))

    def test_duplicate_name_rejected(self):
        ports = auto_ports(0)
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": ports}])
        cfg["entries"] = [
            {"name": "dup", "project": "", "ports": {"front_mcp": 9501,
             "front_rest": 9502, "remote_mcp": 19701, "remote_rest": 18623},
             "oauth": {}},
            {"name": "dup", "project": "", "ports": {"front_mcp": 9601,
             "front_rest": 9602, "remote_mcp": 19711, "remote_rest": 18633},
             "oauth": {}},
        ]
        assert any("重复" in e for e in validate(cfg))

    def test_pairing_reference_checked(self):
        cfg = base_cfg()
        cfg["entries"] = [{"name": "e", "project": "ghost",
                           "ports": {"front_mcp": 9501, "front_rest": 9502,
                                     "remote_mcp": 19701, "remote_rest": 18623},
                           "oauth": {}}]
        assert any("ghost" in e for e in validate(cfg))

    def test_port_conflict_with_project_ports(self):
        ports = auto_ports(0)
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": ports}])
        cfg["entries"] = [{"name": "e", "project": "",
                           "ports": {"front_mcp": ports["serena"],
                                     "front_rest": 9502, "remote_mcp": 19701,
                                     "remote_rest": 18623},
                           "oauth": {}}]
        assert any("冲突" in e for e in validate(cfg))


class TestAllocEntryPorts:
    def test_skips_occupied(self):
        ports = auto_ports(0)
        cfg = base_cfg([{"name": "a", "path": "/x", "ports": ports}])
        cfg["entries"] = [{"name": "e0", "project": "",
                           "ports": {"front_mcp": 9501, "front_rest": 9502,
                                     "remote_mcp": 19701, "remote_rest": 18623},
                           "oauth": {}}]
        p = alloc_entry_ports(cfg)
        assert p["front_mcp"] == 9502 + 1 or p["front_mcp"] > 9501
        # never lands on anything already in use
        used = {ports["serena"], ports["gw_mcp"], 9501, 9502, 19701, 18623}
        assert p["front_mcp"] not in used
        assert p["front_rest"] not in used


# ---------------------------------------------------------------------------
# store helpers
# ---------------------------------------------------------------------------

class TestStoreEntryMethods:
    def _store(self, tmp_path, monkeypatch):
        import app.config_store as cs
        monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
        return ConfigStore()

    def test_roundtrip_and_oauth_helpers(self, tmp_path, monkeypatch):
        store = self._store(tmp_path, monkeypatch)
        cfg = _migrate(base_cfg([{"name": "a", "path": "/x",
                                  "ports": auto_ports(0)}]))
        store.save(cfg)
        store.upsert_entry_oauth_client("a", {"client_id": "phone",
                                              "client_secret": "s"})
        loaded = store.load()
        clients = loaded["entries"][0]["oauth"]["clients"]
        assert [c["client_id"] for c in clients] == ["phone"]
        # upsert same id replaces in place
        store.upsert_entry_oauth_client("a", {"client_id": "phone",
                                              "client_secret": "s2"})
        clients = store.load()["entries"][0]["oauth"]["clients"]
        assert len(clients) == 1 and clients[0]["client_secret"] == "s2"
        store.remove_entry_oauth_client("a", "phone")
        assert store.load()["entries"][0]["oauth"]["clients"] == []

    def test_pairing_setters(self, tmp_path, monkeypatch):
        store = self._store(tmp_path, monkeypatch)
        cfg = _migrate(base_cfg([{"name": "a", "path": "/x",
                                  "ports": auto_ports(0)}]))
        store.save(cfg)
        store.set_entry_pairing_code("a", "XY-12")
        assert store.load()["entries"][0]["oauth"]["pairing_code"] == "XY-12"
        store.set_entry_pairing("a", "a")
        assert store.load()["entries"][0]["project"] == "a"


# ---------------------------------------------------------------------------
# hot pairing: sockets never bounce
# ---------------------------------------------------------------------------

class _FakeGw:
    started = 0
    stopped = 0

    def __init__(self, listen_port, target_port=0, **kw):
        _FakeGw.started += 1
        self.listen_port = listen_port
        self.error = ""
        self.running = True
        # attributes sync_entries hot-updates in place
        self.api_key = kw.get("api_key", "")
        self.project = kw.get("project", "")
        self.oauth_state = kw.get("oauth_state")

    def start(self):
        return True

    def stop(self):
        _FakeGw.stopped += 1
        self.running = False

    def is_running(self):
        return self.running


def make_manager(monkeypatch):
    import app.process_manager as pm
    monkeypatch.setattr(pm, "Gateway", _FakeGw)
    _FakeGw.started = _FakeGw.stopped = 0
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr.__init__(store=None)  # keep attribute contract without side effects
    return mgr


def entry_cfg(name="e1", project="p1", enabled=True, api_key="front-key"):
    ports = auto_ports(0)
    return {"name": name, "enabled": enabled, "api_key": api_key,
            "project": project,
            "ports": {"front_mcp": ports["gw_mcp"],
                      "front_rest": ports["gw_rest"],
                      "remote_mcp": ports["remote_mcp"],
                      "remote_rest": ports["remote_rest"]},
            "oauth": {"pairing_code": "", "clients": []}}


class TestHotPairing:
    def test_switch_pairing_keeps_gateways_alive(self, monkeypatch):
        mgr = make_manager(monkeypatch)
        cfg = base_cfg([{"name": "p1", "path": "/x", "api_key": "pk1",
                         "ports": auto_ports(0)},
                        {"name": "p2", "path": "/y", "api_key": "pk2",
                         "ports": auto_ports(1)}])
        cfg["entries"] = [entry_cfg(project="p1")]
        mgr.sync_entries(cfg)
        assert _FakeGw.started == 2  # mcp + rest
        assert mgr._entry_meta["e1"]["project"] == "p1"
        # THE hot switch: change the pairing in config, sync again
        cfg["entries"][0]["project"] = "p2"
        mgr.sync_entries(cfg)
        assert _FakeGw.started == 2  # no new gateways
        assert _FakeGw.stopped == 0  # nothing was killed
        assert mgr._entry_meta["e1"]["project"] == "p2"
        # the resolver already answers with the NEW backend and key
        port, label, upstream_key, err, status = mgr._resolve_entry("e1", "mcp")
        assert upstream_key == "pk2"
        assert label == "p2"

    def test_key_change_applies_in_place(self, monkeypatch):
        mgr = make_manager(monkeypatch)
        cfg = base_cfg([{"name": "p1", "path": "/x", "api_key": "pk1",
                         "ports": auto_ports(0)}])
        cfg["entries"] = [entry_cfg()]
        mgr.sync_entries(cfg)
        cfg["entries"][0]["api_key"] = "front-key-2"
        mgr.sync_entries(cfg)
        assert _FakeGw.started == 2 and _FakeGw.stopped == 0
        # the gateway picked up the new front-door key in place (no restart)
        gm = mgr._entry_gateways["entry:e1:mcp"]
        gr = mgr._entry_gateways["entry:e1:rest"]
        assert gm.api_key == gr.api_key == "front-key-2"
        # the resolver's third slot is the PAIRED PROJECT key (the rewrite
        # swaps it in downstream); unchanged by the entry-key edit
        _, _, upstream_key, _, _ = mgr._resolve_entry("e1", "mcp")
        assert upstream_key == "pk1"

    def test_disable_stops_only_that_entry(self, monkeypatch):
        mgr = make_manager(monkeypatch)
        cfg = base_cfg([{"name": "p1", "path": "/x", "ports": auto_ports(0)}])
        cfg["entries"] = [entry_cfg("e1", enabled=True),
                          entry_cfg("e2", enabled=True)]
        mgr.sync_entries(cfg)
        assert _FakeGw.started == 4
        before = _FakeGw.started
        cfg["entries"][0]["enabled"] = False
        mgr.sync_entries(cfg)
        assert _FakeGw.started == before
        assert _FakeGw.stopped == 2
        st = mgr._entry_state("e1")
        assert st["state"] == "disabled"

    def test_state_lamp_single_source(self, monkeypatch):
        mgr = make_manager(monkeypatch)
        cfg = base_cfg([{"name": "p1", "path": "/x", "ports": auto_ports(0)}])
        cfg["entries"] = [entry_cfg()]
        mgr.sync_entries(cfg)
        # nothing running: UI lamp state must equal the resolver's verdict
        lamp = mgr._entry_state("e1")
        mcp = mgr._backend_state("e1", "mcp")
        assert lamp["state"] == mcp["state"] == "stopped"
        # 503 text is the same object both sides see
        assert mgr._resolve_entry("e1", "mcp")[3] == mcp["error"]
        assert "未启动" in mcp["error"]

    def test_unpaired_state_text(self, monkeypatch):
        mgr = make_manager(monkeypatch)
        cfg = base_cfg([{"name": "p1", "path": "/x", "ports": auto_ports(0)}])
        cfg["entries"] = [entry_cfg(project="")]
        mgr.sync_entries(cfg)
        st = mgr._entry_state("e1")
        assert st["state"] == "unpaired"
        assert "未配对" in st["error"]


# ---------------------------------------------------------------------------
# gateway contract
# ---------------------------------------------------------------------------

class TestRewriteHead:
    def test_entry_key_swapped_for_project_key(self):
        head = (b"POST /mcp HTTP/1.1\r\nHost: t\r\n"
                b"Authorization: Bearer front-key\r\nX-API-Key: front-key\r\n"
                b"Content-Length: 0\r\nConnection: keep-alive\r\n\r\n")
        out = Gateway._rewrite_head(head, 8200, "project-key")
        assert b"Bearer project-key" in out
        assert b"front-key" not in out
        assert b"Host: 127.0.0.1:8200" in out
        assert b"Connection: close" in out

    def test_none_keeps_headers_legacy(self):
        head = (b"GET / HTTP/1.1\r\nHost: t\r\n"
                b"Authorization: Bearer whatever\r\n\r\n")
        out = Gateway._rewrite_head(head, 9121, None)
        assert b"Bearer whatever" in out

    def test_no_entry_key_no_auth_header(self):
        head = b"GET / HTTP/1.1\r\nHost: t\r\nAuthorization: Bearer x\r\n\r\n"
        out = Gateway._rewrite_head(head, 8200, "")
        assert b"Authorization" not in out


class TestResolverGateway:
    def _upstream(self, auth_seen):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                auth_seen.append(self.headers.get("Authorization", ""))
                body = b"up"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _send(self, port, head):
        import socket
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(head)
            raw = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                raw += chunk
            return raw

    def test_resolver_503_self_report(self, tmp_path, monkeypatch):
        import app.gateway as gw
        monkeypatch.setattr(gw, "DB_PATH", tmp_path / "a.db")

        def resolver():
            return (0, "p1", None, "入口 e1 尚未配对工程 —— 测试", 503)

        g = Gateway(listen_port=free_port_(), resolver=resolver, entry="e1")
        assert g.start()
        try:
            raw = self._send(g.listen_port,
                             b"GET /mcp HTTP/1.1\r\nHost: t\r\n\r\n")
            assert raw.startswith(b"HTTP/1.1 503")
            assert "未配对".encode() in raw
        finally:
            g.stop()

    def test_resolver_rewrites_auth_to_project_key(self, tmp_path, monkeypatch):
        import app.gateway as gw
        monkeypatch.setattr(gw, "DB_PATH", tmp_path / "a.db")
        seen = []
        server = self._upstream(seen)
        port_map = {"mcp": server.server_address[1]}

        def resolver():
            return (port_map["mcp"], "p1", "project-key", "", 0)

        g = Gateway(listen_port=free_port_(), resolver=resolver, entry="e1")
        assert g.start()
        try:
            raw = self._send(
                g.listen_port,
                b"GET /mcp HTTP/1.1\r\nHost: t\r\n"
                b"Authorization: Bearer entry-key\r\n\r\n")
            first_line = raw.split(b"\r\n", 1)[0]
            assert first_line.startswith(b"HTTP/1.") and b" 200 " in first_line
            assert seen[-1] == "Bearer project-key"
        finally:
            g.stop()

    def test_query_access_filters_by_entry(self, tmp_path, monkeypatch):
        import app.gateway as gw
        monkeypatch.setattr(gw, "DB_PATH", tmp_path / "a.db")
        gw._record("p1", "1.2.3.4", "GET /", "200", 10, 10, 1, False, "e1")
        gw._record("p2", "1.2.3.5", "GET /", "200", 10, 10, 1, False, "e2")
        rows = query_access(entry="e1")["rows"]
        assert len(rows) == 1 and rows[0]["entry"] == "e1"
        assert query_access()["total"] == 2


def free_port_():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# briefing
# ---------------------------------------------------------------------------

class TestEntryBriefing:
    def _cfg(self):
        ports = auto_ports(0)
        project = {"name": "p1", "path": "/code/p1", "api_key": "proj-key",
                   "ports": ports, "mcp_servers": []}
        entry = {"name": "p1", "enabled": True, "api_key": "front-key",
                 "project": "p1",
                 "ports": {"front_mcp": ports["gw_mcp"],
                           "front_rest": ports["gw_rest"],
                           "remote_mcp": ports["remote_mcp"],
                           "remote_rest": ports["remote_rest"]},
                 "oauth": {"pairing_code": "AB-CD", "clients": []}}
        return base_cfg([project]), entry

    def test_unpaired_short_hint(self):
        cfg, entry = self._cfg()
        entry["project"] = ""
        text = build_entry_briefing(cfg, entry, None, {})
        assert "未配对" in text
        assert len(text) < 400  # short, no misleading addresses

    def test_paired_briefing_uses_entry_addresses_and_key(self):
        cfg, entry = self._cfg()
        eps = generators.entry_endpoints(cfg, entry)
        project = dict(cfg["projects"][0],
                       status={"ready": {"serena": True, "mcpo": True}})
        text = build_entry_briefing(cfg, entry, project, eps)
        assert f"http://127.0.0.1:{entry['ports']['front_mcp']}/mcp" in text
        assert "front-key" in text
        assert "proj-key" not in text.replace("Authorization: Bearer front-key",
                                              "")
        assert "热" in text  # hot-pairing note is baked in
        assert "initialize" in text
        # title names BOTH sides of the pairing
        assert "入口「p1」" in text and "工程「p1」" in text

    def test_hot_switch_keeps_addresses(self):
        cfg, entry = self._cfg()
        ports = auto_ports(1)
        cfg["projects"].append({"name": "p2", "path": "/code/p2",
                                "api_key": "proj-key-2", "ports": ports,
                                "mcp_servers": []})
        eps_before = generators.entry_endpoints(cfg, entry)
        entry2 = dict(entry, project="p2")
        eps_after = generators.entry_endpoints(cfg, entry2)
        assert eps_before == eps_after  # addresses are the ENTRY's, unchanged


# ---------------------------------------------------------------------------
# per-entry zrok diffing
# ---------------------------------------------------------------------------

class TestZrokPerEntryDiff:
    def _mgr(self, monkeypatch, tmp_path):
        import app.process_manager as pm

        class FakeProc:
            instances = []

            def __init__(self, key, cmd, **kw):
                self.key = key
                self.cmd = cmd
                self.stopped = False
                FakeProc.instances.append(self)

            def start(self):
                pass

            def stop(self):
                self.stopped = True

            def is_running(self):
                return not self.stopped

            def log(self, msg):
                pass

        monkeypatch.setattr(pm, "ManagedProcess", FakeProc)
        monkeypatch.setattr(pm, "_append_log", lambda *a, **k: None)
        monkeypatch.setattr(pm.ProcessManager, "_ensure_zrok_env",
                            lambda self, cfg: True)
        monkeypatch.setattr(pm.ProcessManager, "_create_zrok_name",
                            lambda self, cfg, e, kind: None)
        monkeypatch.setattr(pm.paths, "log_dir",
                            lambda: tmp_path / "logs")
        import threading as _th
        monkeypatch.setattr(
            pm.ProcessManager, "_watch_share_url",
            lambda self, url_key, proc: None)
        mgr = pm.ProcessManager.__new__(pm.ProcessManager)
        mgr.__init__(store=None)
        mgr.zrok_binary_path = None
        FakeProc.instances = []
        return mgr, FakeProc

    def _cfg(self, n_entries, zrok=True):
        cfg = base_cfg([
            {"name": f"p{i}", "path": f"/x/{i}", "ports": auto_ports(i)}
            for i in range(n_entries)])
        cfg["zrok"] = {"enabled": zrok, "api_token": "t",
                       "api_endpoint": "", "unique_names": False}
        cfg["entries"] = [entry_cfg(f"e{i}", project=f"p{i}")
                          for i in range(n_entries)]
        return cfg

    def test_adding_entry_leaves_other_shares_running(self, monkeypatch, tmp_path):
        import app.gateway as gwb
        mgr, FakeProc = self._mgr(monkeypatch, tmp_path)
        cfg = self._cfg(1)
        # zrok binary check passes (process_manager calls shutil.which)
        monkeypatch.setattr(generators, "zrok_binary", lambda: "zrok2")
        import app.process_manager as pm_mod
        monkeypatch.setattr(pm_mod.shutil, "which", lambda x: "/usr/bin/zrok2")
        from pathlib import Path as _P
        real_exists = _P.exists
        monkeypatch.setattr(_P, "exists",
                            lambda self: True if self.name.startswith("zrok")
                            else real_exists(self))
        mgr._sync_zrok(cfg)
        assert sorted(mgr._zrok_keys) == [
            "entry:e0:zrok_mcp", "entry:e0:zrok_rest"]
        old = list(FakeProc.instances)
        # add a second entry: e0's two shares must NOT be restarted
        cfg = self._cfg(2)
        mgr._sync_zrok(cfg)
        assert sorted(mgr._zrok_keys) == [
            "entry:e0:zrok_mcp", "entry:e0:zrok_rest",
            "entry:e1:zrok_mcp", "entry:e1:zrok_rest"]
        survived = [p for p in old if not p.stopped]
        assert len(survived) == 2
        assert {p.key for p in survived} == {
            "entry:e0:zrok_mcp", "entry:e0:zrok_rest"}

    def test_share_names_come_from_entries(self):
        cfg = self._cfg(1)
        e = cfg["entries"][0]
        assert generators.zrok_share_command(cfg, e, "mcp")[-1] == \
            f"http://127.0.0.1:{e['ports']['front_mcp']}"


# ---------------------------------------------------------------------------
# bug-self-audit regressions (pre-release check for v0.6.37)
# ---------------------------------------------------------------------------

class TestDeriveEntryName:
    def test_ascii_name_unchanged(self):
        assert derive_entry_name("gis_mobile", []) == "gis_mobile"

    def test_chinese_name_sanitized(self):
        n = derive_entry_name("测试工程", [])
        assert ENTRY_NAME_RE.match(n) and n

    def test_long_name_capped_at_32(self):
        n = derive_entry_name("a" * 40, [])
        assert len(n) <= 32 and ENTRY_NAME_RE.match(n)

    def test_name_collision_with_existing_entry(self):
        n = derive_entry_name("p1", [{"name": "p1"}])
        assert n != "p1" and ENTRY_NAME_RE.match(n)
        assert n not in {"p1"}

    def test_slug_collision_avoided(self):
        # "a-b" and "a_b" share a slug -> the public name would collide
        n = derive_entry_name("a-b", [{"name": "a_b"}])
        assert slugify(n) != slugify("a_b") and ENTRY_NAME_RE.match(n)

    def test_migration_of_chinese_project_is_valid(self):
        # a legacy config with a non-ASCII project name must migrate into
        # VALID entries, otherwise every later config save would 400
        cfg = _migrate(base_cfg([{"name": "测试工程", "path": "/x",
                                  "ports": auto_ports(0)}]))
        assert cfg["entries"], "migration must create an entry"
        e = cfg["entries"][0]
        assert ENTRY_NAME_RE.match(e["name"])
        assert validate(cfg) == []

    def test_migration_slug_collision_between_projects_resolved(self):
        cfg = _migrate(base_cfg([
            {"name": "a-b", "path": "/x", "ports": auto_ports(0)},
            {"name": "a_b", "path": "/y", "ports": auto_ports(1)},
        ]))
        names = [e["name"] for e in cfg["entries"]]
        slugs = {slugify(n) for n in names}
        assert len(slugs) == len(names) and validate(cfg) == []


class TestBriefingMissingProject:
    def test_vanished_project_self_reports_instead_of_crashing(self):
        cfg = base_cfg([])
        entry = {"name": "e1", "enabled": True, "api_key": "k",
                 "project": "ghost", "ports": {}, "oauth": {}}
        text = build_entry_briefing(cfg, entry, None, {})
        assert "已不存在" in text and "e1" in text
