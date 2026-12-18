"""E2E: two real projects (serena + mcpo + gateways) in parallel.

HISTORICAL E2E (v0.5.0 era) - kept for reference, superseded by:
  tests/e2e_ui_journey.py   (full UI walkthrough, fake backends)
  tests/e2e_entry_pool.py   (entry pool / migration / hot pairing)
This script still targets the PRE-entry-pool architecture (project-level
gw_mcp/gw_rest gateways were moved to entries in v0.6.37) and spawns real
serena/mcpo via uv, so it no longer reflects the current design and needs
network + minutes to run.

Run from repo root:  python tests/e2e_multi_project.py
"""
import json
import socket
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

APP_PORT = 8399
BASE = f"http://127.0.0.1:{APP_PORT}"
PROJECTS = {
    "proj1": {"path": "/tmp/e2e/proj1", "gw_rest": 8123, "gw_mcp": 9201, "api_key": "e2ekey"},
    "proj2": {"path": "/tmp/e2e/proj2", "gw_rest": 8124, "gw_mcp": 9202, "api_key": ""},
}

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def req(method: str, url: str, body: dict | None = None, timeout: float = 10) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def http_get(url: str, timeout: float = 5, headers: dict | None = None) -> tuple[int, str]:
    r = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def mcp_handshake(port: int, host_header: str, api_key: str = "") -> tuple[int, int, str]:
    """Full MCP initialize -> initialized -> tools/list through a gateway.

    Returns (http_status, tool_count, session_id_or_error)."""
    headers = {"Host": host_header, "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def post(payload, timeout=30):
        r = urllib.request.Request(f"http://127.0.0.1:{port}/mcp",
                                   data=json.dumps(payload).encode(), method="POST",
                                   headers=headers)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read().decode(errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode(errors="replace")

    st, hdrs, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2024-11-05", "capabilities": {},
        "clientInfo": {"name": "e2e", "version": "0"}}})
    if st != 200:
        return st, 0, body[:120]
    sid = hdrs.get("mcp-session-id") or hdrs.get("Mcp-Session-Id") or ""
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


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def main() -> None:
    store = ConfigStore()
    manager = ProcessManager()
    app = create_app(store, manager)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=APP_PORT, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        if port_open(APP_PORT):
            break
        time.sleep(0.2)

    try:
        for name, info in PROJECTS.items():
            code, body = req("POST", f"{BASE}/api/projects", {
                "name": name, "path": info["path"],
                "api_key": info["api_key"], "start": True,
            }, timeout=240)
            check(f"add {name}", code == 200, body[:200])

        code, body = req("GET", f"{BASE}/api/status")
        status = json.loads(body)
        for name in PROJECTS:
            st = status["projects"].get(name, {})
            check(f"{name} serena+mcpo+gateway running",
                  st.get("serena") and st.get("mcpo") and st.get("gateway"), str(st))
            check(f"{name} ready", bool(st.get("ready", {}).get("serena"))
                  and bool(st.get("ready", {}).get("mcpo")), str(st))

        code, body = req("GET", f"{BASE}/api/config")
        cfg = json.loads(body)
        eps = {p["name"]: p["endpoints"] for p in cfg["projects"]}
        check("proj1 mcp endpoint", eps["proj1"]["mcp"] == "http://127.0.0.1:9201/mcp", str(eps))
        check("proj2 mcp endpoint", eps["proj2"]["mcp"] == "http://127.0.0.1:9202/mcp", str(eps))
        check("proj1 rest endpoint", eps["proj1"]["rest"] == "http://127.0.0.1:8123", str(eps))

        for name, info in PROJECTS.items():
            auth = {"Authorization": f"Bearer {info['api_key']}"} if info["api_key"] else None
            code, body = http_get(f"http://127.0.0.1:{info['gw_rest']}/docs", headers=auth)
            check(f"{name} REST docs via gateway {info['gw_rest']}", code == 200,
                  f"status={code}")

        st, tools, sid = mcp_handshake(PROJECTS["proj1"]["gw_mcp"],
                                       "vps.example.com:19201", "e2ekey")
        check("proj1 MCP handshake via gateway with simulated tunnel Host", st == 200,
              f"status={st} {sid}")
        check("proj1 full toolset exposed (agent-interface tools)", tools >= 15,
              f"tools={tools}")

        st, tools, sid = mcp_handshake(PROJECTS["proj2"]["gw_mcp"],
                                       "other.example.com:19202")
        check("proj2 MCP handshake via gateway with simulated tunnel Host", st == 200,
              f"status={st} {sid}")

        code, _ = http_get(f"http://127.0.0.1:{PROJECTS['proj1']['gw_mcp']}/mcp")
        check("proj1 MCP gateway rejects requests without api_key", code == 401,
              f"status={code}")
        code, _ = http_get(f"http://127.0.0.1:{PROJECTS['proj1']['gw_mcp']}/mcp",
                           headers={"Authorization": "Bearer e2ekey"})
        check("proj1 MCP gateway forwards Bearer-authed request to serena (406 = serena Accept check, past auth)",
              code in (200, 202, 400, 405, 406, 426),
              f"status={code}")

        deadline = time.time() + 8
        while time.time() < deadline:
            _, body = req("GET", f"{BASE}/api/access?limit=50&project=proj1")
            rows = json.loads(body)["rows"]
            if rows:
                break
            time.sleep(0.5)
        check("proj1 access rows tagged with project",
              bool(rows) and all(r["project"] == "proj1" for r in rows), str(rows[:2]))

        code, body = req("POST", f"{BASE}/api/projects/stop", {"name": "proj1"}, timeout=30)
        check("stop proj1", code == 200, body[:200])
        time.sleep(1)
        check("proj1 rest port closed", not port_open(8123))
        code, body = req("GET", f"{BASE}/api/status")
        st = json.loads(body)["projects"]
        check("proj2 unaffected by proj1 stop",
              st.get("proj2", {}).get("serena") and st.get("proj2", {}).get("gateway"), str(st))
        code, _ = http_get(f"http://127.0.0.1:8124/docs")
        check("proj2 REST still serving", code == 200, f"status={code}")

        code, body = req("POST", f"{BASE}/api/projects/start", {"name": "proj1"}, timeout=180)
        check("restart proj1", code == 200, body[:200])
        code, body = req("GET", f"{BASE}/api/status")
        st = json.loads(body)["projects"]
        check("proj1 running again", st.get("proj1", {}).get("serena"), str(st))
        check("proj2 still running", st.get("proj2", {}).get("serena"), str(st))

        code, body = req("GET", f"{BASE}/api/logs?project=proj2&comp=serena")
        lines = json.loads(body)["lines"]
        check("proj2 serena logs non-empty", len(lines) > 0)

        code, body = req("GET", f"{BASE}/api/diagnostics")
        diag = json.loads(body)
        check("diagnostics two projects",
              set(diag.get("projects_health", {})) == set(PROJECTS),
              str(diag.get("projects_health")))
    finally:
        manager.shutdown()
        server.should_exit = True
        time.sleep(1)

    print()
    if failures:
        print(f"E2E FAILED: {failures}")
        sys.exit(1)
    print("E2E PASSED: 2 projects parallel, MCP handshake with tunnel Host, full toolset, "
          "api_key enforcement, isolated stop, attribution, diagnostics")


if __name__ == "__main__":
    main()
