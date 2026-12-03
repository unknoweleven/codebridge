from __future__ import annotations

import shlex
import sys

from . import paths


def uv_prefix() -> list[str]:
    exe = "uv.exe" if sys.platform == "win32" else "uv"
    return [paths.bundled(exe), "tool", "run"]


def serena_command(cfg: dict) -> list[str]:
    port = cfg["ports"]["serena"]
    project = cfg.get("project_path") or ""
    cmd = [
        *uv_prefix(),
        "--from",
        "git+https://github.com/oraios/serena",
        "serena",
        "start-mcp-server",
        "--context",
        "ide-assistant",
        "--transport",
        "streamable-http",
        "--port",
        str(port),
    ]
    if project:
        cmd += ["--project", project]
    return cmd


def mcpo_command(cfg: dict) -> list[str]:
    serena_url = f"http://127.0.0.1:{cfg['ports']['serena']}/mcp"
    internal_port = cfg["ports"].get("mcpo_internal", 8124)
    cmd = [*uv_prefix(), "mcpo", "--port", str(internal_port), "--server-type", "streamable_http"]
    if cfg.get("api_key"):
        cmd += ["--api-key", cfg["api_key"]]
    cmd += ["--", serena_url]
    return cmd


def frpc_command(cfg: dict) -> list[str]:
    frpc = paths.bundled("frpc.exe" if sys.platform == "win32" else "frpc")
    return [frpc, "-c", str(_frpc_config_path())]


def _frpc_config_path():
    from .config_store import CONFIG_FILE

    return CONFIG_FILE.parent / "frpc.toml"


def render_frpc_toml(cfg: dict) -> str:
    frp = cfg["frp"]
    lines = [
        f'serverAddr = "{frp["server_addr"]}"',
        f'serverPort = {frp["server_port"]}',
    ]
    if frp.get("token"):
        lines.append(f'auth.token = "{frp["token"]}"')
    if frp.get("proxy_protocol", True):
        lines.append('transport.proxyProtocolVersion = "v2"')

    lines.append("")
    lines.append('[[proxies]]')
    lines.append('name = "codebridge-mcpo"')
    proxy_type = "stcp" if frp.get("use_stcp") else "tcp"
    lines.append(f'type = "{proxy_type}"')
    lines.append('localIP = "127.0.0.1"')
    lines.append(f'localPort = {cfg["ports"]["mcpo"]}')

    if frp.get("use_stcp"):
        lines.append(f'secretKey = "{frp.get("secret_key", "")}"')
    else:
        lines.append(f'remotePort = {frp.get("remote_port") or 0}')
    return "\n".join(lines) + "\n"


def write_frpc_toml(cfg: dict) -> str:
    content = render_frpc_toml(cfg)
    _frpc_config_path().write_text(content, encoding="utf-8")
    return content


def preview_commands(cfg: dict) -> dict[str, str]:
    return {
        "serena": shlex.join(serena_command(cfg)),
        "mcpo": shlex.join(mcpo_command(cfg)),
        "frpc": shlex.join(frpc_command(cfg)) if cfg.get("frp", {}).get("enabled") else "(disabled)",
    }
