"""Detached update finisher, executed by the bundled runtime python.exe
AFTER CodeBridge.exe has exited (Windows locks files while they run).

Usage:
    python.exe update_helper.py <app_pid> <staging_dir> <install_root>

1. Wait for the app process to exit.
2. Move every staged file into place (retry a few times in case a child
   process such as serena/mcpo is still releasing a lock).
3. Delete files listed for removal.
4. Write a result log to <root>/.update.log and remove the staging dir.
5. Relaunch CodeBridge.exe.

The helper NEVER touches bundled/runtime/* - the in-app updater refuses
patches that contain runtime files (the helper itself runs on that runtime).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

LOG = ".update.log"
RETRY = 5


def wait_for_exit(pid: int) -> None:
    if sys.platform != "win32":
        time.sleep(3.0)
        return
    import ctypes
    SYNCHRONIZE = 0x00100000
    INFINITE = 0xFFFFFFFF
    handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return  # already gone
    try:
        ctypes.windll.kernel32.WaitForSingleObject(handle, INFINITE)
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def apply(staging: Path, root: Path, meta: dict) -> list[str]:
    """Move exactly the files listed in PATCH_META (never the meta itself)
    and delete the ones marked for removal."""
    failures: list[str] = []
    for rel_s in meta.get("files") or []:
        p = staging / rel_s
        if not p.is_file():
            failures.append(rel_s + " (missing in staging)")
            continue
        target = root / rel_s
        target.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(RETRY):
            try:
                os.replace(p, target)
                break
            except PermissionError:
                if attempt == RETRY - 1:
                    failures.append(rel_s)
                else:
                    time.sleep(1.0)
    for rel_s in meta.get("remove") or []:
        try:
            (root / rel_s).unlink(missing_ok=True)
        except PermissionError:
            failures.append(rel_s)
    return failures


def main() -> int:
    pid, staging_s, root_s = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    wait_for_exit(pid)
    root = root_s.resolve()
    staging = staging_s.resolve()

    meta: dict = {}
    meta_path = staging / "PATCH_META.json"
    if meta_path.is_file():
        import json
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    failures = apply(staging, root, meta)
    shutil.rmtree(staging, ignore_errors=True)

    exe = root / "CodeBridge.exe"
    log = [f"update -> {meta.get('to', '?')} at {time.strftime('%Y-%m-%d %H:%M:%S')}",
           f"applied {len(meta.get('files') or [])} files, "
           f"removed {len(meta.get('remove') or [])}"]
    if failures:
        log.append("LOCKED (not replaced): " + ", ".join(failures))
    (root / LOG).write_text("\n".join(log) + "\n", encoding="utf-8")

    if exe.is_file() and not failures:
        subprocess.Popen([str(exe)], cwd=str(root),
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
