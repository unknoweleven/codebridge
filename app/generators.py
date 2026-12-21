from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path
from typing import Optional

from . import paths
from .config_store import CONFIG_FILE, DEFAULT_SERENA_CONTEXT, slugify


def uv_prefix() -> list[str]:
    exe = "uv.exe" if sys.platform == "win32" else "uv"
    return [paths.bundled(exe), "tool", "run"]


def runtime_python() -> Optional[str]:
    """Path to the bundled portable Python interpreter, or None when absent
    (dev checkout / fallback to uv). The interpreter plus pip --target package
    trees are fully relocatable; a venv is NOT (its pyvenv.cfg and exe
    launchers embed the build machine's absolute paths, so serena.exe died
    instantly with code=1 on other machines)."""
    exe = "python.exe" if sys.platform == "win32" else "bin/python"
    p = Path(paths.bundled("runtime")) / exe
    return str(p) if p.exists() else None


def _portable_prefix(tool: str) -> Optional[list[str]]:
    py = runtime_python()
    if (
        py
        and Path(paths.bundled("entry_runner.py")).exists()
        and Path(paths.bundled(f"{tool}_pkg")).is_dir()
    ):
        return [py, paths.bundled("entry_runner.py"), tool]
    return None


def serena_portable_prefix() -> Optional[list[str]]:
    return _portable_prefix("serena")


def mcpo_portable_prefix() -> Optional[list[str]]:
    return _portable_prefix("mcpo")


def serena_command(project: dict) -> list[str]:
    ports = project["ports"]
    args = [
        "start-mcp-server",
        "--context",
        project.get("serena_context") or DEFAULT_SERENA_CONTEXT,
        "--agent-interface",
        "tools",
        "--transport",
        "streamable-http",
        "--port",
        str(ports["serena"]),
        "--project",
        project["path"],
    ]
    prefix = serena_portable_prefix()
    if prefix:
        # pre-installed portable runtime: first launch needs NO network at all
        return [*prefix, *args]
    cmd = [
        *uv_prefix(),
        "--from",
        "git+https://github.com/oraios/serena",
        "serena",
        *args,
    ]
    for mode in (project.get("serena_mode") or "").replace("；", ",").split(","):
        mode = mode.strip()
        if mode:
            cmd += ["--mode", mode]
    timeout = project.get("serena_tool_timeout")
    if timeout:
        cmd += ["--tool-timeout", str(float(timeout))]
    level = (project.get("serena_log_level") or "").strip().upper()
    if level:
        cmd += ["--log-level", level]
    cmd += [
        "--enable-web-dashboard",
        "true" if project.get("serena_dashboard") else "false",
        # a headless service must never pop a browser window
        "--open-web-dashboard",
        "false",
    ]
    return cmd


def uv_env(cfg: dict) -> dict:
    """Env vars for uv-launched processes (serena, mcpo): route package
    downloads through the configured PyPI mirror. pypi.org TLS is often
    reset on mainland networks, which made first serena launch fail with
    'tls handshake eof' and retry forever."""
    mirror = (cfg.get("pypi_mirror") or "").strip()
    return {"UV_DEFAULT_INDEX": mirror} if mirror else {}


def mcpo_command(project: dict, upstream_port: Optional[int] = None) -> list[str]:
    ports = project["ports"]
    upstream = upstream_port or ports["serena"]
    args = [
        "--port",
        str(ports["mcpo_internal"]),
        "--server-type",
        "streamable_http",
    ]
    if project.get("api_key"):
        args += ["--api-key", project["api_key"]]
    args += ["--", f"http://127.0.0.1:{upstream}/mcp"]
    prefix = mcpo_portable_prefix()
    if prefix:
        return [*prefix, *args]
    return [*uv_prefix(), "mcpo", *args]


def frpc_command(cfg: dict) -> list[str]:
    frpc = paths.bundled("frpc.exe" if sys.platform == "win32" else "frpc")
    return [frpc, "-c", str(CONFIG_FILE.parent / "frpc.toml")]


def tunnel_provider(cfg: dict) -> str | None:
    if cfg["frp"].get("enabled"):
        return "frp"
    if cfg["zrok"].get("enabled"):
        return "zrok"
    if (cfg.get("cloudflare") or {}).get("enabled"):
        return "cloudflare"
    return None


