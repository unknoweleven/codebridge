"""In-app update: check GitHub releases and apply an incremental patch.

Check:  GET https://api.github.com/repos/<REPO>/releases/latest, compare
        versions, and pick the patch asset named
        CodeBridge-patch-<current>-to-<latest>.zip when it exists.

Apply:  download the patch zip, validate PATCH_META.json (baseline version,
        path safety, hashes of every file about to be replaced), stage the
        new files under <root>/.update_staging/, then hand off to the
        detached update_helper.py which finishes the swap AFTER this process
        exits (files are locked while we run) and relaunches CodeBridge.exe.

`apply_patch(..., spawn_helper=False)` applies directly instead of staging
for the helper - used by tests and by the helper-verification path.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from .version import __version__

REPO = "unknoweleven/codebridge"
ALLOWED_URL_HOSTS = ("github.com", "objects.githubusercontent.com",
                     "release-assets.githubusercontent.com")
STAGING_DIR = ".update_staging"
RUNTIME_PREFIX = "bundled/runtime/"


def parse_version(s: str) -> tuple:
    out = []
    for part in s.strip().lstrip("v").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def safe_relpath(name: str) -> bool:
    """Patch paths must stay inside the install root."""
    if not name or name.startswith("/") or "\\" in name or ":" in name:
        return False
    return ".." not in PurePosixPath(name).parts


def fetch_latest(timeout: float = 10.0) -> dict:
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    req = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    assets = {a["name"]: {"url": a["browser_download_url"], "size": a["size"]}
              for a in data.get("assets") or []}
    return {"tag": data.get("tag_name", ""),
            "version": data.get("tag_name", "").lstrip("v"),
            "url": data.get("html_url", ""),
            "assets": assets}


def check_update(latest: dict | None = None, current: str = __version__) -> dict:
    """`latest` is injectable for tests / offline callers."""
    if latest is None:
        latest = fetch_latest()
    newer = parse_version(latest["version"]) > parse_version(current)
    patch_name = f"CodeBridge-patch-{current}-to-{latest['version']}.zip"
    asset = latest["assets"].get(patch_name) if newer else None
    return {
        "current": current,
        "latest": latest["version"],
        "update_available": newer,
        "patch": ({"name": patch_name, "url": asset["url"], "size": asset["size"]}
                  if asset else None),
        "release_url": latest["url"],
    }


def download(url: str, dest: Path, timeout: float = 300.0) -> Path:
    host = urllib.request.urlparse(url).hostname or ""
    if host not in ALLOWED_URL_HOSTS:
        raise ValueError(f"不允许的下载地址: {host}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=timeout) as resp, \
            open(dest, "wb") as f:
        shutil.copyfileobj(resp, f, 1 << 20)
    return dest


def _validate_meta(meta: dict, current: str) -> None:
    if meta.get("from") != current:
        raise ValueError(
            f"补丁基线版本不匹配: 补丁基于 {meta.get('from')},当前是 {current}")
    for rel in (meta.get("files") or []) + (meta.get("remove") or []):
        if not safe_relpath(rel):
            raise ValueError(f"补丁包含非法路径: {rel}")
    if meta.get("contains_runtime"):
        raise ValueError("此补丁包含 Python 运行时更新,无法在线升级 — "
                         "请到 Release 页面下载完整包")


def apply_patch(zip_path: Path, root: Path, current: str = __version__,
                spawn_helper: bool = True) -> dict:
    """Validate + stage (or directly apply when spawn_helper=False)."""
    root = root.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        meta = json.loads(zf.read("PATCH_META.json").decode("utf-8"))
        _validate_meta(meta, current)

        for rel, old_hash in (meta.get("old_hashes") or {}).items():
            target = root / rel
            if not target.is_file():
                raise ValueError(
                    f"本机缺少待替换文件 {rel} — 安装目录不完整,请下载完整包")
            h = hashlib.sha256()
            with open(target, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != old_hash:
                raise ValueError(
                    f"{rel} 与发布版本不一致(可能被修改)— 为安全起见已中止,"
                    f"请下载完整包覆盖")

        staging = root / STAGING_DIR
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir()
        for rel in meta.get("files") or []:
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(rel))
        # the helper re-reads the meta to know what to move/delete
        (staging / "PATCH_META.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")

    if not spawn_helper:
        _move_into_place(staging, root, meta.get("remove") or [])
        return {"ok": True, "applied": meta["files"],
                "removed": meta.get("remove") or [], "staging": ""}
    return {"ok": True, "staging": str(staging),
            "files": meta["files"], "removed": meta.get("remove") or []}


def _move_into_place(staging: Path, root: Path, remove: list[str]) -> None:
    """Swap staged files into the install tree. Used directly in tests; the
    real flow runs this logic from packaging/update_helper.py AFTER the app
    has exited (Windows keeps data files locked while we run)."""
    import os
    import time
    failures: list[str] = []
    for p in sorted(staging.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(staging)
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(5):
            try:
                os.replace(p, target)
                break
            except PermissionError:
                if attempt == 4:
                    failures.append(str(rel))
                else:
                    time.sleep(1.0)
    for rel in remove:
        target = root / rel
        try:
            target.unlink(missing_ok=True)
        except PermissionError:
            failures.append(str(rel))
    shutil.rmtree(staging, ignore_errors=True)
    if failures:
        raise RuntimeError("以下文件被占用,未能替换: " + ", ".join(failures))
