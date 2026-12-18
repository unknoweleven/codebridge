"""E2E: full UI journey rehearsal - zero config to a running many-to-many pool.

Walks the exact clicks a user makes in the redesigned UI (v0.6.38 three-tab
layout), driving the same endpoints the JS sends, in the same order, and
asserts every response shape the frontend code reads:

  boot (fresh install) -> add project (auto-entry) -> add 2nd project ->
  spare entry -> MCP+REST through entry gateways -> hot re-pairing
  (many-to-many) -> entry key rotate -> project settings save (submitPorts
  body) -> briefing -> logs -> access/blocklist -> OAuth (default client,
  pairing rotate, default rotate, manual client, revoke, token grants) ->
  external MCP register/test/enable (hub lamp) -> delete guards -> partial
  config saves -> preview/diagnostics.

Fake serena/mcpo backends stand in for the real processes (same pattern as
e2e_entry_pool.py). Run from repo root:  python tests/e2e_ui_journey.py
"""
import base64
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

TMP = Path("/tmp/e2e_ui_journey")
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

APP_PORT = 8402
BASE = f"http://127.0.0.1:{APP_PORT}"

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def req(method: str, url: str, body=None, timeout: float = 15,
        headers: dict | None = None) -> tuple[int, dict | str]:
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw
    except Exception as e:
        return 0, str(e)


def api(method: str, path: str, body=None, headers=None):
    return req(method, BASE + path, body, headers=headers)


# --------------------------------------------------------------------------
# fake backends + fake process start (no uv/serena in the sandbox)
# --------------------------------------------------------------------------
seen: dict[str, list] = {}      # project -> [(path, auth), ...]


class FakeSerena(BaseHTTPRequestHandler):
    def _reply(self):
        seen.setdefault(self.server.project, []).append(
            (self.path, self.headers.get("Authorization", "")))
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"protocolVersion": "2024-11-05",
                                      "serverInfo": {"name": "fake-serena"},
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
        seen.setdefault(self.server.project, []).append(
            (self.path, self.headers.get("Authorization", "")))
        body = b"<html>mcpo docs</html>"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


fakes: list = []


def start_fakes(project: str, ports: dict) -> None:
    for cls, port in ((FakeSerena, ports["serena"]),
                      (FakeMcpo, ports["mcpo_internal"])):
        srv = ThreadingHTTPServer(("127.0.0.1", port), cls)
        srv.project = project
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        fakes.append(srv)


class FakeProc:
    def __init__(self, key):
        self.key = key
        self.logs: list = []
        self._up = True

    def is_running(self):
        return self._up

    def stop(self):
        self._up = False

    def log(self, line):
        self.logs.append(line)


store = ConfigStore()
store.save({"projects": [], "entries": []})

manager = ProcessManager(store)   # prod wires the store (main.py does too)
manager.sync_tunnel = lambda cfg: None
manager._sync_tunnel = lambda cfg: None


def fake_start(cfg, project):
    name = project["name"]
    with manager._lock:
        manager._stop_project_locked(name)
        for comp in ("serena", "mcpo"):
            manager._procs[f"{name}:{comp}"] = FakeProc(f"{name}:{comp}")
        hub_on = bool(project.get("mcp_servers"))
        manager._ready[name] = {"serena": True, "mcpo": True, "hub": hub_on}
    return manager._ready[name]


manager._start_project_inner = fake_start

# boot sequence (mirrors app.main.main): entry doors listen from boot on
manager.sync_entries(store.load())

app = create_app(store, manager)
config = uvicorn.Config(app, host="127.0.0.1", port=APP_PORT, log_level="error")
server = uvicorn.Server(config)
threading.Thread(target=server.run, daemon=True).start()
for _ in range(100):
    st, _ = req("GET", f"{BASE}/api/version")
    if st:
        break
    time.sleep(0.1)

# ==========================================================================
# Phase 0 - fresh boot, the three-tab page loads its four GETs
# ==========================================================================
st, v = api("GET", "/api/version")
check("boot: /api/version", st == 200 and "version" in v, str(v))
r0_version = v["version"]

