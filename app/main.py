from __future__ import annotations

import argparse
import atexit
import base64
import threading

import uvicorn
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from .api import build_router
from .config_store import ConfigStore
from .paths import resource_dir
from .process_manager import ProcessManager
from .tray import start_tray
from .version import __version__


def _basic_header(password: str) -> str:
    token = base64.b64encode(f"user:{password}".encode()).decode()
    return f"Basic {token}"


def create_app(store: ConfigStore, manager: ProcessManager) -> FastAPI:
    app = FastAPI(title="CodeBridge", version=__version__, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def auth_guard(request, call_next):
        password = store.load()["security"].get("ui_password")
        if password and request.headers.get("authorization") != _basic_header(password):
            return Response(
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="CodeBridge"'},
            )
        return await call_next(request)

    app.include_router(build_router(store, manager))
    app.mount("/", StaticFiles(directory=str(resource_dir() / "web"), html=True), name="web")
    atexit.register(manager.shutdown)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true", help="run without a GUI window")
    args = parser.parse_args()

    store = ConfigStore()
    manager = ProcessManager()
    port = store.load()["ports"]["app"]

    if args.headless:
        uvicorn.run(create_app(store, manager), host="127.0.0.1", port=port)
        return

    server = uvicorn.Server(
        uvicorn.Config(create_app(store, manager), host="127.0.0.1", port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()

    import webview

    window = webview.create_window(
        f"CodeBridge v{__version__}", f"http://127.0.0.1:{port}", width=920, height=720
    )

    quit_event = threading.Event()

    def on_quit() -> None:
        manager.shutdown()
        server.should_exit = True
        quit_event.set()
        try:
            window.destroy()
        except Exception:
            pass

    def on_show() -> None:
        try:
            window.show()
        except Exception:
            pass

    icon = start_tray(on_show, on_quit)

    webview.start()
    if icon:
        quit_event.wait()
    manager.shutdown()


if __name__ == "__main__":
    main()
