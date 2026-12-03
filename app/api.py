from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import generators
from .config_store import ConfigStore
from .process_manager import ProcessManager


class ConfigModel(BaseModel):
    model_config = {"extra": "allow"}


def build_router(store: ConfigStore, manager: ProcessManager) -> APIRouter:
    router = APIRouter(prefix="/api")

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

    @router.post("/start")
    def start() -> dict:
        cfg = store.load()
        if not cfg.get("project_path"):
            raise HTTPException(400, "project_path is required")
        manager.start_all(cfg)
        return {"status": manager.status()}

    @router.post("/stop")
    def stop() -> dict:
        manager.stop_all()
        return {"status": manager.status()}

    @router.get("/status")
    def status() -> dict:
        return {"status": manager.status()}

    @router.get("/logs/{name}")
    def logs(name: str) -> dict:
        return {"name": name, "lines": manager.logs(name)}

    @router.get("/preview/frpc")
    def preview_frpc() -> dict:
        return {"toml": generators.render_frpc_toml(store.load())}

    return router
