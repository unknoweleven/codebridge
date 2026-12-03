"""E2E: full real-frp tunnel path — frps + frpc + gateway (Host rewrite, api_key,
PROXY protocol v2) + real serena. Everything binds loopback only.

Requires the frp binaries. Point FRP_DIR to a folder containing `frps` and `frpc`
(e.g. an extracted frp release), or install them into bundled/.

Run from repo root:  python tests/e2e_tunnel.py
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import http.client
import urllib.error
import urllib.request

sys.path.insert(0, ".")

import uvicorn  # noqa: E402

from app.config_store import ConfigStore  # noqa: E402
from app.main import create_app  # noqa: E402
from app.process_manager import ProcessManager  # noqa: E402
from app import paths  # noqa: E402

APP_PORT, FRP_CONTROL, MCP_REMOTE, REST_REMOTE = 8394, 7000, 19201, 18123
VISITOR = "127.0.0.5"
KEY = "tunnelkey"
PROJECT_PATH = "/tmp/e2e_tunnel/proj"
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def find_frp() -> tuple[str, str]:
    frp_dir = os.environ.get("FRP_DIR", "")
    candidates = [frp_dir] if frp_dir else [paths.base_dir() / "bundled"]
    for base in candidates:
        frps = os.path.join(base, "frps")
        frpc = os.path.join(base, "frpc")
        if os.path.isfile(frps) and os.path.isfile(frpc):
            return frps, frpc
    print("frp binaries not found. Extract a frp release and set FRP_DIR to it,\n"
          "e.g. FRP_DIR=~/Downloads/frp_0.61.2_linux_amd64 python tests/e2e_tunnel.py")
    sys.exit(2)


def start_frps(frps: str) -> subprocess.Popen:
    cfg = "/tmp/e2e_frps.toml"
    with open(cfg, "w") as f:
        f.write(f'bindAddr = "127.0.0.1"\nbindPort = {FRP_CONTROL}\n'
                f'proxyBindAddr = "{VISITOR}"\nauth.token = "e2e-frp-token"\n')
    return subprocess.Popen([frps, "-c", cfg],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def req(method: str, url: str, body=None, timeout: float = 240, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode(errors="replace")


def http_get(url: str, timeout: float = 8, headers=None) -> tuple[int, str]:
    r = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except OSError:
        return 0, ""


def mcp_handshake(host: str, port: int, host_header: str, api_key: str = "",
                  source: str | None = None) -> tuple[int, int, str]:
    headers = {"Host": host_header, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def post(payload, timeout=30):
        try:
            conn = http.client.HTTPConnection(host, port, timeout=timeout,
                                              source_address=(source, 0) if source else None)
            conn.request("POST", "/mcp", json.dumps(payload), headers)
            resp = conn.getresponse()
            body = resp.read().decode(errors="replace")
            hdrs = dict(resp.getheaders())
            conn.close()
            return resp.status, hdrs, body
        except OSError as e:
            return 0, {}, str(e)

    st, hdrs, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "tunnel-e2e", "version": "0"}}})
    if st != 200:
        return st, 0, body[:150]
    sid = hdrs.get("mcp-session-id") or ""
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
    frps, frpc = find_frp()
    shutil.copy(frpc, paths.base_dir() / "bundled" / "frpc")
    os.makedirs(PROJECT_PATH, exist_ok=True)
    with open(os.path.join(PROJECT_PATH, "mod.py"), "w") as f:
        f.write("def hello(): return 1\n")
    frps_proc = start_frps(frps)
    time.sleep(1)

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
            "frp": {"enabled": True, "server_addr": "127.0.0.1", "server_port": FRP_CONTROL,
                    "token": "e2e-frp-token", "proxy_protocol": True,
                    "remote_base_mcp": MCP_REMOTE, "remote_base_rest": 18123}})
        check("enable frp config", code == 200, body[:200])

        code, _, body = req("POST", f"{base}/api/projects", {
            "name": "tunneled", "path": PROJECT_PATH, "api_key": KEY, "start": True})
        check("add project with tunnel enabled", code == 200, body[:200])

        st = {}
        for _ in range(60):
            st = json.loads(req("GET", f"{base}/api/status")[2])
            if st.get("frpc"):
                break
            time.sleep(1)
        check("frpc process running", st.get("frpc") is True, str(st))

        st, tools, sid = "", 0, ""
        for _ in range(30):
            st, tools, sid = mcp_handshake(VISITOR, MCP_REMOTE,
                                           "vps.example.com:19201", KEY, source=VISITOR)
            if st == 200:
                break
            time.sleep(2)
        check("MCP handshake through real frp tunnel (fake Host + Bearer auth)", st == 200,
              f"status={st} {sid}")
        check("full toolset through tunnel", tools >= 15, f"tools={tools}")

        code, _ = http_get(f"http://{VISITOR}:{REST_REMOTE}/docs",
                           headers={"Authorization": f"Bearer {KEY}"})
        check("REST docs through real frp tunnel", code == 200, f"status={code}")

        rows = []
        for _ in range(10):
            _, _, body = req("GET", f"{base}/api/access?limit=50&project=tunneled")
            rows = json.loads(body)["rows"]
            if any(r["ip"] == VISITOR for r in rows):
                break
            time.sleep(1)
        check("PROXY v2 real visitor IP recorded (not the frpc hop 127.0.0.1)",
              any(r["ip"] == VISITOR for r in rows),
              str([(r["ip"], r["request_line"]) for r in rows[:3]]))
        check("tunnel access rows tagged with project",
              bool(rows) and all(r["project"] == "tunneled" for r in rows))
    finally:
        manager.shutdown()
        server.should_exit = True
        frps_proc.terminate()
        time.sleep(1)
        try:
            os.remove(paths.base_dir() / "bundled" / "frpc")
        except OSError:
            pass

    print()
    if failures:
        print(f"TUNNEL E2E FAILED: {failures}")
        sys.exit(1)
    print("TUNNEL E2E PASSED: frps->frpc->gateway(auth/Host-rewrite)->serena verified")


if __name__ == "__main__":
    main()
