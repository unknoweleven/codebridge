"""Tests for packaging/entry_runner.py (the portable console-script launcher).

The module is a plain script, so we load it by file path.
"""
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "entry_runner", REPO / "packaging" / "entry_runner.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pth_files_are_executed(tmp_path, monkeypatch):
    # regression: pywin32 needs its .pth executed; a bare sys.path.insert
    # silently skips .pth files and broke `import pywintypes` on Windows
    mod = _load_module()
    pkg = tmp_path / "tool_pkg"
    marker = tmp_path / "win32_extra"
    pkg.mkdir()
    marker.mkdir()
    (pkg / "zz_cb_test.pth").write_text(f"{marker}\n", encoding="utf-8")

    monkeypatch.setattr(sys, "path", [p for p in sys.path])
    mod.prepare_pkg_path(str(pkg))
    assert str(pkg) in sys.path
    assert str(marker) in sys.path  # .pth WAS processed


def test_bare_insert_would_not_process_pth(tmp_path, monkeypatch):
    # documents the difference: plain sys.path.insert does NOT run .pth files
    pkg = tmp_path / "tool_pkg"
    marker = tmp_path / "win32_extra"
    pkg.mkdir()
    marker.mkdir()
    (pkg / "zz_cb_test.pth").write_text(f"{marker}\n", encoding="utf-8")

    monkeypatch.setattr(sys, "path", [p for p in sys.path])
    sys.path.insert(0, str(pkg))
    assert str(marker) not in sys.path


def test_pywin32_dll_dir_guard(tmp_path, monkeypatch):
    # must not crash when pywin32_system32 is absent (and when present on
    # non-Windows, add_dll_directory is simply not called)
    mod = _load_module()
    pkg = tmp_path / "tool_pkg"
    pkg.mkdir()
    monkeypatch.setattr(sys, "path", [p for p in sys.path])
    mod.prepare_pkg_path(str(pkg))  # no pywin32_system32 dir -> no-op, no crash
    assert str(pkg) in sys.path


def test_main_missing_script_message(tmp_path, capsys):
    mod = _load_module()
    # point main() at an empty pkg tree via a fake layout next to the module
    import types

    fake = types.ModuleType("entry_runner_fake")
    fake.__file__ = str(tmp_path / "entry_runner.py")
    spec = importlib.util.spec_from_file_location(
        "entry_runner_fake", REPO / "packaging" / "entry_runner.py"
    )
    fake = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake)
    import pytest

    with pytest.raises(SystemExit) as ei:
        fake.main(["entry_runner.py", "serena"])
    assert "no console script 'serena'" in str(ei.value)
