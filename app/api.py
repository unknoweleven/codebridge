from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time

# envcheck's 外部源可达 item probes real upstreams; the strip auto-refreshes
# every 10s, so results are cached (2 min TTL) to avoid hammering them
_reach_cache: dict[str, tuple[float, bool]] = {}
_REACH_TTL = 120.0
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import generators
from .briefing import build_briefing, build_entry_briefing
from .checks import run_checks
from .config_store import (alloc_entry_ports, auto_ports, validate,
                           derive_entry_name, ENTRY_NAME_RE, ENTRY_MAX)
from .config_store import ConfigStore
from .diagnostics import collect as collect_diagnostics
from .gateway import clear_access_log, query_access
from .process_manager import ProcessManager
from . import cloudflare as cf_api
from .cloudflare import CloudflareError
from . import probe as probe_mod
from .tunnel import frpc_status
from . import updater as updater_mod
from .paths import base_dir
from .version import __version__


class ConfigModel(BaseModel):
    model_config = {"extra": "allow"}


class NameModel(BaseModel):
    name: str


class UpdateApplyModel(BaseModel):
    url: str


class OAuthClientModel(BaseModel):
    client_id: str
    client_secret: str = ""
    name: str = ""


class TestModel(BaseModel):
    name: str
    kind: str  # "mcp" | "rest"


class CfVerifyModel(BaseModel):
    """Optional form override: the verify button runs BEFORE the user saves,
    so it sends what is currently typed; empty fields fall back to the saved
    config."""
    api_token: str = ""
    domain: str = ""


class TestServerModel(BaseModel):
    name: str  # external MCP server registry name


class AddEntryModel(BaseModel):
    name: str
    api_key: str = ""
    project: str = ""


class UpdateEntryModel(BaseModel):
    enabled: bool | None = None
    api_key: str | None = None


class PairingModel(BaseModel):
    project: str | None = None


class EntryTestModel(BaseModel):
    name: str
    kind: str  # "mcp" | "rest"


class AddProjectModel(BaseModel):
    name: str
    path: str
    enabled: bool = True
    api_key: str = ""
    serena_context: str = ""
    serena_mode: str = ""
    serena_tool_timeout: float | None = None
    serena_excluded_tools: list[str] | str = ""
    serena_read_only: bool = False
    serena_ignored_paths: list[str] | str = ""
    serena_log_level: str = ""
    serena_dashboard: bool = False
    start: bool = True
    ports: dict | None = None


class UpdateProjectModel(BaseModel):
    name: str
    path: str | None = None
    enabled: bool | None = None
    api_key: str | None = None
    serena_context: str | None = None
    serena_mode: str | None = None
    serena_tool_timeout: float | None = None
    serena_excluded_tools: list[str] | str | None = None
    serena_read_only: bool | None = None
    serena_ignored_paths: list[str] | str | None = None
    serena_log_level: str | None = None
    serena_dashboard: bool | None = None
    mcp_servers: list[str] | None = None
    ports: dict | None = None


def _str_or_list(value) -> list[str]:
    """Accept 'a,b' or ['a','b']; return a clean list."""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.replace("\uff1b", ",").split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def _format_access(acc: dict) -> list[str]:
    """Render query_access rows as log lines (shared by project and entry
    log panels)."""
    lines = []
    for row in acc.get("rows", []):
        # rows carry: ts, ip, project, entry, request_line, status_line,
        # bytes_in, bytes_out, duration_ms, blocked
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(row["ts"]))
        who = row.get("entry") or row.get("project") or ""
        lines.append(
            f"{when}  {row['ip']:<15}  {row['request_line']}"
            f"  ->  {row['status_line']}  {row['duration_ms']}ms"
            + (f"  [{who}]" if who else "")
            + ("  [BLOCKED]" if row["blocked"] else ""))
    return lines


def _mask_secrets(cfg: dict) -> dict:
    """Response copy of the config with write-only secrets blanked.

    The UI never needs to READ the access password (its input starts empty
    and saving an empty value means 'clear'), so GET must not hand it back:
    a masked read keeps an XSS or a curious LAN peer from harvesting it.
    PUT keeps accepting the real value; auth itself reads the store
    directly and is unaffected."""
    out = {**cfg}
    sec = {**(cfg.get("security") or {})}
    if sec.get("ui_password"):
        sec["ui_password"] = ""
    out["security"] = sec
    return out


