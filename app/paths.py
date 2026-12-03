from __future__ import annotations

import sys
from pathlib import Path


def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS"))
    return base_dir()


def bundled(name: str) -> str:
    path = base_dir() / "bundled" / name
    return str(path) if path.exists() else name


def log_dir() -> Path:
    path = base_dir() / "logs"
    path.mkdir(exist_ok=True)
    return path


def is_windows() -> bool:
    return sys.platform == "win32"
