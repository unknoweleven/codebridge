from __future__ import annotations

import copy
import os
import re
import threading
from typing import Any

import yaml

from .paths import base_dir

CONFIG_FILE = base_dir() / "config.yaml"

PROJECT_PORT_KEYS = ("serena", "mcpo_internal", "gw_mcp", "gw_rest", "remote_mcp", "remote_rest")
DEFAULT_SERENA_CONTEXT = "claude-code"
SERENA_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def serena_advanced_defaults() -> dict:
    """Per-project Serena advanced settings (v0.6.4)."""
    return {
        "serena_mode": "",
        "serena_tool_timeout": None,
        "serena_excluded_tools": [],
        "serena_read_only": False,
        "serena_ignored_paths": [],
        "serena_log_level": "",
        "serena_dashboard": False,
    }

DEFAULTS: dict[str, Any] = {
    "projects": [],
    "ports": {"app": 8300},
    "auto_restart": True,
    # PyPI mirror for uv (serena/mcpo first launch downloads packages);
    # default to the Tsinghua mirror because pypi.org TLS is frequently
    # reset on mainland-China networks ("tls handshake eof")
    "pypi_mirror": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "frp": {
        "enabled": False,
        "server_addr": "",
        "server_port": 7000,
        "token": "",
        "proxy_protocol": True,
        "remote_base_mcp": 19201,
        "remote_base_rest": 18123,
    },
    "zrok": {
        "enabled": False,
        "api_token": "",
        "api_endpoint": "",
        "unique_names": False,
    },
    "security": {"ui_password": "", "blocked_ips": []},
    # external MCP servers the hub may aggregate (FastMCP composition):
    # name: tool prefix + identifier; transport: "http" (streamable URL) or
    # "stdio" (subprocess command); project-level mcp_servers lists pick names
    "mcp_servers": [],
}

MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


def validate_mcp_servers(cfg: dict) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    defined: dict[str, dict] = {}
    for srv in cfg.get("mcp_servers") or []:
        name = (srv.get("name") or "").strip()
        if not name:
            errors.append("有一个 MCP server 缺少名称")
            continue
        if not MCP_NAME_RE.match(name):
            errors.append(
                f"MCP server 名称 '{name}' 不合法:只能用小写字母/数字/下划线，"
                "且以字母开头（它会成为工具前缀）；中文说明请填「用途描述」")
        if name in seen:
            errors.append(f"MCP server 名称重复: {name}")
        seen.add(name)
        transport = (srv.get("transport") or "").strip()
        if transport not in ("http", "stdio"):
            errors.append(f"MCP server '{name}': 类型必须是 http 或 stdio")
        elif transport == "http" and not (srv.get("url") or "").strip():
            errors.append(f"MCP server '{name}': http 类型需要填 URL")
        elif transport == "stdio" and not (srv.get("command") or "").strip():
            errors.append(f"MCP server '{name}': stdio 类型需要填启动命令")
        desc = srv.get("description")
        if desc is not None:
            if not isinstance(desc, str):
                errors.append(f"MCP server '{name}': 用途描述必须是文本")
            elif len(desc) > 500:
                errors.append(f"MCP server '{name}': 用途描述太长（最多 500 字）")
        # auth material: http sources carry request headers, stdio sources
        # carry child-process env vars -- both must be flat string maps
        for key in ("headers", "env"):
            v = srv.get(key)
            if v is None:
                continue
            if (not isinstance(v, dict)
                    or not all(isinstance(k, str) and isinstance(x, str)
                               for k, x in v.items())):
                errors.append(
                    f"MCP server '{name}': {key} 必须是「每行一条」的键值对"
                    f"（headers 每行 Name: value，env 每行 KEY=VALUE）")
        # TLS opt-out for self-signed / private-CA http sources: must be a
        # boolean if present (never silently truthy-falsy)
        if "insecure_tls" in srv and not isinstance(srv["insecure_tls"], bool):
            errors.append(
                f"MCP server '{name}': insecure_tls 必须是 true/false"
                "（跳过 HTTPS 证书校验，仅用于自签证书的 http 源）")
        defined[name] = srv
    # project-level selections must reference known, enabled servers
    for proj in cfg.get("projects") or []:
        pname = proj.get("name") or "?"
        for ref in proj.get("mcp_servers") or []:
            if ref not in defined:
                errors.append(f"工程 {pname}: 引用了不存在的外部 MCP '{ref}'")
            elif not defined[ref].get("enabled", True):
                errors.append(f"工程 {pname}: 引用的外部 MCP '{ref}' 已停用")
    return errors


