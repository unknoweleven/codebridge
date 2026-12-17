from __future__ import annotations

import collections
import os
import shlex
import shutil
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
from . import oauth as oauth_mod
from .serena_yml import sync_serena_project_config
from .tunnel import parse_share_url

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


def zrok_env_enabled() -> bool:
    home = Path.home()
    for name in (".zrok2", ".zrok"):
        if (home / name / "environment.json").exists():
            return True
    return False


def _append_log(filename: str, text: str) -> None:
    try:
        with open(paths.log_dir() / filename, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass


class ManagedProcess:
    def __init__(
        self,
        name: str,
        cmd: list[str],
        auto_restart: bool = False,
        log_file: Optional[Path] = None,
        env: Optional[dict] = None,
        file_logs: bool = False,
    ) -> None:
        self.name = name
        self.cmd = cmd
        self.auto_restart = auto_restart
        self.log_file = log_file
        self.env = env
        # zrok2's --headless output is BLOCK-BUFFERED when stdout is a pipe:
        # it can sit silent forever and the share URL never becomes parseable.
        # With stdout redirected to a FILE it emits promptly (verified). So
        # file_logs=True redirects stdout/stderr straight into log_file and a
        # tail thread feeds the lines back into self.logs.
        self.file_logs = file_logs
        self._fh = None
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
        launch_env = {**os.environ, **self.env} if self.env else None
        if self.file_logs and self.log_file is not None:
            self._fh = open(self.log_file, "ab")
            self.proc = subprocess.Popen(
                self.cmd,
                stdout=self._fh,
                stderr=subprocess.STDOUT,
                env=launch_env,
                creationflags=creationflags,
                start_new_session=(sys.platform != "win32"),
            )
            threading.Thread(target=self._tail_log_file, daemon=True).start()
            self.log(f"[codebridge] started pid={self.proc.pid}: {shlex.join(self.cmd)}")
            return
        self.proc = subprocess.Popen(
            self.cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=launch_env,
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
            if self._fh:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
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

    def _tail_log_file(self) -> None:
        """Feed the redirected log file back into self.logs so the UI log tab
        and the zrok share-URL watcher see the same stream as with pipes."""
        try:
            with open(self.log_file, "r", encoding="utf-8", errors="replace") as f:
                while True:
                    line = f.readline()
                    if line:
                        self.logs.append(line.rstrip("\n"))
                        continue
                    if self.proc is None or self.proc.poll() is not None:
                        break
                    time.sleep(0.3)
        except OSError:
            pass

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
    def __init__(self, store=None) -> None:
        self.store = store  # ConfigStore, used to persist OAuth clients
        self._procs: dict[str, ManagedProcess] = {}
        self._gateways: dict[str, Gateway] = {}
        self.blocked_ips: set[str] = set()
        self._ready: dict[str, dict[str, bool]] = {}
        self._frpc_toml: str = ""
        self._hub_sig: dict[str, str] = {}  # project -> generated hub script
        self._zrok_keys: list[str] = []
        self._zrok_sig: str = ""
        self._zrok_error: str = ""
        self.zrok_urls: dict[str, str] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _slug(name: str) -> str:
        return slugify(name)

    def start_project_async(self, cfg: dict, project: dict) -> None:
        """Start in a background thread: first serena launch may download
        packages via uvx for minutes; API calls must never block on it."""
        threading.Thread(target=self.start_project, args=(cfg, project),
                         daemon=True, name=f"start:{project['name']}").start()

    def start_all_async(self, cfg: dict) -> None:
        threading.Thread(target=self.start_all, args=(cfg,),
                         daemon=True, name="start-all").start()

    def start_project(self, cfg: dict, project: dict) -> dict:
        name = project["name"]
        try:
            return self._start_project_inner(cfg, project)
        except Exception as exc:
            # the start runs in a daemon thread; without this catch the
            # thread dies silently and the UI badge stays "启动中" forever
            # while the lights show green (procs alive, readiness unknown)
            import traceback
            proc = self._procs.get(f"{name}:serena")
            if proc:
                proc.log(f"[codebridge] start failed: {exc}")
                proc.log(traceback.format_exc())
            _append_log(f"{self._slug(name)}--serena.log",
                        f"[codebridge] start failed: {exc}\n{traceback.format_exc()}")
            self._ready[name] = {"serena": False, "mcpo": False,
                                 "error": str(exc)}
            return self._ready[name]

    def _start_project_inner(self, cfg: dict, project: dict) -> dict:
        name = project["name"]
        ports = project["ports"]
        # bring the tunnel up with the local chain: the user's mental model is
        # "点启动 → 本地服务起来 → 远程地址出现"。start_project used to never
        # touch the tunnel (only config saves did via reconcile), so after an
        # app restart the zrok shares stayed dead and public URLs never
        # appeared even though everything else was green. sig-diff guards make
        # this a no-op when the tunnel already matches the config.
        self._sync_tunnel(cfg)
        with self._lock:
            self._stop_project_locked(name)
            log_dir = paths.log_dir()
            slug = self._slug(name)
            auto = bool(cfg.get("auto_restart", True))
            hub_on = generators.hub_enabled(cfg, project)
            mcpo_upstream = (
                generators.hub_port(project) if hub_on else ports["serena"]
            )
            for comp, cmd in (
                ("serena", generators.serena_command(project)),
                ("mcpo", generators.mcpo_command(project, upstream_port=mcpo_upstream)),
            ):
                self._procs[f"{name}:{comp}"] = ManagedProcess(
                    f"{name}:{comp}",
                    cmd,
                    auto_restart=auto,
                    log_file=log_dir / f"{slug}--{comp}.log",
                    env=generators.uv_env(cfg),
                )
            if hub_on:
                # the generated hub script is derived from the config; write
                # it fresh on every start (same pattern as frpc.toml)
                hub_script = generators.write_hub_files(cfg, project)
                hub_cmd, hub_env_extra = generators.hub_command(cfg, project)
                hub_env = {**generators.uv_env(cfg), **hub_env_extra}
                self._procs[f"{name}:hub"] = ManagedProcess(
                    f"{name}:hub",
                    hub_cmd,
                    auto_restart=auto,
                    log_file=log_dir / f"{slug}--hub.log",
                    env=hub_env,
                )
                self._hub_sig[name] = hub_script

        serena_proc = self._procs[f"{name}:serena"]
        serena_proc.start()
        ready_serena = wait_http_ready(
            f"http://127.0.0.1:{ports['serena']}/mcp", timeout=30
        )
        # Serena advanced settings (excluded_tools / read_only / ignored_paths)
        # live in <project>/.serena/project.yml. Serena autogenerates that file
        # (with correct language detection) on first activation; a hand-made
        # minimal file would be rejected and overwritten. So: let Serena start,
        # merge our keys into the generated file, and restart Serena once if
        # anything changed. On subsequent starts the file already matches and
        # no restart is needed.
        if ready_serena:
            try:
                result = sync_serena_project_config(project)
                serena_proc.log(f"[codebridge] {result}")
                if result.startswith("serena project.yml: updated"):
                    serena_proc.log("[codebridge] restarting serena to apply project.yml")
                    serena_proc.stop()
                    # re-sync after the old process is fully gone: guards
                    # against any write-back during serena's shutdown window
                    result2 = sync_serena_project_config(project)
                    serena_proc.log(f"[codebridge] {result2}")
                    serena_proc.start()
                    ready_serena = wait_http_ready(
                        f"http://127.0.0.1:{ports['serena']}/mcp", timeout=60
                    )
            except OSError as exc:
                serena_proc.log(f"[codebridge] serena project.yml sync failed: {exc}")
        ready_hub = True
        if f"{name}:hub" in self._procs:
            self._procs[f"{name}:hub"].start()
            ready_hub = wait_http_ready(
                f"http://127.0.0.1:{generators.hub_port(project)}/mcp", timeout=60
            )
            self._procs[f"{name}:hub"].log(f"[codebridge] hub ready: {ready_hub}")
        self._procs[f"{name}:mcpo"].start()
        ready_mcpo = wait_http_ready(
            f"http://127.0.0.1:{ports['mcpo_internal']}/docs", timeout=60
        )
        self._ready[name] = {"serena": ready_serena, "mcpo": ready_mcpo, "hub": ready_hub}
        self._procs[f"{name}:serena"].log(f"[codebridge] serena ready: {ready_serena}")
        self._procs[f"{name}:mcpo"].log(f"[codebridge] mcpo ready: {ready_mcpo}")
        self._start_project_gateways(
            project, mcp_target=generators.hub_port(project) if hub_on else ports["serena"]
        )
        return self._ready[name]

    def stop_project(self, name: str) -> None:
        with self._lock:
            self._stop_project_locked(name)
        self._ready.pop(name, None)

    def _stop_project_locked(self, name: str) -> None:
        for comp in ("mcpo", "hub", "serena"):
            proc = self._procs.pop(f"{name}:{comp}", None)
            if proc:
                proc.stop()
        self._hub_sig.pop(name, None)
        for kind in ("mcp", "rest"):
            gw = self._gateways.pop(f"{name}:{kind}", None)
            if gw:
                gw.stop()
        # NOTE: zrok shares are NOT stopped here. Their lifecycle belongs to
        # _sync_tunnel (signature-diffed), not to per-project start/stop:
        # killing them here meant every click on 启动 murdered the shares the
        # boot-time sync had just started, and public URLs never resolved.
        # Project deletion/disabling still rebuilds the share set because the
        # zrok signature changes and _sync_tunnel recreates it.

    def _start_project_gateways(self, project: dict, mcp_target: int | None = None) -> None:
        name = project["name"]
        ports = project["ports"]
        # when an external-MCP hub is running, the MCP entry must point at the
        # hub (aggregated tools), not straight at Serena -- a hardcoded Serena
        # target made external tools invisible to MCP agents while REST agents
        # (via mcpo -> hub) saw them fine
        targets = (
            ("mcp", ports["gw_mcp"], mcp_target or ports["serena"]),
            ("rest", ports["gw_rest"], ports["mcpo_internal"]),
        )
        for kind, listen_port, target_port in targets:
            key = f"{name}:{kind}"
            old = self._gateways.get(key)
            if old:
                old.stop()
            # built-in authorization server lives on the MCP entry only
            state = (self._build_oauth_state(project)
                     if kind == "mcp" else None)
            gw = Gateway(
                listen_port=listen_port,
                target_port=target_port,
                blocked_ips=self.blocked_ips,
                project=name,
                api_key=project.get("api_key", ""),
                oauth_state=state,
            )
            gw.start()
            self._gateways[key] = gw
            if not gw.running:
                proc = self._procs.get(f"{name}:serena")
                if proc:
                    proc.log(f"[codebridge] gateway {kind}: {gw.error or 'failed to start'}")

    def _build_oauth_state(self, project: dict) -> oauth_mod.OAuthState:
        """Fresh per-project OAuth state (called at gateway start and on
        every settings change via sync_oauth)."""
        name = project["name"]
        state = oauth_mod.OAuthState(name, project.get("api_key", ""))
        state.load_config(project.get("oauth") or {})
        state.on_register = (lambda client, _n=name:
                             self._persist_oauth_client(_n, client))
        state.on_persist_refresh = (
            lambda cid, hashes, _n=name:
            self._persist_refresh_hashes(_n, cid, hashes))
        return state

    def _persist_oauth_client(self, project: str, client: dict) -> None:
        if self.store is not None:
            try:
                self.store.upsert_oauth_client(project, client)
            except Exception:
                pass

    def _persist_refresh_hashes(self, project: str, client_id: str,
                                hashes: list) -> None:
        if self.store is None:
            return
        try:
            cfg = self.store.load()
            proj = next((p for p in cfg["projects"]
                         if p.get("name") == project), None)
            client = next((c for c in (proj.get("oauth", {})
                                       .get("clients") or [])
                           if c.get("client_id") == client_id), None)
            if client is not None:
                client["refresh_hashes"] = hashes
                self.store.upsert_oauth_client(project, client)
        except Exception:
            pass

    def sync_oauth(self, project_name: str) -> None:
        """Rebuild the OAuth state of a RUNNING mcp gateway after the
        settings changed (client added/removed, pairing code rotated,
        api_key changed)."""
        key = f"{project_name}:mcp"
        gw = self._gateways.get(key)
        if gw is None:
            return
        cfg = self.store.load() if self.store else {}
        proj = next((p for p in cfg.get("projects", [])
                     if p.get("name") == project_name), None)
        if proj is not None:
            gw.oauth_state = self._build_oauth_state(proj)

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

    def _stop_zrok_locked(self) -> None:
        for key in self._zrok_keys:
            proc = self._procs.pop(key, None)
            if proc:
                proc.stop()
        self._zrok_keys = []
        self._zrok_sig = ""
        self._zrok_error = ""
        self.zrok_urls = {}

    def _sync_tunnel(self, cfg: dict) -> None:
        provider = generators.tunnel_provider(cfg)
        with self._lock:
            if provider != "zrok":
                self._stop_zrok_locked()
            if provider != "frp":
                self._stop_frpc_locked()
        if provider == "frp":
            self._sync_frpc(cfg)
        elif provider == "zrok":
            self._sync_zrok(cfg)

    def _ensure_zrok_env(self, cfg: dict) -> bool:
        if zrok_env_enabled():
            return True
        token = cfg["zrok"].get("api_token", "")
        if not token:
            self._zrok_error = "zrok environment is not enabled and zrok.api_token is empty"
            return False
        binary = generators.zrok_binary()
        commands = []
        endpoint = cfg["zrok"].get("api_endpoint", "")
        if endpoint:
            commands.append([str(binary), "config", "set", "apiEndpoint", endpoint])
        commands.append([str(binary), "enable", token])
        for cmd in commands:
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=120,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._zrok_error = f"zrok enable failed: {type(exc).__name__}: {exc}"
                return False
            output = ((result.stdout or "") + (result.stderr or "")).strip()
            _append_log("zrok--env.log", f"$ {' '.join(cmd)}\n{output}")
            if result.returncode != 0:
                self._zrok_error = f"zrok enable failed: {output[:300]}"
                return False
        if not zrok_env_enabled():
            self._zrok_error = "zrok enable finished but environment file was not created"
            return False
        return True

    def _sync_zrok(self, cfg: dict) -> None:
        with self._lock:
            active = (
                cfg["zrok"].get("enabled")
                and any(p.get("enabled", True) for p in cfg["projects"])
            )
            if not active:
                self._stop_zrok_locked()
                return
            sig = generators.zrok_signature(cfg)
            desired = [
                f"{p['name']}:zrok_{kind}"
                for p in cfg["projects"] if p.get("enabled", True)
                for kind in ("mcp", "rest")
            ]
            running = all(
                self._procs.get(k) and self._procs[k].is_running()
                for k in desired
            )
            if self._zrok_sig == sig and running and len(self._zrok_keys) == len(desired):
                return
            self._stop_zrok_locked()
            binary = generators.zrok_binary()
            if not (Path(binary).exists() or shutil.which(binary)):
                self._zrok_error = f"zrok binary not found: {binary} (download zrok >= v2 and put it in bundled/)"
                return
            if not self._ensure_zrok_env(cfg):
                return
            use_names = bool(cfg["zrok"].get("unique_names"))
            auto = bool(cfg.get("auto_restart", True))
            log_dir = paths.log_dir()
            for proj in cfg["projects"]:
                if not proj.get("enabled", True):
                    continue
                slug = self._slug(proj["name"])
                for kind in ("mcp", "rest"):
                    if use_names:
                        self._create_zrok_name(cfg, proj, kind)
                    key = f"{proj['name']}:zrok_{kind}"
                    proc = ManagedProcess(
                        key,
                        generators.zrok_share_command(cfg, proj, kind),
                        auto_restart=auto,
                        log_file=log_dir / f"{slug}--zrok_{kind}.log",
                        file_logs=True,
                    )
                    proc.start()
                    self._procs[key] = proc
                    self._zrok_keys.append(key)
                    url_key = f"{proj['name']}:{kind}"
                    threading.Thread(
                        target=self._watch_share_url, args=(url_key, proc), daemon=True,
                    ).start()
            self._zrok_sig = sig

    def _create_zrok_name(self, cfg: dict, project: dict, kind: str) -> None:
        name = generators.zrok_share_name(cfg, project, kind)
        cmd = [str(generators.zrok_binary()), "create", "name", name]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _append_log("zrok--env.log", f"$ {' '.join(cmd)}\n{type(exc).__name__}: {exc}")
            return
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        _append_log("zrok--env.log", f"$ {' '.join(cmd)}\n{output}")

    def _watch_share_url(self, url_key: str, proc: ManagedProcess) -> None:
        while proc.is_running():
            url = parse_share_url("\n".join(proc.logs))
            if url and self.zrok_urls.get(url_key) != url:
                self.zrok_urls[url_key] = url
                proc.log(f"[codebridge] share url: {url}")
            time.sleep(2)
        self.zrok_urls.pop(url_key, None)

    def zrok_public_urls(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for url_key, url in self.zrok_urls.items():
            name, kind = url_key.rsplit(":", 1)
            out.setdefault(name, {})[kind] = url
        return out

    def tunnel_running(self) -> bool:
        if self._procs.get("frpc") and self._procs["frpc"].is_running():
            return True
        return any(
            self._procs.get(k) and self._procs[k].is_running()
            for k in self._zrok_keys
        )

    def sync_tunnel(self, cfg: dict) -> None:
        """Public entry so the app can bring the tunnel up at startup (shares
        proxy to the local gateway ports, so starting them before any project
        is launched is harmless and lets public URLs resolve early)."""
        self._sync_tunnel(cfg)

    def start_all(self, cfg: dict) -> None:
        for key in list(self._procs):
            if ":" in key:
                self.stop_project(key.split(":", 1)[0])
        self._sync_tunnel(cfg)
        for project in cfg["projects"]:
            if project.get("enabled", True):
                self.start_project(cfg, project)

    def stop_all(self) -> None:
        with self._lock:
            self._stop_zrok_locked()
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
            # the global external-MCP registry feeds the per-project hub, so a
            # registry change must restart running hubs even when the project
            # dict itself is unchanged
            hub_changed = (
                was_running
                and name in old
                and generators.render_hub_script(old_cfg, proj)
                != generators.render_hub_script(new_cfg, proj)
            )
            changed = name not in old or old[name] != proj or hub_changed
            if name not in old:
                if proj.get("enabled", True):
                    self.start_project_async(new_cfg, proj)
            elif changed:
                self.stop_project(name)
                if was_running and proj.get("enabled", True):
                    self.start_project_async(new_cfg, proj)

        tunnel_changed = (
            generators.render_frpc_toml(old_cfg) != generators.render_frpc_toml(new_cfg)
            or generators.zrok_signature(old_cfg) != generators.zrok_signature(new_cfg)
            or generators.tunnel_provider(old_cfg) != generators.tunnel_provider(new_cfg)
        )
        if tunnel_changed:
            self._sync_tunnel(new_cfg)
        elif generators.tunnel_provider(new_cfg) and not self.tunnel_running():
            self._sync_tunnel(new_cfg)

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
            ready = self._ready.get(name, {})
            entry["ready"] = ready
            # lights must reflect ACTUAL usability (HTTP probe confirmed),
            # not merely "the process is alive" — a crashing/restarting
            # serena shows a green process dot but serves nothing
            entry["serena_ok"] = bool(ready.get("serena"))
            entry["mcpo_ok"] = bool(ready.get("mcpo"))
        # failed starts leave no procs behind; without this the error would
        # be invisible (and the v0.6.13 "no entry = stopped" reset would
        # wipe it) — surface it as an all-off entry with ready.error
        for name, ready in self._ready.items():
            if name not in projects:
                projects[name] = {"serena": False, "mcpo": False,
                                  "gateway": False, "ready": ready,
                                  "serena_ok": bool(ready.get("serena")),
                                  "mcpo_ok": bool(ready.get("mcpo"))}
        zrok_running = [
            k for k in self._zrok_keys
            if self._procs.get(k) and self._procs[k].is_running()
        ]
        return {
            "projects": projects,
            "frpc": self._procs["frpc"].is_running() if self._procs.get("frpc") else False,
            "zrok": {
                "running": bool(zrok_running),
                "shares": len(zrok_running),
                "total": len(self._zrok_keys),
                "error": self._zrok_error,
                "urls": self.zrok_public_urls(),
            },
        }

    def logs(self, name: str, comp: str) -> list[str]:
        proc = self._procs.get(f"{name}:{comp}")
        return list(proc.logs) if proc else []

    def shutdown(self) -> None:
        self.stop_all()
