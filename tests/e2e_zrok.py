"""E2E: full real-zrok tunnel path — zrok SaaS share -> gateway (Bearer auth,
X-Forwarded-For real IP) + real serena + mcpo. Requires internet access and a
zrok account: set ZROK_TOKEN to the account token. The zrok environment is
enabled automatically on first run (zrok2 enable <token>).

Requires the zrok2 binary: point ZROK_DIR to a folder containing `zrok2`, or
put it on PATH.

Run from repo root:  ZROK_TOKEN=... python tests/e2e_zrok.py
"""
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, ".")

import uvicorn  # noqa: E402

from app.config_store import ConfigStore  # noqa: E402
from app.main import create_app  # noqa: E402
from app.process_manager import ProcessManager  # noqa: E402

APP_PORT = 8395
KEY = "zrokkey"
PROJECT_PATH = "/tmp/e2e_zrok/proj"
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def find_zrok() -> str:
    zrok_dir = os.environ.get("ZROK_DIR", "")
    candidates = [zrok_dir] if zrok_dir else []
    for base in candidates:
        z = os.path.join(base, "zrok2")
        if os.path.isfile(z):
            return z
    if shutil.which("zrok2"):
        return "zrok2"
    print("zrok2 binary not found. Set ZROK_DIR to a folder containing zrok2,\n"
          "or put zrok2 on PATH.")
    sys.exit(2)


def req(method: str, url: str, body=None, timeout: float = 120, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode(errors="replace")


def http_get(url: str, timeout: float = 30, headers=None) -> tuple[int, str]:
    r = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except OSError:
        return 0, ""


def mcp_handshake(base_url: str, api_key: str) -> tuple[int, int, str]:
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer {api_key}"}

    def post(payload, timeout=60):
        return req("POST", base_url + "/mcp", payload, timeout=timeout, headers=headers)

    st, hdrs, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "zrok-e2e", "version": "0"}}})
    if st != 200:
        return st, 0, body[:150]
    sid = next((v for k, v in hdrs.items() if k.lower() == "mcp-session-id"), "")
    headers["mcp-session-id"] = sid
    post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    st, _, body = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = 0
    for ev in body.split("data:")[1:]:
        try:
            obj = json.loads(ev.strip().splitlines()[0])
            if obj.get("id") == 2:
                tools = len(obj["result"]["tools"])
        except Exception:
            pass
    return st, tools, sid


def main() -> None:
    token = os.environ.get("ZROK_TOKEN", "")
    if not token:
        print("ZROK_TOKEN env var required (zrok account token)")
        sys.exit(2)
    find_zrok()
    os.makedirs(PROJECT_PATH, exist_ok=True)
    with open(os.path.join(PROJECT_PATH, "mod.py"), "w") as f:
        f.write("def hello(): return 1\n")

    store = ConfigStore()
    manager = ProcessManager()
    app = create_app(store, manager)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=APP_PORT, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{APP_PORT}"
    for _ in range(100):
        try:
            urllib.request.urlopen(f"{base}/api/version", timeout=2)
            break
        except Exception:
            time.sleep(0.3)

    try:
        code, _, body = req("PUT", f"{base}/api/config", {
            "zrok": {"enabled": True, "api_token": token}})
        check("enable zrok config", code == 200, body[:200])

        code, _, body = req("POST", f"{base}/api/projects", {
            "name": "zrokproj", "path": PROJECT_PATH, "api_key": KEY, "start": True})
        check("add project with zrok enabled", code == 200, body[:200])

        urls: dict = {}
        running = 0
        for _ in range(90):
            tunnel = json.loads(req("GET", f"{base}/api/tunnel")[2])
            urls = tunnel.get("urls", {}).get("zrokproj", {})
            running = len(urls)
            if running >= 2:
                break
            time.sleep(2)
        check("two zrok shares running (mcp + rest)", running >= 2, f"urls={urls}")
        mcp_url = urls.get("mcp", "").rstrip("/")
        rest_url = urls.get("rest", "").rstrip("/")
        check("public mcp URL is https zrok domain",
              mcp_url.startswith("https://") and mcp_url.endswith(".zrok.io"), mcp_url)

        if mcp_url:
            st, tools, sid = "", 0, ""
            for _ in range(30):
                st, tools, sid = mcp_handshake(mcp_url, KEY)
                if st == 200:
                    break
                time.sleep(2)
            check("MCP handshake through real zrok tunnel (public URL + Bearer auth)",
                  st == 200, f"status={st} sid={sid[:30]}")
            check("full toolset through zrok tunnel", tools >= 15, f"tools={tools}")

            st2, _, body2 = req("POST", mcp_url + "/mcp", {
                "jsonrpc": "2.0", "id": 9, "method": "tools/list"}, headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "mcp-session-id": sid})
            check("request without Bearer rejected", st2 in (401, 403), f"status={st2}")

        if rest_url:
            code, _ = http_get(rest_url + "/docs",
                               headers={"Authorization": f"Bearer {KEY}"})
            check("REST docs through real zrok tunnel", code == 200, f"status={code}")

        rows = []
        for _ in range(10):
            _, _, body = req("GET", f"{base}/api/access?limit=50&project=zrokproj")
            rows = json.loads(body)["rows"]
            if rows and any(r["ip"] != "127.0.0.1" for r in rows):
                break
            time.sleep(1)
        check("XFF real client IP recorded (not the zrok hop 127.0.0.1)",
              any(r["ip"] != "127.0.0.1" for r in rows),
              str([(r["ip"], r["request_line"]) for r in rows[:3]]))
        check("zrok access rows tagged with project",
              bool(rows) and all(r["project"] == "zrokproj" for r in rows))
    finally:
        manager.shutdown()
        server.should_exit = True

    print()
    if failures:
        print(f"ZROK E2E FAILED: {failures}")
        sys.exit(1)
    print("ZROK E2E PASSED: zrok SaaS -> gateway(auth/XFF) -> serena/mcpo verified")


if __name__ == "__main__":
    main()
