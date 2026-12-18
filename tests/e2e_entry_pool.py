"""E2E: entry pool — adoption migration, hot pairing, auth rewrite, 503.

Real HTTP chain (uvicorn app -> real entry gateways -> fake serena/mcpo
backends). Run from repo root:  python tests/e2e_entry_pool.py
"""
import json
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, ".")

TMP = Path("/tmp/e2e_entry_pool")
if TMP.exists():
    shutil.rmtree(TMP)
TMP.mkdir(parents=True)

# isolate config + access DB before importing app singletons
import app.config_store as cs  # noqa: E402
import app.gateway as gwb  # noqa: E402

cs.CONFIG_FILE = TMP / "config.yaml"
gwb.DB_PATH = TMP / "access.db"

import uvicorn  # noqa: E402

from app.config_store import ConfigStore  # noqa: E402
from app.main import create_app  # noqa: E402
from app.process_manager import ProcessManager  # noqa: E402

APP_PORT = 8397
BASE = f"http://127.0.0.1:{APP_PORT}"

# legacy per-project ports (as an upgraded v0.6.36 install would have them)
P = {
    "p1": {"serena": 9171, "mcpo_internal": 8271, "gw_mcp": 9271,
           "gw_rest": 8171, "remote_mcp": 19271, "remote_rest": 18171,
           "api_key": "pk1"},
    "p2": {"serena": 9172, "mcpo_internal": 8272, "gw_mcp": 9272,
           "gw_rest": 8172, "remote_mcp": 19272, "remote_rest": 18172,
           "api_key": "pk2"},
}

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def req(method: str, url: str, body: dict | None = None,
        timeout: float = 30, headers: dict | None = None) -> tuple[int, str]:
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json",
                                        **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def raw_send(port: int, method: str, path: str, key: str,
             timeout: float = 5) -> tuple[int, bytes]:
    head = (f"{method} {path} HTTP/1.1\r\nHost: t\r\n"
            f"Authorization: Bearer {key}\r\n"
            f"Content-Length: 0\r\nConnection: close\r\n\r\n")
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(head.encode())
        raw = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            raw += chunk
    first = raw.split(b"\r\n", 1)[0]
    code = int(first.split()[1]) if len(first.split()) > 1 else 0
    return code, raw


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# fake backends: stand-in serena (MCP) + mcpo (REST /docs) per project
# --------------------------------------------------------------------------
backends: dict[str, list] = {n: [] for n in P}   # (project, auth) records


class FakeSerena(BaseHTTPRequestHandler):
    def _reply(self):
        auth = self.headers.get("Authorization", "")
        backends[self.server.project].append((self.path, auth))
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"protocolVersion": "2024-11-05",
                                      "tools": []}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = _reply
    do_GET = _reply

    def log_message(self, *a):
        pass


class FakeMcpo(BaseHTTPRequestHandler):
    def do_GET(self):
        backends[self.server.project].append((self.path,
                                              self.headers.get("Authorization", "")))
        body = b"<html>mcpo docs</html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


servers: list = []
for name, ports in P.items():
    for cls, port in ((FakeSerena, ports["serena"]),
                      (FakeMcpo, ports["mcpo_internal"])):
        srv = ThreadingHTTPServer(("127.0.0.1", port), cls)
        srv.project = name
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)


class FakeProc:
    def __init__(self, key):
        self.key = key
        self.logs = []
        self._up = True

    def is_running(self):
        return self._up

    def stop(self):
        self._up = False

    def log(self, line):
        self.logs.append(line)


# --------------------------------------------------------------------------
# boot: legacy config (no entries) -> adoption migration on load
# --------------------------------------------------------------------------
store = ConfigStore()
store.save({
    "projects": [
        {"name": name, "path": f"/tmp/e2e_entry_pool/{name}",
         "api_key": ports["api_key"], "enabled": True,
         "ports": {k: ports[k] for k in ("serena", "mcpo_internal", "gw_mcp",
                                         "gw_rest", "remote_mcp", "remote_rest")},
         "context": "agent"}
        for name, ports in P.items()
    ],
    # entry_pool intentionally NOT set: simulate the pre-0.6.37 config file
})

manager = ProcessManager()
manager.sync_tunnel = lambda cfg: None          # no frp/zrok in this E2E
manager._sync_tunnel = lambda cfg: None


