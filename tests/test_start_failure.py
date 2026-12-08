"""Regression: a failing background start must not die silently — the UI
badge would otherwise stay 启动中 forever with green lights."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.process_manager as pm  # noqa: E402
from app.process_manager import ProcessManager  # noqa: E402


def make_cfg():
    return {"auto_restart": False, "frp": {"enabled": False},
            "zrok": {"enabled": False},
            "projects": [{"name": "p1", "path": "/tmp/p1", "enabled": True,
                          "ports": {"serena": 19001, "mcpo_internal": 19002,
                                    "gw_mcp": 19003, "gw_rest": 19004,
                                    "remote_mcp": 19005, "remote_rest": 19006}}]}


def test_start_failure_sets_ready_error(monkeypatch, tmp_path):
    pm.paths.log_dir = lambda: tmp_path
    mgr = ProcessManager()

    def boom(project):
        raise RuntimeError("spawn exploded")

    monkeypatch.setattr(pm.generators, "serena_command", boom)
    project = make_cfg()["projects"][0]
    result = mgr.start_project(make_cfg(), project)  # must NOT raise
    assert result["error"] == "spawn exploded"
    assert result["serena"] is False and result["mcpo"] is False
    # the error must surface through /api/status
    st = mgr.status()
    assert st["projects"]["p1"]["ready"]["error"] == "spawn exploded"


def test_start_success_clears_previous_error(monkeypatch, tmp_path):
    pm.paths.log_dir = lambda: tmp_path
    mgr = ProcessManager()
    mgr._ready["p1"] = {"serena": False, "mcpo": False, "error": "old failure"}

    class FakeProc:
        def __init__(self, *a, **k):
            self.logs = []
            self._up = False
        def start(self):
            self._up = True
        def stop(self):
            self._up = False
        def is_running(self):
            return self._up
        def log(self, msg):
            self.logs.append(str(msg))

    monkeypatch.setattr(pm, "ManagedProcess", FakeProc)
    monkeypatch.setattr(pm, "wait_http_ready", lambda *a, **k: True)
    monkeypatch.setattr(pm, "sync_serena_project_config",
                        lambda project: "serena project.yml: no changes")
    monkeypatch.setattr(mgr, "_start_project_gateways", lambda project, mcp_target=None: None)
    project = make_cfg()["projects"][0]
    result = mgr.start_project(make_cfg(), project)
    assert result == {"serena": True, "mcpo": True, "hub": True}
    assert "error" not in result
    # lights are driven by OK flags (actual HTTP readiness), not liveness
    st = mgr.status()
    entry = st["projects"]["p1"]
    assert entry["serena_ok"] is True and entry["mcpo_ok"] is True