def zrok_binary() -> str:
    return paths.bundled("zrok2.exe" if sys.platform == "win32" else "zrok2")


# --- entry pool (v0.6.37): shares/proxies follow ENTRIES, not projects ------
# A migrated entry keeps the legacy share/proxy name (cb-<slug>-<kind>) so the
# public URL of an adopted project is byte-identical after the upgrade.

def zrok_share_name(cfg: dict, entry: dict, kind: str) -> str:
    return f"cb-{slugify(entry['name'])}-{kind}"


def zrok_share_command(cfg: dict, entry: dict, kind: str) -> list[str]:
    port_key = "front_mcp" if kind == "mcp" else "front_rest"
    cmd = [
        str(zrok_binary()),
        "share",
        "public",
        "--headless",
        f"http://127.0.0.1:{entry['ports'][port_key]}",
    ]
    if cfg["zrok"].get("unique_names"):
        cmd += ["-n", f"public:{zrok_share_name(cfg, entry, kind)}"]
    return cmd


def zrok_signature(cfg: dict) -> str:
    """Per-entry share plan signature: adding/removing one entry changes only
    that entry's share (the manager reconciles per-key), never the others.
    The api_token is part of the signature so saving a rotated token re-syncs
    the tunnel - previously a token-only change changed nothing, so the stale
    ~/.zrok2 environment kept answering 401 forever (field report 0.6.42)."""
    z = cfg["zrok"]
    parts = [
        "enabled" if z.get("enabled") else "off",
        z.get("api_endpoint", ""),
        z.get("api_token", ""),
        "named" if z.get("unique_names") else "ephemeral",
    ]
    for e in cfg.get("entries") or []:
        if e.get("enabled", True):
            ports = e["ports"]
            parts.append(f"{e['name']}:{ports['front_mcp']}:{ports['front_rest']}")
    return "|".join(parts)


# ---------------------------------------------------------------------------
# Cloudflare Tunnel (third provider): one cloudflared process for ALL
# entries, hostname-based ingress, PUBLIC URL KNOWN AT CONFIG TIME (no log
# parsing, no tunnel_pending guessing). See app/cloudflare.py for the API.
# ---------------------------------------------------------------------------

def cloudflare_binary() -> str:
    return paths.bundled("cloudflared.exe" if sys.platform == "win32"
                         else "cloudflared")


def cloudflare_hostname(entry_name: str, kind: str, domain: str) -> str:
    """Deterministic public host: <slug>-<kind>.<domain>. The URL is decided
    by the ingress config itself, which is the whole point over zrok.
    DNS labels must be lowercase [a-z0-9-]: slugify keeps case/underscores
    (fine for zrok share names, ILLEGAL in a CNAME), so sanitize here."""
    slug = slugify(entry_name).lower().replace("_", "-")
    slug = re.sub(r"[^a-z0-9-]", "", slug).strip("-") or "entry"
    return f"{slug}-{kind}.{domain.strip().lower()}"


def cloudflare_ingress(cfg: dict) -> list[dict]:
    """Ingress rules for PUT .../configurations: two hostnames per enabled
    entry (path routing stays with the local front gateways), then the
    mandatory catch-all LAST (Cloudflare rejects configs without it)."""
    domain = (cfg.get("cloudflare") or {}).get("domain") or ""
    rules: list[dict] = []
    for e in enabled_entries(cfg):
        ports = e["ports"]
        rules.append({
            "hostname": cloudflare_hostname(e["name"], "mcp", domain),
            "service": f"http://127.0.0.1:{ports['front_mcp']}",
        })
        rules.append({
            "hostname": cloudflare_hostname(e["name"], "rest", domain),
            "service": f"http://127.0.0.1:{ports['front_rest']}",
        })
    rules.append({"service": "http_status:404"})
    return rules


def cloudflare_signature(cfg: dict) -> str:
    """Full desired-state signature (ingress level): changing entries only
    re-pushes the ingress config (seconds, no process bounce); the run-level
    fields (token/domain/protocol/metrics) live in cloudflare_run_signature
    and DO restart the single cloudflared process."""
    cf = cfg.get("cloudflare") or {}
    parts = [
        "enabled" if cf.get("enabled") else "off",
        (cf.get("domain") or "").strip().lower(),
    ]
    for e in enabled_entries(cfg):
        ports = e["ports"]
        parts.append(f"{e['name']}:{ports['front_mcp']}:{ports['front_rest']}")
    return "|".join(parts)