st, cfg = api("GET", "/api/config")
check("boot: /api/config empty", st == 200 and cfg["projects"] == []
      and cfg["entries"] == [], str(cfg)[:200])
check("boot: config has entries key", "entries" in cfg, "")

st, status = api("GET", "/api/status")
check("boot: status has entries + entry_endpoints",
      st == 200 and "entries" in status and "entry_endpoints" in status,
      str(status)[:200])

st, env = api("GET", "/api/envcheck")
check("boot: envcheck items shape",
      st == 200 and isinstance(env.get("items"), list)
      and all("name" in i and "ok" in i and "detail" in i for i in env["items"]),
      str(env)[:200])

# ==========================================================================
# Phase 1 - add project A (UI: 工程 tab -> + 添加工程 -> submitAdd body)
# ==========================================================================
st, r = api("POST", "/api/projects", {
    "name": "proj-a", "path": str(TMP / "proj-a"), "api_key": "keyA",
    "serena_context": "claude-code", "start": False})
check("add proj-a", st == 200, str(r)[:200])
entry_a = next((e for e in r["entries"] if e["name"] == "proj-a"), None)
check("add proj-a: auto same-name entry created",
      entry_a is not None and entry_a["project"] == "proj-a", str(r)[:300])
check("add proj-a: entry inherits project api_key",
      entry_a is not None and entry_a["api_key"] == "keyA", "")
check("add proj-a: entry endpoints local mcp/rest",
      entry_a is not None and entry_a["endpoints"].get("mcp", "").startswith(
          f"http://127.0.0.1:{entry_a['ports']['front_mcp']}")
      and entry_a["endpoints"].get("rest", "").startswith("http://127.0.0.1:"),
      str(entry_a)[:300] if entry_a else "none")
proj_a_ports = next(p["ports"] for p in r["projects"] if p["name"] == "proj-a")
start_fakes("proj-a", proj_a_ports)

# ==========================================================================
# Phase 2 - config contract for the new UI (renderCards / openPorts /
# renderEntries read these fields)
# ==========================================================================
st, cfg = api("GET", "/api/config")
p = cfg["projects"][0]
need_proj = ("name path enabled api_key mcp_servers serena_context serena_mode "
             "serena_tool_timeout serena_excluded_tools serena_read_only "
             "serena_ignored_paths serena_log_level serena_dashboard ports "
             "endpoints status").split()
check("config contract: project fields for openPorts/renderCards",
      all(k in p for k in need_proj),
      str([k for k in need_proj if k not in p]))
check("config contract: project ports has serena+mcpo_internal+gw*+remote*",
      all(k in p["ports"] for k in
          ("serena", "mcpo_internal", "gw_mcp", "gw_rest",
           "remote_mcp", "remote_rest")), str(p["ports"]))
need_entry = ("name enabled api_key project project_exists ports endpoints "
              "runtime").split()
e = cfg["entries"][0]
check("config contract: entry fields for renderEntries",
      all(k in e for k in need_entry),
      str([k for k in need_entry if k not in e]))
check("config contract: entry runtime.state is a known lamp state",
      e["runtime"].get("state") in
      ("ok", "starting", "stopped", "backend_down", "unpaired",
       "missing", "disabled", "error"), str(e.get("runtime")))
check("config contract: endpoints via_tunnel/tunnel_pending flags",
      isinstance(e["endpoints"].get("via_tunnel"), bool)
      and isinstance(e["endpoints"].get("tunnel_pending"), bool), "")

# ==========================================================================
# Phase 3 - click 启动 on proj-a (fake), then agent connects through entry
# ==========================================================================
st, _ = api("POST", "/api/projects/start", {"name": "proj-a"})
deadline = time.time() + 10
state = ""
while time.time() < deadline:
    st, status = api("GET", "/api/status")
    state = status["entries"]["proj-a"]["state"]
    if state == "ok":
        break
    time.sleep(0.2)
check("start proj-a: entry lamp reaches ok", state == "ok", state)

fmcp = entry_a["ports"]["front_mcp"]
init_body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05",
                                   "capabilities": {}, "clientInfo": {}}}).encode()
