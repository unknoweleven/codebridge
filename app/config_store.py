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

# Entry pool (v0.6.37): public "doors" decoupled from projects. Each entry
# listens on its own front ports, carries its own api_key/OAuth block, and is
# HOT-paired to any project (switching takes effect per request, URLs and
# credentials never change). Entry "ports" reuse the legacy per-project
# gateway/remote keys so migrated entries take over the exact addresses
# existing agents already use.
ENTRY_PORT_KEYS = ("front_mcp", "front_rest", "remote_mcp", "remote_rest")
ENTRY_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ENTRY_MAX = 8


def default_entry_ports(index: int, overrides: dict | None = None,
                        frp: dict | None = None) -> dict:
    frp = frp or {}
    ports = {
        "front_mcp": 9501 + index,
        "front_rest": 9502 + index,
        "remote_mcp": (frp.get("remote_base_mcp") or 19201) + 500 + index,
        "remote_rest": (frp.get("remote_base_rest") or 18123) + 500 + index,
    }
    for key, value in (overrides or {}).items():
        if value:
            ports[key] = value
    return {key: ports[key] for key in ENTRY_PORT_KEYS}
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
    # third tunnel provider (v0.6.48): one cloudflared process, hostname
    # ingress, deterministic public URLs; protocol http2 because QUIC (UDP
    # 7844) is throttled on mainland ISPs
    "cloudflare": {
        "enabled": False,
        "api_token": "",
        "domain": "",
        "protocol": "http2",
        "metrics_port": 36500,
    },
    "security": {"ui_password": "", "blocked_ips": []},
    # external MCP servers the hub may aggregate (FastMCP composition):
    # name: tool prefix + identifier; transport: "http" (streamable URL) or
    # "stdio" (subprocess command); project-level mcp_servers lists pick names
    "mcp_servers": [],
    # public entry pool, decoupled from projects (v0.6.37); entries are
    # migrated from the legacy per-project gateways exactly once (entry_pool)
    "entries": [],
    "entry_pool": False,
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


def validate_entries(cfg: dict) -> list[str]:
    """Entry pool validation: names, uniqueness, slug collisions (they become
    zrok reserved names / frp proxy names), pairing references, port conflicts."""
    errors: list[str] = []
    entries = cfg.get("entries") or []
    if len(entries) > ENTRY_MAX:
        errors.append(f"入口数量超过上限({len(entries)} > {ENTRY_MAX})")
    project_names = {p.get("name") for p in cfg.get("projects") or []}
    seen_names: set[str] = set()
    seen_slugs: dict[str, str] = {}
    seen_local: dict[int, str] = {}
    seen_remote: dict[int, str] = {}
    # project ports occupy the local/remote space too — EXCEPT the legacy
    # gateway/remote keys: after entry-pool adoption nothing listens on them
    # anymore (migrated entries took those exact ports over), so counting
    # them would false-positive every migrated entry
    legacy_keys = {"gw_mcp", "gw_rest", "remote_mcp", "remote_rest"}
    for p in cfg.get("projects") or []:
        for key, value in (p.get("ports") or {}).items():
            if not value or key in legacy_keys:
                continue
            if key.startswith("remote_"):
                seen_remote.setdefault(value, f"工程 {p.get('name')}.{key}")
            else:
                seen_local.setdefault(value, f"工程 {p.get('name')}.{key}")
    seen_local[cfg["ports"]["app"]] = "app"
    for e in entries:
        name = (e.get("name") or "").strip()
        if not name:
            errors.append("有一个入口缺名称")
            continue
        if not ENTRY_NAME_RE.match(name):
            errors.append(
                f"入口名称 '{name}' 不合法:只能用字母/数字/下划线/连字符(1~32 位);"
                "入口名创建后不可改,想换名请删除重建")
        if name in seen_names:
            errors.append(f"入口名称重复: {name}")
        seen_names.add(name)
        slug = slugify(name)
        if slug in seen_slugs:
            errors.append(
                f"入口 '{name}' 与入口 '{seen_slugs[slug]}' 的公网名冲突"
                f"(都是 {slug})——请换个名字")
        else:
            seen_slugs[slug] = name
        paired = e.get("project") or ""
        if paired and paired not in project_names:
            errors.append(f"入口 {name}: 配对的工程 '{paired}' 不存在")
        for key, value in (e.get("ports") or {}).items():
            if not value:
                continue
            if key.startswith("remote_"):
                if value in seen_remote:
                    errors.append(
                        f"入口 {name}: 远程端口 {key}={value} 与 "
                        f"{seen_remote[value]} 冲突")
                else:
                    seen_remote[value] = f"入口 {name}.{key}"
            else:
                if value in seen_local:
                    errors.append(
                        f"入口 {name}: 本地端口 {key}={value} 与 "
                        f"{seen_local[value]} 冲突")
                else:
                    seen_local[value] = f"入口 {name}.{key}"
    return errors