def cloudflare_run_signature(cfg: dict, run_token: str) -> str:
    """What a RUNNING cloudflared process depends on: a change here means
    stop + start (with the fresh run token / protocol / metrics port)."""
    cf = cfg.get("cloudflare") or {}
    return "|".join([
        (cf.get("api_token") or "").strip(),
        (cf.get("domain") or "").strip().lower(),
        cf.get("protocol") or "http2",
        str(int(cf.get("metrics_port") or 36500)),
        run_token,
    ])


def cloudflare_command(cfg: dict, run_token: str) -> list[str]:
    cf = cfg.get("cloudflare") or {}
    return [
        str(cloudflare_binary()),
        "tunnel", "run",
        "--token", run_token,
        # QUIC (UDP 7844) gets throttled/broken on mainland ISPs; http2 rides
        # the same TCP:443 path every HTTPS client here already uses
        "--protocol", cf.get("protocol") or "http2",
        "--metrics", f"127.0.0.1:{int(cf.get('metrics_port') or 36500)}",
    ]


def enabled_entries(cfg: dict) -> list[dict]:
    return [e for e in cfg.get("entries") or [] if e.get("enabled", True)]


def render_frpc_toml(cfg: dict) -> str:
    frp = cfg["frp"]
    lines = [
        f'serverAddr = "{frp["server_addr"]}"',
        f'serverPort = {frp["server_port"]}',
    ]
    if frp.get("token"):
        lines.append(f'auth.token = "{frp["token"]}"')
    proxy_protocol = bool(frp.get("proxy_protocol", True))

    for entry in enabled_entries(cfg):
        slug = slugify(entry["name"])
        ports = entry["ports"]
        for kind, local_key, remote_key in (
            ("mcp", "front_mcp", "remote_mcp"),
            ("rest", "front_rest", "remote_rest"),
        ):
            lines += [
                "",
                "[[proxies]]",
                f'name = "cb-{slug}-{kind}"',
                'type = "tcp"',
                'localIP = "127.0.0.1"',
                f'localPort = {ports[local_key]}',
                f'remotePort = {ports[remote_key]}',
            ]
            if proxy_protocol:
                lines.append('transport.proxyProtocolVersion = "v2"')
    return "\n".join(lines) + "\n"


def write_frpc_toml(cfg: dict) -> str:
    content = render_frpc_toml(cfg)
    (CONFIG_FILE.parent / "frpc.toml").write_text(content, encoding="utf-8")
    return content


def project_endpoints(cfg: dict, project: dict, zrok_urls: dict | None = None) -> dict:
    # zrok_urls is the generic per-name {"mcp": base, "rest": base} URL map
    # the manager fills for the active provider (zrok parses its share logs;
    # cloudflare builds the same map from the deterministic ingress hosts)
    if tunnel_provider(cfg) in ("zrok", "cloudflare"):
        urls = (zrok_urls or {}).get(project["name"], {})
        mcp_url = urls.get("mcp", "")
        rest_url = urls.get("rest", "")
        if mcp_url or rest_url:
            return {
                "mcp": f"{mcp_url}/mcp" if mcp_url else "",
                "rest": rest_url,
                "docs": f"{rest_url}/docs" if rest_url else "",
                "via_tunnel": True,
                "tunnel_pending": False,
            }
        # tunnel enabled but share URL not resolved yet: show the local
        # gateway entries instead of blank fields; UI hints the pending state
        ports = project["ports"]
        return {
            "mcp": f"http://127.0.0.1:{ports['gw_mcp']}/mcp",
            "rest": f"http://127.0.0.1:{ports['gw_rest']}",
            "docs": f"http://127.0.0.1:{ports['gw_rest']}/docs",
            "via_tunnel": True,
            "tunnel_pending": True,
        }
    frp = cfg["frp"]
    public = bool(frp.get("enabled") and frp.get("server_addr"))
    host = frp["server_addr"] if public else "127.0.0.1"
    ports = project["ports"]
    mcp_port = ports["remote_mcp"] if public else ports["gw_mcp"]
    rest_port = ports["remote_rest"] if public else ports["gw_rest"]
    return {
        "mcp": f"http://{host}:{mcp_port}/mcp",
        "rest": f"http://{host}:{rest_port}",
        "docs": f"http://{host}:{rest_port}/docs",
        "via_tunnel": public,
        "tunnel_pending": False,
    }


