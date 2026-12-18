"""zrok credential rotation (0.6.42 field report): the controller answers
'401 unauthorized; check the account token' for shares whose local zrok
environment was enabled with a stale token, and saving a new token in the UI
used to change NOTHING - the environment was only re-enabled when
environment.json was missing. Now the tunnel signature includes the token and
_ensure_zrok_env re-enables whenever the saved credentials differ from the
ones the environment was enabled with (marker file)."""
import types
from pathlib import Path

import app.process_manager as pm
import app.generators as generators


def _fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".zrok2").mkdir(parents=True)
    (home / ".zrok2" / "environment.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def _make_mgr(tmp_path, monkeypatch):
    monkeypatch.setattr(pm.paths, "base_dir", lambda: tmp_path)
    mgr = pm.ProcessManager.__new__(pm.ProcessManager)
    mgr._zrok_error = ""
    return mgr


def _fake_run(calls):
    def run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
    return run


def test_env_valid_and_marker_matches_is_noop(tmp_path, monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    mgr = _make_mgr(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(pm.subprocess, "run", _fake_run(calls))
    monkeypatch.setattr(pm, "zrok_env_enabled", lambda: True)
    cfg = {"zrok": {"api_token": "tok", "api_endpoint": ""}}
    marker = tmp_path / ".zrok_env_marker"
    marker.write_text(mgr._zrok_env_key(cfg), encoding="utf-8")

    assert mgr._ensure_zrok_env(cfg) is True
    assert calls == []                      # no re-enable, no churn
    assert (home / ".zrok2" / "environment.json").exists()


def test_rotated_token_wipes_env_and_reenables(tmp_path, monkeypatch):
    home = _fake_home(tmp_path, monkeypatch)
    mgr = _make_mgr(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(pm.subprocess, "run", _fake_run(calls))
    monkeypatch.setattr(pm, "zrok_env_enabled", lambda: True)
    (tmp_path / ".zrok_env_marker").write_text("stale", encoding="utf-8")
    cfg = {"zrok": {"api_token": "new-token", "api_endpoint": ""}}

    assert mgr._ensure_zrok_env(cfg) is True
    # the stale environment file was removed so zrok enable actually runs
    assert not (home / ".zrok2" / "environment.json").exists()
    assert any("enable" in cmd for cmd in calls)
    # the marker now records the credentials that were enabled with
    assert (tmp_path / ".zrok_env_marker").read_text(encoding="utf-8").strip() \
        == mgr._zrok_env_key(cfg)


def test_enable_failure_does_not_write_marker(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)
    (tmp_path / "home" / ".zrok2" / "environment.json").unlink()
    mgr = _make_mgr(tmp_path, monkeypatch)

    def fail(cmd, **kwargs):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="bad token")

    monkeypatch.setattr(pm.subprocess, "run", fail)
    monkeypatch.setattr(pm, "zrok_env_enabled", lambda: False)
    cfg = {"zrok": {"api_token": "bad", "api_endpoint": ""}}

    assert mgr._ensure_zrok_env(cfg) is False
    assert mgr._zrok_error.startswith("zrok enable failed")
    assert not (tmp_path / ".zrok_env_marker").exists()


def test_signature_changes_with_token():
    cfg = {"zrok": {"enabled": True, "api_token": "a", "api_endpoint": "",
                    "unique_names": False},
           "entries": []}
    before = generators.zrok_signature(cfg)
    cfg["zrok"]["api_token"] = "b"
    assert generators.zrok_signature(cfg) != before