def fake_start(cfg, project):
    name = project["name"]
    with manager._lock:
        manager._stop_project_locked(name)
        for comp in ("serena", "mcpo"):
            manager._procs[f"{name}:{comp}"] = FakeProc(f"{name}:{comp}")
        manager._ready[name] = {"serena": True, "mcpo": True, "hub": False}
    return manager._ready[name]


manager._start_project_inner = fake_start

# boot sequence (mirrors app.main.main): entry doors listen from boot on
manager.sync_entries(store.load())

app = create_app(store, manager)
uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=APP_PORT,
                                   log_level="error"))
threading.Thread(target=uv.run, daemon=True).start()
for _ in range(50):
    if port_open(APP_PORT):
        break
    time.sleep(0.2)

try:
    # ---- 1. adoption migration: same-name entries took over legacy ports ----
    code, body = req("GET", f"{BASE}/api/config")
    cfg = json.loads(body)
    entries = {e["name"]: e for e in cfg["entries"]}
    check("migration: one same-name entry per project",
          sorted(entries) == ["p1", "p2"], str(sorted(entries)))
    check("migration: entry took over legacy front ports",
          entries["p1"]["ports"]["front_mcp"] == 9271
          and entries["p1"]["ports"]["front_rest"] == 8171
          and entries["p2"]["ports"]["front_mcp"] == 9272,
          str(entries.get("p1", {}).get("ports")))
    check("migration: entry inherited project api_key",
          entries["p1"]["api_key"] == "pk1" and entries["p2"]["api_key"] == "pk2")
    check("migration: entry pre-paired to its project",
          entries["p1"]["project"] == "p1" and entries["p2"]["project"] == "p2")

    # ---- 2. lamp: stopped before the project starts ----
    code, body = req("GET", f"{BASE}/api/status")
    st = json.loads(body)
    check("lamp: stopped while project not started",
          st["entries"]["p1"]["state"] == "stopped", str(st["entries"]))

    # ---- 3. start p1 -> lamp ok, real gateway serves MCP ----
    code, body = req("POST", f"{BASE}/api/projects/start", {"name": "p1"})
    check("start p1", code == 200, body[:200])
    code, body = req("GET", f"{BASE}/api/status")
    st = json.loads(body)
    check("lamp: ok after start", st["entries"]["p1"]["state"] == "ok",
          str(st["entries"]))

    code, raw = raw_send(9271, "POST", "/mcp", "pk1")
    check("MCP through migrated entry 9271 (legacy address)", code == 200,
          raw[:120].decode(errors="replace"))
    check("gateway rewrote entry key -> project key for serena",
          backends["p1"] and backends["p1"][-1] == ("/mcp", "Bearer pk1"),
          str(backends["p1"][-3:]))

    # ---- 4. entry api_key change applies hot (no restart, same socket) ----
    code, body = req("PUT", f"{BASE}/api/entries/p1", {"api_key": "front-2"})
    check("entry key update", code == 200, body[:200])
    code, raw = raw_send(9271, "POST", "/mcp", "front-2")
    check("new entry key accepted on the same port", code == 200,
          raw[:120].decode(errors="replace"))
    code, raw = raw_send(9271, "POST", "/mcp", "pk1")
    check("old entry key rejected after rotation", code == 401, str(code))
    check("upstream still authenticated with the PROJECT key",
          backends["p1"][-1] == ("/mcp", "Bearer pk1"), str(backends["p1"][-2:]))

    # ---- 5. HOT pairing switch: same port, new backend ----
    code, body = req("POST", f"{BASE}/api/projects/start", {"name": "p2"})
    check("start p2", code == 200, body[:200])
    deadline = time.time() + 5
    while time.time() < deadline:
        _, body = req("GET", f"{BASE}/api/status")
        if json.loads(body)["entries"]["p2"]["state"] == "ok":
            break
        time.sleep(0.2)
    p1_hits = len(backends["p1"])
    code, body = req("PUT", f"{BASE}/api/entries/p1/pairing", {"project": "p2"})
    check("pairing switch accepted", code == 200, body[:200])
    code, raw = raw_send(9271, "POST", "/mcp", "front-2")
    check("same legacy port now serves the NEW project", code == 200,
          raw[:120].decode(errors="replace"))
    check("new backend saw the new project's key",
          backends["p2"] and backends["p2"][-1] == ("/mcp", "Bearer pk2"),
          str(backends["p2"][-2:]))
    check("old backend untouched by the switch",
          len(backends["p1"]) == p1_hits)

    # pair back
    req("PUT", f"{BASE}/api/entries/p1/pairing", {"project": "p1"})

    # ---- 6. REST chain + per-entry access records ----
    code, raw = raw_send(8171, "GET", "/docs", "front-2")
    check("REST docs through migrated entry 8171 -> mcpo", code == 200,
          raw[:120].decode(errors="replace"))
    # /docs is fetched by the gateway's internal doc server (no auth by
    # design, unchanged since v0.6.20); the generic proxy path carries the
    # rewritten project key
    code, raw = raw_send(8171, "GET", "/healthz", "front-2")
    check("REST generic proxy through entry 8171", code == 200,
          raw[:120].decode(errors="replace"))
    check("mcpo saw the project key on the proxied path",
          ("/healthz", "Bearer pk1") in backends["p1"], str(backends["p1"][-3:]))
    code, body = req("GET", f"{BASE}/api/access?entry=p1")
    rows = json.loads(body)["rows"]
    check("access rows tagged with the entry", bool(rows)
          and all(r["entry"] == "p1" for r in rows), str(rows[:2]))

    # ---- 7. new entry: auto ports, 503 self-report until paired ----
    code, body = req("POST", f"{BASE}/api/entries", {"name": "spare"})
    check("create spare entry", code == 200, body[:200])
    code, body = req("GET", f"{BASE}/api/config")
    spare = {e["name"]: e for e in json.loads(body)["entries"]}["spare"]
    check("spare got fresh auto ports",
          spare["ports"]["front_mcp"] == 9501 and spare["ports"]["front_rest"] == 9502,
          str(spare["ports"]))
    code, raw = raw_send(9501, "POST", "/mcp", "")
    check("unpaired entry self-reports 503", code == 503, str(code))
    check("503 body explains 未配对 with actionable hint", "未配对".encode() in raw
          and "入口".encode() in raw, raw[:300].decode(errors="replace"))
    code, body = req("PUT", f"{BASE}/api/entries/spare/pairing", {"project": "p1"})
    check("pair spare -> p1", code == 200, body[:200])
    code, raw = raw_send(9501, "POST", "/mcp", "")
    check("paired spare serves p1 without any restart", code == 200,
          raw[:120].decode(errors="replace"))

    # ---- 8. briefing is entry-scoped ----
    code, body = req("GET", f"{BASE}/api/entries/p1/briefing")
    br = json.loads(body)
    check("entry briefing mentions the entry address",
          code == 200 and "9271" in br["briefing"], str(br)[:200])

    # ---- 9. project deletion is blocked while an entry is bound ----
    code, body = req("DELETE", f"{BASE}/api/projects", {"name": "p1"})
    check("delete bound project -> 409 with entry hint", code == 409
          and "入口" in body, f"{code} {body[:120]}")

    # ---- 10. disable / enable: socket bounces but address never changes ----
    code, body = req("PUT", f"{BASE}/api/entries/p1", {"enabled": False})
    check("disable entry", code == 200, body[:200])
    time.sleep(0.5)
    check("disabled entry port closed", not port_open(9271))
    code, body = req("GET", f"{BASE}/api/status")
    check("lamp: disabled", json.loads(body)["entries"]["p1"]["state"] == "disabled")
    code, body = req("PUT", f"{BASE}/api/entries/p1", {"enabled": True})
    check("re-enable entry", code == 200, body[:200])
    deadline = time.time() + 5
    while time.time() < deadline and not port_open(9271):
        time.sleep(0.2)
    code, raw = raw_send(9271, "POST", "/mcp", "front-2")
    check("re-enabled entry serves the SAME legacy address", code == 200,
          raw[:120].decode(errors="replace"))

    # ---- 11. delete spare entry -> its ports close ----
    code, body = req("DELETE", f"{BASE}/api/entries/spare")
    check("delete spare entry", code == 200, body[:200])
    time.sleep(0.5)
    check("spare port closed after delete", not port_open(9501))

    # ---- 12. zero-change acceptance: full address/key summary unchanged ----
    code, body = req("GET", f"{BASE}/api/status")
    eps = json.loads(body).get("entry_endpoints", {})
    check("entry endpoints keep the legacy local MCP address",
          eps.get("p1", {}).get("mcp") == "http://127.0.0.1:9271/mcp",
          str(eps.get("p1")))
finally:
    uv.should_exit = True
    for srv in servers:
        srv.shutdown()

print()
if failures:
    print(f"E2E FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("E2E PASSED: entry pool migration / hot pairing / auth / 503 all green")