def entry_endpoints(cfg: dict, entry: dict, zrok_urls: dict | None = None) -> dict:
    """Public/local addresses of ONE entry (the entry panel's address column
    and the per-entry briefing). Shape matches project_endpoints so the UI
    hint logic (tunnel_pending / via_tunnel) is unchanged."""
    ports = entry["ports"]
    if tunnel_provider(cfg) in ("zrok", "cloudflare"):
        urls = (zrok_urls or {}).get(entry["name"], {})
        mcp_url = urls.get("mcp", "")
        rest_url = urls.get("rest", "")
        if mcp_url or rest_url:
            return {
                "mcp": f"{mcp_url}/mcp" if mcp_url else "",
                "rest": rest_url,
                "docs": f"{rest_url}/docs" if rest_url else "",
                "via_tunnel": True,
                "tunnel_pending": False,
            }
        return {
            "mcp": f"http://127.0.0.1:{ports['front_mcp']}/mcp",
            "rest": f"http://127.0.0.1:{ports['front_rest']}",
            "docs": f"http://127.0.0.1:{ports['front_rest']}/docs",
            "via_tunnel": True,
            "tunnel_pending": True,
        }
    frp = cfg["frp"]
    public = bool(frp.get("enabled") and frp.get("server_addr"))
    host = frp["server_addr"] if public else "127.0.0.1"
    mcp_port = ports["remote_mcp"] if public else ports["front_mcp"]
    rest_port = ports["remote_rest"] if public else ports["front_rest"]
    return {
        "mcp": f"http://{host}:{mcp_port}/mcp",
        "rest": f"http://{host}:{rest_port}",
        "docs": f"http://{host}:{rest_port}/docs",
        "via_tunnel": public,
        "tunnel_pending": False,
    }


# ---------------------------------------------------------------------------
# External MCP aggregation ("hub"): FastMCP composition. One generated hub
# process per project exposes Serena's tools UNPREFIXED (existing agents keep
# working) plus every project-selected external MCP server, prefixed with the
# server's name. mcpo's upstream then points at the hub, so BOTH the MCP and
# the REST entries expose the combined toolset through the existing gateway,
# auth, access records and tunnels — nothing else in the chain changes.
# ---------------------------------------------------------------------------

HUB_TEMPLATE = '''"""Generated by CodeBridge - external MCP aggregation hub (do not edit)."""
import base64, json

SPEC = json.loads(base64.b64decode("{spec_b64}").decode("utf-8"))

from fastmcp import FastMCP
from fastmcp.server import create_proxy
from fastmcp.client.transports import StreamableHttpTransport

hub = FastMCP("codebridge-hub")

for src in SPEC["sources"]:
    if src["transport"] == "http":
        if src.get("insecure_tls"):
            # self-signed / private-CA upstream: explicit transport with
            # verification disabled (per-source opt-in, never the default)
            proxy = create_proxy(StreamableHttpTransport(
                url=src["url"], headers=src.get("headers") or None,
                verify=False))
        elif src.get("headers"):
            # MCPConfig dict form so auth headers reach the transport
            proxy = create_proxy({{"mcpServers": {{"default": {{
                "url": src["url"], "headers": src["headers"]}}}}}})
        else:
            proxy = create_proxy(src["url"])
    else:
        proxy = create_proxy({{"mcpServers": {{"default": src["stdio"]}}}})
    hub.mount(proxy, namespace=src["namespace"] or None)

hub.run(transport="http", host="127.0.0.1", port=SPEC["port"])
'''


def hub_port(project: dict) -> int:
    """Deterministic per-project port derived from mcpo_internal (+200), so
    existing configs need no port migration (8200->8400, 8201->8401...)."""
    return project["ports"]["mcpo_internal"] + 200


