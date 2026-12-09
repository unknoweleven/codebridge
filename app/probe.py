"""Live self-probe for a project's public-facing gateway entries.

Used by the UI "测 MCP / 测 REST" buttons; the agent briefing documents the
same requests as self-tests. A green probe means an agent can actually work
against the entry: gateway up, upstream (serena/mcpo) answering, and the
api_key accepted.
"""
from __future__ import annotations

import json
import queue
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import urllib.parse

# zrok's free-account anti-phishing interstitial intercepts the first visit to
# a public share; non-browser API clients bypass it with this request header
ZROK_PUBLIC_SUFFIX = ".shares.zrok.io"


def is_zrok_public(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host.endswith(ZROK_PUBLIC_SUFFIX)


INITIALIZE_BODY = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
               "clientInfo": {"name": "codebridge-probe", "version": "0"}},
}
INITIALIZED_NOTIF = {"jsonrpc": "2.0", "method": "notifications/initialized"}
TOOLS_LIST_BODY = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


def _parse_rpc(raw: bytes):
    """Parse a JSON-RPC message from a plain-JSON or an SSE body."""
    text = raw.decode("utf-8", "replace")
    try:
        return json.loads(text)
    except ValueError:
        pass
    for line in text.splitlines():          # text/event-stream: "data: {...}"
        line = line.strip()
        if line.startswith("data:"):
            try:
                return json.loads(line[5:].strip())
            except ValueError:
                continue
    return None