def auto_ports(index: int, overrides: dict | None = None, frp: dict | None = None) -> dict:
    frp = frp or {}
    ports = {
        "serena": 9121 + index,
        "mcpo_internal": 8200 + index,
        "gw_mcp": 9201 + index,
        "gw_rest": 8123 + index,
        "remote_mcp": (frp.get("remote_base_mcp") or 19201) + index,
        "remote_rest": (frp.get("remote_base_rest") or 18123) + index,
    }
    for key, value in (overrides or {}).items():
        if value:
            ports[key] = value
    return {key: ports[key] for key in PROJECT_PORT_KEYS}


def validate(cfg: dict) -> list[str]:
    errors: list[str] = []
    frp = cfg["frp"]
    zrok = cfg["zrok"]
    if frp.get("enabled") and zrok.get("enabled"):
        errors.append("frp and zrok tunnels are both enabled; enable only one")
    errors += validate_mcp_servers(cfg)
    errors += validate_oauth(cfg)
    seen_local: dict[int, str] = {cfg["ports"]["app"]: "app"}
    seen_remote: dict[int, str] = {}
    names: set[str] = set()
    for proj in cfg["projects"]:
        name = (proj.get("name") or "").strip()
        if not name:
            errors.append("a project has no name")
            continue
        if name in names:
            errors.append(f"duplicate project name: {name}")
        names.add(name)
        if not (proj.get("path") or "").strip():
            errors.append(f"{name}: path is empty")
        timeout = proj.get("serena_tool_timeout")
        if timeout is not None and (not isinstance(timeout, (int, float)) or timeout <= 0):
            errors.append(f"{name}: serena_tool_timeout must be a positive number (seconds)")
        level = (proj.get("serena_log_level") or "").strip().upper()
        if level and level not in SERENA_LOG_LEVELS:
            errors.append(f"{name}: serena_log_level must be one of {', '.join(SERENA_LOG_LEVELS)}")
        for list_key in ("serena_excluded_tools", "serena_ignored_paths"):
            value = proj.get(list_key)
            if value is not None and not isinstance(value, list):
                errors.append(f"{name}: {list_key} must be a list")
        for key, value in (proj.get("ports") or {}).items():
            if not value:
                continue
            if key.startswith("remote_"):
                if frp.get("enabled"):
                    if value in seen_remote:
                        errors.append(f"{name}: remote port {key}={value} conflicts with {seen_remote[value]}")
                    else:
                        seen_remote[value] = f"{name}.{key}"
            else:
                if value in seen_local:
                    errors.append(f"{name}: local port {key}={value} conflicts with {seen_local[value]}")
                else:
                    seen_local[value] = f"{name}.{key}"
    return errors


def _norm_name(path: str, index: int) -> str:
    base = os.path.basename(os.path.normpath(path or ""))
    return base or f"project-{index + 1}"


