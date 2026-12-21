"""cloudflared sync (third tunnel provider): ONE machine-wide process,
deterministic public URLs, control-plane failures self-reported + retried.
The bug class fixed for zrok in 0.6.45/46/47 cannot exist here (no log
parsing) - what must hold instead:
- a token rotation re-pushes the control plane (the 0.6.42 zrok trap)
- an ingress-only change never bounces the running process
- a dead process hides the URLs (honest pending state, never a stale lamp)
"""
import copy
import types

import app.process_manager as pm
import app.generators as generators
from app import briefing as briefing_mod
from app.config_store import validate, DEFAULTS, auto_ports


def _cfg(entries=("p1",), cf=None):
    # validate() walks the FULL config (ports, projects, security...), so
    # start from DEFAULTS and override the tunnel-related bits only
    base = copy.deepcopy(DEFAULTS)
    base["frp"]["enabled"] = False
    base["zrok"]["enabled"] = False
    base["cloudflare"] = cf if cf is not None else {
        "enabled": True, "api_token": "tok", "domain": "example.com",
        "protocol": "http2", "metrics_port": 36500,
    }
    base["entries"] = [
        {"name": n, "enabled": True,
         "ports": {"front_mcp": 9501, "front_rest": 9502}}
        for n in entries
    ]
    return base


class _FakeProc:
    started = 0

    def __init__(self, key, cmd, **kwargs):
        _FakeProc.started += 1
        self.key = key
        self.cmd = cmd
        self.stopped = False
        self.alive = True

    def start(self):
        pass

    def stop(self):
        self.stopped = True
        self.alive = False

    def is_running(self):
        return self.alive

    def watcher_should_live(self):
        return False