def build_router(store: ConfigStore, manager: ProcessManager) -> APIRouter:
    router = APIRouter(prefix="/api")

    def _entry_or_404(cfg: dict, name: str) -> dict:
        e = next((e for e in cfg.get("entries") or []
                  if e.get("name") == name), None)
        if e is None:
            raise HTTPException(404, f"入口不存在: {name}")
        return e

    def entry_list(cfg: dict) -> list[dict]:
        st = manager.status()
        urls = manager.zrok_public_urls()
        out = []
        for e in cfg.get("entries") or []:
            proj = next((p for p in cfg["projects"]
                         if p["name"] == e.get("project")), None) \
                if e.get("project") else None
            out.append({
                "name": e["name"],
                "enabled": e.get("enabled", True),
                "api_key": e.get("api_key", ""),
                "project": e.get("project", ""),
                "project_exists": proj is not None,
                "ports": e.get("ports", {}),
                "endpoints": generators.entry_endpoints(cfg, e, zrok_urls=urls),
                "runtime": st.get("entries", {}).get(e["name"], {}),
            })
        return out

    def project_list(cfg: dict) -> list[dict]:
        status = manager.status()["projects"]
        return [
            {
                "name": p["name"],
                "path": p["path"],
                "enabled": p.get("enabled", True),
                "api_key": p.get("api_key", ""),
                "mcp_servers": p.get("mcp_servers", []),
                "serena_context": p.get("serena_context", ""),
                "serena_mode": p.get("serena_mode", ""),
                "serena_tool_timeout": p.get("serena_tool_timeout"),
                "serena_excluded_tools": p.get("serena_excluded_tools", []),
                "serena_read_only": p.get("serena_read_only", False),
                "serena_ignored_paths": p.get("serena_ignored_paths", []),
                "serena_log_level": p.get("serena_log_level", ""),
                "serena_dashboard": p.get("serena_dashboard", False),
                "ports": p["ports"],
                "endpoints": generators.project_endpoints(
                    cfg, p, zrok_urls=manager.zrok_public_urls()),
                "status": status.get(p["name"], {}),
            }
            for p in cfg["projects"]
        ]

    @router.get("/version")
    def get_version() -> dict:
        return {"version": __version__}

    @router.get("/config")
    def get_config() -> dict:
        cfg = store.load()
        return {"config": _mask_secrets(cfg), "validation": validate(cfg),
                "projects": project_list(cfg), "entries": entry_list(cfg)}

    @router.put("/config")
    def put_config(model: ConfigModel) -> dict:
        old = store.load()
        if model.model_dump().get("mcp_servers") is not None:
            _reach_cache.clear()  # registry changed: force fresh probes
        # partial saves (tunnel form, password form) must patch over the
        # CURRENT config — merging into DEFAULTS alone would reset any key
        # the form doesn't send (projects included) to its default
        new = store.save({**old, **model.model_dump()})
        errors = validate(new)
        if errors:
            store.save(old)
            raise HTTPException(400, "; ".join(errors))
        manager.set_blocked(new["security"].get("blocked_ips", []))
        manager.reconcile(old, new)
        return {"config": _mask_secrets(new), "validation": [],
                "projects": project_list(new), "status": manager.status()}

    @router.post("/projects")
    def add_project(model: AddProjectModel) -> dict:
        old = store.load()
        name = model.name.strip()
        if not name:
            raise HTTPException(400, "工程名称必填")
        if any(p["name"] == name for p in old["projects"]):
            raise HTTPException(409, f"工程名称已存在: {name}")
        if not model.path.strip():
            raise HTTPException(400, "工程路径必填")
        project = {
            "name": name,
            "path": model.path.strip(),
            "enabled": model.enabled,
            "api_key": model.api_key,
            "serena_context": model.serena_context.strip() or "claude-code",
            "serena_mode": (model.serena_mode or "").strip(),
            "serena_tool_timeout": model.serena_tool_timeout,
            "serena_excluded_tools": _str_or_list(model.serena_excluded_tools),
            "serena_read_only": model.serena_read_only,
            "serena_ignored_paths": _str_or_list(model.serena_ignored_paths),
            "serena_log_level": (model.serena_log_level or "").strip().upper(),
            "serena_dashboard": model.serena_dashboard,
            "ports": auto_ports(index=len(old["projects"]), overrides=model.ports, frp=old["frp"]),
        }
        # every project gets its own door by default (adoption continuity):
        # named after the project, paired to it, own api_key inherited.
        # Non-ASCII / too-long project names get a legal derived name — a
        # Chinese project name must not break project creation.
        entry_name = derive_entry_name(name, old.get("entries") or [],
                                       index=len(old.get("entries") or []))
        entry = {
            "name": entry_name,
            "enabled": True,
            "api_key": model.api_key,
            "project": name,
            "ports": alloc_entry_ports(old),
            "oauth": {"pairing_code": "", "clients": []},
        }
        new = store.save({**old, "projects": old["projects"] + [project],
                          "entries": (old.get("entries") or []) + [entry]})
        errors = validate(new)
        if errors:
            store.save(old)
            raise HTTPException(400, "; ".join(errors))
        if model.start and model.enabled:
            manager.start_project_async(new, project)   # background: never block
        manager.sync_entries(new)
        manager._sync_tunnel(new)
        return {"projects": project_list(new), "entries": entry_list(new),
                "status": manager.status()}

    @router.put("/projects")
    def update_project(model: UpdateProjectModel) -> dict:
        old = store.load()
        target = next((p for p in old["projects"] if p["name"] == model.name), None)
        if target is None:
            raise HTTPException(404, f"工程不存在: {model.name}")
        if model.path is not None:
            target["path"] = model.path.strip()
        if model.enabled is not None:
            target["enabled"] = model.enabled
        if model.api_key is not None:
            target["api_key"] = model.api_key
        if model.serena_context is not None:
            target["serena_context"] = model.serena_context.strip() or "claude-code"
        if model.serena_mode is not None:
            target["serena_mode"] = model.serena_mode.strip()
        if model.serena_tool_timeout is not None:
            target["serena_tool_timeout"] = model.serena_tool_timeout
        if model.serena_excluded_tools is not None:
            target["serena_excluded_tools"] = _str_or_list(model.serena_excluded_tools)
        if model.serena_read_only is not None:
            target["serena_read_only"] = model.serena_read_only
        if model.serena_ignored_paths is not None:
            target["serena_ignored_paths"] = _str_or_list(model.serena_ignored_paths)
        if model.serena_log_level is not None:
            target["serena_log_level"] = model.serena_log_level.strip().upper()
        if model.serena_dashboard is not None:
            target["serena_dashboard"] = model.serena_dashboard
        if model.mcp_servers is not None:
            target["mcp_servers"] = model.mcp_servers
        if model.ports:
            target["ports"] = {**target["ports"], **model.ports}
        new = store.save(old)
        errors = validate(new)
        if errors:
            store.save(old)
            raise HTTPException(400, "; ".join(errors))
        manager.reconcile(old, new)
        return {"projects": project_list(new), "status": manager.status()}

    @router.delete("/projects")
    def delete_project(model: NameModel) -> dict:
        old = store.load()
        if not any(p["name"] == model.name for p in old["projects"]):
            raise HTTPException(404, f"工程不存在: {model.name}")
        # hard guard (not just UI): a deleted project must never leave an
        # entry pointing into the void
        bound = [e["name"] for e in old.get("entries") or []
                 if e.get("project") == model.name]
        if bound:
            raise HTTPException(
                409, f"工程 {model.name} 被入口 {'、'.join(bound)} 绑定 —— "
                     "请先删除该入口或把入口配对到其他工程,再删除工程")
        manager.stop_project(model.name)
        new = store.save({**old, "projects": [p for p in old["projects"] if p["name"] != model.name]})
        manager.sync_entries(new)
        manager._sync_tunnel(new)
        return {"projects": project_list(new), "entries": entry_list(new),
                "status": manager.status()}

    @router.post("/projects/start")
    def start_project(model: NameModel) -> dict:
        cfg = store.load()
        project = next((p for p in cfg["projects"] if p["name"] == model.name), None)
        if project is None:
            raise HTTPException(404, f"工程不存在: {model.name}")
        manager.start_project_async(cfg, project)   # background: never block
        return {"status": manager.status()}

    @router.post("/projects/stop")
    def stop_project(model: NameModel) -> dict:
        cfg = store.load()
        if not any(p["name"] == model.name for p in cfg["projects"]):
            raise HTTPException(404, f"工程不存在: {model.name}")
        manager.stop_project(model.name)
        return {"status": manager.status()}

    @router.post("/start")
    def start_all() -> dict:
        cfg = store.load()
        if not cfg["projects"]:
            raise HTTPException(400, "还没有配置任何工程")
        manager.start_all_async(cfg)   # background: never block
        return {"status": manager.status()}

    @router.post("/projects/test")
    def test_project(model: TestModel) -> dict:
        cfg = store.load()
        project = next((p for p in cfg["projects"] if p["name"] == model.name), None)
        if project is None:
            raise HTTPException(404, f"工程不存在: {model.name}")
        if model.kind not in ("mcp", "rest"):
            raise HTTPException(400, "测试类型必须是 mcp 或 rest")
        key = project.get("api_key", "")
        ep = generators.project_endpoints(cfg, project, manager.zrok_public_urls())
        local_url = (f"http://127.0.0.1:{project['ports']['gw_mcp']}/mcp"
                     if model.kind == "mcp"
                     else f"http://127.0.0.1:{project['ports']['gw_rest']}")
        if model.kind == "mcp":
            local = probe_mod.probe_mcp_url(local_url, key)
        else:
            local = probe_mod.probe_rest_url(local_url, key)
        remote = None
        if ep.get("via_tunnel") and not ep.get("tunnel_pending"):
            remote_url = ep["mcp"] if model.kind == "mcp" else ep["rest"]
            if remote_url and remote_url != local_url:
                if model.kind == "mcp":
                    remote = probe_mod.probe_mcp_url(remote_url, key)
                else:
                    remote = probe_mod.probe_rest_url(remote_url, key)
        ok = local["ok"] and (remote is None or remote["ok"])
        local_txt = (f"{local['summary']}({local['latency_ms']}ms)"
                     if local["ok"] else local["error"])
        summary = f"本地:{local_txt}"
        if remote is None:
            summary += ";公网:未启用隧道(仅本机/局域网可用)"
        elif remote["ok"]:
            summary += f";公网隧道:{remote['summary']}({remote['latency_ms']}ms)"
        else:
            summary += f";公网隧道:异常({remote['error']})"
        return {"kind": model.kind, "local": local, "remote": remote,
                "ok": ok, "summary": summary}

    # ------------------------------------------------------------------
    # Entry pool API (v0.6.37): CRUD + hot pairing + per-entry OAuth.
    # Entries own the public doors; OAuth moved here from projects (the
    # adoption migration carried every existing client/pairing code over).
    # ------------------------------------------------------------------

    @router.get("/entries")
    def get_entries() -> dict:
        cfg = store.load()
        return {"entries": entry_list(cfg)}

    @router.post("/entries")
    def add_entry(model: AddEntryModel) -> dict:
        old = store.load()
        name = model.name.strip()
        if not name:
            raise HTTPException(400, "入口名称必填")
        if not ENTRY_NAME_RE.match(name):
            raise HTTPException(
                400, "入口名称不合法:只能用字母/数字/下划线/连字符(1~32 位);"
                     "入口名创建后不可改,想换名请删除重建")
        if any(e.get("name") == name for e in old.get("entries") or []):
            raise HTTPException(409, f"入口名称已存在: {name}")
        if len(old.get("entries") or []) >= ENTRY_MAX:
            raise HTTPException(400, f"入口数量已达上限({ENTRY_MAX})")
        if model.project and not any(p["name"] == model.project
                                     for p in old["projects"]):
            raise HTTPException(404, f"配对的工程不存在: {model.project}")
        entry = {
            "name": name,
            "enabled": True,
            "api_key": model.api_key.strip(),
            "project": model.project,
            "ports": alloc_entry_ports(old),
            "oauth": {"pairing_code": "", "clients": []},
        }
        new = store.save({**old, "entries": (old.get("entries") or []) + [entry]})
        errors = validate(new)
        if errors:
            store.save(old)
            raise HTTPException(400, "; ".join(errors))
        manager.sync_entries(new)
        manager._sync_tunnel(new)
        return {"entries": entry_list(new), "status": manager.status()}

    @router.put("/entries/{name}")
    def update_entry(name: str, model: UpdateEntryModel) -> dict:
        old = store.load()
        e = _entry_or_404(old, name)

        def apply(entry: dict) -> None:
            if model.enabled is not None:
                entry["enabled"] = model.enabled
            if model.api_key is not None:
                entry["api_key"] = model.api_key.strip()
        target = next((e for e in old.get("entries") or []
                       if e.get("name") == name), None)
        apply(target)
        # validate BEFORE persisting: rolling back by re-saving the already
        # mutated dict would write the invalid state to disk
        errors = validate(old)
        if errors:
            raise HTTPException(400, "; ".join(errors))
        new = store.save(old)
        # hot path: pairing/label/api_key apply in place, sockets untouched
        manager.sync_entries(new)
        return {"entries": entry_list(new), "status": manager.status()}

    @router.put("/entries/{name}/pairing")
    def set_pairing(name: str, model: PairingModel) -> dict:
        old = store.load()
        _entry_or_404(old, name)
        project = (model.project or "").strip()
        if project and not any(p["name"] == project for p in old["projects"]):
            raise HTTPException(404, f"配对的工程不存在: {project}")
        target = next((e for e in old.get("entries") or []
                       if e.get("name") == name), None)
        target["project"] = project
        errors = validate(old)
        if errors:
            raise HTTPException(400, "; ".join(errors))
        new = store.save(old)
        # HOT switch: no gateway restart, tokens stay valid; the next request
        # already resolves to the new backend
        manager.apply_entry_pairing(new, name)
        return {"entries": entry_list(new), "status": manager.status(),
                "note": "已热切换:入口地址与密钥不变,正在进行的 MCP 会话需重新 initialize"}

    @router.delete("/entries/{name}")
    def delete_entry(name: str) -> dict:
        old = store.load()
        _entry_or_404(old, name)
        new = store.save({**old, "entries": [e for e in old.get("entries") or []
                                             if e.get("name") != name]})
        manager.sync_entries(new)
        manager._sync_tunnel(new)
        return {"entries": entry_list(new), "status": manager.status()}

    @router.get("/entries/{name}/briefing")
    def entry_briefing(name: str) -> dict:
        cfg = store.load()
        e = _entry_or_404(cfg, name)
        project = next((p for p in cfg["projects"]
                        if p["name"] == e.get("project")), None) \
            if e.get("project") else None
        endpoints = generators.entry_endpoints(cfg, e,
                                               zrok_urls=manager.zrok_public_urls())
        status = manager.status()
        if project is not None:
            project = dict(project,
                           status=status["projects"].get(project["name"], {}))
        text = build_entry_briefing(cfg, e, project, endpoints)
        return {"entry": name, "project": e.get("project", ""),
                "briefing": text}

    @router.post("/entries/test")
    def test_entry(model: EntryTestModel) -> dict:
        cfg = store.load()
        e = _entry_or_404(cfg, model.name)
        if model.kind not in ("mcp", "rest"):
            raise HTTPException(400, "测试类型必须是 mcp 或 rest")
        key = e.get("api_key", "")
        ep = generators.entry_endpoints(cfg, e, manager.zrok_public_urls())
        local_url = (f"http://127.0.0.1:{e['ports']['front_mcp']}/mcp"
                     if model.kind == "mcp"
                     else f"http://127.0.0.1:{e['ports']['front_rest']}")
        if model.kind == "mcp":
            local = probe_mod.probe_mcp_url(local_url, key)
        else:
            local = probe_mod.probe_rest_url(local_url, key)
        remote = None
        if ep.get("via_tunnel") and not ep.get("tunnel_pending"):
            remote_url = ep["mcp"] if model.kind == "mcp" else ep["rest"]
            if remote_url and remote_url != local_url:
                if model.kind == "mcp":
                    remote = probe_mod.probe_mcp_url(remote_url, key)
                else:
                    remote = probe_mod.probe_rest_url(remote_url, key)
        ok = local["ok"] and (remote is None or remote["ok"])
        local_txt = (f"{local['summary']}({local['latency_ms']}ms)"
                     if local["ok"] else local["error"])
        summary = f"本地:{local_txt}"
        if remote is None:
            summary += ";公网:未启用隧道(仅本机/局域网可用)"
        elif remote["ok"]:
            summary += f";公网隧道:{remote['summary']}({remote['latency_ms']}ms)"
        else:
            summary += f";公网隧道:异常({remote['error']})"
        return {"kind": model.kind, "entry": model.name, "local": local,
                "remote": remote, "ok": ok, "summary": summary}

    # --- per-entry OAuth (default client / clients / pairing code) ---

    @router.get("/entries/{name}/oauth")
    def get_entry_oauth(name: str) -> dict:
        cfg = store.load()
        e = _entry_or_404(cfg, name)
        oauth = e.get("oauth") or {}
        default_client = next(
            (c for c in oauth.get("clients") or [] if c.get("default")), None)
        if default_client is None:
            import secrets as _secrets
            existing = {c.get("client_id")
                        for c in oauth.get("clients") or []}
            cid = "codebridge-default"
            while cid in existing:
                cid = "codebridge-default-" + _secrets.token_hex(2)
            default_client = {"client_id": cid,
                              "client_secret": _secrets.token_urlsafe(24),
                              "name": "默认客户端",
                              "kind": "manual",
                              "default": True,
                              "created": time.strftime("%Y-%m-%d %H:%M")}
            store.upsert_entry_oauth_client(name, default_client)
            manager.sync_entry_oauth(name)
        clients = []
        for c in oauth.get("clients") or []:
            if c.get("default"):
                continue
            clients.append({"client_id": c.get("client_id", ""),
                            "name": c.get("name", ""),
                            "kind": c.get("kind", "manual"),
                            "created": c.get("created", ""),
                            "linked": bool(c.get("refresh_hashes"))})
        return {"pairing_code": oauth.get("pairing_code") or "",
                "default": {"client_id": default_client.get("client_id", ""),
                            "client_secret": default_client.get("client_secret", ""),
                            "name": default_client.get("name", "")},
                "clients": clients,
                "running": manager.status().get("entries", {}).get(
                    name, {}).get("gateway", False)}

    @router.post("/entries/{name}/oauth/clients")
    def add_entry_oauth_client(name: str, model: OAuthClientModel) -> dict:
        _entry_or_404(store.load(), name)
        cid = model.client_id.strip()
        from .config_store import OAUTH_CLIENT_ID_RE
        if not OAUTH_CLIENT_ID_RE.match(cid):
            raise HTTPException(400, "client_id 不合法:4~64 位字母/数字/下划线/连字符")
        client = {"client_id": cid,
                  "client_secret": (model.client_secret or "").strip(),
                  "name": (model.name or "").strip()[:60],
                  "kind": "manual",
                  "created": time.strftime("%Y-%m-%d %H:%M")}
        store.upsert_entry_oauth_client(name, client)
        manager.sync_entry_oauth(name)
        return {"ok": True}

    @router.delete("/entries/{name}/oauth/clients/{client_id}")
    def remove_entry_oauth_client(name: str, client_id: str) -> dict:
        e = _entry_or_404(store.load(), name)
        if any(c.get("default") and c.get("client_id") == client_id
               for c in (e.get("oauth") or {}).get("clients") or []):
            raise HTTPException(400, "默认客户端不能吊销,需要时用「换一个 secret」作废旧凭证")
        removed = store.remove_entry_oauth_client(name, client_id)
        manager.sync_entry_oauth(name)
        return {"ok": True, "removed": removed}

    @router.post("/entries/{name}/oauth/default/rotate")
    def rotate_entry_default_client(name: str) -> dict:
        import secrets as _secrets
        e = _entry_or_404(store.load(), name)
        oauth = e.get("oauth") or {}
        target = next(
            (c for c in oauth.get("clients") or [] if c.get("default")), None)
        if target is None:
            target = {"client_id": "codebridge-default", "name": "默认客户端",
                      "kind": "manual", "default": True}
        target = dict(target)
        target["client_secret"] = _secrets.token_urlsafe(24)
        store.upsert_entry_oauth_client(name, target)
        manager.sync_entry_oauth(name)
        return {"client_id": target["client_id"],
                "client_secret": target["client_secret"]}

    @router.post("/entries/{name}/oauth/pairing")
    def rotate_entry_pairing(name: str) -> dict:
        _entry_or_404(store.load(), name)
        import secrets as _secrets
        code = "-".join(_secrets.token_hex(2) for _ in range(2)).upper()
        store.set_entry_pairing_code(name, code)
        manager.sync_entry_oauth(name)
        return {"pairing_code": code}

    @router.post("/mcp_servers/test")
    def test_mcp_server(model: TestServerModel) -> dict:
        """Probe one registered external MCP source: real MCP handshake plus
        tools/list, so the UI can show reachability AND the tool inventory
        before any agent is connected."""
        cfg = store.load()
        srv = next((s for s in (cfg.get("mcp_servers") or [])
                    if s.get("name") == model.name), None)
        if srv is None:
            raise HTTPException(404, f"未知的外部 MCP: {model.name}")
        transport = (srv.get("transport") or "").strip()
        if transport == "http":
            result = probe_mod.probe_mcp_url(
                (srv.get("url") or "").strip(), api_key="", timeout=15,
                extra_headers=srv.get("headers") or None,
                verify_tls=not bool(srv.get("insecure_tls")))
        else:
            cmd = generators.stdio_command(srv)
            # uv runs with the configured PyPI mirror so uvx-based servers
            # survive mainland networks (same env the hub would use)
            result = probe_mod.probe_mcp_stdio(cmd, env=generators.uv_env(cfg), timeout=25)
        result["name"] = model.name
        return result

    @router.post("/stop")
    def stop_all() -> dict:
        manager.stop_all()
        return {"status": manager.status()}

    @router.get("/status")
    def status() -> dict:
        st = manager.status()
        # endpoints change independently of process state (e.g. a zrok share
        # URL resolves seconds after boot), so the UI poll must carry them
        # too — cards otherwise stay blank/stale until a full page reload
        cfg = store.load()
        urls = manager.zrok_public_urls()
        st["endpoints"] = {
            p["name"]: generators.project_endpoints(cfg, p, zrok_urls=urls)
            for p in cfg["projects"]
        }
        st["entry_endpoints"] = {
            e["name"]: generators.entry_endpoints(cfg, e, zrok_urls=urls)
            for e in cfg.get("entries") or []
        }
        return st

    @router.get("/projects/{name}/briefing")
    def project_briefing(name: str) -> dict:
        cfg = store.load()
        project = next((p for p in cfg["projects"] if p["name"] == name), None)
        if project is None:
            raise HTTPException(404, "工程不存在")
        urls = manager.zrok_public_urls()
        # the entry is the real front door now: if an enabled entry is paired
        # to this project, its briefing (entry addresses + entry api_key) is
        # what an agent must follow; the legacy project briefing stays as the
        # fallback for entries-less configs
        entry = next((e for e in cfg.get("entries") or []
                      if e.get("project") == name and e.get("enabled", True)),
                     None)
        if entry is not None:
            endpoints = generators.entry_endpoints(cfg, entry, zrok_urls=urls)
            return {"project": name, "entry": entry["name"],
                    "briefing": build_entry_briefing(
                        cfg, entry, project, endpoints)}
        endpoints = generators.project_endpoints(cfg, project, zrok_urls=urls)
        enriched = dict(project,
                        status=manager.status()["projects"].get(name, {}))
        return {"project": name, "briefing": build_briefing(cfg, enriched, endpoints)}

    @router.get("/logs")
    def logs(project: str = "", comp: str = "", entry: str | None = None) -> dict:
        # project must stay OPTIONAL: the entry logs panel sends
        # ?entry=<name>&comp=gateway with no project (entry-scoped access
        # records), and a required project made that modal a 422
        if entry:
            # entry-scoped panel: access records of the entry gateways and
            # the per-entry zrok share processes (key entry:{name}:zrok_*)
            if comp not in ("gateway", "access", "zrok_mcp", "zrok_rest"):
                raise HTTPException(404, "未知组件")
            if comp in ("gateway", "access"):
                lines = _format_access(query_access(limit=200, entry=entry))
            else:
                lines = manager.logs(f"entry:{entry}", comp)
            return {"project": entry, "comp": comp, "lines": lines}
        if comp not in ("serena", "mcpo", "frpc", "zrok_mcp", "zrok_rest",
                        "cloudflared", "gateway", "access"):
            raise HTTPException(404, "未知组件")
        if comp == "cloudflared":
            # single machine-wide process: the log key has no project prefix
            return {"project": "", "comp": comp,
                    "lines": manager.logs("", "cloudflared")}
        if comp in ("gateway", "access"):
            lines = _format_access(query_access(limit=200, project=project))
            if not lines:
                lines = ["（暂无访问记录 —— 网关每收到一个请求就记一行；"
                         "也可在「访问记录」里看完整表格）"]
            return {"project": project, "comp": comp, "lines": lines}
        return {"project": project, "comp": comp, "lines": manager.logs(project, comp)}

    @router.get("/check")
    def check() -> dict:
        return run_checks(store.load())

    @router.get("/envcheck")
    def envcheck() -> dict:
        """One-glance health strip for the UI: every link of the chain,
        each with ok/detail in plain language. The point is that the USER
        should never have to play detective across logs and folders."""
        from . import paths
        from .process_manager import zrok_env_enabled

        cfg = store.load()
        items: list[dict] = []

        def add(name: str, ok: bool, detail: str = "") -> None:
            items.append({"name": name, "ok": bool(ok), "detail": detail})

        def bundled_exists(name: str) -> bool:
            p = Path(paths.bundled(name))
            return p.exists() or bool(shutil.which(p))

        # --- portable layout (zero-download launch depends on these) ---
        rt = generators.runtime_python()
        add("便携运行时", rt is not None,
            rt or "缺 bundled\\runtime\\python.exe —— 会回退到 uv 联网下载依赖")
        add("启动器", Path(paths.bundled("entry_runner.py")).exists(),
            "bundled\\entry_runner.py")
        for tool, label in (("serena", "Serena 预装包"), ("mcpo", "mcpo 预装包")):
            d = Path(paths.bundled(f"{tool}_pkg"))
            add(label, d.is_dir(), str(d) if d.is_dir() else f"缺 {tool}_pkg 目录")

        # --- tunnel chain (this is where '看不到远程地址' comes from) ---
        provider = generators.tunnel_provider(cfg)
        if provider is None:
            add("隧道", False, "frp / zrok / cloudflare 都未启用 —— 卡片只能显示本机地址")
        else:
            add("隧道 provider", True, provider)
        st = manager.status()
        zst = st.get("zrok") or {}
        if provider == "zrok":
            add("zrok2.exe", bundled_exists(generators.zrok_binary()),
                generators.zrok_binary())
            add("zrok 环境", zrok_env_enabled(),
                "已 enable" if zrok_env_enabled() else
                "未 enable(~/.zrok2/environment.json 不存在;token 填了才会自动 enable)")
            # NOTE: status()['zrok']['running'] is a BOOLEAN; the live count lives in 'shares'
            shares, total = zst.get("shares", 0), zst.get("total", 0)
            if zst.get("error"):
                add("zrok share 进程", False, zst["error"])
            else:
                add("zrok share 进程", shares == total and total > 0,
                    f"{shares}/{total} 运行中")
            urls = zst.get("urls") or {}
            n = sum(len(v) for v in urls.values())
            enabled_entries = [e for e in cfg.get("entries") or []
                               if e.get("enabled", True)]
            expect = 2 * len(enabled_entries)
            add("zrok 公网地址", n == expect and expect > 0,
                f"{n}/{expect} 个(每入口 2 个: MCP + REST)" if expect else "无启用入口")
        frp = cfg["frp"]
        if provider == "frp":
            add("frpc.exe", bundled_exists(paths.bundled("frpc.exe")),
                paths.bundled("frpc.exe"))
            add("frpc 进程", bool(st.get("frpc")),
                "运行中" if st.get("frpc") else "未运行")
            add("frps 服务器地址", bool(frp.get("server_addr")),
                frp.get("server_addr") or "未填写")
        cfst = st.get("cloudflare") or {}
        if provider == "cloudflare":
            add("cloudflared.exe", bundled_exists(generators.cloudflare_binary()),
                generators.cloudflare_binary())
            if cfst.get("error"):
                add("cloudflared 隧道", False, cfst["error"])
            else:
                add("cloudflared 隧道",
                    bool(cfst.get("running")) and bool(cfst.get("ready")),
                    "边缘就绪" if cfst.get("ready") else
                    ("进程运行中,正在连接 Cloudflare 边缘" if cfst.get("running")
                     else "未运行"))
            urls = cfst.get("urls") or {}
            n = sum(len(v) for v in urls.values())
            enabled_entries = [e for e in cfg.get("entries") or []
                               if e.get("enabled", True)]
            expect = 2 * len(enabled_entries)
            add("公网地址", n == expect and expect > 0,
                f"{n}/{expect} 个(每入口 2 个: MCP + REST)" if expect else "无启用入口")

        # --- external MCP aggregation ---
        ext = [s for s in (cfg.get("mcp_servers") or []) if s.get("enabled", True)]
        hub_projects = [p["name"] for p in cfg["projects"] if p.get("mcp_servers")]
        if ext or hub_projects:
            add("外部 MCP", bool(ext),
                f"{len(ext)} 个已启用" if ext else "配置了引用但没有已启用的外部 MCP")
            # reachability, not just "configured": a dead source silently
            # contributes zero tools to the hub, which used to be invisible.
            # http sources get a real handshake probe; stdio sources get a
            # cheap command-existence check (full spawn probing belongs to
            # the per-source test button, not the boot health check)
            dead = []
            now = time.monotonic()
            for s in ext:
                name = s.get("name") or "?"
                cached = _reach_cache.get(name)
                if cached and now - cached[0] < _REACH_TTL:
                    if not cached[1]:
                        dead.append(name)
                    continue
                if (s.get("transport") or "").strip() == "http":
                    r = probe_mod.probe_mcp_url((s.get("url") or "").strip(),
                                                api_key="", timeout=5,
                                                extra_headers=s.get("headers") or None,
                                                verify_tls=not bool(s.get("insecure_tls")))
                    ok = bool(r.get("ok"))
                else:
                    cmd = generators.stdio_command(s)
                    ok = bool(cmd) and shutil.which(cmd[0]) is not None
                _reach_cache[name] = (now, ok)
                if not ok:
                    dead.append(name)
            n = len(ext)
            add("外部源可达", not dead,
                f"{n - len(dead)}/{n} 可达" if not dead
                else f"不可达: {', '.join(dead)}(点该源的『测试』看第一现场原因)")
            st_projects = st["projects"]
            hub_running = sum(
                1 for n in hub_projects
                if (st_projects.get(n, {}).get("hub") or False)
            )
            add("外部 MCP hub 进程", hub_running == len(hub_projects) and bool(hub_projects),
                f"{hub_running}/{len(hub_projects)} 运行中" if hub_projects else "无工程引用外部 MCP")

        # --- entry gateways (the front doors; projects behind them are
        # judged by their own items below) ---
        entries = cfg.get("entries") or []
        if entries:
            est = st.get("entries") or {}
            bad = []
            for e in entries:
                en = e["name"]
                if not e.get("enabled", True):
                    continue  # intentionally off: not a health problem
                s = est.get(en) or {}
                if s.get("state") == "error" or not s.get("gateway"):
                    err = s.get("error") or "网关未运行"
                    bad.append(f"{en}: {err}")
            add("入口网关", not bad,
                f"{len(entries) - len(bad)}/{len(entries)} 正常" if not bad
                else f"{len(entries) - len(bad)}/{len(entries)} 正常 — " + "; ".join(bad))

        # --- per-project process state ---
        for p in cfg["projects"]:
            s = st["projects"].get(p["name"], {})
            ready = s.get("ready") or {}
            ok = bool(ready.get("serena")) and bool(ready.get("mcpo"))
            add(f"工程 {p['name']}", ok,
                "就绪" if ok else "未就绪(启动中或启动失败,看卡片日志标签页)")

        return {"version": __version__, "items": items,
                "all_ok": all(i["ok"] for i in items)}

    @router.get("/tunnel")
    def tunnel() -> dict:
        cfg = store.load()
        provider = generators.tunnel_provider(cfg)
        if provider == "zrok":
            st = manager.status().get("zrok", {})
            return {
                "provider": "zrok",
                "ok": bool(st.get("running")),
                "running": bool(st.get("running")),
                "retrying": bool(st.get("retrying")),
                "urls": manager.zrok_public_urls(),
                "error": st.get("error", ""),
                "output": f"zrok shares: {st.get('shares', 0)}/{st.get('total', 0)} running",
            }
        if provider == "cloudflare":
            st = manager.status().get("cloudflare", {})
            ready = bool(st.get("ready"))
            return {
                "provider": "cloudflare",
                "ok": bool(st.get("running")),
                "running": bool(st.get("running")),
                "ready": ready,
                "retrying": bool(st.get("retrying")),
                "urls": st.get("urls") or {},
                "error": st.get("error", ""),
                "output": ("cloudflared: edge ready" if ready
                           else "cloudflared: connecting to the edge..."),
            }
        data = frpc_status(cfg)
        data["provider"] = "frp"
        return data

    @router.post("/tunnel/cloudflare/verify")
    def tunnel_cf_verify(model: CfVerifyModel) -> dict:
        """Dry-run of the cloudflared control plane, step by step, WRITES
        NOTHING (no tunnel create, no DNS records): the settings page lights
        each step green/red so a bad token or an un-hosted domain is named
        before it can fail inside a save."""
        cfg = store.load()
        cf = cfg.get("cloudflare") or {}
        token = (model.api_token or (cf.get("api_token") or "")).strip()
        domain = (model.domain or (cf.get("domain") or "")).strip()
        steps: list[dict] = []
        if not token or not domain:
            return {"steps": [{"name": "字段检查", "ok": False,
                               "detail": "API Token 和域名都要填"}], "ok": False}
        try:
            cf_api.verify_token(token)
            steps.append({"name": "API token", "ok": True, "detail": "有效"})
        except CloudflareError as exc:
            steps.append({"name": "API token", "ok": False, "detail": str(exc)})
            return {"steps": steps, "ok": False}
        try:
            accounts = cf_api.list_accounts(token)
            if not accounts:
                raise CloudflareError("token 看不到任何账号(检查账号范围)")
            steps.append({"name": "账号访问", "ok": True,
                          "detail": accounts[0].get("name") or accounts[0]["id"]})
        except CloudflareError as exc:
            steps.append({"name": "账号访问", "ok": False, "detail": str(exc)})
            return {"steps": steps, "ok": False}
        zone = None
        try:
            zone = cf_api.get_zone(token, domain)
            if not zone:
                raise CloudflareError(
                    f"域名 {domain} 未托管在这个 Cloudflare 账号下")
            steps.append({"name": "域名 zone", "ok": True,
                          "detail": f"{zone['name']} (状态 {zone.get('status', '?')})"})
        except CloudflareError as exc:
            steps.append({"name": "域名 zone", "ok": False, "detail": str(exc)})
            return {"steps": steps, "ok": False}
        try:
            existing = cf_api.find_tunnel(token, accounts[0]["id"])
            n_entries = len(generators.enabled_entries(cfg))
            steps.append({
                "name": "隧道", "ok": True,
                "detail": (f"已存在 codebridge 隧道,保存时将复用" if existing
                           else "尚无 codebridge 隧道,保存时将自动创建"),
            })
            steps.append({
                "name": "DNS", "ok": True,
                "detail": f"将为 {n_entries} 个入口各建 2 条 CNAME(已存在的自动跳过)",
            })
        except CloudflareError as exc:
            steps.append({"name": "隧道", "ok": False, "detail": str(exc)})
            return {"steps": steps, "ok": False}
        return {"steps": steps, "ok": all(s["ok"] for s in steps)}

    @router.post("/tunnel/rebuild")
    def tunnel_rebuild() -> dict:
        """Settings button: stop every tunnel process and sync from scratch
        (zrok re-enables the environment, shares are recreated). Synchronous
        like the config-save path; enable runs in-process with a 120s cap."""
        manager.rebuild_tunnel(store.load())
        return tunnel()

    @router.get("/diagnostics")
    def diagnostics() -> dict:
        return collect_diagnostics(store, manager)

    @router.get("/access")
    def access(limit: int = 100, project: str | None = None,
               entry: str | None = None) -> dict:
        data = query_access(min(limit, 500), project, entry)
        data["blocked_ips"] = store.load()["security"].get("blocked_ips", [])
        return data

    @router.post("/access/block")
    def block_ip(model: NameModel) -> dict:
        ip = model.name.strip()
        if not ip:
            raise HTTPException(400, "缺少 IP")
        cfg = store.load()
        blocked = cfg["security"].setdefault("blocked_ips", [])
        if ip not in blocked:
            blocked.append(ip)
        store.save(cfg)
        manager.set_blocked(blocked)
        return {"blocked_ips": blocked}

    @router.post("/access/unblock")
    def unblock_ip(model: NameModel) -> dict:
        cfg = store.load()
        blocked = cfg["security"].setdefault("blocked_ips", [])
        if model.name in blocked:
            blocked.remove(model.name)
        store.save(cfg)
        manager.set_blocked(blocked)
        return {"blocked_ips": blocked}

    @router.post("/access/clear")
    def clear_access() -> dict:
        clear_access_log()
        return {"cleared": True}

    @router.get("/preview/frpc")
    def preview_frpc() -> dict:
        return {"toml": generators.render_frpc_toml(store.load())}

    @router.get("/update/check")
    def update_check() -> dict:
        """Contact GitHub for the latest release and pick the matching
        incremental patch asset for the RUNNING version. Network errors
        surface as a 502 with an actionable message, never a hang."""
        try:
            return updater_mod.check_update()
        except Exception as e:
            raise HTTPException(
                502, f"无法连接 GitHub 检查更新({e})— 可到 Release 页面手动下载")

    @router.post("/update/apply")
    def update_apply(model: UpdateApplyModel) -> dict:
        """Download the patch, verify + stage it, then spawn the detached
        helper which finishes the swap after this process exits and
        relaunches CodeBridge.exe. Packaged (frozen) builds only."""
        if not getattr(sys, "frozen", False):
            raise HTTPException(400, "在线升级仅支持打包版 — 开发环境请用 git")
        runtime_py = base_dir() / "bundled" / "runtime" / "python.exe"
        helper = base_dir() / "_internal" / "update_helper.py"
        if not runtime_py.is_file() or not helper.is_file():
            raise HTTPException(500, "安装目录不完整(bundled/runtime 或 "
                                     "_internal/update_helper.py 缺失)— "
                                     "请下载完整包")
        tmp = base_dir() / ".update_download"
        try:
            patch_zip = updater_mod.download(model.url, tmp / "patch.zip")
            result = updater_mod.apply_patch(patch_zip, base_dir(),
                                             spawn_helper=True)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(502, f"下载或校验补丁失败({e})")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | \
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [str(runtime_py), str(helper), str(os.getpid()),
             result["staging"], str(base_dir())],
            cwd=str(base_dir()), creationflags=flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        # the helper waits for THIS process; give the HTTP response time to
        # flush, then stop children and exit so the swap can happen
        def _finish():
            try:
                manager.shutdown()
            except Exception:
                pass
            os._exit(0)
        threading.Timer(2.0, _finish).start()
        return {"ok": True, "note": "补丁已校验并就绪 — 应用即将退出并自动完成"
                                    "升级后重启,请稍候"}

    return router