st, body = req("POST", f"http://127.0.0.1:{fmcp}/mcp", init_body,
               headers={"Authorization": "Bearer keyA",
                        "Content-Type": "application/json"})
check("agent handshake through entry proj-a", st == 200
      and isinstance(body, dict) and "result" in body, f"{st} {str(body)[:150]}")
check("entry rewrote auth to project key",
      any(auth == "Bearer keyA" for _, auth in seen.get("proj-a", [])),
      str(seen.get("proj-a")))

st, body = req("GET", f"http://127.0.0.1:{entry_a['ports']['front_rest']}/docs",
               headers={"Authorization": "Bearer keyA"})
check("REST through entry proj-a (docs)", st == 200, str(st))

# ==========================================================================
# Phase 4 - add project B + spare entry (UI: + 添加入口 modal body)
# ==========================================================================
st, r = api("POST", "/api/projects", {
    "name": "proj-b", "path": str(TMP / "proj-b"), "api_key": "keyB",
    "serena_context": "agent", "start": False})
check("add proj-b", st == 200, str(r)[:200])
proj_b_ports = next(p["ports"] for p in r["projects"] if p["name"] == "proj-b")
start_fakes("proj-b", proj_b_ports)
st, r = api("POST", "/api/projects/start", {"name": "proj-b"})
deadline = time.time() + 10
while time.time() < deadline:
    st, status = api("GET", "/api/status")
    if status["entries"]["proj-b"]["state"] == "ok":
        break
    time.sleep(0.2)
check("start proj-b: entry lamp ok", status["entries"]["proj-b"]["state"] == "ok",
      str(status["entries"]))

st, r = api("POST", "/api/entries", {"name": "door-c", "project": ""})
check("add spare entry door-c (unpaired)", st == 200
      and any(e["name"] == "door-c" for e in r["entries"]), str(r)[:200])
door_c = next(e for e in r["entries"] if e["name"] == "door-c")
st, body = req("POST", f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Content-Type": "application/json"})
check("unpaired entry self-reports 503 未配对", st == 503
      and "未配对" in str(body), f"{st} {str(body)[:150]}")

st, r = api("POST", "/api/entries", {"name": "BAD NAME!"})
check("entry name validation (Chinese UI error)", st == 400
      and "不合法" in str(r), f"{st} {str(r)[:120]}")

# ==========================================================================
# Phase 5 - many-to-many hot re-pairing (the core of the redesign)
# ==========================================================================
st, r = api("PUT", "/api/entries/door-c/pairing", {"project": "proj-a"})
check("pair door-c -> proj-a (hot)", st == 200
      and "热切换" in r.get("note", ""), str(r)[:200])
st, body = req("POST", f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Authorization": "Bearer any",
                                   "Content-Type": "application/json"})
check("door-c now serves proj-a", st == 200 and "result" in body,
      f"{st} {str(body)[:120]}")

# two entries on the SAME project (many-to-one)
st, r = api("PUT", "/api/entries/door-c/pairing", {"project": "proj-b"})
check("re-pair door-c -> proj-b", st == 200, "")
st, body = req("POST", f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Authorization": "Bearer any",
                                   "Content-Type": "application/json"})
check("door-c hot-swapped to proj-b without restart",
      st == 200 and "result" in body
      and any(auth == "Bearer keyB" for _, auth in seen.get("proj-b", [])),
      f"{st} {str(body)[:120]}")

# one project behind two doors: proj-a auto entry + door-c back to proj-a
st, r = api("PUT", "/api/entries/door-c/pairing", {"project": "proj-a"})
check("re-pair door-c -> proj-a (two doors, one project)", st == 200, "")
st, body = req("POST", f"http://127.0.0.1:{fmcp}/mcp", init_body,
               headers={"Authorization": "Bearer keyA",
                        "Content-Type": "application/json"})
check("original entry proj-a unaffected by door-c churn",
      st == 200 and "result" in body, f"{st} {str(body)[:120]}")

