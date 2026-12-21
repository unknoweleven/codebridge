"""Rebuild-tunnel button (0.6.43 field report): the user had to hand-delete
~/.zrok2 whenever the zrok environment got stuck (401 storms, stale shares).
The settings button stops every tunnel process, drops the credential
fingerprint and cached URLs, then syncs from scratch so the next sync always
re-runs `zrok enable` and recreates every share."""
import types
from pathlib import Path

import app.process_manager as pm


def _fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".zrok2").mkdir(parents=True)
    (home / ".zrok2" / "environment.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _make_mgr(tmp_path, monkeypatch):
    monkeypatch.setattr(pm.paths, "base_dir", lambda: tmp_path)
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr._lock = pm.threading.Lock()
    mgr._procs = {}
    mgr._zrok_keys = ["entry:e1:zrok_mcp", "entry:e1:zrok_rest"]
    mgr._zrok_cmds = {"entry:e1:zrok_mcp": "x", "entry:e1:zrok_rest": "y"}
    mgr._zrok_sig = "old-sig"
    mgr._zrok_error = ""
    mgr._zrok_env_retrying = False
    mgr.zrok_urls = {"e1:mcp": "https://old.share.zrok.io"}
    mgr._frpc_toml = "old-toml"
    return mgr


def _stub_proc(name):
    proc = types.SimpleNamespace(stopped=False)
    proc.stop = lambda: setattr(proc, "stopped", True)
    proc.is_running = lambda: False
    return proc


def test_rebuild_stops_procs_drops_marker_and_resyncs(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)
    mgr = _make_mgr(tmp_path, monkeypatch)
    procs = {k: _stub_proc(k) for k in mgr._zrok_keys}
    procs["frpc"] = _stub_proc("frpc")
    mgr._procs = dict(procs)

    synced = []
    monkeypatch.setattr(mgr, "_sync_tunnel",
                        lambda cfg: synced.append(cfg["zrok"]["api_token"]))

    cfg = {"zrok": {"api_token": "tok", "api_endpoint": ""}}
    (tmp_path / ".zrok_env_marker").write_text("whatever", encoding="utf-8")
    mgr.rebuild_tunnel(cfg)

    # every tunnel process was stopped
    assert all(p.stopped for p in procs.values())
    # process bookkeeping is empty: sync must recreate everything
    assert mgr._procs == {}
    assert mgr._zrok_keys == [] and mgr._zrok_cmds == {}
    assert mgr._zrok_sig == "" and mgr.zrok_urls == {}
    # the credential fingerprint is gone -> _ensure_zrok_env cannot shortcut
    assert not (tmp_path / ".zrok_env_marker").exists()
    # a fresh sync ran afterwards
    assert synced == ["tok"]


def test_rebuild_without_marker_is_safe(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)
    mgr = _make_mgr(tmp_path, monkeypatch)
    monkeypatch.setattr(mgr, "_sync_tunnel", lambda cfg: None)
    mgr.rebuild_tunnel({"zrok": {"api_token": "tok", "api_endpoint": ""}})
    assert not (tmp_path / ".zrok_env_marker").exists()
