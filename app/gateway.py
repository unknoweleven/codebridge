from __future__ import annotations

import asyncio
import hmac
import json
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from .paths import base_dir, resource_dir
from . import oauth as oauth_mod

PROXY_V2_SIG = b"\r\n\r\n\x00\r\nQUIT\n"
DB_PATH = base_dir() / "access.db"
_db_lock = threading.Lock()
MAX_HEAD_BYTES = 64 * 1024
MAX_BODY_BYTES = 32 * 1024 * 1024

# mcpo's /docs shell pulls swagger-ui from cdn.jsdelivr.net, which is often
# unreachable (notably in mainland China) and leaves the page blank. We bundle
# the assets and rewrite the references, so docs work fully offline.
SWAGGER_CDN_PREFIX = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
SWAGGER_ASSETS = {
    "swagger-ui.css": "text/css; charset=utf-8",
    "swagger-ui-bundle.js": "application/javascript; charset=utf-8",
}


def _swagger_dir() -> Path:
    return resource_dir() / "web" / "vendor" / "swagger"


def _record(project: str, ip: str, request_line: str, status_line: str, bytes_in: int,
            bytes_out: int, duration_ms: int, blocked: bool,
            entry: str = "") -> None:
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS accesses ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, ip TEXT,"
                "request_line TEXT, status_line TEXT, bytes_in INTEGER,"
                "bytes_out INTEGER, duration_ms INTEGER, blocked INTEGER,"
                "project TEXT DEFAULT '')"
            )
            try:
                conn.execute("ALTER TABLE accesses ADD COLUMN project TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE accesses ADD COLUMN entry TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            conn.execute(
                "INSERT INTO accesses (ts, ip, request_line, status_line, bytes_in,"
                "bytes_out, duration_ms, blocked, project, entry) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (time.time(), ip, request_line, status_line, bytes_in,
                 bytes_out, duration_ms, int(blocked), project, entry),
            )
            conn.commit()
        finally:
            conn.close()


