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
from .config_store import slugify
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
    def __init__(self) -> None:
        self._procs: dict[str, ManagedProcess] = {}
        self._gateways: dict[str, Gateway] = {}
        self.blocked_ips: set[str] = set()
        self._ready: dict[str, dict[str, bool]] = {}
        self._frpc_toml: str = ""
        self._lock = threading.Lock()

    @staticmethod
    def _slug(name: str) -> str:
        return slugify(name)

    def start_project(self, cfg: dict, project: dict) -> dict:
        name = project["name"]
        ports = project["ports"]
        with self._lock:
            self._stop_project_locked(name)
            log_dir = paths.log_dir()
            slug = self._slug(name)
            auto = bool(cfg.get("auto_restart", True))
            for comp, cmd in (
                ("serena", generators.serena_command(project)),
                ("mcpo", generators.mcpo_command(project)),
            ):
                self._procs[f"{name}:{comp}"] = ManagedProcess(
                    f"{name}:{comp}",
                    cmd,
                    auto_restart=auto,
                    log_file=log_dir / f"{slug}--{comp}.log",
                )

        self._procs[f"{name}:serena"].start()
        ready_serena = wait_http_ready(
            f"http://127.0.0.1:{ports['serena']}/mcp", timeout=30
        )
        self._procs[f"{name}:mcpo"].start()
        ready_mcpo = wait_http_ready(
            f"http://127.0.0.1:{ports['mcpo_internal']}/docs", timeout=60
        )
        self._ready[name] = {"serena": ready_serena, "mcpo": ready_mcpo}
        self._procs[f"{name}:serena"].log(f"[codebridge] serena ready: {ready_serena}")
        self._procs[f"{name}:mcpo"].log(f"[codebridge] mcpo ready: {ready_mcpo}")
        self._start_project_gateways(project)
        return self._ready[name]

    def stop_project(self, name: str) -> None:
        with self._lock:
            self._stop_project_locked(name)
        self._ready.pop(name, None)

    def _stop_project_locked(self, name: str) -> None:
        for comp in ("mcpo", "serena"):
            proc = self._procs.pop(f"{name}:{comp}", None)
            if proc:
                proc.stop()
        for kind in ("mcp", "rest"):
            gw = self._gateways.pop(f"{name}:{kind}", None)
            if gw:
                gw.stop()

    def _start_project_gateways(self, project: dict) -> None:
        name = project["name"]
        ports = project["ports"]
        targets = (
            ("mcp", ports["gw_mcp"], ports["serena"]),
            ("rest", ports["gw_rest"], ports["mcpo_internal"]),
        )
        for kind, listen_port, target_port in targets:
            key = f"{name}:{kind}"
            old = self._gateways.get(key)
            if old:
                old.stop()
            gw = Gateway(
                listen_port=listen_port,
                target_port=target_port,
                blocked_ips=self.blocked_ips,
                project=name,
                api_key=project.get("api_key", ""),
            )
            gw.start()
            self._gateways[key] = gw
            if not gw.running:
                proc = self._procs.get(f"{name}:serena")
                if proc:
                    proc.log(f"[codebridge] gateway {kind}: {gw.error or 'failed to start'}")

    def _sync_frpc(self, cfg: dict) -> None:
        with self._lock:
            enabled = (
                cfg["frp"].get("enabled")
                and cfg["frp"].get("server_addr")
                and any(p.get("enabled", True) for p in cfg["projects"])
            )
            if not enabled:
                self._stop_frpc_locked()
                return
            toml = generators.write_frpc_toml(cfg)
            proc = self._procs.get("frpc")
            if self._frpc_toml == toml and proc and proc.is_running():
                return
            self._stop_frpc_locked()
            proc = ManagedProcess(
                "frpc",
                generators.frpc_command(cfg),
                auto_restart=False,
                log_file=paths.log_dir() / "frpc.log",
            )
            proc.start()
            self._procs["frpc"] = proc
            self._frpc_toml = toml

    def _stop_frpc_locked(self) -> None:
        proc = self._procs.pop("frpc", None)
        if proc:
            proc.stop()
        self._frpc_toml = ""

    def start_all(self, cfg: dict) -> None:
        for key in list(self._procs):
            if ":" in key:
                self.stop_project(key.split(":", 1)[0])
        self._sync_frpc(cfg)
        for project in cfg["projects"]:
            if project.get("enabled", True):
                self.start_project(cfg, project)

    def stop_all(self) -> None:
        with self._lock:
            for key in list(self._procs):
                if ":" in key:
                    self._stop_project_locked(key.split(":", 1)[0])
                else:
                    proc = self._procs.pop(key)
                    proc.stop()
            for gw in self._gateways.values():
                gw.stop()
            self._gateways.clear()
            self._frpc_toml = ""
        self._ready.clear()

    def reconcile(self, old_cfg: dict, new_cfg: dict) -> None:
        old = {p["name"]: p for p in old_cfg["projects"]}
        new = {p["name"]: p for p in new_cfg["projects"]}

        for name in old:
            if name not in new:
                self.stop_project(name)

        for name, proj in new.items():
            was_running = f"{name}:serena" in self._procs
            changed = name not in old or old[name] != proj
            if name not in old:
                if proj.get("enabled", True):
                    self.start_project(new_cfg, proj)
            elif changed:
                self.stop_project(name)
                if was_running and proj.get("enabled", True):
                    self.start_project(new_cfg, proj)

        if generators.render_frpc_toml(old_cfg) != generators.render_frpc_toml(new_cfg):
            self._sync_frpc(new_cfg)
        elif new_cfg["frp"].get("enabled") and not self._procs.get("frpc"):
            self._sync_frpc(new_cfg)

    def set_blocked(self, ips: list[str]) -> None:
        self.blocked_ips.clear()
        self.blocked_ips.update(ips)

    def status(self) -> dict:
        projects: dict[str, dict] = {}
        for key, proc in self._procs.items():
            if key == "frpc":
                continue
            name, comp = key.rsplit(":", 1)
            entry = projects.setdefault(name, {"serena": False, "mcpo": False, "gateway": False})
            entry[comp] = proc.is_running()
        for key, gw in self._gateways.items():
            name = key.rsplit(":", 1)[0]
            entry = projects.setdefault(name, {"serena": False, "mcpo": False, "gateway": False})
            entry["gateway"] = entry.get("gateway", False) or gw.running
        for name, entry in projects.items():
            entry["ready"] = self._ready.get(name, {})
        return {
            "projects": projects,
            "frpc": self._procs["frpc"].is_running() if self._procs.get("frpc") else False,
        }

    def logs(self, name: str, comp: str) -> list[str]:
        proc = self._procs.get(f"{name}:{comp}")
        return list(proc.logs) if proc else []

    def shutdown(self) -> None:
        self.stop_all()
