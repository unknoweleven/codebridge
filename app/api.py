from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import generators
from .checks import run_checks
from .config_store import ConfigStore
from .diagnostics import collect as collect_diagnostics
from .gateway import clear_access_log, query_access
from .process_manager import ProcessManager
from .tunnel import frpc_status
from .version import __version__


class ConfigModel(BaseModel):
    model_config = {"extra": "allow"}


class PathModel(BaseModel):
    path: str


def build_router(store: ConfigStore, manager: ProcessManager) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/version")
    def get_version() -> dict:
        return {"version": __version__}

    @router.get("/config")
    def get_config() -> dict:
        cfg = store.load()
        return {"config": cfg, "commands": generators.preview_commands(cfg)}

    @router.put("/config")
    def put_config(model: ConfigModel) -> dict:
        if manager.status():
            raise HTTPException(409, "stop running services before changing config")
        cfg = store.save(model.model_dump())
        return {"config": cfg, "commands": generators.preview_commands(cfg)}

    @router.get("/projects")
    def get_projects() -> dict:
        cfg = store.load()
        return {"projects": cfg["projects"], "active": cfg["active_project"]}

    @router.post("/projects")
    def add_project(model: PathModel) -> dict:
        cfg = store.load()
        path = model.path.strip()
        if not path:
            raise HTTPException(400, "path is required")
        if path not in cfg["projects"]:
            cfg["projects"].append(path)
        if not cfg["active_project"]:
            cfg["active_project"] = path
        store.save(cfg)
        return {"projects": cfg["projects"], "active": cfg["active_project"]}

    @router.delete("/projects")
    def remove_project(model: PathModel) -> dict:
        cfg = store.load()
        path = model.path.strip()
        if path in cfg["projects"]:
            cfg["projects"].remove(path)
        if cfg["active_project"] == path:
            cfg["active_project"] = cfg["projects"][0] if cfg["projects"] else ""
        store.save(cfg)
        return {"projects": cfg["projects"], "active": cfg["active_project"]}

    @router.post("/projects/activate")
    def activate_project(model: PathModel) -> dict:
        cfg = store.load()
        if model.path not in cfg["projects"]:
            raise HTTPException(404, "project not found")
        cfg["active_project"] = model.path
        store.save(cfg)
        restarted = False
        if manager.status():
            manager.start_all(cfg)
            restarted = True
        return {
            "projects": cfg["projects"],
            "active": cfg["active_project"],
            "restarted": restarted,
        }

    @router.post("/start")
    def start() -> dict:
        cfg = store.load()
        if not cfg.get("active_project"):
            raise HTTPException(400, "no active project: add one first")
        cfg["project_path"] = cfg["active_project"]
        manager.start_all(cfg)
        return {"status": manager.status(), "ready": manager.readiness()}

    @router.post("/stop")
    def stop() -> dict:
        manager.stop_all()
        return {"status": manager.status()}

    @router.get("/status")
    def status() -> dict:
        return {"status": manager.status(), "ready": manager.readiness()}

    @router.get("/logs/{name}")
    def logs(name: str) -> dict:
        if name not in ("serena", "mcpo", "frpc"):
            raise HTTPException(404, "unknown component")
        return {"name": name, "lines": manager.logs(name)}

    @router.get("/check")
    def check() -> dict:
        return run_checks(store.load())

    @router.get("/tunnel")
    def tunnel() -> dict:
        return frpc_status(store.load())

    @router.get("/diagnostics")
    def diagnostics() -> dict:
        return collect_diagnostics(store, manager)

    @router.get("/access")
    def access(limit: int = 100) -> dict:
        data = query_access(min(limit, 500))
        cfg = store.load()
        data["blocked_ips"] = cfg.get("blocked_ips", [])
        return data

    @router.post("/access/block")
    def block_ip(model: PathModel) -> dict:
        ip = model.path.strip()
        if not ip:
            raise HTTPException(400, "ip is required")
        cfg = store.load()
        if ip not in cfg["blocked_ips"]:
            cfg["blocked_ips"].append(ip)
        store.save(cfg)
        if manager.gateway:
            manager.blocked_ips.add(ip)
        return {"blocked_ips": cfg["blocked_ips"]}

    @router.post("/access/unblock")
    def unblock_ip(model: PathModel) -> dict:
        cfg = store.load()
        if model.path in cfg["blocked_ips"]:
            cfg["blocked_ips"].remove(model.path)
        store.save(cfg)
        if manager.gateway:
            manager.blocked_ips.discard(model.path)
        return {"blocked_ips": cfg["blocked_ips"]}

    @router.post("/access/clear")
    def clear_access() -> dict:
        clear_access_log()
        return {"cleared": True}

    @router.get("/preview/frpc")
    def preview_frpc() -> dict:
        return {"toml": generators.render_frpc_toml(store.load())}

    return router
