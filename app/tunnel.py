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
# the official endpoint-announcement line zrok prints when a share goes live
ANNOUNCE_RE = re.compile(r"access your zrok share", re.I)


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
        stripped = line.strip()
        # plain-text (non-JSON) zrok output prints the endpoints on their own
        # lines right after the announcement line - a line that IS a bare URL
        # or a bare *.zrok.io host is a frontend endpoint, nothing else in a
        # share log starts a line that way
        if stripped.startswith("https://"):
            match = URL_RE.search(line)
            if match and _is_bare_frontend(match.group(0)):
                return match.group(0)
            continue
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*\.(?:shares\.)?zrok\.io",
                        stripped):
            return f"https://{stripped}"
        low = line.lower()
        if not ("frontend" in low or "share" in low or "url" in low):
            continue
        if ANNOUNCE_RE.search(line):
            # the official "access your zrok share at the following endpoints"
            # line: any bare URL here is genuinely the share frontend (also
            # covers self-hosted controllers with custom frontend domains)
            match = URL_RE.search(line)
            if match and _is_bare_frontend(match.group(0)):
                return match.group(0)
            match = ZROK_HOST_RE.search(line)
            if match:
                return f"https://{match.group(1)}"
            continue
        # any OTHER keyword line: only a *.zrok.io frontend host is trusted.
        # Field report (0.6.45): ziti error lines carry "errorType":
        # "*url.Error" (hits the 'url' keyword) and their controller URL
        # 'https://<uuid>.production.netfoundry.io:443/...' was truncated at
        # the port colon into a pathless 'bare' URL - the controller address
        # got adopted as the share URL and overwrote the real one.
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
