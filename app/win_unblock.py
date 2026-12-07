"""Remove Windows Mark-of-the-Web (Zone.Identifier ADS) from the app folder.

Zips downloaded from the internet (e.g. a GitHub Release) mark every extracted
file as "from the internet". clr_loader then fails to load Python.Runtime.dll
with 'Failed to resolve Python.Runtime.Loader.Initialize' — the classic
pywebview+PyInstaller breakage (r0x0r/pywebview#1215). We clear the marker
from our own install tree once at startup so the GUI can initialize.
"""
from __future__ import annotations

import os
import sys

ZONE_ADS_SUFFIX = ":Zone.Identifier"


def has_mark(path: str) -> bool:
    try:
        with open(path + ZONE_ADS_SUFFIX, "rb"):
            return True
    except OSError:
        return False


def unblock_tree(root: str) -> int:
    """Delete the Zone.Identifier stream on every file under root.
    On non-NTFS systems this is a no-op (open/remove just fail)."""
    removed = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            try:
                os.remove(os.path.join(dirpath, name) + ZONE_ADS_SUFFIX)
                removed += 1
            except OSError:
                pass
    return removed


def self_unblock() -> None:
    """Unblock our own install tree (frozen Windows builds only)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    root = os.path.dirname(os.path.abspath(sys.executable))
    # fast path: if the exe itself carries no mark, nothing in the tree does
    if not has_mark(sys.executable):
        return
    try:
        unblock_tree(root)
    except Exception:
        pass  # never block startup over housekeeping