def hub_enabled(cfg: dict, project: dict) -> bool:
    """True when this project selects at least one enabled external server."""
    return bool(project_mcp_sources(cfg, project))


def stdio_command(srv: dict) -> list[str]:
    """Split a stdio source's command string like a shell would, but keep it
    Windows-safe (no POSIX backslash escapes)."""
    cmd = shlex.split(srv.get("command") or "", posix=False)
    return [c.strip('"') for c in cmd]


def project_mcp_sources(cfg: dict, project: dict) -> list[dict]:
    """Sources for the project's hub: Serena first (no prefix, tool names
    unchanged), then the project-selected external servers in registry order."""
    registry = {
        s.get("name"): s
        for s in (cfg.get("mcp_servers") or [])
        if s.get("enabled", True)
    }
    sources: list[dict] = []
    for ref in project.get("mcp_servers") or []:
        srv = registry.get(ref)
        if not srv:
            continue
        transport = (srv.get("transport") or "").strip()
        source = {"name": ref, "namespace": ref}
        if srv.get("description"):
            source["description"] = srv["description"]  # for the agent briefing
        if transport == "http":
            source["transport"] = "http"
            source["url"] = (srv.get("url") or "").strip()
            if srv.get("headers"):
                source["headers"] = srv["headers"]
            if srv.get("insecure_tls"):
                source["insecure_tls"] = True
        else:
            # uv runs the command with the configured PyPI mirror so
            # uvx-based servers survive mainland networks
            cmd = stdio_command(srv)
            source["transport"] = "stdio"
            source["stdio"] = {
                "command": cmd[0],
                "args": cmd[1:],
                **({"env": srv["env"]} if srv.get("env") else {}),
            }
        sources.append(source)
    return sources


def hub_spec(cfg: dict, project: dict) -> dict:
    return {
        "port": hub_port(project),
        "sources": [
            # serena first, WITHOUT a namespace: original tool names preserved
            {"transport": "http", "url": f"http://127.0.0.1:{project['ports']['serena']}/mcp",
             "namespace": ""},
            *project_mcp_sources(cfg, project),
        ],
    }


def render_hub_script(cfg: dict, project: dict) -> str:
    import base64
    import json as _json
    spec_b64 = base64.b64encode(
        _json.dumps(hub_spec(cfg, project), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    return HUB_TEMPLATE.format(spec_b64=spec_b64)


def write_hub_files(cfg: dict, project: dict) -> str:
    """Write the generated hub script; returns its content for sig-diff."""
    content = render_hub_script(cfg, project)
    script = hub_script_path(project)
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(content, encoding="utf-8")
    return content


def hub_script_path(project: dict) -> Path:
    slug = slugify(project["name"])
    return CONFIG_FILE.parent / f"mcp_hub--{slug}.py"


def hub_prefix(tool: str = "hub") -> Optional[list[str]]:
    """Portable launch prefix for the generated hub script, or None to fall
    back to uv. fastmcp is a pure-Python tree, so PYTHONPATH is enough (no
    .pth/DLL-dir dance like pywin32 needed)."""
    py = runtime_python()
    pkg = paths.bundled(f"{tool}_pkg")
    if py and Path(pkg).exists():
        return [py]
    return None


def hub_command(cfg: dict, project: dict) -> tuple[list[str], dict]:
    """(command, extra_env) for the hub process."""
    script = str(hub_script_path(project))
    prefix = hub_prefix()
    if prefix:
        # hub_pkg is a pip --target tree, so pywin32's .pth never runs and
        # its subdirs (win32 extensions, win32/lib pure modules like
        # pywintypes.py) must be added explicitly -- newer `mcp` imports
        # pywintypes/win32api at module import time on Windows. The
        # pywintypesXX.dll itself is found via the pywin32_system32
        # namespace package inside hub_pkg, no PATH change needed.
        pp = [str(paths.bundled("hub_pkg"))]
        for sub in ("win32", "win32/lib"):
            d = Path(paths.bundled(f"hub_pkg/{sub}"))
            if d.exists():
                pp.append(str(d))
        env = {"PYTHONPATH": os.pathsep.join(pp)}
        return [*prefix, script], env
    return [*uv_prefix(), "--with", "fastmcp", "python", script], uv_env(cfg)
