from __future__ import annotations

import argparse
import atexit
import threading

import uvicorn

from .api import build_router
from .config_store import ConfigStore
from .paths import resource_dir
from .process_manager import ProcessManager


def create_app():
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles

    store = ConfigStore()
    manager = ProcessManager()
    app = FastAPI(title="CodeBridge", docs_url=None, redoc_url=None)
    app.include_router(build_router(store, manager))
    app.mount("/", StaticFiles(directory=str(resource_dir() / "web"), html=True), name="web")
    atexit.register(manager.shutdown)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true", help="run without a GUI window")
    args = parser.parse_args()

    from .config_store import ConfigStore

    port = ConfigStore().load()["ports"]["app"]

    if args.headless:
        uvicorn.run(create_app(), host="127.0.0.1", port=port)
        return

    threading.Thread(
        target=lambda: uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning"),
        daemon=True,
    ).start()

    import webview

    webview.create_window("CodeBridge", f"http://127.0.0.1:{port}", width=900, height=680)
    webview.start()


if __name__ == "__main__":
    main()
