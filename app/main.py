from __future__ import annotations

import argparse
import atexit
import base64
import threading
import webbrowser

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
        response = await call_next(request)
        # never cache the UI: an old index.html from a previous version would
        # render against a new backend API and fail silently
        response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(build_router(store, manager))
    app.mount("/", StaticFiles(directory=str(resource_dir() / "web"), html=True), name="web")
    atexit.register(manager.shutdown)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--headless", action="store_true", help="run without a GUI window")
    args = parser.parse_args()

    store = ConfigStore()
    manager = ProcessManager(store)
    # bring the tunnel up at boot (before the server accepts requests):
    # previously shares/frpc only started when a config save triggered
    # reconcile, so after an app restart the tunnel stayed dead and public
    # URLs never appeared until the user re-saved settings
    try:
        manager.sync_tunnel(store.load())
    except Exception:
        pass  # never block app boot on the tunnel; /api/envcheck reports it
    # entry-pool doors listen from boot on: while projects are still starting
    # they answer 503 with a self-explanation instead of connection-refused
    try:
        manager.sync_entries(store.load())
    except Exception:
        pass  # /api/envcheck reports entry gateway failures
    port = store.load()["ports"]["app"]

    if args.headless:
        uvicorn.run(create_app(store, manager), host="127.0.0.1", port=port)
        return

    server = uvicorn.Server(
        uvicorn.Config(create_app(store, manager), host="127.0.0.1", port=port, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()

    # version in the URL defeats WebView2's heuristic cache: a cached page
    # from an older version has a different URL, so a stale index.html can
    # never be served for the new one (an old cached page rendering against a
    # new backend fails silently - e.g. showing local addresses while saying
    # 'via tunnel', because old JS does not know zrok endpoints)
    url = f"http://127.0.0.1:{port}/?v={__version__}"

    # native window first; if the webview stack is broken on this machine
    # (pythonnet/WebView2 issues), fall back to the default browser instead
    # of crashing — the server and tray keep working either way
    class _NativeBridge:
        """Tiny js_api bridge for the things a browser page cannot do natively
        (folder picking). The web UI hides these buttons when the bridge is
        absent, so the browser fallback keeps working unchanged."""

        def select_folder(self):
            try:
                import webview
                if not webview.windows:
                    return ""
                result = webview.windows[0].create_file_dialog(
                    webview.FOLDER_DIALOG)
                if isinstance(result, (list, tuple)):
                    return str(result[0]) if result else ""
                return str(result) if result else ""
            except Exception:
                return ""  # cancel/failure -> JS keeps manual input

    window = None
    try:
        import webview

        window = webview.create_window(
            f"CodeBridge v{__version__}", url, width=920, height=720,
            js_api=_NativeBridge(),
        )
    except Exception:
        window = None

    quit_event = threading.Event()

    def on_quit() -> None:
        manager.shutdown()
        server.should_exit = True
        quit_event.set()
        if window is not None:
            try:
                window.destroy()
            except Exception:
                pass

    def on_show() -> None:
        try:
            if window is not None:
                window.show()
            else:
                webbrowser.open(url)
        except Exception:
            pass

    icon = start_tray(on_show, on_quit)

    if window is not None:
        try:
            webview.start()
        except Exception:
            window = None
            webbrowser.open(url)
    else:
        webbrowser.open(url)

    if icon:
        quit_event.wait()
    manager.shutdown()


if __name__ == "__main__":
    main()
