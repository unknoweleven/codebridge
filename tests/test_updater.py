"""Incremental update pipeline: manifest/patch generation, meta validation,
patch application, and the /api/update endpoints.

The apply flow is exercised in direct mode (spawn_helper=False, files move
immediately). The real frozen flow stages + spawns update_helper.py, which
runs after process exit and cannot be exercised in tests.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import updater


# "packaging" collides with the PyPI package of the same name - load our
# build tooling by explicit path instead of a normal import
def _load_make_patch():
    here = Path(__file__).resolve().parent.parent / "packaging" / "make_patch.py"
    spec = importlib.util.spec_from_file_location("cb_make_patch", here)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["cb_make_patch"] = mod
    spec.loader.exec_module(mod)
    return mod


mp = _load_make_patch()
build_manifest = mp.build_manifest
build_patch = mp.build_patch
safe_relpath = mp.safe_relpath


# ---------------------------------------------------------------- helpers
def make_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_patch_zip(dist: Path, prev_manifest: dict, from_v: str, to_v: str,
                    out: Path) -> dict:
    return build_patch(dist, prev_manifest, from_v, to_v, out)


# ------------------------------------------------------------- versioning
def test_parse_version():
    assert updater.parse_version("0.6.40") > updater.parse_version("0.6.39")
    assert updater.parse_version("v0.10.0") > updater.parse_version("v0.9.9")
    assert updater.parse_version("0.6.39") == updater.parse_version("0.6.39")


def test_safe_relpath():
    assert safe_relpath("app/version.py")
    assert safe_relpath("_internal/web/index.html")
    assert not safe_relpath("../evil")
    assert not safe_relpath("a/../../evil")
    assert not safe_relpath("/abs")
    assert not safe_relpath("C:\\\\win")
    assert not safe_relpath("")


# ------------------------------------------------- manifest / patch build
def test_manifest_and_patch_roundtrip(tmp_path):
    v1 = tmp_path / "v1"
    make_tree(v1, {
        "app/version.py": b'__version__ = "0.6.39"',
        "app/main.py": b"print('hi')",
        "_internal/web/index.html": b"<html>v1</html>",
        "bundled/runtime/python.exe": b"MZ...",
        "removed_later.txt": b"bye",
    })
    m1 = build_manifest(v1, "0.6.39")
    assert m1["files"]["app/version.py"] == sha(b'__version__ = "0.6.39"')

    v2 = tmp_path / "v2"
    make_tree(v2, {
        "app/version.py": b'__version__ = "0.6.40"',
        "app/main.py": b"print('hi')",          # unchanged -> not in patch
        "_internal/web/index.html": b"<html>v2</html>",
        "bundled/runtime/python.exe": b"MZ...new",   # runtime churn
        "app/new.py": b"new file",
    })
    out = tmp_path / "patch.zip"
    meta = build_patch_zip(v2, m1, "0.6.39", "0.6.40", out)

    assert set(meta["files"]) == {"app/version.py", "_internal/web/index.html",
                                  "bundled/runtime/python.exe", "app/new.py"}
    assert meta["remove"] == ["removed_later.txt"]
    assert meta["old_hashes"]["app/version.py"] == sha(b'__version__ = "0.6.39"')
    assert meta["contains_runtime"] is True
    assert "app/main.py" not in meta["old_hashes"]

    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        assert "PATCH_META.json" in names
        assert "app/new.py" in names
        assert json.loads(zf.read("PATCH_META.json"))["to"] == "0.6.40"


def test_patch_no_runtime_flag(tmp_path):
    v1 = tmp_path / "v1"
    make_tree(v1, {"app/a.py": b"1"})
    v2 = tmp_path / "v2"
    make_tree(v2, {"app/a.py": b"2"})
    meta = build_patch_zip(v2, build_manifest(v1, "1"), "1", "2",
                           tmp_path / "p.zip")
    assert meta["contains_runtime"] is False


# ------------------------------------------------------------ apply patch
def _write_zip_from_meta_tree(tmp_path: Path, dist: Path, meta: dict) -> Path:
    out = tmp_path / "apply.zip"
    with zipfile.ZipFile(out, "w") as zf:
        for rel in meta["files"]:
            zf.write(dist / rel, rel)
        zf.writestr("PATCH_META.json", json.dumps(meta))
    return out


def test_apply_direct_replaces_adds_removes(tmp_path):
    # installed tree = v1
    root = tmp_path / "root"
    make_tree(root, {
        "app/version.py": b'__version__ = "0.6.39"',
        "app/old.py": b"stale",
    })
    # new tree = v2
    dist = tmp_path / "dist"
    make_tree(dist, {
        "app/version.py": b'__version__ = "0.6.40"',
        "app/new.py": b"fresh",
    })
    prev = {"files": {"app/version.py": sha(b'__version__ = "0.6.39"'),
                      "app/old.py": sha(b"stale")}}
    meta = build_patch_zip(dist, prev, "0.6.39", "0.6.40", tmp_path / "p.zip")
    zip_path = _write_zip_from_meta_tree(tmp_path, dist, meta)

    res = updater.apply_patch(zip_path, root, current="0.6.39",
                              spawn_helper=False)
    assert res["ok"] is True
    assert (root / "app/version.py").read_bytes() == b'__version__ = "0.6.40"'
    assert (root / "app/new.py").read_bytes() == b"fresh"
    assert not (root / "app/old.py").exists()
    assert not (root / updater.STAGING_DIR).exists()


def test_apply_rejects_wrong_baseline(tmp_path):
    root = tmp_path / "root"
    make_tree(root, {"app/a.py": b"x"})
    dist = tmp_path / "dist"
    make_tree(dist, {"app/a.py": b"y"})
    meta = build_patch_zip(dist, {"files": {"app/a.py": sha(b"x")}},
                           "0.6.39", "0.6.40", tmp_path / "p.zip")
    zip_path = _write_zip_from_meta_tree(tmp_path, dist, meta)
    with pytest.raises(ValueError, match="基线"):
        updater.apply_patch(zip_path, root, current="0.6.38",
                            spawn_helper=False)


def test_apply_rejects_modified_local_file(tmp_path):
    root = tmp_path / "root"
    make_tree(root, {"app/a.py": b"locally modified"})
    dist = tmp_path / "dist"
    make_tree(dist, {"app/a.py": b"y"})
    meta = build_patch_zip(dist, {"files": {"app/a.py": sha(b"original")}},
                           "0.6.39", "0.6.40", tmp_path / "p.zip")
    zip_path = _write_zip_from_meta_tree(tmp_path, dist, meta)
    with pytest.raises(ValueError, match="不一致"):
        updater.apply_patch(zip_path, root, current="0.6.39",
                            spawn_helper=False)


def test_apply_rejects_missing_local_file(tmp_path):
    root = tmp_path / "root"   # empty install -> expected file absent
    dist = tmp_path / "dist"
    make_tree(dist, {"app/a.py": b"y"})
    meta = build_patch_zip(dist, {"files": {"app/a.py": sha(b"original")}},
                           "0.6.39", "0.6.40", tmp_path / "p.zip")
    zip_path = _write_zip_from_meta_tree(tmp_path, dist, meta)
    with pytest.raises(ValueError, match="不完整"):
        updater.apply_patch(zip_path, root, current="0.6.39",
                            spawn_helper=False)


def test_apply_rejects_runtime_patch(tmp_path):
    root = tmp_path / "root"
    make_tree(root, {"bundled/runtime/python.exe": b"old"})
    dist = tmp_path / "dist"
    make_tree(dist, {"bundled/runtime/python.exe": b"new"})
    prev = {"files": {"bundled/runtime/python.exe": sha(b"old")}}
    build_patch_zip(dist, prev, "0.6.39", "0.6.40", tmp_path / "p.zip")
    with zipfile.ZipFile(tmp_path / "p.zip") as zf:
        meta = json.loads(zf.read("PATCH_META.json"))
    # force the flag through even though make_patch sets it (defense in depth
    # against a hand-crafted patch)
    meta["contains_runtime"] = True
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for rel in meta["files"]:
            zf.write(dist / rel, rel)
        zf.writestr("PATCH_META.json", json.dumps(meta))
    with pytest.raises(ValueError, match="运行时"):
        updater.apply_patch(zip_path, root, current="0.6.39",
                            spawn_helper=False)


def test_apply_rejects_path_traversal(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    meta = {"from": "0.6.39", "to": "0.6.40", "files": ["../../evil.txt"],
            "old_hashes": {}, "remove": [], "contains_runtime": False}
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("PATCH_META.json", json.dumps(meta))
        zf.writestr("../../evil.txt", b"boom")
    with pytest.raises(ValueError, match="非法路径"):
        updater.apply_patch(zip_path, root, current="0.6.39",
                            spawn_helper=False)


# ------------------------------------------------------------ check logic
def test_check_update_with_patch():
    latest = {"version": "0.6.40", "url": "http://x", "assets": {
        "CodeBridge-patch-0.6.39-to-0.6.40.zip":
            {"url": "http://x/patch.zip", "size": 123}}}
    d = updater.check_update(latest, current="0.6.39")
    assert d["update_available"] is True
    assert d["patch"]["url"] == "http://x/patch.zip"
    assert d["patch"]["size"] == 123


def test_check_update_without_patch_asset():
    latest = {"version": "0.6.40", "url": "http://x", "assets": {}}
    d = updater.check_update(latest, current="0.6.39")
    assert d["update_available"] is True
    assert d["patch"] is None


def test_check_update_already_latest():
    latest = {"version": "0.6.39", "url": "http://x", "assets": {}}
    d = updater.check_update(latest, current="0.6.39")
    assert d["update_available"] is False
    assert d["patch"] is None


# -------------------------------------------------------------- API layer
@pytest.fixture
def client(monkeypatch, tmp_path):
    import app.config_store as cs
    import app.gateway as gw
    from app.api import build_router
    from app.config_store import ConfigStore
    from app.main import create_app
    from app.process_manager import ProcessManager
    monkeypatch.setattr(cs, "CONFIG_FILE", tmp_path / "config.yaml")
    monkeypatch.setattr(gw, "DB_PATH", tmp_path / "access.db")
    store = ConfigStore()
    manager = ProcessManager.__new__(ProcessManager)
    # create_app registers atexit(shutdown); give the bare instance a no-op
    # lock + stop_all so that never touches real attributes
    import threading
    manager._lock = threading.Lock()
    manager.stop_all = lambda: None
    app = create_app(store, manager)
    return TestClient(app)


def test_api_update_check_ok(client, monkeypatch):
    monkeypatch.setattr(updater, "fetch_latest", lambda: {
        "version": "0.6.99", "url": "http://r", "assets": {
            f"CodeBridge-patch-{updater.__version__}-to-0.6.99.zip":
                {"url": "http://r/p.zip", "size": 1}}})
    r = client.get("/api/update/check")
    assert r.status_code == 200
    body = r.json()
    assert body["latest"] == "0.6.99"
    assert body["current"] == updater.__version__
    assert body["patch"]["url"] == "http://r/p.zip"


def test_api_update_check_network_failure_is_actionable(client, monkeypatch):
    def boom():
        raise OSError("connection refused")
    monkeypatch.setattr(updater, "fetch_latest", boom)
    r = client.get("/api/update/check")
    assert r.status_code == 502
    assert "GitHub" in r.json()["detail"]


def test_api_update_apply_requires_frozen(client):
    r = client.post("/api/update/apply", json={"url": "https://github.com/x/p.zip"})
    assert r.status_code == 400
    assert "打包版" in r.json()["detail"]
