from __future__ import annotations

import collections
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from . import generators, paths
from .gateway import Gateway

LOG_LINES = 500
RESTART_DELAYS = [2, 5, 10]


def wait_http_ready(url: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except urllib.error.HTTPError:
            return True
        except Exception:
            time.sleep(0.5)
    return False


class ManagedProcess:
    def __init__(
        self,
        name: str,
        cmd: list[str],
        auto_restart: bool = False,
        log_file: Optional[Path] = None,
    ) -> None:
        self.name = name
        self.cmd = cmd
        self.auto_restart = auto_restart
        self.log_file = log_file
        self.proc: Optional[subprocess.Popen] = None
        self.logs: collections.deque[str] = collections.deque(maxlen=LOG_LINES)
        self.lock = threading.Lock()
        self._stopping = threading.Event()

    def start(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            self._stopping.clear()
            self._launch()
            if self.auto_restart:
                threading.Thread(target=self._monitor, daemon=True).start()

    def _launch(self) -> None:
        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NO_WINDOW
        self.proc = subprocess.Popen(
            self.cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
            start_new_session=(sys.platform != "win32"),
        )
        threading.Thread(target=self._drain, daemon=True).start()
        self.log(f"[codebridge] started pid={self.proc.pid}: {shlex.join(self.cmd)}")

    def stop(self) -> None:
        with self.lock:
            self._stopping.set()
            if self.proc and self.proc.poll() is None:
                self._kill_tree()
                try:
                    self.proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None
            self.log("[codebridge] stopped")

    def _kill_tree(self) -> None:
        pid = self.proc.pid
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                self.proc.terminate()

    def is_running(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def log(self, line: str) -> None:
        self.logs.append(line)
        self._append_file(line)

    def _append_file(self, line: str) -> None:
        if not self.log_file:
            return
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _drain(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            self.logs.append(line.rstrip())
            self._append_file(line.rstrip())

    def _monitor(self) -> None:
        attempt = 0
        started_at = time.time()
        while True:
            proc = self.proc
            if proc is None:
                return
            code = proc.wait()
            if self._stopping.is_set():
                return
            if time.time() - started_at > 60:
                attempt = 0
            if attempt >= len(RESTART_DELAYS):
                self.log("[codebridge] gave up after repeated restarts")
                return
            delay = RESTART_DELAYS[attempt]
            self.log(f"[codebridge] exited (code={code}), restarting in {delay}s")
            if self._stopping.wait(delay):
                return
            with self.lock:
                if self._stopping.is_set():
                    return
                self._launch()
            started_at = time.time()
            attempt += 1


class ProcessManager:
    ORDER = ["serena", "mcpo", "frpc"]

    def __init__(self) -> None:
        self._procs: dict[str, ManagedProcess] = {}
        self._lock = threading.Lock()
        self._last_ready: dict[str, bool] = {}
        self.gateway: Gateway | None = None
        self.blocked_ips: set[str] = set()

    def start_all(self, cfg: dict) -> None:
        with self._lock:
            for name in reversed(self.ORDER):
                self._stop_locked(name)
            log_dir = paths.log_dir()
            commands = {
                "serena": generators.serena_command(cfg),
                "mcpo": generators.mcpo_command(cfg),
            }
            if cfg["frp"].get("enabled") and cfg["frp"].get("server_addr"):
                generators.write_frpc_toml(cfg)
                commands["frpc"] = generators.frpc_command(cfg)
            auto = bool(cfg.get("auto_restart", True))
            self._procs = {
                name: ManagedProcess(
                    name,
                    cmd,
                    auto_restart=auto and name != "frpc",
                    log_file=log_dir / f"{name}.log",
                )
                for name, cmd in commands.items()
            }

        self._procs["serena"].start()
        ready = wait_http_ready(
            f"http://127.0.0.1:{cfg['ports']['serena']}/mcp", timeout=30
        )
        self._last_ready["serena"] = ready
        self._procs["serena"].log(
            f"[codebridge] serena ready: {ready}" + ("" if ready else " (starting mcpo anyway)")
        )
        self._procs["mcpo"].start()
        mcpo_ready = wait_http_ready(
            f"http://127.0.0.1:{cfg['ports'].get('mcpo_internal', 8124)}/docs", timeout=60
        )
        self._last_ready["mcpo"] = mcpo_ready
        self._procs["mcpo"].log(f"[codebridge] mcpo ready: {mcpo_ready}")
        if "frpc" in self._procs:
            self._procs["frpc"].start()
        self._start_gateway(cfg)

    def _start_gateway(self, cfg: dict) -> None:
        if self.gateway:
            self.gateway.stop()
        self.blocked_ips = set(cfg.get("blocked_ips", []))
        self.gateway = Gateway(
            listen_port=cfg["ports"]["mcpo"],
            target_port=cfg["ports"].get("mcpo_internal", 8124),
            blocked_ips=self.blocked_ips,
        )
        self.gateway.start()
        if not self.gateway.running:
            for proc in self._procs.values():
                proc.log(f"[codebridge] gateway: {self.gateway.error or 'failed to start'}")

    def stop_all(self) -> None:
        with self._lock:
            for name in reversed(self.ORDER):
                self._stop_locked(name)
        if self.gateway:
            self.gateway.stop()
            self.gateway = None

    def _stop_locked(self, name: str) -> None:
        proc = self._procs.pop(name, None)
        if proc:
            proc.stop()

    def status(self) -> dict[str, bool]:
        return {name: p.is_running() for name, p in self._procs.items()}

    def readiness(self) -> dict[str, bool]:
        return dict(self._last_ready)

    def logs(self, name: str) -> list[str]:
        proc = self._procs.get(name)
        return list(proc.logs) if proc else []

    def shutdown(self) -> None:
        self.stop_all()
