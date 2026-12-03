from __future__ import annotations

import collections
import shlex
import subprocess
import sys
import threading
from typing import Optional

from . import generators

LOG_LINES = 300


class ManagedProcess:
    def __init__(self, name: str, cmd: list[str]) -> None:
        self.name = name
        self.cmd = cmd
        self.proc: Optional[subprocess.Popen] = None
        self.logs: collections.deque[str] = collections.deque(maxlen=LOG_LINES)
        self.lock = threading.Lock()

    def start(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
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
            )
            threading.Thread(target=self._drain, daemon=True).start()
            self.log(f"[codebridge] started pid={self.proc.pid}: {shlex.join(self.cmd)}")

    def stop(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None
            self.log(f"[codebridge] stopped")

    def is_running(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def log(self, line: str) -> None:
        self.logs.append(line)

    def _drain(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            self.logs.append(line.rstrip())


class ProcessManager:
    ORDER = ["serena", "mcpo", "frpc"]

    def __init__(self) -> None:
        self._procs: dict[str, ManagedProcess] = {}
        self._lock = threading.Lock()

    def start_all(self, cfg: dict) -> None:
        with self._lock:
            self._stop_locked("frpc")
            self._stop_locked("mcpo")
            self._stop_locked("serena")
            commands = {
                "serena": generators.serena_command(cfg),
                "mcpo": generators.mcpo_command(cfg),
            }
            if cfg["frp"].get("enabled") and cfg["frp"].get("server_addr"):
                generators.write_frpc_toml(cfg)
                commands["frpc"] = generators.frpc_command(cfg)
            self._procs = {
                name: ManagedProcess(name, cmd) for name, cmd in commands.items()
            }
            for name in ("serena", "mcpo", "frpc"):
                if name in self._procs:
                    self._procs[name].start()

    def stop_all(self) -> None:
        with self._lock:
            for name in reversed(self.ORDER):
                self._stop_locked(name)

    def _stop_locked(self, name: str) -> None:
        proc = self._procs.pop(name, None)
        if proc:
            proc.stop()

    def status(self) -> dict[str, bool]:
        return {name: p.is_running() for name, p in self._procs.items()}

    def logs(self, name: str) -> list[str]:
        proc = self._procs.get(name)
        return list(proc.logs) if proc else []

    def shutdown(self) -> None:
        self.stop_all()
