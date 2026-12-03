from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import yaml

CONFIG_FILE = Path(__file__).resolve().parent.parent / "config.yaml"

DEFAULTS: dict[str, Any] = {
    "project_path": "",
    "ports": {"serena": 9121, "mcpo": 8123, "app": 8300},
    "api_key": "",
    "frp": {
        "enabled": False,
        "server_addr": "",
        "server_port": 7000,
        "token": "",
        "remote_port": 0,
        "use_stcp": False,
        "secret_key": "",
    },
    "autostart": False,
}


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


class ConfigStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()

    def load(self) -> dict:
        with self._lock:
            if CONFIG_FILE.exists():
                data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
            else:
                data = {}
            return _merge(DEFAULTS, data)

    def save(self, data: dict) -> dict:
        merged = _merge(DEFAULTS, data)
        with self._lock:
            CONFIG_FILE.write_text(
                yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
        return merged