# ==========================================================================
# Phase 6 - entry key rotate (UI: 密钥/OAuth modal -> saveEntryKey)
# ==========================================================================
st, r = api("PUT", "/api/entries/door-c", {"api_key": "door-c-new"})
check("rotate door-c api_key", st == 200, str(r)[:150])
st, body = req("POST", f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Authorization": "Bearer keyA",
                                   "Content-Type": "application/json"})
check("old key rejected after rotate", st == 401, str(st))
st, body = req("POST", f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Authorization": "Bearer door-c-new",
                                   "Content-Type": "application/json"})
check("new key passes and still serves proj-a", st == 200 and "result" in body,
      f"{st} {str(body)[:120]}")

# ==========================================================================
# Phase 6b - entry lifecycle is INDEPENDENT of the project (three-layer
# model): stop a door, the project keeps running; re-pair WHILE stopped;
# start again and the door serves the NEW pairing on the SAME address
# ==========================================================================
fmcp_c = door_c["ports"]["front_mcp"]
st, r = api("PUT", "/api/entries/door-c", {"enabled": False})
check("stop door-c (independent of proj-a lifecycle)", st == 200
      and not next(e for e in r["entries"] if e["name"] == "door-c")["enabled"],
      str(r)[:150])
time.sleep(0.8)
st, body = req("POST", f"http://127.0.0.1:{fmcp_c}/mcp", init_body,
               headers={"Authorization": "Bearer door-c-new",
                        "Content-Type": "application/json"})
check("stopped door refuses connections (port closed)", st == 0,
      f"{st} {str(body)[:80]}")
st, stat = api("GET", "/api/status")
check("status shows door-c state=disabled while proj-a still ok",
      stat["entries"]["door-c"]["state"] == "disabled"
      and stat["projects"]["proj-a"]["serena"] is True,
      str(stat["entries"].get("door-c"))[:150])
check("status.entries covers ALL entries incl. stopped",
      {"proj-a", "door-c"} <= set(stat["entries"]), str(list(stat["entries"])))

# re-pair WHILE the door is stopped (pairing is its own hot-config service)
st, r = api("PUT", "/api/entries/door-c/pairing", {"project": "proj-b"})
check("re-pair stopped door-c -> proj-b", st == 200, str(r)[:150])
st, cfg = api("GET", "/api/config")
check("pairing persisted while stopped",
      next(e for e in cfg["entries"] if e["name"] == "door-c")["project"]
      == "proj-b", "")

st, r = api("PUT", "/api/entries/door-c", {"enabled": True})
check("start door-c again", st == 200, str(r)[:150])
time.sleep(1.2)
st, body = req("POST", f"http://127.0.0.1:{fmcp_c}/mcp", init_body,
               headers={"Authorization": "Bearer door-c-new",
                        "Content-Type": "application/json"})
check("restarted door serves NEW pairing (proj-b) on SAME address",
      st == 200 and "result" in body
      and any(auth == "Bearer keyB" for _, auth in seen.get("proj-b", [])),
      f"{st} {str(body)[:120]}")
st, stat = api("GET", "/api/status")
check("door-c lamp back to ok", stat["entries"]["door-c"]["state"] == "ok",
      str(stat["entries"]["door-c"])[:150])

# ==========================================================================
# Phase 7 - project settings save (exact submitPorts body shape: the four
# entry-owned ports ride along from the stored snapshot, serena_* round-trip)
# ==========================================================================
st, cfg = api("GET", "/api/config")
pa = next(p for p in cfg["projects"] if p["name"] == "proj-a")
keep = pa["ports"]
body = {
    "name": "proj-a",
    "ports": {"serena": keep["serena"], "mcpo_internal": keep["mcpo_internal"],
              "gw_mcp": keep["gw_mcp"], "gw_rest": keep["gw_rest"],
              "remote_mcp": keep["remote_mcp"], "remote_rest": keep["remote_rest"]},
    "api_key": "keyA",
    "mcp_servers": [],
    "serena_context": "claude-code",
    "serena_mode": "",
    "serena_tool_timeout": None,
    "serena_log_level": "",
    "serena_dashboard": False,
    "serena_read_only": False,
    "serena_excluded_tools": "replace_symbol_body",
    "serena_ignored_paths": "dist,node_modules",
}
st, r = api("PUT", "/api/projects", body)
check("submitPorts body accepted", st == 200, str(r)[:200])
st, cfg = api("GET", "/api/config")
pa = next(p for p in cfg["projects"] if p["name"] == "proj-a")
check("ports untouched after settings save",
      pa["ports"] == keep, str(pa["ports"]))