def derive_entry_name(project_name: str, existing_entries: list,
                      index: int = 0) -> str:
    """Pick a legal, unique entry name for a project (auto-created door).

    Preference order: the project name itself (upgrade continuity), its
    slugified form, the same with a -entry-N suffix, and finally generic
    entry-N names. Guarantees the result matches ENTRY_NAME_RE, is <=32
    chars, does not collide with an existing entry name and its slug does
    not collide either (slugs become zrok/frp public names).
    """
    taken = {(e.get("name") or "").strip() for e in existing_entries or []}
    taken_slugs = {slugify(t) for t in taken if t}

    def ok(cand: str) -> bool:
        return (cand and len(cand) <= 32 and ENTRY_NAME_RE.match(cand)
                and cand not in taken and slugify(cand) not in taken_slugs)

    base = (project_name or "").strip()
    for cand in (base, slugify(base)):
        if ok(cand):
            return cand
        for k in range(1, 100):
            suffix = f"-entry-{k}"
            if ok(cand[:32 - len(suffix)] + suffix):
                return cand[:32 - len(suffix)] + suffix
    n = index + 1
    while True:
        cand = f"entry-{n}"
        if ok(cand):
            return cand
        n += 1


def alloc_entry_ports(cfg: dict, overrides: dict | None = None,
                      frp: dict | None = None) -> dict:
    """Allocate a free front/remote port quadruple for a NEW entry, skipping
    every port already used by projects and entries."""
    used = {cfg["ports"]["app"]}
    for p in cfg.get("projects") or []:
        used.update(v for v in (p.get("ports") or {}).values() if v)
    for e in cfg.get("entries") or []:
        used.update(v for v in (e.get("ports") or {}).values() if v)
    bases = {"front_mcp": 9501, "front_rest": 9502,
             "remote_mcp": (frp or {}).get("remote_base_mcp") or 19201 + 500,
             "remote_rest": (frp or {}).get("remote_base_rest") or 18123 + 500}
    out = {}
    for key, base in bases.items():
        if overrides and overrides.get(key):
            out[key] = overrides[key]
            continue
        port = base
        while port in used:
            port += 1
        used.add(port)
        out[key] = port
    return {k: out[k] for k in ENTRY_PORT_KEYS}


