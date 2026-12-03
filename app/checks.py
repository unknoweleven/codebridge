from __future__ import annotations

import shutil
import socket
from pathlib import Path

from . import paths


def _tool_available(exe_name: str, path_check_names: list[str]) -> bool:
    if Path(paths.bundled(exe_name)).is_file():
        return True
    return any(shutil.which(n) for n in path_check_names)


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def run_checks(cfg: dict) -> dict:
    if paths.is_windows():
        uv = _tool_available("uv.exe", ["uv"])
        frpc = _tool_available("frpc.exe", ["frpc"])
    else:
        uv = _tool_available("uv", ["uv", "uvx"])
        frpc = _tool_available("frpc", ["frpc"])
    ports = {
        name: {
            "port": cfg["ports"][name],
            "free": port_free(cfg["ports"][name]),
        }
        for name in ("serena", "mcpo", "app")
    }
    return {"uv": uv, "frpc": frpc, "ports": ports, "project": cfg.get("active_project", "")}