check("serena advanced fields persisted",
      pa["serena_excluded_tools"] == ["replace_symbol_body"]
      and pa["serena_ignored_paths"] == ["dist", "node_modules"],
      str({k: pa.get(k) for k in ("serena_excluded_tools",
                                  "serena_ignored_paths")}))
# proj-a not running through the PUT path (reconcile stops/starts only if it
# was running) - restart it and confirm the entry still routes
st, _ = api("POST", "/api/projects/start", {"name": "proj-a"})
deadline = time.time() + 10
while time.time() < deadline:
    st, status = api("GET", "/api/status")
    if status["entries"]["proj-a"]["state"] == "ok":
        break
    time.sleep(0.2)
st, body = req("POST", f"http://127.0.0.1:{fmcp}/mcp", init_body,
               headers={"Authorization": "Bearer keyA",
                        "Content-Type": "application/json"})
check("entry still serves proj-a after settings save", st == 200
      and "result" in body, f"{st} {str(body)[:120]}")

# ==========================================================================
# Phase 8 - briefing, per-entry logs, project logs
# ==========================================================================
st, b = api("GET", "/api/entries/proj-a/briefing")
check("entry briefing: 200 + mentions address/key/REST",
      st == 200 and str(b.get("briefing", "")).find(str(fmcp)) >= 0
      and "keyA" in b["briefing"] and "REST" in b["briefing"],
      str(b)[:300])

st, lg = api("GET", "/api/logs?entry=door-c&comp=gateway")
check("entry gateway logs reachable", st == 200 and isinstance(
    lg.get("lines"), list), str(lg)[:150])
st, lg = api("GET", "/api/logs?project=proj-a&comp=serena")
check("project logs reachable", st == 200 and "lines" in lg, str(lg)[:150])

# ==========================================================================
# Phase 9 - access log rows carry the entry tag; blocklist round-trip
# ==========================================================================
st, acc = api("GET", "/api/access?limit=200")
rows = acc.get("rows", [])
check("access rows recorded with entry tag",
      st == 200 and any(r_.get("entry") == "door-c" for r_ in rows),
      f"{len(rows)} rows")
st, _ = api("POST", "/api/access/block", {"name": "203.0.113.9"})
st, cfg = api("GET", "/api/config")
check("block IP lands in config + manager",
      "203.0.113.9" in cfg["config"]["security"]["blocked_ips"], "")
st, _ = api("POST", "/api/access/unblock", {"name": "203.0.113.9"})

# ==========================================================================
# Phase 10 - OAuth on the entry (the flow Gemini Apps drives)
# ==========================================================================
st, oa = api("GET", "/api/entries/proj-a/oauth")
check("oauth: default client materialized", st == 200
      and oa["default"]["client_id"] and oa["default"]["client_secret"],
      str(oa)[:200])
cid0, sec0 = oa["default"]["client_id"], oa["default"]["client_secret"]

basic = "Basic " + base64.b64encode(f"{cid0}:{sec0}".encode()).decode()
st, tok = req("POST", f"http://127.0.0.1:{fmcp}/token",
              b"grant_type=client_credentials&scope=mcp",
              headers={"Authorization": basic,
                       "Content-Type": "application/x-www-form-urlencoded"})
check("oauth: client_credentials token via default client",
      st == 200 and tok.get("access_token"), f"{st} {str(tok)[:150]}")
st, body = req("POST", f"http://127.0.0.1:{fmcp}/mcp", init_body,
               headers={"Authorization": f"Bearer {tok['access_token']}",
                        "Content-Type": "application/json"})
check("oauth: bearer token accepted at the MCP door", st == 200
      and "result" in body, f"{st} {str(body)[:120]}")

