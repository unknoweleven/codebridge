from __future__ import annotations

import subprocess
import sys

from . import paths
from .config_store import CONFIG_FILE


def frpc_status(cfg: dict) -> dict:
    frpc = paths.bundled("frpc.exe" if sys.platform == "win32" else "frpc")
    toml = CONFIG_FILE.parent / "frpc.toml"
    if not toml.exists():
        return {"ok": False, "running": False, "output": "frpc.toml not generated yet"}
    try:
        result = subprocess.run(
            [frpc, "status", "-c", str(toml)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "running": False, "output": f"{type(exc).__name__}: {exc}"}
    output = (result.stdout or "") + (result.stderr or "")
    return {
        "ok": result.returncode == 0,
        "running": "running" in output.lower(),
        "output": output.strip(),
    }