def _make_mgr(monkeypatch, tmp_path):
    monkeypatch.setattr(pm.paths, "base_dir", lambda: tmp_path)
    monkeypatch.setattr(pm.paths, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(pm, "_append_log", lambda *a, **k: None)
    monkeypatch.setattr(pm, "ManagedProcess", _FakeProc)
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr._lock = pm.threading.Lock()
    mgr._procs = {}
    mgr._cf_sig = ""
    mgr._cf_run_sig = ""
    mgr._cf_setup_sig = ""
    mgr._cf_run_token = ""
    mgr._cf_metrics_port = 36500
    mgr._cf_configured = False
    mgr._cf_urls = {}
    mgr._cf_ready = False
    mgr._cf_error = ""
    mgr._cf_retrying = False
    mgr._cf_retry = None
    mgr._cf_retry_stop = pm.threading.Event()
    mgr._zrok_keys = []
    mgr._zrok_cmds = {}
    mgr._zrok_sig = ""
    mgr._zrok_error = ""
    mgr._zrok_env_retrying = False
    mgr.zrok_urls = {}
    mgr._ready = {}
    mgr._entry_meta = {}
    _FakeProc.started = 0  # class-level counter: reset per test
    mgr._frpc_toml = ""
    return mgr


def _stub_setup_ok(monkeypatch, urls=True):
    """Patch the control plane: setup succeeds and DNS 'exists'."""

    def setup(self, cfg):
        self._cf_run_token = "run-tok"
        self._cf_urls = {
            e["name"]: {"mcp": f"https://{generators.cloudflare_hostname(e['name'], 'mcp', (cfg.get('cloudflare') or {}).get('domain', ''))}",
                        "rest": f"https://{generators.cloudflare_hostname(e['name'], 'rest', (cfg.get('cloudflare') or {}).get('domain', ''))}"}
            for e in generators.enabled_entries(cfg)
        }
        self._cf_sig = generators.cloudflare_signature(cfg)
        self._cf_configured = True
        self._cf_error = ""
        return True

    monkeypatch.setattr(pm.ProcessManager, "_setup_cloudflare", setup)


def test_disabled_stops_and_clears(monkeypatch, tmp_path):
    mgr = _make_mgr(monkeypatch, tmp_path)
    proc = _FakeProc("cloudflared", [])
    mgr._procs["cloudflared"] = proc
    mgr._cf_configured = True
    mgr._cf_urls = {"p1": {"mcp": "x", "rest": "y"}}
    cfg = _cfg(cf={"enabled": False, "api_token": "", "domain": ""})
    mgr._sync_cloudflared(cfg)
    assert proc.stopped
    assert not mgr._cf_configured and not mgr._cf_urls


def test_sync_success_starts_single_process_and_urls(monkeypatch, tmp_path):
    _stub_setup_ok(monkeypatch)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    mgr._sync_cloudflared(_cfg())
    assert _FakeProc.started == 1
    proc = mgr._procs["cloudflared"]
    assert "--protocol" in proc.cmd and "http2" in proc.cmd
    urls = mgr.cf_public_urls()
    assert urls["p1"]["mcp"] == "https://p1-mcp.example.com"
    assert urls["p1"]["rest"] == "https://p1-rest.example.com"
    st = mgr.status()["cloudflare"]
    assert st["running"] and st["configured"]


def test_resync_same_config_is_noop(monkeypatch, tmp_path):
    _stub_setup_ok(monkeypatch)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    cfg = _cfg()
    mgr._sync_cloudflared(cfg)
    assert _FakeProc.started == 1
    mgr._sync_cloudflared(cfg)
    mgr._sync_cloudflared(cfg)
    assert _FakeProc.started == 1  # never bounce the running daemon


def test_ingress_change_repushes_without_restart(monkeypatch, tmp_path):
    _stub_setup_ok(monkeypatch)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    mgr._sync_cloudflared(_cfg(entries=("p1",)))
    assert _FakeProc.started == 1
    proc = mgr._procs["cloudflared"]
    mgr._sync_cloudflared(_cfg(entries=("p1", "p2")))
    assert _FakeProc.started == 1            # process kept alive
    assert not proc.stopped
    assert "p2" in mgr.cf_public_urls()      # new ingress is live


def test_token_rotation_repushes_and_restarts(monkeypatch, tmp_path):
    _stub_setup_ok(monkeypatch)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    mgr._sync_cloudflared(_cfg())
    old = mgr._procs["cloudflared"]
    mgr._sync_cloudflared(_cfg(cf={"enabled": True, "api_token": "tok-2",
                                   "domain": "example.com",
                                   "protocol": "http2", "metrics_port": 36500}))
    assert old.stopped
    assert _FakeProc.started == 2            # fresh process with fresh creds


def test_setup_failure_reports_and_retries(monkeypatch, tmp_path):
    def setup(self, cfg):
        self._cf_error = "Cloudflare API: 9109: Invalid API Token"
        return False

    monkeypatch.setattr(pm.ProcessManager, "_setup_cloudflare", setup)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    mgr._sync_cloudflared(_cfg())
    assert "Invalid API Token" in mgr._cf_error
    assert mgr._cf_retrying                  # auto-retry scheduled
    assert "cloudflared" not in mgr._procs   # nothing half-started
    mgr._cf_retry_stop.set()                 # do not leak the retry thread


def test_dead_process_hides_urls(monkeypatch, tmp_path):
    _stub_setup_ok(monkeypatch)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    mgr._sync_cloudflared(_cfg())
    assert mgr.cf_public_urls()
    mgr._procs["cloudflared"].alive = False
    assert mgr.cf_public_urls() == {}        # never a stale public URL
    assert mgr.status()["cloudflare"]["running"] is False


def test_rebuild_tunnel_stops_cloudflared(monkeypatch, tmp_path):
    _stub_setup_ok(monkeypatch)
    mgr = _make_mgr(monkeypatch, tmp_path)
    monkeypatch.setattr(generators, "cloudflare_binary",
                        lambda: str(tmp_path / "cloudflared.exe"))
    (tmp_path / "cloudflared.exe").write_text("binary")
    mgr.store = None
    mgr._sync_cloudflared(_cfg())
    proc = mgr._procs["cloudflared"]
    mgr.rebuild_tunnel(_cfg())
    assert proc.stopped


# ------------------------------------------------------------------ generators

def test_ingress_catch_all_is_last_and_valid():
    cfg = _cfg(entries=("p1", "p2"))
    rules = generators.cloudflare_ingress(cfg)
    assert rules[-1] == {"service": "http_status:404"}
    assert all("service" in r for r in rules)
    hosts = [r["hostname"] for r in rules[:-1]]
    assert hosts == ["p1-mcp.example.com", "p1-rest.example.com",
                     "p2-mcp.example.com", "p2-rest.example.com"]
    services = [r["service"] for r in rules[:-1]]
    assert services == ["http://127.0.0.1:9501", "http://127.0.0.1:9502",
                        "http://127.0.0.1:9501", "http://127.0.0.1:9502"]


def test_hostname_is_dns_safe():
    # slugify keeps case/underscores - a CNAME cannot contain either
    assert generators.cloudflare_hostname("GIS_Mobile", "mcp", "Example.COM") \
        == "gis-mobile-mcp.example.com"
    assert generators.cloudflare_hostname("中文工程", "rest", "example.com") \
        == "project-rest.example.com"


def test_tunnel_provider_priority():
    cfg = _cfg()
    cfg["zrok"]["enabled"] = True
    assert generators.tunnel_provider(cfg) == "zrok"  # cf only when alone
    cfg["zrok"]["enabled"] = False
    assert generators.tunnel_provider(cfg) == "cloudflare"


def test_entry_endpoints_cloudflare_deterministic():
    cfg = _cfg()
    urls = {"p1": {"mcp": "https://p1-mcp.example.com",
                   "rest": "https://p1-rest.example.com"}}
    ep = generators.entry_endpoints(cfg, cfg["entries"][0], zrok_urls=urls)
    assert ep["mcp"] == "https://p1-mcp.example.com/mcp"
    assert ep["rest"] == "https://p1-rest.example.com"
    assert ep["via_tunnel"] and not ep["tunnel_pending"]
    # tunnel not serving yet: local fallback clearly flagged as pending
    ep2 = generators.entry_endpoints(cfg, cfg["entries"][0], zrok_urls={})
    assert ep2["tunnel_pending"] and "127.0.0.1" in ep2["mcp"]


def test_briefing_cloudflare_rows():
    cfg = _cfg()
    entry = {"name": "p1",
             "ports": dict(auto_ports(0), front_mcp=9501, front_rest=9502)}
    urls = {"mcp": "https://p1-mcp.example.com",
            "rest": "https://p1-rest.example.com"}
    ep = {"mcp": urls["mcp"] + "/mcp", "rest": urls["rest"],
          "docs": urls["rest"] + "/docs", "via_tunnel": True,
          "tunnel_pending": False}
    rows = briefing_mod._entries(cfg, entry, ep)
    assert any("Cloudflare" in r[0] and r[1].endswith("/mcp") for r in rows)
    ep_pending = dict(ep, mcp="http://127.0.0.1:9201/mcp",
                      rest="http://127.0.0.1:8123",
                      docs="http://127.0.0.1:8123/docs", tunnel_pending=True)
    rows2 = briefing_mod._entries(cfg, entry, ep_pending)
    assert any("(等待隧道就绪)" in r[1] for r in rows2)


def test_validation_rejects_two_providers_and_missing_fields():
    cfg = _cfg()
    cfg["zrok"]["enabled"] = True
    errors = validate(cfg)
    assert any("cloudflare" in e.lower() for e in errors)
    cfg["zrok"]["enabled"] = False
    cfg["cloudflare"]["api_token"] = ""
    assert any("token" in e for e in validate(cfg))
    cfg["cloudflare"]["api_token"] = "tok"
    cfg["cloudflare"]["domain"] = ""
    assert any("domain" in e for e in validate(cfg))


def test_cloudflare_changed_drives_reconcile():
    cfg = _cfg()
    assert not pm._cloudflare_changed(cfg, _cfg())
    # token-only rotation MUST count as a change (0.6.42 trap, third provider)
    assert pm._cloudflare_changed(cfg, _cfg(cf={"enabled": True, "api_token": "tok2",
                                                "domain": "example.com",
                                                "protocol": "http2", "metrics_port": 36500}))
    # entry added -> ingress changes
    assert pm._cloudflare_changed(cfg, _cfg(entries=("p1", "p2")))
    # protocol change -> process restart needed
    assert pm._cloudflare_changed(cfg, _cfg(cf={"enabled": True, "api_token": "tok",
                                                "domain": "example.com",
                                                "protocol": "quic", "metrics_port": 36500}))
    # unrelated fields do not bounce the tunnel
    other = _cfg()
    other["pypi_mirror"] = "https://example.com/simple"
    assert not pm._cloudflare_changed(cfg, other)
