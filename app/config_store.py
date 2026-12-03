from __future__ import annotations

import threading
from typing import Any

import yaml

from .paths import base_dir

CONFIG_FILE = base_dir() / "config.yaml"

DEFAULTS: dict[str, Any] = {
    "projects": [],
    "active_project": "",
    "project_path": "",
    "ports": {"serena": 9121, "mcpo": 8123, "mcpo_internal": 8124, "app": 8300},
    "api_key": "",
    "ui_password": "",
    "auto_restart": True,
    "blocked_ips": [],
    "frp": {
        "enabled": False,
        "server_addr": "",
        "server_port": 7000,
        "token": "",
        "remote_port": 0,
        "use_stcp": False,
        "secret_key": "",
        "proxy_protocol": True,
    },
}


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _migrate(data: dict) -> dict:
    if data.get("project_path") and not data.get("projects"):
        data["projects"] = [data["project_path"]]
        data["active_project"] = data["project_path"]
    return data


class ConfigStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def load(self) -> dict:
        with self._lock:
            if CONFIG_FILE.exists():
                data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
            else:
                data = {}
            return _migrate(_merge(DEFAULTS, data))

    def save(self, data: dict) -> dict:
        merged = _merge(DEFAULTS, data)
        with self._lock:
            CONFIG_FILE.write_text(
                yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
        return _migrate(dict(merged))
