from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import generators
from .checks import run_checks
from .config_store import auto_ports, validate
from .config_store import ConfigStore
from .diagnostics import collect as collect_diagnostics
from .gateway import clear_access_log, query_access
from .process_manager import ProcessManager
from .tunnel import frpc_status
from .version import __version__


class ConfigModel(BaseModel):
    model_config = {"extra": "allow"}


class NameModel(BaseModel):
    name: str


class AddProjectModel(BaseModel):
    name: str
    path: str
    enabled: bool = True
    api_key: str = ""
    serena_context: str = ""
    start: bool = True
    ports: dict | None = None


class UpdateProjectModel(BaseModel):
    name: str
    path: str | None = None
    enabled: bool | None = None
    api_key: str | None = None
    serena_context: str | None = None
    ports: dict | None = None


def build_router(store: ConfigStore, manager: ProcessManager) -> APIRouter:
    router = APIRouter(prefix="/api")

    def project_list(cfg: dict) -> list[dict]:
        status = manager.status()["projects"]
        return [
            {
                "name": p["name"],
                "path": p["path"],
                "enabled": p.get("enabled", True),
                "api_key": p.get("api_key", ""),
                "serena_context": p.get("serena_context", ""),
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
        return {"config": cfg, "validation": validate(cfg), "projects": project_list(cfg)}

    @router.put("/config")
    def put_config(model: ConfigModel) -> dict:
        old = store.load()
        new = store.save(model.model_dump())
        errors = validate(new)
        if errors:
            store.save(old)
            raise HTTPException(400, "; ".join(errors))
        manager.set_blocked(new["security"].get("blocked_ips", []))
        manager.reconcile(old, new)
        return {"config": new, "validation": [],
                "projects": project_list(new), "status": manager.status()}

    @router.post("/projects")
    def add_project(model: AddProjectModel) -> dict:
        old = store.load()
        name = model.name.strip()
        if not name:
            raise HTTPException(400, "name is required")
        if any(p["name"] == name for p in old["projects"]):
            raise HTTPException(409, f"project name already exists: {name}")
        if not model.path.strip():
            raise HTTPException(400, "path is required")
        project = {
            "name": name,
            "path": model.path.strip(),
            "enabled": model.enabled,
            "api_key": model.api_key,
            "serena_context": model.serena_context.strip() or "claude-code",
            "ports": auto_ports(index=len(old["projects"]), overrides=model.ports, frp=old["frp"]),
        }
        new = store.save({**old, "projects": old["projects"] + [project]})
        errors = validate(new)
        if errors:
            store.save(old)
            raise HTTPException(400, "; ".join(errors))
        if model.start and model.enabled:
            manager.start_project(new, project)
        manager._sync_tunnel(new)
        return {"projects": project_list(new), "status": manager.status()}

    @router.put("/projects")
    def update_project(model: UpdateProjectModel) -> dict:
        old = store.load()
        target = next((p for p in old["projects"] if p["name"] == model.name), None)
        if target is None:
            raise HTTPException(404, f"project not found: {model.name}")
        if model.path is not None:
            target["path"] = model.path.strip()
        if model.enabled is not None:
            target["enabled"] = model.enabled
        if model.api_key is not None:
            target["api_key"] = model.api_key
        if model.serena_context is not None:
            target["serena_context"] = model.serena_context.strip() or "claude-code"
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
            raise HTTPException(404, f"project not found: {model.name}")
        manager.stop_project(model.name)
        new = store.save({**old, "projects": [p for p in old["projects"] if p["name"] != model.name]})
        manager._sync_tunnel(new)
        return {"projects": project_list(new), "status": manager.status()}

    @router.post("/projects/start")
    def start_project(model: NameModel) -> dict:
        cfg = store.load()
        project = next((p for p in cfg["projects"] if p["name"] == model.name), None)
        if project is None:
            raise HTTPException(404, f"project not found: {model.name}")
        manager.start_project(cfg, project)
        return {"status": manager.status()}

    @router.post("/projects/stop")
    def stop_project(model: NameModel) -> dict:
        manager.stop_project(model.name)
        return {"status": manager.status()}

    @router.post("/start")
    def start_all() -> dict:
        cfg = store.load()
        if not cfg["projects"]:
            raise HTTPException(400, "no projects configured")
        manager.start_all(cfg)
        return {"status": manager.status()}

    @router.post("/stop")
    def stop_all() -> dict:
        manager.stop_all()
        return {"status": manager.status()}

    @router.get("/status")
    def status() -> dict:
        return manager.status()

    @router.get("/logs")
    def logs(project: str, comp: str) -> dict:
        if comp not in ("serena", "mcpo", "frpc", "zrok_mcp", "zrok_rest"):
            raise HTTPException(404, "unknown component")
        return {"project": project, "comp": comp, "lines": manager.logs(project, comp)}

    @router.get("/check")
    def check() -> dict:
        return run_checks(store.load())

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
                "urls": manager.zrok_public_urls(),
                "error": st.get("error", ""),
                "output": f"zrok shares: {st.get('shares', 0)}/{st.get('total', 0)} running",
            }
        data = frpc_status(cfg)
        data["provider"] = "frp"
        return data

    @router.get("/diagnostics")
    def diagnostics() -> dict:
        return collect_diagnostics(store, manager)

    @router.get("/access")
    def access(limit: int = 100, project: str | None = None) -> dict:
        data = query_access(min(limit, 500), project)
        data["blocked_ips"] = store.load()["security"].get("blocked_ips", [])
        return data

    @router.post("/access/block")
    def block_ip(model: NameModel) -> dict:
        ip = model.name.strip()
        if not ip:
            raise HTTPException(400, "ip is required")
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

    return router
