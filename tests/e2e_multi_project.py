"""E2E: two real projects (serena + mcpo + gateways) in parallel.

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
    "proj1": {"path": "/tmp/e2e/proj1", "gw_rest": 8123, "gw_mcp": 9201},
    "proj2": {"path": "/tmp/e2e/proj2", "gw_rest": 8124, "gw_mcp": 9202},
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


def http_get(url: str, timeout: float = 5) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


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
                "name": name, "path": info["path"], "api_key": "", "start": True,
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
            code, body = http_get(f"http://127.0.0.1:{info['gw_rest']}/docs")
            check(f"{name} REST docs via gateway {info['gw_rest']}", code == 200,
                  f"status={code}")
            code, _ = http_get(f"http://127.0.0.1:{info['gw_mcp']}/mcp")
            check(f"{name} MCP gateway reachable {info['gw_mcp']}", code != 0,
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
    print("E2E PASSED: 2 projects in parallel, isolated stop, attribution, diagnostics")


if __name__ == "__main__":
    main()