def _request(method: str, url: str, headers: dict, body: bytes | None = None,
             timeout: float = 10.0, context: ssl.SSLContext | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
        ms = (time.monotonic() - t0) * 1000
        return resp.status, resp.headers, resp.read(), ms


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Disable urllib's auto-redirect: it would turn a redirected POST into a
    GET (301/302/303) or fail outright (307/308). MCP clients keep the method,
    so the probe re-issues the request itself (see _rpc_post)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # forces an HTTPError for every redirect


def _read_message(resp, deadline: float):
    """Read from resp until ONE complete JSON-RPC message parses (plain JSON
    or an SSE data: event). Never waits for EOF: gateways commonly keep the
    SSE stream OPEN after answering, and read() would stall until timeout."""
    buf = b""
    while len(buf) < 1_000_000 and time.monotonic() < deadline:
        try:
            chunk = resp.read1(4096)
        except Exception:
            break
        if not chunk:
            break
        buf += chunk
        msg = _parse_rpc(buf)
        if isinstance(msg, dict) and ("result" in msg or "error" in msg):
            return msg
    return _parse_rpc(buf)


def _rpc_post(url: str, headers: dict, body: dict, timeout: float,
              context: ssl.SSLContext | None = None):
    """POST one JSON-RPC request. Returns (status, resp_headers, message,
    error_detail, ms); message is the parsed JSON-RPC message or None when
    the server answered with a non-JSON-RPC error (error_detail then carries
    the server's own response body). Follows redirects keeping method+body."""
    data = json.dumps(body).encode()
    handlers = [_NoRedirect()]
    if context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    for _hop in range(3):
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        t0 = time.monotonic()
        try:
            resp = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            ms = (time.monotonic() - t0) * 1000
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location")
                if loc:
                    url = urllib.parse.urljoin(url, loc)
                    continue
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace").strip()[:200]
            except Exception:
                pass
            return e.code, e.headers, None, detail, round(ms)
        ms = (time.monotonic() - t0) * 1000
        with resp:
            msg = _read_message(resp, t0 + timeout)
            return resp.status, resp.headers, msg, "", round(ms)
    return 0, {}, None, "too many redirects", 0


def _auth_headers(api_key: str, extra: dict | None = None, url: str = "") -> dict:
    h = {"Content-Type": "application/json",
         "Accept": "application/json, text/event-stream"}
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    if url and is_zrok_public(url):
        h["skip_zrok_interstitial"] = "1"
    if extra:
        h.update(extra)
    return h


def probe_mcp(host: str, port: int, api_key: str, timeout: float = 10.0) -> dict:
    return probe_mcp_url(f"http://{host}:{port}/mcp", api_key, timeout)


def _tool_list(tl: list, cap: int = 300) -> list[dict]:
    """Normalize a tools/list payload into [{name, description}] rows."""
    rows = []
    for t in tl:
        if not isinstance(t, dict):
            continue
        desc = str(t.get("description") or "").strip()
        rows.append({"name": str(t.get("name") or ""),
                     "description": desc[:cap]})
    return rows


def probe_mcp_url(url: str, api_key: str, timeout: float = 10.0,
                  extra_headers: dict | None = None,
                  verify_tls: bool = True) -> dict:
    """Full MCP handshake: initialize -> initialized -> tools/list.
    Works for any Streamable-HTTP MCP entry (local gateway or public tunnel).
    verify_tls=False accepts self-signed / private-CA certificates (the same
    per-source opt-in the hub uses). Returns {ok, summary, ...} usable
    directly as an API answer."""
    context = None if verify_tls else ssl._create_unverified_context()
    try:
        status, hdrs, msg, detail, ms = _rpc_post(
            url, _auth_headers(api_key, extra=extra_headers, url=url),
            INITIALIZE_BODY, timeout, context)
    except Exception as e:
        msg = str(e)
        if "CERTIFICATE_VERIFY_FAILED" in msg:
            # make the fix discoverable: this exact error is why the per-source
            # 「跳过 HTTPS 证书校验」 switch exists
            return {"ok": False, "kind": "mcp", "status": 0,
                    "error": "HTTPS 证书校验失败（自签证书或内网 CA？"
                             "请在「外部 MCP」该源上勾选「跳过 HTTPS 证书校验」）"}
        return {"ok": False, "kind": "mcp", "status": 0,
                "error": f"连不上: {e}"}
    if msg is None or not isinstance(msg, dict) or "result" not in msg:
        if status == 200:
            err = "握手响应里没有 JSON-RPC result(返回了别的内容?)"
        elif status in (301, 302, 303, 307, 308):
            err = f"HTTP {status}(服务器要求重定向)"
        elif status == 401 or status == 403:
            err = f"HTTP {status}(握手被拒,检查 api_key)"
        else:
            err = f"HTTP {status}(握手未通过)"
        if detail:
            err += f" | 服务器返回: {detail}"
        return {"ok": False, "kind": "mcp", "status": status,
                "error": err}
    server = (msg.get("result") or {}).get("serverInfo") or {}
    session = hdrs.get("mcp-session-id") or ""
    tools = None
    tool_list = None
    try:
        # extra_headers (e.g. an external source's auth) must ride along on
        # EVERY request: servers that enforce auth per-request reject the
        # bare tools/list and the inventory would silently disappear
        follow = _auth_headers(api_key, url=url, extra={
            "mcp-protocol-version": "2024-11-05",
            **(extra_headers or {}),
            **({"mcp-session-id": session} if session else {})})
        _rpc_post(url, follow, INITIALIZED_NOTIF, timeout, context)
        _, _, msg2, _, _ = _rpc_post(url, follow, TOOLS_LIST_BODY, timeout,
                                     context)
        if isinstance(msg2, dict):
            tl = (msg2.get("result") or {}).get("tools")
            if isinstance(tl, list):
                tools = len(tl)
                tool_list = _tool_list(tl)
    except Exception:
        tools = None  # handshake already proved the entry works
    summary = "握手 OK,server=" + str(server.get("name") or "?")
    if server.get("version"):
        summary += f" {server['version']}"
    if tools is not None:
        summary += f",{tools} 个工具"
    return {"ok": True, "kind": "mcp", "status": status, "server": server,
            "tools": tools, "tool_list": tool_list,
            "latency_ms": round(ms), "summary": summary}


def probe_mcp_stdio(cmd: list[str], env: dict | None = None,
                    timeout: float = 25.0) -> dict:
    """Probe a stdio MCP server: spawn it, speak newline-delimited JSON-RPC
    over stdin/stdout (initialize -> initialized -> tools/list), then reap it.
    Returns the same shape as probe_mcp_url so the UI can treat both alike."""
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8",
            errors="replace", bufsize=1)
    except OSError as e:
        return {"ok": False, "kind": "mcp", "status": 0,
                "error": f"启动不了: {e}"}

    lines: queue.Queue = queue.Queue()

    def _pump(pipe):  # keep both pipes drained; stdout lines feed the queue
        try:
            for line in pipe:
                lines.put(line)
        except Exception:
            pass

    threads = [threading.Thread(target=_pump, args=(proc.stdout,), daemon=True),
               threading.Thread(target=_pump, args=(proc.stderr,), daemon=True)]
    for th in threads:
        th.start()

    def _send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def _wait_resp(msg_id: float) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                line = lines.get(timeout=min(1.0, deadline - time.monotonic()))
            except queue.Empty:
                continue
            line = line.strip()
            if not line.startswith("{"):
                continue  # servers must keep logs off stdout, but be lenient
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == msg_id and "result" in msg:
                return msg
        return None

    try:
        _send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": INITIALIZE_BODY["params"]})
        init = _wait_resp(1)
        if init is None:
            return {"ok": False, "kind": "mcp", "status": 0,
                    "error": f"握手超时或进程退出(code={proc.poll()})"}
        server = ((init.get("result") or {}).get("serverInfo") or {})
        _send(INITIALIZED_NOTIF)
        _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tl_msg = _wait_resp(2)
        tools = tool_list = None
        if tl_msg is not None:
            tl = (tl_msg.get("result") or {}).get("tools")
            if isinstance(tl, list):
                tools = len(tl)
                tool_list = _tool_list(tl)
        ms = (time.monotonic() - t0) * 1000
        summary = "握手 OK,server=" + str(server.get("name") or "?")
        if tools is not None:
            summary += f",{tools} 个工具"
        return {"ok": True, "kind": "mcp", "status": 200, "server": server,
                "tools": tools, "tool_list": tool_list,
                "latency_ms": round(ms), "summary": summary}
    finally:
        # terminate FIRST: closing a pipe whose reader thread is still
        # blocked in readline deadlocks on the TextIOWrapper lock until the
        # child happens to exit; after termination the pumps get EOF and
        # every close is instant
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:
                pass


