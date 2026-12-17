from __future__ import annotations

import re
import subprocess
import urllib.parse
import sys

from . import paths
from .config_store import CONFIG_FILE

FRONTEND_ENDPOINT_RE = re.compile(r'frontendEndpoints:"([^"]+)"')
URL_RE = re.compile(r"https://[^\s:,\"']+")
ZROK_HOST_RE = re.compile(r"\b([a-zA-Z0-9][a-zA-Z0-9.-]*\.(?:shares\.)?zrok\.io)\b")


def _is_bare_frontend(url: str) -> bool:
    """A share frontend endpoint is scheme://host[/] with NO path/query.
    Access-log lines from the tunnel carry full request URLs (e.g. the
    OAuth /authorize round-trip with client redirect_uris inside) -- those
    must never be mistaken for the share URL."""
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return False
    return parts.path in ("", "/") and not parts.query and not parts.fragment


def parse_share_url(text: str) -> str:
    match = FRONTEND_ENDPOINT_RE.search(text)
    if match:
        return match.group(1)
    for line in reversed(text.splitlines()):
        if "frontend" in line.lower() or "share" in line.lower() or "url" in line.lower():
            match = URL_RE.search(line)
            if match and _is_bare_frontend(match.group(0)):
                return match.group(0)
            match = ZROK_HOST_RE.search(line)
            if match:
                return f"https://{match.group(1)}"
    return ""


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
