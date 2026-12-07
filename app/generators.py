from __future__ import annotations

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


def mcpo_command(project: dict) -> list[str]:
    ports = project["ports"]
    args = [
        "--port",
        str(ports["mcpo_internal"]),
        "--server-type",
        "streamable_http",
    ]
    if project.get("api_key"):
        args += ["--api-key", project["api_key"]]
    args += ["--", f"http://127.0.0.1:{ports['serena']}/mcp"]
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
    return None


def zrok_binary() -> str:
    return paths.bundled("zrok2.exe" if sys.platform == "win32" else "zrok2")


def zrok_share_name(cfg: dict, project: dict, kind: str) -> str:
    return f"cb-{slugify(project['name'])}-{kind}"


def zrok_share_command(cfg: dict, project: dict, kind: str) -> list[str]:
    port_key = "gw_mcp" if kind == "mcp" else "gw_rest"
    cmd = [
        str(zrok_binary()),
        "share",
        "public",
        "--headless",
        f"http://127.0.0.1:{project['ports'][port_key]}",
    ]
    if cfg["zrok"].get("unique_names"):
        cmd += ["-n", f"public:{zrok_share_name(cfg, project, kind)}"]
    return cmd


def zrok_signature(cfg: dict) -> str:
    z = cfg["zrok"]
    parts = [
        "enabled" if z.get("enabled") else "off",
        z.get("api_endpoint", ""),
        "named" if z.get("unique_names") else "ephemeral",
    ]
    for proj in cfg["projects"]:
        if proj.get("enabled", True):
            ports = proj["ports"]
            parts.append(f"{proj['name']}:{ports['gw_mcp']}:{ports['gw_rest']}")
    return "|".join(parts)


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


def project_endpoints(cfg: dict, project: dict, zrok_urls: dict | None = None) -> dict:
    if tunnel_provider(cfg) == "zrok":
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
