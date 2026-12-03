from __future__ import annotations

import shlex
import sys

from . import paths
from .config_store import CONFIG_FILE, slugify


def uv_prefix() -> list[str]:
    exe = "uv.exe" if sys.platform == "win32" else "uv"
    return [paths.bundled(exe), "tool", "run"]


def serena_command(project: dict) -> list[str]:
    ports = project["ports"]
    return [
        *uv_prefix(),
        "--from",
        "git+https://github.com/oraios/serena",
        "serena",
        "start-mcp-server",
        "--context",
        "ide-assistant",
        "--agent-interface",
        "tools",
        "--transport",
        "streamable-http",
        "--port",
        str(ports["serena"]),
        "--project",
        project["path"],
    ]


def mcpo_command(project: dict) -> list[str]:
    ports = project["ports"]
    cmd = [
        *uv_prefix(),
        "mcpo",
        "--port",
        str(ports["mcpo_internal"]),
        "--server-type",
        "streamable_http",
    ]
    if project.get("api_key"):
        cmd += ["--api-key", project["api_key"]]
    cmd += ["--", f"http://127.0.0.1:{ports['serena']}/mcp"]
    return cmd


def frpc_command(cfg: dict) -> list[str]:
    frpc = paths.bundled("frpc.exe" if sys.platform == "win32" else "frpc")
    return [frpc, "-c", str(CONFIG_FILE.parent / "frpc.toml")]


def render_frpc_toml(cfg: dict) -> str:
    frp = cfg["frp"]
    lines = [
        f'serverAddr = "{frp["server_addr"]}"',
        f'serverPort = {frp["server_port"]}',
    ]
    if frp.get("token"):
        lines.append(f'auth.token = "{frp["token"]}"')
    proxy_protocol = bool(frp.get("proxy_protocol", True))

    for proj in cfg["projects"]:
        if not proj.get("enabled", True):
            continue
        slug = slugify(proj["name"])
        ports = proj["ports"]
        for kind, local_key, remote_key in (
            ("mcp", "gw_mcp", "remote_mcp"),
            ("rest", "gw_rest", "remote_rest"),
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


def project_endpoints(cfg: dict, project: dict) -> dict:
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
    }
