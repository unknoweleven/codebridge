from __future__ import annotations

import collections
import hashlib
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
from . import cloudflare as cf_api
from .cloudflare import CloudflareError
from .config_store import slugify
from .gateway import Gateway
from . import oauth as oauth_mod
from .serena_yml import sync_serena_project_config
from .tunnel import parse_share_url

LOG_LINES = 500
RESTART_DELAYS = [2, 5, 10]
# after the quick restarts are exhausted, TRANSIENT (network) failures get a
# fresh round every 5 minutes instead of dying forever; PERMANENT failures
# (credentials) are given up on immediately - retrying cannot fix them
RETRY_ROUND_SECONDS = 300
# checked BEFORE auth markers: zrok wraps DNS/TLS failures in 'authentication
# attempt failed' wording, so network evidence wins
TRANSIENT_MARKERS = ("no such host", "getaddrinfow", "dial tcp", "i/o timeout",
                     "timeout", "deadline exceeded", "connection refused",
                     "connection reset", "network is unreachable", "tls")
PERMANENT_MARKERS = ("401 unauthorized", "check the account token",
                     "unauthorized", "invalid api token")


def _cloudflare_changed(old_cfg: dict, new_cfg: dict) -> bool:
    """Any cloudflare-relevant config delta (ingress plan, credentials,
    protocol, metrics port). WITHOUT this a token-only save with an already
    running cloudflared changed nothing - the exact 0.6.42 zrok-token trap
    replayed on the third provider."""
    a = old_cfg.get("cloudflare") or {}
    b = new_cfg.get("cloudflare") or {}
    return (
        generators.cloudflare_signature(old_cfg) != generators.cloudflare_signature(new_cfg)
        or a.get("api_token") != b.get("api_token")
        or a.get("protocol") != b.get("protocol")
        or a.get("metrics_port") != b.get("metrics_port")
    )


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
        # set when _monitor exhausts RESTART_DELAYS: the subprocess is dead
        # and will NOT come back, so anything waiting on it may give up too
        self._gave_up = False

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
            # EOF right now = everything written before this launch; the new
            # tail thread must start feeding from here, not from byte 0
            tail_from = self._fh.tell()
            self.proc = subprocess.Popen(
                self.cmd,
                stdout=self._fh,
                stderr=subprocess.STDOUT,
                env=launch_env,
                creationflags=creationflags,
                start_new_session=(sys.platform != "win32"),
            )
            threading.Thread(target=self._tail_log_file, args=(tail_from,),
                             daemon=True).start()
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

    def _failure_is_permanent(self) -> bool:
        """Classify the LAST error in the log before giving up. zrok wraps
        DNS/TLS failures in 'authentication attempt failed' wording, so the
        network markers are checked FIRST - they mean the network is broken
        (transient, worth retrying). Unknown errors default to transient:
        a needless retry round is cheaper than a dead tunnel nobody notices."""
        for line in reversed(self.logs):
            low = line.lower()
            if not any(w in low for w in ("[error]", "unable to", "unauthorized",
                                          "failed")):
                continue
            if any(m in low for m in TRANSIENT_MARKERS):
                return False
            return any(m in low for m in PERMANENT_MARKERS)
        return False

    def watcher_should_live(self) -> bool:
        """True while this ManagedProcess may still (re)produce a share URL:
        the subprocess is running, or auto_restart will bring it back. The
        share-URL watcher polls on this instead of is_running(), otherwise it
        dies on the FIRST subprocess exit and never sees the URL published by
        the restarted share (crash-restart cycles left the UI on local
        addresses forever, even though the log showed the share URL)."""
        if self._stopping.is_set():
            return False
        if self.is_running():
            return True
        return self.auto_restart and not self._gave_up

    def _tail_log_file(self, start_from: int = 0) -> None:
        """Feed the redirected log file back into self.logs so the UI log tab
        and the zrok share-URL watcher see the same stream as with pipes.
        start_from skips content written by PREVIOUS launches - without it,
        every relaunch re-read the whole file from byte 0 and re-fed the entire
        history into self.logs (duplicate 'started pid=...' lines in the UI)."""
        try:
            with open(self.log_file, "r", encoding="utf-8", errors="replace") as f:
                f.seek(start_from)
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
                if self._failure_is_permanent():
                    # retrying cannot change the answer (e.g. dead token) -
                    # stop hammering and let the hint line show the reason
                    self._gave_up = True
                    self.log("[codebridge] gave up: permanent failure "
                             "(credentials?) - fix the settings and use "
                             "the 'rebuild tunnel' button")
                    return
                # network failure: keep trying a fresh round every 5 minutes
                # instead of staying dead until the user notices
                self.log(f"[codebridge] network not ready (transient "
                         f"failure); retrying in "
                         f"{RETRY_ROUND_SECONDS // 60} min")
                if self._stopping.wait(RETRY_ROUND_SECONDS):
                    return
                if self._stopping.is_set():
                    return
                with self.lock:
                    if self._stopping.is_set():
                        return
                    self._launch()
                attempt = 0
                started_at = time.time()
                continue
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
        # entry-pool gateways, keyed "entry:<name>:<kind>" — the ONLY gateway
        # registry since v0.6.37 (per-project gateways were retired by the
        # adoption migration; entries took their ports and share names over)
        self._entry_gateways: dict[str, Gateway] = {}
        # per-entry pairing/backend snapshot rebuilt from config; the gateway
        # resolver reads it per REQUEST, which is what makes pairing hot
        self._entry_view: dict[str, dict] = {}
        # entry config metadata for status(): name -> {enabled, project}
        self._entry_meta: dict[str, dict] = {}
        # entry gateway start failures (invisible otherwise — no serena log
        # to write into anymore)
        self._entry_errors: dict[str, str] = {}
        self.blocked_ips: set[str] = set()
        self._ready: dict[str, dict[str, bool]] = {}
        self._frpc_toml: str = ""
        self._hub_sig: dict[str, str] = {}  # project -> generated hub script
        self._zrok_keys: list[str] = []
        self._zrok_sig: str = ""
        self._zrok_cmds: dict[str, str] = {}  # per-share command signature
        self._zrok_error: str = ""
        self.zrok_urls: dict[str, str] = {}  # "<entry>:<kind>" -> public URL
        # enable-failure auto-retry (see _schedule_zrok_env_retry)
        self._zrok_env_retry: threading.Thread | None = None
        self._zrok_env_retry_stop = threading.Event()
        self._zrok_env_retrying: bool = False
        # cloudflared (third provider): ONE process for every entry; the
        # public URLs are deterministic (ingress config), so unlike zrok
        # there is no log parsing - just "did the API setup succeed" and
        # "is the single process alive + edge-ready"
        self._cf_sig: str = ""
        self._cf_run_sig: str = ""
        self._cf_setup_sig: str = ""
        self._cf_run_token: str = ""
        self._cf_metrics_port: int = 36500
        self._cf_configured: bool = False
        self._cf_urls: dict[str, dict[str, str]] = {}
        self._cf_ready: bool = False
        self._cf_error: str = ""
        self._cf_retrying: bool = False
        self._cf_retry: threading.Thread | None = None
        self._cf_retry_stop = threading.Event()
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
        # entry gateways are decoupled from projects (v0.6.37): nothing to
        # (re)start here — their per-request resolver picks the new/changed
        # backend up on the next request through _entry_view + _procs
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
        # NOTE: entry gateways are NOT stopped here. They belong to entries,
        # not projects — a stopped project shows as the entry's yellow
        # "工程未启动" state and the door keeps self-reporting (503) instead
        # of vanishing.
        # NOTE: zrok shares are NOT stopped here. Their lifecycle belongs to
        # _sync_tunnel (signature-diffed), not to per-project start/stop:
        # killing them here meant every click on 启动 murdered the shares the
        # boot-time sync had just started, and public URLs never resolved.
        # Project deletion/disabling still rebuilds the share set because the
        # zrok signature changes and _sync_tunnel recreates it.

    # ------------------------------------------------------------------
    # Entry pool (v0.6.37): the public "doors". Independent lifecycle, hot
    # pairing, per-request target resolution.
    # ------------------------------------------------------------------

    def _rebuild_entry_view(self, cfg: dict) -> None:
        """Refresh the per-entry pairing/backend snapshot the gateway
        resolver reads on EVERY request (cheap dict rebuild, no I/O)."""
        views: dict[str, dict] = {}
        for e in cfg.get("entries") or []:
            pname = e.get("project") or ""
            proj = next((p for p in cfg.get("projects") or []
                         if p.get("name") == pname), None) if pname else None
            views[e.get("name") or ""] = {
                "project": pname,
                "ports": (proj or {}).get("ports") or {},
                "hub": bool(proj) and generators.hub_enabled(cfg, proj),
                "api_key": (proj or {}).get("api_key", ""),
            }
        self._entry_view = views

    def _backend_state(self, entry_name: str, kind: str) -> dict:
        """Resolve ONE entry's backend for one request. Returns
        {state, error, http_status, port, label, upstream_key} where state is
        one of ok/unpaired/stopped/starting/backend_down/missing/disabled.
        The 503 messages here are the SINGLE SOURCE shared with the UI lamp —
        an agent-side error and the UI state can never drift apart."""
        view = self._entry_view.get(entry_name)
        if view is None:
            return {"state": "missing", "error": f"入口 {entry_name} 已被删除",
                    "http_status": 503, "port": 0, "label": entry_name,
                    "upstream_key": ""}
        pname = view["project"]
        if not pname:
            return {"state": "unpaired",
                    "error": (f"入口 {entry_name} 尚未配对工程 —— "
                              "请在 CodeBridge 界面「入口」面板为它选择后端工程"
                              "(地址与密钥不受影响)"),
                    "http_status": 503, "port": 0, "label": entry_name,
                    "upstream_key": ""}
        ports = view["ports"]
        if not ports:
            return {"state": "missing",
                    "error": (f"入口 {entry_name} 配对的工程 {pname} 已不存在"
                              " —— 请在 CodeBridge 重新配对"),
                    "http_status": 503, "port": 0, "label": pname,
                    "upstream_key": ""}
        ready = self._ready.get(pname, {})
        stopped_msg = (f"入口 {entry_name} 配对的工程 {pname} 未启动 —— "
                       "在 CodeBridge 启动它后此入口自动接通(地址与密钥不变)")
        down_msg = (f"入口 {entry_name} 配对的工程 {pname} 的后端已退出"
                    "(重启失败)—— 请在 CodeBridge 查看工程日志")
        starting_msg = (f"入口 {entry_name} 配对的工程 {pname} 正在启动 —— "
                        "就绪后自动接通")

        def _proc_up(key: str) -> bool:
            proc = self._procs.get(key)
            return bool(proc and proc.is_running())

        if kind == "rest":
            port = ports.get("mcpo_internal", 0)
            if not _proc_up(f"{pname}:mcpo"):
                if pname not in self._ready and not _proc_up(f"{pname}:serena"):
                    return {"state": "stopped", "error": stopped_msg,
                            "http_status": 503, "port": 0, "label": pname,
                            "upstream_key": view["api_key"]}
                return {"state": "backend_down", "error": down_msg,
                        "http_status": 503, "port": 0, "label": pname,
                        "upstream_key": view["api_key"]}
            if not ready.get("mcpo"):
                return {"state": "starting", "error": starting_msg,
                        "http_status": 503, "port": 0, "label": pname,
                        "upstream_key": view["api_key"]}
            return {"state": "ok", "error": "", "http_status": 0, "port": port,
                    "label": pname, "upstream_key": view["api_key"]}

        # MCP kind: serena directly, or the aggregation hub when enabled
        port = ports.get("serena", 0)
        if view["hub"]:
            port = ports.get("mcpo_internal", 0) + 200
        if not _proc_up(f"{pname}:serena"):
            if pname not in self._ready:
                return {"state": "stopped", "error": stopped_msg,
                        "http_status": 503, "port": 0, "label": pname,
                        "upstream_key": view["api_key"]}
            return {"state": "backend_down", "error": down_msg,
                    "http_status": 503, "port": 0, "label": pname,
                    "upstream_key": view["api_key"]}
        if not ready.get("serena"):
            return {"state": "starting", "error": starting_msg,
                    "http_status": 503, "port": 0, "label": pname,
                    "upstream_key": view["api_key"]}
        if view["hub"]:
            if not _proc_up(f"{pname}:hub"):
                return {"state": "backend_down",
                        "error": (f"入口 {entry_name} 配对的工程 {pname} 的"
                                  "聚合后端(hub)未运行 —— 请查看工程日志;"
                                  "MCP 入口恢复后自动接通"),
                        "http_status": 503, "port": 0, "label": pname,
                        "upstream_key": view["api_key"]}
            if not ready.get("hub"):
                return {"state": "starting",
                        "error": (f"入口 {entry_name} 配对的工程 {pname} "
                                  "正在启动(hub 未就绪)—— 就绪后自动接通"),
                        "http_status": 503, "port": 0, "label": pname,
                        "upstream_key": view["api_key"]}
        return {"state": "ok", "error": "", "http_status": 0, "port": port,
                "label": pname, "upstream_key": view["api_key"]}

    def _resolve_entry(self, entry_name: str, kind: str):
        """Gateway resolver: (port, label, upstream_api_key, error, status).
        upstream_api_key is always a str here so the gateway replaces the
        client's Authorization header with the PAIRED PROJECT's key — the
        entry key only gates the front door; mcpo validates its own
        --api-key (= project key) on the internal hop."""
        st = self._backend_state(entry_name, kind)
        return (st["port"], st["label"], st["upstream_key"],
                st["error"], st["http_status"])

    def _entry_state(self, entry_name: str) -> dict:
        """UI lamp state for one entry: worst of the two kinds, plus whether
        the front gateways are actually listening."""
        meta = self._entry_meta.get(entry_name, {})
        gm = self._entry_gateways.get(f"entry:{entry_name}:mcp")
        gr = self._entry_gateways.get(f"entry:{entry_name}:rest")
        gateway_up = bool(gm and gm.running and gr and gr.running)
        if not meta.get("enabled", True):
            state, error = "disabled", "入口已停用"
        elif not gateway_up:
            state = "error"
            error = self._entry_errors.get(entry_name) or (
                (gm.error if gm and gm.error else "")
                or (gr.error if gr and gr.error else "")
                or "入口网关未运行")
        else:
            mcp = self._backend_state(entry_name, "mcp")
            rest = self._backend_state(entry_name, "rest")
            order = ["missing", "unpaired", "backend_down", "stopped",
                     "starting", "ok"]
            worst = max((mcp["state"], rest["state"]),
                        key=lambda s: order.index(s))
            state, error = worst, (mcp["error"] or rest["error"])
        return {"state": state, "error": error,
                "project": meta.get("project", ""),
                "enabled": meta.get("enabled", True),
                "gateway": gateway_up}

    def _build_entry_oauth_state(self, cfg: dict, entry: dict):
        """Entry-scoped OAuth state. JWT key derives from the ENTRY api_key
        and the token audience is the ENTRY name — a hot pairing switch
        touches neither, so issued tokens survive every switch."""
        state = oauth_mod.OAuthState(entry["name"], entry.get("api_key", ""))
        state.load_config(entry.get("oauth") or {})
        state.label = entry.get("project") or entry["name"]
        state.on_register = (lambda client, _n=entry["name"]:
                             self._persist_entry_oauth_client(_n, client))
        state.on_persist_refresh = (
            lambda cid, hashes, _n=entry["name"]:
            self._persist_entry_refresh_hashes(_n, cid, hashes))
        return state

    def _persist_entry_oauth_client(self, entry: str, client: dict) -> None:
        if self.store is not None:
            try:
                self.store.upsert_entry_oauth_client(entry, client)
            except Exception:
                pass

    def _persist_entry_refresh_hashes(self, entry: str, client_id: str,
                                      hashes: list) -> None:
        if self.store is None:
            return
        try:
            cfg = self.store.load()
            e = next((e for e in cfg.get("entries") or []
                      if e.get("name") == entry), None)
            client = next((c for c in (e.get("oauth", {})
                                       .get("clients") or [])
                           if c.get("client_id") == client_id), None)
            if e is not None and client is not None:
                client["refresh_hashes"] = hashes
                self.store.upsert_entry_oauth_client(entry, client)
        except Exception:
            pass

    def sync_entry_oauth(self, entry_name: str) -> None:
        """Rebuild the OAuth state of a RUNNING entry gateway after its
        clients/pairing code/api_key changed."""
        gw = self._entry_gateways.get(f"entry:{entry_name}:mcp")
        if gw is None:
            return
        cfg = self.store.load() if self.store else {}
        e = next((e for e in cfg.get("entries") or []
                  if e.get("name") == entry_name), None)
        if e is not None:
            gw.oauth_state = self._build_entry_oauth_state(cfg, e)

    def sync_entries(self, cfg: dict) -> None:
        """Reconcile entry gateways with the config. Hot by design: an
        unchanged entry keeps its listening socket (pairing/api_key/label are
        applied in place); only new/removed/disabled/ported entries
        start/stop gateways."""
        with self._lock:
            entries = cfg.get("entries") or []
            self._entry_meta = {
                e.get("name") or "": {"enabled": e.get("enabled", True),
                                      "project": e.get("project") or ""}
                for e in entries
            }
            for name in list(self._entry_errors):
                if name not in self._entry_meta:
                    self._entry_errors.pop(name, None)
            self._rebuild_entry_view(cfg)
            valid: set[str] = set()
            for e in entries:
                if not e.get("enabled", True):
                    continue
                for kind, port_key in (("mcp", "front_mcp"),
                                       ("rest", "front_rest")):
                    key = f"entry:{e['name']}:{kind}"
                    valid.add(key)
                    gw = self._entry_gateways.get(key)
                    want_port = (e.get("ports") or {}).get(port_key, 0)
                    if gw is not None and gw.running:
                        # hot-update in place: pairing + api_key + label
                        gw.project = e.get("project") or ""
                        if gw.api_key != e.get("api_key", ""):
                            gw.api_key = e.get("api_key", "")
                            if kind == "mcp" and gw.oauth_state is not None:
                                gw.oauth_state = self._build_entry_oauth_state(cfg, e)
                        if gw.oauth_state is not None:
                            gw.oauth_state.label = e.get("project") or e["name"]
                        if gw.listen_port == want_port:
                            self._entry_errors.pop(e["name"], None)
                            continue
                    if gw is not None:
                        gw.stop()
                    ngw = Gateway(
                        listen_port=want_port,
                        blocked_ips=self.blocked_ips,
                        project=e.get("project") or "",
                        entry=e["name"],
                        api_key=e.get("api_key", ""),
                        oauth_state=(self._build_entry_oauth_state(cfg, e)
                                     if kind == "mcp" else None),
                        resolver=(lambda n=e["name"], k=kind:
                                  self._resolve_entry(n, k)),
                    )
                    ngw.start()
                    self._entry_gateways[key] = ngw
                    if not ngw.running:
                        self._entry_errors[e["name"]] = (
                            f"网关启动失败(端口 {want_port}): "
                            f"{ngw.error or '未知错误'}")
                    else:
                        self._entry_errors.pop(e["name"], None)
            for key, gw in list(self._entry_gateways.items()):
                if key not in valid:
                    gw.stop()
                    self._entry_gateways.pop(key, None)

    def apply_entry_pairing(self, cfg: dict, entry_name: str) -> None:
        """Hot pairing switch: refresh the view + the OAuth consent label.
        No gateway restart, no token invalidation — the next request already
        resolves to the new backend."""
        self.sync_entries(cfg)

    def entry_names(self) -> list[str]:
        return list(self._entry_meta.keys())

    def _sync_frpc(self, cfg: dict) -> None:
        with self._lock:
            enabled = (
                cfg["frp"].get("enabled")
                and cfg["frp"].get("server_addr")
                and any(e.get("enabled", True) for e in cfg.get("entries") or [])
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

    def _stop_cloudflared_locked(self) -> None:
        proc = self._procs.pop("cloudflared", None)
        if proc:
            proc.stop()
        self._cf_sig = ""
        self._cf_run_sig = ""
        self._cf_setup_sig = ""
        self._cf_run_token = ""
        self._cf_configured = False
        self._cf_urls = {}
        self._cf_ready = False
        self._cf_error = ""
        self._cf_retrying = False

    def _stop_zrok_locked(self) -> None:
        for key in self._zrok_keys:
            proc = self._procs.pop(key, None)
            if proc:
                proc.stop()
        self._zrok_keys = []
        self._zrok_cmds = {}
        self._zrok_sig = ""
        self._zrok_error = ""
        self.zrok_urls = {}
        self._zrok_env_retrying = False

    def _schedule_zrok_env_retry(self, cfg: dict) -> None:
        """enable failed (typically the network: TLS handshake timeout to the
        zrok API). A plain return left the tunnel dead until the user clicked
        something - the 0.6.46 field report '点重建没反应'. Re-run the whole
        zrok sync every RETRY_ROUND_SECONDS until it succeeds, the tunnel is
        disabled, or the app exits."""
        self._zrok_env_retrying = True
        prev = self._zrok_env_retry
        if prev and prev.is_alive():
            return
        _cfg = cfg

        def run() -> None:
            while not self._zrok_env_retry_stop.wait(RETRY_ROUND_SECONDS):
                cfg = self.store.load() if self.store else _cfg
                if not (cfg.get("zrok") or {}).get("enabled"):
                    self._zrok_env_retrying = False
                    return
                with self._lock:
                    if self._zrok_sig:  # another sync succeeded meanwhile
                        self._zrok_env_retrying = False
                        return
                _append_log("zrok--env.log",
                            f"zrok enable failed earlier; retrying the "
                            f"tunnel sync every {RETRY_ROUND_SECONDS // 60} min")
                self._sync_tunnel(cfg)

        self._zrok_env_retry = threading.Thread(target=run, daemon=True,
                                                name="zrok-env-retry")
        self._zrok_env_retry.start()

    def _sync_tunnel(self, cfg: dict) -> None:
        provider = generators.tunnel_provider(cfg)
        with self._lock:
            if provider != "zrok":
                self._stop_zrok_locked()
            if provider != "frp":
                self._stop_frpc_locked()
            if provider != "cloudflare":
                self._stop_cloudflared_locked()
        if provider == "frp":
            self._sync_frpc(cfg)
        elif provider == "zrok":
            self._sync_zrok(cfg)
        elif provider == "cloudflare":
            self._sync_cloudflared(cfg)

    @staticmethod
    def _zrok_env_key(cfg: dict) -> str:
        """Fingerprint of the credentials the current zrok environment was
        (or should have been) enabled with."""
        z = cfg["zrok"]
        return hashlib.sha256(
            (z.get("api_endpoint", "") + "|" + z.get("api_token", "")).encode()
        ).hexdigest()

    def _ensure_zrok_env(self, cfg: dict) -> bool:
        marker = paths.base_dir() / ".zrok_env_marker"
        key = self._zrok_env_key(cfg)
        if zrok_env_enabled():
            try:
                if marker.read_text(encoding="utf-8").strip() == key:
                    return True
            except OSError:
                pass
            # An environment exists but was enabled with DIFFERENT credentials
            # (rotated token / changed endpoint): the controller answers
            # "401 unauthorized" for every share while the UI looks fine.
            # zrok only re-runs `enable` when environment.json is missing, so
            # remove it and fall through to a fresh enable. Fixes the trap
            # where saving a new token in the UI silently changed nothing.
            for name in (".zrok2", ".zrok"):
                env_file = Path.home() / name / "environment.json"
                if env_file.exists():
                    try:
                        env_file.unlink()
                        _append_log("zrok--env.log",
                                    f"removed {env_file} (zrok token/endpoint changed) -> re-enable")
                    except OSError:
                        pass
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
        try:
            marker.write_text(key + "\n", encoding="utf-8")
        except OSError:
            pass
        return True

    def _sync_zrok(self, cfg: dict) -> None:
        with self._lock:
            active = (
                cfg["zrok"].get("enabled")
                and any(e.get("enabled", True) for e in cfg.get("entries") or [])
            )
            if not active:
                self._stop_zrok_locked()
                return
        sig = generators.zrok_signature(cfg)
        # per-share desired plan (entry-level): adding/removing/re-pointing
        # ONE entry must never bounce the other entries' shares — the old
        # stop-everything/rebuild-all path murdered every public URL on any
        # entry change
        desired: dict[str, tuple[list[str], dict, str]] = {}
        for e in generators.enabled_entries(cfg):
            for kind in ("mcp", "rest"):
                key = f"entry:{e['name']}:zrok_{kind}"
                desired[key] = (generators.zrok_share_command(cfg, e, kind), e, kind)
        with self._lock:
            def _running(k: str) -> bool:
                proc = self._procs.get(k)
                return bool(proc and proc.is_running())

            unchanged = self._zrok_sig == sig and len(self._zrok_keys) == len(desired) \
                and all(_running(k) and self._zrok_cmds.get(k) == " ".join(desired[k][0])
                        for k in desired)
            if unchanged:
                return
            binary = generators.zrok_binary()
            if not (Path(binary).exists() or shutil.which(binary)):
                self._zrok_error = f"zrok binary not found: {binary} (download zrok >= v2 and put it in bundled/)"
                return
            if not self._ensure_zrok_env(cfg):
                # shares were NOT started; without a retry the tunnel stays
                # dead until the user manually clicks something
                self._schedule_zrok_env_retry(cfg)
                return
            use_names = bool(cfg["zrok"].get("unique_names"))
            auto = bool(cfg.get("auto_restart", True))
            log_dir = paths.log_dir()
            # stop shares that vanished or whose command changed
            for key in list(self._zrok_keys):
                if key not in desired or \
                        self._zrok_cmds.get(key) != " ".join(desired[key][0]):
                    proc = self._procs.pop(key, None)
                    if proc:
                        proc.stop()
                    self._zrok_keys.remove(key)
                    self._zrok_cmds.pop(key, None)
                    if key in self._procs:
                        self._procs.pop(key, None)
            # (re)start the rest, one process per share
            for key, (cmd, e, kind) in desired.items():
                cmd_sig = " ".join(cmd)
                if _running(key) and self._zrok_cmds.get(key) == cmd_sig:
                    continue
                old = self._procs.get(key)
                if old:
                    old.stop()
                    self._procs.pop(key, None)
                if use_names:
                    self._create_zrok_name(cfg, e, kind)
                url_key = f"{e['name']}:{kind}"
                # a stale URL (old share's domain) must never linger and be
                # mistaken for the new share's address
                self.zrok_urls.pop(url_key, None)
                proc = ManagedProcess(
                    key,
                    cmd,
                    auto_restart=auto,
                    log_file=log_dir / f"{self._slug(e['name'])}--zrok_{kind}.log",
                    file_logs=True,
                )
                proc.start()
                self._procs[key] = proc
                if key not in self._zrok_keys:
                    self._zrok_keys.append(key)
                self._zrok_cmds[key] = cmd_sig
                threading.Thread(
                    target=self._watch_share_url, args=(url_key, proc), daemon=True,
                ).start()
            self._zrok_sig = sig
            self._zrok_env_retrying = False  # a successful sync ends retries

    # -------------------------------------------------------------- cloudflared
    # Model difference vs zrok: the public URL of every entry is decided by
    # the ingress CONFIG (https://<slug>-<kind>.<domain>), not parsed from a
    # process log. So the whole 0.6.45/46/47 bug class (watcher death, URL
    # pollution, crash-loop guessing) cannot exist here. What CAN go wrong is
    # the control plane (API unreachable, token bad, zone missing) - and the
    # setup self-reports exactly that, then retries like zrok's enable.

    def _sync_cloudflared(self, cfg: dict) -> None:
        with self._lock:
            cf = cfg.get("cloudflare") or {}
            active = bool(
                cf.get("enabled")
                and (cf.get("api_token") or "").strip()
                and (cf.get("domain") or "").strip()
                and any(e.get("enabled", True) for e in cfg.get("entries") or [])
            )
            if not active:
                self._stop_cloudflared_locked()
                return
        sig = generators.cloudflare_signature(cfg)
        cf = cfg.get("cloudflare") or {}
        # setup_sig = what the CONTROL PLANE state depends on (ingress plan +
        # credentials). A token rotation with unchanged entries must re-push
        # too (new token may be the only way to get a valid run token) - the
        # ingress-only signature would short-circuit here and leave the old
        # process running forever, the exact 0.6.42 zrok-token trap.
        setup_sig = "|".join([sig, (cf.get("api_token") or "").strip(),
                              (cf.get("domain") or "").strip().lower()])
        with self._lock:
            proc = self._procs.get("cloudflared")
            run_sig = generators.cloudflare_run_signature(cfg, self._cf_run_token)
            if (proc and proc.is_running() and self._cf_sig == sig
                    and self._cf_run_sig == run_sig and self._cf_configured
                    and not self._cf_error):
                return
        binary = generators.cloudflare_binary()
        if not (Path(binary).exists() or shutil.which(binary)):
            self._cf_error = (
                f"cloudflared not found: {binary} "
                "(put cloudflared-windows-amd64.exe into bundled/)")
            return
        if (self._cf_setup_sig != setup_sig or not self._cf_configured
                or not self._cf_run_token):
            if not self._setup_cloudflare(cfg):
                self._schedule_cf_retry(cfg)
                return
            self._cf_setup_sig = setup_sig
        run_sig = generators.cloudflare_run_signature(cfg, self._cf_run_token)
        with self._lock:
            proc = self._procs.get("cloudflared")
            if proc and proc.is_running() and self._cf_run_sig == run_sig:
                # only the ingress changed: the API push above is already
                # live, the process must NOT bounce
                self._cf_sig = sig
                return
            if proc:
                proc.stop()
            cmd = generators.cloudflare_command(cfg, self._cf_run_token)
            self._cf_metrics_port = int((cfg.get("cloudflare") or {}).get(
                "metrics_port") or 36500)
            auto = bool(cfg.get("auto_restart", True))
            proc = ManagedProcess(
                "cloudflared", cmd, auto_restart=auto,
                log_file=paths.log_dir() / "cloudflared.log", file_logs=True,
            )
            proc.start()
            self._procs["cloudflared"] = proc
            self._cf_sig = sig
            self._cf_run_sig = run_sig
            self._cf_retrying = False
        threading.Thread(target=self._watch_cloudflared, args=(proc,),
                         daemon=True, name="cf-ready").start()

    def _setup_cloudflare(self, cfg: dict) -> bool:
        """Control-plane sync: find/create tunnel, push ingress, ensure DNS.
        Idempotent end to end; every failure lands in _cf_error verbatim."""
        cf = cfg.get("cloudflare") or {}
        token = (cf.get("api_token") or "").strip()
        domain = (cf.get("domain") or "").strip()
        try:
            accounts = cf_api.list_accounts(token)
            if not accounts:
                raise CloudflareError(
                    "API token 有效但看不到任何账号(检查 token 的账号范围)")
            account_id = accounts[0]["id"]
            zone = cf_api.get_zone(token, domain)
            if not zone:
                raise CloudflareError(
                    f"域名 {domain} 未托管在这个 Cloudflare 账号下(zone not found)")
            tunnel = cf_api.find_or_create_tunnel(token, account_id)
            run_token = cf_api.tunnel_run_token(token, account_id, tunnel["id"])
            if not run_token:
                raise CloudflareError("拿到了隧道但取不到运行 token")
            cf_api.put_ingress(token, account_id, tunnel["id"],
                               generators.cloudflare_ingress(cfg))
            urls: dict[str, dict[str, str]] = {}
            for e in generators.enabled_entries(cfg):
                for kind in ("mcp", "rest"):
                    host = generators.cloudflare_hostname(e["name"], kind, domain)
                    cf_api.ensure_dns(token, zone["id"], host, tunnel["id"])
                    urls.setdefault(e["name"], {})[kind] = f"https://{host}"
        except CloudflareError as exc:
            self._cf_error = f"Cloudflare API: {exc}"
            _append_log("cloudflared--setup.log",
                        f"setup failed: {self._cf_error}")
            return False
        self._cf_run_token = run_token
        self._cf_urls = urls
        self._cf_sig = generators.cloudflare_signature(cfg)
        self._cf_configured = True
        self._cf_error = ""
        _append_log("cloudflared--setup.log",
                    f"setup ok: tunnel={tunnel['id']} entries={len(urls)} "
                    f"domain={domain}")
        return True

    def _schedule_cf_retry(self, cfg: dict) -> None:
        """Control-plane setup failed (network to api.cloudflare.com, etc.):
        re-run the full sync every RETRY_ROUND_SECONDS until it succeeds, the
        provider is disabled, or the app exits - same contract as the zrok
        enable retry, because a dead-until-clicked tunnel is exactly the
        0.6.46 field complaint this codebase already fixed once."""
        self._cf_retrying = True
        prev = self._cf_retry
        if prev and prev.is_alive():
            return

        def run() -> None:
            while not self._cf_retry_stop.wait(RETRY_ROUND_SECONDS):
                cur = self.store.load() if self.store else cfg
                if not (cur.get("cloudflare") or {}).get("enabled"):
                    self._cf_retrying = False
                    return
                with self._lock:
                    if self._cf_configured and not self._cf_error:
                        self._cf_retrying = False
                        return
                _append_log("cloudflared--setup.log",
                            f"setup failed earlier; retrying every "
                            f"{RETRY_ROUND_SECONDS // 60} min")
                self._sync_tunnel(cur)

        self._cf_retry = threading.Thread(target=run, daemon=True,
                                          name="cf-setup-retry")
        self._cf_retry.start()

    def _watch_cloudflared(self, proc) -> None:
        """Ready-lamp thread: probes cloudflared's local /ready (200 only
        when at least one edge connection is established). When the process
        dies the URLs are hidden immediately - the card must never show a
        tunnel that is not actually serving."""
        while True:
            if proc.is_running():
                self._cf_ready = cf_api.cloudflared_ready(self._cf_metrics_port)
            else:
                self._cf_ready = False
            if not proc.watcher_should_live():
                self._cf_ready = False
                return
            time.sleep(3)

    def cf_public_urls(self) -> dict[str, dict[str, str]]:
        """Deterministic per-entry public URLs; present ONLY while the tunnel
        is configured and the process is alive (honest pending state)."""
        if not self._cf_configured:
            return {}
        proc = self._procs.get("cloudflared")
        if not (proc and proc.is_running()):
            return {}
        return {name: dict(kinds) for name, kinds in self._cf_urls.items()}

    def _create_zrok_name(self, cfg: dict, entry: dict, kind: str) -> None:
        name = generators.zrok_share_name(cfg, entry, kind)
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
        """Survives crash-restart cycles: zrok assigns a FRESH domain on every
        relaunch, so (a) the watcher must keep polling across subprocess
        restarts, (b) only output of the CURRENT launch is trusted, and (c) a
        URL is wiped the moment its share dies - a stale domain must never
        linger in the UI."""
        running = False
        while True:
            if proc.is_running():
                logs = list(proc.logs)
                start = 0
                for i in range(len(logs) - 1, -1, -1):
                    if logs[i].startswith("[codebridge] started pid="):
                        start = i + 1
                        break
                url = parse_share_url("\n".join(logs[start:]))
                if url and self.zrok_urls.get(url_key) != url:
                    self.zrok_urls[url_key] = url
                    proc.log(f"[codebridge] share url: {url}")
                running = True
            elif running:
                # the share just died (restarting or gave up): its URL is gone
                self.zrok_urls.pop(url_key, None)
                running = False
            if not proc.watcher_should_live():
                self.zrok_urls.pop(url_key, None)
                return
            time.sleep(2)

    def zrok_public_urls(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = {}
        for url_key, url in self.zrok_urls.items():
            name, kind = url_key.rsplit(":", 1)
            out.setdefault(name, {})[kind] = url
        return out

    def tunnel_running(self) -> bool:
        if self._procs.get("frpc") and self._procs["frpc"].is_running():
            return True
        if self._procs.get("cloudflared") and self._procs["cloudflared"].is_running():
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

    def rebuild_tunnel(self, cfg: dict) -> None:
        """Manual "rebuild tunnel" (settings button): stop every tunnel
        process, forget the zrok credential fingerprint and cached URLs, then
        sync from scratch - the next sync re-runs `zrok enable` and recreates
        every share. One-click version of what used to require deleting
        ~/.zrok2 by hand when the environment got stuck (401 storms, stale
        shares, controller-side rate limiting)."""
        with self._lock:
            self._stop_zrok_locked()
            self._stop_frpc_locked()
            self._stop_cloudflared_locked()
        # drop the credential fingerprint so _ensure_zrok_env cannot take the
        # "environment already matches" shortcut - a fresh enable IS the point
        try:
            (paths.base_dir() / ".zrok_env_marker").unlink(missing_ok=True)
        except OSError:
            pass
        self._sync_tunnel(cfg)

    def start_all(self, cfg: dict) -> None:
        for key in list(self._procs):
            if ":" in key:
                self.stop_project(key.split(":", 1)[0])
        self._sync_tunnel(cfg)
        # entry doors first: they answer 503 with a self-explanation while
        # their projects are still booting, instead of connection-refused
        self.sync_entries(cfg)
        for project in cfg["projects"]:
            if project.get("enabled", True):
                self.start_project(cfg, project)

    def stop_all(self) -> None:
        with self._lock:
            self._stop_zrok_locked()
            self._stop_cloudflared_locked()
            for key in list(self._procs):
                if ":" in key:
                    self._stop_project_locked(key.split(":", 1)[0])
                else:
                    proc = self._procs.pop(key)
                    proc.stop()
            for gw in self._entry_gateways.values():
                gw.stop()
            self._entry_gateways.clear()
            self._frpc_toml = ""
        self._entry_view = {}
        self._entry_meta = {}
        self._entry_errors = {}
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

        # entry pool: gateway set + pairing + api_key + ports. sync_entries
        # no-ops for unchanged entries (hot path), so calling it on every
        # reconcile is safe and covers entry edits made through put_config
        self.sync_entries(new_cfg)

        tunnel_changed = (
            generators.render_frpc_toml(old_cfg) != generators.render_frpc_toml(new_cfg)
            or generators.zrok_signature(old_cfg) != generators.zrok_signature(new_cfg)
            or _cloudflare_changed(old_cfg, new_cfg)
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
            if key in ("frpc", "cloudflared"):
                continue  # machine-wide tunnel processes, no name:comp shape
            name, comp = key.rsplit(":", 1)
            entry = projects.setdefault(name, {"serena": False, "mcpo": False, "gateway": False})
            entry[comp] = proc.is_running()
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
        entries = {name: self._entry_state(name)
                   for name in self._entry_meta}
        zrok_running = [
            k for k in self._zrok_keys
            if self._procs.get(k) and self._procs[k].is_running()
        ]
        # self-report WHY the public URL is missing instead of leaving the
        # entry card stuck on "隧道建立中" forever: when a share process keeps
        # dying (rotated token, unreachable API...), show the last line of its
        # log; a fully healthy share state beats a stale env/binary error.
        if self._zrok_keys and len(zrok_running) == len(self._zrok_keys):
            zrok_error = ""
        elif self._zrok_keys:
            tails = []
            for k in self._zrok_keys:
                proc = self._procs.get(k)
                if proc and not proc.is_running():
                    last = [ln for ln in proc.logs
                            if ln.strip() and not ln.startswith("[codebridge]")]
                    if last:
                        name, kind = k.split(":")[1], k.rsplit(":", 1)[1]
                        tails.append(f"{name}/{kind}: {last[-1].strip()[:160]}")
            zrok_error = "; ".join(tails[:2]) if tails else (
                self._zrok_error or "zrok share 进程未运行")
        else:
            zrok_error = self._zrok_error
        cf_proc = self._procs.get("cloudflared")
        return {
            "projects": projects,
            "entries": entries,
            "frpc": self._procs["frpc"].is_running() if self._procs.get("frpc") else False,
            "zrok": {
                "running": bool(zrok_running),
                "shares": len(zrok_running),
                "total": len(self._zrok_keys),
                "error": zrok_error,
                "retrying": bool(self._zrok_env_retrying),
                "urls": self.zrok_public_urls(),
            },
            "cloudflare": {
                "running": bool(cf_proc and cf_proc.is_running()),
                "ready": bool(self._cf_ready),
                "configured": bool(self._cf_configured),
                "error": self._cf_error,
                "retrying": bool(self._cf_retrying),
                "urls": self.cf_public_urls(),
            },
        }

    def logs(self, name: str, comp: str) -> list[str]:
        # machine-wide tunnel processes (frpc, cloudflared) live under a bare
        # key with no "project:" prefix
        key = f"{name}:{comp}" if name else comp
        proc = self._procs.get(key)
        return list(proc.logs) if proc else []

    def shutdown(self) -> None:
        self.stop_all()