def query_access(limit: int = 100, project: str | None = None,
                 entry: str | None = None) -> dict:
    if not DB_PATH.exists():
        return {"rows": [], "total": 0, "today": 0, "top_ips": []}
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            try:
                conn.execute("ALTER TABLE accesses ADD COLUMN project TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            conds, params = [], []
            if project:
                conds.append("project = ?")
                params.append(project)
            if entry:
                conds.append("entry = ?")
                params.append(entry)
            where = ("WHERE " + " AND ".join(conds)) if conds else ""
            rows = conn.execute(
                f"SELECT ts, ip, project, request_line, status_line, bytes_in, bytes_out,"
                f"duration_ms, blocked, entry FROM accesses {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            total = conn.execute(
                f"SELECT COUNT(*) FROM accesses {where}", params
            ).fetchone()[0]
            today = conn.execute(
                f"SELECT COUNT(*) FROM accesses {where}{' AND' if where else ' WHERE'} ts >= ?",
                (*params, time.time() - 86400),
            ).fetchone()[0]
            top = conn.execute(
                f"SELECT ip, COUNT(*) AS n FROM accesses {where} GROUP BY ip ORDER BY n DESC LIMIT 10",
                params,
            ).fetchall()
        finally:
            conn.close()
    return {
        "rows": [
            {"ts": r[0], "ip": r[1], "project": r[2], "request_line": r[3],
             "status_line": r[4], "bytes_in": r[5], "bytes_out": r[6],
             "duration_ms": r[7], "blocked": bool(r[8]),
             "entry": r[9] if len(r) > 9 else ""}
            for r in rows
        ],
        "total": total,
        "today": today,
        "top_ips": [{"ip": t[0], "count": t[1]} for t in top],
    }


def clear_access_log() -> None:
    with _db_lock:
        if DB_PATH.exists():
            DB_PATH.unlink()


# A resolver returns (target_port, project_label, upstream_api_key, error,
# http_status) for ONE request. Entry-pool gateways get one from the process
# manager so the paired backend is resolved FRESH on every request — that is
# what makes pairing hot. error != "" means the request must be answered with
# a self-explanatory failure instead of being proxied; the UI status strip
# reuses the exact same Chinese messages (single source in process_manager).
TargetResolver = ""


class Gateway:
    def __init__(self, listen_port: int, target_port: int = 0,
                 blocked_ips: Optional[set] = None,
                 project: str = "", api_key: str = "",
                 oauth_state: Optional[oauth_mod.OAuthState] = None,
                 resolver=None, entry: str = "") -> None:
        self.listen_port = listen_port
        # static target (legacy per-project gateways / tests); entry-pool
        # gateways pass resolver instead and ignore target_port
        self.target_port = target_port
        self.project = project
        self.api_key = api_key
        self.oauth_state = oauth_state
        self.resolver = resolver
        self.entry = entry
        self.blocked: set[str] = blocked_ips if blocked_ips is not None else set()
        self.running = False
        self.error: str = ""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()

    def _resolve(self):
        """Snapshot the target for ONE request. Everything downstream (docs,
        connect, Host rewrite) must use the returned tuple — mixing a fresh
        attribute read with the snapshot is what used to make a concurrent
        pairing switch route the body to one backend and the Host header to
        another (the "double-read tear"). Returns
        (port, project_label, upstream_api_key, error, http_status)."""
        if self.resolver is None:
            return self.target_port, self.project, None, "", 0
        return self.resolver()

    def start(self) -> bool:
        if self.running or self._thread:
            return self.running
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=6)
        return self.running

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.running = False

    async def _serve(self) -> None:
        try:
            self._server = await asyncio.start_server(self._handle, "0.0.0.0", self.listen_port)
        except OSError as exc:
            self.error = f"cannot bind port {self.listen_port}: {exc}"
            self._ready.set()
            return
        self.running = True
        self._ready.set()
        async with self._server:
            await self._server.serve_forever()

    def stop(self) -> None:
        self.running = False
        if self._loop and self._server:
            server = self._server

            def _close():
                server.close()
            self._loop.call_soon_threadsafe(_close)
        self._thread = None
        self._server = None

    async def _parse_proxy_header(self, reader: asyncio.StreamReader, head: bytes):
        if not head.startswith(PROXY_V2_SIG):
            return None, head
        buf = head
        while len(buf) < 16:
            buf += await asyncio.wait_for(reader.read(16 - len(buf)), timeout=3)
        ver_cmd, fam_proto = buf[12], buf[13]
        if (ver_cmd >> 4) != 2:
            return None, buf
        if (ver_cmd & 0x0F) == 0:
            return "local", buf[16:]
        addr_len = int.from_bytes(buf[14:16], "big")
        total = 16 + addr_len
        while len(buf) < total:
            buf += await asyncio.wait_for(reader.read(total - len(buf)), timeout=3)
        payload = buf[16:total]
        fam = fam_proto >> 4
        try:
            if fam == 1 and addr_len >= 12:
                ip = ".".join(str(b) for b in payload[0:4])
            elif fam == 2 and addr_len >= 36:
                ip = socket.inet_ntop(socket.AF_INET6, payload[0:16])
            else:
                ip = None
        except (ValueError, OSError):
            ip = None
        return ip, buf[total:]

    @staticmethod
    def _first_line(data: bytes):
        idx = data.find(b"\n")
        if idx == -1:
            return None
        return data[:idx].decode("utf-8", errors="replace").strip()

    async def _read_head(self, reader: asyncio.StreamReader, initial: bytes) -> tuple[bytes, bytes]:
        buf = initial
        while b"\r\n\r\n" not in buf:
            if len(buf) > MAX_HEAD_BYTES:
                raise ValueError("request head too large")
            chunk = await asyncio.wait_for(reader.read(65536), timeout=10)
            if not chunk:
                raise ConnectionError("client closed before head complete")
            buf += chunk
        head, _, leftover = buf.partition(b"\r\n\r\n")
        return head + b"\r\n\r\n", leftover

    @staticmethod
    def _parse_head(head: bytes) -> tuple[str, dict]:
        lines = head.split(b"\r\n")
        request_line = lines[0].decode("utf-8", errors="replace").strip()
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                break
            if b":" in line:
                key, value = line.split(b":", 1)
                headers[key.decode("utf-8", errors="replace").strip().lower()] = \
                    value.decode("utf-8", errors="replace").strip()
        return request_line, headers

    @staticmethod
    def _rewrite_head(head: bytes, target_port: int,
                      upstream_api_key: Optional[str] = None) -> bytes:
        """Rebuild the request head for the upstream. upstream_api_key is
        None for legacy static gateways (headers forwarded untouched); for
        entry gateways it is always a str (possibly empty) and the client's
        Authorization/X-API-Key are REPLACED with the paired project's key —
        the entry key only gates the front door, the internal hop (mcpo
        validates --api-key) must see the project key."""
        lines = head.split(b"\r\n")
        out = [lines[0]]
        for line in lines[1:]:
            if not line:
                break
            low = line.lower()
            if low.startswith(b"host:") or low.startswith(b"connection:"):
                continue
            if upstream_api_key is not None and (
                    low.startswith(b"authorization:")
                    or low.startswith(b"x-api-key:")):
                continue
            out.append(line)
        out.append(f"Host: 127.0.0.1:{target_port}".encode())
        if upstream_api_key:
            out.append(f"Authorization: Bearer {upstream_api_key}".encode())
        out.append(b"Connection: close")
        return b"\r\n".join(out) + b"\r\n\r\n"

    @staticmethod
    def _json_response(status_line: str, message: str) -> bytes:
        body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
        return (f"{status_line}\r\nContent-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body

    def _authorized(self, headers: dict) -> bool:
        if not self.api_key:
            return True
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            presented = auth[7:].strip()
            # OAuth access token (issued by the built-in authorization server)?
            if self.oauth_state is not None and \
                    self.oauth_state.validate_access_token(presented):
                return True
            if hmac.compare_digest(presented, self.api_key):
                return True
        xkey = headers.get("x-api-key", "")
        return bool(xkey) and hmac.compare_digest(xkey.strip(), self.api_key)

    @staticmethod
    def _plain_response(status_line: str, extra: str = "") -> bytes:
        return (f"{status_line}\r\nContent-Length: 0\r\nConnection: close\r\n{extra}\r\n").encode()

    async def _fetch_upstream_all(self, path: str,
                                  target_port: int | None = None) -> tuple[Optional[str], bytes]:
        """GET a path from the upstream and buffer the whole response."""
        port = self.target_port if target_port is None else target_port
        reader = writer = None
        for attempt in range(3):
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                break
            except OSError:
                if attempt < 2:
                    await asyncio.sleep(0.5)
        if writer is None:
            return None, b""
        try:
            req = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                   "Accept: */*\r\nConnection: close\r\n\r\n")
            writer.write(req.encode())
            await writer.drain()
            data = bytearray()
            while True:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=15)
                if not chunk:
                    break
                data += chunk
                if len(data) > 8 * 1024 * 1024:
                    break
            return self._first_line(bytes(data)), bytes(data)
        except (asyncio.TimeoutError, ConnectionError, OSError):
            return None, b""
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _serve_docs(self, client_writer, ip, request_line, bytes_in, started,
                          target_port: int, label: str, entry: str = "") -> None:
        first, raw = await self._fetch_upstream_all("/docs", target_port)
        if not first or " 200" not in first:
            try:
                client_writer.write(self._plain_response("HTTP/1.1 502 Bad Gateway"))
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            client_writer.close()
            _record(label, ip, request_line, "502", bytes_in, 0,
                    int((time.time() - started) * 1000), False, entry)
            return
        _, _, body = raw.partition(b"\r\n\r\n")
        html = body.decode("utf-8", errors="replace")
        for asset in SWAGGER_ASSETS:
            html = html.replace(f"{SWAGGER_CDN_PREFIX}{asset}", f"/-/swagger/{asset}")
        payload = html.encode("utf-8")
        try:
            client_writer.write(
                ("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                 f"Content-Length: {len(payload)}\r\nCache-Control: no-store\r\n"
                 "Connection: close\r\n\r\n").encode() + payload)
            await client_writer.drain()
        except (ConnectionError, OSError):
            pass
        client_writer.close()
        _record(label, ip, request_line, "200", bytes_in, len(payload),
                int((time.time() - started) * 1000), False, entry)

    async def _serve_swagger_asset(self, client_writer, name, ip, request_line,
                                   bytes_in, started, label: str, entry: str = "") -> None:
        ctype = SWAGGER_ASSETS.get(name)
        fpath = _swagger_dir() / name if ctype else None
        if not ctype or not fpath or not fpath.exists():
            try:
                client_writer.write(self._plain_response("HTTP/1.1 404 Not Found"))
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            client_writer.close()
            _record(label, ip, request_line, "404", bytes_in, 0,
                    int((time.time() - started) * 1000), False, entry)
            return
        payload = fpath.read_bytes()
        try:
            client_writer.write(
                (f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\n"
                 f"Content-Length: {len(payload)}\r\nCache-Control: max-age=86400\r\n"
                 "Connection: close\r\n\r\n").encode() + payload)
            await client_writer.drain()
        except (ConnectionError, OSError):
            pass
        client_writer.close()
        _record(label, ip, request_line, "200", bytes_in, len(payload),
                int((time.time() - started) * 1000), False, entry)

    async def _handle(self, client_reader, client_writer) -> None:
        started = time.time()
        peer = client_writer.get_extra_info("peername")
        fallback_ip = peer[0] if peer else "unknown"
        try:
            head = await asyncio.wait_for(client_reader.read(280), timeout=5)
        except (asyncio.TimeoutError, ConnectionError):
            client_writer.close()
            return
        try:
            real_ip, leftover = await self._parse_proxy_header(client_reader, head)
        except (asyncio.TimeoutError, ConnectionError):
            client_writer.close()
            return
        ip = real_ip or fallback_ip
        # pre-head blocked connections have no label yet; fall back to the
        # static attributes (entry gateways: entry name / unpaired)
        _label0 = self.project or self.entry
        if ip in self.blocked:
            _record(_label0, ip, "", "", 0, 0, 0, True, self.entry)
            client_writer.close()
            return

        try:
            head_full, leftover = await self._read_head(client_reader, leftover)
        except (asyncio.TimeoutError, ConnectionError, ValueError):
            client_writer.close()
            return
        request_line, headers = self._parse_head(head_full)
        method = request_line.split(" ", 1)[0] if request_line else ""
        bytes_in = len(head_full)

        # ONE target snapshot per request (hot-pairing contract): docs,
        # connect and the Host rewrite below all use this tuple, never a
        # fresh self.target_port read, so a concurrent pairing switch cannot
        # tear a request across two backends
        target_port, label, upstream_key, resolve_err, resolve_status = self._resolve()

        if real_ip is None and peer and peer[0] in ("127.0.0.1", "::1"):
            xff = headers.get("x-forwarded-for", "")
            candidate = xff.split(",")[0].strip() if xff else ""
            if candidate:
                ip = candidate
            if ip in self.blocked:
                _record(label, ip, request_line, "", bytes_in, 0,
                        int((time.time() - started) * 1000), True, self.entry)
                client_writer.close()
                return

        if "chunked" in headers.get("transfer-encoding", "").lower():
            client_writer.write(self._plain_response("HTTP/1.1 400 Bad Request"))
            try:
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            client_writer.close()
            _record(label, ip, request_line, "400", bytes_in, 0,
                    int((time.time() - started) * 1000), False, self.entry)
            return

        try:
            content_length = int(headers.get("content-length") or 0)
        except ValueError:
            content_length = 0
        body = bytearray(leftover)
        bytes_in += len(body)
        try:
            while len(body) < content_length:
                if len(body) > MAX_BODY_BYTES:
                    raise ValueError("request body too large")
                chunk = await asyncio.wait_for(client_reader.read(65536), timeout=30)
                if not chunk:
                    break
                body += chunk
                bytes_in += len(chunk)
        except (asyncio.TimeoutError, ConnectionError, ValueError):
            client_writer.close()
            return

        target_reader = target_writer = None
        target_url = request_line.split(" ")[1] if request_line else ""
        path = target_url.split("?")[0]
        query = target_url.split("?", 1)[1] if "?" in target_url else ""

        # built-in authorization server: served BEFORE the api_key check
        # (discovery/authorize/token are pre-auth by design; the consent page
        # is gated by the pairing code instead)
        if self.oauth_state is not None and method in ("GET", "POST"):
            served = oauth_mod.handle_request(
                self.oauth_state, method, path, query, headers, bytes(body))
            if served is not None:
                head, resp_body = served
                try:
                    client_writer.write(head.encode() + resp_body)
                    await client_writer.drain()
                except (ConnectionError, OSError):
                    pass
                client_writer.close()
                _record(label, ip, request_line, head.split(" ")[1],
                        bytes_in, len(resp_body),
                        int((time.time() - started) * 1000), False, self.entry)
                return

        if method != "OPTIONS" and not self._authorized(headers):
            www = "WWW-Authenticate: Bearer\r\n"
            if self.oauth_state is not None and headers.get("host"):
                scheme = oauth_mod._scheme(headers, headers["host"])
                rm = (f'{scheme}://{headers["host"]}'
                      "/.well-known/oauth-protected-resource")
                www = (f'WWW-Authenticate: Bearer '
                       f'resource_metadata="{rm}"\r\n')
            try:
                client_writer.write(self._plain_response(
                    "HTTP/1.1 401 Unauthorized", www))
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            client_writer.close()
            _record(label, ip, request_line, "401", bytes_in, 0,
                    int((time.time() - started) * 1000), False, self.entry)
            return

        # self-report instead of a blind proxy error: the message here and
        # the UI state strip use the SAME strings (single source in the
        # manager's resolver), so agent-side errors and UI states never drift
        if resolve_err:
            try:
                client_writer.write(self._json_response(
                    f"HTTP/1.1 {resolve_status or 503}", resolve_err))
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            client_writer.close()
            _record(label, ip, request_line, str(resolve_status or 503),
                    bytes_in, 0, int((time.time() - started) * 1000), False,
                    self.entry)
            return

        target_reader = target_writer = None
        if method == "GET" and path.rstrip("/") == "/docs":
            await self._serve_docs(client_writer, ip, request_line, bytes_in,
                                   started, target_port, label, self.entry)
            return
        if method == "GET" and path.startswith("/-/swagger/"):
            await self._serve_swagger_asset(
                client_writer, path[len("/-/swagger/"):], ip, request_line,
                bytes_in, started, label, self.entry)
            return
        for attempt in range(3):
            try:
                target_reader, target_writer = await asyncio.open_connection("127.0.0.1", target_port)
                break
            except OSError:
                if attempt < 2:
                    await asyncio.sleep(1)
        if target_writer is None:
            try:
                client_writer.write(self._plain_response("HTTP/1.1 502 Bad Gateway"))
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            client_writer.close()
            _record(label, ip, "upstream-unavailable", "502", bytes_in, 0,
                    int((time.time() - started) * 1000), False, self.entry)
            return

        status_line_box: list = []
        bytes_out = 0
        try:
            target_writer.write(self._rewrite_head(
                head_full, target_port, upstream_key) + bytes(body))
            await target_writer.drain()
            while True:
                data = await target_reader.read(65536)
                if not data:
                    break
                if not status_line_box:
                    line = self._first_line(data)
                    if line:
                        status_line_box.append(line)
                bytes_out += len(data)
                client_writer.write(data)
                await client_writer.drain()
        except (ConnectionError, TimeoutError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            try:
                target_writer.close()
                client_writer.close()
            except Exception:
                pass
        _record(
            label,
            ip,
            request_line,
            status_line_box[0] if status_line_box else "",
            bytes_in,
            bytes_out,
            int((time.time() - started) * 1000),
            False,
            self.entry,
        )
