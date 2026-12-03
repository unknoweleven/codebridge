from __future__ import annotations

import platform
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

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
    if log_dir.exists():
        for path in sorted(log_dir.glob("*.log")):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]
            except OSError:
                continue
            hits = [f"{path.stem}: {line.strip()}" for line in lines if ERROR_PATTERN.search(line)]
            errors.extend(hits[-limit:])
    return errors[-limit:]


def _config_warnings(cfg: dict) -> list[str]:
    warnings: list[str] = []
    frp = cfg["frp"]
    zrok = cfg["zrok"]
    if frp.get("enabled") and zrok.get("enabled"):
        warnings.append("frp and zrok are both enabled; only one tunnel provider can be active")
    if frp.get("enabled"):
        if not frp.get("server_addr"):
            warnings.append("frp enabled but server_addr is empty")
        if not frp.get("token"):
            warnings.append("frp token is empty: anyone who can reach frps ports can connect")
    elif zrok.get("enabled"):
        if not zrok.get("api_token"):
            warnings.append("zrok enabled but api_token is empty (only OK if the environment was enabled manually)")
    else:
        warnings.append("no tunnel enabled: agents outside this machine cannot connect")
    if not cfg["security"].get("ui_password"):
        warnings.append("ui_password is empty: config UI has no login")
    for proj in cfg["projects"]:
        if proj.get("enabled", True) and not proj.get("api_key"):
            warnings.append(f"{proj['name']}: api_key is empty, gateway is open to anyone who can reach it")
    return warnings


def collect(store: ConfigStore, manager: ProcessManager) -> dict:
    cfg = store.load()

    if paths.is_windows():
        uv_exe = paths.bundled("uv.exe")
        frpc_exe = paths.bundled("frpc.exe")
        zrok_exe = paths.bundled("zrok2.exe")
    else:
        uv_exe = paths.bundled("uv")
        frpc_exe = paths.bundled("frpc")
        zrok_exe = paths.bundled("zrok2")
    uv_version = _tool_version([uv_exe, "--version"])
    frpc_version = _tool_version([frpc_exe, "--version"]) if Path(frpc_exe).exists() else "not found"
    zrok_version = _tool_version([str(zrok_exe), "--version"]) if Path(zrok_exe).exists() else "not found"

    projects_health = {}
    for proj in cfg["projects"]:
        ports = proj["ports"]
        projects_health[proj["name"]] = {
            "serena": _probe(f"http://127.0.0.1:{ports['serena']}/mcp"),
            "mcpo": _probe(f"http://127.0.0.1:{ports['mcpo_internal']}/docs"),
            "gateway_mcp": _probe(f"http://127.0.0.1:{ports['gw_mcp']}/", timeout=1.0),
            "gateway_rest": _probe(f"http://127.0.0.1:{ports['gw_rest']}/", timeout=1.0),
        }

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "environment": {
            "codebridge": __version__,
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        },
        "tools": {"uv": uv_version, "frpc": frpc_version, "zrok2": zrok_version},
        "processes": manager.status(),
        "projects_health": projects_health,
        "config_warnings": _config_warnings(cfg),
        "recent_errors": _recent_errors(),
    }
