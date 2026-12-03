from __future__ import annotations

import platform
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

from . import paths
from .config_store import ConfigStore
from .process_manager import ProcessManager
from .version import __version__

ERROR_PATTERN = re.compile(r"error|traceback|critical|exception|failed", re.IGNORECASE)


def _probe(url: str, timeout: float = 3.0) -> dict:
    t0 = time.time()
    try:
        urllib.request.urlopen(url, timeout=timeout)
        return {"ok": True, "ms": int((time.time() - t0) * 1000)}
    except urllib.error.HTTPError:
        return {"ok": True, "ms": int((time.time() - t0) * 1000)}
    except Exception as exc:
        return {"ok": False, "ms": int((time.time() - t0) * 1000), "error": str(exc)}


def _tool_version(cmd: list[str]) -> str:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                                encoding="utf-8", errors="replace")
        return (result.stdout or result.stderr or "").strip().splitlines()[0] if result.returncode == 0 else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "not found"


def _recent_errors(limit: int = 10) -> list[str]:
    errors: list[str] = []
    log_dir = paths.log_dir()
    for name in ("serena", "mcpo", "frpc"):
        path = log_dir / f"{name}.log"
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
        except OSError:
            continue
        hits = [f"{name}: {line.strip()}" for line in lines if ERROR_PATTERN.search(line)]
        errors.extend(hits[-limit:])
    return errors[-limit:]


def _config_warnings(cfg: dict) -> list[str]:
    warnings: list[str] = []
    frp = cfg["frp"]
    if frp.get("enabled"):
        if not frp.get("server_addr"):
            warnings.append("frp enabled but server_addr is empty")
        if frp.get("use_stcp") and not frp.get("secret_key"):
            warnings.append("stcp enabled but secret_key is empty")
        if not frp.get("use_stcp") and not frp.get("remote_port"):
            warnings.append("tcp mode but remote_port is 0")
    if not cfg.get("api_key"):
        warnings.append("api_key is empty: anyone who can reach the gateway can use it")
    if not cfg.get("ui_password"):
        warnings.append("ui_password is empty: config UI has no login")
    return warnings


def collect(store: ConfigStore, manager: ProcessManager) -> dict:
    cfg = store.load()
    ports = cfg["ports"]

    if paths.is_windows():
        uv_exe, frpc_exe = paths.bundled("uv.exe"), paths.bundled("frpc.exe")
    else:
        uv_exe, frpc_exe = paths.bundled("uv"), paths.bundled("frpc")
    uv_version = _tool_version([uv_exe, "--version"])
    frpc_version = _tool_version([frpc_exe, "--version"]) if "frpc" in frpc_exe else "not found"

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "environment": {
            "codebridge": __version__,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "tools": {"uv": uv_version, "frpc": frpc_version},
        "processes": manager.status(),
        "health": {
            "serena": _probe(f"http://127.0.0.1:{ports['serena']}/mcp"),
            "mcpo": _probe(f"http://127.0.0.1:{ports.get('mcpo_internal', 8124)}/docs"),
            "gateway_port_open": _probe(f"http://127.0.0.1:{ports['mcpo']}/", timeout=1.0),
        },
        "config_warnings": _config_warnings(cfg),
        "recent_errors": _recent_errors(),
    }