def _migrate(data: dict) -> dict:
    data = _merge(DEFAULTS, data)

    projects = data.get("projects") or []
    if projects and isinstance(projects[0], str):
        old_ports = data.get("ports") or {}
        legacy_api_key = data.get("api_key", "")
        new_projects = []
        for i, path in enumerate(projects):
            overrides = {}
            if i == 0:
                overrides = {
                    "serena": old_ports.get("serena"),
                    "mcpo_internal": old_ports.get("mcpo_internal"),
                    "gw_rest": old_ports.get("mcpo"),
                }
            new_projects.append({
                "name": _norm_name(path, i),
                "path": path,
                "enabled": True,
                "api_key": legacy_api_key if i == 0 else "",
                "serena_context": DEFAULT_SERENA_CONTEXT,
                **serena_advanced_defaults(),
                "ports": auto_ports(i, overrides, data["frp"]),
            })
        data["projects"] = new_projects
    else:
        for i, proj in enumerate(projects):
            proj.setdefault("name", _norm_name(proj.get("path", ""), i))
            proj.setdefault("enabled", True)
            proj.setdefault("api_key", "")
            proj.setdefault("mcp_servers", [])
            proj.setdefault("oauth", {"pairing_code": "", "clients": []})
            if not proj.get("serena_context"):
                proj["serena_context"] = DEFAULT_SERENA_CONTEXT
            for key, default in serena_advanced_defaults().items():
                proj.setdefault(key, default)
            merged_ports = auto_ports(i, proj.get("ports"), data["frp"])
            for key in PROJECT_PORT_KEYS:
                if proj.get("ports", {}).get(key):
                    merged_ports[key] = proj["ports"][key]
            proj["ports"] = merged_ports

    security = data.setdefault("security", {"ui_password": "", "blocked_ips": []})
    for legacy in ("ui_password", "blocked_ips"):
        if legacy in data:
            security[legacy] = data.pop(legacy)

    for legacy in ("api_key", "ui_password", "blocked_ips", "active_project", "project_path"):
        data.pop(legacy, None)
    return data


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


class ConfigStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def load(self) -> dict:
        with self._lock:
            if CONFIG_FILE.exists():
                data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
            else:
                data = {}
            return _migrate(data)

    def save(self, data: dict) -> dict:
        with self._lock:
            merged = _migrate(_merge(DEFAULTS, data))
            CONFIG_FILE.write_text(
                yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            return merged

    def _mutate_oauth(self, project: str, fn) -> dict:
        """Read-modify-write one project's oauth block under the store lock."""
        with self._lock:
            data = (yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
                    or {}) if CONFIG_FILE.exists() else {}
            merged = _migrate(_merge(DEFAULTS, data))
            target = next((p for p in merged["projects"]
                           if p.get("name") == project), None)
            if target is None:
                raise KeyError(project)
            result = fn(target.setdefault("oauth", {"pairing_code": "",
                                                    "clients": []}), merged)
            CONFIG_FILE.write_text(
                yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            return result

    def upsert_oauth_client(self, project: str, client: dict) -> None:
        def fn(oauth: dict, _merged: dict) -> None:
            clients = oauth.setdefault("clients", [])
            for i, c in enumerate(clients):
                if c.get("client_id") == client.get("client_id"):
                    clients[i] = dict(client)
                    return
            clients.append(dict(client))
        self._mutate_oauth(project, fn)

    def remove_oauth_client(self, project: str, client_id: str) -> bool:
        removed = []

        def fn(oauth: dict, _merged: dict) -> None:
            clients = oauth.setdefault("clients", [])
            keep = [c for c in clients if c.get("client_id") != client_id]
            removed.append(len(keep) < len(clients))
            oauth["clients"] = keep
        self._mutate_oauth(project, fn)
        return bool(removed and removed[0])

    def set_pairing_code(self, project: str, code: str) -> None:
        def fn(oauth: dict, _merged: dict) -> None:
            oauth["pairing_code"] = code
        self._mutate_oauth(project, fn)


OAUTH_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def validate_oauth(cfg: dict) -> list[str]:
    """Validate per-project oauth blocks (client table + pairing code)."""
    errors: list[str] = []
    for proj in cfg.get("projects") or []:
        name = proj.get("name") or "?"
        oauth = proj.get("oauth")
        if oauth is None:
            continue
        if not isinstance(oauth, dict):
            errors.append(f"工程 {name}: oauth 必须是对象")
            continue
        seen: set[str] = set()
        for c in oauth.get("clients") or []:
            cid = str(c.get("client_id") or "")
            if not OAUTH_CLIENT_ID_RE.match(cid):
                errors.append(
                    f"工程 {name}: OAuth client_id '{cid}' 不合法"
                    "(4~64 位字母/数字/下划线/连字符)")
            if cid in seen:
                errors.append(f"工程 {name}: OAuth client_id 重复: {cid}")
            seen.add(cid)
        pc = oauth.get("pairing_code")
        if pc not in ("", None) and not str(pc).strip():
            errors.append(f"工程 {name}: 配对码不能是纯空白")
    return errors


def slugify(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "project"