st, pr = api("POST", "/api/entries/proj-a/oauth/pairing", {})
check("oauth: pairing code rotate", st == 200
      and pr.get("pairing_code") and "-" in pr["pairing_code"], str(pr)[:120])

st, rot = api("POST", "/api/entries/proj-a/oauth/default/rotate", {})
check("oauth: default rotate returns new secret", st == 200
      and rot.get("client_secret") and rot["client_secret"] != sec0,
      str(rot)[:120])
st, tok2 = req("POST", f"http://127.0.0.1:{fmcp}/token",
               b"grant_type=client_credentials&scope=mcp",
               headers={"Authorization": basic,
                        "Content-Type": "application/x-www-form-urlencoded"})
check("oauth: OLD secret instantly invalid", st == 401, str(st))
basic2 = "Basic " + base64.b64encode(
    f"{rot['client_id']}:{rot['client_secret']}".encode()).decode()
st, tok3 = req("POST", f"http://127.0.0.1:{fmcp}/token",
               b"grant_type=client_credentials&scope=mcp",
               headers={"Authorization": basic2,
                        "Content-Type": "application/x-www-form-urlencoded"})
check("oauth: NEW secret works", st == 200 and tok3.get("access_token"),
      f"{st} {str(tok3)[:120]}")

st, _ = api("POST", "/api/entries/proj-a/oauth/clients",
            {"client_id": "manual1", "client_secret": "s1", "name": "手动"})
st, oa = api("GET", "/api/entries/proj-a/oauth")
check("oauth: manual client listed", any(c["client_id"] == "manual1"
                                         for c in oa["clients"]), str(oa)[:200])
st, _ = api("DELETE", "/api/entries/proj-a/oauth/clients/manual1")
st, oa = api("GET", "/api/entries/proj-a/oauth")
check("oauth: manual client revoked", not any(c["client_id"] == "manual1"
                                              for c in oa["clients"]), "")
st, r = api("DELETE", "/api/entries/proj-a/oauth/clients/" + rot["client_id"])
check("oauth: default client cannot be revoked", st == 400, str(st))

# ==========================================================================
# Phase 11 - external MCP: register -> test -> enable on proj-b (hub lamp)
# ==========================================================================
EXT_PORT = 9971


class FakeExtMcp(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(n) or b"{}")
        if payload.get("method") == "tools/list":
            result = {"tools": [{"name": "ext_echo",
                                 "description": "echo"}]}
        else:
            result = {"protocolVersion": "2024-11-05"}
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id", 1),
                           "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", EXT_PORT), FakeExtMcp)
threading.Thread(target=srv.serve_forever, daemon=True).start()
fakes.append(srv)

st, r = api("PUT", "/api/config", {"mcp_servers": [
    {"name": "fakeext", "transport": "http",
     "url": f"http://127.0.0.1:{EXT_PORT}/mcp",
     "description": "测试外部源", "enabled": True}]})
check("ext MCP registered", st == 200, str(r)[:200])
st, t = api("POST", "/api/mcp_servers/test", {"name": "fakeext"})
check("ext MCP test handshake ok", st == 200 and t.get("ok") is True
      and any(x["name"] == "ext_echo" for x in t.get("tool_list", [])),
      str(t)[:250])

st, r = api("PUT", "/api/projects", {"name": "proj-b",
                                     "mcp_servers": ["fakeext"]})
check("ext MCP enabled on proj-b", st == 200, str(r)[:150])
st, r = api("PUT", "/api/entries/door-c/pairing", {"project": "proj-b"})
check("door-c re-paired to proj-b for hub test", st == 200, "")
deadline = time.time() + 12
lamp = ""
while time.time() < deadline:          # reconcile restarts proj-b (fake)
    st, status = api("GET", "/api/status")
    lamp = status["entries"]["proj-b"]["state"]
    if lamp == "backend_down":
        break
    time.sleep(0.3)
st, body = req("POST",
               f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Authorization": "Bearer door-c-new",
                                   "Content-Type": "application/json"})
check("hub-down reports backend_down with actionable hub message",
      st == 503 and "hub" in str(body), f"{st} {str(body)[:180]}")