def validate(cfg: dict) -> list[str]:
    errors: list[str] = []
    frp = cfg["frp"]
    zrok = cfg["zrok"]
    if frp.get("enabled") and zrok.get("enabled"):
        errors.append("frp and zrok tunnels are both enabled; enable only one")
    cf = cfg.get("cloudflare") or {}
    cf_on = [
        n for n, on in (("frp", frp.get("enabled")), ("zrok", zrok.get("enabled")),
                        ("cloudflare", cf.get("enabled"))) if on
    ]
    if cf.get("enabled") and len(cf_on) > 1:
        errors.append("cloudflare tunnel cannot be enabled together with "
                      + "/".join(n for n in cf_on if n != "cloudflare"))
    if cf.get("enabled"):
        if not (cf.get("api_token") or "").strip():
            errors.append("cloudflare tunnel needs an API token")
        if not (cf.get("domain") or "").strip():
            errors.append("cloudflare tunnel needs a domain")
    errors += validate_mcp_servers(cfg)
    errors += validate_oauth(cfg)
    errors += validate_entries(cfg)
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

    # --- entry pool adoption migration (v0.6.37, runs exactly once) ---
    # Every existing project gets an entry named after it, taking over the
    # project's legacy gateway/remote ports AND its OAuth block: agents keep
    # the same URLs, the same api_key, the same OAuth clients and (because
    # the entry inherits the project api_key that seeds the JWT key) even
    # their already-issued access tokens keep working. entry_pool marks the
    # migration as done so a later intentional "no entries" state survives.
    if not data.get("entry_pool"):
        migrated: list[dict] = []
        for i, p in enumerate(data.get("projects") or []):
            if not isinstance(p, dict):
                continue
            legacy_ports = p.get("ports") or {}
            migrated.append({
                "name": derive_entry_name(p.get("name") or "",
                                          migrated, i),
                "enabled": True,
                "api_key": p.get("api_key", ""),
                "project": p.get("name") or "",
                "ports": default_entry_ports(i, {
                    "front_mcp": legacy_ports.get("gw_mcp"),
                    "front_rest": legacy_ports.get("gw_rest"),
                    "remote_mcp": legacy_ports.get("remote_mcp"),
                    "remote_rest": legacy_ports.get("remote_rest"),
                }, data["frp"]),
                "oauth": copy.deepcopy(p.get("oauth")
                                       or {"pairing_code": "", "clients": []}),
            })
        if migrated:
            data["entries"] = migrated
        data["entry_pool"] = True
    for e in data.get("entries") or []:
        e.setdefault("enabled", True)
        e.setdefault("api_key", "")
        e.setdefault("project", "")
        e.setdefault("ports", default_entry_ports(0, frp=data["frp"]))
        e.setdefault("oauth", {"pairing_code": "", "clients": []})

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

    # --- entry pool mutations (same lock/write pattern as project oauth) ---

    def _mutate_entry(self, entry: str, fn) -> dict:
        """Read-modify-write one entry under the store lock; fn(entry, merged).
        Raises KeyError when the entry does not exist."""
        with self._lock:
            data = (yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
                    or {}) if CONFIG_FILE.exists() else {}
            merged = _migrate(_merge(DEFAULTS, data))
            target = next((e for e in merged.get("entries") or []
                           if e.get("name") == entry), None)
            if target is None:
                raise KeyError(entry)
            result = fn(target, merged)
            CONFIG_FILE.write_text(
                yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            return result

    def _mutate_entry_oauth(self, entry: str, fn) -> dict:
        def wrap(e: dict, merged: dict):
            return fn(e.setdefault("oauth", {"pairing_code": "", "clients": []}),
                      merged)
        return self._mutate_entry(entry, wrap)

    def upsert_entry_oauth_client(self, entry: str, client: dict) -> None:
        def fn(oauth: dict, _merged: dict) -> None:
            clients = oauth.setdefault("clients", [])
            for i, c in enumerate(clients):
                if c.get("client_id") == client.get("client_id"):
                    clients[i] = dict(client)
                    return
            clients.append(dict(client))
        self._mutate_entry_oauth(entry, fn)

    def remove_entry_oauth_client(self, entry: str, client_id: str) -> bool:
        removed = []

        def fn(oauth: dict, _merged: dict) -> None:
            clients = oauth.setdefault("clients", [])
            keep = [c for c in clients if c.get("client_id") != client_id]
            removed.append(len(keep) < len(clients))
            oauth["clients"] = keep
        self._mutate_entry_oauth(entry, fn)
        return bool(removed and removed[0])

    def set_entry_pairing_code(self, entry: str, code: str) -> None:
        def fn(oauth: dict, _merged: dict) -> None:
            oauth["pairing_code"] = code
        self._mutate_entry_oauth(entry, fn)

    def set_entry_pairing(self, entry: str, project: str) -> None:
        def fn(e: dict, _merged: dict) -> None:
            e["project"] = project
        self._mutate_entry(entry, fn)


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
    for e in cfg.get("entries") or []:
        name = e.get("name") or "?"
        oauth = e.get("oauth")
        if oauth is None:
            continue
        if not isinstance(oauth, dict):
            errors.append(f"入口 {name}: oauth 必须是对象")
            continue
        seen: set[str] = set()
        for c in oauth.get("clients") or []:
            cid = str(c.get("client_id") or "")
            if not OAUTH_CLIENT_ID_RE.match(cid):
                errors.append(
                    f"入口 {name}: OAuth client_id '{cid}' 不合法"
                    "(4~64 位字母/数字/下划线/连字符)")
            if cid in seen:
                errors.append(f"入口 {name}: OAuth client_id 重复: {cid}")
            seen.add(cid)
        pc = oauth.get("pairing_code")
        if pc not in ("", None) and not str(pc).strip():
            errors.append(f"入口 {name}: 配对码不能是纯空白")
    return errors


def slugify(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_") or "project"