def probe_rest(host: str, port: int, api_key: str, timeout: float = 10.0) -> dict:
    return probe_rest_url(f"http://{host}:{port}", api_key, timeout)


def probe_rest_url(base: str, api_key: str, timeout: float = 10.0) -> dict:
    """Fetch /openapi.json (what REST agents consume) and check /docs renders."""
    headers = _auth_headers(api_key, url=base)
    headers["Accept"] = "application/json"
    try:
        status, _, raw, ms = _request(
            "GET", f"{base}/openapi.json", headers, None, timeout)
    except urllib.error.HTTPError as e:
        return {"ok": False, "kind": "rest", "status": e.code,
                "error": f"HTTP {e.code}(检查 api_key)"}
    except Exception as e:
        return {"ok": False, "kind": "rest", "status": 0, "error": f"连不上: {e}"}
    if status != 200:
        return {"ok": False, "kind": "rest", "status": status,
                "error": f"HTTP {status}"}
    try:
        paths = list((json.loads(raw) or {}).get("paths") or {})
    except ValueError:
        return {"ok": False, "kind": "rest", "status": status,
                "error": "openapi.json 不是有效的 JSON"}
    docs_ok = False
    try:
        dstatus, _, _, _ = _request(
            "GET", f"{base}/docs", headers, None, timeout)
        docs_ok = dstatus == 200
    except Exception:
        docs_ok = False
    summary = f"openapi.json OK,{len(paths)} 个 REST 路径,文档页"
    summary += " OK" if docs_ok else " 不可达(不影响 API 调用)"
    return {"ok": True, "kind": "rest", "status": status, "paths": len(paths),
            "docs_ok": docs_ok, "latency_ms": round(ms), "summary": summary}
