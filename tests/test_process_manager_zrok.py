"""Regression: stopping a project / all processes must also stop zrok share
processes (previously they leaked as orphaned zrok2 processes)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.process_manager import ProcessManager  # noqa: E402


class FakeProc:
    def __init__(self) -> None:
        self.stopped = False

    def is_running(self) -> bool:
        return not self.stopped

    def stop(self) -> None:
        self.stopped = True


def make_manager() -> tuple[ProcessManager, dict[str, FakeProc]]:
    manager = ProcessManager()
    procs = {
        "p1:serena": FakeProc(),
        "p1:mcpo": FakeProc(),
        "p1:zrok_mcp": FakeProc(),
        "p1:zrok_rest": FakeProc(),
    }
    manager._procs.update(procs)
    manager._zrok_keys = ["p1:zrok_mcp", "p1:zrok_rest"]
    return manager, procs


def test_stop_all_stops_zrok_shares():
    manager, procs = make_manager()
    manager.stop_all()
    assert procs["p1:zrok_mcp"].stopped
    assert procs["p1:zrok_rest"].stopped
    assert "p1:zrok_mcp" not in manager._procs
    assert manager._zrok_keys == []


def test_stop_project_leaves_zrok_shares_alive():
    # shares belong to _sync_tunnel's signature-diffed lifecycle, NOT to the
    # per-project start/stop cycle: killing them here meant every click on
    # 启动 murdered the shares the boot-time sync had just started, so the
    # public URLs never resolved. Project deletion/disable still rebuilds the
    # share set via the changed zrok signature.
    manager, procs = make_manager()
    manager.stop_project("p1")
    assert not procs["p1:zrok_mcp"].stopped
    assert not procs["p1:zrok_rest"].stopped
    assert manager._zrok_keys == ["p1:zrok_mcp", "p1:zrok_rest"]
