from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

from .paths import base_dir

PROXY_V2_SIG = b"\r\n\r\n\x00\r\nQUIT\n"
DB_PATH = base_dir() / "access.db"
_db_lock = threading.Lock()


def _record(project: str, ip: str, request_line: str, status_line: str, bytes_in: int,
            bytes_out: int, duration_ms: int, blocked: bool) -> None:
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
            conn.execute(
                "INSERT INTO accesses (ts, ip, request_line, status_line, bytes_in,"
                "bytes_out, duration_ms, blocked, project) VALUES (?,?,?,?,?,?,?,?,?)",
                (time.time(), ip, request_line, status_line, bytes_in,
                 bytes_out, duration_ms, int(blocked), project),
            )
            conn.commit()
        finally:
            conn.close()


def query_access(limit: int = 100, project: str | None = None) -> dict:
    if not DB_PATH.exists():
        return {"rows": [], "total": 0, "today": 0, "top_ips": []}
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            try:
                conn.execute("ALTER TABLE accesses ADD COLUMN project TEXT DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            where, params = "", []
            if project:
                where = "WHERE project = ?"
                params = [project]
            rows = conn.execute(
                f"SELECT ts, ip, project, request_line, status_line, bytes_in, bytes_out,"
                f"duration_ms, blocked FROM accesses {where} ORDER BY id DESC LIMIT ?",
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
             "duration_ms": r[7], "blocked": bool(r[8])}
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


class Gateway:
    def __init__(self, listen_port: int, target_port: int, blocked_ips: Optional[set] = None,
                 project: str = "") -> None:
        self.listen_port = listen_port
        self.target_port = target_port
        self.project = project
        self.blocked: set[str] = blocked_ips if blocked_ips is not None else set()
        self.running = False
        self.error: str = ""
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()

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

    async def _pump(self, src, dst, line_box: list, counter: dict, key: str) -> None:
        got_line = False
        try:
            while True:
                data = await src.read(65536)
                if not data:
                    break
                if not got_line and line_box is not None:
                    line = self._first_line(data)
                    if line:
                        line_box.append(line)
                        got_line = True
                counter[key] = counter.get(key, 0) + len(data)
                dst.write(data)
                await dst.drain()
        except (ConnectionError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    async def _handle(self, client_reader, client_writer) -> None:
        started = time.time()
        peer = client_writer.get_extra_info("peername")
        fallback_ip = peer[0] if peer else "unknown"
        bytes_in = 0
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
        if ip in self.blocked:
            _record(self.project, ip, "", "", 0, 0, 0, True)
            client_writer.close()
            return

        target_reader = target_writer = None
        for attempt in range(3):
            try:
                target_reader, target_writer = await asyncio.open_connection("127.0.0.1", self.target_port)
                break
            except OSError:
                if attempt < 2:
                    await asyncio.sleep(1)
        if target_writer is None:
            try:
                client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await client_writer.drain()
            except (ConnectionError, OSError):
                pass
            _record(self.project, ip, "upstream-unavailable", "502", len(head), 0,
                    int((time.time() - started) * 1000), False)
            client_writer.close()
            return

        request_line_box: list = []
        status_line_box: list = []
        counters = {"in": 0, "out": 0}
        if leftover:
            counters["in"] += len(leftover)
            line = self._first_line(leftover)
            if line:
                request_line_box.append(line)
            target_writer.write(leftover)
            await target_writer.drain()

        to_target = self._pump(client_reader, target_writer, request_line_box, counters, "in")
        to_client = self._pump(target_reader, client_writer, status_line_box, counters, "out")
        await asyncio.gather(to_target, to_client)
        try:
            target_writer.close()
            client_writer.close()
        except Exception:
            pass
        _record(
            self.project,
            ip,
            request_line_box[0] if request_line_box else "",
            status_line_box[0] if status_line_box else "",
            counters.get("in", 0),
            counters.get("out", 0),
            int((time.time() - started) * 1000),
            False,
        )