st, r = api("PUT", "/api/projects", {"name": "proj-b", "mcp_servers": []})
deadline = time.time() + 12
while time.time() < deadline:
    st, status = api("GET", "/api/status")
    if status["entries"]["proj-b"]["state"] == "ok":
        break
    time.sleep(0.3)
st, body = req("POST",
               f"http://127.0.0.1:{door_c['ports']['front_mcp']}/mcp",
               init_body, headers={"Authorization": "Bearer door-c-new",
                                   "Content-Type": "application/json"})
check("disabling ext MCP restores the entry", st == 200 and "result" in body,
      f"{st} {str(body)[:120]}")

# ==========================================================================
# Phase 12 - delete guards, teardown order the UI walks you through
# ==========================================================================
st, r = api("DELETE", "/api/projects", {"name": "proj-a"})
check("delete bound project -> 409 with entry hint", st == 409
      and "入口" in str(r), f"{st} {str(r)[:150]}")
st, r = api("DELETE", "/api/entries/door-c")
check("delete spare entry", st == 200, str(r)[:120])
st, r = api("DELETE", "/api/projects", {"name": "proj-b"})
check("delete unbound proj-b (its auto entry still bound!) ", st == 409,
      f"{st} {str(r)[:150]}")
st, r = api("DELETE", "/api/entries/proj-b")
check("delete proj-b auto entry", st == 200, str(r)[:120])
st, r = api("DELETE", "/api/projects", {"name": "proj-b"})
check("now delete proj-b works", st == 200, f"{st} {str(r)[:120]}")

# ==========================================================================
# Phase 12b - update API contract: /api/update/check either answers with
# the right shape (GitHub reachable) or fails with an actionable Chinese
# message (sandbox/no network) - never a hang, never a bare traceback
# ==========================================================================
st, r = api("GET", "/api/update/check")
if st == 200:
    check("update/check shape", {"current", "latest", "update_available",
                                 "patch", "release_url"} <= set(r)
          and r["current"] == r0_version, str(r)[:150])
else:
    check("update/check graceful offline failure", st == 502
          and "GitHub" in str(r), f"{st} {str(r)[:120]}")
st, r = api("POST", "/api/update/apply", {"url": "https://github.com/x/p.zip"})
check("update/apply rejects non-packaged (dev) runs", st == 400
      and "打包版" in str(r), f"{st} {str(r)[:120]}")

# ==========================================================================
# Phase 13 - partial config saves (tunnel form / password form) must not
# clobber projects/entries (the merge-into-CURRENT regression)
# ==========================================================================
st, r = api("PUT", "/api/config", {
    "frp": {"enabled": False, "server_addr": "", "server_port": 7000,
            "token": "", "remote_base_mcp": 19201, "remote_base_rest": 18123,
            "proxy_protocol": True},
    "zrok": {"enabled": False, "api_token": "", "api_endpoint": ""},
    "pypi_mirror": ""})
st, cfg = api("GET", "/api/config")
check("tunnel save keeps projects+entries", st == 200
      and len(cfg["projects"]) == 1 and len(cfg["entries"]) == 1,
      str(r)[:150])
st, r = api("PUT", "/api/config",
            {"security": {"ui_password": "", "blocked_ips": []}})
st, cfg = api("GET", "/api/config")
check("password save keeps projects+entries", st == 200
      and len(cfg["projects"]) == 1 and len(cfg["entries"]) == 1,
      str(r)[:150])

st, r = api("GET", "/api/preview/frpc")
check("preview frpc", st == 200 and "toml" in r, str(r)[:120])
st, r = api("GET", "/api/diagnostics")
check("diagnostics", st == 200 and isinstance(r, dict), str(r)[:120])

# --------------------------------------------------------------------------
for s in fakes:
    s.shutdown()
server.should_exit = True
time.sleep(0.5)

print()
if failures:
    print(f"E2E FAILED: {len(failures)} failing checks:")
    for f in failures:
        print("  -", f)
    sys.exit(1)
print("E2E PASSED: full UI journey (0 -> many-to-many) is green")
