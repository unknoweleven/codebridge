"""Cloudflare Tunnel (cloudflared) control-plane client — stdlib only.

The app manages a REMOTELY-MANAGED tunnel entirely through the Cloudflare
API: no browser, no `cloudflared login`, no cert.pem. The user supplies
exactly two things — an API token (permissions: Account → Cloudflare
Tunnel → Edit, Zone → DNS → Edit) and a domain hosted in Cloudflare:

    GET  /user/tokens/verify                    token is live
    GET  /accounts                              account id
    GET  /zones?name=<domain>                   zone id
    GET/POST /accounts/{a}/cfd_tunnel           find or create the tunnel
    GET  /accounts/{a}/cfd_tunnel/{t}/token     run token (all a remotely-
                                                managed tunnel needs to run)
    PUT  /accounts/{a}/cfd_tunnel/{t}/configurations   ingress rules
    GET/POST /zones/{z}/dns_records             CNAME <host> -> <t>.cfargotunnel.com

Data plane: one `cloudflared tunnel run --token <t>` process serves ALL
entries (hostname-based ingress), self-heals its edge connections, and
exposes a local /ready probe we use as the honest tunnel lamp.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from . import paths

CF_API = "https://api.cloudflare.com/client/v4"
# Cloudflare DNS-record "already exists" API error codes: re-running setup
# must be idempotent, a raced duplicate record is success, not a failure
DNS_EXISTS_CODES = {81053, 81057, 81058}
TUNNEL_NAME = "codebridge"


class CloudflareError(Exception):
    """API or network failure with the raw error text preserved for the UI."""

    def __init__(self, message: str, errors: list | None = None):
        super().__init__(message)
        self.errors = errors or []

    @property
    def codes(self) -> set[int]:
        return {e.get("code") for e in self.errors if isinstance(e.get("code"), int)}


def request(method: str, path: str, token: str, body: dict | None = None,
            timeout: int = 30):
    """One CF API call; returns the `result` payload or raises CloudflareError
    with the error text the API actually returned (never a bare status)."""
    url = path if path.startswith("http") else CF_API + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            payload = {}
        errors = payload.get("errors") or [{"code": exc.code, "message": exc.reason}]
        raise CloudflareError(_fmt(errors), errors) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # mainland networks: api.cloudflare.com reachability is part of the
        # honest diagnostics, so the raw failure text goes to the UI
        raise CloudflareError(f"网络错误访问 api.cloudflare.com: {exc}") from None
    if not payload.get("success"):
        errors = payload.get("errors") or []
        raise CloudflareError(_fmt(errors) or "cloudflare api error", errors)
    return payload.get("result")


def _fmt(errors: list) -> str:
    return "; ".join(
        f"{e.get('code')}: {e.get('message')}" for e in errors if isinstance(e, dict)
    )


def verify_token(token: str) -> None:
    result = request("GET", "/user/tokens/verify", token)
    if (result or {}).get("status") != "active":
        raise CloudflareError(f"API token 状态异常: {(result or {}).get('status')!r}")


def list_accounts(token: str) -> list[dict]:
    return request("GET", "/accounts", token) or []


def get_zone(token: str, domain: str) -> dict | None:
    """The zone hosting `domain`; None when the domain is simply not hosted
    there (an API failure still raises)."""
    zones = request("GET", f"/zones?name={urllib.parse.quote(domain)}", token) or []
    return zones[0] if zones else None


def find_tunnel(token: str, account_id: str, name: str = TUNNEL_NAME) -> dict | None:
    tunnels = request(
        "GET",
        f"/accounts/{account_id}/cfd_tunnel?name={urllib.parse.quote(name)}"
        f"&is_deleted=false",
        token,
    ) or []
    return tunnels[0] if tunnels else None


def create_tunnel(token: str, account_id: str, name: str = TUNNEL_NAME) -> dict:
    return request("POST", f"/accounts/{account_id}/cfd_tunnel", token,
                   {"name": name, "config_src": "cloudflare"})


def find_or_create_tunnel(token: str, account_id: str,
                          name: str = TUNNEL_NAME) -> dict:
    """Idempotent: reuse the existing non-deleted tunnel of this name instead
    of leaking a fresh resource on every sync/restart."""
    return find_tunnel(token, account_id, name) or \
        create_tunnel(token, account_id, name)


def tunnel_run_token(token: str, account_id: str, tunnel_id: str) -> str:
    result = request("GET", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/token",
                     token)
    return (result or "").strip()


def put_ingress(token: str, account_id: str, tunnel_id: str,
                ingress: list[dict]) -> None:
    """Remotely-managed ingress: pushed via API, picked up live by the
    running cloudflared WITHOUT restarting it. The catch-all rule must be
    last — callers get that from generators.cloudflare_ingress()."""
    request("PUT", f"/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations",
            token, {"config": {"ingress": ingress}})


def ensure_dns(token: str, zone_id: str, hostname: str, tunnel_id: str) -> None:
    """CNAME hostname -> <tunnel>.cfargotunnel.com (proxied), idempotent."""
    existing = request(
        "GET",
        f"/zones/{zone_id}/dns_records?type=CNAME&name={urllib.parse.quote(hostname)}",
        token,
    ) or []
    if existing:
        return
    try:
        request("POST", f"/zones/{zone_id}/dns_records", token, {
            "type": "CNAME", "proxied": True,
            "name": hostname, "content": f"{tunnel_id}.cfargotunnel.com",
        })
    except CloudflareError as exc:
        if DNS_EXISTS_CODES & exc.codes:
            return  # raced with another writer: the record exists, done
        raise


def cloudflared_ready(metrics_port: int, timeout: float = 2.0) -> bool:
    """Honest readiness: cloudflared's local metrics endpoint answers
    GET /ready with 200 only once at least one edge connection is up —
    stronger than 'the process is alive' (which proves nothing)."""
    url = f"http://127.0.0.1:{metrics_port}/ready"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def cloudflared_version() -> str:
    binary = paths.bundled("cloudflared.exe" if sys.platform == "win32"
                           else "cloudflared")
    if not (shutil.which(binary) or os.path.exists(binary)):
        return ""
    try:
        result = subprocess.run([binary, "--version"], capture_output=True,
                                text=True, encoding="utf-8", errors="replace",
                                timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return ((result.stdout or "") + (result.stderr or "")).strip()
